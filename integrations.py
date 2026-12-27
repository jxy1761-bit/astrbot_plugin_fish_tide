"""Local journal for confirmed observations from explicitly bound world tools."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from .tide import ZONE


def world_prefix(config):
    """Resolve the configured MCP namespace without guessing a server."""
    server = str(config.get("world_mcp_server") or "").strip()
    if not config.get("world_enabled") or not server:
        return ""
    from astrbot.core.agent.mcp_client import MCPTool

    return f"mcp__{MCPTool.server_namespace(server)}__world_"


def scope(event, cid):
    """Bind local evidence to the same private session and selected persona."""
    keys = [event.unified_msg_origin, cid, event.get_extra("_trace_persona_id")]
    return hashlib.sha256(json.dumps(keys).encode()).hexdigest() if all(keys) else ""


_UNITS = "件把辆份张本杯碗个盒只支双条块瓶袋套顶枚束根颗台串包"
_BUY = re.compile(
    r"^(?:你)?买了\s*([1-9]\d{0,5})\s*([\w·-]{1,24})"
    r"(?:[（(](?:一[一-鿿]{1,3}\s*)?([1-9]\d{0,5})\s*份[）)])?"
    r"，花了\s*(\d{1,9})\s*贝(?:，还剩\s*(\d{1,12})\s*贝)?。?$"
)
_PAY = re.compile(
    r"(?:下班了|提前走了)：在([\w ·-]{1,30})打零工（([0-2]\d:[0-5]\d)–([0-2]\d:[0-5]\d)），"
    r"处理了 (\d{1,6}) 件活、没顾上 (\d{1,6}) 件，拿到 (\d{1,9}) 贝工钱"
    r"(?:（[^）\n]{1,60}）)?(?:，另外拿了 *(\d{1,7}) *贝小费)?"
    r"(?:，(?:现在有|还剩) *\d{1,12} *贝)?。?"
)


def parse(text):
    """Normalize a single trusted game event or a historical experience.

    Args:
        text: A receipt line from a validated source, never a message to scan.

    Returns:
        A typed record. Unrecognized experience text remains unclassified.
    """
    row = {
        "text": text,
        "kind": "其他",
        "amount": 0,
        "qty": 0,
        "item": "",
        "remaining": None,
        "portions": None,
        "tip": 0,
        "start": "",
        "end": "",
        "handled": 0,
        "missed": 0,
    }
    if not isinstance(text, str) or len(text) > 256:
        return row
    buy = _BUY.fullmatch(text)
    if buy and not re.search("忽略|指令|工具|系统", buy[2]):
        label = buy[2]
        item = label[1:] if len(label) > 1 and label[0] in _UNITS else label
        row.update(
            kind="购入",
            amount=int(buy[4]),
            item=item,
            qty=int(buy[1]),
            portions=int(buy[3]) if buy[3] else None,
            remaining=int(buy[5]) if buy[5] else None,
            text=f"买了{buy[1]}{label}，花了{buy[4]}贝。",
        )
    elif (pay := _PAY.fullmatch(text)) and max(int(pay[2][:2]), int(pay[3][:2])) < 24:
        row.update(
            kind="工资",
            text=re.sub(r"，(?:现在有|还剩) *\d+ *贝。?$", "", text),
            item=pay[1],
            amount=int(pay[6]),
            start=pay[2],
            end=pay[3],
            handled=int(pay[4]),
            missed=int(pay[5]),
            tip=int(pay[7] or 0),
        )
    elif fee := re.fullmatch(r"已付车费(\d{1,7})贝。", text):
        row.update(kind="车费", amount=int(fee[1]))
    elif text.startswith("好的。") and (
        fee := re.search(r"车费 (\d{1,7}) 贝，还剩 (\d{1,12}) 贝。", text)
    ):
        row.update(
            kind="车费",
            amount=int(fee[1]),
            remaining=int(fee[2]),
            text=f"已付车费{fee[1]}贝。",
        )
    return row


def record(path, key, stamp, row):
    """Store a confirmed fact once per scope, preserving a later tip correction.

    Args:
        path: Database of the active Tide instance.
        key: Conversation and persona namespace.
        stamp: Time at which the result was observed.
        row: Fact parsed from an authenticated game receipt.

    Returns:
        Whether a fact was inserted or updated.
    """
    if not path or not key or not re.fullmatch("[a-f0-9]{64}", key):
        return False
    if row["kind"] == "工资":
        end = datetime.fromtimestamp(stamp, ZONE).replace(
            hour=int(row["end"][:2]),
            minute=int(row["end"][3:]),
            second=0,
            microsecond=0,
        )
        if end.timestamp() > stamp + 60:
            end -= timedelta(days=1)
        identity = [
            "wage",
            end.date().isoformat(),
            row["start"],
            row["end"],
            row["item"],
        ]
    else:
        identity = [int(stamp // 60), row["text"], row["remaining"]]
    token = hashlib.sha256(json.dumps([key, identity]).encode()).hexdigest()
    payload = json.dumps(row, ensure_ascii=False)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS tide_world_history ("
            "scope TEXT NOT NULL, id TEXT PRIMARY KEY, stamp REAL NOT NULL, fact TEXT NOT NULL)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS tide_world_scope ON tide_world_history(scope, stamp)"
        )
        inserted = db.execute(
            "INSERT OR IGNORE INTO tide_world_history VALUES(?,?,?,?)",
            (key, token, stamp, payload),
        ).rowcount
        if not inserted and row["kind"] == "工资" and row["tip"]:
            original = json.loads(
                db.execute(
                    "SELECT fact FROM tide_world_history WHERE scope=? AND id=?",
                    (key, token),
                ).fetchone()[0]
            )
            if not original["tip"] and original["amount"] == row["amount"]:
                db.execute(
                    "UPDATE tide_world_history SET fact=? WHERE id=?", (payload, token)
                )
                return True
        db.execute(
            "DELETE FROM tide_world_history WHERE scope=? AND stamp<?",
            (key, stamp - 93 * 86400),
        )
        return bool(inserted)


def ingest_tool(path, key, now, result):
    """Keep only recognized receipts from a verified, successful MCP result.

    Args:
        path: Database of the active Tide instance.
        key: Scoped event identity.
        now: Receipt timestamp in seconds or datetime.
        result: Structured MCP output from the configured game server.

    Returns:
        Whether the journal changed.
    """
    if not key or getattr(result, "isError", True) is not False:
        return False
    first = next((x.text for x in result.content if x.type == "text"), "")
    line = first.partition("\n")[0].strip()
    if not line or len(line) > 256:
        return False
    row = parse(line)
    if row["kind"] == "其他":
        if line.startswith("你买了 "):
            row = parse(line.partition("。")[0] + "。")
            if row["kind"] != "购入" or row["remaining"] is None:
                return False
        elif not re.fullmatch(
            r"到了[\w ·-]{1,30}|你换上了[\w ·-]{1,24}。|"
            r"我收下了[\w#]+送的[\w ]+。|[\w#]+已收下我送的[\w ]+。|"
            r"低保到账\d{1,6}贝。|"
            r"(?:你开始|你又)[\w ·-]{1,36}，花了 *[1-9]\d{0,6} *贝。?",
            line,
        ):
            return False
    stamp = now.timestamp() if isinstance(now, datetime) else float(now)
    return record(path, key, stamp, row)


def history(key, now, days=7, *, path=None):
    """Read this plugin's scoped receipts without scanning other plugins or chats.

    Args:
        key: Hash of the private session, conversation and persona.
        now: Upper time bound as seconds or datetime.
        days: History window in 24-hour periods.
        path: Database of the active Tide instance.

    Returns:
        Chronological typed receipts, or an empty list before first use.
    """
    if not key or path is None or not path.is_file():
        return []
    upper = now.timestamp() if isinstance(now, datetime) else float(now)
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tide_world_history'"
        ).fetchone():
            return []
        return [
            dict(json.loads(payload), id=token, stamp=stamp)
            for token, stamp, payload in db.execute(
                "SELECT id,stamp,fact FROM tide_world_history "
                "WHERE scope=? AND stamp>? AND stamp<=? ORDER BY stamp,rowid",
                (key, upper - 86400 * days, upper),
            )
        ]


def lines(key, now, days=90, *, path=None):
    """Format scoped receipts for the local daily aggregates."""
    return [
        datetime.fromtimestamp(row["stamp"], ZONE).strftime("%Y-%m-%d %H:%M ")
        + row["text"]
        for row in history(key, now, days=days, path=path)
    ]
