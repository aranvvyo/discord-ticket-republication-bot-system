"""Ticket channel replication.

* A new text channel in the source category creates a channel with the same name in the
  destination category. The destination topic carries a marker ``[tsync:<source id>]`` so a
  crash between "channel created" and "mapping saved" is recovered without a duplicate.
* Permissions are copied by matching @everyone and by member/role ID where the role or member
  exists in the destination server. Unknown roles are skipped, never guessed.
* Renames, permission changes, threads and deletions are mirrored where Discord allows it.
* Every failure is logged and put on the retry queue.
"""
from __future__ import annotations

import traceback
from typing import Optional

from ticket_sync.database import models as M
from ticket_sync.services.image_service import ImageService
from ticket_sync.services.log_service import LogService
from ticket_sync.services.settings_service import RuntimeSettings

from . import embeds
from .gateway import Gateway, GatewayError, ChannelInfo, channel_marker


class ChannelManager:
    def __init__(self, db, gateway: Gateway, log: LogService, runtime: RuntimeSettings,
                 message_sync, trigger_engine, images: ImageService):
        self.db = db
        self.gateway = gateway
        self.log = log
        self.runtime = runtime
        self.message_sync = message_sync
        self.trigger_engine = trigger_engine
        self.images = images

    # ------------------------------------------------------------------ events
    async def handle_channel_created(self, channel: ChannelInfo) -> Optional[dict]:
        if not self.runtime.sync_enabled:
            return None
        if channel.guild_id == self.runtime.source_guild_id:
            if channel.is_thread:
                return await self.replicate_thread(channel, from_source=True)
            if channel.category_id != self.runtime.source_category_id:
                return None
            if channel.channel_type != "text":
                return None
            return await self.replicate_source_channel(channel)
        if channel.guild_id == self.runtime.dest_guild_id and channel.is_thread:
            return await self.replicate_thread(channel, from_source=False)
        return None

    async def handle_channel_updated(self, before: ChannelInfo, after: ChannelInfo,
                                     overwrites_changed: bool = False) -> None:
        if not self.runtime.sync_enabled:
            return
        mapping = self.db.get_mapping_by_source(after.channel_id) or self.db.get_mapping_by_dest(after.channel_id)
        if mapping is None or mapping["status"] != M.MAPPING_ACTIVE:
            return
        is_source = mapping["source_channel_id"] == after.channel_id
        renamed = before.name != after.name
        if renamed:
            other_guild = mapping["dest_guild_id"] if is_source else mapping["source_guild_id"]
            other_channel = mapping["dest_channel_id"] if is_source else mapping["source_channel_id"]
            if other_channel is not None:
                try:
                    await self.gateway.rename_channel(other_guild, other_channel, after.name)
                except Exception as exc:
                    self.log.error("channel_rename",
                                   f"Could not rename the mapped channel in ticket #{mapping['source_channel_name']}: {exc}",
                                   detail=traceback.format_exc(limit=4), channel_mapping_id=mapping["id"])
                    self.log.sync(M.EVENT_SYNC_FAILED,
                                  f"Rename sync failed for #{mapping['source_channel_name']}: {exc}",
                                  channel_mapping_id=mapping["id"],
                                  source_channel_id=mapping["source_channel_id"],
                                  dest_channel_id=mapping["dest_channel_id"])
                    self.db.enqueue_event(
                        "rename",
                        {"mapping_id": mapping["id"], "is_source": is_source, "name": after.name},
                        channel_mapping_id=mapping["id"], max_attempts=self.runtime.retry_max_attempts,
                    )
                    return
            fields = {"dest_channel_name": after.name} if is_source else {"source_channel_name": after.name}
            if is_source:
                fields["source_channel_name"] = after.name
            mapping = self.db.update_channel_mapping(mapping["id"], **fields)
            self.log.sync(
                M.EVENT_CHANNEL_UPDATED,
                f"Channel renamed to #{after.name} and synced in ticket #{mapping['source_channel_name']}",
                channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
                dest_channel_id=mapping["dest_channel_id"],
            )
        if overwrites_changed and is_source and mapping["dest_channel_id"] is not None:
            try:
                await self.gateway.copy_permissions(mapping["source_guild_id"],
                                                    mapping["source_channel_id"],
                                                    mapping["dest_guild_id"], mapping["dest_channel_id"])
                self.log.sync(
                    M.EVENT_CHANNEL_UPDATED,
                    f"Permission changes copied in ticket #{mapping['source_channel_name']}",
                    channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
                    dest_channel_id=mapping["dest_channel_id"],
                )
            except Exception as exc:
                self.log.error("channel_permissions",
                               f"Could not copy permissions for #{mapping['source_channel_name']}: {exc}",
                               channel_mapping_id=mapping["id"])

    async def handle_channel_deleted(self, guild_id: int, channel_id: int) -> None:
        if not self.runtime.sync_enabled:
            return
        mapping = self.db.get_mapping_by_source(channel_id)
        side = "source"
        if mapping is None:
            mapping = self.db.get_mapping_by_dest(channel_id)
            side = "destination"
        if mapping is None:
            return
        if mapping["status"] not in M.MAPPING_LIVE_STATUSES:
            return
        # Mark first so the mirrored deletion never comes back as a second event.
        new_status = M.MAPPING_DELETED_SOURCE if side == "source" else M.MAPPING_DELETED_DEST
        self.db.set_mapping_status(mapping["id"], new_status)
        other_guild = mapping["dest_guild_id"] if side == "source" else mapping["source_guild_id"]
        other_channel = mapping["dest_channel_id"] if side == "source" else mapping["source_channel_id"]
        note = ""
        if self.runtime.mirror_deletions and other_channel is not None:
            try:
                await self.gateway.delete_channel(other_guild, other_channel)
            except Exception as exc:
                note = f" (mirror delete failed: {exc})"
                self.log.error("channel_delete",
                               f"Could not mirror delete for #{mapping['source_channel_name']}: {exc}",
                               detail=traceback.format_exc(limit=4), channel_mapping_id=mapping["id"])
                self.log.sync(M.EVENT_SYNC_FAILED,
                              f"Channel deletion mirror failed for #{mapping['source_channel_name']}: {exc}",
                              channel_mapping_id=mapping["id"],
                              source_channel_id=mapping["source_channel_id"],
                              dest_channel_id=mapping["dest_channel_id"])
        # Threads under a deleted ticket can no longer be reached.
        for child in self.db.list_channel_mappings(limit=1000):
            if child.get("parent_mapping_id") == mapping["id"] and child["status"] in M.MAPPING_LIVE_STATUSES:
                self.db.set_mapping_status(child["id"], new_status)
        self.log.sync(
            M.EVENT_CHANNEL_DELETED,
            f"Ticket #{mapping['source_channel_name']} closed ({side} channel deleted), mapping marked {new_status}{note}",
            channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
            dest_channel_id=mapping["dest_channel_id"],
        )

    # ------------------------------------------------------------------ replication
    async def replicate_source_channel(self, channel: ChannelInfo, *, run_welcome: bool = True,
                                       enqueue_on_failure: bool = True) -> Optional[dict]:
        existing = self.db.get_mapping_by_source(channel.channel_id)
        if existing is not None:
            self.log.sync(
                M.EVENT_DUPLICATE_PREVENTED,
                f"Ticket #{channel.name} is already mapped; no duplicate channel was created",
                channel_mapping_id=existing["id"], source_channel_id=existing["source_channel_id"],
                dest_channel_id=existing["dest_channel_id"],
            )
            return existing

        source_guild_id = self.runtime.source_guild_id
        dest_guild_id = self.runtime.dest_guild_id
        dest_category_id = self.runtime.dest_category_id
        name = (channel.name or "").strip() or self.runtime.default_ticket_name
        marker = channel_marker(channel.channel_id)
        self.log.sync(
            M.EVENT_TICKET_DETECTED,
            f"New ticket detected: #{name} (channel {channel.channel_id})",
            source_channel_id=channel.channel_id,
        )

        try:
            dest_channel = await self.gateway.find_channel_by_marker(dest_guild_id, dest_category_id, marker)
            recovered = dest_channel is not None
            if dest_channel is None:
                dest_channel = await self.gateway.create_channel(
                    dest_guild_id, dest_category_id, name, marker, source=channel,
                    channel_type="text",
                )
            try:
                mapping = self.db.create_channel_mapping(
                    source_guild_id=source_guild_id, source_channel_id=channel.channel_id,
                    source_channel_name=name, dest_guild_id=dest_guild_id,
                    dest_channel_id=dest_channel.channel_id,
                    dest_channel_name=dest_channel.name or name, channel_type=channel.channel_type,
                    is_thread=channel.is_thread, parent_mapping_id=None,
                )
            except Exception as exc:
                from sqlite3 import IntegrityError
                if isinstance(exc, IntegrityError):
                    existing = (self.db.get_mapping_by_source(channel.channel_id)
                                or self.db.get_mapping_by_dest(dest_channel.channel_id))
                    if existing is not None:
                        self.log.sync(M.EVENT_DUPLICATE_PREVENTED,
                                      f"Ticket #{name} mapping already exists",
                                      channel_mapping_id=existing["id"],
                                      source_channel_id=existing["source_channel_id"],
                                      dest_channel_id=existing["dest_channel_id"])
                        return existing
                raise
            try:
                await self.gateway.copy_permissions(source_guild_id, channel.channel_id,
                                                    dest_guild_id, dest_channel.channel_id)
            except Exception as exc:
                self.log.error("channel_permissions",
                               f"Permission copy failed for #{name}: {exc}", channel_mapping_id=mapping["id"])
        except Exception as exc:
            self.log.error("channel_replication",
                           f"Could not replicate ticket #{name} (channel {channel.channel_id}): {exc}",
                           detail=traceback.format_exc(limit=6))
            self.log.sync(
                M.EVENT_SYNC_FAILED,
                f"Channel replication failed for #{name}: {exc}",
                source_channel_id=channel.channel_id, detail=f"source_channel_id={channel.channel_id}",
            )
            if enqueue_on_failure:
                self.db.enqueue_event(
                    "replicate_channel",
                    {"channel_id": channel.channel_id, "guild_id": source_guild_id},
                    max_attempts=self.runtime.retry_max_attempts,
                )
            return None

        self.db.touch_last_sync()
        self.log.sync(
            M.EVENT_CHANNEL_REPLICATED,
            f"Ticket #{name} replicated: {channel.channel_id} -> {dest_channel.channel_id}"
            + (" (recovered existing channel)" if recovered else ""),
            channel_mapping_id=mapping["id"], source_channel_id=channel.channel_id,
            dest_channel_id=dest_channel.channel_id,
        )
        if recovered:
            self.log.sync(
                M.EVENT_DUPLICATE_PREVENTED,
                f"Recovered existing destination channel for #{name} instead of creating a duplicate",
                channel_mapping_id=mapping["id"], source_channel_id=channel.channel_id,
                dest_channel_id=dest_channel.channel_id,
            )
        if run_welcome:
            await self._post_ticket_embed(mapping, name)
            await self.trigger_engine.send_initial_messages(mapping)
            await self.trigger_engine.evaluate(mapping)
        return mapping

    async def _post_ticket_embed(self, mapping: dict, name: str) -> None:
        try:
            image = self.images.generate(
                "ticket", f'Ticket "{name}"',
                "Replicated into the destination category. Live sync is active.",
                status="created",
                metrics={"Source": mapping["source_channel_id"], "Destination": mapping["dest_channel_id"]},
            )
            embed = embeds.ticket_created_embed(
                ticket_name=name, source_channel_id=mapping["source_channel_id"],
                dest_channel_id=mapping["dest_channel_id"], image_filename=image.name,
            )
            await self.message_sync.send_dest_embed(mapping, embed, [(image.name, image.read_bytes())])
        except Exception as exc:
            self.log.error("embed", f"Ticket graphic failed for #{name}: {exc}",
                           channel_mapping_id=mapping["id"])

    async def replicate_thread(self, thread: ChannelInfo, *, from_source: bool) -> Optional[dict]:
        existing = self.db.get_mapping_by_source(thread.channel_id) or self.db.get_mapping_by_dest(thread.channel_id)
        if existing is not None:
            self.log.sync(M.EVENT_DUPLICATE_PREVENTED,
                          f"Thread #{thread.name} is already mapped",
                          channel_mapping_id=existing["id"],
                          source_channel_id=existing["source_channel_id"],
                          dest_channel_id=existing["dest_channel_id"])
            return existing
        parent_mapping = (self.db.get_mapping_by_source(thread.parent_id) if from_source
                          else self.db.get_mapping_by_dest(thread.parent_id))
        if parent_mapping is None or parent_mapping["status"] != M.MAPPING_ACTIVE:
            return None
        if from_source:
            target_guild, target_parent = parent_mapping["dest_guild_id"], parent_mapping["dest_channel_id"]
        else:
            target_guild, target_parent = parent_mapping["source_guild_id"], parent_mapping["source_channel_id"]
        try:
            created = await self.gateway.create_thread(
                target_guild, target_parent, thread.name, channel_marker(thread.channel_id),
            )
            if created is None:
                raise GatewayError("Thread creation is not supported in the target channel.")
            if from_source:
                mapping = self.db.create_channel_mapping(
                    source_guild_id=parent_mapping["source_guild_id"],
                    source_channel_id=thread.channel_id, source_channel_name=thread.name,
                    dest_guild_id=parent_mapping["dest_guild_id"], dest_channel_id=created.channel_id,
                    dest_channel_name=created.name or thread.name, channel_type="thread",
                    is_thread=True, parent_mapping_id=parent_mapping["id"],
                )
            else:
                mapping = self.db.create_channel_mapping(
                    source_guild_id=parent_mapping["source_guild_id"],
                    source_channel_id=created.channel_id, source_channel_name=created.name or thread.name,
                    dest_guild_id=parent_mapping["dest_guild_id"], dest_channel_id=thread.channel_id,
                    dest_channel_name=thread.name, channel_type="thread", is_thread=True,
                    parent_mapping_id=parent_mapping["id"],
                )
        except Exception as exc:
            self.log.error("thread_replication", f"Could not replicate thread #{thread.name}: {exc}",
                           detail=traceback.format_exc(limit=4),
                           channel_mapping_id=parent_mapping["id"])
            self.log.sync(M.EVENT_SYNC_FAILED, f"Thread replication failed for #{thread.name}: {exc}",
                          channel_mapping_id=parent_mapping["id"],
                          source_channel_id=parent_mapping["source_channel_id"],
                          dest_channel_id=parent_mapping["dest_channel_id"])
            return None
        self.db.touch_last_sync()
        self.log.sync(M.EVENT_CHANNEL_REPLICATED,
                      f"Thread #{thread.name} replicated: {mapping['source_channel_id']} -> {mapping['dest_channel_id']}",
                      channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
                      dest_channel_id=mapping["dest_channel_id"])
        return mapping

    async def catch_up(self) -> int:
        """Replicate source-category channels that have no mapping yet (restart recovery)."""
        if not self.runtime.sync_enabled:
            return 0
        created = 0
        try:
            channels = await self.gateway.list_category_channels(
                self.runtime.source_guild_id, self.runtime.source_category_id)
        except Exception as exc:
            self.log.error("catch_up", f"Could not list source category channels: {exc}",
                           detail=traceback.format_exc(limit=4))
            return 0
        for channel in channels:
            if channel.is_thread or channel.channel_type != "text":
                continue
            mapping = self.db.get_mapping_by_source(channel.channel_id)
            if mapping is not None:
                if mapping["status"] in M.MAPPING_LIVE_STATUSES and mapping["dest_channel_id"] is None:
                    # A previous replication failed after the source was recorded. Try again.
                    self.db.update_channel_mapping(mapping["id"], status=M.MAPPING_REMOVED)
                else:
                    continue
            result = await self.replicate_source_channel(channel)
            if result is not None:
                created += 1
        return created

    # ------------------------------------------------------------------ retries
    async def retry_event(self, event_type: str, payload: dict) -> None:
        if event_type == "replicate_channel":
            channel = await self.gateway.get_channel(int(payload["guild_id"]), int(payload["channel_id"]))
            if channel is None:
                raise GatewayError("Source channel no longer exists.")
            result = await self.replicate_source_channel(channel, enqueue_on_failure=False)
            if result is None:
                raise GatewayError("Channel replication failed again.")
        elif event_type == "rename":
            mapping = self.db.get_channel_mapping(int(payload["mapping_id"]))
            if mapping is None or mapping["status"] != M.MAPPING_ACTIVE:
                raise GatewayError("Ticket mapping is no longer active.")
            is_source = bool(payload.get("is_source"))
            target_guild = mapping["dest_guild_id"] if is_source else mapping["source_guild_id"]
            target_channel = mapping["dest_channel_id"] if is_source else mapping["source_channel_id"]
            await self.gateway.rename_channel(target_guild, target_channel, payload["name"])
            fields = {"dest_channel_name": payload["name"]} if is_source else {"source_channel_name": payload["name"]}
            self.db.update_channel_mapping(mapping["id"], **fields)
            self.log.sync(M.EVENT_CHANNEL_UPDATED, f"Renamed mapped channel to #{payload['name']}",
                          channel_mapping_id=mapping["id"],
                          source_channel_id=mapping["source_channel_id"],
                          dest_channel_id=mapping["dest_channel_id"])
        else:
            raise GatewayError(f"Unknown retry event type: {event_type}")
