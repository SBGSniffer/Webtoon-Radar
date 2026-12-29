import json
import os
import re
from pathlib import Path
from urllib.parse import (
    parse_qs,
    urlencode,
    urljoin,
    urlparse,
    urlunparse,
)

import feedparser
import instaloader
import requests
from bs4 import BeautifulSoup

from utils.scrapers import (
    WEBTOON_COOKIES,
    WEBTOON_HEADERS,
    get_rss_images,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
TRACKERS_PATH = DATA_DIR / "trackers.json"
STATE_PATH = DATA_DIR / "state.json"
SUPPORTED_LANGUAGES = {"id", "en"}


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary_path.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def load_trackers():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        value = json.loads(TRACKERS_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        value = {"trackers": []}
        save_trackers(value)
        return value["trackers"]
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("trackers"), list)
    ):
        raise ValueError("trackers.json must contain a trackers array.")
    return value["trackers"]


def save_trackers(trackers):
    if not isinstance(trackers, dict):
        trackers = {"trackers": trackers}
    if not isinstance(trackers.get("trackers"), list):
        raise ValueError("Trackers must be stored in a trackers array.")
    _write_json(TRACKERS_PATH, trackers)


def load_tracker_state():
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        state = {}
    if not isinstance(state, dict):
        raise ValueError("state.json must contain a JSON object.")
    tracked_state = state.setdefault("trackers", {})
    if not isinstance(tracked_state, dict):
        raise ValueError("state.json trackers must contain a JSON object.")
    return state


def save_tracker_state(state):
    if not isinstance(state, dict):
        raise ValueError("state.json must contain a JSON object.")
    trackers = state.setdefault("trackers", {})
    if not isinstance(trackers, dict):
        raise ValueError("state.json trackers must contain a JSON object.")
    _write_json(STATE_PATH, state)


def parse_webtoon_url(url, language="auto"):
    if not isinstance(url, str):
        raise ValueError("Enter a WEBTOON series URL.")
    parsed = urlparse(url.strip())
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"webtoons.com", "www.webtoons.com"}
    ):
        raise ValueError("Use an HTTPS URL from www.webtoons.com.")

    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 3 or parts[0] not in SUPPORTED_LANGUAGES:
        raise ValueError("The URL must use a WEBTOON /id/ or /en/ series path.")
    if parts[-1] != "list":
        raise ValueError("The URL must point to a WEBTOON series list page.")

    title_numbers = parse_qs(parsed.query).get("title_no", [])
    if len(title_numbers) != 1 or not title_numbers[0].isdigit():
        raise ValueError("The URL must include one numeric title_no value.")

    source_language = parts[0]
    if language == "auto":
        resolved_language = source_language
    elif language in SUPPORTED_LANGUAGES:
        resolved_language = language
    else:
        raise ValueError("Language must be auto, id, or en.")

    parts[0] = resolved_language
    query = urlencode({"title_no": title_numbers[0]})
    webtoon_url = urlunparse(
        (
            "https",
            "www.webtoons.com",
            "/" + "/".join(parts),
            "",
            query,
            "",
        )
    )
    rss_url = urlunparse(
        (
            "https",
            "www.webtoons.com",
            "/" + "/".join(parts[:-1] + ["rss"]),
            "",
            query,
            "",
        )
    )
    return {
        "language": resolved_language,
        "title_no": title_numbers[0],
        "webtoon_url": webtoon_url,
        "rss_url": rss_url,
        "url_slug": parts[-2],
    }


def webtoon_headers(language):
    if language not in SUPPORTED_LANGUAGES:
        raise ValueError(f"Unsupported WEBTOON language: {language!r}")
    accept_language = (
        "id-ID,id;q=0.9,en;q=0.8"
        if language == "id"
        else "en-US,en;q=0.9"
    )
    return {**WEBTOON_HEADERS, "Accept-Language": accept_language}


def fetch_webtoon_metadata(webtoon_url, language):
    response = requests.get(
        webtoon_url,
        headers=webtoon_headers(language),
        cookies=WEBTOON_COOKIES,
        timeout=30,
    )
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    title = soup.find("meta", attrs={"property": "og:title"})
    if title is not None:
        name = (title.get("content") or "").strip()
    else:
        name = ""
    if not name and soup.title is not None:
        name = soup.title.get_text(" ", strip=True)
    if not name:
        parsed = urlparse(webtoon_url)
        name = parsed.path.rstrip("/").split("/")[-2].replace("-", " ").title()
    name = re.sub(r"\s*[|·-]\s*WEBTOON.*$", "", name, flags=re.IGNORECASE)
    cover = soup.find("meta", attrs={"property": "og:image"})
    return {
        "name": name.strip(),
        "cover_url": (
            (cover.get("content") or "").strip() if cover is not None else ""
        ),
    }


def webtoon_entry_id(entry):
    link = entry.get("link", "")
    episode_numbers = parse_qs(urlparse(link).query).get("episode_no")
    return (episode_numbers or [entry.get("id", link)])[0]


