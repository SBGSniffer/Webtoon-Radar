import asyncio
import logging
import os
from pathlib import Path

import discord

import cogs.runtime_cog as runtime


ADMIN_ALERT_TEXT_LIMIT = 1900
ADMIN_ALERT_ACCENT = 0xE67E22


def create_admin_alert_card(title, details, log_path):
    try:
        log_lines = Path(log_path).read_text(encoding="utf-8").splitlines()[-15:]
    except (OSError, UnicodeError):
        logging.warning(
            "Could not read recent bot logs for an admin alert.",
            exc_info=True,
        )
        log_lines = ["(Log file unavailable.)"]

    content_lines = [f"## {title}"]
    content_lines.extend(
        f"**{label}:** {value}" for label, value in details
    )
    content_lines.append("**Recent bot.log (last 15 lines):**")
    content_prefix = "\n".join(content_lines) + "\n```text\n"
    content_suffix = "\n```"
    log_text = "\n".join(log_lines) or "(No recent log entries.)"
    available_log_chars = max(
        0,
        ADMIN_ALERT_TEXT_LIMIT - len(content_prefix) - len(content_suffix),
    )
    if len(log_text) > available_log_chars:
        truncation_marker = "[Earlier log text truncated]\n"
        remaining_chars = max(
            0,
            available_log_chars - len(truncation_marker),
        )
        truncated_log = (
            log_text[-remaining_chars:] if remaining_chars else ""
        )
        log_text = (
            truncation_marker[:available_log_chars]
            + truncated_log
        )
    content = content_prefix + log_text + content_suffix
    if len(content) > ADMIN_ALERT_TEXT_LIMIT:
        content = content[: ADMIN_ALERT_TEXT_LIMIT - len(content_suffix)]
        content = content.rstrip("`") + content_suffix

    container = discord.ui.Container(accent_color=ADMIN_ALERT_ACCENT)
    container.add_item(discord.ui.TextDisplay(content))
    return container


def _configured_admin_members(bot):
    role_ids = runtime.OWNER_ROLE_IDS or runtime.ALLOWED_ROLE_IDS
    if not role_ids:
        logging.warning(
            "No owner or admin roles are configured for alert DMs."
        )
        return []

    members_by_id = {}
    for guild in bot.guilds:
        for member in guild.members:
            if member.bot:
                continue
            if any(role.id in role_ids for role in member.roles):
                members_by_id.setdefault(member.id, member)
    return list(members_by_id.values())


async def send_admin_alert(bot, container):
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(container)
    deliveries = []

    raw_log_channel_id = os.getenv("LOG_CHANNEL_ID", "").strip()
    if raw_log_channel_id:
        if raw_log_channel_id.isdigit() and int(raw_log_channel_id) > 0:
            log_channel_id = int(raw_log_channel_id)

            async def send_to_log_channel():
                try:
                    channel = bot.get_channel(log_channel_id)
                    if channel is None:
                        channel = await bot.fetch_channel(log_channel_id)
                    await channel.send(view=view)
                except (discord.Forbidden, discord.HTTPException):
                    logging.warning(
                        "Could not send admin alert to log channel %s.",
                        log_channel_id,
                        exc_info=True,
                    )

            deliveries.append(send_to_log_channel())
        else:
            logging.warning("Ignoring invalid LOG_CHANNEL_ID.")

    for member in _configured_admin_members(bot):
        async def send_to_user(target_member=member):
            try:
                await target_member.send(view=view)
            except (discord.Forbidden, discord.HTTPException):
                logging.warning(
                    "Could not send admin alert to user %s.",
                    target_member.id,
                    exc_info=True,
                )

        deliveries.append(send_to_user())

    if deliveries:
        await asyncio.gather(*deliveries)
