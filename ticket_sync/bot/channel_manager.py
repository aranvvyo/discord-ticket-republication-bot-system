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

import asyncio
import logging
import traceback
from typing import Optional

from ticket_sync.database import models as M
from ticket_sync.services.image_service import ImageService
from ticket_sync.services.log_service import LogService
from ticket_sync.services.settings_service import RuntimeSettings

from . import embeds
from .gateway import Gateway, GatewayError, ChannelInfo, channel_marker

log = logging.getLogger("ticket_sync.channels")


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
        # Serializes replication per source channel (event + panel test action can race).
        self._replicate_locks: dict[int, asyncio.Lock] = {}

    # ------------------------------------------------------------------ events
    def _skip(self, channel: ChannelInfo, reason: str) -> None:
        """Record why a new channel was not replicated. No skip is silent."""
        message = (f"Skipped channel #{channel.name} ({channel.channel_id}) in guild {channel.guild_id} "
                   f"(category {channel.category_id}, type {channel.channel_type}): {reason}")
        log.info(message)
        source_id = channel.channel_id if channel.guild_id == self.runtime.source_guild_id else None
        self.log.sync(M.EVENT_CHANNEL_SKIPPED, message, source_channel_id=source_id)

    async def handle_channel_created(self, channel: ChannelInfo) -> Optional[dict]:
        if not self.runtime.sync_enabled:
            self._skip(channel, "sync_enabled is OFF")
            return None
        if channel.guild_id == self.runtime.source_guild_id:
            if channel.is_thread:
                return await self.replicate_thread(channel, from_source=True)
            if channel.category_id != self.runtime.source_category_id:
                self._skip(channel,
                           f"wrong category: channel category {channel.category_id} is not the "
                           f"source category {self.runtime.source_category_id}")
                return None
            if channel.channel_type != "text":
                self._skip(channel, f"not a text channel (type {channel.channel_type})")
                return None
            return await self.replicate_source_channel(channel)
        if channel.guild_id == self.runtime.dest_guild_id:
            if channel.is_thread:
                return await self.replicate_thread(channel, from_source=False)
            self._skip(channel,
                       f"wrong guild: destination server channel is not a source ticket "
                       f"(destination guild {channel.guild_id}, source guild {self.runtime.source_guild_id})")
            return None
        self._skip(channel,
                   f"wrong guild: guild {channel.guild_id} is not the source server "
                   f"{self.runtime.source_guild_id}")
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
            mapping = self.db.update_channel_mapping(
                mapping["id"], source_channel_name=after.name, dest_channel_name=after.name)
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
        if side == "source":
            log.info("[SOURCE_TICKET_DELETED] guild_id=%s channel_id=%s ticket=%s mapping_id=%s",
                     guild_id, channel_id, mapping["source_channel_name"], mapping["id"])
        else:
            log.info("[DESTINATION_DELETED] guild_id=%s channel_id=%s ticket=%s mapping_id=%s",
                     guild_id, channel_id, mapping["source_channel_name"], mapping["id"])
        note = ""
        if self.runtime.mirror_deletions and other_channel is not None:
            try:
                await self.gateway.delete_channel(other_guild, other_channel)
                log.info("[DESTINATION_DELETED] guild_id=%s channel_id=%s ticket=%s mapping_id=%s mirrored=true",
                         other_guild, other_channel, mapping["source_channel_name"], mapping["id"])
            except Exception as exc:
                note = f" (mirror delete failed: {exc})"
                log.error(
                    "[SYNC_FAILED] component=channel_manager operation=delete_mirror ticket=%s "
                    "guild_id=%s channel_id=%s reason=%s will_retry=true",
                    mapping["source_channel_name"], other_guild, other_channel, exc,
                )
                self.log.error("channel_delete",
                               f"Could not mirror delete for #{mapping['source_channel_name']}: {exc}",
                               detail=traceback.format_exc(limit=4), channel_mapping_id=mapping["id"])
                self.log.sync(M.EVENT_SYNC_FAILED,
                              f"Channel deletion mirror failed for #{mapping['source_channel_name']}: {exc}",
                              channel_mapping_id=mapping["id"],
                              source_channel_id=mapping["source_channel_id"],
                              dest_channel_id=mapping["dest_channel_id"])
                # Retry by ID even though the mapping is already marked deleted. The payload
                # has channel_mapping_id=None so the retry service does not close it early.
                self.db.enqueue_event(
                    "delete_channel",
                    {"guild_id": other_guild, "channel_id": other_channel, "mapping_id": mapping["id"]},
                    channel_mapping_id=None, max_attempts=self.runtime.retry_max_attempts,
                )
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
    def _replicate_lock(self, source_channel_id: int) -> asyncio.Lock:
        lock = self._replicate_locks.get(source_channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._replicate_locks[source_channel_id] = lock
        return lock

    async def replicate_source_channel(self, channel: ChannelInfo, *, run_welcome: bool = True,
                                       enqueue_on_failure: bool = True) -> Optional[dict]:
        # Only one replication per source channel at a time: the panel test action and the
        # Discord create event may both arrive for the same new channel.
        async with self._replicate_lock(channel.channel_id):
            return await self._replicate_source_channel(channel, run_welcome=run_welcome,
                                                        enqueue_on_failure=enqueue_on_failure)

    async def _replicate_source_channel(self, channel: ChannelInfo, *, run_welcome: bool = True,
                                        enqueue_on_failure: bool = True) -> Optional[dict]:
        existing = self.db.get_mapping_by_source(channel.channel_id)
        if existing is not None:
            log.info("[TICKET_MAPPING_FOUND] source_channel_id=%s dest_channel_id=%s ticket=%s status=%s",
                     existing["source_channel_id"], existing["dest_channel_id"],
                     existing["source_channel_name"], existing["status"])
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
        log.info("[TICKET_DETECTED] guild_id=%s source_channel_id=%s name=%s category_id=%s",
                 channel.guild_id, channel.channel_id, name, channel.category_id)
        self.log.sync(
            M.EVENT_TICKET_DETECTED,
            f"New ticket detected: #{name} (channel {channel.channel_id})",
            source_channel_id=channel.channel_id,
        )

        created_here = False
        dest_channel = None
        try:
            dest_channel = await self.gateway.find_channel_by_marker(dest_guild_id, dest_category_id, marker)
            recovered = dest_channel is not None
            if dest_channel is None:
                dest_channel = await self.gateway.create_channel(
                    dest_guild_id, dest_category_id, name, marker, source=channel,
                    channel_type="text",
                )
                created_here = True
                log.info("[DESTINATION_CREATED] source_channel_id=%s dest_channel_id=%s name=%s guild_id=%s",
                         channel.channel_id, dest_channel.channel_id, name, dest_guild_id)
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
                        if created_here:
                            # The mapping belongs to another channel: remove the orphan we created.
                            try:
                                await self.gateway.delete_channel(dest_guild_id, dest_channel.channel_id)
                            except Exception as cleanup_exc:
                                self.log.error("channel_replication",
                                               f"Could not remove orphan channel {dest_channel.channel_id}: {cleanup_exc}",
                                               channel_mapping_id=existing["id"])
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
            if created_here and dest_channel is not None:
                # A failure after channel creation must not leave an orphan destination channel.
                try:
                    await self.gateway.delete_channel(dest_guild_id, dest_channel.channel_id)
                except Exception as cleanup_exc:
                    self.log.error("channel_replication",
                                   f"Could not remove orphan channel {dest_channel.channel_id}: {cleanup_exc}")
            log.error(
                "[SYNC_FAILED] component=channel_manager operation=replicate_ticket ticket=%s "
                "guild_id=%s channel_id=%s reason=%s will_retry=%s",
                name, channel.guild_id, channel.channel_id, exc, bool(enqueue_on_failure),
            )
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

        if recovered:
            log.info("[TICKET_MAPPING_FOUND] source_channel_id=%s dest_channel_id=%s name=%s recovered=true",
                     channel.channel_id, dest_channel.channel_id, name)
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
            await self._run_welcome_steps(mapping, name)
        return mapping

    async def _run_welcome_steps(self, mapping: dict, name: str) -> None:
        """Run the three ticket steps in order. Each step logs success or failure; one
        failing step never stops the next one."""
        ids = {"channel_mapping_id": mapping["id"], "source_channel_id": mapping["source_channel_id"],
               "dest_channel_id": mapping["dest_channel_id"]}
        # Step 1: initial messages.
        try:
            rows = await self.trigger_engine.send_initial_messages(mapping)
            self.log.sync(
                M.EVENT_TICKET_SETUP,
                f"Step 1/3 initial messages for #{name}: succeeded ({len(rows)} message(s))"
                if rows else f"Step 1/3 initial messages for #{name}: nothing sent (disabled or no templates)",
                **ids,
            )
        except Exception as exc:
            self.log.error("initial_messages", f"Initial messages step failed for #{name}: {exc}",
                           detail=traceback.format_exc(limit=4), channel_mapping_id=mapping["id"])
            self.log.sync(M.EVENT_SYNC_FAILED, f"Initial messages step failed for #{name}: {exc}", **ids)
        # Step 2: Pillow ticket-created embed.
        try:
            posted = await self._post_ticket_embed(mapping, name)
            if posted:
                self.log.sync(M.EVENT_TICKET_SETUP,
                              f"Step 2/3 ticket created embed for #{name}: succeeded", **ids)
            else:
                self.log.sync(M.EVENT_SYNC_FAILED,
                              f"Step 2/3 ticket created embed for #{name}: failed", **ids)
        except Exception as exc:
            self.log.error("embed", f"Ticket created embed step failed for #{name}: {exc}",
                           detail=traceback.format_exc(limit=4), channel_mapping_id=mapping["id"])
            self.log.sync(M.EVENT_SYNC_FAILED, f"Ticket created embed step failed for #{name}: {exc}", **ids)
        # Step 3: owner keyword triggers.
        try:
            results = await self.trigger_engine.evaluate(mapping)
            executed = sum(1 for item in results if item.get("status") == "executed")
            skipped = sum(1 for item in results if item.get("status") == "skipped")
            failed = sum(1 for item in results if item.get("status") == "failed")
            self.log.sync(
                M.EVENT_TICKET_SETUP,
                f"Step 3/3 keyword triggers for #{name}: {executed} executed, {skipped} skipped, {failed} failed",
                **ids,
            )
        except Exception as exc:
            self.log.error("trigger", f"Keyword trigger step failed for #{name}: {exc}",
                           detail=traceback.format_exc(limit=4), channel_mapping_id=mapping["id"])
            self.log.sync(M.EVENT_SYNC_FAILED, f"Keyword trigger step failed for #{name}: {exc}", **ids)

    async def _post_ticket_embed(self, mapping: dict, name: str) -> bool:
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
            row = await self.message_sync.send_dest_embed(
                mapping, embed, [(image.name, image.read_bytes())])
            return row is not None
        except Exception as exc:
            self.log.error("embed", f"Ticket graphic failed for #{name}: {exc}",
                           channel_mapping_id=mapping["id"])
            return False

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
                elif mapping["status"] in M.MAPPING_LIVE_STATUSES:
                    dest = await self.gateway.get_channel(
                        mapping["dest_guild_id"], mapping["dest_channel_id"])
                    if dest is not None:
                        continue
                    # Destination channel was removed while the bot was offline.
                    repaired = await self._repair_destination(mapping, channel)
                    if repaired is not None:
                        created += 1
                    continue
                else:
                    continue
            result = await self.replicate_source_channel(channel)
            if result is not None:
                created += 1
        return created

    async def _repair_destination(self, mapping: dict, channel: ChannelInfo) -> Optional[dict]:
        """Recreate a missing destination channel for an active mapping after downtime."""
        name = (channel.name or mapping["source_channel_name"] or "").strip() \
            or self.runtime.default_ticket_name
        marker = channel_marker(channel.channel_id)
        dest_guild_id = mapping["dest_guild_id"]
        dest_category_id = self.runtime.dest_category_id
        created_here = False
        try:
            dest_channel = await self.gateway.find_channel_by_marker(
                dest_guild_id, dest_category_id, marker)
            if dest_channel is None:
                dest_channel = await self.gateway.create_channel(
                    dest_guild_id, dest_category_id, name, marker, source=channel,
                    channel_type="text",
                )
                created_here = True
            try:
                await self.gateway.copy_permissions(
                    channel.guild_id, channel.channel_id, dest_guild_id, dest_channel.channel_id)
            except Exception as exc:
                self.log.error("channel_permissions",
                               f"Permission copy failed for #{name}: {exc}",
                               channel_mapping_id=mapping["id"])
            updated = self.db.update_channel_mapping(
                mapping["id"], dest_channel_id=dest_channel.channel_id,
                dest_channel_name=dest_channel.name or name, status=M.MAPPING_ACTIVE, last_error=None,
            )
        except Exception as exc:
            if created_here:
                dest = locals().get("dest_channel")
                if dest is not None:
                    try:
                        await self.gateway.delete_channel(dest_guild_id, dest.channel_id)
                    except Exception:
                        pass
            self.log.error("channel_replication",
                           f"Could not restore destination ticket #{name}: {exc}",
                           detail=traceback.format_exc(limit=5), channel_mapping_id=mapping["id"])
            self.log.sync(
                M.EVENT_SYNC_FAILED,
                f"Destination restore failed for #{name}: {exc}",
                channel_mapping_id=mapping["id"], source_channel_id=channel.channel_id,
            )
            return None
        log.info("[DESTINATION_CREATED] source_channel_id=%s dest_channel_id=%s name=%s restored=true",
                 channel.channel_id, updated["dest_channel_id"], name)
        self.db.touch_last_sync()
        self.log.sync(
            M.EVENT_CHANNEL_REPLICATED,
            f"Ticket #{name} destination restored: {channel.channel_id} -> {updated['dest_channel_id']}",
            channel_mapping_id=updated["id"], source_channel_id=channel.channel_id,
            dest_channel_id=updated["dest_channel_id"],
        )
        return updated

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
            self.db.update_channel_mapping(
                mapping["id"], source_channel_name=payload["name"], dest_channel_name=payload["name"])
            self.log.sync(M.EVENT_CHANNEL_UPDATED, f"Renamed mapped channel to #{payload['name']}",
                          channel_mapping_id=mapping["id"],
                          source_channel_id=mapping["source_channel_id"],
                          dest_channel_id=mapping["dest_channel_id"])
        elif event_type == "delete_channel":
            guild_id = int(payload["guild_id"])
            channel_id = int(payload["channel_id"])
            await self.gateway.delete_channel(guild_id, channel_id)
            log.info("[DESTINATION_DELETED] guild_id=%s channel_id=%s retry=true", guild_id, channel_id)
            self.log.sync(
                M.EVENT_CHANNEL_DELETED,
                f"Destination channel {channel_id} deletion completed after retry",
                channel_mapping_id=payload.get("mapping_id"),
                dest_channel_id=channel_id,
            )
        else:
            raise GatewayError(f"Unknown retry event type: {event_type}")