def fetch_latest_episode(tracker):
    response = requests.get(
        tracker["rss_url"],
        headers=webtoon_headers(tracker["language"]),
        cookies=WEBTOON_COOKIES,
        timeout=30,
    )
    response.raise_for_status()
    entries = feedparser.parse(response.content).entries
    if not entries:
        raise RuntimeError(
            f"WEBTOON RSS returned no episodes for {tracker['name']}."
        )
    entry = entries[0]
    episode_id = webtoon_entry_id(entry)
    episode_url = entry.get("link", "")
    if not episode_id or not episode_url:
        raise RuntimeError(
            f"Latest WEBTOON entry for {tracker['name']} is missing an id or URL."
        )
    return {
        "id": episode_id,
        "title": entry.get("title", "New episode"),
        "url": episode_url,
        "release_date": entry.get("published", ""),
        "images": get_rss_images(entry, episode_url),
    }


def fetch_webtoon_episode(tracker, episode_no) -> dict | None:
    episode_no = int(episode_no)
    if episode_no < 1:
        raise ValueError("Episode number must be positive.")
    series_info = parse_webtoon_url(
        tracker["webtoon_url"],
        tracker["language"],
    )
    parsed = urlparse(series_info["webtoon_url"])
    path_parts = parsed.path.rstrip("/").split("/")
    if not path_parts or path_parts[-1] != "list":
        raise ValueError("Tracker URL is not a WEBTOON series list page.")
    path_parts[-1] = "viewer"
    episode_url = urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            "/".join(path_parts),
            "",
            urlencode(
                {
                    "title_no": series_info["title_no"],
                    "episode_no": episode_no,
                }
            ),
            "",
        )
    )
    response = requests.get(
        episode_url,
        headers=webtoon_headers(tracker["language"]),
        cookies=WEBTOON_COOKIES,
        timeout=30,
    )
    if getattr(response, "status_code", None) in {404, 410}:
        return None
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")

    canonical = soup.find("meta", attrs={"property": "og:url"})
    candidate_urls = [
        getattr(response, "url", ""),
        canonical.get("content", "") if canonical else "",
    ]
    for candidate_url in candidate_urls:
        actual_episode = parse_qs(urlparse(candidate_url).query).get(
            "episode_no"
        )
        if actual_episode and actual_episode[0] != str(episode_no):
            return None

    title_node = (
        soup.select_one("h1.sub_title")
        or soup.select_one("#_episodeInfo h1")
        or soup.select_one("h1")
    )
    title = title_node.get_text(" ", strip=True) if title_node else ""
    if not title:
        title_meta = soup.find("meta", attrs={"property": "og:title"})
        title = title_meta.get("content", "") if title_meta else ""
        title = re.sub(r"\s*[|·]\s*WEBTOON.*$", "", title, flags=re.IGNORECASE)
    if not title:
        title = f"Episode {episode_no}"

    images = []
    for image in soup.select("div#_imageList img"):
        image_url = image.get("data-url") or image.get("src")
        if image_url:
            image_url = urljoin(episode_url, image_url)
            if image_url not in images:
                images.append(image_url)
        if len(images) == 3:
            break
    date_node = soup.select_one(".day_info time, .day_info")
    release_date = (
        date_node.get("datetime") or date_node.get_text(" ", strip=True)
        if date_node
        else ""
    )
    return {
        "id": str(episode_no),
        "title": title,
        "url": episode_url,
        "release_date": release_date,
        "images": images,
    }


def fetch_latest_instagram_post(username):
    username = username.strip().lstrip("@")
    if not username:
        raise ValueError("Instagram username cannot be empty.")
    loader = instaloader.Instaloader(
        download_pictures=False,
        download_videos=False,
        download_video_thumbnails=False,
        save_metadata=False,
        quiet=True,
    )
    session_id = os.getenv("IG_SESSIONID", "").strip()
    if session_id:
        loader.context._session.cookies.set(
            "sessionid",
            session_id,
            domain=".instagram.com",
            path="/",
        )
    profile = instaloader.Profile.from_username(loader.context, username)
    post = next(profile.get_posts(), None)
    if post is None:
        return None
    image_urls = []
    if post.typename == "GraphSidecar":
        for node in post.get_sidecar_nodes():
            image_urls.append(node.display_url)
            if len(image_urls) == 3:
                break
    else:
        image_urls.append(post.url)
    comments = []
    comment_payload = getattr(post, "_node", {})
    if isinstance(comment_payload, dict):
        comment_data = comment_payload.get("edge_media_to_parent_comment") or {}
        edges = comment_data.get("edges", []) if isinstance(comment_data, dict) else []
        for edge in edges[:12]:
            node = edge.get("node", {}) if isinstance(edge, dict) else {}
            if not isinstance(node, dict):
                continue
            owner = node.get("owner") or node.get("user") or {}
            if not isinstance(owner, dict):
                owner = {}
            author = owner.get("username") or node.get("username")
            body = node.get("text")
            likes = (node.get("edge_liked_by") or {}).get("count", 0)
            if not author or body is None:
                continue
            try:
                likes = int(likes or 0)
            except (TypeError, ValueError):
                likes = 0
            comments.append(
                {"author": str(author), "body": str(body), "likes": likes}
            )
    return {
        "id": post.shortcode,
        "url": f"https://www.instagram.com/p/{post.shortcode}/",
        "caption": post.caption or "",
        "posted_at": post.date,
        "images": image_urls,
        "comments": comments,
    }


def slugify(value):
    slug = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    return slug or "webtoon"
