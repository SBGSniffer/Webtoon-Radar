import os

import discord

from utils.scrapers import format_release_date
from utils.templates import format_template

LANGUAGE_BADGES = {"id": "[ID]", "en": "[EN]"}
WARM_PILLOW_ACCENT = 0xF59E0B
DEFAULT_MOM_ROLE_ID = "1585770686763503748"


def _instagram_translation_block(
    translated_caption,
    available_characters,
):
    translation = " ".join(str(translated_caption or "").split())
    if not translation:
        return None
    heading = "### 🌐 English Translation\n"
    content_limit = max(0, available_characters - len(heading))
    if not content_limit:
        return None
    if len(translation) > content_limit:
        translation = translation[:content_limit - 1].rstrip() + "…"
    return heading + translation


def warm_pillow_whois_card(
    avatar_url,
    reading_shelf_mention="#entertainment-hub",
):
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_color=WARM_PILLOW_ACCENT)
    container.add_item(discord.ui.TextDisplay("## 🛋️ Who is Warm Pillow?"))
    mom_role_id = os.getenv("MOM_ROLE_ID", DEFAULT_MOM_ROLE_ID).strip()
    if not mom_role_id.isdigit():
        mom_role_id = DEFAULT_MOM_ROLE_ID
    mom_reference = f"Mom (<@&{mom_role_id}>)"
    lore = (
        f"{mom_reference} wanted a cozy way to keep track of every other WEBTOON "
        "series and creator update without endlessly refreshing feeds—so "
        "while my sibling Couch Warmer guards the Phantom Realm shift, Mom "
        "curled me up right here on Lunar Star's reading couch! Fresh "
        "Indonesian & English episode drops and creator posts from Instagram "
        "land neatly in their own threads."
    )
    if avatar_url:
        container.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay(lore),
                accessory=discord.ui.Thumbnail(
                    avatar_url,
                    description="Warm Pillow",
                ),
            )
        )
    else:
        container.add_item(discord.ui.TextDisplay(lore))
    container.add_item(discord.ui.TextDisplay("### Out in the open"))
    container.add_item(
        discord.ui.TextDisplay(
            "`/whois` · `/ping`\n"
            "A little wave, a cozy introduction, or a quick connection check."
        )
    )
    container.add_item(discord.ui.TextDisplay("### Our reading shelf"))
    container.add_item(
        discord.ui.TextDisplay(
            f"Find the WEBTOON reading shelf in {reading_shelf_mention}. "
            "I'll keep it warm for Mom and the whole Lunar Star community. 🧡"
        )
    )
    view.add_item(container)
    return view


def warm_pillow_ping_card(gateway_latency, api_latency, avatar_url=None):
    gateway = f"{gateway_latency:.0f} ms"
    api = f"{api_latency:.0f} ms" if api_latency is not None else "Unavailable"
    metrics = (
        "```text\n"
        f"{'Gateway':<18}{'Discord API':<12}\n"
        f"{gateway:<18}{api}\n"
        "```"
    )
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_color=WARM_PILLOW_ACCENT)
    container.add_item(
        discord.ui.TextDisplay("## 🛋️ Warm Pillow Radar Ping")
    )
    metric_text = discord.ui.TextDisplay(metrics)
    if avatar_url:
        container.add_item(
            discord.ui.Section(
                metric_text,
                accessory=discord.ui.Thumbnail(
                    avatar_url,
                    description="Warm Pillow",
                ),
            )
        )
    else:
        container.add_item(metric_text)
    container.add_item(discord.ui.TextDisplay(
        "Wide awake on Mom's reading couch and scanning Lunar Star's "
        "shelves. ✨"
    ))
    view.add_item(container)
    return view


