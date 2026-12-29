import json
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_PATH = DATA_DIR / "state.json"


def load_state():
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise ValueError("state.json must contain a JSON object.")
    return state


def save_state(state):
    if not isinstance(state, dict):
        raise ValueError("state.json must contain a JSON object.")
    temporary_path = STATE_PATH.with_suffix(".tmp")
    try:
        temporary_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary_path, STATE_PATH)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def main():
    trackers_path = DATA_DIR / "trackers.json"
    try:
        registry = json.loads(trackers_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        registry = {"trackers": []}
        trackers_path.write_text(
            json.dumps(registry, indent=2) + "\n",
            encoding="utf-8",
        )
    if not isinstance(registry, dict) or not isinstance(
        registry.get("trackers"), list
    ):
        raise ValueError("trackers.json must contain a trackers array.")
    print(f"{len(registry['trackers'])} tracker(s) configured.")


if __name__ == "__main__":
    main()
