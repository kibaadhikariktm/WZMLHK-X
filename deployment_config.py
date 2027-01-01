"""Shared, opt-in deployment configuration policy (no bot or DB imports).

The mode and deployment identity always come from the deployment itself.
Keeping this independent of bot startup lets update.py use exactly the same policy.
"""
from importlib import import_module
from os import environ

MODE_KEY = "USE_MONGODB_CONFIG"
DEPLOYMENT_KEYS = frozenset({MODE_KEY, "BOT_TOKEN", "DATABASE_URL", "BASE_URL"})
DB_ATTEMPTS = 3
DB_TIMEOUT = 6  # seconds per configuration read
DB_RETRY_DELAY = 1


def auto_update_enabled(value=True):
    """A missing setting defaults to ON; invalid saved values never enable updates."""
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def read_local_config():
    try:
        settings = import_module("config")
    except ModuleNotFoundError as exc:
        if exc.name != "config":
            raise
        return {}
    return {
        key: value.strip() if isinstance(value, str) else value
        for key, value in vars(settings).items()
        if not key.startswith("__")
    }


def mongo_mode(local, env=None):
    if env is None:
        env = environ
    value = env.get(MODE_KEY, local.get(MODE_KEY, False))
    value = str(value).strip().lower()
    if value in ("true", "1", "yes", "on"):
        return True
    if value in ("false", "0", "no", "off", ""):
        return False
    raise ValueError("USE_MONGODB_CONFIG must be True or False.")


def deployment_values(local, env=None):
    if env is None:
        env = environ
    values = {MODE_KEY: True}
    for key in ("BOT_TOKEN", "DATABASE_URL", "BASE_URL"):
        value = env.get(key, local.get(key, ""))
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string in MongoDB config mode.")
        values[key] = value.strip()
    bot_id, _, secret = values["BOT_TOKEN"].partition(":")
    if not bot_id.isdigit() or not secret:
        raise ValueError("USE_MONGODB_CONFIG requires a valid deployment BOT_TOKEN.")
    if not values["DATABASE_URL"]:
        raise ValueError("USE_MONGODB_CONFIG requires a deployment DATABASE_URL.")
    # An explicitly empty BASE_URL disables it; never fall back to the saved URL.
    values["BASE_URL"] = values["BASE_URL"].rstrip("/")
    return values


def saved_values(document):
    """Reject an unseeded/incomplete identity record, never mix in local settings."""
    if not document:
        raise ValueError(
            "USE_MONGODB_CONFIG: no saved configuration for this bot. "
            "Start once with USE_MONGODB_CONFIG=False to initialize it."
        )
    missing = [
        key for key in ("OWNER_ID", "TELEGRAM_API", "TELEGRAM_HASH")
        if not document.get(key) or not str(document[key]).strip()
    ]
    for key in ("OWNER_ID", "TELEGRAM_API"):
        try:
            valid = int(document.get(key, 0)) != 0
        except (ValueError, TypeError):
            valid = False
        if not valid and key not in missing:
            missing.append(key)
    if missing:
        raise ValueError(
            "USE_MONGODB_CONFIG: saved configuration is missing "
            + ", ".join(missing)
            + ". Initialize/repair it with the mode disabled."
        )
    return {key: value for key, value in document.items()
            if key != "_id" and key not in DEPLOYMENT_KEYS}


def editable_key(key, enabled):
    return key != MODE_KEY and (not enabled or key not in DEPLOYMENT_KEYS)


def persistable_values(values, enabled):
    return {key: value for key, value in values.items()
            if editable_key(key, enabled)}