def webtoon_payload(
    title,
    episode_url,
    release_date=None,
    *,
    series_name="Webtoon Radar",
    series_url=None,
    language="en",
    image_urls=None,
):
    if language not in LANGUAGE_BADGES:
        raise ValueError(f"Unsupported WEBTOON language: {language!r}")
    release_text = format_release_date(release_date)
    header = format_template(
        "webtoon",
        "header",
        series_name=series_name,
        language_badge=LANGUAGE_BADGES[language],
        title=title,
    )
    footer = format_template(
        "webtoon",
        "footer",
        release_date=release_text,
        release_subtext=(
            f"Released {release_text}" if release_text else "New episode"
        ),
        series_name=series_name,
        language_badge=LANGUAGE_BADGES[language],
        title=title,
        episode_url=episode_url,
    )
    urls = [url for url in (image_urls or []) if url][:3]
    components = [
        {"type": 10, "content": header},
        {"type": 14, "divider": True, "spacing": 1},
        {"type": 10, "content": footer},
    ]
    if urls:
        components.append(
            {
                "type": 12,
                "items": [{"media": {"url": url}} for url in urls],
            }
        )
    buttons = [
        {
            "type": 2,
            "style": 5,
            "label": "Read episode",
            "url": episode_url,
        }
    ]
    if series_url:
        buttons.append(
            {
                "type": 2,
                "style": 5,
                "label": "Series page",
                "url": series_url,
            }
        )
    components.append({"type": 1, "components": buttons})
    return {
        "username": "Webtoon Radar",
        "flags": 32768,
        "components": [
            {
                "type": 17,
                "accent_color": WARM_PILLOW_ACCENT,
                "components": components,
            }
        ],
    }


def webtoon_layout_view(
    tracker,
    episode,
    cover_url=None,
    role_id=None,
):
    language = tracker["language"]
    badge = LANGUAGE_BADGES[language]
    release_date = format_release_date(episode.get("release_date"))
    description = (
        f"<@&{role_id}>\n" if role_id else ""
    ) + format_template(
        "webtoon",
        "header",
        series_name=tracker["name"],
        language_badge=badge,
        title=episode["title"],
    )
    footer = format_template(
        "webtoon",
        "footer",
        release_subtext=release_date or "New episode",
        series_name=tracker["name"],
        language_badge=badge,
        title=episode["title"],
        episode_url=episode["url"],
    )
    container = discord.ui.Container(accent_color=WARM_PILLOW_ACCENT)
    container.add_item(discord.ui.TextDisplay(description))
    container.add_item(discord.ui.TextDisplay(footer))
    images = []
    for url in episode.get("images", []):
        if url and url not in images:
            images.append(url)
    if cover_url and cover_url not in images:
        images.append(cover_url)
    if images:
        gallery = discord.ui.MediaGallery()
        for image_url in images[:3]:
            gallery.add_item(media=image_url)
        container.add_item(gallery)
    buttons = [
        discord.ui.Button(
            style=discord.ButtonStyle.link,
            label="Read episode",
            url=episode["url"],
        ),
        discord.ui.Button(
            style=discord.ButtonStyle.link,
            label="Series page",
            url=tracker["webtoon_url"],
        ),
    ]
    container.add_item(discord.ui.ActionRow(*buttons))
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


