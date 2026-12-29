"""Coalesce noisy notification envelopes without consuming anyone's messages."""

import re

from .social import identify


def closing_turn(kin, args, result, now):
    """Recognize our own successful turn ending, never infer the peer's intent."""
    if not kin or identify(args.get("fish")) != kin or getattr(result, "isError", True):
        return None
    text = "".join(getattr(c, "text", "") for c in result.content if c.type == "text")
    if (
        args.get("end") is True
        and not re.search("[?？]", str(args.get("text", "")))
        and text.startswith(("已说出，", "消息已送"))
    ):
        return (kin, now)
    return None


def queue(st, accepted, kin, gap, now, closing=None):
    """Track a single non-sliding window, only for verified peer envelopes.

    Args:
        st: Persisted scheduler state, including already pending lines.
        accepted: Newly accepted notifications eligible to wake the agent.
        kin: Verified peer number.
        gap: Existing minimum wake spacing in seconds.
        now: Observation time in seconds.
        closing: Local delivery evidence, optional and scoped to this turn.
    """
    if not accepted:
        return
    # Older checkpoints and mixed batches always get normal priority.
    current = st.get("dialogue") if st.get("news") else None
    if st.get("news") and not current:
        return
    for item in accepted:
        sender = item.get("from")
        body = str(item.get("text") or "").strip()
        if not (
            kin
            and identify(sender) == kin
            and item.get("kind") in {"talk", "message"}
            and body.startswith(str(sender))
            and re.fullmatch(
                r"(?:给你发了一条消息|(?:在[^，。\n]{1,36})?当面对你说了一句话)[。！!]?",
                body[len(str(sender)) :],
            )
        ):
            st.pop("dialogue", None)
            return
    if current and current.get("kin") != kin:
        st.pop("dialogue", None)
        return
    if not current:
        last = st["last_wake"]
        # Only our own close flag makes a bare notification eligible. A second
        # arrival releases the batch early. Neither texts nor sender counts
        # define a limit on how long this conversation may run.
        ended = closing and closing[0] == kin and last <= closing[1] <= now
        due = (
            last + 2 * gap + min(30, gap / 10)
            if ended and gap and len(accepted) == 1
            else 0
        )
        current = {"kin": kin, "until": due, "n": 0}
        st["dialogue"] = current
    else:
        current["until"] = 0
    current["n"] += len(accepted)


def hint(st, kin):
    """Return a private choice cue, never a reply or a required action."""
    batch = st.get("dialogue")
    if not kin or not batch or batch["kin"] != kin:
        return ""
    return (
        f"\n同伴发来{batch['n']}条对话通知，通知本身没有正文。看过现场再判断。"
        "本轮保持只读。若意思已经传达、只剩礼貌收尾，"
        "也可安静听着或做自己的事，不必为了结束再回一条。"
    )
