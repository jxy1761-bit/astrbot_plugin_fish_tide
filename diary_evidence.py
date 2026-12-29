"""Use confirmed local observations in the private, short-lived diary window."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime

from . import bridge, world_records
from .tide import ZONE
from .world_records import _GAIN, _KEEP, _SCOPE, _outcome, _safe

_LIMIT = 256


def _keep(path, key, now, records, kin=""):
    if not records or not isinstance(key, str) or not _SCOPE.fullmatch(key):
        return
    with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        tag = "private_diary:" + key + ("/" + kin if kin else "")
        previous = bridge.read(db, tag).get("entries", [])
        items = {tuple(r) for r in previous if now - _KEEP < r[0] <= now + 60}
        items.update(records)
        # A shop can show the same stock on every refresh. Keep its latest observation.
        latest = {}
        for ts, category, line in items:
            if category == "库存快照":
                label = line.split(" · ", 1)[0]
                latest[label] = max(ts, latest.get(label, 0))
        rows = sorted(
            r
            for r in items
            if r[1] != "库存快照" or r[0] == latest[r[2].split(" · ", 1)[0]]
        )[-_LIMIT:]
        if rows != [tuple(r) for r in previous]:
            bridge.put(db, tag, {"entries": rows})


def notifications(path, key, now, items, *, diary=True, recall=False):
    """Store verified local completions independently of the public activity summary.

    Args:
        path: Local Tide database.
        key: Verified owner, session and persona scope.
        now: Observation time in seconds.
        items: Fresh server notification page.
        diary: Keep a bounded private diary window.
        recall: Index verified events for the owner.
    """
    rows = []
    for item in items:
        if (
            not isinstance(item, dict)
            or item.get("from")
            or item.get("kind") not in ("done", "arrive")
        ):
            continue
        tick = str(item.get("t", ""))
        if (
            not re.fullmatch(r"\d{13}", tick)
            or not now - _KEEP < int(tick) / 1000 <= now
        ):
            continue
        text = str(item.get("text", "")).strip()
        at = int(tick) // 60000 * 60
        if item["kind"] == "arrive":
            if re.fullmatch(r"到了[\w· ]{1,28}", text) and _safe(text):
                rows.append((at, "抵达", text))
        elif result := _outcome(text, confirmed=True):
            rows.append((at, *result))
    if diary:
        _keep(path, key, now, rows)
    if recall:
        world_records.store(path, key, "", rows, now, "notification")


def observe(path, key, kin, tool, args, result, now, *, diary=True, recall=False):
    """Use one parser for diary and private owner recall, with independent switches.

    Args:
        path: Local Tide database.
        key: Verified owner scope.
        kin: Registered peer ID.
        tool: Verified operation suffix.
        args: Actual dispatched arguments.
        result: Completed result from the transport.
        now: Receipt time.
        diary: Update the rolling diary window.
        recall: Keep durable event evidence in the scoped index.
    """
    rows = world_records.extract(kin, tool, args, result, now)
    if not rows:
        return
    if diary and tool != "history":
        fresh = [r for r in rows if now - _KEEP < r[0] <= now]
        _keep(path, key, now, [r for r in fresh if r[1] not in world_records._DIALOGUE])
        if kin:
            _keep(
                path,
                key,
                now,
                [r for r in fresh if r[1] in world_records._DIALOGUE],
                kin,
            )
    if recall:
        op = tool
        call = str(
            args.get("request_id") or getattr(result, "_fish_receipt_id", "") or ""
        )
        world_records.store(path, key, kin, rows, now, op, call=call)


def material(path, key, now, closing_day=False, *, kin=""):
    """Return a bounded, chronological set of independent private diary sources.

    Args:
        path: Local Tide database.
        key: Verified active owner scope.
        now: Wake time.
        closing_day: Restrict the midnight close to the preceding Beijing day.

    Returns:
        JSON rows with Beijing date, source and a short fact or quote.
    """
    if not isinstance(key, str) or not _SCOPE.fullmatch(key):
        return ""
    midnight = (
        datetime.fromtimestamp(now, ZONE)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )
    end = midnight if closing_day else now + 0.001
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
    ) as db:
        prior = db.execute(
            "SELECT max(stamp) FROM tide_receipts WHERE kind='写日记' AND stamp<?",
            (end,),
        ).fetchone()[0]
        entries = bridge.read(db, "private_diary:" + key).get("entries", [])
        if kin:
            entries.extend(
                bridge.read(db, "private_diary:" + key + "/" + kin).get("entries", [])
            )
    # Keep overlap for late arrivals. A skipped/sleeping interval can span several slots.
    start = max(end - 43200, min(prior or end - 10800, end - 10800))
    grouped = {}
    for ts, kind, body in sorted(entries, reverse=True):
        if start <= ts < end and ts <= now and _safe(body):
            grouped.setdefault(kind, []).append((ts, kind, body))
    # Link an earlier gain only to a newly observed item, never to speech or intent.
    recent = [
        body for k in ("库存快照", "本人操作") for _, _, body in grouped.get(k, ())
    ]
    if recent:
        for ts, kind, body in sorted(entries, reverse=True):
            if kind != "获得" or not end - _KEEP < ts < start or not _safe(body):
                continue
            gain = _GAIN.search(body)
            if gain and any(gain[1] in line for line in recent):
                prior_gains = grouped.setdefault("早前获得", [])
                prior_gains.append((ts, "早前获得", body))
                if len(prior_gains) == 4:
                    break
    # A burst of conversation must not displace physical outcomes, or vice versa.
    order = (
        "获得",
        "本人操作",
        "购入",
        "库存快照",
        "早前获得",
        "我对同伴说",
        "同伴对我说",
        "我给同伴留言",
        "同伴给我留言",
        "同伴发来消息",
        "给同伴送达",
        "工作结算",
        "完成制作",
        "穿戴",
        "赠送",
        "收礼",
        "活动结果",
        "抵达",
    )
    lines = []
    left = 2000
    for i in range(10):
        for kind in order:
            section = grouped.get(kind, ())
            if i >= len(section):
                continue
            ts, _, text = section[i]
            line = json.dumps(
                [datetime.fromtimestamp(ts, ZONE).strftime("%m-%d %H:%M"), kind, text],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if len(line) + 1 <= left:
                lines.append((ts, line))
                left -= len(line) + 1
    return "\n".join(line for _, line in sorted(lines))
