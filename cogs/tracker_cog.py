import asyncio
import logging
import re

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.components_v2 import (
    instagram_layout_view,
    webtoon_layout_view,
)
from utils.security import redact_secrets
from utils.scrapers import translate_caption_to_english
from utils.tracker_registry import (
    fetch_latest_episode,
    fetch_latest_instagram_post,
    fetch_webtoon_episode,
    fetch_webtoon_metadata,
    load_tracker_state,
    load_trackers,
    parse_webtoon_url,
    save_tracker_state,
    save_trackers,
    slugify,
)

INSTAGRAM_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9._]{1,30}$")


def _can_manage_trackers(user):
    permissions = getattr(user, "guild_permissions", None)
    return bool(
        permissions
        and (permissions.administrator or permissions.manage_guild)
    )


def _clean_post_title(title):
    title = " ".join(str(title or "").split()) or "Webtoon Radar update"
    return title[:100].rstrip()


class TrackerCog(commands.Cog):
    tracker = app_commands.Group(
        name="tracker",
        description="Manage WEBTOON series and creator update trackers.",
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        load_trackers()
        self.tracker_updates_loop.start()

    async def cog_unload(self):
        loop_task = self.tracker_updates_loop.get_task()
        self.tracker_updates_loop.cancel()
        if loop_task is not None:
            try:
                await loop_task
            except asyncio.CancelledError:
                pass

    @tasks.loop(hours=1)
    async def tracker_updates_loop(self):
        await self.check_all_trackers()

    @tracker_updates_loop.before_loop
    async def before_tracker_updates(self):
        await self.bot.wait_until_ready()

    @tracker.command(
        name="add",
        description="Track a WEBTOON series and an optional Instagram creator.",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(
        language=[
            app_commands.Choice(name="Auto (from URL)", value="auto"),
            app_commands.Choice(name="Indonesian", value="id"),
            app_commands.Choice(name="English", value="en"),
        ]
    )
    @app_commands.describe(
        webtoon_url="WEBTOON /id/ or /en/ series list URL.",
        webtoon_channel="Text channel or forum for episode announcements; optional with a target thread.",
        language="Use the URL language or explicitly select a language.",
        instagram_username="Optional Instagram creator username.",
        instagram_channel="Text channel or forum for creator updates; optional with a target thread.",
        ping_role="Optional role to mention on new Instagram posts.",
        auto_thread="Create a public discussion thread for text-channel posts.",
        target_thread="Post every update directly into this existing thread or forum post.",
    )
    async def add(
        self,
        interaction: discord.Interaction,
        webtoon_url: str,
        webtoon_channel: discord.TextChannel | discord.ForumChannel | None = None,
        language: str = "auto",
        instagram_username: str | None = None,
        instagram_channel: discord.TextChannel | discord.ForumChannel | None = None,
        ping_role: discord.Role | None = None,
        auto_thread: bool = True,
        target_thread: discord.Thread | None = None,
    ):
        if not _can_manage_trackers(interaction.user):
            await interaction.response.send_message(
                "🛋️ This reading-shelf setup is reserved for server managers.",
                ephemeral=True,
            )
            return
        if target_thread is not None and not isinstance(
            target_thread.parent, (discord.TextChannel, discord.ForumChannel)
        ):
            await interaction.response.send_message(
                "🛋️ That thread needs a text-channel or forum home before I can settle in.",
                ephemeral=True,
            )
            return
        if webtoon_channel is None:
            webtoon_channel = (
                target_thread.parent if target_thread is not None else None
            )
        if webtoon_channel is None:
            await interaction.response.send_message(
                "🛋️ Choose a WEBTOON shelf—a text/forum channel or an existing thread.",
                ephemeral=True,
            )
            return
        if (
            instagram_username is None and instagram_channel is not None
        ) or (
            instagram_username is not None
            and instagram_channel is None
            and target_thread is None
        ):
            await interaction.response.send_message(
                "🛋️ For creator updates, give me an Instagram username and either a destination channel or an existing thread.",
                ephemeral=True,
            )
            return

        normalized_username = None
        if instagram_username is not None:
            normalized_username = instagram_username.strip().lstrip("@")
            if not INSTAGRAM_USERNAME_PATTERN.fullmatch(normalized_username):
                await interaction.response.send_message(
                    "🛋️ That Instagram username needs a little tidying—please enter a valid username without spaces.",
                    ephemeral=True,
                )
                return

        try:
            url_info = parse_webtoon_url(webtoon_url, language)
        except ValueError as error:
            await interaction.response.send_message(
                f"🛋️ I couldn't find that WEBTOON shelf: {redact_secrets(error)}",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        existing = load_trackers()
        if any(
            parse_webtoon_url(
                item["webtoon_url"], item["language"]
            )["title_no"]
            == url_info["title_no"]
            for item in existing
        ):
            await interaction.followup.send(
                "🛋️ That WEBTOON series already has a cozy spot on the shelf.",
                ephemeral=True,
            )
            return

        try:
            metadata = await asyncio.to_thread(
                fetch_webtoon_metadata,
                url_info["webtoon_url"],
                url_info["language"],
            )
            tracker_id = slugify(metadata["name"])
            if any(item["id"] == tracker_id for item in existing):
                tracker_id = f"{tracker_id}-{url_info['title_no']}"
            tracker_record = {
                "id": tracker_id,
                "name": metadata["name"],
                "language": url_info["language"],
                "webtoon_url": url_info["webtoon_url"],
                "webtoon_channel_id": webtoon_channel.id,
                "thread_id": (
                    target_thread.id if target_thread is not None else None
                ),
                "instagram_username": normalized_username,
                "instagram_channel_id": (
                    (
                        instagram_channel.id
                        if instagram_channel is not None
                        else target_thread.parent.id
                    )
                    if normalized_username is not None
                    else None
                ),
                "role_id": ping_role.id if ping_role else None,
                "auto_thread": bool(auto_thread),
                "cover_url": metadata["cover_url"],
            }
            baseline = await asyncio.to_thread(
                fetch_latest_episode,
                {**tracker_record, "rss_url": url_info["rss_url"]},
            )
            tracker_state = {
                "last_episode_id": baseline["id"],
                "last_instagram_shortcode": "",
            }
            if normalized_username is not None:
                latest_post = await asyncio.to_thread(
                    fetch_latest_instagram_post,
                    normalized_username,
                )
                if latest_post is not None:
                    tracker_state["last_instagram_shortcode"] = latest_post["id"]

            existing.append(tracker_record)
            save_trackers({"trackers": existing})
            state = load_tracker_state()
            state["trackers"][tracker_id] = tracker_state
            save_tracker_state(state)
        except (OSError, ValueError, RuntimeError, discord.HTTPException) as error:
            logging.exception("Could not add WEBTOON tracker %s.", webtoon_url)
            await interaction.followup.send(
                f"🛋️ I couldn't tuck in that tracker: {redact_secrets(error)}",
                ephemeral=True,
            )
            return
        except Exception:
            logging.exception("Could not add WEBTOON tracker %s.", webtoon_url)
            await interaction.followup.send(
                "🛋️ I couldn't finish setting up that tracker. The bot logs have the details.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            f"🛋️ **{tracker_record['name']}** has a fresh spot on the reading "
            f"shelf as `{tracker_id}` ([{tracker_record['language'].upper()}]). "
            "I've saved the current episode and creator post as the starting "
            "point, so only new updates will wake us.",
            ephemeral=True,
        )

    @tracker.command(name="list", description="List configured trackers.")
    @app_commands.default_permissions(manage_guild=True)
    async def list_trackers(self, interaction: discord.Interaction):
        if not _can_manage_trackers(interaction.user):
            await interaction.response.send_message(
                "🛋️ The tracker shelf settings are tucked away for server managers.",
                ephemeral=True,
            )
            return
        trackers = load_trackers()
        if not trackers:
            await interaction.response.send_message(
                "🛋️ The reading shelf is still waiting for its first series.",
                ephemeral=True,
            )
            return
        lines = []
        for item in trackers:
            instagram = (
                f" • Instagram: @{item['instagram_username']}"
                if item.get("instagram_username")
                else ""
            )
            lines.append(
                f"`{item['id']}` — **{item['name']}** "
                f"[{item['language'].upper()}]{instagram}"
            )
        await interaction.response.send_message(
            "🛋️ Here's what's resting on the reading shelf:\n" + "\n".join(lines),
            ephemeral=True,
        )

    @tracker.command(name="remove", description="Remove a configured tracker.")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(tracker_id="Tracker identifier to remove.")
    async def remove(self, interaction: discord.Interaction, tracker_id: str):
        if not _can_manage_trackers(interaction.user):
            await interaction.response.send_message(
                "🛋️ Only server managers can rearrange the reading shelf.",
                ephemeral=True,
            )
            return
        trackers = load_trackers()
        remaining = [item for item in trackers if item["id"] != tracker_id]
        if len(remaining) == len(trackers):
            await interaction.response.send_message(
                f"🛋️ I couldn't find a tracker named `{tracker_id}` on the shelf.",
                ephemeral=True,
            )
            return
        save_trackers({"trackers": remaining})
        state = load_tracker_state()
        state["trackers"].pop(tracker_id, None)
        save_tracker_state(state)
        await interaction.response.send_message(
            f"🛋️ I made a little room on the shelf by removing `{tracker_id}`.",
            ephemeral=True,
        )

    @remove.autocomplete("tracker_id")
    async def remove_autocomplete(self, interaction, current):
        if not _can_manage_trackers(interaction.user):
            return []
        return self._tracker_choices(current)

    @tracker.command(
        name="run",
        description="Preview latest updates or sync new updates from the shelf.",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(
        mode=[
            app_commands.Choice(
                name="Latest Update (Test)",
                value="latest",
            ),
            app_commands.Choice(
                name="Sync New Updates",
                value="sync",
            ),
        ]
    )
    @app_commands.describe(
        mode="Preview the latest posts or sync only newly released updates.",
        series="Choose a series, or leave empty to check all series.",
        start_from="Backfill WEBTOON episodes from this episode number (sync mode only).",
    )
    async def run(
        self,
        interaction: discord.Interaction,
        mode: app_commands.Choice[str],
        series: str | None = None,
        start_from: app_commands.Range[int, 1] | None = None,
    ):
        if not _can_manage_trackers(interaction.user):
            await interaction.response.send_message(
                "🛋️ Only server managers can ask me to check the reading shelf.",
                ephemeral=True,
            )
            return
        if mode.value not in {"latest", "sync"}:
            await interaction.response.send_message(
                "🛋️ Choose either Latest Update (Test) or Sync New Updates.",
                ephemeral=True,
            )
            return
        tracker_ids = None if not series or series == "all" else {series}
        if start_from is not None and mode.value != "sync":
            await interaction.response.send_message(
                "🛋️ Episode backfill is only available in Sync New Updates mode.",
                ephemeral=True,
            )
            return
        if start_from is not None and tracker_ids is None:
            await interaction.response.send_message(
                "🛋️ Choose one series when asking me to backfill from a chapter.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            if start_from is not None:
                tracker = next(
                    (
                        item
                        for item in load_trackers()
                        if item["id"] in tracker_ids
                    ),
                    None,
                )
                if tracker is None:
                    raise ValueError("The selected series is not registered.")
                results = await self.backfill_webtoon_episodes(
                    tracker,
                    start_from,
                )
                if tracker.get("instagram_username"):
                    results["checked"] += 1
                    results["posted"] += int(
                        await self._check_instagram(tracker)
                    )
            elif mode.value == "latest":
                results = await self.post_latest_updates(tracker_ids)
            else:
                results = await self.check_all_trackers(tracker_ids)
        except (OSError, ValueError, RuntimeError) as error:
            logging.exception("Manual tracker run failed.")
            await interaction.followup.send(
                f"🛋️ I couldn't finish checking the shelf: {redact_secrets(error)}",
                ephemeral=True,
            )
            return
        if mode.value == "latest":
            response = (
                f"🛋️ Latest-update test complete: I checked "
                f"{results['checked']} source(s) and posted "
                f"{results['posted']} latest update(s). Saved baselines are "
                "tucked away unchanged."
            )
        elif start_from is not None:
            response = (
                f"🛋️ Backfill complete: posted {results['posted']} update(s) "
                f"from episode {start_from} onward across "
                f"{results['checked']} source(s). The shelf is caught up."
            )
        else:
            response = (
                f"🛋️ Shelf sync complete: I checked {results['checked']} "
                f"update source(s) and tucked away {results['posted']} new "
                "update(s)."
            )
        await interaction.followup.send(response, ephemeral=True)

    @run.autocomplete("series")
    async def run_series_autocomplete(self, interaction, current):
        if not _can_manage_trackers(interaction.user):
            return []
        return self._tracker_choices(current, include_all=True)

    def _tracker_choices(self, current, include_all=False):
        query = current.casefold()
        choices = []
        if include_all and (not query or "all".startswith(query)):
            choices.append(app_commands.Choice(name="All series", value="all"))
        for item in load_trackers():
            if query and query not in item["id"].casefold() and query not in item[
                "name"
            ].casefold():
                continue
            choices.append(
                app_commands.Choice(
                    name=f"{item['name']} [{item['language'].upper()}]"[:100],
                    value=item["id"],
                )
            )
            if len(choices) == 25:
                break
        return choices[:25]

    async def post_latest_updates(self, tracker_ids=None):
        trackers = load_trackers()
        if tracker_ids is not None:
            trackers = [item for item in trackers if item["id"] in tracker_ids]
            if not trackers:
                raise ValueError("The selected series is not registered.")
        sources = []
        for tracker in trackers:
            sources.append((tracker, "webtoon"))
            if tracker.get("instagram_username"):
                sources.append((tracker, "instagram"))
        results = {"checked": 0, "posted": 0}
        for index, (tracker, source) in enumerate(sources):
            try:
                if source == "webtoon":
                    posted = await self._post_latest_webtoon(tracker)
                else:
                    posted = await self._post_latest_instagram(tracker)
                results["checked"] += 1
                results["posted"] += int(posted)
            except Exception:
                logging.exception(
                    "Latest-update test failed for %s source on series %s.",
                    source,
                    tracker["id"],
                )
                results["checked"] += 1
            if index + 1 < len(sources):
                await asyncio.sleep(3)
        return results

    async def backfill_webtoon_episodes(self, tracker, start_from):
        series_info = parse_webtoon_url(
            tracker["webtoon_url"],
            tracker["language"],
        )
        latest_episode = await asyncio.to_thread(
            fetch_latest_episode,
            {**tracker, "rss_url": series_info["rss_url"]},
        )
        try:
            latest_number = int(latest_episode["id"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(
                "The latest WEBTOON episode does not have a numeric episode number."
            ) from error
        if start_from > latest_number:
            raise ValueError(
                f"Episode {start_from} is newer than the latest episode "
                f"({latest_number})."
            )

        state = load_tracker_state()
        tracker_state = state["trackers"].setdefault(tracker["id"], {})
        results = {"checked": 0, "posted": 0}
        for episode_number in range(start_from, latest_number + 1):
            if episode_number == latest_number:
                episode = latest_episode
            else:
                episode = await asyncio.to_thread(
                    fetch_webtoon_episode,
                    tracker,
                    episode_number,
                )
            results["checked"] += 1
            if episode is not None:
                await self._publish_webtoon_episode(tracker, episode)
                tracker_state["last_episode_id"] = episode["id"]
                save_tracker_state(state)
                results["posted"] += 1
            if episode_number < latest_number:
                await asyncio.sleep(2.0)
        return results

    async def check_all_trackers(self, tracker_ids=None):
        trackers = load_trackers()
        if tracker_ids is not None:
            trackers = [item for item in trackers if item["id"] in tracker_ids]
            if not trackers:
                raise ValueError("The selected tracker is not registered.")
        sources = []
        for item in trackers:
            sources.append((item, "webtoon"))
            if item.get("instagram_username"):
                sources.append((item, "instagram"))
        results = {"checked": 0, "posted": 0}
        for index, (item, source) in enumerate(sources):
            try:
                if source == "webtoon":
                    posted = await self._check_webtoon(item)
                else:
                    posted = await self._check_instagram(item)
                results["checked"] += 1
                results["posted"] += int(posted)
            except Exception:
                logging.exception(
                    "Scheduled %s check failed for tracker %s.",
                    source,
                    item["id"],
                )
                results["checked"] += 1
            if index + 1 < len(sources):
                await asyncio.sleep(3)
        return results

    async def _check_webtoon(self, tracker):
        url_info = parse_webtoon_url(
            tracker["webtoon_url"], tracker["language"]
        )
        episode = await asyncio.to_thread(
            fetch_latest_episode,
            {**tracker, "rss_url": url_info["rss_url"]},
        )
        state = load_tracker_state()
        tracker_state = state["trackers"].setdefault(tracker["id"], {})
        previous_id = tracker_state.get("last_episode_id")
        if not previous_id:
            tracker_state["last_episode_id"] = episode["id"]
            save_tracker_state(state)
            return False
        if episode["id"] == previous_id:
            return False
        await self._publish_webtoon_episode(tracker, episode)
        tracker_state["last_episode_id"] = episode["id"]
        save_tracker_state(state)
        return True

    async def _post_latest_webtoon(self, tracker):
        url_info = parse_webtoon_url(
            tracker["webtoon_url"], tracker["language"]
        )
        episode = await asyncio.to_thread(
            fetch_latest_episode,
            {**tracker, "rss_url": url_info["rss_url"]},
        )
        await self._publish_webtoon_episode(tracker, episode)
        return True

    async def _publish_webtoon_episode(self, tracker, episode):
        channel = await self._get_announcement_channel(
            tracker.get("webtoon_channel_id"),
            thread_id=tracker.get("thread_id"),
        )
        await self._send_update(
            channel,
            tracker,
            webtoon_layout_view(
                tracker,
                episode,
                tracker.get("cover_url"),
                tracker.get("role_id"),
            ),
            episode["title"],
            allowed_mentions=self._tracker_allowed_mentions(tracker),
        )

    async def _check_instagram(self, tracker):
        post = await asyncio.to_thread(
            fetch_latest_instagram_post,
            tracker["instagram_username"],
        )
        if post is None:
            return False
        state = load_tracker_state()
        tracker_state = state["trackers"].setdefault(tracker["id"], {})
        previous_id = tracker_state.get("last_instagram_shortcode")
        if not previous_id:
            tracker_state["last_instagram_shortcode"] = post["id"]
            save_tracker_state(state)
            return False
        if post["id"] == previous_id:
            return False
        translated_caption = await self._translate_instagram_caption(
            post.get("caption", ""),
        )
        await self._publish_instagram_post(
            tracker,
            post,
            translated_caption,
        )
        tracker_state["last_instagram_shortcode"] = post["id"]
        save_tracker_state(state)
        return True

    async def _post_latest_instagram(self, tracker):
        post = await asyncio.to_thread(
            fetch_latest_instagram_post,
            tracker["instagram_username"],
        )
        if post is None:
            return False
        translated_caption = await self._translate_instagram_caption(
            post.get("caption", ""),
        )
        await self._publish_instagram_post(
            tracker,
            post,
            translated_caption,
        )
        return True

    async def _translate_instagram_caption(self, caption):
        try:
            return await asyncio.to_thread(
                translate_caption_to_english,
                caption,
            )
        except Exception as error:
            logging.warning(
                "Instagram caption translation failed (%s); posting the "
                "update without a translation.",
                type(error).__name__,
            )
            return None

    async def _publish_instagram_post(
        self,
        tracker,
        post,
        translated_caption=None,
    ):
        channel = await self._get_announcement_channel(
            tracker.get("instagram_channel_id"),
            thread_id=tracker.get("thread_id"),
        )
        view = instagram_layout_view(
            post,
            tracker["instagram_username"],
            translated_caption=translated_caption,
        )
        if tracker.get("role_id"):
            view.children[0].children[0].content = (
                f"<@&{tracker['role_id']}>\n"
                + view.children[0].children[0].content
            )
        await self._send_update(
            channel,
            tracker,
            view,
            f"Instagram @{tracker['instagram_username']}: "
            f"{post['caption'].splitlines()[0] if post['caption'].strip() else 'new post'}",
            allowed_mentions=self._tracker_allowed_mentions(tracker),
        )

    async def _get_announcement_channel(self, channel_id=None, thread_id=None):
        destination_id = thread_id if thread_id is not None else channel_id
        if destination_id is None:
            raise ValueError("Tracker has no announcement destination configured.")
        channel = self.bot.get_channel(int(destination_id))
        if channel is None:
            channel = await self.bot.fetch_channel(int(destination_id))
        if not isinstance(
            channel,
            (discord.TextChannel, discord.ForumChannel, discord.Thread),
        ):
            raise TypeError(
                f"Announcement destination {destination_id} is not a text channel, forum, or thread."
            )
        return channel

    def _tracker_allowed_mentions(self, tracker):
        role_id = tracker.get("role_id")
        return discord.AllowedMentions(
            roles=(
                [discord.Object(id=int(role_id))]
                if role_id is not None
                else []
            ),
            users=False,
            everyone=False,
        )

    async def _send_update(
        self,
        channel,
        tracker,
        view,
        title,
        allowed_mentions=None,
    ):
        post_title = _clean_post_title(f"{tracker['name']} • {title}")
        send_options = {}
        if allowed_mentions is not None:
            send_options["allowed_mentions"] = allowed_mentions
        if isinstance(channel, discord.Thread):
            await channel.send(view=view, **send_options)
            return
        if isinstance(channel, discord.ForumChannel):
            await channel.create_thread(
                name=post_title,
                view=view,
                **send_options,
            )
            return

        message = await channel.send(view=view, **send_options)
        if tracker.get("auto_thread", True):
            try:
                thread = await message.create_thread(name=post_title)
            except discord.HTTPException:
                logging.warning(
                    "Posted update in channel %s but could not create its "
                    "discussion thread.",
                    channel.id,
                    exc_info=True,
                )
            else:
                await thread.send(
                    "Discuss this update here.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )


async def setup(bot):
    await bot.add_cog(TrackerCog(bot))
