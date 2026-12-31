import asyncio
import importlib
import io
import json
import logging
import os
import platform
import re
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

import aiohttp
import discord
import psutil
from discord import app_commands
from discord.ext import commands

import cogs.runtime_cog as runtime
from utils.admin_alerts import create_admin_alert_card, send_admin_alert
from discord_utils import (
    reset_template as reset_saved_template,
    save_template,
    get_template,
)
from utils.components_v2 import warm_pillow_ping_card, warm_pillow_whois_card
from utils.security import redact_secrets
from utils.scrapers import translate_caption_to_english
from utils.tracker_registry import load_trackers

VOICE_REGION_FAILOVER_ORDER = ("japan", "hongkong", "india", None)
VOICE_ALERT_RATE_LIMIT_SECONDS = 600
WIB_TIMEZONE = timezone(timedelta(hours=7))
TEST_ALERT_CHOICES = [
    app_commands.Choice(
        name="Downtime Recovery",
        value="Downtime Recovery",
    ),
    app_commands.Choice(
        name="Voice Channel Reset / Timeout",
        value="Voice Channel Reset / Timeout",
    ),
]


def update_voice_target_state(channel_id):
    state = runtime.load_state()
    if channel_id is None:
        state.pop("target_voice_channel_id", None)
    else:
        state["target_voice_channel_id"] = int(channel_id)
    runtime.save_state(state)


async def force_disconnect_voice_client(guild):
    voice_client = guild.voice_client
    if voice_client is None:
        return
    try:
        await voice_client.disconnect(force=True)
    except (
        discord.DiscordException,
        asyncio.TimeoutError,
        OSError,
        RuntimeError,
    ):
        logging.debug(
            "Ignoring error while force-disconnecting an existing voice client.",
            exc_info=True,
        )


async def voice_keepalive_loop(voice_client):
    while voice_client.is_connected():
        await asyncio.sleep(15)
        if voice_client.is_connected():
            try:
                voice_client.send_audio_packet(b"\xf8\xff\xfe", encode=False)
            except (
                discord.DiscordException,
                OSError,
                RuntimeError,
            ):
                logging.warning(
                    "Could not send voice silence keepalive.",
                    exc_info=True,
                )


def start_voice_keepalive(voice_client):
    task = runtime.voice_keepalive_task
    if task is not None and not task.done():
        if runtime.voice_keepalive_client is voice_client:
            return
        task.cancel()

    runtime.voice_keepalive_client = voice_client
    runtime.voice_keepalive_task = asyncio.create_task(
        voice_keepalive_loop(voice_client)
    )


def update_saved_activity(
    enabled,
    activity_type,
    activity_text,
    activity_started_at=None,
    image_asset=None,
    streaming_url=None,
):
    state = runtime.load_state()
    state["activity_config"] = {
        "enabled": enabled,
        "type": activity_type,
        "text": activity_text,
    }
    if enabled and image_asset:
        state["activity_config"]["image_asset"] = image_asset
    if enabled and streaming_url:
        state["activity_config"]["streaming_url"] = streaming_url
    if enabled and activity_started_at is not None:
        state["activity_started_at"] = int(activity_started_at)
    else:
        state.pop("activity_started_at", None)
    state.pop("bot_activity", None)
    runtime.save_state(state)


def build_presence_activity(
    activity_type,
    activity_text,
    start_timestamp=None,
    image_asset=None,
    streaming_url=None,
):
    if activity_type == "custom":
        return discord.CustomActivity(name=activity_text)

    activity_types = {
        "playing": discord.ActivityType.playing,
        "watching": discord.ActivityType.watching,
        "listening": discord.ActivityType.listening,
        "streaming": discord.ActivityType.streaming,
    }
    try:
        discord_activity_type = activity_types[activity_type]
    except KeyError as error:
        raise ValueError(
            f"Unsupported saved activity type: {activity_type!r}"
        ) from error
    timestamps = (
        {"start": start_timestamp}
        if start_timestamp is not None
        else {}
    )
    assets = {"large_image": image_asset} if image_asset else {}
    activity_options = {
        "type": discord_activity_type,
        "name": activity_text,
        "timestamps": timestamps,
        "assets": assets,
    }
    if activity_type == "streaming":
        parsed_url = urlparse(streaming_url or "")
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            raise ValueError(
                "Streaming activity requires a valid HTTP or HTTPS URL."
            )
        activity_options["url"] = streaming_url
    return discord.Activity(
        **activity_options,
    )


def user_has_allowed_role(user):
    user_role_ids = {role.id for role in getattr(user, "roles", ())}
    return bool(user_role_ids.intersection(runtime.ALLOWED_ROLE_IDS))


TEMPLATE_CHOICE_NAMES = {
    "webtoon": "WEBTOON announcement",
    "instagram": "Instagram announcement",
}
TEMPLATE_MODAL_NAMES = {
    name: label.removesuffix(" announcement").removesuffix(" message")
    for name, label in TEMPLATE_CHOICE_NAMES.items()
}
TEMPLATE_CHOICES = [
    app_commands.Choice(name=label, value=name)
    for name, label in TEMPLATE_CHOICE_NAMES.items()
]

def split_template_choice(value):
    template_name, separator, raw_page = value.partition(":")
    if not separator:
        return template_name, 1
    if not raw_page.isdigit():
        raise ValueError(f"Invalid template page value: {value}")
    return template_name, int(raw_page)


def user_has_owner_role(user):
    return any(
        role.id in runtime.OWNER_ROLE_IDS
        for role in getattr(user, "roles", ())
    )


@app_commands.context_menu(name="Translate to English")
async def translate_message_to_english(
    interaction: discord.Interaction,
    message: discord.Message,
):
    text = (message.content or "").strip()
    if not text:
        await interaction.response.send_message(
            "🛋️ I couldn't find any message text to translate.",
            ephemeral=True,
        )
        return
    await interaction.response.defer(ephemeral=True)
    translated = await asyncio.to_thread(
        translate_caption_to_english,
        text,
    )
    if translated is None:
        response = (
            "🛋️ This message already looks English, or translation is "
            "temporarily unavailable."
        )
    else:
        response = f"🌐 English translation:\n{translated}"
    await interaction.followup.send(response[:1900], ephemeral=True)


def _component_text_display(message):
    flags = getattr(message, "flags", None)
    if not (getattr(flags, "value", 0) & (1 << 15)):
        return None, None
    layout = discord.ui.LayoutView.from_message(message, timeout=None)
    text_displays = [
        child
        for child in layout.walk_children()
        if isinstance(child, discord.ui.TextDisplay)
    ]
    if not text_displays:
        raise ValueError("This Components V2 message has no editable text block.")
    return layout, text_displays[0]


def get_message_edit_target(message):
    layout, text_display = _component_text_display(message)
    if text_display is not None:
        return "components_v2", text_display.content
    if message.embeds:
        return "embed", message.embeds[0].description or ""
    if message.content is not None:
        return "content", message.content
    raise ValueError("This bot message has no editable text.")


