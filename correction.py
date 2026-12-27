"""Reverse one recorded evaluation inside the snapshot writer's transaction."""

import json
import math
import re

from .judge import LABELS

OWNER = "用户"


def _history(db, s, key, effects):
    # Only the current series retains message fingerprints. Never invent earlier ones.
    current = s.get("series", {}).get(OWNER)
    seen = list(current.get("seen", [])) if current else []
    events = []
    for ref, arrived, raw in db.execute(
        """SELECT substr(r.k,1,64), json_extract(a.entry,'$.t'), r.entry
           FROM journal r JOIN journal a ON a.k=substr(r.k,1,64)||'arrival'
           WHERE r.k LIKE '%result' AND json_extract(r.entry,'$.source')=?
           AND NOT EXISTS (SELECT 1 FROM journal c
                           WHERE c.k=substr(r.k,1,64)||'correction')
           ORDER BY r.id DESC""",
        (OWNER,),
    ):
        row = json.loads(raw)
        code = LABELS.get(row["label"])
        neutral_break = (
            code == "N"
            and any(k in row for k in ("style", "target", "review"))
            and row.get("review") != "复核不可用"
        )
        if code not in effects and code not in ("B", "T") and not neutral_break:
            continue
        trend = row.get("trend", "").removeprefix("重复")
        if trend:
            fingerprint = seen.pop() if seen else None
        else:
            seen.clear()
            fingerprint = None
        if ref != key:
            events.append((arrived, code, trend, row.get("weight") == 0.5, fingerprint))

    series = {}
    imprint = {}
    for arrived, code, trend, repeat, fingerprint in reversed(events):
        if trend:
            if series.get("trend") != trend or not 0 <= arrived - series["at"] <= 900:
                series = {"count": 0, "trend": trend, "seen": []}
            series["at"] = arrived
            series["count"] += int(not repeat or not series["count"])
            if fingerprint is not None:
                series["seen"].append(fingerprint)
        else:
            series = {}
        if code in effects and arrived >= imprint.get("at", 0):
            imprint = {"at": arrived, "code": code, "count": series.get("count", 1)}
    return imprint, series if current else {}


def retract(db, s, key, now):
    """Undo only the residual effect of one owner evaluation, exactly once.

    Args:
        db: Connection holding the same write transaction as the snapshot.
        s: Mutable snapshot already advanced to now, before the new result.
        key: Full owner event digest without the journal stage suffix.
        now: Snapshot time in epoch seconds.

    Returns:
        Whether a correction was appended. The caller saves the snapshot and commits.
    """
    from .tide import BASE, EFFECTS, HALF_LIFE, _clip

    if (
        not db.in_transaction
        or s.get("at") != now
        or not isinstance(key, str)
        or not re.fullmatch("[a-f0-9]{64}", key)
    ):
        return False
    result = db.execute(
        """SELECT r.id, r.entry FROM journal r JOIN journal a ON a.k=?
           WHERE r.k=? AND json_extract(a.entry,'$.source')=?
           AND NOT EXISTS (SELECT 1 FROM journal WHERE k=?)""",
        (key + "arrival", key + "result", OWNER, key + "correction"),
    ).fetchone()
    if not result:
        return False
    event_id, raw = result
    event = json.loads(raw)
    code = LABELS.get(event["label"])
    if (
        event["source"] != OWNER
        or event["kind"] != "result"
        or code not in ("R", "D", "H", "P")
        or not 0 <= now - event["t"] <= 7 * 86400
        or not set(event["delta"]) <= EFFECTS[code].keys()
    ):
        return False

    # Retain every later receipt, including peer relief. A later floor/ceiling
    # can consume a correction, e.g. prior reconciliation already cleared stress.
    later = [
        json.loads(row[0])
        for row in db.execute(
            "SELECT entry FROM journal WHERE id>? ORDER BY id DESC", (event_id,)
        )
    ]
    previous = {**s["drives"], "pressure": s["pressure"].get(OWNER, 0)}
    changes = {**event["delta"], "pressure": event["pressure_delta"]}
    updated = {}
    for dim, amount in changes.items():
        if not amount:
            updated[dim] = previous[dim]
            continue
        half = HALF_LIFE.get(dim, 48) * 3600
        base = BASE.get(dim, 0)
        value = previous[dim] - amount * math.exp2((event["t"] - now) / half)
        tail = 0.0
        for row in later:
            factor = math.exp2((row["t"] - now) / half)
            neutral = base * (1 - factor) + tail
            value = min(neutral + 100 * factor, max(neutral, value))
            if dim == "pressure":
                if row["source"] == OWNER:
                    tail += row.get("pressure_delta", 0) * factor
            else:
                tail += row["delta"].get(dim, 0) * factor
        updated[dim] = _clip(value)
    pressure = updated.pop("pressure")
    imprint, series = _history(db, s, key, EFFECTS)
    receipt = {
        "kind": "correction",
        "t": now,
        "source": OWNER,
        "label": "撤回误判",
        "status": "已更正",
        "ref": key[:8],
        "original": event["label"],
        "original_id": event_id,
        "delta": {k: round(v - previous[k], 4) for k, v in updated.items()},
        "pressure_delta": round(pressure - previous["pressure"], 4),
        "before": round(previous["joy"], 2),
        "joy": round(updated.get("joy", previous["joy"]), 2),
        "trend": "",
        "weight": 0,
        "streak": 0,
        "attempts": [],
        "promise": "",
        "task": "",
    }
    db.execute(
        "INSERT INTO journal(k,entry) VALUES(?,?)",
        (key + "correction", json.dumps(receipt)),
    )
    s["drives"].update(updated)
    s["pressure"][OWNER] = pressure
    for field, item in (("imprint", imprint), ("series", series)):
        if item:
            s.setdefault(field, {})[OWNER] = item
        else:
            s.get(field, {}).pop(OWNER, None)
    return True
