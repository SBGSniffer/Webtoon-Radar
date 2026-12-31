import asyncio
import json
import logging
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from string import Formatter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import discord

import bot
import cogs.admin_cog as admin_module
from cogs.admin_cog import AdminCog
from cogs.tracker_cog import TrackerCog
from utils.security import SecretRedactionFilter
from utils.components_v2 import (
    instagram_layout_view,
    instagram_payload,
    warm_pillow_whois_card,
    warm_pillow_ping_card,
    WARM_PILLOW_ACCENT,
    webtoon_layout_view,
    webtoon_payload,
)
from utils.admin_alerts import send_admin_alert
from utils.tracker_registry import (
    fetch_latest_episode,
    fetch_latest_instagram_post,
    fetch_webtoon_metadata,
    load_tracker_state,
    load_trackers,
    parse_webtoon_url,
    save_tracker_state,
    save_trackers,
    webtoon_headers,
)
from utils.scrapers import translate_caption_to_english
from utils.templates import DEFAULT_TEMPLATES


class TrackerRegistryTests(unittest.TestCase):
    def test_parses_both_languages_and_applies_explicit_override(self):
        indonesian = parse_webtoon_url(
            "https://www.webtoons.com/id/romance/series-title/"
            "list?title_no=123"
        )
        self.assertEqual(indonesian["language"], "id")
        self.assertEqual(
            indonesian["rss_url"],
            "https://www.webtoons.com/id/romance/series-title/"
            "rss?title_no=123",
        )
        english = parse_webtoon_url(
            "https://www.webtoons.com/en/action/series-title/"
            "list?title_no=456",
            language="id",
        )
        self.assertEqual(english["language"], "id")
        self.assertIn("/id/action/series-title/list?", english["webtoon_url"])
        self.assertEqual(webtoon_headers("id")["Accept-Language"], "id-ID,id;q=0.9,en;q=0.8")
        self.assertEqual(webtoon_headers("en")["Accept-Language"], "en-US,en;q=0.9")

    def test_rejects_non_webtoon_or_invalid_series_urls(self):
        invalid_urls = (
            "http://www.webtoons.com/en/action/series/list?title_no=1",
            "https://example.com/en/action/series/list?title_no=1",
            "https://www.webtoons.com/fr/action/series/list?title_no=1",
            "https://www.webtoons.com/en/action/series/list",
            "https://www.webtoons.com/en/action/series/viewer?title_no=1",
        )
        for url in invalid_urls:
            with self.subTest(url=url), self.assertRaises(ValueError):
                parse_webtoon_url(url)

    def test_empty_registry_is_created_and_tracker_state_is_namespaced(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("utils.tracker_registry.DATA_DIR", root), patch(
                "utils.tracker_registry.TRACKERS_PATH", root / "trackers.json"
            ), patch("utils.tracker_registry.STATE_PATH", root / "state.json"):
                self.assertEqual(load_trackers(), [])
                self.assertEqual(
                    json.loads((root / "trackers.json").read_text()),
                    {"trackers": []},
                )
                state = load_tracker_state()
                state["target_voice_channel_id"] = 555
                state["trackers"]["series-one"] = {
                    "last_episode_id": "10",
                    "last_instagram_shortcode": "post-1",
                }
                save_tracker_state(state)
                save_trackers({"trackers": [{"id": "series-one"}]})
                self.assertEqual(
                    load_tracker_state(),
                    {
                        "target_voice_channel_id": 555,
                        "trackers": {
                            "series-one": {
                                "last_episode_id": "10",
                                "last_instagram_shortcode": "post-1",
                            }
                        },
                    },
                )

    @patch("utils.tracker_registry.requests.get")
    def test_fetches_metadata_and_feed_using_language_headers(self, get):
        metadata_response = Mock()
        metadata_response.text = (
            '<meta property="og:title" content="Series Name | WEBTOON">'
            '<meta property="og:image" content="https://cdn.example/cover.jpg">'
        )
        metadata_response.raise_for_status = Mock()
        feed_response = Mock()
        feed_response.content = (
            b'<rss><channel><item><title>Episode 7</title>'
            b'<link>https://www.webtoons.com/id/series/viewer?episode_no=7</link>'
            b'<guid>episode-7</guid><description><![CDATA['
            b'<img src="https://cdn.example/episode.jpg">'
            b']]></description></item></channel></rss>'
        )
        feed_response.raise_for_status = Mock()
        get.side_effect = [metadata_response, feed_response]
        tracker = parse_webtoon_url(
            "https://www.webtoons.com/id/action/series/list?title_no=7"
        )

        metadata = fetch_webtoon_metadata(
            tracker["webtoon_url"],
            tracker["language"],
        )
        episode = fetch_latest_episode(
            {
                **tracker,
                "name": metadata["name"],
            }
        )

        self.assertEqual(metadata["name"], "Series Name")
        self.assertEqual(metadata["cover_url"], "https://cdn.example/cover.jpg")
        self.assertEqual(episode["id"], "7")
        self.assertEqual(episode["title"], "Episode 7")
        self.assertEqual(episode["images"], ["https://cdn.example/episode.jpg"])
        self.assertEqual(
            get.call_args_list[0].kwargs["headers"]["Accept-Language"],
            "id-ID,id;q=0.9,en;q=0.8",
        )
        self.assertEqual(
            get.call_args_list[1].args[0],
            "https://www.webtoons.com/id/action/series/rss?title_no=7",
        )

    @patch("utils.tracker_registry.requests.get")
    def test_fetches_numbered_episode_from_viewer_page(self, get):
        response = Mock()
        response.url = (
            "https://www.webtoons.com/en/action/series/viewer"
            "?title_no=7&episode_no=4"
        )
        response.text = (
            '<meta property="og:url" content="'
            "https://www.webtoons.com/en/action/series/viewer"
            '?title_no=7&episode_no=4">'
            '<h1 class="sub_title">Episode 4: The Long Night</h1>'
            '<div id="_imageList"><img data-url="/episode/4.jpg"></div>'
        )
        response.raise_for_status = Mock()
        get.return_value = response
        tracker = {
            "webtoon_url": (
                "https://www.webtoons.com/en/action/series/list?title_no=7"
            ),
            "language": "en",
        }

        from utils.tracker_registry import fetch_webtoon_episode

        episode = fetch_webtoon_episode(tracker, 4)

        self.assertEqual(episode["id"], "4")
        self.assertEqual(episode["title"], "Episode 4: The Long Night")
        self.assertEqual(
            episode["url"],
            "https://www.webtoons.com/en/action/series/viewer"
            "?title_no=7&episode_no=4",
        )
        self.assertEqual(
            episode["images"],
            ["https://www.webtoons.com/episode/4.jpg"],
        )
        self.assertEqual(
            get.call_args.kwargs["headers"]["Accept-Language"],
            "en-US,en;q=0.9",
        )

    @patch("utils.tracker_registry.instaloader.Profile.from_username")
    def test_instagram_post_extracts_at_most_twelve_inline_comments(
        self, from_username
    ):
        edges = [
            {
                "node": {
                    "owner": {"username": f"reader{index}"},
                    "text": f"Comment {index}",
                    "edge_liked_by": {"count": index},
                }
            }
            for index in range(15)
        ]
        post = SimpleNamespace(
            typename="GraphImage",
            url="https://cdn.example/post.jpg",
            shortcode="post-code",
            caption="Post caption",
            date=None,
            _node={
                "edge_media_to_parent_comment": {"edges": edges},
            },
        )
        profile = Mock()
        profile.get_posts.return_value = iter([post])
        from_username.return_value = profile

        result = fetch_latest_instagram_post("creator")

        self.assertEqual(len(result["comments"]), 12)
        self.assertEqual(
            result["comments"][0],
            {"author": "reader0", "body": "Comment 0", "likes": 0},
        )
        self.assertEqual(result["comments"][-1]["author"], "reader11")
        profile.get_posts.assert_called_once_with()

    @patch("utils.tracker_registry.instaloader.Profile.from_username")
    def test_instagram_comment_payload_falls_back_to_empty(self, from_username):
        post = SimpleNamespace(
            typename="GraphImage",
            url="https://cdn.example/post.jpg",
            shortcode="post-code",
            caption="",
            date=None,
            _node={},
        )
        profile = Mock()
        profile.get_posts.return_value = iter([post])
        from_username.return_value = profile

        self.assertEqual(fetch_latest_instagram_post("creator")["comments"], [])


class AnnouncementCardTests(unittest.TestCase):
    def test_warm_pillow_lore_card_has_avatar_lore_and_warm_accent(self):
        with patch.dict(os.environ, {"MOM_ROLE_ID": ""}):
            view = warm_pillow_whois_card("https://cdn.example/avatar.png")
        container = view.children[0]
        text = " ".join(
            child.content
            for child in container.children
            if isinstance(child, discord.ui.TextDisplay)
        )
        section = next(
            child
            for child in container.children
            if isinstance(child, discord.ui.Section)
        )
        self.assertEqual(container.accent_color, WARM_PILLOW_ACCENT)
        self.assertIn("🛋️ Who is Warm Pillow?", text)
        self.assertTrue(
            section.children[0].content.startswith(
                "Mom (<@&1585770686763503748>) wanted"
            )
        )
        self.assertIn("Couch Warmer", section.children[0].content)
        self.assertIn("Lunar Star", text)
        self.assertEqual(
            section.accessory.media.url,
            "https://cdn.example/avatar.png",
        )

    def test_whois_card_uses_configured_mom_role(self):
        with patch.dict(os.environ, {"MOM_ROLE_ID": "456"}):
            view = warm_pillow_whois_card("https://cdn.example/avatar.png")
        section = next(
            child
            for child in view.children[0].children
            if isinstance(child, discord.ui.Section)
        )
        self.assertTrue(
            section.children[0].content.startswith("Mom (<@&456>) wanted")
        )

    def test_warm_pillow_ping_card_shows_both_latency_columns(self):
        view = warm_pillow_ping_card(
            42.2,
            68.8,
            "https://cdn.example/avatar.png",
        )
        container = view.children[0]
        text = "\n".join(
            child.content
            for child in view.walk_children()
            if isinstance(child, discord.ui.TextDisplay)
        )
        self.assertEqual(container.accent_color, WARM_PILLOW_ACCENT)
        self.assertIn("Gateway", text)
        self.assertIn("Discord API", text)
        self.assertIn("42 ms", text)
        self.assertIn("69 ms", text)
        self.assertIn("Mom's reading couch", text)
        section = next(
            child
            for child in container.children
            if isinstance(child, discord.ui.Section)
        )
        self.assertEqual(
            section.accessory.media.url,
            "https://cdn.example/avatar.png",
        )

    def test_neutral_templates_keep_dynamic_fields(self):
        formatter = Formatter()
        self.assertEqual(
            {
                field
                for _, field, _, _ in formatter.parse(
                    DEFAULT_TEMPLATES["webtoon"]["header"]
                )
                if field
            },
            {"series_name", "language_badge", "title"},
        )
        self.assertEqual(
            {
                field
                for _, field, _, _ in formatter.parse(
                    DEFAULT_TEMPLATES["webtoon"]["footer"]
                )
                if field
            },
            {"release_subtext"},
        )
        self.assertEqual(
            {
                field
                for _, field, _, _ in formatter.parse(
                    DEFAULT_TEMPLATES["instagram"]["header"]
                )
                if field
            },
            {"role_mention", "username"},
        )
        self.assertEqual(
            {
                field
                for _, field, _, _ in formatter.parse(
                    DEFAULT_TEMPLATES["instagram"]["footer"]
                )
                if field
            },
            {"caption", "posted_at", "username"},
        )

    def test_webtoon_components_are_neutral_and_have_language_badge(self):
        payload = webtoon_payload(
            "Episode 12",
            "https://www.webtoons.com/id/series/viewer?episode_no=12",
            series_name="Series Name",
            series_url="https://www.webtoons.com/id/series/list?title_no=12",
            language="id",
        )
        self.assertEqual(payload["username"], "Webtoon Radar")
        text = "\n".join(
            component["content"]
            for component in payload["components"][0]["components"]
            if component["type"] == 10
        )
        self.assertIn("[ID]", text)
        self.assertIn("New WEBTOON Episode Released", text)
        self.assertIn("Series Name", text)
        self.assertIn("Webtoon Radar", payload["username"])

    def test_instagram_payload_uses_dynamic_creator_identity(self):
        payload = instagram_payload(
            "abc123",
            "New post",
            ["https://cdn.example/post.jpg"],
            username="comic_creator",
        )
        self.assertEqual(payload["username"], "Webtoon Radar")
        text = "\n".join(
            component["content"]
            for component in payload["components"][0]["components"]
            if component["type"] == 10
        )
        self.assertIn("@comic_creator", text)
        self.assertIn("Creator Instagram Update", text)
        self.assertIn("https://www.instagram.com/comic_creator/", str(payload))

    def test_instagram_payload_can_render_translated_caption(self):
        payload = instagram_payload(
            "abc123",
            "새로운 이야기",
            [],
            username="comic_creator",
            translated_caption="A new story",
        )
        text = "\n".join(
            component["content"]
            for component in payload["components"][0]["components"]
            if component["type"] == 10
        )
        self.assertIn("새로운 이야기", text)
        self.assertIn("🌐 English Translation", text)
        self.assertIn("A new story", text)
        self.assertLess(len(text), 4000)

    def test_native_webtoon_layout_view_contains_badge_and_links(self):
        tracker = {
            "name": "Series Name",
            "language": "en",
            "webtoon_url": "https://www.webtoons.com/en/series/list?title_no=8",
        }
        episode = {
            "title": "Episode 8",
            "url": "https://www.webtoons.com/en/series/viewer?episode_no=8",
            "images": ["https://cdn.example/episode.jpg"],
        }
        view = webtoon_layout_view(tracker, episode)
        children = view.children[0].children
        self.assertIn("New WEBTOON Episode Released", children[0].content)
        self.assertIn("[EN]", children[0].content)
        gallery = next(child for child in children if isinstance(child, discord.ui.MediaGallery))
        self.assertEqual(gallery.items[0].media.url, "https://cdn.example/episode.jpg")
        row = next(child for child in children if isinstance(child, discord.ui.ActionRow))
        self.assertEqual([button.label for button in row.children], ["Read episode", "Series page"])

    def test_instagram_layout_includes_translation_within_container_limit(self):
        view = instagram_layout_view(
            {
                "id": "post-1",
                "caption": "안녕하세요",
                "posted_at": None,
                "images": [],
                "url": "https://www.instagram.com/p/post-1/",
            },
            "creator",
            translated_caption="Hello, everyone!",
        )
        text = [
            child.content
            for child in view.walk_children()
            if isinstance(child, discord.ui.TextDisplay)
        ]
        self.assertTrue(any("안녕하세요" in item for item in text))
        self.assertTrue(
            any("🌐 English Translation" in item for item in text)
        )
        self.assertTrue(any("Hello, everyone!" in item for item in text))
        rendered = "\n".join(text)
        self.assertLess(
            rendered.index("안녕하세요"),
            rendered.index("🌐 English Translation"),
        )
        self.assertLess(
            rendered.index("🌐 English Translation"),
            rendered.index("Hello, everyone!"),
        )
        self.assertLess(sum(map(len, text)), 4000)

    def test_instagram_layout_omits_empty_translation(self):
        post = {
            "id": "post-2",
            "caption": "새로운 에피소드",
            "posted_at": None,
            "images": [],
            "url": "https://www.instagram.com/p/post-2/",
        }
        for translated_caption in (None, ""):
            with self.subTest(translated_caption=translated_caption):
                view = instagram_layout_view(
                    post,
                    "creator",
                    translated_caption=translated_caption,
                )
                text = "\n".join(
                    child.content
                    for child in view.walk_children()
                    if isinstance(child, discord.ui.TextDisplay)
                )
                self.assertIn("새로운 에피소드", text)
                self.assertNotIn("🌐 English Translation", text)
                self.assertNotIn("temporarily unavailable", text)


class TranslationTests(unittest.TestCase):
    def test_translation_uses_auto_detection_and_returns_english(self):
        from types import ModuleType

        translator_module = ModuleType("deep_translator")
        translator = Mock()
        translator.translate.return_value = "Hello, everyone!"
        translator_module.GoogleTranslator = Mock(return_value=translator)

        with patch.dict(
            "sys.modules",
            {"deep_translator": translator_module},
        ):
            result = translate_caption_to_english("안녕하세요, 여러분!")
            translator.translate.return_value = "This is a new story!"
            indonesian_result = translate_caption_to_english(
                "Ini cerita baru untuk kamu!"
            )

        self.assertEqual(result, "Hello, everyone!")
        self.assertEqual(indonesian_result, "This is a new story!")
        self.assertEqual(
            translator_module.GoogleTranslator.call_args_list,
            [
                call(source="auto", target="en"),
                call(source="auto", target="en"),
            ],
        )
        self.assertEqual(
            translator.translate.call_args_list,
            [
                call("안녕하세요, 여러분!"),
                call("Ini cerita baru untuk kamu!"),
            ],
        )

    def test_translation_falls_back_to_http_and_joins_segments(self):
        from types import ModuleType

        translator_module = ModuleType("deep_translator")
        translator = Mock()
        translator.translate.side_effect = OSError("translator unavailable")
        translator_module.GoogleTranslator = Mock(return_value=translator)
        response = Mock()
        response.json.return_value = [
            [["Hello ", "안녕"], ["everyone!", "여러분"]]
        ]
        response.raise_for_status = Mock()

        with patch.dict(
            "sys.modules",
            {"deep_translator": translator_module},
        ), patch(
            "utils.scrapers.requests.get",
            return_value=response,
        ) as http_get, self.assertLogs(level="WARNING"):
            result = translate_caption_to_english("안녕하세요 여러분!")

        self.assertEqual(result, "Hello everyone!")
        translator_module.GoogleTranslator.assert_called_once_with(
            source="auto",
            target="en",
        )
        translator.translate.assert_called_once_with("안녕하세요 여러분!")
        http_get.assert_called_once_with(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": "auto",
                "tl": "en",
                "dt": "t",
                "q": "안녕하세요 여러분!",
            },
            timeout=20,
        )

    def test_translation_falls_back_when_google_translator_returns_unchanged(self):
        from types import ModuleType

        translator_module = ModuleType("deep_translator")
        translator = Mock()
        translator.translate.return_value = "안녕하세요"
        translator_module.GoogleTranslator = Mock(return_value=translator)
        response = Mock()
        response.json.return_value = [[["Hello ", "안녕"], ["there!", "하세요"]]]
        response.raise_for_status = Mock()

        with patch.dict(
            "sys.modules",
            {"deep_translator": translator_module},
        ), patch(
            "utils.scrapers.requests.get",
            return_value=response,
        ) as http_get, self.assertLogs(level="WARNING"):
            result = translate_caption_to_english("안녕하세요")

        self.assertEqual(result, "Hello there!")
        http_get.assert_called_once()

    def test_translation_returns_none_when_google_fallback_fails(self):
        from types import ModuleType

        translator_module = ModuleType("deep_translator")
        translator = Mock()
        translator.translate.side_effect = OSError("network unavailable")
        translator_module.GoogleTranslator = Mock(return_value=translator)

        with patch.dict(
            "sys.modules",
            {"deep_translator": translator_module},
        ), patch(
            "utils.scrapers.requests.get",
            side_effect=OSError("fallback unavailable"),
        ), self.assertLogs(level="WARNING"):
            self.assertIsNone(translate_caption_to_english("안녕하세요"))

        self.assertIsNone(translate_caption_to_english("  \n"))