def instagram_payload(
    shortcode,
    caption,
    image_urls,
    posted_at=None,
    role_id=None,
    *,
    username="creator",
    translated_caption=None,
):
    caption = caption.strip() or "(No caption)"
    if len(caption) > 1500:
        caption = caption[:1497].rstrip() + "..."
    if hasattr(posted_at, "strftime"):
        posted_at = posted_at.strftime("%Y-%m-%d")
    posted_at = posted_at or "Unknown date"
    role_id = str(role_id).strip() if role_id else ""
    valid_role_id = role_id if role_id.isdigit() else None
    role_mention = f"<@&{valid_role_id}>\n" if valid_role_id else ""
    header = format_template(
        "instagram",
        "header",
        role_mention=role_mention,
        username=username,
    )
    footer = format_template(
        "instagram",
        "footer",
        caption=caption,
        posted_at=posted_at,
        shortcode=shortcode,
        username=username,
    )
    header = header[:800]
    footer = footer[:2200]
    translation_text = _instagram_translation_block(
        translated_caption,
        3850 - len(header) - len(footer) - len("\n\n"),
    )
    if translation_text:
        caption_end = footer.find(caption)
        if caption_end >= 0:
            caption_end += len(caption)
            footer = (
                footer[:caption_end]
                + "\n\n"
                + translation_text
                + footer[caption_end:]
            )
    components = [
        {"type": 10, "content": header},
        {"type": 14, "divider": True, "spacing": 1},
        {"type": 10, "content": footer},
    ]
    if translation_text and caption not in footer:
        components.append({"type": 10, "content": translation_text})
    images = [url for url in image_urls if url][:3]
    if images:
        components.append(
            {
                "type": 12,
                "items": [{"media": {"url": url}} for url in images],
            }
        )
    components.append(
        {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": 5,
                    "label": "View post",
                    "url": f"https://www.instagram.com/p/{shortcode}/",
                },
                {
                    "type": 2,
                    "style": 5,
                    "label": "Creator profile",
                    "url": f"https://www.instagram.com/{username}/",
                },
            ],
        }
    )
    return {
        "username": "Webtoon Radar",
        "flags": 32768,
        "allowed_mentions": {
            "parse": [],
            "roles": [valid_role_id] if valid_role_id else [],
        },
        "components": [
            {
                "type": 17,
                "accent_color": WARM_PILLOW_ACCENT,
                "components": components,
            }
        ],
    }


def instagram_layout_view(post, username, translated_caption=None):
    caption = (post.get("caption") or "").strip() or "(No caption)"
    if len(caption) > 1500:
        caption = caption[:1497].rstrip() + "..."
    posted_at = post.get("posted_at")
    if hasattr(posted_at, "strftime"):
        posted_at = posted_at.strftime("%Y-%m-%d")
    posted_at = posted_at or "Unknown date"
    container = discord.ui.Container(accent_color=WARM_PILLOW_ACCENT)
    header = format_template(
        "instagram",
        "header",
        role_mention="",
        username=username,
    )
    footer = format_template(
        "instagram",
        "footer",
        caption=caption,
        posted_at=posted_at,
        shortcode=post.get("id", ""),
        username=username,
    )
    header = header[:800]
    footer = footer[:2200]
    translation_text = _instagram_translation_block(
        translated_caption,
        3850 - len(header) - len(footer) - len("\n\n"),
    )
    if translation_text:
        caption_end = footer.find(caption)
        if caption_end >= 0:
            caption_end += len(caption)
            footer = (
                footer[:caption_end]
                + "\n\n"
                + translation_text
                + footer[caption_end:]
            )
    container.add_item(discord.ui.TextDisplay(header))
    container.add_item(discord.ui.TextDisplay(footer))
    if translation_text and caption not in footer:
        container.add_item(discord.ui.TextDisplay(translation_text))
    image_urls = [url for url in post.get("images", []) if url][:3]
    if image_urls:
        gallery = discord.ui.MediaGallery()
        for image_url in image_urls:
            gallery.add_item(media=image_url)
        container.add_item(gallery)
    container.add_item(
        discord.ui.ActionRow(
            discord.ui.Button(
                style=discord.ButtonStyle.link,
                label="View post",
                url=post["url"],
            ),
            discord.ui.Button(
                style=discord.ButtonStyle.link,
                label="Creator profile",
                url=f"https://www.instagram.com/{username}/",
            ),
        )
    )
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


def build_webtoon_announcement(
    title,
    episode_url,
    thumbnail_url,
    cover_url,
    preview2_url=None,
    release_date=None,
    *,
    series_name="Webtoon Radar",
    series_url=None,
    language="en",
):
    images = [thumbnail_url, preview2_url]
    if cover_url:
        images.append(cover_url)
    payload = webtoon_payload(
        title,
        episode_url,
        release_date,
        series_name=series_name,
        series_url=series_url,
        language=language,
        image_urls=images,
    )
    return payload, []
