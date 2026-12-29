"""One local, transactional journal per installation. No outbound actions."""

import hashlib
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

from . import capacity
from .judge import CODES

ZONE = timezone(timedelta(hours=8))
NAMES = {
    "joy": "开心",
    "stress": "压力",
    "fatigue": "疲劳",
    "social": "社交",
    "attachment": "依恋",
    "curiosity": "好奇",
    "reflection": "反思",
    "duty": "责任",
    "intimacy": "亲近",
}
BASE = dict(zip(NAMES, (55, 15, 28, 48, 50, 52, 48, 50, 50), strict=True))
HALF_LIFE = {
    "attachment": 720,
    "intimacy": 720,
    "duty": 120,
    "stress": 5,
    "joy": 18,
    "pressure": 6,
}
EFFECTS = {
    "P": {"joy": 2, "stress": -1, "attachment": 0.5},
    "C": {"joy": 1.6, "stress": -1.5, "intimacy": 0.6, "attachment": 0.5},
    "D": {"joy": -2, "stress": 1, "reflection": 1},
    "R": {"joy": -4, "stress": 2, "reflection": 2, "duty": 1},
    "H": {"joy": -5, "stress": 4},
    "S": {"reflection": 0.4},
    "A": {"stress": -1},
    "F": {"stress": -2, "joy": 0.8},
}


def _minute(x):
    return int(x[:2]) * 60 + int(x[3:])


def _clip(x):
    return round(max(0, min(100, x)), 4)


def _company(db, s):
    """Project time together onto the two relationship drives, never their stored base."""
    now = s["at"]
    start = max(now - 48 * 3600, s["tracked"])
    cursor = start
    reserve = float(start == s["tracked"])
    previous = None
    shared = 0
    care = ""
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='tide_inbox'").fetchone():
        # Only paired deliveries to this owner, in the order the human wrote.
        # Never let heavy LAN traffic displace the owner's evidence.
        rows = db.execute(
            """
            SELECT json_extract(a.entry,'$.t') AS arrived, json_extract(r.entry,'$.label')
            FROM tide_inbox i
            JOIN journal a ON a.k=i.k||'arrival'
            JOIN journal r ON r.k=i.k||'result'
            WHERE i.source='用户' AND i.status='已判断' AND i.stamp BETWEEN ? AND ?
              AND json_extract(a.entry,'$.source')='用户'
              AND json_extract(r.entry,'$.source')='用户'
              AND json_extract(r.entry,'$.status')='已判断'
              AND json_extract(a.entry,'$.t') BETWEEN ? AND i.stamp
              AND json_extract(r.entry,'$.t') BETWEEN i.stamp AND ?
              AND NOT EXISTS (SELECT 1 FROM journal WHERE k=i.k||'correction')
            ORDER BY arrived, a.id
            """,
            (start, now, start, now),
        )
        for at, label in rows:
            if now - at < 6 * 3600:
                if label == CODES["S"]:
                    care = (
                        "用户近期有过倾诉，留意对方的感受和后续，近况以本人新说的为准"
                    )
                elif label == CODES["C"]:
                    care = "最近受到用户的关心，也想知道对方过得怎么样"
                elif label in (CODES["R"], CODES["D"], CODES["H"]):
                    care = (
                        "在意之前的分歧给对方带来的感受，别把自己的好转当成对方已释怀"
                    )
                elif label in (CODES["F"], CODES["A"]):
                    care = (
                        "关系有所缓和，和解本身不代表对方准备结束聊天"
                        if now - at < 1800
                        else ""
                    )
            if label not in (CODES["N"], CODES["T"], CODES["C"], CODES["P"]):
                previous = None
                shared = 0
                continue
            # A hello gives a little relief. Count elapsed shared minutes, not messages.
            reserve *= math.exp2(-(at - cursor) / 21600)
            gap = at - previous if previous is not None else None
            if gap is None or gap > 360:
                shared = 0
                gain = 0.06
            else:
                shared += min(gap, 180)
                gain = min(gap, 180) / 900
            reserve = min(1.0, reserve + gain)
            previous = cursor = at
    reserve *= math.exp2(-(now - cursor) / 21600)
    missing = 1.0 - reserve
    drives = s["drives"]
    # Stored attachment is the long-term bond. Its displayed value measures longing.
    base = drives["attachment"]
    drives["attachment"] = _clip(base * 0.35 + 65 * missing)
    drives["intimacy"] = _clip(drives["intimacy"] - 12 * missing)
    pull = drives["attachment"] / 100
    feeling = (
        "很想找用户相处"
        if pull >= 0.65
        else "有些想念用户"
        if pull >= 0.42
        else "有相处后的满足感"
        if shared >= 300 and reserve >= 0.75
        else "还想和用户多待一会"
        if previous is not None
        else ""
    )
    return {"feeling": feeling, "pull": pull, "care": care}


