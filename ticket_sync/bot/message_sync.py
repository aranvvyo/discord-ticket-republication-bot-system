"""Real-time message synchronization between mapped tickets.

Rules
-----
* A message is synced only inside an active channel mapping. Source channels sync to their
  destination channel and destination channels sync back to their source channel.
* Discord webhooks carry the author display name and avatar, so the text is shown as written.
  The owner is always shown as the transparent name ``Owner (Arnav)``.
* Loop prevention: bot and webhook messages are ignored by the event layer. In addition, a
  message ID that already exists in ``message_mappings`` is never sent back, and every send
  is recorded with unique source/destination message IDs. A duplicate event is logged as
  ``duplicate_prevented`` and skipped.
* Failures are logged and put on the persistent retry queue; nothing is dropped silently.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import sqlite3
import traceback
from typing import Any, Optional

from ticket_sync.database import models as M
from ticket_sync.services.log_service import LogService
from ticket_sync.services.settings_service import RuntimeSettings

from .gateway import AttachmentInfo, Gateway, MessageInfo

log = logging.getLogger("ticket_sync.messages")

MAX_CONTENT = 2000
_BOT_FALLBACK = "Ticket Sync"
EMBED_KEYS = frozenset((
    "title", "description", "url", "color", "timestamp", "fields", "footer",
    "image", "thumbnail", "author",
))


class MessageSyncError(RuntimeError):
    """A sync step failed; the retry service may run it again."""


def serialize_message(message: MessageInfo) -> dict[str, Any]:
    return {
        "message_id": message.message_id,
        "channel_id": message.channel_id,
        "guild_id": message.guild_id,
        "author_id": message.author_id,
        "author_name": message.author_name,
        "author_display_name": message.author_display_name,
        "author_avatar_url": message.author_avatar_url,
        "is_bot": message.is_bot,
        "is_webhook": message.is_webhook,
        "content": message.content,
        "embeds": message.embeds,
        "attachments": [
            {
                "filename": att.filename, "url": att.url, "size": att.size,
                "content_type": att.content_type,
                "data": base64.b64encode(att.data).decode("ascii") if att.data is not None else None,
            }
            for att in message.attachments
        ],
        "reference_message_id": message.reference_message_id,
    }


def deserialize_message(data: dict[str, Any]) -> MessageInfo:
    attachments = []
    for item in data.get("attachments") or []:
        raw = item.get("data")
        attachments.append(AttachmentInfo(
            filename=item.get("filename") or "file", url=item.get("url") or "",
            size=int(item.get("size") or 0), content_type=item.get("content_type") or "",
            data=base64.b64decode(raw) if raw else None,
        ))
    return MessageInfo(
        message_id=int(data["message_id"]), channel_id=int(data["channel_id"]),
        guild_id=data.get("guild_id"), author_id=int(data["author_id"]),
        author_name=data.get("author_name") or "User",
        author_display_name=data.get("author_display_name") or data.get("author_name") or "User",
        author_avatar_url=data.get("author_avatar_url"),
        is_bot=bool(data.get("is_bot")), is_webhook=bool(data.get("is_webhook")),
        content=data.get("content") or "", embeds=list(data.get("embeds") or []),
        attachments=attachments, reference_message_id=data.get("reference_message_id"),
    )


class MessageSync:
    def __init__(self, db, gateway: Gateway, log: LogService, runtime: RuntimeSettings,
                 owner_reply=None):
        self.db = db
        self.gateway = gateway
        self.log = log
        self.runtime = runtime
        self.owner_reply = owner_reply
        self._bot_identity = None

    # ------------------------------------------------------------------ helpers
    @property
    def bus(self):
        return self.log.bus

    def _publish(self, event: dict[str, Any]) -> None:
        if self.bus is not None:
            self.bus.publish(event)

    def _publish_message(self, mapping_id: int) -> None:
        row = self.db.get_message_with_ticket(mapping_id)
        if row is not None:
            self._publish({"type": "message", "message": row})

    async def bot_identity(self):
        if self._bot_identity is None:
            try:
                self._bot_identity = await self.gateway.bot_identity()
            except Exception:
                self._bot_identity = None
        return self._bot_identity

    async def bot_username(self) -> str:
        identity = await self.bot_identity()
        return identity.username if identity else _BOT_FALLBACK

    async def bot_avatar(self) -> Optional[str]:
        identity = await self.bot_identity()
        return identity.avatar_url if identity else None

    def resolve_channel(self, channel_id: int) -> Optional[tuple[dict, str]]:
        mapping = self.db.get_mapping_by_source(channel_id)
        if mapping is not None:
            return mapping, M.DIRECTION_SOURCE_TO_DEST
        mapping = self.db.get_mapping_by_dest(channel_id)
        if mapping is not None:
            return mapping, M.DIRECTION_DEST_TO_SOURCE
        return None

    def _duplicate(self, mapping: dict, detail: str, message_mapping_id: Optional[int] = None) -> None:
        self.log.sync(
            M.EVENT_DUPLICATE_PREVENTED, f"Duplicate prevented in #{mapping['source_channel_name']}: {detail}",
            channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
            dest_channel_id=mapping["dest_channel_id"], message_mapping_id=message_mapping_id,
        )

    # ------------------------------------------------------------------ create
    async def handle_message(self, message: MessageInfo) -> Optional[dict]:
        if message.is_bot or message.is_webhook:
            return None
        if not self.runtime.sync_enabled:
            return None
        resolved = self.resolve_channel(message.channel_id)
        if resolved is None:
            return None
        mapping, direction = resolved
        if mapping["status"] != M.MAPPING_ACTIVE or mapping["dest_channel_id"] is None:
            return None

        by_source = self.db.get_message_by_source_id(message.message_id)
        by_dest = self.db.get_message_by_dest_id(message.message_id)
        if direction == M.DIRECTION_SOURCE_TO_DEST:
            if by_source is not None:
                self._duplicate(mapping, f"source message {message.message_id} was already synchronized",
                                by_source["id"])
                return None
            if by_dest is not None:
                # This is a message the bot mirrored into the destination channel. Never send it back.
                return None
        else:
            if by_dest is not None:
                if by_dest["direction"] == M.DIRECTION_DEST_TO_SOURCE:
                    self._duplicate(mapping, f"destination message {message.message_id} was already synchronized",
                                    by_dest["id"])
                    return None
                return None
            if by_source is not None:
                return None

        try:
            return await self._sync_message(message, mapping, direction, event_type=None,
                                            enqueue_on_failure=True)
        except Exception:
            return None

    async def _sync_message(self, message: MessageInfo, mapping: dict, direction: str, *,
                            event_type: Optional[str], enqueue_on_failure: bool) -> dict:
        if not self.runtime.sync_enabled:
            raise MessageSyncError("Synchronization is turned off.")
        if direction == M.DIRECTION_SOURCE_TO_DEST:
            target_guild = mapping["dest_guild_id"]
            target_channel = mapping["dest_channel_id"]
        else:
            target_guild = mapping["source_guild_id"]
            target_channel = mapping["source_channel_id"]
        if target_channel is None:
            raise MessageSyncError("The mapped channel does not exist.")

        is_owner = self.owner_reply.is_owner(message.author_id) if self.owner_reply else False
        if self.owner_reply is not None:
            author = self.owner_reply.author_name_for(message)
        else:
            author = message.author_display_name or message.author_name
        avatar = message.author_avatar_url
        if is_owner and self.owner_reply is not None:
            avatar = await self.owner_reply._owner_avatar() or avatar
        etype = event_type or ("owner_reply" if is_owner else "message")

        try:
            content, embeds, files = await self._build_payload(message, mapping, direction)
            sent = await self.gateway.send_message(
                target_guild, target_channel, content, embeds=embeds or None, files=files or None,
                username=author, avatar_url=avatar,
            )
            if direction == M.DIRECTION_SOURCE_TO_DEST:
                source_id, dest_id = message.message_id, sent.message_id
            else:
                source_id, dest_id = sent.message_id, message.message_id
            try:
                row = self.db.create_message_mapping(
                    channel_mapping_id=mapping["id"], source_message_id=source_id,
                    dest_message_id=dest_id, source_channel_id=mapping["source_channel_id"],
                    dest_channel_id=mapping["dest_channel_id"], direction=direction,
                    event_type=etype, status=M.MESSAGE_STATUS_SYNCED, sender_id=message.author_id,
                    sender_name=author, content_preview=self.log.preview(message.content),
                )
            except sqlite3.IntegrityError:
                self._duplicate(mapping, f"message {message.message_id} already has a mapping")
                try:
                    await self.gateway.delete_message(target_guild, target_channel, sent.message_id)
                except Exception:
                    pass
                return self.db.get_message_by_source_id(source_id) or self.db.get_message_by_dest_id(dest_id) or {}
        except Exception as exc:
            detail = traceback.format_exc(limit=4)
            log.error(
                "[SYNC_FAILED] component=message_sync operation=message ticket=%s channel_id=%s "
                "message_id=%s reason=%s will_retry=%s",
                mapping["source_channel_name"], message.channel_id, message.message_id, exc,
                bool(enqueue_on_failure),
            )
            self.log.error("message_sync",
                           f"Could not sync message in ticket #{mapping['source_channel_name']}: {exc}",
                           detail=detail, channel_mapping_id=mapping["id"])
            self.log.sync(
                M.EVENT_SYNC_FAILED, f"Message sync failed in #{mapping['source_channel_name']}: {exc}",
                channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
                dest_channel_id=mapping["dest_channel_id"], detail=f"message_id={message.message_id}",
            )
            if enqueue_on_failure:
                self.db.enqueue_event(
                    "message",
                    {
                        "mapping_id": mapping["id"], "direction": direction,
                        "message": serialize_message(message),
                        "event_type": event_type or ("owner_reply" if is_owner else "message"),
                        "sender_name": author,
                    },
                    channel_mapping_id=mapping["id"],
                    max_attempts=self.runtime.retry_max_attempts,
                )
            raise MessageSyncError(str(exc)) from exc

        self.db.touch_mapping(mapping["id"])
        self.db.touch_last_sync()
        log.info(
            "[MESSAGE_REPUBLISHED] ticket=%s message_mapping_id=%s source_message_id=%s "
            "dest_message_id=%s direction=%s",
            mapping["source_channel_name"], row["id"], source_id, dest_id, direction,
        )
        event = M.EVENT_OWNER_REPLY if etype == "owner_reply" else M.EVENT_MESSAGE_SYNCHRONIZED
        label = "Owner reply" if etype == "owner_reply" else "Message"
        self.log.sync(
            event,
            f"{label} from {author} synced in #{mapping['source_channel_name']}"
            + (f": {self.log.preview(message.content)}" if message.content else ""),
            channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
            dest_channel_id=mapping["dest_channel_id"], message_mapping_id=row["id"],
        )
        self._publish_message(row["id"])
        return row

    async def _reference_quote(self, message: MessageInfo, mapping: dict, direction: str) -> str:
        ref_id = message.reference_message_id
        if not ref_id:
            return ""
        row = None
        if direction == M.DIRECTION_SOURCE_TO_DEST:
            row = self.db.get_message_by_source_id(ref_id)
        else:
            row = self.db.get_message_by_dest_id(ref_id)
        sender = None
        snippet = None
        if row is not None:
            sender = row.get("sender_name")
            snippet = row.get("content_preview")
        else:
            # The referenced message may predate the sync mapping. Ask Discord for it.
            try:
                if direction == M.DIRECTION_SOURCE_TO_DEST:
                    ref = await self.gateway.get_message(mapping["source_guild_id"],
                                                         mapping["source_channel_id"], ref_id)
                else:
                    ref = await self.gateway.get_message(mapping["dest_guild_id"],
                                                         mapping["dest_channel_id"], ref_id)
            except Exception:
                ref = None
            if ref is not None:
                sender = ref.author_display_name or ref.author_name
                snippet = ref.content
        if not sender and not snippet:
            return ""
        snippet_text = " ".join((snippet or "").split())[:140] or "(attachment)"
        return f"> **Replying to {sender or 'User'}:** {snippet_text}"

    async def _build_payload(self, message: MessageInfo, mapping: dict,
                             direction: str) -> tuple[str, list[dict], list[tuple[str, bytes]]]:
        content = message.content or ""
        quote = await self._reference_quote(message, mapping, direction)
        if quote:
            content = f"{quote}\n{content}" if content else quote

        files: list[tuple[str, bytes]] = []
        links: list[str] = []
        budget = self.runtime.max_attachment_bytes
        for index, att in enumerate(message.attachments):
            name = att.filename or f"file-{index + 1}"
            if att.data is not None and len(att.data) <= budget:
                budget -= len(att.data)
                files.append((name, att.data))
            elif att.url:
                links.append(att.url)
        if links:
            content = (content + "\n" + "\n".join(links)).strip()

        embeds = []
        for raw in message.embeds[:10]:
            if isinstance(raw, dict):
                embeds.append({key: value for key, value in raw.items() if key in EMBED_KEYS})
        if len(content) > MAX_CONTENT:
            content = content[: MAX_CONTENT - 1] + "…"
        return content, embeds, files

    # ------------------------------------------------------------------ edit
    def _find_counterpart(self, message_id: int) -> Optional[tuple[dict, dict, str, int, Optional[int]]]:
        """Return (message_row, channel_mapping, target_side, target_guild, counterpart_id)."""
        by_dest = self.db.get_message_by_dest_id(message_id)
        if by_dest is not None and by_dest["direction"] == M.DIRECTION_DEST_TO_SOURCE:
            mapping = self.db.get_channel_mapping(by_dest["channel_mapping_id"])
            if mapping:
                return by_dest, mapping, "source", mapping["source_guild_id"], by_dest["source_message_id"]
        by_source = self.db.get_message_by_source_id(message_id)
        if by_source is not None and by_source["direction"] == M.DIRECTION_SOURCE_TO_DEST:
            mapping = self.db.get_channel_mapping(by_source["channel_mapping_id"])
            if mapping:
                return by_source, mapping, "dest", mapping["dest_guild_id"], by_source["dest_message_id"]
        return None

    def has_counterpart(self, message_id: int) -> bool:
        """True when this message ID belongs to a tracked, editable/deletable mirrored message."""
        return self._find_counterpart(message_id) is not None

    async def handle_edit(self, guild_id: int, channel_id: int, message_id: int, content: str,
                          embeds: Optional[list[dict]] = None, *,
                          enqueue_on_failure: bool = True) -> bool:
        if not self.runtime.sync_enabled or not self.runtime.sync_edits:
            return False
        found = self._find_counterpart(message_id)
        if found is None:
            return False
        row, mapping, side, target_guild, counterpart = found
        if mapping["status"] != M.MAPPING_ACTIVE:
            return False
        target_channel = mapping["source_channel_id"] if side == "source" else mapping["dest_channel_id"]
        if counterpart is None or target_channel is None:
            return False
        embeds = embeds or []
        try:
            await self.gateway.edit_message(target_guild, target_channel, counterpart, content, embeds=embeds or None)
        except Exception as exc:
            log.error(
                "[SYNC_FAILED] component=message_sync operation=edit ticket=%s channel_id=%s "
                "message_id=%s reason=%s will_retry=%s",
                mapping["source_channel_name"], channel_id, message_id, exc, bool(enqueue_on_failure),
            )
            self.log.error("message_edit",
                           f"Could not sync edit in ticket #{mapping['source_channel_name']}: {exc}",
                           detail=traceback.format_exc(limit=4), channel_mapping_id=mapping["id"])
            self.log.sync(
                M.EVENT_SYNC_FAILED, f"Edit sync failed in #{mapping['source_channel_name']}: {exc}",
                channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
                dest_channel_id=mapping["dest_channel_id"], message_mapping_id=row["id"],
            )
            if enqueue_on_failure:
                self.db.enqueue_event(
                    "edit",
                    {"guild_id": guild_id, "channel_id": channel_id, "message_id": message_id,
                     "content": content, "embeds": embeds, "mapping_id": mapping["id"]},
                    channel_mapping_id=mapping["id"], max_attempts=self.runtime.retry_max_attempts,
                )
                return False
            raise MessageSyncError(str(exc)) from exc
        self.db.update_message_mapping(row["id"], content_preview=self.log.preview(content))
        self.db.touch_mapping(mapping["id"])
        self.db.touch_last_sync()
        log.info("[MESSAGE_EDITED] ticket=%s message_mapping_id=%s message_id=%s",
                 mapping["source_channel_name"], row["id"], message_id)
        self.log.sync(
            M.EVENT_MESSAGE_EDITED,
            f"Message edit synced in #{mapping['source_channel_name']}: {self.log.preview(content)}",
            channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
            dest_channel_id=mapping["dest_channel_id"], message_mapping_id=row["id"],
        )
        self._publish({"type": "message_edit", "message": self.db.get_message_with_ticket(row["id"])})
        return True

    # ------------------------------------------------------------------ delete
    async def handle_delete(self, guild_id: int, channel_id: int, message_id: int, *,
                            enqueue_on_failure: bool = True) -> bool:
        if not self.runtime.sync_enabled or not self.runtime.sync_deletes:
            return False
        found = self._find_counterpart(message_id)
        if found is None:
            return False
        row, mapping, side, target_guild, counterpart = found
        if mapping["status"] != M.MAPPING_ACTIVE:
            return False
        target_channel = mapping["source_channel_id"] if side == "source" else mapping["dest_channel_id"]
        if counterpart is not None and target_channel is not None:
            try:
                await self.gateway.delete_message(target_guild, target_channel, counterpart)
            except Exception as exc:
                log.error(
                    "[SYNC_FAILED] component=message_sync operation=delete ticket=%s channel_id=%s "
                    "message_id=%s reason=%s will_retry=%s",
                    mapping["source_channel_name"], channel_id, message_id, exc, bool(enqueue_on_failure),
                )
                self.log.error("message_delete",
                               f"Could not sync delete in ticket #{mapping['source_channel_name']}: {exc}",
                               detail=traceback.format_exc(limit=4), channel_mapping_id=mapping["id"])
                self.log.sync(
                    M.EVENT_SYNC_FAILED, f"Delete sync failed in #{mapping['source_channel_name']}: {exc}",
                    channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
                    dest_channel_id=mapping["dest_channel_id"], message_mapping_id=row["id"],
                )
                if enqueue_on_failure:
                    self.db.enqueue_event(
                        "delete",
                        {"guild_id": guild_id, "channel_id": channel_id, "message_id": message_id,
                         "mapping_id": mapping["id"]},
                        channel_mapping_id=mapping["id"], max_attempts=self.runtime.retry_max_attempts,
                    )
                    return False
                raise MessageSyncError(str(exc)) from exc
        self.db.mark_message_deleted(row["id"])
        self.db.touch_mapping(mapping["id"])
        self.db.touch_last_sync()
        log.info("[MESSAGE_DELETED] ticket=%s message_mapping_id=%s message_id=%s",
                 mapping["source_channel_name"], row["id"], message_id)
        self.log.sync(
            M.EVENT_MESSAGE_DELETED,
            f"Message deletion synced in #{mapping['source_channel_name']}",
            channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
            dest_channel_id=mapping["dest_channel_id"], message_mapping_id=row["id"],
        )
        self._publish({"type": "message_delete", "message": self.db.get_message_with_ticket(row["id"])})
        return True

    # ------------------------------------------------------------------ bot messages
    async def send_bot_sequence(self, mapping: dict, messages: list[tuple[str, float]], *,
                                event_type: str, mirror: bool = True) -> list[dict]:
        """Send bot messages into the source ticket and (optionally) mirror them into the destination ticket."""
        bot_name = await self.bot_username()
        bot_avatar = await self.bot_avatar()
        rows: list[dict] = []
        cleaned = [(text, delay) for text, delay in messages if (text or "").strip()]
        for index, (content, delay) in enumerate(cleaned):
            try:
                sent_source = await self.gateway.send_message(
                    mapping["source_guild_id"], mapping["source_channel_id"], content,
                )
            except Exception as exc:
                self.log.error(event_type,
                               f"Could not send {event_type} message in ticket #{mapping['source_channel_name']}: {exc}",
                               detail=traceback.format_exc(limit=4), channel_mapping_id=mapping["id"])
                self.log.sync(
                    M.EVENT_SYNC_FAILED,
                    f"{event_type} message failed in #{mapping['source_channel_name']}: {exc}",
                    channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
                    dest_channel_id=mapping["dest_channel_id"],
                )
                raise MessageSyncError(str(exc)) from exc

            dest_id: Optional[int] = None
            if mirror:
                try:
                    sent_dest = await self.gateway.send_message(
                        mapping["dest_guild_id"], mapping["dest_channel_id"], content,
                        username=bot_name, avatar_url=bot_avatar,
                    )
                    dest_id = sent_dest.message_id
                except Exception as exc:
                    # The source user already has the message. Mirroring is best effort; log it.
                    self.log.error("mirror",
                                   f"Could not mirror {event_type} message into destination ticket "
                                   f"#{mapping['source_channel_name']}: {exc}",
                                   channel_mapping_id=mapping["id"])

            row = self.db.create_message_mapping(
                channel_mapping_id=mapping["id"], source_message_id=sent_source.message_id,
                dest_message_id=dest_id, source_channel_id=mapping["source_channel_id"],
                dest_channel_id=mapping["dest_channel_id"], direction=M.DIRECTION_LOCAL,
                event_type=event_type if event_type in ("initial", "trigger") else "message",
                status=M.MESSAGE_STATUS_SYNCED, sender_id=None, sender_name=bot_name,
                content_preview=self.log.preview(content),
            )
            self.db.touch_mapping(mapping["id"])
            self.db.touch_last_sync()
            self._publish_message(row["id"])
            rows.append(row)
            if delay > 0 and index < len(cleaned) - 1:
                await asyncio.sleep(delay)
        return rows

    async def send_dest_embed(self, mapping: dict, embed: dict, files: list[tuple[str, bytes]]) -> Optional[dict]:
        """Post a status embed into the destination ticket. Failure is logged, not fatal."""
        bot_name = await self.bot_username()
        try:
            sent = await self.gateway.send_message(
                mapping["dest_guild_id"], mapping["dest_channel_id"], "", embeds=[embed], files=files,
            )
        except Exception as exc:
            self.log.error("embed",
                           f"Could not post ticket embed in destination ticket "
                           f"#{mapping['source_channel_name']}: {exc}",
                           channel_mapping_id=mapping["id"])
            return None
        row = self.db.create_message_mapping(
            channel_mapping_id=mapping["id"], source_message_id=None, dest_message_id=sent.message_id,
            source_channel_id=mapping["source_channel_id"], dest_channel_id=mapping["dest_channel_id"],
            direction=M.DIRECTION_LOCAL, event_type="message", status=M.MESSAGE_STATUS_SYNCED,
            sender_id=None, sender_name=bot_name, content_preview="Ticket replicated (embed)",
        )
        self._publish_message(row["id"])
        return row

    # ------------------------------------------------------------------ retries
    async def retry_event(self, event_type: str, payload: dict) -> None:
        if event_type == "message":
            message = deserialize_message(payload["message"])
            mapping = self.db.get_channel_mapping(int(payload["mapping_id"]))
            if mapping is None or mapping["status"] != M.MAPPING_ACTIVE:
                raise MessageSyncError("Ticket mapping is no longer active.")
            if message.is_bot or message.is_webhook:
                # Loop guard: bot and webhook messages are never mirrored, even from the queue.
                self._duplicate(mapping, f"retry skipped: message {message.message_id} is from a bot or webhook")
                return
            direction = payload.get("direction") or M.DIRECTION_SOURCE_TO_DEST
            # Duplicate guard: another attempt may have succeeded in the meantime.
            if direction == M.DIRECTION_SOURCE_TO_DEST:
                if self.db.get_message_by_source_id(message.message_id) is not None:
                    self._duplicate(mapping, f"retry skipped: message {message.message_id} is already synced")
                    return
            else:
                existing = self.db.get_message_by_dest_id(message.message_id)
                if existing is not None and existing["direction"] == M.DIRECTION_DEST_TO_SOURCE:
                    self._duplicate(mapping, f"retry skipped: message {message.message_id} is already synced")
                    return
            await self._sync_message(message, mapping, direction,
                                     event_type=payload.get("event_type"), enqueue_on_failure=False)
        elif event_type == "edit":
            ok = await self.handle_edit(payload["guild_id"], payload["channel_id"], payload["message_id"],
                                        payload.get("content") or "", payload.get("embeds") or [],
                                        enqueue_on_failure=False)
            if not ok:
                raise MessageSyncError("Edit target is no longer mapped.")
        elif event_type == "delete":
            ok = await self.handle_delete(payload["guild_id"], payload["channel_id"], payload["message_id"],
                                          enqueue_on_failure=False)
            if not ok:
                raise MessageSyncError("Delete target is no longer mapped.")
        else:
            raise MessageSyncError(f"Unknown retry event type: {event_type}")
