import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

import discord
from discord.ext import commands

import cogs.runtime_cog as runtime
from utils.admin_alerts import create_admin_alert_card, send_admin_alert
from utils.security import SecretRedactionFilter


intents = discord.Intents.default()
intents.voice_states = True
intents.members = True
intents.message_content = True

VOICE_RECONNECT_WATCHDOG_INTERVAL_SECONDS = 60
HEARTBEAT_INTERVAL_SECONDS = 60
DOWNTIME_ALERT_THRESHOLD_SECONDS = 90
WIB_TIMEZONE = timezone(timedelta(hours=7))


def configure_logging():
    data_dir = Path(__file__).resolve().parent / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "bot.log"
    handler = next(
        (
            existing
            for existing in logging.getLogger().handlers
            if isinstance(existing, RotatingFileHandler)
            and Path(getattr(existing, "baseFilename", "")) == log_path
        ),
        None,
    )
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    if handler is None:
        handler = RotatingFileHandler(
            log_path,
            maxBytes=1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s: %(message)s")
        )
        root_logger.addHandler(handler)
    if not any(isinstance(item, SecretRedactionFilter) for item in handler.filters):
        handler.addFilter(SecretRedactionFilter())
    logging.info("Webtoon Radar startup initialized.")


class WebtoonRadarBot(commands.Bot):
    async def setup_hook(self):
        for extension in runtime.COG_EXTENSIONS:
            await self.load_extension(extension)


bot = WebtoonRadarBot(command_prefix="!", intents=intents)
client = bot
runtime.WebtoonRadarBot = WebtoonRadarBot
runtime.bot = bot
runtime.client = bot
runtime.tree = bot.tree
runtime.intents = intents
async def restore_voice_connection_if_needed():
    try:
        state = runtime.load_state()
    except (OSError, json.JSONDecodeError):
        logging.warning(
            "Could not read saved voice channel for the reconnect watchdog.",
            exc_info=True,
        )
        return

    if (
        not isinstance(state, dict)
        or state.get("target_voice_channel_id") is None
    ):
        return
    if any(voice_client.is_connected() for voice_client in bot.voice_clients):
        return

    admin_cog = bot.get_cog("AdminCog")
    if admin_cog is None:
        admin_cog = runtime._compatibility_admin_cog
    if admin_cog is None:
        return

    restore_task = runtime.voice_restore_task
    if restore_task is not None and not restore_task.done():
        return

    runtime.voice_restore_task = asyncio.create_task(
        admin_cog.restore_saved_voice_connection()
    )
    await runtime.voice_restore_task


async def voice_reconnect_watchdog():
    while not bot.is_closed():
        await asyncio.sleep(VOICE_RECONNECT_WATCHDOG_INTERVAL_SECONDS)
        if bot.is_closed():
            return
        await restore_voice_connection_if_needed()


def format_downtime_duration(seconds):
    remaining = int(seconds)
    days, remaining = divmod(remaining, 86400)
    hours, remaining = divmod(remaining, 3600)
    minutes, seconds = divmod(remaining, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds or not parts:
        parts.append(f"{seconds}s")
    return " ".join(parts)


async def send_downtime_recovery_alert(bot_instance):
    try:
        state = runtime.load_state()
    except (OSError, ValueError):
        logging.warning(
            "Could not read the previous heartbeat from state.json.",
            exc_info=True,
        )
        return

    heartbeat = state.get("last_heartbeat_ts")
    if not isinstance(heartbeat, str) or not heartbeat.strip():
        return
    try:
        last_seen = datetime.fromisoformat(
            heartbeat.strip().replace("Z", "+00:00")
        )
    except ValueError:
        logging.warning("Ignoring invalid last_heartbeat_ts in state.json.")
        return
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    last_seen = last_seen.astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    downtime_seconds = (now - last_seen).total_seconds()
    if downtime_seconds <= DOWNTIME_ALERT_THRESHOLD_SECONDS:
        return

    container = create_admin_alert_card(
        "Unexpected Downtime Recovery",
        [
            (
                "Last Seen Alive (WIB)",
                last_seen.astimezone(WIB_TIMEZONE).strftime(
                    "%Y-%m-%d %H:%M:%S WIB"
                ),
            ),
            (
                "Estimated Downtime Duration",
                format_downtime_duration(downtime_seconds),
            ),
        ],
        runtime.PROJECT_ROOT / "data" / "bot.log",
    )
    await send_admin_alert(bot_instance, container)


async def heartbeat_loop(bot_instance):
    while not bot_instance.is_closed():
        try:
            state = runtime.load_state()
            state["last_heartbeat_ts"] = datetime.now(
                timezone.utc
            ).isoformat()
            runtime.save_state(state)
        except (OSError, TypeError, ValueError):
            logging.exception("Could not save the bot heartbeat.")
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)