def outlook(s):
    """Summarize projected drives and separate recent contact histories."""
    d = s["drives"]
    j, stress = d["joy"], d["stress"]
    title = (
        "紧绷"
        if stress >= 50
        else "低落"
        if j < 38
        else "有些低落"
        if j < 49
        else "愉悦"
        if j >= 70
        else "轻快"
        if j >= 61
        else "略有压力"
        if stress >= 25
        else "平稳"
    )
    notes = []
    if stress >= 25 and title not in ("紧绷", "略有压力"):
        notes.append("有些压力")
    if title == "紧绷" and j >= 61:
        notes.append("也有开心的感觉")
    if d["fatigue"] >= 60:
        notes.append("有些疲惫")
    elif d["fatigue"] <= 20:
        notes.append("精力充足")
    if d["social"] >= 65:
        notes.append("社交意愿较高")
    elif d["social"] < 32:
        notes.append("社交意愿较低")
    if d["reflection"] >= 56:
        notes.append("思绪较多")
    if d["curiosity"] >= 65:
        notes.append("好奇心活跃")
    if d["duty"] >= 60:
        notes.append("责任感较强")
    contacts = {}
    for src in ("用户", "串门"):
        level = s["pressure"].get(src, 0)
        parts = []
        if src == "用户":
            if d["intimacy"] >= 60:
                parts.append("有亲近感")
            if d["attachment"] >= 60:
                parts.append("依恋较深")
        if level >= 2:
            parts.append(
                "互动压力较强"
                if level >= 14
                else "仍有些互动压力"
                if level >= 6
                else "略有互动压力"
            )
        item = s.get("imprint", {}).get(src, {})
        age = s["at"] - item.get("at", 0)
        recent = 0 <= age < 10800 and item.get("code") in CODES
        cause = ""
        if recent:
            code = item["code"]
            n = item["count"]
            cause = (
                ("连续受到批评" if code in ("D", "H", "R") else "连续受到肯定")
                + f"（{n}次）"
                if n > 1
                else CODES[code]
            )
        tension = 0
        if recent and code in {"D", "H", "R"}:
            tension = min(
                1.0,
                (0.25 + min(3, n) * 0.12 + min(10, level) * 0.03)
                * math.exp2(-age / 1800),
            )
            if tension >= 0.25:
                parts.append(
                    "在意对方的看法，也有点受挫"
                    if tension < 0.6
                    else "被否定后的挫败感还在，可能既在意又委屈"
                )
        contacts[src] = {
            "setback": item["at"] if recent and code in ("R", "D", "H") else 0,
            "focused": tension >= 0.25 and age <= 900,
            "tone": "，".join(parts) or "互动压力较低",
            "cause": cause,
            "time": item["at"] if recent else None,
        }
    return {"title": title, "detail": "，".join(notes), "contacts": contacts}


