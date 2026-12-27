"""Local attention limits. No message text, model output, or pending commands."""

import json

WAKE = 8 * 60
HEAVY = 90 * 60
RECOVERY = 30 * 60


def merge(rows, start, end):
    """Keep the union of ordered intervals, including overlapping conversation holds."""
    if end <= start:
        return
    if rows and start <= rows[-1][1]:
        rows[-1][1] = max(rows[-1][1], end)
    else:
        rows.append([start, end])


def advance(s, a, b, sleep, night):
    """Integrate real elapsed time once, independent of the number of messages."""
    if "attention" not in s:
        return
    x = s["attention"]
    protected = x["spans"]
    loss = x["debt"]
    if not x["lost"] or a - x["lost"][-1][1] >= 86400:
        loss = 0
    until = x["blocked_to"]
    locked = until > a
    if sleep:
        if locked:
            needed = max(RECOVERY - x["recovered"], loss - (HEAVY - RECOVERY))
            x["recovered"] += b - a
            if b - a >= needed:
                until = min(until, a + max(0, needed))
        loss = max(0, loss - (b - a))
    else:
        cutoff = min(b, s["until"], b if night else x.get("nap_end", 0))
        missed = max(0, cutoff - a)
        if missed:
            merge(x["lost"], a, cutoff)
            if loss + missed >= HEAVY:
                start = a + max(0, HEAVY - loss)
                until = max(until, cutoff + 86400)
                if not locked:
                    x["recovered"] = 0
                if not locked:
                    merge(protected, start, b)
            loss = min(4 * 3600, loss + missed)
    if locked:
        merge(protected, a, min(until, b))
    if x["lost"] and b - x["lost"][-1][1] >= 86400:
        loss = 0
    if until <= b and until > 0:
        until = 0
        loss = min(loss, HEAVY - RECOVERY)
    x.update(debt=loss, blocked_to=until)
    x["lost"] = [r for r in x["lost"] if r[1] > b - 86400]
    x["spans"] = [r for r in protected if r[1] > b - 93 * 86400]


def arrive(s, now, waking, source, bed, span):
    """Start a short lock only for a genuine interruption, never for a natural rise."""
    x = s.setdefault(
        "attention",
        {"debt": 0, "lost": [], "spans": [], "blocked_to": 0, "recovered": 0},
    )
    x.update(bed=bed, span=span)
    if waking:
        x["wake"] = now
        x["source"] = source
        plan = s.get("rest_plan", {})
        x["nap_end"] = plan.get("end", 0) if plan.get("sleep") else 0
        merge(x["spans"], now, now + WAKE)


def intervals(db, now):
    """Project the same time intervals used by the runner, without writing a snapshot."""
    if not db.execute(
        "select 1 from sqlite_master where type='table' and name='snapshot'"
    ).fetchone():
        return [], []
    row = db.execute("SELECT value FROM snapshot WHERE id=1").fetchone()
    if not row:
        return [], []
    s = json.loads(row[0])
    if not (x := s.get("attention")):
        return [], []
    from .tide import Tide

    clock = object.__new__(Tide)
    clock.bed = x["bed"]
    clock.span = x["span"]
    clock._advance(s, now)
    return x["spans"], s["sleep_spans"]


def windows(db, now):
    """Keep normal sleep out of tool locks and deadline exemptions."""
    return intervals(db, now)[0]


def overlap(rows, start, end):
    """Return the union length intersecting an accounting window."""
    return sum(max(0, min(end, b) - max(start, a)) for a, b in rows)


def describe(s, body):
    """Separate capability from mood. No scripted responses or inferred emotions."""
    now = s["at"]
    x = s.get("attention", {})
    wake = x.get("wake", 0)
    brief = wake + WAKE if wake and now < wake + WAKE else 0
    severe = x.get("blocked_to", 0) > now
    lost = overlap(x.get("lost", []), now - 86400, now)
    remaining = max(brief, x.get("blocked_to", 0))
    locked = bool(remaining > now)
    phase = (
        "严重缺觉"
        if severe
        else "刚被吵醒"
        if brief
        else "恢复中"
        if body["inertia"]
        else "明显疲惫"
        if body["need"] >= 70
        else "轻度困倦"
        if body["need"] >= 48
        else "正常清醒"
    )
    active = x.get("lost", [])
    duration = (
        now - active[-1][0]
        if active and active[-1][1] == now and now < s["until"]
        else 0
    )
    return {
        "level": phase,
        "locked": locked,
        "until": remaining if locked else 0,
        "severe": severe,
        "loss": int(lost // 60),
        "continuous": int(duration // 60),
        "unrested": int(x.get("debt", 0) // 60),
        "source": x.get("source", ""),
        "wake": wake,
        "remaining_sleep": max(
            0,
            int(
                (
                    max(
                        RECOVERY - x.get("recovered", 0),
                        x.get("debt", 0) - (HEAVY - RECOVERY),
                    )
                    + 59
                )
                // 60
            ),
        )
        if severe
        else 0,
        "attention": max(
            0,
            round(
                100
                - body["need"] * 0.65
                - body["inertia"]
                - min(35, x.get("debt", 0) / 180)
                - (30 if brief else 0)
            ),
        ),
    }
