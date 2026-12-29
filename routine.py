"""Bounded, personal observations of how the body felt during real activities."""

import re
import sqlite3
from contextlib import closing
from datetime import datetime

from . import bridge
from .tide import ZONE

_FEEL = re.compile(
    r"体感[：:]?(正合适|(?:有点|很|非常)?[冷热]|冻死了|热死了)（(屋里|外面|室内|室外) (-?\d{1,2})°C）"
)
_ENERGY = ("精疲力尽", "很累", "累了", "有点累", "精神不错", "精力充沛")


def scene(last):
    """Describe the current place and activity separately from the weather."""
    fields = []
    for key, label in (
        ("where", "位置"),
        ("doing", "活动"),
        ("outfit", "穿着"),
        ("weather", "室外天气"),
        ("body", "身体"),
    ):
        value = " ".join(str(last.get(key) or "").split())[:112]
        if value:
            fields.append(label + " " + value)
    return " · ".join(fields)


def _kinds(row):
    _, zone, _, action, wear, first, final, start, end = row
    yield ("wear", zone, action, wear), final
    if action and start >= 0 and end >= 0:
        yield ("activity", zone, action, first, start), (end > start) - (end < start)


def _verdict(kind, outcomes):
    values = list(outcomes)[:3]
    if len(values) < 2:
        return "collecting", None
    if len(set(values)) != 1:
        return "mixed", None
    if kind == "activity" and not values[0]:
        return "steady", None
    return "ready", values[0]


def _recall(rows, day, env, temp, action, wear, feel, energy):
    # Both surfaces use the latest matching reading for each distinct prior day.
    groups = {}
    for row in reversed(rows):
        d, zone, degrees, act, outfit = row[:5]
        if not (0 < day - d <= 35 and zone == env and abs(temp - degrees) <= 2):
            continue
        for key, result in _kinds(row):
            if key[0] == "wear" and act == action and (wear == outfit or feel):
                groups.setdefault(("wear", outfit), {}).setdefault(d, result)
            if key[0] == "activity" and key[3:] == (feel, energy):
                groups.setdefault(("activity", act), {}).setdefault(d, result)
    hints = {}
    for (kind, label), days in groups.items():
        _, value = _verdict(kind, days.values())
        if kind in hints or value is None:
            continue
        if kind == "wear":
            if label != wear and value:
                continue
            subject = "这身" if label == wear else label
            outcome = {-1: "觉得冷", 0: "感觉合适", 1: "觉得热"}[value]
            hints[kind] = f"类似环境和活动中穿{subject}，过一会儿{outcome}"
        elif value:
            hints[kind] = (
                f"相近状态下{label}一段时间后，精力曾{'好转' if value > 0 else '下降'}"
            )
    return (
        ("自己过去不同日子的观察（未必是原因）：" + "；".join(hints.values()) + "。")
        if hints
        else ""
    )


class Observations:
    """Keep an unfinished comparison in memory only while observations are continuous."""

    def __init__(self):
        self.scope = None
        self.rows = []
        self.details = []
        self.window = None
        self.last = 0

    def sample(self, path, scope, last, now):
        """Compare spaced observations in one verified scene without new game calls.

        Args:
            path: Local Tide database with its existing checkpoint table.
            scope: Authorized owner and persona key, or None when learning is off.
            last: Projected world snapshot from the owner-bound state reader.
            now: Receipt timestamp.

        Returns:
            A tentative, situation-specific recollection, or an empty string.
        """
        if self.scope != scope:
            self.window = self.scope = None
            self.rows = []
            self.details = []
            self.last = 0
        if not scope or last.get("asleep") is not False:
            self.window = None
            return ""
        try:
            when = datetime.fromisoformat(str(last.get("time")))
            stamp = when.timestamp()
        except (ValueError, OverflowError, OSError):
            self.window = None
            return ""
        body = last.get("body") or ""
        match = _FEEL.search(body)
        wear = last.get("outfit") or ""
        action = last.get("doing") or ""
        where = last.get("where") or ""
        if (
            not match
            or not where
            or not -60 <= now - stamp < 180
            or not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9、· -]{1,84}", wear)
            or not re.fullmatch(r"[\u4e00-\u9fff]{0,18}", action)
        ):
            self.window = None
            return ""
        key = "routine:" + scope
        if self.scope != scope:
            with closing(sqlite3.connect(path, timeout=0.3)) as db:
                saved = bridge.read(db, key)
                self.rows = saved.get("samples", [])[-128:]
                self.details = saved.get("details", [])[-128:]
                if len(self.details) != len(self.rows):
                    self.details = [None] * len(self.rows)
            self.scope = scope
        if stamp < self.last:
            self.window = None
            return ""
        day = when.astimezone(ZONE).date().toordinal()
        temp = int(match[3])
        env = "室内" if match[2] in ("屋里", "室内") else "室外"
        feel = 0 if match[1] == "正合适" else (1 if "热" in match[1] else -1)
        energy = next(
            (i for i, label in enumerate(_ENERGY) if label in body.split(" · ")), -1
        )
        if "的路上" in where:
            env += "在途"
        elif where == "家" or where.startswith("家 ·"):
            env += "居家"
        identity = (day, env, where, action, wear)
        if (
            not self.window
            or stamp - self.last > 180
            or identity != self.window[0]
            or abs(temp - self.window[2]) > 2
        ):
            self.window = (identity, stamp, temp, feel, energy)
        self.last = stamp
        _, started, degrees, first, start = self.window
        if stamp - started >= 300:
            self.window = None
            # Multiple polls, retries, and repetitions within a day cannot vote again.
            signature = [day, env, degrees, action, wear]
            if not any(r[:5] == signature for r in self.rows):
                kept = [
                    (r, note)
                    for r, note in zip(self.rows, self.details, strict=True)
                    if 0 <= day - r[0] <= 35
                ][-127:]
                record = signature + [first, feel, start, energy]
                times = [
                    datetime.fromtimestamp(t, ZONE).strftime("%H:%M")
                    for t in (started, stamp)
                ]
                kept.append((record, [*times, " ".join(where.split())[:48]]))
                saved = {
                    "samples": [r for r, _ in kept],
                    "details": [note for _, note in kept],
                }
                with closing(sqlite3.connect(path, timeout=0.3)) as db, db:
                    bridge.put(db, key, saved)
                self.rows, self.details = saved["samples"], saved["details"]
        return _recall(self.rows, day, env, temp, action, wear, feel, energy)
