import io
import logging
import time
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from PIL import Image

WEBTOON_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.webtoons.com/",
}
WEBTOON_COOKIES = {"pagGDPR": "true", "ageGatePass": "true"}
COVER_BACKGROUND = (40, 120, 210)


def download_webtoon_image(url, background=(255, 255, 255)):
    for attempt in range(1, 4):
        try:
            response = requests.get(
                url,
                headers=WEBTOON_HEADERS,
                cookies=WEBTOON_COOKIES,
                timeout=30,
            )
            response.raise_for_status()
            break
        except requests.exceptions.RequestException as error:
            delay = attempt * 2
            next_action = "retrying" if attempt < 3 else "giving up"
            logging.warning(
                "WEBTOON image download failed (attempt %d/3); %s in "
                "%d seconds: %s",
                attempt,
                next_action,
                delay,
                error,
            )
            time.sleep(delay)
            if attempt == 3:
                raise

    with Image.open(io.BytesIO(response.content)) as source:
        source.seek(0)
        source.load()
        rgba = source.convert("RGBA")
    canvas = Image.new("RGBA", rgba.size, (*background, 255))
    canvas.alpha_composite(rgba)
    output = io.BytesIO()
    canvas.convert("RGB").save(output, format="JPEG", quality=90, optimize=True)
    output.seek(0)
    return output


def crop_thumbnail_variant(image_buffer):
    with Image.open(io.BytesIO(image_buffer.getvalue())) as source:
        width, height = source.size
        crop_width = max(1, int(width * 0.7))
        crop_height = max(1, int(height * 0.7))
        left = (width - crop_width) // 2
        top = (height - crop_height) // 2
        cropped = source.crop(
            (left, top, left + crop_width, top + crop_height)
        )
    output = io.BytesIO()
    cropped.convert("RGB").save(
        output, format="JPEG", quality=90, optimize=True
    )
    output.seek(0)
    return output


def format_release_date(value):
    if not value:
        return ""
    released = None
    if isinstance(value, datetime):
        released = value.date()
    elif isinstance(value, date):
        released = value
    elif hasattr(value, "tm_year"):
        try:
            released = date(value.tm_year, value.tm_mon, value.tm_mday)
        except (AttributeError, TypeError, ValueError):
            released = None
    elif isinstance(value, str):
        value = value.strip()
        for date_format in ("%b %d, %Y", "%Y-%m-%d", "%m/%d/%Y"):
            try:
                released = datetime.strptime(value, date_format).date()
                break
            except ValueError:
                continue
        if released is None:
            try:
                released = parsedate_to_datetime(value).date()
            except (TypeError, ValueError, OverflowError):
                try:
                    released = datetime.fromisoformat(
                        value.replace("Z", "+00:00")
                    ).date()
                except ValueError:
                    pass
    return f"{released:%b} {released.day}, {released.year}" if released else ""


def get_chapter_preview(episode_url):
    try:
        response = requests.get(
            episode_url,
            headers=WEBTOON_HEADERS,
            cookies=WEBTOON_COOKIES,
            timeout=20,
        )
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        images = soup.select("div#_imageList img")
        if images:
            target = images[2] if len(images) >= 3 else images[0]
            raw_url = target.get("data-url") or target.get("src")
            if raw_url:
                return urljoin(episode_url, raw_url)
    except requests.RequestException as error:
        logging.warning(
            "Could not fetch episode preview %s: %s", episode_url, error
        )
    return None


def get_og_image(url, headers=None, cookies=None):
    response = requests.get(
        url, headers=headers, cookies=cookies, timeout=30
    )
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    image = soup.find("meta", attrs={"property": "og:image"})
    if image and image.get("content"):
        return urljoin(url, image["content"])
    return None


def get_rss_images(entry, base_url=None):
    images = []

    def add_image(url):
        if not url:
            return
        resolved_url = urljoin(base_url, url) if base_url else url
        if resolved_url not in images:
            images.append(resolved_url)

    for key in ("media_thumbnail", "media_content"):
        for item in entry.get(key, []):
            if item.get("url"):
                add_image(item["url"])
    for item in entry.get("links", []):
        if item.get("rel") == "enclosure" and item.get("href"):
            add_image(item["href"])
    contents = [item.get("value", "") for item in entry.get("content", [])]
    if entry.get("summary"):
        contents.append(entry["summary"])
    for value in contents:
        soup = BeautifulSoup(value, "html.parser")
        for image in soup.find_all("img", src=True):
            add_image(image["src"])
    return images


def translate_caption_to_english(text: str) -> str | None:
    caption = " ".join(str(text or "").split())
    if not caption:
        return None

    try:
        from deep_translator import GoogleTranslator

        translated = GoogleTranslator(
            source="auto",
            target="en",
        ).translate(caption)
    except Exception as error:
        logging.warning(
            "GoogleTranslator caption translation failed (%s); trying the "
            "HTTP translation fallback.",
            type(error).__name__,
        )
        translated = None
    if isinstance(translated, str):
        translated = " ".join(translated.split())
        if translated and translated.casefold() != caption.casefold():
            return translated
        logging.warning(
            "GoogleTranslator returned empty or unchanged caption; trying "
            "the HTTP translation fallback."
        )
    else:
        logging.warning(
            "GoogleTranslator returned no text; trying the HTTP translation "
            "fallback."
        )

    try:
        response = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": "auto",
                "tl": "en",
                "dt": "t",
                "q": caption,
            },
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        segments = payload[0]
        translated = "".join(
            segment[0]
            for segment in segments
            if (
                isinstance(segment, list)
                and segment
                and isinstance(segment[0], str)
            )
        )
        translated = " ".join(translated.split())
    except Exception as error:
        logging.warning(
            "HTTP caption translation failed (%s).",
            type(error).__name__,
        )
        return None

    if not translated or translated.casefold() == caption.casefold():
        logging.warning(
            "HTTP caption translation returned empty or unchanged text."
        )
        return None
    return translated


