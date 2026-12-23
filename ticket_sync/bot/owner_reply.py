"""Owner reply support.

The bot never uses the owner's personal account. Owner replies are sent by the bot through
a channel webhook with the transparent display name ``Owner (Arnav)`` (configurable).
"""
from __future__ import annotations

from typing import Optional

from ticket_sync.database import models as M
from ticket_sync.services.log_service import LogService
from ticket_sync.services.settings_service import RuntimeSettings

from .gateway import Gateway, GatewayError, MessageInfo


class OwnerReplyError(RuntimeError):
    pass


def clean_username(name: str, fallback: str = "User") -> str:
    """Make a name acceptable as a Discord webhook username (max 80 chars, no 'clyde'/'discord')."""
    value = " ".join((name or "").split())[:80] or fallback
    lowered = value.lower()
    if "clyde" in lowered or "discord" in lowered:
        value = value.replace("Clyde", "User").replace("clyde", "user")
        value = value.replace("Discord", "Server").replace("discord", "server")
    return value[:80] or fallback


class OwnerReplyService:
    def __init__(self, db, gateway: Optional[Gateway], log: LogService, runtime: RuntimeSettings,
                 message_sync=None):
        self.db = db
        self.gateway = gateway
        self.log = log
        self.runtime = runtime
        self.message_sync = message_sync

    def is_owner(self, user_id: int) -> bool:
        return int(user_id) == int(self.runtime.owner_user_id)

    def author_name_for(self, message: MessageInfo) -> str:
        """Public display name for a message author. The owner is always shown transparently."""
        owner_label = clean_username(self.runtime.owner_display_name, "Owner")
        if self.is_owner(message.author_id):
            return owner_label
        name = clean_username(message.author_display_name or message.author_name, "User")
        if name.casefold() == owner_label.casefold():
            # A non-owner must never appear as the owner just by changing a display name.
            return "User"
        return name

    async def _owner_avatar(self) -> Optional[str]:
        if self.gateway is None:
            return None
        try:
            return await self.gateway.member_avatar_url(self.runtime.dest_guild_id, self.runtime.owner_user_id)
        except Exception:
            return None

    async def send_panel_reply(self, mapping_id: int, content: str,
                               reply_to_message_id: Optional[int] = None) -> dict:
        """Owner reply typed in the Admin Panel: it is delivered to the source ticket."""
        if self.gateway is None:
            raise OwnerReplyError("The bot is not connected. Start the bot before sending replies.")
        content = (content or "").strip()
        if not content:
            raise OwnerReplyError("The reply text is empty.")
        if len(content) > 2000:
            raise OwnerReplyError("The reply is longer than 2000 characters.")
        mapping = self.db.get_channel_mapping(int(mapping_id))
        if mapping is None:
            raise OwnerReplyError("Ticket mapping not found.")
        if mapping["status"] != M.MAPPING_ACTIVE:
            raise OwnerReplyError("Synchronization is not active for this ticket.")
        if not self.runtime.sync_enabled:
            raise OwnerReplyError("Synchronization is turned off in Advanced Settings.")

        quote = await self._build_quote(reply_to_message_id, prefer_source=True)
        final_content = f"{quote}\n{content}" if quote else content
        display_name = clean_username(self.runtime.owner_display_name, "Owner")
        try:
            sent = await self.gateway.send_message(
                mapping["source_guild_id"], mapping["source_channel_id"], final_content,
                username=display_name, avatar_url=await self._owner_avatar(),
            )
        except GatewayError as exc:
            self.log.error("owner_reply", f"Panel reply failed for ticket {mapping['source_channel_name']}: {exc}",
                           channel_mapping_id=mapping["id"])
            self.log.sync(M.EVENT_SYNC_FAILED, f"Panel owner reply failed: {exc}",
                          channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
                          dest_channel_id=mapping["dest_channel_id"])
            raise OwnerReplyError(f"Discord rejected the reply: {exc}") from exc

        row = self.db.create_message_mapping(
            channel_mapping_id=mapping["id"], source_message_id=sent.message_id, dest_message_id=None,
            source_channel_id=mapping["source_channel_id"], dest_channel_id=mapping["dest_channel_id"],
            direction=M.DIRECTION_DEST_TO_SOURCE, event_type="panel_reply", status=M.MESSAGE_STATUS_SYNCED,
            sender_id=self.runtime.owner_user_id, sender_name=display_name,
            content_preview=self.log.preview(content),
        )
        self.db.touch_mapping(mapping["id"])
        self.db.touch_last_sync()
        self.log.sync(M.EVENT_OWNER_REPLY, f"Owner replied in panel to ticket #{mapping['source_channel_name']}",
                      channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
                      dest_channel_id=mapping["dest_channel_id"], message_mapping_id=row["id"],
                      detail=content[:300])
        return self._with_ticket(row)

    def _with_ticket(self, row: dict) -> dict:
        mapping = self.db.get_channel_mapping(row.get("channel_mapping_id")) if row.get("channel_mapping_id") else None
        row = dict(row)
        row["ticket_name"] = mapping["source_channel_name"] if mapping else ""
        return row

    async def _build_quote(self, message_id: Optional[int], prefer_source: bool) -> str:
        if not message_id:
            return ""
        row = None
        if prefer_source:
            row = self.db.get_message_by_source_id(int(message_id)) or self.db.get_message_by_dest_id(int(message_id))
        else:
            row = self.db.get_message_by_dest_id(int(message_id)) or self.db.get_message_by_source_id(int(message_id))
        if row is None:
            return ""
        sender = row.get("sender_name") or "User"
        snippet = (row.get("content_preview") or "").replace("\n", " ")[:120] or "(attachment)"
        return f"> **Replying to {sender}:** {snippet}"

    async def notify_owner_panel_event(self, mapped: dict) -> None:
        """Publish a live-dashboard event for an owner reply."""
        if self.log.bus is not None:
            self.log.bus.publish({"type": "message", "message": mapped})
