import json
import logging
import os
from copy import deepcopy
from pathlib import Path

TEMPLATES_PATH = Path(__file__).resolve().parent.parent / "data" / "templates.json"

DEFAULT_TEMPLATES = {
    "webtoon": {
        "header": "🛋️✨ **New WEBTOON Episode Released!**\n**{series_name} {language_badge}**\n### {title}",
        "footer": "-# {release_subtext} • Snuggle in for a fresh chapter on WEBTOON!",
    },
    "instagram": {
        "header": "{role_mention}📸 **Creator Instagram Update from @{username}—a little something new!**",
        "footer": "> {caption}\n\n-# Posted {posted_at} • Shared by @{username}—enjoy!",
    },
}


def _merge_template_defaults(default, stored):
    if isinstance(default, dict):
        if not isinstance(stored, dict):
            return deepcopy(default)
        return {
            key: _merge_template_defaults(value, stored.get(key))
            for key, value in default.items()
        }
    return stored if isinstance(stored, str) else default


def _write_templates(templates):
    TEMPLATES_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = TEMPLATES_PATH.with_suffix(".json.tmp")
    try:
        temporary_path.write_text(
            json.dumps(templates, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary_path, TEMPLATES_PATH)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def load_templates():
    TEMPLATES_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        stored = json.loads(TEMPLATES_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        templates = deepcopy(DEFAULT_TEMPLATES)
        _write_templates(templates)
        return templates
    except (OSError, json.JSONDecodeError):
        logging.exception(
            "Could not load message templates from %s; using defaults.",
            TEMPLATES_PATH,
        )
        return deepcopy(DEFAULT_TEMPLATES)
    if not isinstance(stored, dict):
        logging.warning(
            "Message templates in %s are not a JSON object; using defaults.",
            TEMPLATES_PATH,
        )
        return deepcopy(DEFAULT_TEMPLATES)
    return _merge_template_defaults(DEFAULT_TEMPLATES, stored)


def get_template(template_name, page=1):
    templates = load_templates()
    if template_name not in DEFAULT_TEMPLATES:
        raise KeyError(f"Unknown template: {template_name}")
    if page != 1:
        raise ValueError(f"{template_name} only has page 1.")
    return deepcopy(templates[template_name])


def save_template(template_name, page=1, **fields):
    if template_name not in DEFAULT_TEMPLATES:
        raise KeyError(f"Unknown template: {template_name}")
    if page != 1:
        raise ValueError(f"{template_name} only has page 1.")
    templates = load_templates()
    current = templates[template_name]
    for key, value in fields.items():
        if key not in current or not isinstance(value, str):
            raise ValueError(f"Invalid {template_name} template field: {key}")
        current[key] = value
    _write_templates(templates)
    return deepcopy(current)


def reset_template(template_name, page=1):
    if template_name not in DEFAULT_TEMPLATES:
        raise KeyError(f"Unknown template: {template_name}")
    if page != 1:
        raise ValueError(f"{template_name} only has page 1.")
    templates = load_templates()
    templates[template_name] = deepcopy(DEFAULT_TEMPLATES[template_name])
    _write_templates(templates)
    return get_template(template_name)


def format_template(template_name, field, fallback=None, **values):
    current = get_template(template_name).get(field)
    default = DEFAULT_TEMPLATES[template_name].get(field)
    if not isinstance(current, str):
        current = default
    context = {key: str(value) for key, value in values.items()}
    try:
        return current.format_map(context)
    except (KeyError, ValueError, IndexError, AttributeError):
        logging.warning(
            "Could not format %s.%s; using its default text.",
            template_name,
            field,
            exc_info=True,
        )
        replacement = fallback if fallback is not None else default
        try:
            return replacement.format_map(context)
        except (KeyError, ValueError, IndexError, AttributeError):
            logging.exception(
                "Could not format the default %s.%s template.",
                template_name,
                field,
            )
            return replacement
