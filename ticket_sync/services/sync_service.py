"""Orchestrator for the ticket replication system.

It owns the database, gateway, logging, images, retry queue and the bot components
(channel manager, message sync, trigger engine, owner replies). The Discord event layer and
the Admin Panel call the methods on this object only.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import threading
import time
import traceback
from typing import Any, Optional

from ticket_sync.bot.channel_manager import ChannelManager
from ticket_sync.bot.gateway import (BotIdentity, ChannelInfo, Gateway, GatewayError, MessageInfo)
from ticket_sync.bot.message_sync import MessageSync
from ticket_sync.bot.owner_reply import OwnerReplyService
from ticket_sync.bot.trigger_engine import TriggerEngine
from ticket_sync.config.settings import TicketSettings
from ticket_sync.database import models as M
from ticket_sync.database.db import TicketDatabase
from ticket_sync.services.event_bus import EventBus
from ticket_sync.services.image_service import ImageService
from ticket_sync.services.log_service import LogService
from ticket_sync.services.retry_service import RetryService
from ticket_sync.services.settings_service import RuntimeSettings

log = logging.getLogger("ticket_sync.service")

class TestTicketError(RuntimeError):
    """The panel test ticket could not be created, verified or cleaned up."""


REQUIRED_PERMISSIONS = (
    ("view_channel", "View Channels"),
    ("send_messages", "Send Messages"),
    ("manage_channels", "Manage Channels"),
    ("manage_messages", "Manage Messages"),
    ("read_message_history", "Read Message History"),
    ("manage_webhooks", "Manage Webhooks"),
    ("manage_threads", "Manage Threads"),
    ("embed_links", "Embed Links"),
    ("attach_files", "Attach Files"),
)


class SyncService:
    def __init__(self, db: TicketDatabase, settings: TicketSettings,
                 gateway: Optional[Gateway] = None, bus: Optional[EventBus] = None):
        self.db = db
        self.settings = settings
        self.gateway = gateway
        self.bus = bus or EventBus()
        self.runtime = RuntimeSettings(db, settings)
        self.log = LogService(db, self.bus, secrets=[settings.bot_token, settings.dashboard_password])
        self.images = ImageService(settings.generated_images_dir)
        self.owner_reply = OwnerReplyService(db, gateway, self.log, self.runtime)
        self.message_sync: Optional[MessageSync] = None
        self.trigger_engine: Optional[TriggerEngine] = None
        self.channel_manager: Optional[ChannelManager] = None
        self.retry: Optional[RetryService] = None
        if gateway is not None:
            self.message_sync = MessageSync(db, gateway, self.log, self.runtime, self.owner_reply)
            self.owner_reply.message_sync = self.message_sync
            self.trigger_engine = TriggerEngine(db, gateway, self.log, self.runtime, self.message_sync)
            self.channel_manager = ChannelManager(
                db, gateway, self.log, self.runtime, self.message_sync, self.trigger_engine, self.images,
            )
            self.retry = RetryService(db, self._retry_handler, self.log, self.runtime)
        self.bot_identity: Optional[BotIdentity] = None
        self.connected: bool = False
        self.session_id: Optional[int] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._tasks: set[asyncio.Task] = set()
        self._channel_locks: dict[int, asyncio.Lock] = {}
        self.last_gateway_event: Optional[dict[str, Any]] = None
        self.last_received_message: Optional[dict[str, Any]] = None
        self._event_claims: dict[str, float] = {}
        self._monitor_lock = threading.Lock()

    # ------------------------------------------------------------------ loop bridge
    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Remember the bot event loop so dashboard requests can run coroutines on it."""
        self.loop = loop

    def call(self, coro, timeout: float = 25.0):
        """Run a coroutine from a dashboard (Flask) thread and return its result."""
        if self.loop is not None and self.loop.is_running():
            return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=timeout)
        return asyncio.run(coro)

    # ------------------------------------------------------------------ task helper
    def spawn(self, coro, label: str = "task") -> asyncio.Task:
        """Run a sync handler in the background so Discord events are acknowledged at once."""
        async def runner():
            try:
                await coro
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self.log.error("task", f"Background task '{label}' failed: {exc}",
                               detail=traceback.format_exc(limit=6))
        task = asyncio.create_task(runner(), name=f"ticket-sync-{label}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _channel_lock(self, channel_id: int) -> asyncio.Lock:
        lock = self._channel_locks.get(int(channel_id))
        if lock is None:
            lock = asyncio.Lock()
            self._channel_locks[int(channel_id)] = lock
        return lock

    async def _run_channel_serial(self, channel_id: int, coro, label: str) -> None:
        # Discord events for one ticket are processed in arrival order. Without this lock
        # two messages could be sent in a different order, or an edit could run before the
        # message it edits has been saved.
        async with self._channel_lock(channel_id):
            try:
                await coro
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.error("[SYNC_FAILED] component=task operation=%s channel_id=%s reason=%s will_retry=false",
                          label, channel_id, exc)
                self.log.error("task", f"Background task '{label}' failed: {exc}",
                               detail=traceback.format_exc(limit=6))

    def spawn_channel(self, channel_id: int, coro, label: str = "task") -> asyncio.Task:
        """Like spawn(), but keeps work for one channel in order."""
        return self.spawn(self._run_channel_serial(int(channel_id), coro, label), label)

    # ------------------------------------------------------------------ monitor state
    def note_gateway_event(self, event_type: str, at: Optional[str] = None) -> None:
        with self._monitor_lock:
            self.last_gateway_event = {"type": event_type, "at": at or M.utc_now()}

    def note_received_message(self, message: MessageInfo) -> None:
        with self._monitor_lock:
            self.last_received_message = {
                "message_id": message.message_id,
                "channel_id": message.channel_id,
                "guild_id": message.guild_id,
                "author": self.log.redact(message.author_display_name or message.author_name),
                "content_preview": self.log.preview(self.log.redact(message.content)),
                "attachments": len(message.attachments),
                "at": M.utc_now(),
            }

    def claim_event(self, key: str, window: float = 5.0) -> bool:
        """True only for the first of two duplicate Discord events (raw + non-raw)."""
        now = time.monotonic()
        with self._monitor_lock:
            for stale in [item for item, seen in self._event_claims.items() if now - seen > 60.0]:
                self._event_claims.pop(stale, None)
            seen = self._event_claims.get(key)
            if seen is not None and now - seen < window:
                return False
            self._event_claims[key] = now
            return True

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ------------------------------------------------------------------ lifecycle
    async def on_ready(self, identity: Optional[BotIdentity]) -> None:
        if self.gateway is None:
            return
        self.connected = True
        self.bot_identity = identity
        if self.session_id is not None:
            # on_ready can fire again after a reconnect. Keep one session and do not run
            # startup catch-up a second time.
            self.log.sync(
                M.EVENT_BOT_RECONNECTED,
                f"Gateway ready again as {identity.username if identity else 'unknown'}; "
                f"session {self.session_id} kept",
            )
            return
        self.db.close_stale_sessions()
        self.session_id = self.db.start_session(
            identity.user_id if identity else None, identity.username if identity else None,
        )
        try:
            pruned = self.db.prune_history(self.settings.log_retention_days)
            log.info("Retention cleanup: %s", pruned)
        except Exception as exc:
            log.warning("Retention cleanup failed: %s", exc)
        await self.check_guilds()
        await self.startup_diagnostics()
        self.log.sync(
            M.EVENT_BOT_RECONNECTED,
            f"Bot connected as {identity.username if identity else 'unknown'} "
            f"(session {self.session_id}); restoring mappings",
            detail=f"source={self.runtime.source_guild_id} destination={self.runtime.dest_guild_id}",
        )
        if self.channel_manager is not None:
            try:
                count = await self.channel_manager.catch_up()
                if count:
                    self.log.sync(
                        M.EVENT_CHANNEL_REPLICATED,
                        f"Catch-up replicated {count} unmapped source ticket(s)",
                    )
            except Exception as exc:
                self.log.error("catch_up", f"Catch-up failed: {exc}", detail=traceback.format_exc(limit=5))
        if self.retry is not None:
            self.retry.start()
            self.retry.wake()

    async def on_disconnect(self, reason: str = "") -> None:
        if not self.connected:
            return
        self.connected = False
        self.log.sync(M.EVENT_BOT_DISCONNECTED, f"Bot disconnected from Discord. {reason}".strip())

    async def on_resumed(self) -> None:
        self.connected = True
        self.log.sync(M.EVENT_BOT_RECONNECTED, "Gateway session resumed after a disconnect")

    async def shutdown(self) -> None:
        if self.retry is not None:
            await self.retry.stop()
        if self._tasks:
            try:
                await asyncio.wait_for(self.drain(), timeout=5.0)
            except asyncio.TimeoutError:
                for task in list(self._tasks):
                    task.cancel()
                await asyncio.gather(*list(self._tasks), return_exceptions=True)
        if self.session_id is not None:
            self.db.end_session(self.session_id, status="stopped")
            self.session_id = None
        self.connected = False

    async def check_guilds(self) -> dict[str, Any]:
        """Verify both guilds and categories and persist the result in guild_config."""
        result: dict[str, Any] = {}
        if self.gateway is None:
            return result
        for role, guild_id, category_id in (
            ("source", self.runtime.source_guild_id, self.runtime.source_category_id),
            ("destination", self.runtime.dest_guild_id, self.runtime.dest_category_id),
        ):
            guild = None
            category = None
            try:
                guild = await self.gateway.get_guild(guild_id)
                if guild is not None:
                    category = await self.gateway.get_channel(guild_id, category_id)
            except Exception as exc:
                self.log.error("guild_check", f"Could not check {role} server {guild_id}: {exc}")
            ok = guild is not None and category is not None
            self.db.upsert_guild_config(
                role, guild_id, guild.name if guild else None, category_id,
                category.name if category else None, connected=ok,
            )
            if not ok:
                if guild is None:
                    message = (f"{role.capitalize()} server {guild_id} is not available to the bot "
                               f"(bot is not a member or the server ID is wrong).")
                else:
                    message = (f"{role.capitalize()} category {category_id} is not visible to the bot "
                               f"in server {guild.name} ({guild_id}). Check the category ID and "
                               f"the View Channels permission for the bot role.")
                self.log.error("guild_check", message)
            result[role] = {"guild_id": guild_id, "guild_name": guild.name if guild else None,
                            "category_id": category_id, "category_name": category.name if category else None,
                            "connected": ok}
        return result

    async def startup_diagnostics(self) -> None:
        """Log one line per startup check: guild membership, category permissions, effective
        IDs (database vs .env) and sync_enabled. Helps the owner see why nothing happens."""
        if self.gateway is None:
            return
        log.info("Startup check: intents requested = guilds, guild_messages, message_content, members")
        runtime = self.runtime
        sides = (
            ("source", runtime.source_guild_id, runtime.source_category_id,
             (("view_channel", "View Channels"),)),
            ("destination", runtime.dest_guild_id, runtime.dest_category_id, REQUIRED_PERMISSIONS),
        )
        for role, guild_id, category_id, required in sides:
            guild = None
            try:
                guild = await self.gateway.get_guild(guild_id)
            except Exception as exc:
                log.error("Startup check: could not read %s server %s: %s", role, guild_id, exc)
            if guild is None:
                message = (f"Startup check: bot is NOT a member of the {role} server {guild_id} "
                           f"(or the ID is wrong).")
                log.warning(message)
                self.log.error("guild_check", message)
            else:
                log.info("Startup check: bot is a member of %s server %s (%s)",
                         role, guild.name, guild_id)
            try:
                checks = await self.gateway.permissions(guild_id, category_id)
            except Exception as exc:
                checks = []
                log.error("Startup check: could not read %s category %s permissions: %s",
                          role, category_id, exc)
            by_name = {check.name: check for check in checks}
            missing = [label for key, label in required if not (by_name.get(key) and by_name[key].ok)]
            if not checks:
                message = (f"Startup check: {role} category {category_id} permissions not verified "
                           f"(category or server not reachable).")
                log.warning(message)
                self.log.error("guild_check", message)
            elif missing:
                message = (f"Startup check: {role} category {category_id} is missing permissions: "
                           f"{', '.join(missing)}.")
                log.warning(message)
                self.log.error("permissions", message)
            else:
                labels = ", ".join(label for _, label in required)
                log.info("Startup check: %s category %s permissions OK (%s)", role, category_id, labels)

        env_map = {
            "source_guild_id": self.settings.source_guild_id,
            "source_category_id": self.settings.source_category_id,
            "dest_guild_id": self.settings.dest_guild_id,
            "dest_category_id": self.settings.dest_category_id,
        }
        for key, env_value in env_map.items():
            db_value = getattr(runtime, key)
            if db_value != env_value:
                message = (f"Startup check: effective {key} differs from .env: database={db_value}, "
                           f".env={env_value}. The database value is used; edit it in Server "
                           f"Configuration or reset it to the .env value.")
                log.warning(message)
                self.log.error("config", message)
            else:
                log.info("Startup check: effective %s: database=%s .env=%s (match)",
                         key, db_value, env_value)

        if runtime.sync_enabled:
            log.info("Startup check: sync_enabled is ON")
        else:
            message = "Startup check: sync_enabled is OFF. No ticket will be replicated until you turn it on in Advanced Settings."
            log.warning(message)
            self.log.error("config", message)

    # ------------------------------------------------------------------ event handlers
    async def handle_channel_created(self, channel: ChannelInfo) -> Optional[dict]:
        if self.channel_manager is None:
            return None
        return await self.channel_manager.handle_channel_created(channel)

    async def handle_channel_updated(self, before: ChannelInfo, after: ChannelInfo,
                                     overwrites_changed: bool = False) -> None:
        if self.channel_manager is not None:
            await self.channel_manager.handle_channel_updated(before, after, overwrites_changed)

    async def handle_channel_deleted(self, guild_id: int, channel_id: int) -> None:
        if self.channel_manager is not None:
            await self.channel_manager.handle_channel_deleted(guild_id, channel_id)

    async def handle_message(self, message: MessageInfo) -> Optional[dict]:
        if self.message_sync is None:
            return None
        return await self.message_sync.handle_message(message)

    async def handle_message_edit(self, guild_id: int, channel_id: int, message_id: int,
                                  content: str, embeds: Optional[list[dict]] = None) -> bool:
        if self.message_sync is None:
            return False
        return await self.message_sync.handle_edit(guild_id, channel_id, message_id, content, embeds)

    async def handle_message_delete(self, guild_id: int, channel_id: int, message_id: int) -> bool:
        if self.message_sync is None:
            return False
        return await self.message_sync.handle_delete(guild_id, channel_id, message_id)

    # ------------------------------------------------------------------ retries
    async def _retry_handler(self, event_type: str, payload: dict) -> None:
        if self.message_sync is not None and event_type in ("message", "edit", "delete"):
            await self.message_sync.retry_event(event_type, payload)
            return
        if self.channel_manager is not None and event_type in (
            "replicate_channel", "rename", "delete_channel"
        ):
            await self.channel_manager.retry_event(event_type, payload)
            return
        raise GatewayError(f"Unknown retry event type: {event_type}")

    async def retry_failed_for_mapping(self, mapping_id: int) -> int:
        mapping = self.db.get_channel_mapping(int(mapping_id))
        if mapping is None:
            raise ValueError("Ticket mapping not found.")
        count = self.db.retry_events_for_mapping(int(mapping_id))
        if self.retry is not None:
            self.retry.wake()
        self.log.sync(
            M.EVENT_RETRY_EXECUTED,
            f"Manual retry requested for ticket #{mapping['source_channel_name']} ({count} queued event(s))",
            channel_mapping_id=mapping["id"], source_channel_id=mapping["source_channel_id"],
            dest_channel_id=mapping["dest_channel_id"],
        )
        return count

    # ------------------------------------------------------------------ live test ticket
    async def send_test_ticket(self, name: Optional[str] = None) -> dict[str, Any]:
        """Create a test ticket in the source category, verify replication into the destination,
        then delete both channels so the owner can test live sync in one click."""
        if self.gateway is None:
            raise TestTicketError(
                "The bot is not running in this process. Start python run.py without --dashboard-only.")
        if self.channel_manager is None or self.message_sync is None:
            raise TestTicketError("The bot is not ready. Start python run.py so the bot can connect.")
        if not self.runtime.sync_enabled:
            raise TestTicketError("Synchronization is turned off in Advanced Settings.")
        base = name or f"test-ticket-{secrets.token_hex(2)}"
        ticket_name = "".join(ch for ch in str(base).strip().lower()
                              if ch.isalnum() or ch in "-_")[:95] or f"test-ticket-{secrets.token_hex(2)}"
        if "rgb" in ticket_name:
            raise TestTicketError("Choose a test name without 'rgb' so the rgb trigger cannot fire.")

        source_guild = self.runtime.source_guild_id
        source_category = self.runtime.source_category_id
        dest_guild = self.runtime.dest_guild_id
        dest_category = self.runtime.dest_category_id
        channel = None
        mapping: Optional[dict] = None
        cleaned = False
        try:
            try:
                channel = await self.gateway.create_source_channel(
                    source_guild, source_category, ticket_name)
            except Exception as exc:
                raise TestTicketError(f"Could not create the source test channel: {exc}") from exc
            mapping = await self.channel_manager.replicate_source_channel(
                channel, enqueue_on_failure=False)
            dest_channel_id = mapping.get("dest_channel_id") if mapping else None
            dest_ok = False
            messages = 0
            if mapping is not None and mapping["status"] == M.MAPPING_ACTIVE and dest_channel_id is not None:
                dest_channel = await self.gateway.get_channel(dest_guild, dest_channel_id)
                dest_ok = (dest_channel is not None and dest_channel.guild_id == dest_guild
                           and dest_channel.category_id == dest_category)
                messages = len(self.db.list_message_mappings(
                    channel_mapping_id=mapping["id"], limit=100))
            verified = mapping is not None and dest_ok
            cleaned = await self._cleanup_test_ticket(source_guild, channel.channel_id, mapping)
            if not verified:
                reason = ("the destination channel was not created"
                          if mapping is None or dest_channel_id is None
                          else "the destination channel could not be verified")
                ids = {"channel_mapping_id": mapping["id"] if mapping else None,
                       "source_channel_id": channel.channel_id, "dest_channel_id": dest_channel_id}
                self.log.error("test_ticket", f"Test ticket #{ticket_name} failed verification: {reason}",
                               channel_mapping_id=ids["channel_mapping_id"])
                self.log.sync(M.EVENT_SYNC_FAILED,
                              f"Panel test ticket #{ticket_name} failed verification: {reason}", **ids)
                suffix = "" if cleaned else " Cleanup may be incomplete; check the source category."
                raise TestTicketError(f"Test ticket #{ticket_name} failed verification: {reason}.{suffix}")
            self.log.sync(
                M.EVENT_TICKET_SETUP,
                f"Panel test ticket #{ticket_name} verified: destination channel {dest_channel_id}, "
                f"{messages} synced message record(s); both channels deleted",
                channel_mapping_id=mapping["id"], source_channel_id=channel.channel_id,
                dest_channel_id=dest_channel_id,
            )
            return {
                "ok": True, "name": ticket_name,
                "source_channel_id": channel.channel_id, "dest_channel_id": dest_channel_id,
                "mapping_id": mapping["id"], "messages": messages, "cleaned_up": cleaned,
                "message": (f"Test ticket #{ticket_name} replicated to destination channel "
                            f"{dest_channel_id} and both channels were deleted."),
            }
        except TestTicketError:
            raise
        except Exception as exc:
            if channel is not None and not cleaned:
                cleaned = await self._cleanup_test_ticket(source_guild, channel.channel_id, mapping)
            self.log.error("test_ticket", f"Test ticket #{ticket_name} failed: {exc}",
                           detail=traceback.format_exc(limit=4),
                           channel_mapping_id=mapping["id"] if mapping else None)
            suffix = "" if cleaned else " Cleanup may be incomplete; check the source category."
            raise TestTicketError(f"Test ticket #{ticket_name} failed: {exc}.{suffix}") from exc

    async def _cleanup_test_ticket(self, source_guild_id: int, source_channel_id: int,
                                   mapping: Optional[dict]) -> bool:
        """Delete the test channels. Mapping is closed first so delete events are ignored."""
        ok = True
        dest_guild_id = self.runtime.dest_guild_id
        dest_channel_id = mapping.get("dest_channel_id") if mapping else None
        mapping_id = mapping["id"] if mapping else None
        if mapping is not None:
            try:
                self.db.set_mapping_status(mapping["id"], M.MAPPING_DELETED_SOURCE, error=None)
                self.db.cancel_events_for_mapping(mapping["id"])
            except Exception as exc:
                log.debug("Could not close test ticket mapping before cleanup: %s", exc)
        if dest_channel_id is not None:
            try:
                await self.gateway.delete_channel(dest_guild_id, dest_channel_id)
            except Exception as exc:
                ok = False
                self.log.error("test_ticket",
                               f"Could not delete destination test channel {dest_channel_id}: {exc}",
                               channel_mapping_id=mapping_id)
        try:
            await self.gateway.delete_channel(source_guild_id, source_channel_id)
        except Exception as exc:
            ok = False
            self.log.error("test_ticket",
                           f"Could not delete source test channel {source_channel_id}: {exc}",
                           channel_mapping_id=mapping_id)
        if mapping is not None:
            label = mapping.get("source_channel_name") or "test-ticket"
            text = (f"Test ticket #{label} cleaned up: source channel {source_channel_id} and "
                    f"destination channel {dest_channel_id} deleted") if ok else (
                    f"Test ticket #{label} cleanup incomplete (source {source_channel_id}, "
                    f"destination {dest_channel_id})")
            try:
                self.log.sync(M.EVENT_CHANNEL_DELETED, text, channel_mapping_id=mapping_id,
                              source_channel_id=source_channel_id, dest_channel_id=dest_channel_id)
            except Exception:
                log.debug("Could not write test ticket cleanup log", exc_info=True)
        else:
            log.info("Test ticket source channel %s deleted", source_channel_id)
        return ok

    # ------------------------------------------------------------------ owner reply
    async def panel_owner_reply(self, mapping_id: int, content: str,
                                reply_to_message_id: Optional[int] = None) -> dict:
        row = await self.owner_reply.send_panel_reply(mapping_id, content, reply_to_message_id)
        self.bus.publish({"type": "message", "message": row})
        return row

    # ------------------------------------------------------------------ status
    async def _side_status(self) -> tuple[Optional[BotIdentity], dict[str, Any]]:
        identity = self.bot_identity
        if identity is None and self.gateway is not None:
            try:
                identity = await self.gateway.bot_identity()
            except Exception:
                identity = None
        configs = self.db.get_guild_configs()
        sides: dict[str, Any] = {}
        for role, guild_id, category_id in (
            ("source", self.runtime.source_guild_id, self.runtime.source_category_id),
            ("destination", self.runtime.dest_guild_id, self.runtime.dest_category_id),
        ):
            info: dict[str, Any] = {
                "role": role, "guild_id": guild_id, "category_id": category_id,
                "guild_name": (configs.get(role) or {}).get("guild_name"),
                "category_name": (configs.get(role) or {}).get("category_name"),
                "connected": False, "permissions": [], "missing_permissions": [],
            }
            guild = None
            category = None
            if self.gateway is not None:
                try:
                    guild = await self.gateway.get_guild(guild_id)
                    if guild is not None:
                        category = await self.gateway.get_channel(guild_id, category_id)
                except Exception as exc:
                    info["error"] = str(exc)
            if guild is not None:
                info["guild_name"] = guild.name
            if category is not None:
                info["category_name"] = category.name
            info["connected"] = guild is not None and category is not None
            checks = []
            if self.gateway is not None and guild is not None:
                try:
                    raw = await self.gateway.permissions(guild_id, category_id)
                    by_name = {check.name: check for check in raw}
                    for key, label in REQUIRED_PERMISSIONS:
                        check = by_name.get(key)
                        checks.append({
                            "name": key, "label": label,
                            "ok": bool(check.ok) if check else False,
                            "detail": check.detail if check else "Not reported by Discord.",
                        })
                except Exception as exc:
                    info["error"] = str(exc)
            if not checks:
                checks = [{"name": key, "label": label, "ok": False,
                           "detail": "Bot is not connected." if self.gateway is not None
                           else "Bot is not running in this process."}
                          for key, label in REQUIRED_PERMISSIONS]
            info["permissions"] = checks
            info["missing_permissions"] = [c["label"] for c in checks if not c["ok"]]
            sides[role] = info
        return identity, sides

    @staticmethod
    def _console_tag(event_type: str) -> str:
        return {
            M.EVENT_BOT_RECONNECTED: "CONNECTED",
            M.EVENT_BOT_DISCONNECTED: "CONNECTED",
            M.EVENT_TICKET_DETECTED: "TICKET",
            M.EVENT_CHANNEL_REPLICATED: "SYNC",
            M.EVENT_CHANNEL_UPDATED: "SYNC",
            M.EVENT_CHANNEL_DELETED: "SYNC",
            M.EVENT_CHANNEL_SKIPPED: "TICKET",
            M.EVENT_TICKET_SETUP: "SYNC",
            M.EVENT_TRIGGER_EXECUTED: "SYNC",
            M.EVENT_TRIGGER_SKIPPED: "SYNC",
            M.EVENT_MESSAGE_SYNCHRONIZED: "MESSAGE",
            M.EVENT_MESSAGE_EDITED: "MESSAGE",
            M.EVENT_MESSAGE_DELETED: "MESSAGE",
            M.EVENT_OWNER_REPLY: "OWNER",
            M.EVENT_DUPLICATE_PREVENTED: "SYNC",
            M.EVENT_RETRY_EXECUTED: "SYNC",
            M.EVENT_SYNC_FAILED: "ERROR",
        }.get(event_type, "GATEWAY")

    async def monitor_status(self) -> dict[str, Any]:
        """Live connection data for the Real-Time Connection Monitor page."""
        identity, sides = await self._side_status()
        if self.gateway is not None:
            try:
                gateway_status = await self.gateway.connection_status()
            except Exception as exc:
                gateway_status = {
                    "connected": False, "heartbeat_status": "error", "latency_ms": None,
                    "last_event_type": None, "last_event_at": None, "intents": {},
                    "error": str(exc),
                }
        else:
            gateway_status = {
                "connected": False, "heartbeat_status": "dashboard_only", "latency_ms": None,
                "last_event_type": None, "last_event_at": None, "intents": {},
            }
        for side in (sides["source"], sides["destination"]):
            side["category_access"] = bool(
                side["connected"] and "View Channels" not in side["missing_permissions"])
        latest_ticket = self.db.get_latest_channel_mapping()
        latest_message_row = self.db.list_message_mappings(limit=1)
        latest_error = self.db.list_error_logs(limit=1)
        failed_logs = self.db.list_sync_logs(event_type=M.EVENT_SYNC_FAILED, limit=1)
        logs = self.db.list_sync_logs(limit=80)
        console = [
            {"id": row["id"], "tag": self._console_tag(row["event_type"]),
             "event_type": row["event_type"], "level": row["level"],
             "message": row["message"], "created_at": row["created_at"],
             "channel_mapping_id": row["channel_mapping_id"]}
            for row in reversed(logs)
        ]
        with self._monitor_lock:
            last_gateway_event = dict(self.last_gateway_event) if self.last_gateway_event else None
            last_message = dict(self.last_received_message) if self.last_received_message else None
        if last_gateway_event is None:
            last_gateway_event = {"type": gateway_status.get("last_event_type"),
                                  "at": gateway_status.get("last_event_at")}
        if last_message is None:
            if latest_message_row:
                row = latest_message_row[0]
                last_message = {
                    "message_id": row.get("source_message_id") or row.get("dest_message_id"),
                    "channel_id": row.get("source_channel_id"),
                    "author": row.get("sender_name"),
                    "content_preview": row.get("content_preview"),
                    "attachments": 0, "at": row.get("created_at"),
                }
            else:
                last_message = None
        last_error = latest_error[0] if latest_error else (failed_logs[0] if failed_logs else None)
        return {
            "bot": {
                "connected": bool(self.connected),
                "username": identity.username if identity else None,
                "user_id": identity.user_id if identity else None,
                "avatar_url": identity.avatar_url if identity else None,
                "dashboard_only": self.gateway is None,
                "session_id": self.session_id,
            },
            "gateway": gateway_status,
            "source": sides["source"],
            "destination": sides["destination"],
            "last_received_event": last_gateway_event,
            "last_received_message": last_message,
            "last_synchronized_ticket": latest_ticket,
            "last_sync_error": last_error,
            "last_failed_sync": failed_logs[0] if failed_logs else None,
            "console": console,
        }

    async def auth_status(self) -> dict[str, Any]:
        identity, sides = await self._side_status()
        latest = self.db.get_latest_session()
        health = self.db.get_setting("last_successful_sync_at")
        image = self.images.generate(
            "status", f"Bot {'connected' if self.connected else 'disconnected'}",
            f"{identity.username if identity else 'No bot session'} • "
            f"Source {'online' if sides['source']['connected'] else 'offline'} • "
            f"Destination {'online' if sides['destination']['connected'] else 'offline'}",
            status="connected" if self.connected else "disconnected",
            metrics={
                "Tickets": self.db.get_stats()["active_tickets"],
                "Messages": self.db.get_stats()["synchronized_messages"],
            },
        )
        return {
            "bot": {
                "connected": bool(self.connected),
                "username": identity.username if identity else None,
                "user_id": identity.user_id if identity else None,
                "avatar_url": identity.avatar_url if identity else None,
                "session_id": self.session_id,
                "last_session_status": latest["status"] if latest else None,
                "dashboard_only": self.gateway is None,
            },
            "source": sides["source"],
            "destination": sides["destination"],
            "required_permissions": [label for _, label in REQUIRED_PERMISSIONS],
            "last_successful_sync_at": health,
            "status_image": f"/api/images/{image.name}",
        }
