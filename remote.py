"""Owner-only actions for the paired Tide dashboard."""

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing

from . import bridge, budget

WORLD = {"世界刷新", "世界唤醒", "世界暂停", "世界恢复"}
FIELDS = {
    **budget.FIELDS,
    **dict.fromkeys(WORLD, set()),
    **dict.fromkeys(("完成", "取消", "确认失约", "撤销失约", "补救完成"), {"id"}),
    "修改": {"id", "text", "deadline"},
    "约定": {"text", "deadline"},
    "添加日期": {"day", "text"},
    "移除日期": {"day", "text"},
    "layout": {"pins"},
}
STALE = {"ok": False, "error": "对端的状态已变化或页面已过期，请刷新后核对。"}
UNCERTAIN = {"ok": False, "error": "尚未取得对端回执，请刷新核对。不会自动重发。"}
_SECRET = secrets.token_bytes(32)


def valid(data, *, world_enabled=None):
    """Restrict commands to the visible Tide controls and exact argument shapes."""
    if not isinstance(data, dict) or data.get("target") != "peer":
        return False
    op = data.get("op")
    if not isinstance(op, str) or op not in FIELDS:
        return False
    if set(data) != FIELDS[op] | {"op", "target", "ticket", "request_id"}:
        return False
    if any(not isinstance(v, str) for k, v in data.items() if k != "pins"):
        return False
    if not re.fullmatch(r"[0-9a-f]{32}", data["request_id"]) or not re.fullmatch(
        r"[0-9]{10}\.[0-9a-f]{64}", data["ticket"]
    ):
        return False
    if "id" in data and not 1 <= len(data["id"]) <= 512:
        return False
    if "text" in data and not 1 <= len(data["text"].strip()) <= (
        40 if "day" in data else 120
    ):
        return False
    if "day" in data and not re.fullmatch("[0-9]{1,2}-[0-9]{1,2}", data["day"]):
        return False
    if data.get("deadline") and not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", data["deadline"]
    ):
        return False
    if "pins" in data and (
        not isinstance(data["pins"], list)
        or len(data["pins"]) > 17
        or any(not isinstance(k, str) or len(k) > 24 for k in data["pins"])
    ):
        return False
    if world_enabled is False and (
        op in WORLD
        or op in budget.FIELDS
        or (op == "layout" and not set(data["pins"]) <= bridge.COMPANION_PINS)
    ):
        return False
    return len(json.dumps(data, ensure_ascii=False).encode()) <= 4096


def _latest(db):
    db.execute("""CREATE TABLE IF NOT EXISTS tide_remote_actions(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, rid TEXT UNIQUE NOT NULL,
        digest TEXT NOT NULL, op TEXT NOT NULL, stamp REAL NOT NULL, status TEXT NOT NULL)""")
    return db.execute(
        "SELECT seq,op,stamp,status FROM tide_remote_actions ORDER BY seq DESC LIMIT 1"
    ).fetchone()


def _ticket(path, stamp, life, pins, paused, last, mode):
    rows = []
    for row in life["items"]:
        if row["kind"] not in ("约定", "串门约定") or row["status"] not in (
            "待定",
            "失约",
            "待复核",
        ):
            continue
        info = row.get("info") or {}
        rows.append(
            [
                row["id"],
                row["kind"],
                row["status"],
                row["body"],
                row["expires"],
                *[
                    info.get(k)
                    for k in (
                        "due",
                        "check",
                        "target",
                        "proof",
                        "goal",
                        "observed",
                        "actor",
                        "progress",
                        "update",
                        "exempt",
                        "no_fault",
                    )
                ],
            ]
        )
    items = [
        str(path.resolve()),
        mode,
        stamp,
        sorted(rows),
        sorted((r["day"], r["name"]) for r in life["dates"]),
        pins,
        paused,
        last,
    ]
    raw = json.dumps(items, sort_keys=True, separators=(",", ":")).encode()
    return f"{stamp}." + hmac.digest(_SECRET, raw, "sha256").hex()


def describe(path, view):
    """Bind a short-lived token to the rendered mutable fields, excluding clocks."""
    with closing(sqlite3.connect(path)) as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tide_remote_actions'"
        ).fetchone()
        last = _latest(db) if exists else None
    mode = view["mode"]
    if mode not in ("纯陪伴", "外部世界"):
        raise ValueError("Invalid panel mode")
    return {
        "target": "peer",
        "ticket": _ticket(
            path,
            int(time.time()),
            view["life"],
            view["bridge"]["pinned"],
            view["world_live"].get("paused") if mode == "外部世界" else None,
            last,
            mode,
        ),
        "receipt": {"op": last[1], "at": last[2], "status": last[3]} if last else None,
    }