class TrackerCommandTests(unittest.IsolatedAsyncioTestCase):
    def make_interaction(self):
        interaction = Mock()
        interaction.user.guild_permissions.manage_guild = True
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        return interaction

    async def test_add_saves_tracker_and_seeds_latest_episode_and_post(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trackers_path = root / "trackers.json"
            state_path = root / "state.json"
            with patch("utils.tracker_registry.TRACKERS_PATH", trackers_path), patch(
                "utils.tracker_registry.STATE_PATH", state_path
            ), patch(
                "cogs.tracker_cog.fetch_webtoon_metadata",
                return_value={
                    "name": "My Series",
                    "cover_url": "https://cdn.example/cover.jpg",
                },
            ), patch(
                "cogs.tracker_cog.fetch_latest_episode",
                return_value={"id": "42"},
            ), patch(
                "cogs.tracker_cog.fetch_latest_instagram_post",
                return_value={"id": "post-9"},
            ):
                interaction = self.make_interaction()
                cog = TrackerCog(bot.client)
                webtoon_channel = SimpleNamespace(id=100)
                instagram_channel = SimpleNamespace(id=200)
                role = SimpleNamespace(id=300)
                await cog.add.callback(
                    cog,
                    interaction,
                    "https://www.webtoons.com/en/action/my-series/"
                    "list?title_no=42",
                    webtoon_channel,
                    language="id",
                    instagram_username="@creator_name",
                    instagram_channel=instagram_channel,
                    ping_role=role,
                    auto_thread=False,
                )

            tracker = json.loads(trackers_path.read_text())["trackers"][0]
            self.assertEqual(
                tracker,
                {
                    "id": "my-series",
                    "name": "My Series",
                    "language": "id",
                    "webtoon_url": "https://www.webtoons.com/id/action/my-series/list?title_no=42",
                    "webtoon_channel_id": 100,
                    "thread_id": None,
                    "instagram_username": "creator_name",
                    "instagram_channel_id": 200,
                    "role_id": 300,
                    "auto_thread": False,
                    "cover_url": "https://cdn.example/cover.jpg",
                },
            )
            self.assertEqual(
                json.loads(state_path.read_text())["trackers"]["my-series"],
                {
                    "last_episode_id": "42",
                    "last_instagram_shortcode": "post-9",
                },
            )
            interaction.followup.send.assert_awaited_once()

    async def test_add_persists_existing_target_thread_and_uses_its_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trackers_path = root / "trackers.json"
            state_path = root / "state.json"
            target_thread = Mock(spec=discord.Thread)
            target_thread.id = 777
            target_thread.parent = Mock(spec=discord.ForumChannel)
            target_thread.parent.id = 100
            with patch("utils.tracker_registry.TRACKERS_PATH", trackers_path), patch(
                "utils.tracker_registry.STATE_PATH", state_path
            ), patch(
                "cogs.tracker_cog.fetch_webtoon_metadata",
                return_value={
                    "name": "Thread Series",
                    "cover_url": "https://cdn.example/cover.jpg",
                },
            ), patch(
                "cogs.tracker_cog.fetch_latest_episode",
                return_value={"id": "42"},
            ):
                interaction = self.make_interaction()
                cog = TrackerCog(bot.client)
                await cog.add.callback(
                    cog,
                    interaction,
                    "https://www.webtoons.com/en/action/my-series/"
                    "list?title_no=42",
                    target_thread=target_thread,
                )

            tracker = json.loads(trackers_path.read_text())["trackers"][0]
            self.assertEqual(tracker["webtoon_channel_id"], 100)
            self.assertEqual(tracker["thread_id"], 777)
            self.assertIsNone(tracker["instagram_channel_id"])

    async def test_existing_thread_receives_episode_and_creator_cards_only(self):
        thread = Mock(spec=discord.Thread)
        thread.send = AsyncMock()
        cog = TrackerCog(
            SimpleNamespace(
                get_channel=Mock(return_value=thread),
                fetch_channel=AsyncMock(),
            )
        )
        destination = await cog._get_announcement_channel(
            100,
            thread_id=777,
        )
        self.assertIs(destination, thread)
        cog.bot.get_channel.assert_called_once_with(777)
        cog.bot.fetch_channel.assert_not_awaited()
        await cog._send_update(
            destination,
            {"name": "Series"},
            discord.ui.LayoutView(),
            "Episode 1",
        )
        await cog._send_update(
            destination,
            {"name": "Series"},
            discord.ui.LayoutView(),
            "Instagram creator update",
        )

        self.assertEqual(thread.send.await_count, 2)
        for sent in thread.send.await_args_list:
            self.assertIsNotNone(sent.kwargs["view"])

    async def test_scheduler_checks_each_source_and_delays_between_requests(self):
        trackers = [
            {
                "id": "series-one",
                "name": "Series One",
                "instagram_username": "creator",
            },
            {"id": "series-two", "name": "Series Two"},
        ]
        cog = TrackerCog(bot.client)
        with patch("cogs.tracker_cog.load_trackers", return_value=trackers), patch.object(
            cog, "_check_webtoon", new_callable=AsyncMock, side_effect=[True, False]
        ) as check_webtoon, patch.object(
            cog, "_check_instagram", new_callable=AsyncMock, return_value=True
        ) as check_instagram, patch(
            "cogs.tracker_cog.asyncio.sleep", new_callable=AsyncMock
        ) as sleep:
            result = await cog.check_all_trackers()

        self.assertEqual(result, {"checked": 3, "posted": 2})
        self.assertEqual(check_webtoon.await_count, 2)
        check_instagram.assert_awaited_once_with(trackers[0])
        self.assertEqual(sleep.await_args_list, [unittest.mock.call(3), unittest.mock.call(3)])

    async def test_run_latest_update_test_posts_latest_sources_without_state_changes(self):
        tracker = {
            "id": "series-one",
            "name": "Series One",
            "language": "en",
            "webtoon_url": "https://www.webtoons.com/en/series/list?title_no=8",
            "webtoon_channel_id": 100,
            "instagram_channel_id": 200,
            "thread_id": 777,
            "instagram_username": "creator",
            "auto_thread": True,
        }
        episode = {
            "id": "9",
            "title": "Episode 9",
            "url": "https://www.webtoons.com/en/series/viewer?episode_no=9",
            "images": [],
        }
        post = {
            "id": "post-9",
            "caption": "새로운 에피소드",
            "posted_at": None,
            "images": [],
            "url": "https://www.instagram.com/p/post-9/",
        }
        thread = Mock(spec=discord.Thread)
        thread.send = AsyncMock()
        bot_client = SimpleNamespace(
            get_channel=Mock(return_value=thread),
            fetch_channel=AsyncMock(),
        )
        cog = TrackerCog(bot_client)
        interaction = self.make_interaction()

        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            original_state = (
                '{"trackers":{"series-one":{"last_episode_id":"7",'
                '"last_instagram_shortcode":"post-7"}}}\n'
            )
            state_path.write_text(original_state, encoding="utf-8")
            with patch("utils.tracker_registry.STATE_PATH", state_path), patch(
                "cogs.tracker_cog.load_trackers",
                return_value=[tracker],
            ), patch(
                "cogs.tracker_cog.fetch_latest_episode",
                return_value=episode,
            ) as fetch_episode, patch(
                "cogs.tracker_cog.fetch_latest_instagram_post",
                return_value=post,
            ) as fetch_post, patch(
                "cogs.tracker_cog.translate_caption_to_english",
                return_value="A new episode",
            ) as translate_caption, patch(
                "cogs.tracker_cog.asyncio.sleep",
                new_callable=AsyncMock,
            ):
                await cog.run.callback(
                    cog,
                    interaction,
                    discord.app_commands.Choice(
                        name="Latest Update (Test)",
                        value="latest",
                    ),
                    "series-one",
                )

            self.assertEqual(state_path.read_text(encoding="utf-8"), original_state)

        fetch_episode.assert_called_once()
        fetch_post.assert_called_once_with("creator")
        translate_caption.assert_called_once_with("새로운 에피소드")
        self.assertEqual(thread.send.await_count, 2)
        card_text = "\n".join(
            child.content
            for child in thread.send.await_args_list[1].kwargs[
                "view"
            ].walk_children()
            if isinstance(child, discord.ui.TextDisplay)
        )
        self.assertIn("새로운 에피소드", card_text)
        self.assertIn("🌐 English Translation", card_text)
        self.assertIn("A new episode", card_text)
        self.assertEqual(
            interaction.followup.send.await_args.args[0],
            unittest.mock.ANY,
        )
        self.assertIn(
            "Saved baselines are tucked away unchanged",
            interaction.followup.send.await_args.args[0],
        )

    async def test_sync_new_updates_translates_creator_card(self):
        tracker = {
            "id": "series-one",
            "name": "Series One",
            "language": "en",
            "webtoon_url": "https://www.webtoons.com/en/series/list?title_no=8",
            "webtoon_channel_id": 100,
            "instagram_channel_id": 200,
            "thread_id": 777,
            "instagram_username": "creator",
        }
        post = {
            "id": "post-10",
            "caption": "Ini cerita baru untuk kamu!",
            "posted_at": None,
            "images": [],
            "url": "https://www.instagram.com/p/post-10/",
        }
        thread = Mock(spec=discord.Thread)
        thread.send = AsyncMock()
        cog = TrackerCog(
            SimpleNamespace(
                get_channel=Mock(return_value=thread),
                fetch_channel=AsyncMock(),
            )
        )
        interaction = self.make_interaction()
        state = {
            "trackers": {
                "series-one": {"last_instagram_shortcode": "post-9"}
            }
        }

        with patch(
            "cogs.tracker_cog.load_trackers",
            return_value=[tracker],
        ), patch.object(
            cog,
            "_check_webtoon",
            new_callable=AsyncMock,
            return_value=False,
        ), patch(
            "cogs.tracker_cog.fetch_latest_instagram_post",
            return_value=post,
        ), patch(
            "cogs.tracker_cog.translate_caption_to_english",
            return_value="This is a new story for you!",
        ) as translate_caption, patch(
            "cogs.tracker_cog.load_tracker_state",
            return_value=state,
        ), patch(
            "cogs.tracker_cog.save_tracker_state",
        ), patch(
            "cogs.tracker_cog.asyncio.sleep",
            new_callable=AsyncMock,
        ):
            await cog.run.callback(
                cog,
                interaction,
                discord.app_commands.Choice(
                    name="Sync New Updates",
                    value="sync",
                ),
                "series-one",
            )

        translate_caption.assert_called_once_with(
            "Ini cerita baru untuk kamu!"
        )
        self.assertEqual(thread.send.await_count, 1)
        card_text = "\n".join(
            child.content
            for child in thread.send.await_args.kwargs["view"].walk_children()
            if isinstance(child, discord.ui.TextDisplay)
        )
        self.assertIn("Ini cerita baru untuk kamu!", card_text)
        self.assertIn("🌐 English Translation", card_text)
        self.assertIn("This is a new story for you!", card_text)

    async def test_translation_exception_does_not_block_latest_instagram_card(self):
        post = {
            "id": "post-11",
            "caption": "새로운 에피소드",
            "posted_at": None,
            "images": [],
            "url": "https://www.instagram.com/p/post-11/",
        }
        tracker = {
            "id": "series-one",
            "name": "Series One",
            "instagram_username": "creator",
            "thread_id": 777,
        }
        thread = Mock(spec=discord.Thread)
        thread.send = AsyncMock()
        cog = TrackerCog(
            SimpleNamespace(
                get_channel=Mock(return_value=thread),
                fetch_channel=AsyncMock(),
            )
        )

        with patch(
            "cogs.tracker_cog.fetch_latest_instagram_post",
            return_value=post,
        ), patch(
            "cogs.tracker_cog.translate_caption_to_english",
            side_effect=RuntimeError("translation unavailable"),
        ), self.assertLogs(level="WARNING"):
            posted = await cog._post_latest_instagram(tracker)

        self.assertTrue(posted)
        thread.send.assert_awaited_once()
        text = "\n".join(
            child.content
            for child in thread.send.await_args.kwargs["view"].walk_children()
            if isinstance(child, discord.ui.TextDisplay)
        )
        self.assertNotIn("🌐 English Translation", text)
        self.assertNotIn("Translation is temporarily unavailable.", text)

    async def test_backfill_posts_episodes_in_order_and_saves_each_baseline(self):
        tracker = {
            "id": "series-one",
            "name": "Series One",
            "language": "en",
            "webtoon_url": (
                "https://www.webtoons.com/en/action/series/list?title_no=8"
            ),
        }
        latest = {"id": "3", "title": "Episode 3"}
        earlier_episodes = [
            {"id": "1", "title": "Episode 1"},
            {"id": "2", "title": "Episode 2"},
        ]
        state = {"trackers": {"series-one": {"last_episode_id": "0"}}}
        cog = TrackerCog(bot.client)
        with patch(
            "cogs.tracker_cog.fetch_latest_episode",
            return_value=latest,
        ), patch(
            "cogs.tracker_cog.fetch_webtoon_episode",
            side_effect=earlier_episodes,
        ) as fetch_episode, patch(
            "cogs.tracker_cog.load_tracker_state",
            return_value=state,
        ), patch(
            "cogs.tracker_cog.save_tracker_state",
        ) as save_state, patch.object(
            cog,
            "_publish_webtoon_episode",
            new_callable=AsyncMock,
        ) as publish, patch(
            "cogs.tracker_cog.asyncio.sleep",
            new_callable=AsyncMock,
        ) as sleep:
            result = await cog.backfill_webtoon_episodes(tracker, 1)

        self.assertEqual(result, {"checked": 3, "posted": 3})
        self.assertEqual(
            [item.args[1]["id"] for item in publish.await_args_list],
            ["1", "2", "3"],
        )
        self.assertEqual(
            [item.args for item in fetch_episode.call_args_list],
            [(tracker, 1), (tracker, 2)],
        )
        self.assertEqual(sleep.await_args_list, [call(2.0), call(2.0)])
        self.assertEqual(save_state.call_count, 3)
        self.assertEqual(state["trackers"]["series-one"]["last_episode_id"], "3")

    async def test_backfill_skips_unavailable_episode_and_continues(self):
        tracker = {
            "id": "series-one",
            "name": "Series One",
            "language": "en",
            "webtoon_url": (
                "https://www.webtoons.com/en/action/series/list?title_no=8"
            ),
        }
        episode_one = {"id": "1", "title": "Episode 1"}
        latest = {"id": "3", "title": "Episode 3"}
        state = {"trackers": {"series-one": {}}}
        cog = TrackerCog(bot.client)
        with patch(
            "cogs.tracker_cog.fetch_latest_episode",
            return_value=latest,
        ), patch(
            "cogs.tracker_cog.fetch_webtoon_episode",
            side_effect=[episode_one, None],
        ), patch(
            "cogs.tracker_cog.load_tracker_state",
            return_value=state,
        ), patch(
            "cogs.tracker_cog.save_tracker_state",
        ) as save_state, patch.object(
            cog,
            "_publish_webtoon_episode",
            new_callable=AsyncMock,
        ) as publish, patch(
            "cogs.tracker_cog.asyncio.sleep",
            new_callable=AsyncMock,
        ):
            result = await cog.backfill_webtoon_episodes(tracker, 1)

        self.assertEqual(result, {"checked": 3, "posted": 2})
        self.assertEqual(
            [item.args[1]["id"] for item in publish.await_args_list],
            ["1", "3"],
        )
        self.assertEqual(save_state.call_count, 2)
        self.assertEqual(state["trackers"]["series-one"]["last_episode_id"], "3")

    async def test_text_channel_gets_card_and_optional_thread(self):
        cog = TrackerCog(bot.client)
        message = SimpleNamespace(create_thread=AsyncMock(return_value=SimpleNamespace(send=AsyncMock())))
        channel = Mock(spec=discord.TextChannel)
        channel.id = 10
        channel.send = AsyncMock(return_value=message)
        tracker = {"name": "Series", "auto_thread": True}
        view = discord.ui.LayoutView()

        await cog._send_update(channel, tracker, view, "Episode 1")

        channel.send.assert_awaited_once_with(view=view)
        message.create_thread.assert_awaited_once_with(name="Series • Episode 1")

    async def test_forum_channel_gets_a_dedicated_post(self):
        cog = TrackerCog(bot.client)
        channel = Mock(spec=discord.ForumChannel)
        channel.create_thread = AsyncMock()
        view = discord.ui.LayoutView()

        await cog._send_update(
            channel,
            {"name": "Series", "auto_thread": True},
            view,
            "Episode 1",
        )

        channel.create_thread.assert_awaited_once_with(
            name="Series • Episode 1",
            view=view,
        )

    async def test_text_thread_contains_only_announcement_and_discussion_prompt(self):
        cog = TrackerCog(bot.client)
        thread = SimpleNamespace(send=AsyncMock())
        message = SimpleNamespace(
            create_thread=AsyncMock(return_value=thread)
        )
        channel = Mock(spec=discord.TextChannel)
        channel.id = 10
        channel.send = AsyncMock(return_value=message)
        await cog._send_update(
            channel,
            {"name": "Series", "auto_thread": True},
            discord.ui.LayoutView(),
            "Episode 1",
        )

        self.assertEqual(thread.send.await_count, 1)
        self.assertEqual(thread.send.await_args_list[0].args[0], "Discuss this update here.")
        self.assertEqual(channel.send.await_count, 1)

    async def test_forum_post_contains_only_the_announcement(self):
        cog = TrackerCog(bot.client)
        thread = SimpleNamespace(send=AsyncMock())
        channel = Mock(spec=discord.ForumChannel)
        channel.create_thread = AsyncMock(
            return_value=SimpleNamespace(thread=thread)
        )

        await cog._send_update(
            channel,
            {"name": "Series"},
            discord.ui.LayoutView(),
            "Episode 1",
        )

        channel.create_thread.assert_awaited_once()
        thread.send.assert_not_awaited()

    async def test_tracker_role_is_explicitly_allowed_on_webtoon_card(self):
        tracker = {
            "id": "series",
            "name": "Series",
            "language": "en",
            "webtoon_url": "https://www.webtoons.com/en/series/list?title_no=8",
            "webtoon_channel_id": 100,
            "role_id": 456,
            "auto_thread": False,
        }
        episode = {
            "id": "9",
            "title": "Episode 9",
            "url": "https://www.webtoons.com/en/series/viewer?episode_no=9",
            "images": [],
        }
        cog = TrackerCog(bot.client)
        channel = Mock(spec=discord.TextChannel)
        channel.id = 100
        channel.send = AsyncMock()
        with patch.object(
            cog,
            "_get_announcement_channel",
            new_callable=AsyncMock,
            return_value=channel,
        ), patch(
            "cogs.tracker_cog.fetch_latest_episode",
            return_value=episode,
        ), patch(
            "cogs.tracker_cog.load_tracker_state",
            return_value={
                "trackers": {"series": {"last_episode_id": "8"}}
            },
        ), patch("cogs.tracker_cog.save_tracker_state"):
            await cog._check_webtoon(tracker)

        send_kwargs = channel.send.await_args.kwargs
        self.assertEqual(
            send_kwargs["allowed_mentions"].roles,
            [discord.Object(id=456)],
        )
        text = send_kwargs["view"].children[0].children[0].content
        self.assertIn("<@&456>", text)


class ExistingCapabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_alert_sends_to_log_channel_and_every_owner_dm(self):
        log_channel = SimpleNamespace(send=AsyncMock())
        owner_one = SimpleNamespace(
            id=11,
            bot=False,
            roles=[SimpleNamespace(id=401)],
            send=AsyncMock(),
        )
        owner_two = SimpleNamespace(
            id=12,
            bot=False,
            roles=[SimpleNamespace(id=402)],
            send=AsyncMock(),
        )
        admin = SimpleNamespace(
            id=13,
            bot=False,
            roles=[SimpleNamespace(id=403)],
            send=AsyncMock(),
        )
        bot_member = SimpleNamespace(
            id=14,
            bot=True,
            roles=[SimpleNamespace(id=401)],
            send=AsyncMock(),
        )
        fake_bot = SimpleNamespace(
            guilds=[
                SimpleNamespace(
                    members=[owner_one, owner_two, admin, bot_member]
                )
            ],
            get_channel=Mock(return_value=log_channel),
            fetch_channel=AsyncMock(),
        )
        container = discord.ui.Container(accent_color=0xE67E22)
        container.add_item(discord.ui.TextDisplay("## Test alert"))

        with patch.object(
            admin_module.runtime,
            "OWNER_ROLE_IDS",
            {401, 402},
        ), patch.object(
            admin_module.runtime,
            "ALLOWED_ROLE_IDS",
            {403},
        ), patch.dict(
            os.environ,
            {"LOG_CHANNEL_ID": "99"},
            clear=False,
        ):
            await send_admin_alert(fake_bot, container)

        log_channel.send.assert_awaited_once()
        owner_one.send.assert_awaited_once()
        owner_two.send.assert_awaited_once()
        admin.send.assert_not_awaited()
        bot_member.send.assert_not_awaited()
        self.assertIs(
            log_channel.send.await_args.kwargs["view"],
            owner_one.send.await_args.kwargs["view"],
        )

    async def test_admin_alert_falls_back_to_all_admin_role_members(self):
        log_channel = SimpleNamespace(send=AsyncMock())
        first_admin = SimpleNamespace(
            id=21,
            bot=False,
            roles=[SimpleNamespace(id=501)],
            send=AsyncMock(
                side_effect=discord.Forbidden(
                    Mock(status=403, reason="Forbidden"),
                    "DMs are closed",
                )
            )
        )
        second_admin = SimpleNamespace(
            id=22,
            bot=False,
            roles=[SimpleNamespace(id=501)],
            send=AsyncMock(),
        )
        fake_bot = SimpleNamespace(
            guilds=[
                SimpleNamespace(
                    members=[first_admin, second_admin]
                )
            ],
            get_channel=Mock(return_value=log_channel),
            fetch_channel=AsyncMock(),
        )
        container = discord.ui.Container(accent_color=0xE67E22)
        container.add_item(discord.ui.TextDisplay("## Test alert"))

        with patch.object(
            admin_module.runtime,
            "OWNER_ROLE_IDS",
            set(),
        ), patch.object(
            admin_module.runtime,
            "ALLOWED_ROLE_IDS",
            {501},
        ), patch.dict(
            os.environ,
            {"LOG_CHANNEL_ID": "99"},
            clear=False,
        ):
            await send_admin_alert(fake_bot, container)

        log_channel.send.assert_awaited_once()
        first_admin.send.assert_awaited_once()
        second_admin.send.assert_awaited_once()

    async def test_downtime_recovery_alert_reaches_log_and_owner_dms(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "data"
            data_dir.mkdir()
            log_path = data_dir / "bot.log"
            log_path.write_text(
                "\n".join(
                    f"log line {index} " + "x" * 180
                    for index in range(20)
                ),
                encoding="utf-8",
            )
            log_channel = SimpleNamespace(send=AsyncMock())
            owner = SimpleNamespace(
                id=11,
                bot=False,
                roles=[SimpleNamespace(id=601)],
                send=AsyncMock(),
            )
            fake_bot = SimpleNamespace(
                guilds=[SimpleNamespace(members=[owner])],
                get_channel=Mock(return_value=log_channel),
                fetch_channel=AsyncMock(),
            )
            last_seen = datetime.now(timezone.utc) - timedelta(minutes=5)

            with patch.object(
                admin_module.runtime,
                "load_state",
                return_value={"last_heartbeat_ts": last_seen.isoformat()},
            ), patch.object(admin_module.runtime, "PROJECT_ROOT", root), patch.object(
                admin_module.runtime,
                "OWNER_ROLE_IDS",
                {601},
            ), patch.object(
                admin_module.runtime,
                "ALLOWED_ROLE_IDS",
                set(),
            ), patch.dict(
                os.environ,
                {"LOG_CHANNEL_ID": "99"},
                clear=False,
            ):
                await bot.send_downtime_recovery_alert(fake_bot)

        log_channel.send.assert_awaited_once()
        owner.send.assert_awaited_once()
        view = log_channel.send.await_args.kwargs["view"]
        alert_text = " ".join(
            child.content
            for child in view.walk_children()
            if isinstance(child, discord.ui.TextDisplay)
        )
        self.assertIn("Last Seen Alive (WIB)", alert_text)
        self.assertIn("Estimated Downtime Duration", alert_text)
        self.assertIn("log line 19", alert_text)
        self.assertNotIn("log line 0", alert_text)
        self.assertLessEqual(len(alert_text), 1900)
        self.assertTrue(alert_text.endswith("```"))

    async def test_heartbeat_persists_timestamp_every_60_seconds(self):
        save_calls = []
        is_closed = iter((False, False, True))
        fake_bot = SimpleNamespace(is_closed=lambda: next(is_closed))

        with patch.object(admin_module.runtime, "load_state", return_value={"saved": 1}), patch.object(
            admin_module.runtime,
            "save_state",
            side_effect=lambda state: save_calls.append(state.copy()),
        ), patch(
            "cogs.admin_cog.asyncio.sleep",
            new_callable=AsyncMock,
        ) as sleep:
            await bot.heartbeat_loop(fake_bot)

        self.assertEqual(len(save_calls), 2)
        for state in save_calls:
            self.assertEqual(state["saved"], 1)
            datetime.fromisoformat(state["last_heartbeat_ts"])
        self.assertEqual(
            [call.args[0] for call in sleep.await_args_list],
            [60, 60],
        )

    async def test_voice_channel_reset_alert_reaches_log_and_owner_dm(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "data"
            data_dir.mkdir()
            (data_dir / "bot.log").write_text(
                "voice reset test log\n",
                encoding="utf-8",
            )
            log_channel = SimpleNamespace(send=AsyncMock())
            owner = SimpleNamespace(
                id=11,
                bot=False,
                roles=[SimpleNamespace(id=701)],
                send=AsyncMock(),
            )
            fake_bot = SimpleNamespace(
                user=SimpleNamespace(id=1),
                guilds=[SimpleNamespace(members=[owner])],
                get_channel=Mock(return_value=log_channel),
                fetch_channel=AsyncMock(),
            )
            target_channel = SimpleNamespace(id=555, members=[])
            member = SimpleNamespace(id=2)
            before = SimpleNamespace(channel=target_channel)
            after = SimpleNamespace(channel=None)
            admin = AdminCog(fake_bot)

            with patch.object(
                admin_module.runtime,
                "target_voice_channel_id",
                555,
            ), patch.object(
                admin_module.runtime,
                "voice_channel_was_occupied",
                False,
            ), patch.object(
                admin_module.runtime,
                "voice_alert_last_sent_monotonic",
                None,
            ), patch.object(
                admin_module.runtime,
                "PROJECT_ROOT",
                root,
            ), patch.object(
                admin_module.runtime,
                "OWNER_ROLE_IDS",
                {701},
            ), patch.object(
                admin_module.runtime,
                "ALLOWED_ROLE_IDS",
                set(),
            ), patch.dict(
                os.environ,
                {"LOG_CHANNEL_ID": "99"},
                clear=False,
            ):
                await admin.on_voice_state_update(member, before, after)
                alert_tasks = list(admin_module.runtime.voice_alert_tasks)
                await asyncio.gather(*alert_tasks)
                await admin.on_voice_state_update(member, before, after)
                await asyncio.gather(
                    *list(admin_module.runtime.voice_alert_tasks)
                )

        log_channel.send.assert_awaited_once()
        owner.send.assert_awaited_once()
        view = log_channel.send.await_args.kwargs["view"]
        alert_text = " ".join(
            child.content
            for child in view.walk_children()
            if isinstance(child, discord.ui.TextDisplay)
        )
        self.assertIn("Voice Channel Reset", alert_text)
        self.assertIn("Timestamp (WIB)", alert_text)
        self.assertIn("voice reset test log", alert_text)

    def test_environment_example_keeps_guild_id_optional(self):
        example_path = Path(__file__).resolve().parent.parent / ".env.example"
        values = {}
        for line in example_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key, value = stripped.split("=", 1)
                values[key] = value

        self.assertEqual(values["GUILD_ID"], "")
        self.assertEqual(values["BOT_ACTIVITY_TYPE"], "")
        self.assertEqual(values["BOT_ACTIVITY_TEXT"], ""    )

    def test_role_config_allows_admin_fallback_without_owner_role(self):
        with patch.object(admin_module.runtime, "OWNER_ROLE_IDS", set()), patch.object(
            admin_module.runtime,
            "ALLOWED_ROLE_IDS",
            set(),
        ), patch.object(
            admin_module.runtime,
            "load_dotenv",
        ), patch.dict(
            os.environ,
            {
                "OWNER_ROLE_ID": "",
                "ADMIN_ROLE_ID": "801,802",
                "ADMIN_ROLE_IDS": "",
                "DISCORD_BOT_TOKEN": "test-token",
            },
            clear=False,
        ):
            admin_module.runtime.load_config_from_environment()

            self.assertEqual(admin_module.runtime.OWNER_ROLE_IDS, set())
            self.assertEqual(
                admin_module.runtime.ALLOWED_ROLE_IDS,
                {801, 802},
            )

    def test_secret_redaction_filter_scrubs_message_arguments_and_tracebacks(self):
        secret = "unit-test-secret-value"
        with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": secret}):
            record = logging.LogRecord(
                "test",
                logging.ERROR,
                __file__,
                1,
                "Request failed for %s",
                (secret,),
                None,
            )
            try:
                raise RuntimeError(f"request echoed {secret}")
            except RuntimeError:
                import sys

                record.exc_info = sys.exc_info()

            self.assertTrue(SecretRedactionFilter().filter(record))
            formatted = logging.Formatter("%(message)s").format(record)

        self.assertNotIn(secret, formatted)
        self.assertEqual(formatted.count("[REDACTED]"), 2)

    async def test_whois_reports_warm_pillow_and_reading_shelf(self):
        reading_shelf = Mock(spec=discord.ForumChannel)
        reading_shelf.mention = "<#123>"
        cog = AdminCog(
            SimpleNamespace(
                user=SimpleNamespace(
                    display_avatar=SimpleNamespace(
                        url="https://cdn.example/avatar.png"
                    )
                ),
                get_channel=Mock(return_value=reading_shelf),
                fetch_channel=AsyncMock(),
            )
        )
        commands = {
            command.name: command for command in cog.get_app_commands()
        }
        self.assertNotIn("about", commands)
        self.assertIn("whois", commands)
        interaction = Mock()
        interaction.response.send_message = AsyncMock()

        with patch("cogs.admin_cog.load_trackers", return_value=[
            {"webtoon_channel_id": 123}
        ]), patch.dict(os.environ, {"MOM_ROLE_ID": "456"}):
            await commands["whois"].callback(cog, interaction)

        view = interaction.response.send_message.await_args.kwargs["view"]
        text = " ".join(
            child.content
            for child in view.walk_children()
            if isinstance(child, discord.ui.TextDisplay)
        )
        section = next(
            child
            for child in view.children[0].children
            if isinstance(child, discord.ui.Section)
        )
        self.assertIn("Who is Warm Pillow?", text)
        self.assertIn("<@&456>", section.children[0].content)
        self.assertIn("`/whois` · `/ping`", text)
        self.assertIn("<#123>", text)
        self.assertEqual(
            section.accessory.media.url,
            "https://cdn.example/avatar.png",
        )

    async def test_admin_logs_reply_stays_under_discord_message_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "data"
            data_dir.mkdir()
            (data_dir / "bot.log").write_text(
                "\n".join(f"{index}: " + "x" * 100 for index in range(60)),
                encoding="utf-8",
            )
            cog = AdminCog(SimpleNamespace())
            interaction = Mock()
            interaction.response.send_message = AsyncMock()
            with patch.object(cog, "_can_administer", return_value=True), patch(
                "cogs.admin_cog.runtime.PROJECT_ROOT",
                root,
            ):
                await cog.admin.get_command("logs").callback(
                    cog,
                    interaction,
                    lines=50,
                )

        response = interaction.response.send_message.await_args.args[0]
        self.assertLessEqual(len(response), 2000)
        self.assertTrue(response.endswith("```"))

    async def test_admin_test_alert_delivers_default_and_selected_alert_types(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "data"
            data_dir.mkdir()
            (data_dir / "bot.log").write_text(
                "\n".join(f"recent log line {index}" for index in range(20)),
                encoding="utf-8",
            )
            log_channel = SimpleNamespace(send=AsyncMock())
            owner = SimpleNamespace(
                id=11,
                bot=False,
                roles=[SimpleNamespace(id=601)],
                send=AsyncMock(),
            )
            fake_bot = SimpleNamespace(
                guilds=[SimpleNamespace(members=[owner])],
                get_channel=Mock(return_value=log_channel),
                fetch_channel=AsyncMock(),
            )
            admin = AdminCog(fake_bot)
            command = admin.admin.get_command("test_alert")

            def make_interaction():
                return SimpleNamespace(
                    user=SimpleNamespace(),
                    response=SimpleNamespace(defer=AsyncMock()),
                    followup=SimpleNamespace(send=AsyncMock()),
                )

            default_interaction = make_interaction()
            downtime_interaction = make_interaction()
            with patch.object(
                admin,
                "_can_administer",
                return_value=True,
            ), patch.object(
                admin_module.runtime,
                "PROJECT_ROOT",
                root,
            ), patch.object(
                admin_module.runtime,
                "OWNER_ROLE_IDS",
                {601},
            ), patch.object(
                admin_module.runtime,
                "ALLOWED_ROLE_IDS",
                set(),
            ), patch.dict(
                os.environ,
                {"LOG_CHANNEL_ID": "99"},
                clear=False,
            ):
                await command.callback(admin, default_interaction)
                await command.callback(
                    admin,
                    downtime_interaction,
                    discord.app_commands.Choice(
                        name="Downtime Recovery",
                        value="Downtime Recovery",
                    ),
                )

        self.assertEqual(log_channel.send.await_count, 2)
        self.assertEqual(owner.send.await_count, 2)
        for index, title in enumerate(
            (
                "Voice Channel Reset / Timeout",
                "Downtime Recovery",
            )
        ):
            view = log_channel.send.await_args_list[index].kwargs["view"]
            alert_text = " ".join(
                child.content
                for child in view.walk_children()
                if isinstance(child, discord.ui.TextDisplay)
            )
            self.assertIn(f"Test Alert: {title}", alert_text)
            self.assertIn("Timestamp (WIB)", alert_text)
            self.assertIn("recent log line 19", alert_text)
            self.assertNotIn("recent log line 0", alert_text)
        default_interaction.response.defer.assert_awaited_once_with(
            ephemeral=True
        )
        default_interaction.followup.send.assert_awaited_once_with(
            "Test alert sent: Voice Channel Reset / Timeout.",
            ephemeral=True,
        )

    async def test_translate_message_context_menu_is_registered_and_ephemeral(self):
        tree = SimpleNamespace(
            add_command=Mock(),
            remove_command=Mock(),
        )
        cog = AdminCog(SimpleNamespace(tree=tree))
        cog.register_context_menu()
        registered_names = {
            entry.args[0].name for entry in tree.add_command.call_args_list
        }
        self.assertEqual(
            registered_names,
            {"Edit Bot Message", "Translate to English"},
        )

        interaction = Mock()
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        message = SimpleNamespace(content="안녕하세요")
        with patch(
            "cogs.admin_cog.asyncio.to_thread",
            new_callable=AsyncMock,
            return_value="Hello!",
        ):
            await admin_module.translate_message_to_english.callback(
                interaction,
                message,
            )

        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        interaction.followup.send.assert_awaited_once_with(
            "🌐 English translation:\nHello!",
            ephemeral=True,
        )

    async def test_admin_keeps_only_requested_controls_and_voice_watchdog(self):
        admin = AdminCog(bot.client)
        self.assertEqual(
            {command.name for command in admin.admin.commands},
            {
                "restart",
                "hard_restart",
                "edit_template",
                "reset_template",
                "activity",
                "join",
                "leave",
                "status",
                "sysinfo",
                "logs",
                "backup",
                "set_ig_session",
                "pull_update",
                "test_alert",
            },
        )
        self.assertIn("edit", {command.name for command in admin.get_commands()})
        self.assertTrue(callable(admin.edit_bot_message_context))
        self.assertEqual(
            bot.COG_EXTENSIONS,
            (
                "cogs.runtime_cog",
                "cogs.admin_cog",
                "cogs.tracker_cog",
            ),
        )
        self.assertTrue(bot.client.intents.members)
        self.assertEqual(bot.VOICE_RECONNECT_WATCHDOG_INTERVAL_SECONDS, 60)

    async def test_voice_keepalive_sends_opus_silence_every_15_seconds(self):
        connected = True
        sleeps = []
        voice_client = SimpleNamespace(
            is_connected=lambda: connected,
            send_audio_packet=Mock(),
        )

        async def fake_sleep(delay):
            nonlocal connected
            sleeps.append(delay)
            if len(sleeps) == 2:
                connected = False

        with patch("cogs.admin_cog.asyncio.sleep", side_effect=fake_sleep):
            await admin_module.voice_keepalive_loop(voice_client)

        self.assertEqual(sleeps, [15, 15])
        voice_client.send_audio_packet.assert_called_once_with(
            b"\xf8\xff\xfe",
            encode=False,
        )

    async def test_voice_reconnect_uses_fast_single_flight_retry(self):
        action_order = []
        channel = SimpleNamespace(id=555)
        voice_client = SimpleNamespace(
            is_connected=Mock(return_value=True),
            channel=channel,
        )

        async def disconnect(**kwargs):
            action_order.append("disconnect")

        async def clear_voice_state(**kwargs):
            action_order.append("clear")
            raise RuntimeError("temporary gateway failure")

        stale_voice_client = SimpleNamespace(
            disconnect=AsyncMock(side_effect=disconnect),
            is_connected=Mock(return_value=False),
        )
        guild = SimpleNamespace(
            voice_client=stale_voice_client,
            change_voice_state=AsyncMock(side_effect=clear_voice_state),
        )
        channel.guild = guild
        connect_attempts = 0

        async def connect(**kwargs):
            nonlocal connect_attempts
            connect_attempts += 1
            action_order.append("connect")
            if connect_attempts < 3:
                raise RuntimeError("temporary voice handshake failure")
            guild.voice_client = voice_client
            return voice_client

        channel.connect = AsyncMock(side_effect=connect)
        fake_bot = SimpleNamespace(
            user=SimpleNamespace(id=1),
            get_channel=Mock(return_value=channel),
            fetch_channel=AsyncMock(return_value=channel),
        )
        admin = AdminCog(fake_bot)
        member = SimpleNamespace(id=1, guild=guild)
        before = SimpleNamespace(channel=channel)
        after = SimpleNamespace(channel=None)
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        with patch.object(admin_module.runtime, "client", fake_bot), patch.object(
            admin_module.runtime,
            "target_voice_channel_id",
            555,
        ), patch(
            "cogs.admin_cog.asyncio.sleep",
            side_effect=fake_sleep,
        ), patch.object(
            admin_module,
            "start_voice_keepalive",
        ):
            await admin.on_voice_state_update(member, before, after)
            reconnect_task = admin_module.runtime.voice_reconnect_task
            await admin.on_voice_state_update(member, before, after)
            self.assertIs(admin_module.runtime.voice_reconnect_task, reconnect_task)
            await reconnect_task

        self.assertEqual(sleeps, [0.2, 0.2, 0.4])
        self.assertEqual(channel.connect.await_count, 3)
        self.assertEqual(stale_voice_client.disconnect.await_count, 3)
        self.assertEqual(guild.change_voice_state.await_count, 3)
        self.assertEqual(
            action_order,
            ["clear", "disconnect", "connect"] * 3,
        )
        self.assertTrue(
            all(
                call.kwargs == {"force": True}
                for call in stale_voice_client.disconnect.await_args_list
            )
        )
        self.assertEqual(
            channel.connect.await_args_list[-1].kwargs,
            {"timeout": 12.0, "self_deaf": True, "reconnect": False},
        )

    async def test_voice_reconnect_retries_connect_timeouts_immediately(self):
        channel = SimpleNamespace(id=555)
        voice_client = SimpleNamespace()
        guild = SimpleNamespace(
            voice_client=None,
            change_voice_state=AsyncMock(),
        )
        channel.guild = guild
        channel.connect = AsyncMock(
            side_effect=[
                asyncio.TimeoutError(),
                asyncio.TimeoutError(),
                voice_client,
            ]
        )
        fake_bot = SimpleNamespace(
            user=SimpleNamespace(id=1),
            get_channel=Mock(return_value=channel),
            fetch_channel=AsyncMock(return_value=channel),
        )
        admin = AdminCog(fake_bot)
        member = SimpleNamespace(id=1, guild=guild)
        before = SimpleNamespace(channel=channel)
        after = SimpleNamespace(channel=None)
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        with patch.object(admin_module.runtime, "client", fake_bot), patch.object(
            admin_module.runtime,
            "target_voice_channel_id",
            555,
        ), patch(
            "cogs.admin_cog.asyncio.sleep",
            side_effect=fake_sleep,
        ), patch.object(
            admin_module,
            "start_voice_keepalive",
        ):
            await admin.on_voice_state_update(member, before, after)
            await admin_module.runtime.voice_reconnect_task

        self.assertEqual(sleeps, [0.2, 2.0, 2.0])
        self.assertEqual(channel.connect.await_count, 3)
        self.assertEqual(guild.change_voice_state.await_count, 1)
        self.assertEqual(
            channel.connect.await_args_list[-1].kwargs,
            {"timeout": 12.0, "reconnect": False, "self_deaf": True},
        )

    async def test_admin_join_force_disconnects_instead_of_moving_client(self):
        action_order = []
        existing_channel = SimpleNamespace(id=444)
        existing_voice_client = SimpleNamespace(
            channel=existing_channel,
            is_connected=Mock(return_value=True),
            disconnect=AsyncMock(
                side_effect=lambda **kwargs: action_order.append("disconnect")
            ),
            move_to=AsyncMock(),
        )
        connected_voice_client = SimpleNamespace()
        channel = SimpleNamespace(
            id=555,
            mention="<#555>",
            connect=AsyncMock(
                side_effect=lambda **kwargs: (
                    action_order.append("connect"),
                    connected_voice_client,
                )[1]
            ),
        )
        guild = SimpleNamespace(voice_client=existing_voice_client)
        interaction = SimpleNamespace(
            user=SimpleNamespace(voice=SimpleNamespace(channel=channel)),
            guild=guild,
            response=SimpleNamespace(send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            edit_original_response=AsyncMock(),
        )
        admin = AdminCog(SimpleNamespace())

        with patch.object(
            admin_module,
            "user_has_allowed_role",
            return_value=True,
        ), patch.object(
            admin_module.runtime,
            "target_voice_channel_id",
            None,
        ), patch.object(
            admin_module,
            "update_voice_target_state",
        ), patch.object(
            admin_module,
            "start_voice_keepalive",
        ):
            await admin.admin.get_command("join").callback(
                admin,
                interaction,
            )

        self.assertEqual(action_order, ["disconnect", "connect"])
        existing_voice_client.disconnect.assert_awaited_once_with(force=True)
        existing_voice_client.move_to.assert_not_awaited()
        channel.connect.assert_awaited_once_with(
            self_deaf=True,
            reconnect=False,
        )
        interaction.edit_original_response.assert_awaited_once()

    async def test_saved_voice_restore_disconnects_stale_client_before_connect(self):
        action_order = []
        connected_voice_client = SimpleNamespace()
        stale_voice_client = SimpleNamespace(
            is_connected=Mock(return_value=False),
            disconnect=AsyncMock(
                side_effect=lambda **kwargs: action_order.append("disconnect")
            ),
        )
        guild = SimpleNamespace(voice_client=stale_voice_client)
        channel = SimpleNamespace(
            id=555,
            guild=guild,
            connect=AsyncMock(
                side_effect=lambda **kwargs: (
                    action_order.append("connect"),
                    connected_voice_client,
                )[1]
            ),
        )
        fake_bot = SimpleNamespace(
            get_channel=Mock(return_value=channel),
            fetch_channel=AsyncMock(),
        )
        admin = AdminCog(fake_bot)

        with patch.object(
            admin_module.runtime,
            "load_state",
            return_value={"target_voice_channel_id": 555},
        ), patch.object(
            admin_module.runtime,
            "client",
            fake_bot,
        ), patch.object(
            admin_module.runtime,
            "target_voice_channel_id",
            None,
        ), patch.object(
            admin_module,
            "start_voice_keepalive",
        ):
            await admin.restore_saved_voice_connection()

        self.assertEqual(action_order, ["disconnect", "connect"])
        stale_voice_client.disconnect.assert_awaited_once_with(force=True)
        channel.connect.assert_awaited_once_with(
            self_deaf=True,
            reconnect=False,
        )

    async def test_voice_reconnect_rotates_region_after_three_failures(self):
        channel = SimpleNamespace(id=555, rtc_region=None)
        voice_client = SimpleNamespace(
            is_connected=Mock(return_value=True),
            channel=channel,
        )
        guild = SimpleNamespace(
            voice_client=None,
            change_voice_state=AsyncMock(),
        )
        channel.guild = guild
        connect_attempts = 0

        async def connect(**kwargs):
            nonlocal connect_attempts
            connect_attempts += 1
            if connect_attempts <= 3:
                raise RuntimeError("voice handshake failed")
            guild.voice_client = voice_client
            return voice_client

        channel.connect = AsyncMock(side_effect=connect)
        channel.edit = AsyncMock(return_value=channel)
        fake_bot = SimpleNamespace(
            user=SimpleNamespace(id=1),
            get_channel=Mock(return_value=channel),
            fetch_channel=AsyncMock(return_value=channel),
        )
        admin = AdminCog(fake_bot)
        member = SimpleNamespace(id=1, guild=guild)
        before = SimpleNamespace(channel=channel)
        after = SimpleNamespace(channel=None)
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        with patch.object(admin_module.runtime, "client", fake_bot), patch.object(
            admin_module.runtime,
            "target_voice_channel_id",
            555,
        ), patch(
            "cogs.admin_cog.asyncio.sleep",
            side_effect=fake_sleep,
        ), patch.object(
            admin_module,
            "start_voice_keepalive",
        ):
            await admin.on_voice_state_update(member, before, after)
            reconnect_task = admin_module.runtime.voice_reconnect_task
            await reconnect_task

        channel.edit.assert_awaited_once_with(rtc_region="japan")
        self.assertEqual(channel.connect.await_count, 4)
        self.assertEqual(sleeps, [0.2, 0.2, 0.4])

    async def test_setup_loads_modular_extensions_without_lore_panel(self):
        extensions = []
        fake_bot = SimpleNamespace(
            load_extension=AsyncMock(side_effect=lambda name: extensions.append(name))
        )
        await bot.WebtoonRadarBot.setup_hook(fake_bot)
        self.assertEqual(extensions, list(bot.COG_EXTENSIONS))

    async def test_hot_reload_reloads_each_cog_without_closing_connection(self):
        admin = AdminCog(bot.client)
        interaction = Mock()
        interaction.user.roles = [SimpleNamespace(id=99)]
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        tree = SimpleNamespace(sync=AsyncMock())
        fake_bot = SimpleNamespace(
            tree=tree,
            intents=discord.Intents.none(),
            reload_extension=AsyncMock(),
            get_cog=Mock(return_value=admin),
            close=AsyncMock(),
        )
        admin.bot = fake_bot
        refreshed_runtime = SimpleNamespace()
        with patch.object(
            admin_module, "user_has_owner_role", return_value=True
        ), patch.object(admin_module.runtime, "load_dotenv") as load_dotenv, patch.object(
            admin_module.importlib,
            "import_module",
            return_value=refreshed_runtime,
        ), patch.object(admin_module.runtime, "commands_synced", False):
            await admin.admin.get_command("restart").callback(admin, interaction)

        self.assertEqual(
            [call.args[0] for call in fake_bot.reload_extension.await_args_list],
            list(bot.COG_EXTENSIONS),
        )
        load_dotenv.assert_called_once_with(override=True)
        tree.sync.assert_awaited_once_with()
        fake_bot.close.assert_not_awaited()
        interaction.edit_original_response.assert_awaited_once_with(
            content=(
                "🛋️ Fluffed the pillows! Hot reload complete—same cozy spot, "
                "same connection, no dropped series."
            )
        )


if __name__ == "__main__":
    unittest.main()
