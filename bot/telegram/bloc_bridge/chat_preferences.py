"""Persistent per-chat preferences for Telegram bridge behavior."""

import json
import os
import threading

from .bridge_config import CHAT_PREFERENCES_PATH


_LOCK = threading.RLock()


def _read():
    try:
        with open(CHAT_PREFERENCES_PATH, encoding="utf-8") as file:
            preferences = json.load(file)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    if not isinstance(preferences, dict):
        return {}
    result = {}
    for chat_id, value in preferences.items():
        if not isinstance(chat_id, (str, int)):
            continue
        if type(value) is bool:
            # Preserve the original on-disk format while migrating preferences lazily.
            value = {"intermediates_enabled": value}
        if not isinstance(value, dict):
            continue
        result[str(chat_id)] = {
            "intermediates_enabled": value.get("intermediates_enabled") is True,
            "model": (
                value.get("model")
                if isinstance(value.get("model"), str) and value.get("model")
                else None
            ),
        }
    return result


def _update(chat_id, key, value):
    preferences = _read()
    entry = preferences.setdefault(
        str(chat_id), {"intermediates_enabled": False, "model": None}
    )
    if value is None:
        entry.pop(key, None)
    else:
        entry[key] = value
    temporary_path = CHAT_PREFERENCES_PATH + ".tmp"
    directory = os.path.dirname(CHAT_PREFERENCES_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    descriptor = os.open(
        temporary_path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        0o600,
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        os.fchmod(file.fileno(), 0o600)
        json.dump(preferences, file)
    os.replace(temporary_path, CHAT_PREFERENCES_PATH)


def intermediates_enabled(chat_id):
    """Return whether intermediate assistant replies are enabled for one chat."""
    with _LOCK:
        entry = _read().get(str(chat_id), {})
        return entry.get("intermediates_enabled", False)


def set_intermediates_enabled(chat_id, enabled):
    """Persist the intermediate-reply preference for one chat atomically."""
    if type(enabled) is not bool:
        raise ValueError("intermediate-reply preference must be a boolean")
    with _LOCK:
        _update(chat_id, "intermediates_enabled", enabled)


def selected_model(chat_id):
    """Return the model explicitly selected for one chat, if any."""
    with _LOCK:
        entry = _read().get(str(chat_id), {})
        return entry.get("model")


def set_selected_model(chat_id, model):
    """Persist or clear one chat's model selection atomically."""
    if model is not None and (not isinstance(model, str) or not model):
        raise ValueError("model preference must be a non-empty string or None")
    with _LOCK:
        _update(chat_id, "model", model)