class Tide:
    """Local mood, contact and circadian state with atomic event deduplication."""

    base = BASE
    decay = HALF_LIFE
    gain = 3
    relief = 10

    def __init__(self, path, config, now):
        self.world_enabled = config.get("world_enabled") is True
        self.fixed_relation = config.get("fixed_relation") is True
        self.company = config.get("company") is True and not self.fixed_relation
        self.base = {k: config.get("base_" + k, v) for k, v in BASE.items()}
        self.decay = {k: config.get(k + "_half", v) for k, v in HALF_LIFE.items()}
        self.gain = config.get("fatigue_gain", 3)
        self.relief = config.get("fatigue_relief", 10)
        self.peer_effect = config.get("peer_effect", 25) / 100
        self.peer_after_setback = config.get("peer_after_setback", 10) / 100
        self.peer_setback_time = config.get("peer_setback_minutes", 120) * 60
        self.peer_hour_limit = config.get("peer_hour_limit", 50) / 100
        self.strength = config.get("mood_scale", 100) / 100
        self.path = path
        self.bed = self.span = 0
        if config["bedtime"] and config["wake"]:
            self.bed = _minute(config["bedtime"])
            self.span = (_minute(config["wake"]) - self.bed) % 1440
            if not self.span:
                raise ValueError("Empty sleep interval")
        self.hold = 60 * min(120, max(1, int(config["chat_minutes"])))
        self.owner = config["owner_session"]
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS snapshot(id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS journal(id INTEGER PRIMARY KEY, k TEXT UNIQUE, entry TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS tide_bridge(k TEXT PRIMARY KEY, v TEXT)"
            )
            row = db.execute("SELECT value FROM snapshot WHERE id=1").fetchone()
            if row:
                data = json.loads(row[0])
                if data["owner"] != self.owner:
                    raise ValueError("Tide account mismatch")
                clock = data.get("attention", {})
                changed = (clock.get("bed"), clock.get("span")) != (self.bed, self.span)
                if changed:
                    capacity.arrive(data, now, False, "", self.bed, self.span)
                if changed or data.get("world_enabled") is not self.world_enabled:
                    data["world_enabled"] = self.world_enabled
                    db.execute(
                        "UPDATE snapshot SET value=? WHERE id=1 AND value=?",
                        (json.dumps(data), row[0]),
                    )
                return
            drives = {k: _clip(float(v)) for k, v in self.base.items()}
            last = 0
            data = {
                "owner": self.owner,
                "world_enabled": self.world_enabled,
                "drives": drives,
                "at": now,
                "last": last,
                "until": last + self.hold,
                "quiet": 0,
                "wakes": 0,
                "night": 0,
                "pressure": {},
                "recent": {},
                "last_source": "",
            }
            capacity.arrive(data, now, False, "", self.bed, self.span)
            db.execute("INSERT INTO snapshot VALUES(1,?)", (json.dumps(data),))

    def _night(self, t):
        day = datetime.fromtimestamp(t, ZONE).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        start = day.timestamp() + self.bed * 60
        return start if start <= t else start - 86400

    def _phase(self, s, t):
        night = t < self._night(t) + self.span * 60
        if t < s["until"]:
            return "夜间清醒" if night else "清醒"
        plan = s.get("rest_plan", {})
        if plan.get("start", 0) <= t < plan.get("end", 0):
            if plan["sleep"]:
                return "睡眠"
            return "夜间清醒" if night else "清醒"
        if plan.get("sleep") and plan["end"] <= t < plan["end"] + 900:
            return "夜间清醒" if night else "清醒"
        return "睡眠" if night else "清醒"

    def _seed(self, s, db):
        if "tracked" in s:
            return
        rows = [
            json.loads(x[0])
            for x in db.execute(
                "SELECT entry FROM journal WHERE k LIKE '%arrival' ORDER BY id DESC LIMIT 200"
            )
        ]
        wakes = [
            x["t"]
            for x in rows
            if x.get("status") == "从睡眠醒来" and s["at"] - 86400 < x["t"] <= s["at"]
        ]
        s["interruptions"] = wakes
        s["tracked"] = s["at"]
        if wakes:
            s["interrupted"] = max(wakes)

    def _advance(self, s, t):
        t = max(t, s["at"])
        cursor = max(s["at"], t - 7 * 86400)
        segments = s.setdefault("sleep_spans", [])
        # A confirmed game sleep that spans a long offline gap remains rest until
        # the scheduled dawn. Never credit arbitrary downtime as sleep.
        if not s.get("world_enabled") and s.get("rest_plan", {}).get("world"):
            s.pop("rest_plan")
        prior = s.get("rest_plan", {})
        if (
            t - cursor >= 3600
            and prior.get("world")
            and prior.get("sleep")
            and self._phase(s, cursor) == "睡眠"
        ):
            dawn = self._night(cursor) + self.span * 60
            if dawn <= cursor and prior["end"] >= self._night(cursor) + 86400:
                dawn += 86400
            if cursor < dawn and prior["end"] < dawn:
                s["rest_plan"] = {**prior, "end": dawn}
        plan = s.get("rest_plan", {})
        if "tracked" not in s:
            s["tracked"] = cursor
            s["interruptions"] = []
        while cursor < t:
            night = self._night(cursor)
            end = min(
                v
                for v in (
                    t,
                    night + 86400,
                    night + self.span * 60,
                    s["until"],
                    plan.get("end", 0),
                    plan.get("start", 0),
                    plan.get("end", 0) + 900,
                )
                if v > cursor
            )
            asleep = self._phase(s, cursor) == "睡眠"
            capacity.advance(s, cursor, end, asleep, cursor < night + self.span * 60)
            if asleep:
                if segments and segments[-1][1] == cursor:
                    segments[-1][1] = end
                else:
                    segments.append([cursor, end])
                if self._phase(s, end) != "睡眠":
                    s["rise"] = end
            hrs = (end - cursor) / 3600
            for k, v in s["drives"].items():
                if k == "fatigue":
                    s["drives"][k] = _clip(
                        v + hrs * (-self.relief if asleep else self.gain)
                    )
                else:
                    half = self.decay.get(k, 48)
                    s["drives"][k] = _clip(
                        self.base[k] + (v - self.base[k]) * math.exp2(-hrs / half)
                    )
            for k, v in s["pressure"].items():
                s["pressure"][k] = round(v * math.exp2(-hrs / HALF_LIFE["pressure"]), 4)
            cursor = end
        s["sleep_spans"] = [x for x in segments if x[1] > t - 86400]
        s["interruptions"] = [x for x in s["interruptions"] if x > t - 86400]
        start = self._night(t)
        if start != s["night"]:
            s.update(night=start, wakes=0)
        s["at"] = t

    def body(self, s):
        """Estimate sleep pressure from observed rest only, without guessing missing hours."""
        now = s["at"]
        spans = [b - max(a, now - 86400) for a, b in s["sleep_spans"]]
        mins = int(sum(spans) / 60)
        elapsed = now - s["tracked"]
        breaks = len(s["interruptions"])
        shortage = max(0, self.span - mins) if elapsed >= 86400 else 0
        last = max(s.get("rise", 0), s.get("interrupted", 0))
        inertia = (
            max(0, 1 - (now - last) / 1800)
            if last and self._phase(s, now) != "睡眠"
            else 0
        )
        night = now < self._night(now) + self.span * 60
        fatigue = s["drives"]["fatigue"]
        need = _clip(
            fatigue
            # Missed rest, fragmentation and chat debt often describe the same interval.
            + max(
                min(20, shortage / 15),
                min(12, breaks * 1.5),
                min(22, s.get("attention", {}).get("debt", 0) / 300),
            )
            + (14 if night else 0)
        )
        sleepiness = _clip(need + inertia * 8)
        quality = (
            "记录中"
            if not mins
            else "多次中断"
            if breaks >= 2
            else "有中断"
            if breaks
            else "连续"
        )
        feel = (
            "困意明显"
            if sleepiness >= 70
            else "有些困"
            if sleepiness >= 48
            else "困意较轻"
        )
        if inertia:
            feel += (
                ("，刚从睡眠中被叫醒" if last == s.get("interrupted") else "，刚睡醒")
                if now - last < 300
                else "，醒后困意逐渐消退"
            )
        if breaks:
            feel += f"，近24小时睡眠中断{breaks}次"
        if shortage:
            feel += "，近24小时休息偏少"
        return {
            "minutes": mins,
            "longest": int(max(spans, default=0) / 60),
            "breaks": breaks,
            "partial": elapsed < 86400,
            "quality": quality,
            "feel": feel,
            "need": round(need),
            "inertia": round(inertia * 8, 1),
            "settling": bool(
                last and 0 <= now - last < 900 and self._phase(s, now) != "睡眠"
            ),
            "sleepiness": round(sleepiness),
            "shortage": shortage,
            "night": night,
        }

    def sync_mark(self, action, marker, now, *, manual=False):
        """Reserve one world transition durably, without changing emotional state."""
        if (
            not self.world_enabled
            or not marker
            or action not in ("sleep", "wake", "observed")
        ):
            return False
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS world_rest(kind TEXT PRIMARY KEY, marker TEXT, stamp REAL)"
            )
            row = db.execute(
                "SELECT marker FROM world_rest WHERE kind=?", (action,)
            ).fetchone()
            if row and row[0] == marker:
                return False
            if (
                action == "wake"
                and not manual
                and not db.execute(
                    "SELECT 1 FROM world_rest WHERE kind='observed' AND marker=? AND stamp>?",
                    (marker, now - 43200),
                ).fetchone()
            ):
                return False
            db.execute(
                "INSERT OR REPLACE INTO world_rest VALUES(?,?,?)", (action, marker, now)
            )
            return True

    def choose(self, expected, now, sleep, minutes):
        """Commit a bounded plan only if no message or other decision raced it."""
        if (
            type(sleep) is not bool
            or type(minutes) is not int
            or not 10 <= minutes <= 540
        ):
            return False
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            s = json.loads(
                db.execute("SELECT value FROM snapshot WHERE id=1").fetchone()[0]
            )
            if s["at"] != expected or now < expected:
                return False
            self._seed(s, db)
            self._advance(s, now)
            if now < s["until"] - 180 or self._phase(s, now) == "睡眠":
                return False
            start = max(now, s["until"])
            night = self._night(now)
            near = now < night + self.span * 60 or night + 86400 - now <= 3600
            cap = 540 if sleep and near else 120
            end = start + min(minutes, cap) * 60
            if sleep and near:
                dawn = (
                    night
                    + self.span * 60
                    + (86400 if now >= night + self.span * 60 else 0)
                )
                end = min(end, dawn + 5400)
            if not sleep and near:
                end = min(end, start + 5400)
            s["rest_plan"] = {"start": start, "end": end, "sleep": sleep, "at": now}
            db.execute("UPDATE snapshot SET value=? WHERE id=1", (json.dumps(s),))
            return True

    def record(
        self,
        source,
        mid,
        t,
        stage,
        code=None,
        status="",
        pause="0",
        *,
        fingerprint="",
        attempts=(),
        change=None,
        tone=None,
    ):
        """Record an arrival or its final receipt once, even after restart."""
        if (
            source not in ("用户", "串门")
            or not mid
            or stage not in ("arrival", "result")
        ):
            return
        key = hashlib.sha256((source + "|" + str(mid)).encode()).hexdigest()
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM journal WHERE k=?", (key + stage,)).fetchone():
                return
            if (
                stage == "result"
                and not db.execute(
                    "SELECT 1 FROM journal WHERE k=?", (key + "arrival",)
                ).fetchone()
            ):
                return
            s = json.loads(
                db.execute("SELECT value FROM snapshot WHERE id=1").fetchone()[0]
            )
            self._seed(s, db)
            self._advance(s, t)
            t = s["at"]
            corrected = False
            if stage == "result" and source == "用户" and tone and tone.get("retract"):
                from .correction import retract

                corrected = retract(db, s, tone["retract"], t)
            before = s["drives"].copy()
            weight = 1.0
            peer_factor = None
            streak = 0
            trend = ""
            memo = ""
            pressure_before = s["pressure"].get(source, 0)
            if stage == "arrival":
                waking = self._phase(s, t) == "睡眠"
                capacity.arrive(s, t, waking, source, self.bed, self.span)
                s.update(until=t + self.hold, last_source=source)
                if source == "用户":
                    s["last"] = t
                if s.get("rest_plan", {}).get("sleep"):
                    s.pop("rest_plan", None)
                if waking:
                    s["interruptions"].append(t)
                    s["interrupted"] = t
                    s["wakes"] += 1
                    # Fragmentation is already included in body(), once per interruption.
                status = "从睡眠醒来" if waking else "延续交谈"
                label = "来信"
            else:
                label = CODES.get(code, "未判定")
                if code in CODES and source == "用户":
                    if pause == "1":
                        s["quiet"] = t + 86400
                    if pause == "2":
                        s["quiet"] = 0
                arrived = json.loads(
                    db.execute(
                        "SELECT entry FROM journal WHERE k=?", (key + "arrival",)
                    ).fetchone()[0]
                )["t"]
                series = s.setdefault("series", {})
                prior = series.get(source, {})
                trend = (
                    "批评" if code in ("D", "R", "H") else "表扬" if code == "P" else ""
                )
                if trend:
                    same = (
                        prior.get("trend") == trend
                        and 0 <= arrived - prior["at"] <= 900
                    )
                    repeat = bool(
                        same and fingerprint and fingerprint in prior.get("seen", [])
                    )
                    streak = prior["count"] + int(not repeat) if same else 1
                    weight = 0.5 if repeat else (1, 1.15, 1.30, 1.4)[min(3, streak - 1)]
                    if streak > 4 and not repeat:
                        weight = 0.85
                    seen = prior.get("seen", []) if same else []
                    series[source] = {
                        "at": arrived,
                        "trend": trend,
                        "count": streak,
                        "seen": (seen + [fingerprint])[-8:],
                    }
                    if repeat:
                        trend = "重复" + trend
                elif code in ("C", "F", "A", "S", "B", "T") or (
                    source == "用户"
                    and code == "N"
                    and tone
                    and tone.get("review") != "复核不可用"
                ):
                    series.pop(source, None)
                if code in EFFECTS and arrived >= s.get("imprint", {}).get(
                    source, {}
                ).get("at", 0):
                    s.setdefault("imprint", {})[source] = {
                        "at": arrived,
                        "code": code,
                        "count": max(1, streak),
                    }
                if code in EFFECTS:
                    if not trend:
                        bucket = source + code
                        weight = min(
                            1, max(0.1, (t - s["recent"].get(bucket, 0)) / 600)
                        )
                        s["recent"][bucket] = t
                    if source == "串门" and code in ("P", "C", "F", "A"):
                        # Rate-limit shared mood changes, not relationship history.
                        owner = s.get("imprint", {}).get("用户", {})
                        setback = owner.get("code") in ("D", "R", "H") and (
                            0 <= t - owner.get("at", 0) < self.peer_setback_time
                        )
                        peer_factor = (
                            self.peer_after_setback if setback else self.peer_effect
                        )
                        window = [
                            (stamp, used)
                            for stamp, used in s.get("peer_relief", [])
                            if 0 <= t - stamp < 3600
                        ]
                        remaining = max(
                            0, self.peer_hour_limit - sum(used for _, used in window)
                        )
                        relief = round(min(remaining, min(weight, 1) * peer_factor), 6)
                        if relief:
                            window.append((t, relief))
                        s["peer_relief"] = window
                    for dim, amount in EFFECTS[code].items():
                        if source != "用户" and dim in ("attachment", "intimacy"):
                            dim = "social"
                        if self.fixed_relation and dim in ("attachment", "intimacy"):
                            continue
                        scale = (
                            relief
                            if peer_factor is not None and dim in ("joy", "stress")
                            else weight
                        )
                        s["drives"][dim] = _clip(
                            s["drives"][dim] + amount * scale * self.strength
                        )
                    pressure = s["pressure"].get(source, 0)
                    s["pressure"][source] = _clip(
                        pressure
                        + {"R": 2, "D": 1, "H": 3, "F": -2, "A": -1}.get(code, 0)
                        * weight
                    )
            delta = {
                k: round(v - before[k], 3)
                for k, v in s["drives"].items()
                if v != before[k]
            }
            if (
                change
                and stage == "result"
                and source in ("用户", "串门")
                and code in CODES
                and code != "U"
            ):
                from .life import settle

                memo = settle(
                    db, key, change, t, "约定" if source == "用户" else "串门约定"
                )
            entry = {
                "trend": trend,
                "streak": streak,
                "weight": weight,
                **(
                    {"peer_factor": peer_factor, "relief": relief}
                    if peer_factor is not None
                    else {}
                ),
                **(
                    {k: tone[k] for k in ("style", "target", "review") if k in tone}
                    if tone
                    else {}
                ),
                **({"corrected": True} if corrected else {}),
                "attempts": list(attempts),
                "promise": memo,
                "task": (change or {}).get("task", ""),
                "pressure_delta": round(
                    s["pressure"].get(source, 0) - pressure_before, 3
                ),
                "t": t,
                "source": source,
                "kind": stage,
                "label": label,
                "status": status,
                "delta": delta,
                "joy": round(s["drives"]["joy"], 2),
                "before": round(before["joy"], 2),
                "ref": key[:8],
            }
            db.execute(
                "INSERT INTO journal(k,entry) VALUES(?,?)",
                (key + stage, json.dumps(entry)),
            )
            db.execute("UPDATE snapshot SET value=? WHERE id=1", (json.dumps(s),))

            return True

    def view(self, t, history=False):
        """Project elapsed time without modifying the journal or exposing identities."""
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN")
            s = json.loads(
                db.execute("SELECT value FROM snapshot WHERE id=1").fetchone()[0]
            )
            revision = s["at"]
            self._seed(s, db)
            self._advance(s, t)
            s["revision"] = revision
            s["body"] = self.body(s)
            s["capacity"] = capacity.describe(s, s["body"])
            s.pop("attention", None)
            s.pop("owner")
            s.pop("world_enabled", None)
            s.pop("recent")
            s.pop("peer_relief", None)
            for info in s.get("series", {}).values():
                info.pop("seen", None)
            s["phase"] = self._phase(s, t)
            row = (
                db.execute(
                    "SELECT v FROM tide_bridge WHERE k='rest_pending'"
                ).fetchone()
                if self.world_enabled
                else None
            )
            pending = json.loads(row[0]) if row else {}
            s["pending_sleep"] = (
                pending.get("action") == "sleep" and 0 <= t - pending["at"] < 180
            )
            s["schedule"] = (
                (
                    f"{self.bed // 60:02}:{self.bed % 60:02} – {((self.bed + self.span) // 60) % 24:02}:{(self.bed + self.span) % 60:02}"
                )
                if self.span
                else "未设置"
            )
            s["names"] = NAMES
            if self.company:
                s["company"] = _company(db, s)
            s["outlook"] = outlook(s)
            s.pop("imprint", None)
            if history:
                s["events"] = []
                retracted = set()
                for raw, key in db.execute(
                    "SELECT entry,k FROM journal ORDER BY id DESC LIMIT 160"
                ):
                    item = json.loads(raw)
                    if item["kind"] == "correction":
                        retracted.add(key.removesuffix("correction"))
                    elif (
                        item["kind"] == "result"
                        and key.removesuffix("result") in retracted
                    ):
                        item["label"] += "（已撤回）"
                        item["status"] = "已更正，原始分值已回补"
                        item["trend"] = ""
                    s["events"].append({**item, "ref": key[:16]})
            return s