def _announcement_title(text):
    first_line = None
    for line in text.splitlines():
        line = line.strip()
        while line.startswith(">"):
            line = line[1:].lstrip()
        if not line:
            continue

        if first_line is None:
            first_line = line
        heading = re.match(r"^#{1,6}\s+(.+?)\s*#*$", line)
        if heading:
            return heading.group(1).strip("*_`~ ")

    if first_line is None:
        return None
    return re.sub(r"^#{1,6}\s+", "", first_line).strip("*_`~ ")


async def _attached_thread(message):
    thread = getattr(message, "thread", None)
    if thread is not None:
        return thread

    guild = getattr(message, "guild", None)
    if guild is None:
        guild = getattr(getattr(message, "channel", None), "guild", None)
    if guild is None:
        return None
    get_thread = getattr(guild, "get_thread", None)
    if callable(get_thread):
        thread = get_thread(message.id)
        if thread is not None:
            return thread
    fetch_channel = getattr(guild, "fetch_channel", None)
    if callable(fetch_channel):
        return await fetch_channel(message.id)
    return None


async def _rename_attached_thread(message, updated_text):
    title = _announcement_title(updated_text)
    if not title:
        return

    try:
        thread = await _attached_thread(message)
    except discord.HTTPException as error:
        logging.warning(
            "Could not find the discussion thread for message %s: %s",
            message.id,
            error,
        )
        return
    if thread is None or not callable(getattr(thread, "edit", None)):
        return

    prefix = ""
    for candidate in ("💬 Discussion: ", "Discussion: "):
        if getattr(thread, "name", "").startswith(candidate):
            prefix = candidate
            break
    max_title_length = 100 - len(prefix)
    new_name = f"{prefix}{title[:max_title_length].rstrip()}"
    if new_name == getattr(thread, "name", None):
        return

    try:
        await thread.edit(name=new_name)
    except discord.HTTPException as error:
        logging.warning(
            "Could not rename discussion thread %s after editing message %s: %s",
            getattr(thread, "id", "unknown"),
            message.id,
            error,
        )


async def edit_bot_message_text(message, content):
    target_type, _ = get_message_edit_target(message)
    if target_type == "components_v2":
        layout, text_display = _component_text_display(message)
        text_display.content = content

        def gallery_attachment_filenames(components):
            filenames = set()
            for component in components:
                if component.get("type") == 12:
                    for item in component.get("items", ()):
                        media_url = item.get("media", {}).get("url", "")
                        if media_url.startswith("attachment://"):
                            filenames.add(
                                media_url.removeprefix("attachment://")
                            )
                filenames.update(
                    gallery_attachment_filenames(
                        component.get("components", ())
                    )
                )
            return filenames

        attachment_filenames = {
            attachment.filename for attachment in message.attachments
        }
        required_filenames = gallery_attachment_filenames(
            layout.to_components()
        )
        missing_filenames = required_filenames - attachment_filenames
        if missing_filenames:
            raise ValueError(
                "Cannot restore gallery images because these message "
                "attachments are missing: "
                + ", ".join(sorted(missing_filenames))
            )

        rebuilt_files = []
        file_buffers = []
        try:
            for attachment in message.attachments:
                file_buffer = io.BytesIO(await attachment.read())
                file_buffers.append(file_buffer)
                rebuilt_files.append(
                    discord.File(
                        file_buffer,
                        filename=attachment.filename,
                        description=attachment.description,
                        spoiler=attachment.is_spoiler(),
                    )
                )
            edit_options = {"view": layout}
            if rebuilt_files:
                edit_options["attachments"] = rebuilt_files
            await message.edit(**edit_options)
        finally:
            for file in rebuilt_files:
                file.close()
            for file_buffer in file_buffers:
                file_buffer.close()
    elif target_type == "embed":
        embeds = [embed.copy() for embed in message.embeds]
        embeds[0].description = content
        await message.edit(embeds=embeds)
    else:
        await message.edit(content=content)
    await _rename_attached_thread(message, content)


class TemplateEditModal(discord.ui.Modal):
    def __init__(self, cog, template_name, page, current):
        self.cog = cog
        self.template_name = template_name
        self.page = page
        self.fields = {}
        super().__init__(
            title=f"Edit {TEMPLATE_MODAL_NAMES[template_name]}",
        )

        if template_name in {"webtoon", "instagram"}:
            self._add_input("header", "Header", current["header"], 4000)
            self._add_input(
                "footer",
                "Footer",
                current["footer"],
                4000,
                style=discord.TextStyle.paragraph,
            )
        else:
            description_key = (
                "body" if "body" in current else "description"
            )
            self._add_input("title", "Title", current["title"], 256)
            self._add_input(
                description_key,
                "Body / Description",
                current[description_key],
                4000,
                style=discord.TextStyle.paragraph,
            )

    def _add_input(
        self,
        key,
        label,
        value,
        max_length,
        style=discord.TextStyle.short,
    ):
        text_input = discord.ui.TextInput(
            label=label,
            default=value,
            required=True,
            max_length=max_length,
            style=style,
            custom_id=key,
        )
        self.fields[key] = text_input
        self.add_item(text_input)

    async def on_submit(self, interaction):
        if not user_has_owner_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ Template keys stay with the bot owners—this little edit is reserved for them.",
                ephemeral=True,
            )
            return
        try:
            save_template(
                self.template_name,
                self.page,
                **{
                    key: text_input.value
                    for key, text_input in self.fields.items()
                },
            )
        except (OSError, ValueError, KeyError):
            logging.exception(
                "Could not save the %s template.",
                self.template_name,
            )
            await interaction.response.send_message(
                "🛋️ I couldn't save that template just yet. Check the bot logs for the technical details.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"🛋️ The {TEMPLATE_CHOICE_NAMES[self.template_name]} template is freshly fluffed and saved.",
            ephemeral=True,
        )


class BotMessageEditModal(discord.ui.Modal):
    def __init__(self, message, current_text):
        self.message = message
        super().__init__(title="Edit Bot Message")
        self.new_text = discord.ui.TextInput(
            label="Message text",
            default=current_text,
            required=True,
            max_length=4000,
            style=discord.TextStyle.paragraph,
            custom_id="message_text",
        )
        self.add_item(self.new_text)

    async def on_submit(self, interaction):
        if not user_has_owner_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ Only bot owners can fluff up bot messages.",
                ephemeral=True,
            )
            return
        try:
            await edit_bot_message_text(
                self.message,
                self.new_text.value,
            )
        except ValueError as error:
            logging.warning(
                "Could not edit bot message %s: %s",
                self.message.id,
                error,
            )
            await interaction.response.send_message(
                f"🛋️ I couldn't edit that message: {redact_secrets(error)}",
                ephemeral=True,
            )
            return
        except (
            discord.Forbidden,
            discord.HTTPException,
            discord.NotFound,
        ):
            logging.exception(
                "Could not edit bot message %s.",
                self.message.id,
            )
            await interaction.response.send_message(
                "🛋️ I couldn't edit that message. Please check its type and my bot permissions.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "🛋️ All fluffed up—the bot message is updated.",
            ephemeral=True,
        )