def _apply(tide, data, paused, mode):
    now = time.time()
    rid, op = data["request_id"], data["op"]
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    with closing(sqlite3.connect(tide.store.path, timeout=3)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        last = _latest(db)
        prior = db.execute(
            "SELECT digest,status FROM tide_remote_actions WHERE rid=?", (rid,)
        ).fetchone()
        if prior:
            if prior[0] != digest:
                return STALE
            if prior[1] == "已受理":
                return UNCERTAIN
            return {
                "ok": prior[1] == "已确认",
                "duplicate": True,
                "message": "已收到该操作，未重复执行。",
            }
        stamp = int(data["ticket"].split(".")[0])
        if not 0 <= now - stamp <= 180:
            return STALE
        pins = bridge.read(db, "pinned").get("keys", [])
        if mode == "纯陪伴":
            pins = [k for k in pins if k in bridge.COMPANION_PINS]
        view = tide.life.snapshot(now, connection=db)
        db.row_factory = None
        if not hmac.compare_digest(
            data["ticket"],
            _ticket(tide.store.path, stamp, view, pins, paused, last, mode),
        ):
            return STALE
        if (
            op == "世界唤醒"
            and db.execute(
                "SELECT 1 FROM tide_remote_actions WHERE op=? AND stamp>? LIMIT 1",
                (op, now - 60),
            ).fetchone()
        ):
            return {"ok": False, "error": "刚请求过唤醒，请先查看最新状态。"}
        if op not in WORLD:
            if op in budget.FIELDS:
                fields = {key: data[key] for key in budget.FIELDS[op] | {"op"}}
                ok = budget.change(tide.store.path, fields, now, connection=db)
                if not ok:
                    db.rollback()
                    return {
                        "ok": False,
                        "error": "对端的预算有变化或输入无效，请刷新核对。",
                    }
            elif op == "layout":
                ok = bridge.save_pins(
                    tide.store.path,
                    data["pins"],
                    connection=db,
                    world_enabled=mode == "外部世界",
                )
            else:
                ok = tide.life.change(data, now, connection=db)
            if not ok:
                db.rollback()
                return {
                    "ok": False,
                    "error": "对端未接受这项更改，请核对日期、重复项或约定状态。",
                }
        db.execute("DELETE FROM tide_remote_actions WHERE stamp<?", (now - 7 * 86400,))
        db.execute(
            "INSERT INTO tide_remote_actions(rid,digest,op,stamp,status) VALUES(?,?,?,?,?)",
            (rid, digest, op, now, "已受理" if op in WORLD else "已确认"),
        )
        return None if op in WORLD else {"ok": True}


def _finish(path, rid, ok):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "UPDATE tide_remote_actions SET status=? WHERE rid=?",
            ("已确认" if ok else "未确认", rid),
        )


async def receive(tide, data, *, service):
    """Commit one local edit or reserve a world request before dispatch."""
    if not isinstance(data, dict):
        return {"ok": False, "error": "对端操作参数无效。"}
    world = tide.config.get("world_enabled") is True
    mode = "外部世界" if world else "纯陪伴"
    data = data.copy()
    if (
        data.pop("mode", None) != mode
        or tide.config.get("mode") != mode
        or not tide._active()
        or not tide.config.get("peer_allow_manage")
        or not tide.config.get("peer_panel_share")
        or not tide.space.enabled
        or not valid(data, world_enabled=world)
    ):
        return {"ok": False, "error": "不支持的对端操作。"}
    try:
        if service is not tide.space.service():
            raise PermissionError
    except PermissionError:
        return {"ok": False, "error": "未绑定对端。"}
    ocean = tide.ocean if world else None
    paused = (
        bool(
            ocean.paused
            or not (
                ocean.cfg.get("world_auto_wake") or ocean.cfg.get("world_rest_sync")
            )
        )
        if ocean
        else None
    )
    try:
        result = await asyncio.to_thread(_apply, tide, data, paused, mode)
    except (KeyError, ValueError, TypeError, OverflowError):
        return {"ok": False, "error": "对端操作参数无效，请核对。"}
    if result is not None:
        return result
    result = await tide._world_control(data["op"])
    await asyncio.to_thread(_finish, tide.store.path, data["request_id"], result["ok"])
    return result
