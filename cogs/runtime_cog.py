import asyncio
import functools
import logging
import os
import sys
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from scripts.monitor import load_state, save_state


VOICE_RECONNECT_WATCHDOG_INTERVAL_SECONDS = 60
APPLICATION_ASSET_CACHE_TTL_SECONDS = 300
ALLOWED_ROLE_IDS: set[int] = set()
OWNER_ROLE_IDS: set[int] = set()
PROJECT_ROOT = Path(__file__).resolve().parent.parent
target_voice_channel_id = None
startup_was_instant_restart = None
voice_restore_task = None
voice_watchdog_task = None
voice_connection_lock = asyncio.Lock()
voice_keepalive_task = None
voice_keepalive_client = None
voice_reconnect_task = None
heartbeat_task = None
voice_channel_was_occupied = False
voice_alert_last_sent_monotonic = None
voice_alert_tasks = set()
STARTUP_DEFAULT_ACTIVITY_TYPE = "watching"
STARTUP_DEFAULT_ACTIVITY_TEXT = "Tracking WEBTOON updates"
RESTART_NOTIFY_PATH = PROJECT_ROOT / ".restart_notify.json"
COG_EXTENSIONS = (
    "cogs.runtime_cog",
    "cogs.admin_cog",
    "cogs.tracker_cog",
)
bot = None
client = None
tree = None
intents = None
commands_synced = False
_compatibility_admin_cog = None


def load_config_from_environment():
    global ALLOWED_ROLE_IDS, OWNER_ROLE_IDS
    load_dotenv(override=True)
    owner_role_ids = [
        role_id.strip()
        for role_id in os.getenv("OWNER_ROLE_ID", "").split(",")
        if role_id.strip()
    ]
    if any(
        not role_id.isdigit() for role_id in owner_role_ids
    ):
        raise RuntimeError(
            "OWNER_ROLE_ID must contain only numeric Discord role IDs."
        )
    OWNER_ROLE_IDS = {int(role_id) for role_id in owner_role_ids}

    if not os.getenv("DISCORD_BOT_TOKEN", "").strip():
        raise RuntimeError("DISCORD_BOT_TOKEN is not configured in .env.")

    admin_role_ids = (
        os.getenv("ADMIN_ROLE_ID", "").strip()
        or os.getenv("ADMIN_ROLE_IDS", "")
    )
    ALLOWED_ROLE_IDS = {
        int(role_id.strip())
        for role_id in admin_role_ids.split(",")
        if role_id.strip().isdigit()
    }
    if not ALLOWED_ROLE_IDS:
        raise RuntimeError(
            "ADMIN_ROLE_ID or ADMIN_ROLE_IDS must contain at least one "
            "numeric Discord role ID."
        )


class RuntimeCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_raw_message_delete(
        self,
        payload: discord.RawMessageDeleteEvent,
    ):
        if payload.guild_id is None:
            return

        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return

        thread = guild.get_thread(payload.message_id)
        if thread is None:
            try:
                thread = await guild.fetch_channel(payload.message_id)
            except discord.NotFound:
                return
            except discord.HTTPException:
                logging.warning(
                    "Could not check for a thread attached to deleted "
                    "message %s.",
                    payload.message_id,
                    exc_info=True,
                )
                return

        if not isinstance(thread, discord.Thread):
            return

        try:
            await thread.delete(reason="Parent message deleted")
        except discord.NotFound:
            return
        except discord.HTTPException:
            logging.warning(
                "Could not delete thread %s after its parent message "
                "was deleted.",
                thread.id,
                exc_info=True,
            )


class _CommandCompatibilityProxy:
    def __init__(self, command, cog):
        self._command = command
        self.callback = functools.partial(command.callback, cog)

    def __getattr__(self, name):
        return getattr(self._command, name)


class _AdminGroupCompatibilityProxy:
    def __init__(self, group, cog):
        self._group = group
        self._cog = cog

    def get_command(self, name):
        command = self._group.get_command(name)
        if command is not None:
            return _CommandCompatibilityProxy(command, self._cog)
        return None

    def __getattr__(self, name):
        command = self.get_command(name)
        if command is not None:
            return command
        return getattr(self._group, name)


def bind_compatibility_api(bot):
    global _compatibility_admin_cog, client, tree, intents
    from cogs.admin_cog import AdminCog, update_voice_target_state

    client = bot
    tree = bot.tree
    intents = bot.intents
    _compatibility_admin_cog = AdminCog(bot)

    for command in _compatibility_admin_cog.get_app_commands():
        if isinstance(command, app_commands.Group):
            if command.name == "admin":
                for subcommand in command.commands:
                    globals()[subcommand.name] = _CommandCompatibilityProxy(
                        subcommand,
                        _compatibility_admin_cog,
                    )
                    if subcommand.name == "activity":
                        autocomplete = subcommand._params[
                            "image_asset"
                        ].autocomplete
                        globals()[
                            "activity_image_asset_autocomplete"
                        ] = functools.partial(
                            autocomplete,
                            _compatibility_admin_cog,
                        )
                globals()["admin"] = _AdminGroupCompatibilityProxy(
                    command,
                    _compatibility_admin_cog,
                )
            continue

        globals()[command.name] = _CommandCompatibilityProxy(
            command,
            _compatibility_admin_cog,
        )

    globals().update(
        {
            "AdminCog": AdminCog,
            "update_voice_target_state": update_voice_target_state,
            "load_config_from_environment": load_config_from_environment,
            "load_state": load_state,
            "save_state": save_state,
        }
    )


async def setup(bot):
    global client, tree, intents
    client = bot
    tree = bot.tree
    intents = bot.intents
    load_config_from_environment()
    await bot.add_cog(RuntimeCog(bot))