class AdminCog(commands.Cog):
    admin = app_commands.Group(
        name="admin",
        description="Manage Webtoon Radar.",
        default_permissions=discord.Permissions(administrator=True),
    )

    def __init__(self, bot):
        self.bot = bot
        self.started_at = time.monotonic()
        self.persistent_views = []
        self._application_assets_cache = None
        self._application_assets_cache_at = 0.0
        self._application_assets_lock = asyncio.Lock()
        self.edit_message_context_menu = None
        self.translate_message_context_menu = None

    async def _send_voice_alert(self, title, description):
        now_monotonic = time.monotonic()
        last_sent = runtime.voice_alert_last_sent_monotonic
        if (
            last_sent is not None
            and now_monotonic - last_sent < VOICE_ALERT_RATE_LIMIT_SECONDS
        ):
            return

        runtime.voice_alert_last_sent_monotonic = now_monotonic
        timestamp = datetime.now(timezone.utc).astimezone(WIB_TIMEZONE)
        container = create_admin_alert_card(
            title,
            [
                ("Event", description),
                (
                    "Timestamp (WIB)",
                    timestamp.strftime("%Y-%m-%d %H:%M:%S WIB"),
                ),
            ],
            runtime.PROJECT_ROOT / "data" / "bot.log",
        )
        await send_admin_alert(self.bot, container)

    def _queue_voice_alert(self, title, description):
        task = asyncio.create_task(
            self._send_voice_alert(title, description)
        )
        runtime.voice_alert_tasks.add(task)

        def finish_alert(completed_task):
            runtime.voice_alert_tasks.discard(completed_task)
            if completed_task.cancelled():
                return
            error = completed_task.exception()
            if error is not None:
                logging.error(
                    "Voice alert task failed.",
                    exc_info=(type(error), error, error.__traceback__),
                )

        task.add_done_callback(finish_alert)

    async def cog_load(self):
        self.register_context_menu()

    def register_context_menu(self):
        if self.edit_message_context_menu is None:
            self.edit_message_context_menu = app_commands.ContextMenu(
                name="Edit Bot Message",
                callback=self.edit_bot_message_context,
            )
            self.bot.tree.add_command(self.edit_message_context_menu)
        if self.translate_message_context_menu is None:
            self.translate_message_context_menu = (
                translate_message_to_english
            )
            self.bot.tree.add_command(
                self.translate_message_context_menu
            )

    async def cog_unload(self):
        for view in self.persistent_views:
            view.stop()
        self.persistent_views.clear()
        if self.edit_message_context_menu is not None:
            self.bot.tree.remove_command(
                self.edit_message_context_menu.name,
                type=discord.AppCommandType.message,
            )
        if self.translate_message_context_menu is not None:
            self.bot.tree.remove_command(
                self.translate_message_context_menu.name,
                type=discord.AppCommandType.message,
            )

    @admin.command(name="restart", description="Hot-reload the bot modules.")
    @app_commands.default_permissions(administrator=True)
    async def restart(self, interaction: discord.Interaction):
        if not user_has_owner_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ This hot-reload button is reserved for my owner.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        state_names = (
            "startup_was_instant_restart",
            "voice_restore_task",
            "voice_watchdog_task",
            "target_voice_channel_id",
            "OWNER_ROLE_IDS",
            "ALLOWED_ROLE_IDS",
            "commands_synced",
        )
        preserved_state = {name: getattr(runtime, name) for name in state_names}
        try:
            runtime.load_dotenv(override=True)
            for extension in runtime.COG_EXTENSIONS:
                await self.bot.reload_extension(extension)

            refreshed_runtime = importlib.import_module("cogs.runtime_cog")
            for name, value in preserved_state.items():
                setattr(refreshed_runtime, name, value)
            refreshed_runtime.bot = self.bot
            refreshed_runtime.client = self.bot
            refreshed_runtime.tree = self.bot.tree
            refreshed_runtime.intents = self.bot.intents

            admin_cog = self.bot.get_cog("AdminCog")
            if admin_cog is None:
                raise RuntimeError("The AdminCog extension did not reload.")
            await self.bot.tree.sync()
            refreshed_runtime.commands_synced = True
        except (commands.ExtensionError, discord.HTTPException, RuntimeError):
            logging.exception("Could not hot-reload the bot extensions.")
            await interaction.edit_original_response(
                content="🛋️ I couldn't finish the hot reload. Check the bot logs for the technical details."
            )
            return

        await interaction.edit_original_response(
            content=(
                "🛋️ Fluffed the pillows! Hot reload complete—same cozy spot, "
                "same connection, no dropped series."
            )
        )

    @admin.command(name="hard_restart", description="Fully restart the bot process.")
    @app_commands.default_permissions(administrator=True)
    async def hard_restart(self, interaction: discord.Interaction):
        if not user_has_owner_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ A full-process restart is tucked away for my owner.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "🛋️ Tucking in for a quick nap and hopping right back on the reading couch...",
            ephemeral=True,
        )
        runtime.RESTART_NOTIFY_PATH.write_text(
            json.dumps(
                {
                    "user_id": interaction.user.id,
                    "application_id": interaction.application_id,
                    "interaction_token": interaction.token,
                }
            ),
            encoding="utf-8",
        )
        await self.bot.close()
        os.execv(sys.executable, [sys.executable] + sys.argv)

    @app_commands.command(
        name="ping",
        description="Check Gateway and live Discord API latency.",
    )
    async def ping(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        started = time.perf_counter()
        api_latency = None
        try:
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get("https://discord.com/api/v10/gateway") as response:
                    response.raise_for_status()
                    await response.read()
                    api_latency = (time.perf_counter() - started) * 1000
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            logging.warning("Live Discord API ping failed.", exc_info=True)

        gateway_latency = max(0.0, float(self.bot.latency)) * 1000
        avatar_url = (
            self.bot.user.display_avatar.url
            if self.bot.user is not None
            else None
        )
        await interaction.followup.send(
            view=warm_pillow_ping_card(
                gateway_latency,
                api_latency,
                avatar_url,
            ),
            ephemeral=True,
        )

    def _can_administer(self, user):
        return user_has_owner_role(user) or user_has_allowed_role(user)

    @admin.command(
        name="test_alert",
        description="Send a simulated admin alert to configured destinations.",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.choices(alert_type=TEST_ALERT_CHOICES)
    async def test_alert(
        self,
        interaction: discord.Interaction,
        alert_type: Optional[app_commands.Choice[str]] = None,
    ):
        if not self._can_administer(interaction.user):
            await interaction.response.send_message(
                "🛋️ Only server admins and owners can test admin alerts.",
                ephemeral=True,
            )
            return

        selected_alert_type = (
            alert_type.value
            if alert_type is not None
            else "Voice Channel Reset / Timeout"
        )
        timestamp = datetime.now(timezone.utc).astimezone(WIB_TIMEZONE)
        container = create_admin_alert_card(
            f"Test Alert: {selected_alert_type}",
            [
                (
                    "Timestamp (WIB)",
                    timestamp.strftime("%Y-%m-%d %H:%M:%S WIB"),
                ),
            ],
            runtime.PROJECT_ROOT / "data" / "bot.log",
        )
        await interaction.response.defer(ephemeral=True)
        await send_admin_alert(self.bot, container)
        await interaction.followup.send(
            f"Test alert sent: {selected_alert_type}.",
            ephemeral=True,
        )

    @admin.command(name="status", description="Show bot process and server status.")
    @app_commands.default_permissions(administrator=True)
    async def status(self, interaction: discord.Interaction):
        if not self._can_administer(interaction.user):
            await interaction.response.send_message(
                "🛋️ The bot's status blanket is for server admins and owners.",
                ephemeral=True,
            )
            return
        elapsed = max(0, int(time.monotonic() - self.started_at))
        days, elapsed = divmod(elapsed, 86400)
        hours, elapsed = divmod(elapsed, 3600)
        minutes, seconds = divmod(elapsed, 60)
        uptime = f"{days}d {hours:02d}h {minutes:02d}m {seconds:02d}s"
        process = psutil.Process(os.getpid())
        ram_mb = process.memory_info().rss / (1024 * 1024)
        gateway_ms = max(0.0, float(self.bot.latency)) * 1000
        voice_status = (
            f"Connected ({len(self.bot.voice_clients)} client(s))"
            if self.bot.voice_clients
            else "Disconnected"
        )
        tracker_count = len(load_trackers())
        embed = discord.Embed(title="🛋️ Warm Pillow's Cozy Status", color=0xF59E0B)
        embed.description = "A little check-in from the reading couch."
        embed.add_field(name="Uptime", value=uptime, inline=True)
        embed.add_field(name="Process RAM", value=f"{ram_mb:.1f} MB", inline=True)
        embed.add_field(name="Gateway", value=f"{gateway_ms:.0f} ms", inline=True)
        embed.add_field(name="Host OS", value=platform.platform(), inline=False)
        embed.add_field(name="Voice", value=voice_status, inline=True)
        embed.add_field(name="Active trackers", value=str(tracker_count), inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @admin.command(name="sysinfo", description="Show hardware telemetry.")
    @app_commands.default_permissions(administrator=True)
    async def sysinfo(self, interaction: discord.Interaction):
        if not self._can_administer(interaction.user):
            await interaction.response.send_message(
                "🛋️ Hardware telemetry is tucked away for server admins and owners.",
                ephemeral=True,
            )
            return
        cpu_percent = psutil.cpu_percent(interval=None)
        virtual_memory = psutil.virtual_memory()
        disk = psutil.disk_usage(str(Path.cwd().anchor or "/"))
        temperature = "Unavailable"
        try:
            temperatures = psutil.sensors_temperatures()
            if temperatures:
                readings = [
                    reading.current
                    for entries in temperatures.values()
                    for reading in entries
                    if getattr(reading, "current", None) is not None
                ]
                if readings:
                    temperature = f"{sum(readings) / len(readings):.1f} °C"
        except (AttributeError, NotImplementedError, OSError):
            temperature = "Unavailable"

        ram_gb = virtual_memory.total / (1024 ** 3)
        disk_gb = disk.total / (1024 ** 3)
        embed = discord.Embed(title="🛋️ Reading Couch Hardware Check", color=0xF59E0B)
        embed.description = "A warm little look at the machine keeping the shelves in order."
        embed.add_field(name="CPU", value=f"{cpu_percent:.1f}%", inline=True)
        embed.add_field(name="CPU temperature", value=temperature, inline=True)
        embed.add_field(
            name="System RAM",
            value=f"{ram_gb:.1f} GB • {virtual_memory.percent:.1f}%",
            inline=True,
        )
        embed.add_field(
            name="Disk",
            value=f"{disk_gb:.1f} GB • {disk.percent:.1f}%",
            inline=True,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @admin.command(name="logs", description="Show recent bot log lines.")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(lines="Number of log lines to show (10-50).")
    async def logs(self, interaction: discord.Interaction, lines: int = 25):
        if not self._can_administer(interaction.user):
            await interaction.response.send_message(
                "🛋️ The bot's log blanket is for server admins and owners.",
                ephemeral=True,
            )
            return
        lines = min(50, max(10, int(lines)))
        log_path = runtime.PROJECT_ROOT / "data" / "bot.log"
        try:
            entries = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            entries = entries[-lines:]
        except (OSError, FileNotFoundError):
            entries = ["No log entries are available just yet."]
        tail = redact_secrets("\n".join(entries))
        tail = tail[-1900:]
        await interaction.response.send_message(
            f"🛋️ Here's the latest {len(entries)} line(s) from `data/bot.log`:\n```\n{tail}\n```",
            ephemeral=True,
        )

    @admin.command(name="backup", description="Download backup data files.")
    @app_commands.default_permissions(administrator=True)
    async def backup(self, interaction: discord.Interaction):
        if not self._can_administer(interaction.user):
            await interaction.response.send_message(
                "🛋️ Only server admins and owners can pack up a data backup.",
                ephemeral=True,
            )
            return
        buffer = io.BytesIO()
        data_dir = runtime.PROJECT_ROOT / "data"
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in ("trackers.json", "state.json", "templates.json"):
                path = data_dir / name
                if path.exists():
                    archive.write(path, arcname=f"data/{name}")
        buffer.seek(0)
        await interaction.response.send_message(
            file=discord.File(buffer, filename="webtoon-radar-backup.zip"),
            content="🛋️ A cozy little backup is ready: trackers, state, and templates are tucked inside.",
            ephemeral=True,
        )

    @admin.command(
        name="set_ig_session",
        description="Update the Instagram session ID.",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(session_id="Instagram session ID.")
    async def set_ig_session(
        self,
        interaction: discord.Interaction,
        session_id: str,
    ):
        if not user_has_owner_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ Updating the Instagram session blanket is reserved for my owner.",
                ephemeral=True,
            )
            return
        session_id = unquote(session_id.strip())
        if not session_id:
            await interaction.response.send_message(
                "🛋️ I need a session ID before I can tuck it away.",
                ephemeral=True,
            )
            return
        os.environ["IG_SESSIONID"] = session_id
        env_path = runtime.PROJECT_ROOT / ".env"
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
        replaced = False
        for index, line in enumerate(lines):
            if line.strip().startswith("IG_SESSIONID="):
                lines[index] = f"IG_SESSIONID={session_id}"
                replaced = True
                break
        if not replaced:
            lines.append(f"IG_SESSIONID={session_id}")
        env_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        await interaction.response.send_message(
            "🛋️ Instagram session updated and tucked away safely. (I won't repeat the secret here.)",
            ephemeral=True,
        )

    @admin.command(
        name="pull_update",
        description="Pull the latest main branch and restart if updated.",
    )
    @app_commands.default_permissions(administrator=True)
    async def pull_update(self, interaction: discord.Interaction):
        if not user_has_owner_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ Pulling code updates from the server is reserved for my owner.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                ["git", "pull", "--ff-only", "origin", "main"],
                cwd=runtime.PROJECT_ROOT,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            await interaction.followup.send(
                f"🛋️ I couldn't reach the update: {redact_secrets(error)}",
                ephemeral=True,
            )
            return
        output = "\n".join(
            value.strip()
            for value in (result.stdout, result.stderr)
            if value and value.strip()
        )
        output = redact_secrets(output)
        if result.returncode != 0:
            await interaction.followup.send(
                f"🛋️ The update couldn't be applied. Here's the technical output:\n```\n{output[-3500:]}\n```",
                ephemeral=True,
            )
            return
        if "Already up to date" in output or "Already up-to-date" in output:
            await interaction.followup.send(
                "🛋️ The reading couch is already up to date—no restart needed.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            "🛋️ Fresh updates are in! Tucking in for a quick nap and hopping right back on the reading couch...",
            ephemeral=True,
        )
        runtime.RESTART_NOTIFY_PATH.write_text(
            json.dumps(
                {
                    "user_id": interaction.user.id,
                    "application_id": interaction.application_id,
                    "interaction_token": interaction.token,
                }
            ),
            encoding="utf-8",
        )
        await self.bot.close()
        os.execv(sys.executable, [sys.executable] + sys.argv)

    async def edit_bot_message_context(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ):
        if not user_has_owner_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ Only bot owners can fluff up bot messages.",
                ephemeral=True,
            )
            return
        if self.bot.user is None or message.author.id != self.bot.user.id:
            await interaction.response.send_message(
                "🛋️ I can only fluff up messages that I sent myself.",
                ephemeral=True,
            )
            return
        try:
            _, current_text = get_message_edit_target(message)
            if len(current_text) > 4000:
                raise ValueError(
                    "The current text is too long to pre-fill a modal."
                )
        except ValueError as error:
            await interaction.response.send_message(
                f"🛋️ I can't open that message for editing: {redact_secrets(error)}",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(
            BotMessageEditModal(message, current_text)
        )

    async def get_application_assets(self):
        now = time.monotonic()
        if (
            self._application_assets_cache is not None
            and now - self._application_assets_cache_at
            < runtime.APPLICATION_ASSET_CACHE_TTL_SECONDS
        ):
            return list(self._application_assets_cache)

        async with self._application_assets_lock:
            now = time.monotonic()
            if (
                self._application_assets_cache is not None
                and now - self._application_assets_cache_at
                < runtime.APPLICATION_ASSET_CACHE_TTL_SECONDS
            ):
                return list(self._application_assets_cache)

            http = self.bot.http
            application_id = getattr(self.bot, "application_id", None)
            token = getattr(http, "token", None) or os.getenv(
                "DISCORD_BOT_TOKEN",
                "",
            )
            session = getattr(http, "_HTTPClient__session", None)
            asset_names = []
            if application_id and token and session is not None:
                token = token.removeprefix("Bot ")
                url = (
                    f"https://discord.com/api/v10/oauth2/applications/"
                    f"{application_id}/assets"
                )
                try:
                    async with session.get(
                        url,
                        headers={"Authorization": f"Bot {token}"},
                    ) as response:
                        response.raise_for_status()
                        payload = await response.json()
                    if isinstance(payload, list):
                        asset_names = [
                            item["name"]
                            for item in payload
                            if isinstance(item, dict)
                            and isinstance(item.get("name"), str)
                            and item["name"]
                        ]
                except (
                    aiohttp.ClientError,
                    asyncio.TimeoutError,
                    OSError,
                    RuntimeError,
                    ValueError,
                    TypeError,
                ):
                    logging.warning(
                        "Could not fetch Discord application assets for "
                        "activity autocomplete.",
                        exc_info=True,
                    )

            self._application_assets_cache = asset_names
            self._application_assets_cache_at = time.monotonic()
            return list(asset_names)

    def register_persistent_view(self, view):
        self.persistent_views.append(view)

    @admin.command(
        name="edit_template",
        description="Edit a saved WEBTOON or Instagram announcement template.",
    )
    @app_commands.choices(template=TEMPLATE_CHOICES)
    @app_commands.describe(
        template="The template to edit.",
    )
    async def edit_template(
        self,
        interaction: discord.Interaction,
        template: app_commands.Choice[str],
    ):
        if not user_has_owner_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ Only bot owners can fluff up the announcement templates.",
                ephemeral=True,
            )
            return
        try:
            template_name, page = split_template_choice(template.value)
            current = get_template(template_name, page)
            modal = TemplateEditModal(
                self,
                template_name,
                page,
                current,
            )
        except (KeyError, ValueError):
            await interaction.response.send_message(
                f"🛋️ I can't find the template option `{template.name}`—please choose one from the cozy menu.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(modal)

    @admin.command(
        name="reset_template",
        description="Restore a saved template to its original text.",
    )
    @app_commands.choices(template=TEMPLATE_CHOICES)
    @app_commands.describe(
        template="The template to restore.",
    )
    async def reset_template(
        self,
        interaction: discord.Interaction,
        template: app_commands.Choice[str],
    ):
        if not user_has_owner_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ Only bot owners can tuck templates back into their original shape.",
                ephemeral=True,
            )
            return
        try:
            template_name, page = split_template_choice(template.value)
            reset_saved_template(template_name, page)
        except (OSError, ValueError, KeyError):
            logging.exception(
                "Could not reset the %s template.",
                template.value,
            )
            await interaction.response.send_message(
                "🛋️ I couldn't restore that template. Check the bot logs for the technical details.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"🛋️ The {TEMPLATE_CHOICE_NAMES[template_name]} template is back to its comfy default.",
            ephemeral=True,
        )

    @commands.command(name="edit")
    async def edit_replied_bot_message(self, ctx, *, new_text: str):
        if not user_has_owner_role(ctx.author):
            await ctx.reply(
                "🛋️ Only bot owners can fluff up my messages.",
                delete_after=10,
            )
            return
        try:
            reference = ctx.message.reference
            target = getattr(reference, "resolved", None)
            if target is None and reference is not None:
                target_id = getattr(reference, "message_id", None)
                if target_id is not None:
                    target = await ctx.channel.fetch_message(target_id)
            if target is None:
                await ctx.reply(
                    "🛋️ Reply to one of my messages with `!edit <new text>` and I'll fluff it up.",
                    delete_after=10,
                )
                return
            bot_user = self.bot.user
            if (
                bot_user is None
                or getattr(getattr(target, "author", None), "id", None)
                != bot_user.id
            ):
                await ctx.reply(
                    "🛋️ I can only fluff up messages that I sent myself.",
                    delete_after=10,
                )
                return
            await edit_bot_message_text(target, new_text)
        except ValueError as error:
            logging.warning(
                "Could not edit owner message in channel %s: %s",
                getattr(ctx.channel, "id", "unknown"),
                error,
            )
            await ctx.reply(
                f"🛋️ I couldn't fluff up that message: {redact_secrets(error)}",
                delete_after=10,
            )
        except (
            discord.Forbidden,
            discord.HTTPException,
            discord.NotFound,
        ):
            logging.exception(
                "Could not process owner message edit in channel %s.",
                getattr(ctx.channel, "id", "unknown"),
            )
            await ctx.reply(
                "🛋️ I couldn't edit that message. Check its type and my bot permissions.",
                delete_after=10,
            )
        finally:
            try:
                await ctx.message.delete()
            except discord.NotFound:
                pass
            except discord.Forbidden:
                logging.warning(
                    "Could not delete the owner's !edit command message."
                )

    @admin.command(
        name="activity",
        description="Turn the bot activity off or set its game status.",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(
        mode="Turn the activity off or set a game status.",
        custom_text="Optional custom activity text.",
        activity_type="How the activity should be displayed.",
        image_asset="Optional large image asset key.",
        streaming_url="Required URL when the activity type is Streaming.",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Off", value="off"),
            app_commands.Choice(name="Default", value="default"),
        ],
        activity_type=[
            app_commands.Choice(
                name="Custom (No Prefix)",
                value="custom",
            ),
            app_commands.Choice(name="Playing", value="playing"),
            app_commands.Choice(name="Watching", value="watching"),
            app_commands.Choice(name="Listening", value="listening"),
            app_commands.Choice(name="Streaming", value="streaming"),
        ],
    )
    async def activity(self,
        interaction: discord.Interaction,
        mode: app_commands.Choice[str],
        custom_text: Optional[str] = None,
        activity_type: Optional[app_commands.Choice[str]] = None,
        image_asset: Optional[str] = None,
        streaming_url: Optional[str] = None,
    ):
        if not user_has_allowed_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ That activity switch is tucked away for server admins and owners.",
                ephemeral=True,
            )
            return

        if mode.value == "off":
            await runtime.client.change_presence(activity=None)
            try:
                update_saved_activity(False, None, None)
            except (OSError, ValueError, TypeError):
                logging.exception("Could not clear the saved bot activity.")
                await interaction.response.send_message(
                    "🛋️ Activity is off, but I couldn't save that setting for next time.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                "🛋️ I've settled into quiet mode—my activity is off.",
                ephemeral=True,
            )
            return

        activity_text = (custom_text or "").strip() or "Webtoon Radar"
        selected_type = activity_type.value if activity_type else "playing"
        selected_image_asset = (
            image_asset.strip()
            if image_asset is not None
            else os.getenv("BOT_ACTIVITY_IMAGE", "").strip()
        ) or None
        selected_streaming_url = (
            streaming_url.strip()
            if streaming_url is not None
            else os.getenv("BOT_ACTIVITY_STREAM_URL", "").strip()
        ) or None
        activity_started_at = int(time.time() * 1000)
        try:
            activity = build_presence_activity(
                selected_type,
                activity_text,
                activity_started_at,
                image_asset=selected_image_asset,
                streaming_url=(
                    selected_streaming_url
                    if selected_type == "streaming"
                    else None
                ),
            )
        except ValueError as error:
            await interaction.response.send_message(
                f"🛋️ I couldn't set that activity: {redact_secrets(error)}",
                ephemeral=True,
            )
            return
        await runtime.client.change_presence(activity=activity)
        try:
            update_saved_activity(
                True,
                selected_type,
                activity_text,
                activity_started_at,
                image_asset=selected_image_asset,
                streaming_url=(
                    selected_streaming_url
                    if selected_type == "streaming"
                    else None
                ),
            )
        except (OSError, ValueError, TypeError):
            logging.exception("Activity updated, but could not save it for restart.")
            await interaction.response.send_message(
                "🛋️ Activity is updated, but I couldn't save it for after a restart.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"🛋️ Activity is set to {selected_type}: **{activity_text}**.",
            ephemeral=True,
        )

    @activity.autocomplete("image_asset")
    async def activity_image_asset_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        asset_names = await self.get_application_assets()
        query = current.lower()
        return [
            app_commands.Choice(name=name, value=name)
            for name in asset_names
            if query in name.lower()
        ][:25]

    @admin.command(name="join", description="Join your current voice channel.")
    @app_commands.default_permissions(administrator=True)
    async def join(self, interaction: discord.Interaction):
        if not user_has_allowed_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ Only server admins and owners can ask me to join voice.",
                ephemeral=True,
            )
            return

        if interaction.guild is None:
            await interaction.response.send_message(
                "🛋️ I need a server couch to join voice—this command works in a server.",
                ephemeral=True,
            )
            return

        voice_state = getattr(interaction.user, "voice", None)
        channel = voice_state.channel if voice_state else None
        if channel is None:
            await interaction.response.send_message(
                "🛋️ Pick your voice couch first, then invite me along!",
                ephemeral=True,
            )
            return

        runtime.target_voice_channel_id = channel.id
        await interaction.response.send_message(
            "🛋️ Padding the voice couch and on my way...",
            ephemeral=True,
        )
        try:
            async with runtime.voice_connection_lock:
                voice_client = interaction.guild.voice_client
                if (
                    voice_client
                    and voice_client.is_connected()
                    and voice_client.channel.id == channel.id
                ):
                    start_voice_keepalive(voice_client)
                else:
                    await force_disconnect_voice_client(interaction.guild)
                    voice_client = await channel.connect(
                        self_deaf=True,
                        reconnect=False,
                    )
                    start_voice_keepalive(voice_client)
        except (
            discord.DiscordException,
            asyncio.TimeoutError,
            OSError,
            RuntimeError,
        ):
            logging.exception("Failed to join voice channel %s.", channel.id)
            if runtime.target_voice_channel_id == channel.id:
                runtime.target_voice_channel_id = None
                try:
                    update_voice_target_state(None)
                except (OSError, ValueError, TypeError):
                    logging.exception(
                        "Could not clear saved voice channel after failed join."
                    )
            await interaction.followup.send(
                "🛋️ I couldn't settle into that voice channel. Please try again in a moment.",
                ephemeral=True,
            )
            return

        await interaction.edit_original_response(
            content=f"🛋️ I found my seat in {channel.mention}—the voice couch is warm!"
        )
        try:
            update_voice_target_state(channel.id)
        except (OSError, ValueError, TypeError):
            logging.exception(
                "Joined voice channel %s, but could not save it for restart.",
                channel.id,
            )
            await interaction.followup.send(
                "🛋️ I'm here in voice, but couldn't save this seat for after a restart.",
                ephemeral=True,
            )

    @admin.command(name="leave", description="Leave the current voice channel.")
    @app_commands.default_permissions(administrator=True)
    async def leave(self, interaction: discord.Interaction):
        if not user_has_allowed_role(interaction.user):
            await interaction.response.send_message(
                "🛋️ Only server admins and owners can ask me to leave voice.",
                ephemeral=True,
            )
            return

        runtime.target_voice_channel_id = None
        state_saved = True
        try:
            update_voice_target_state(None)
        except (OSError, ValueError, TypeError):
            state_saved = False
            logging.exception("Could not clear the saved voice channel.")

        if interaction.guild is None:
            await interaction.response.send_message(
                "🛋️ I can only leave a voice couch inside a server.",
                ephemeral=True,
            )
            return

        voice_client = interaction.guild.voice_client
        if not voice_client:
            await interaction.response.send_message(
                "🛋️ I'm not on a voice couch right now—nothing to leave.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            await voice_client.disconnect(force=True)
        except (
            discord.DiscordException,
            asyncio.TimeoutError,
            OSError,
            RuntimeError,
        ):
            logging.exception("Failed to leave the voice channel.")
            await interaction.followup.send(
                "🛋️ I couldn't leave that voice channel cleanly. I'll keep trying to get comfy.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            (
                "🛋️ All tucked out of the voice channel—thanks for the cozy company."
                if state_saved
                else "🛋️ I've left the voice channel, but couldn't clear the saved "
                "channel ID. I may reconnect after restart."
            ),
            ephemeral=True,
        )

    async def restore_saved_voice_connection(self):
        try:
            state = runtime.load_state()
            saved_channel_id = state.get("target_voice_channel_id")
            if saved_channel_id is None:
                runtime.target_voice_channel_id = None
                return

            channel_id = int(saved_channel_id)
            if channel_id <= 0:
                raise ValueError("Saved voice channel ID must be positive.")

            async with runtime.voice_connection_lock:
                channel = runtime.client.get_channel(channel_id)
                if channel is None:
                    channel = await runtime.client.fetch_channel(channel_id)
                if not callable(getattr(channel, "connect", None)):
                    logging.warning(
                        "Saved channel %s is not a voice channel; cannot reconnect.",
                        channel_id,
                    )
                    return

                runtime.target_voice_channel_id = channel_id
                voice_client = channel.guild.voice_client
                if not (
                    voice_client
                    and voice_client.is_connected()
                    and voice_client.channel.id == channel_id
                ):
                    await force_disconnect_voice_client(channel.guild)
                    voice_client = await channel.connect(
                        self_deaf=True,
                        reconnect=False,
                    )
                start_voice_keepalive(voice_client)
            logging.info(
                "Reconnected to saved voice channel %s.",
                channel_id,
            )
        except (
            discord.DiscordException,
            asyncio.TimeoutError,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
        ):
            logging.warning(
                "Could not restore the saved voice connection.",
                exc_info=True,
            )

    async def restore_saved_activity(
        self,
        preserve_active=False,
        image_asset: Optional[str] = None,
    ):
        activity_type = (
            os.getenv("BOT_ACTIVITY_TYPE", "").strip()
            or runtime.STARTUP_DEFAULT_ACTIVITY_TYPE
        )
        activity_text = (
            os.getenv("BOT_ACTIVITY_TEXT", "").strip()
            or runtime.STARTUP_DEFAULT_ACTIVITY_TEXT
        )
        image_asset = (
            image_asset
            if image_asset is not None
            else os.getenv("BOT_ACTIVITY_IMAGE", "")
        )
        image_asset = image_asset.strip() or None
        streaming_url = (
            os.getenv("BOT_ACTIVITY_STREAM_URL", "").strip() or None
        )
        activity_started_at = int(time.time() * 1000)
        state = None
        try:
            state = runtime.load_state()
            if not isinstance(state, dict):
                raise ValueError("Saved bot state must be a JSON object.")
        except (OSError, ValueError, TypeError):
            state = None
            logging.warning(
                "Could not read saved activity; using the startup default.",
                exc_info=True,
            )
        else:
            activity_config = state.get("activity_config")
            if preserve_active:
                if (
                    isinstance(activity_config, dict)
                    and activity_config.get("enabled") is True
                ):
                    return
                if activity_config is None:
                    legacy_activity = state.get("bot_activity")
                    if (
                        isinstance(legacy_activity, dict)
                        and isinstance(legacy_activity.get("type"), str)
                        and isinstance(legacy_activity.get("text"), str)
                        and legacy_activity["text"].strip()
                    ):
                        return
            if (
                isinstance(activity_config, dict)
                and activity_config.get("enabled") is False
            ):
                return

            saved_config = activity_config
            if saved_config is None:
                saved_config = state.get("bot_activity")
            if saved_config is not None:
                if not isinstance(saved_config, dict):
                    logging.warning(
                        "Saved activity config is invalid; using the startup "
                        "default."
                    )
                else:
                    saved_type = saved_config.get("type")
                    saved_text = saved_config.get("text")
                    saved_image_asset = saved_config.get(
                        "image_asset",
                        image_asset,
                    )
                    saved_streaming_url = saved_config.get(
                        "streaming_url",
                        streaming_url,
                    )
                    if (
                        not isinstance(saved_type, str)
                        or not isinstance(saved_text, str)
                        or not saved_text.strip()
                        or (
                            saved_image_asset is not None
                            and not isinstance(saved_image_asset, str)
                        )
                        or (
                            saved_streaming_url is not None
                            and not isinstance(saved_streaming_url, str)
                        )
                    ):
                        logging.warning(
                            "Saved activity config is incomplete; using the "
                            "startup default."
                        )
                    else:
                        try:
                            build_presence_activity(
                                saved_type,
                                saved_text.strip(),
                                image_asset=saved_image_asset,
                                streaming_url=saved_streaming_url,
                            )
                        except (ValueError, TypeError):
                            logging.warning(
                                "Saved activity type is invalid; using the "
                                "startup default.",
                                exc_info=True,
                            )
                        else:
                            activity_type = saved_type
                            activity_text = saved_text.strip()
                            image_asset = (
                                saved_image_asset.strip()
                                if saved_image_asset
                                else None
                            )
                            streaming_url = (
                                saved_streaming_url.strip()
                                if saved_streaming_url
                                else None
                            )
            saved_start_time = state.get("activity_started_at")
            if (
                isinstance(saved_start_time, int)
                and not isinstance(saved_start_time, bool)
                and saved_start_time > 0
            ):
                activity_started_at = saved_start_time
            elif saved_start_time is not None:
                logging.warning(
                    "Saved activity start time is invalid; starting its timer now."
                )

        try:
            activity = build_presence_activity(
                activity_type,
                activity_text,
                activity_started_at,
                image_asset=image_asset,
                streaming_url=streaming_url,
            )
            await runtime.client.change_presence(activity=activity)
        except (discord.DiscordException, ValueError, TypeError):
            logging.warning(
                "Could not set the startup bot activity.",
                exc_info=True,
            )
            return

        if state is not None:
            state["activity_config"] = {
                "enabled": True,
                "type": activity_type,
                "text": activity_text,
            }
            if image_asset:
                state["activity_config"]["image_asset"] = image_asset
            if activity_type == "streaming" and streaming_url:
                state["activity_config"]["streaming_url"] = streaming_url
            state["activity_started_at"] = activity_started_at
            state.pop("bot_activity", None)
            try:
                runtime.save_state(state)
            except (OSError, ValueError, TypeError):
                logging.warning(
                    "Set startup activity, but could not persist its config.",
                    exc_info=True,
                )
        logging.info(
            "Set startup activity (%s).",
            activity_type,
        )

    async def _send_whois_card(self, interaction):
        avatar_url = (
            self.bot.user.display_avatar.url
            if self.bot.user is not None
            else None
        )
        reading_shelf_mention = await self._get_reading_shelf_mention()
        await interaction.response.send_message(
            view=warm_pillow_whois_card(
                avatar_url,
                reading_shelf_mention=reading_shelf_mention,
            ),
            ephemeral=True,
        )

    async def _get_reading_shelf_mention(self):
        for tracker in load_trackers():
            destination_id = tracker.get("thread_id") or tracker.get(
                "webtoon_channel_id"
            )
            if destination_id is None:
                continue
            channel = self.bot.get_channel(int(destination_id))
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(int(destination_id))
                except discord.HTTPException:
                    logging.warning(
                        "Could not resolve the tracked reading shelf %s.",
                        destination_id,
                        exc_info=True,
                    )
                    continue
            if isinstance(channel, discord.Thread):
                channel = channel.parent
            if isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
                return channel.mention
        return "#entertainment-hub"

    @app_commands.command(
        name="whois",
        description="Meet Warm Pillow and find Lunar Star's reading shelf.",
    )
    async def whois(self, interaction: discord.Interaction):
        await self._send_whois_card(interaction)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        expected_channel_id = runtime.target_voice_channel_id
        voice_channel_reset = False
        if expected_channel_id is not None:
            before_channel = before.channel
            after_channel = after.channel
            if (
                after_channel is not None
                and after_channel.id == expected_channel_id
            ):
                runtime.voice_channel_was_occupied = True
            elif (
                before_channel is not None
                and before_channel.id == expected_channel_id
            ):
                runtime.voice_channel_was_occupied = True
                if not getattr(before_channel, "members", []):
                    runtime.voice_channel_was_occupied = False
                    voice_channel_reset = True

        if voice_channel_reset:
            self._queue_voice_alert(
                "Voice Channel Reset",
                "All members and bots left the configured voice channel; "
                "its room timer reset.",
            )

        user = self.bot.user
        if (
            user is None
            or member.id != user.id
            or expected_channel_id is None
        ):
            return

        if (
            after.channel is not None
            and after.channel.id == expected_channel_id
        ):
            return

        task = runtime.voice_reconnect_task
        if task is not None and not task.done():
            return

        runtime.voice_reconnect_task = asyncio.create_task(
            self._reconnect_voice_channel(expected_channel_id, member.guild)
        )

    async def _reconnect_voice_channel(self, channel_id, guild):
        retry_delay = 0.2
        consecutive_failures = 0
        region_index = None
        current_task = asyncio.current_task()
        try:
            await asyncio.sleep(retry_delay)
            while runtime.target_voice_channel_id == channel_id:
                retry_immediately = False
                connection_succeeded = False
                queue_voice_outage_alert = False
                async with runtime.voice_connection_lock:
                    if runtime.target_voice_channel_id != channel_id:
                        return
                    channel = None
                    try:
                        voice_client = guild.voice_client
                        if voice_client and voice_client.is_connected():
                            if voice_client.channel.id == channel_id:
                                start_voice_keepalive(voice_client)
                                return

                        channel = runtime.client.get_channel(channel_id)
                        if channel is None:
                            channel = await self.bot.fetch_channel(channel_id)
                        try:
                            await channel.guild.change_voice_state(channel=None)
                        except (
                            discord.DiscordException,
                            asyncio.TimeoutError,
                            OSError,
                            RuntimeError,
                        ):
                            logging.debug(
                                "Ignoring error while clearing the gateway voice state.",
                                exc_info=True,
                            )
                        await force_disconnect_voice_client(guild)
                        for connect_attempt in range(3):
                            try:
                                voice_client = await channel.connect(
                                    timeout=12.0,
                                    reconnect=False,
                                    self_deaf=True,
                                )
                                break
                            except asyncio.TimeoutError:
                                if connect_attempt == 2:
                                    raise
                                await asyncio.sleep(2.0)
                        start_voice_keepalive(voice_client)
                        connection_succeeded = True
                    except (
                        discord.DiscordException,
                        asyncio.TimeoutError,
                        OSError,
                        RuntimeError,
                    ):
                        consecutive_failures += 1
                        logging.exception(
                            "Failed to auto-rejoin voice channel %s; retrying in %.1f seconds.",
                            channel_id,
                            retry_delay,
                        )
                        if consecutive_failures >= 3:
                            queue_voice_outage_alert = True
                            try:
                                if channel is None:
                                    channel = runtime.client.get_channel(channel_id)
                                if channel is None:
                                    channel = await self.bot.fetch_channel(
                                        channel_id
                                    )
                                if region_index is None:
                                    current_region = getattr(
                                        channel,
                                        "rtc_region",
                                        None,
                                    )
                                    current_region = getattr(
                                        current_region,
                                        "value",
                                        current_region,
                                    )
                                    region_index = (
                                        VOICE_REGION_FAILOVER_ORDER.index(
                                            current_region
                                        )
                                        if current_region
                                        in VOICE_REGION_FAILOVER_ORDER
                                        else -1
                                    )
                                region_index = (
                                    region_index + 1
                                ) % len(VOICE_REGION_FAILOVER_ORDER)
                                next_region = VOICE_REGION_FAILOVER_ORDER[
                                    region_index
                                ]
                                edited_channel = await channel.edit(
                                    rtc_region=next_region
                                )
                                if edited_channel is not None:
                                    channel = edited_channel
                                logging.warning(
                                    "Rotated voice channel %s to region %s after three failed reconnect attempts.",
                                    channel_id,
                                    next_region,
                                )
                            except (discord.Forbidden, discord.HTTPException):
                                logging.warning(
                                    "Could not rotate voice region for channel %s.",
                                    channel_id,
                                    exc_info=True,
                                )
                            consecutive_failures = 0
                            retry_delay = 0.2
                            retry_immediately = True

                if queue_voice_outage_alert:
                    self._queue_voice_alert(
                        "Voice Reconnection Outage",
                        (
                            "Three consecutive voice connection or handshake "
                            f"attempts failed for channel {channel_id}."
                        ),
                    )
                if retry_immediately:
                    continue
                if connection_succeeded:
                    logging.info("Rejoined voice channel %s.", channel_id)
                    return
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 10)
        finally:
            if runtime.voice_reconnect_task is current_task:
                runtime.voice_reconnect_task = None

async def setup(bot):
    await bot.add_cog(AdminCog(bot))