@bot.event
async def on_ready():
    is_first_ready = runtime.startup_was_instant_restart is None
    if is_first_ready:
        runtime.startup_was_instant_restart = (
            runtime.RESTART_NOTIFY_PATH.exists()
        )

    logging.info("Logged in as %s", bot.user)

    if is_first_ready:
        await send_downtime_recovery_alert(bot)

    admin_cog = bot.get_cog("AdminCog")
    if admin_cog is None:
        admin_cog = runtime._compatibility_admin_cog

    if is_first_ready:
        if admin_cog is not None:
            await admin_cog.restore_saved_activity()

    if runtime.voice_restore_task is None or runtime.voice_restore_task.done():
        if admin_cog is not None:
            runtime.voice_restore_task = asyncio.create_task(
                admin_cog.restore_saved_voice_connection()
            )
    if (
        runtime.voice_watchdog_task is None
        or runtime.voice_watchdog_task.done()
    ):
        runtime.voice_watchdog_task = asyncio.create_task(
            voice_reconnect_watchdog()
        )
    if runtime.heartbeat_task is None or runtime.heartbeat_task.done():
        runtime.heartbeat_task = asyncio.create_task(heartbeat_loop(bot))

    if not runtime.commands_synced:
        await bot.tree.sync()
        runtime.commands_synced = True

    if runtime.RESTART_NOTIFY_PATH.exists():
        try:
            restart_context = json.loads(
                runtime.RESTART_NOTIFY_PATH.read_text(encoding="utf-8")
            )
            runtime.RESTART_NOTIFY_PATH.unlink()
            user_id = int(restart_context["user_id"])
            wake_up_message = (
                f"<@{user_id}>, Webtoon Radar is back online and ready "
                "to check tracked series and creator updates."
            )
            application_id = restart_context.get("application_id")
            interaction_token = restart_context.get("interaction_token")
            if application_id and interaction_token:
                webhook = discord.Webhook.partial(
                    id=int(application_id),
                    token=interaction_token,
                    client=bot,
                )
                await webhook.edit_message(
                    "@original",
                    content=wake_up_message,
                )
            else:
                logging.warning(
                    "Restart notification has no interaction token; "
                    "sending the wake-up message by private DM."
                )
                user = bot.get_user(user_id)
                if user is None:
                    user = await bot.fetch_user(user_id)
                await user.send(wake_up_message)
        except (
            discord.DiscordException,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            json.JSONDecodeError,
        ):
            logging.warning(
                "Could not send the restart wake-up message.",
                exc_info=True,
            )


def main():
    configure_logging()
    runtime.load_config_from_environment()
    bot.run(os.environ["DISCORD_BOT_TOKEN"])


if __name__ != "__main__":
    runtime.main = main
    runtime.on_ready = on_ready
    runtime.restore_voice_connection_if_needed = (
        restore_voice_connection_if_needed
    )
    runtime.voice_reconnect_watchdog = voice_reconnect_watchdog
    runtime.send_downtime_recovery_alert = send_downtime_recovery_alert
    runtime.heartbeat_loop = heartbeat_loop
    runtime.bind_compatibility_api(bot)
    sys.modules[__name__] = runtime
else:
    runtime.main = main
    runtime.on_ready = on_ready
    runtime.restore_voice_connection_if_needed = (
        restore_voice_connection_if_needed
    )
    runtime.voice_reconnect_watchdog = voice_reconnect_watchdog
    configure_logging()
    main()
