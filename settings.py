"""Validate only explicitly configured public bindings."""

import hashlib
import json
import re
from pathlib import Path

from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path


def settings(config):
    """Flatten declared settings, ignoring legacy or undeclared credentials."""
    schema = json.loads(Path(__file__).with_name("_conf_schema.json").read_text("utf8"))
    values = {}
    for group, section in schema.items():
        source = config.get(group, {})
        if not isinstance(source, dict):
            source = {}
        for key, item in section["items"].items():
            default = item["default"]
            v = source.get(key, default)
            if type(v) is not type(default):
                v = default
            if isinstance(v, str):
                v = v.strip()
            if "slider" in item:
                bounds = item["slider"]
                v = max(bounds["min"], min(bounds["max"], v))
            values[key] = v
    for k in ("recall_plugin", "peer_plugin", "reading_plugin", "stats_plugin"):
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,95}", values[k]):
            values[k] = ""
    if not re.fullmatch("[1-9][0-9]{0,11}", values["social_kin"]):
        values["social_kin"] = ""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+\.(db|sqlite3)", values["peer_database"]):
        values["peer_receipts"] = False
    if not values["peer_enabled"] or not values["peer_plugin"]:
        values["peer_receipts"] = False
    for pair in (("bedtime", "wake"), ("contact_start", "contact_end")):
        a, b = (values[k] for k in pair)
        if a == b or not all(
            re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", v) for v in (a, b)
        ):
            if pair[0] == "bedtime" and (a or b):
                values["enabled"] = False
            for k in pair:
                values[k] = ""
    values["contact"] = bool(
        values["contact"] and values["contact_provider"] and values["contact_start"]
    )
    values["world_enabled"] = bool(
        values["world_enabled"]
        and all(
            values[k]
            for k in (
                "world_base_url",
                "world_api_key",
                "world_state_path",
                "world_notify_path",
            )
        )
    )
    values["world_auto_wake"] = (
        values["world_auto_wake"] and values["world_wake_output"]
    )
    values["diary_enabled"] = bool(values["diary_enabled"] and values["diary_folder"])
    values["recall_enabled"] = bool(
        values["recall_enabled"] and values["recall_plugin"]
    )
    return values


def profile(config):
    """Keep each principal and peer binding in a separate data directory."""
    key = [config["owner_session"], config["persona_id"]]
    if config["peer_enabled"]:
        key.extend(
            config[k]
            for k in ("peer_plugin", "peer_session", "peer_node", "local_node")
        )
    digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()
    return (
        Path(get_astrbot_plugin_data_path())
        / "astrbot_plugin_fish_tide"
        / "profiles"
        / digest
    )


def confined(root, relative):
    """Require a relative path without parent traversal or linked components."""
    root = Path(root).resolve(strict=True)
    path = Path(relative)
    if (
        not relative
        or path.anchor
        or not path.parts
        or any(
            part in (".", "..") or ":" in part or "\\" in part for part in path.parts
        )
    ):
        raise ValueError("Unsafe relative directory")
    current = root
    for part in path.parts:
        current = current / part
        if (
            current.is_symlink()
            or current.is_junction()
            or current.resolve(strict=True) != current
        ):
            raise ValueError("Linked path")
    if not current.is_relative_to(root) or not current.is_dir():
        raise ValueError("Unsafe directory")
    return current
