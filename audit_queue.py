"""Local post-delivery work. Recovery can settle a commitment, never a mood or tool."""

import hashlib
import json
import sqlite3
import time
from contextlib import closing

from . import life


def resolve(context, model):
    """Resolve only the exact provider selected by the administrator."""
    if not model:
        return None
    provider = context.get_provider_by_id(model)
    return provider if callable(getattr(provider, "text_chat", None)) else None


def setup(path):
    """Keep only short-lived evidence for jobs awaiting a decision."""
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS tide_inbox(
          k TEXT PRIMARY KEY, source TEXT, stamp REAL, due REAL, tries INTEGER,
          status TEXT, payload TEXT, issue TEXT, result TEXT, provider TEXT)""")
        db.execute(
            "CREATE INDEX IF NOT EXISTS tide_retry ON tide_inbox(due) WHERE payload<>''"
        )


def ident(source, mid):
    """Reuse the source-scoped key of the delivery journal."""
    return hashlib.sha256((source + "|" + str(mid)).encode()).hexdigest()


def put(path, job):
    """Spool after delivery, before admitting the job to the in-memory queue."""
    source, mid, text, reply, history, at, channel, ids, delivered = job
    key = ident(source, mid)
    if source not in ("用户", "串门") or max(len(text), len(reply)) > 4000:
        return True
    payload = json.dumps(
        [source, str(mid), text, reply, history, at, channel, list(ids), delivered],
        ensure_ascii=False,
    )
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        return (
            db.execute(
                """INSERT OR IGNORE INTO tide_inbox
           SELECT ?,?,?,?,0,'排队',?,'','','' WHERE EXISTS(SELECT 1 FROM journal WHERE k=?)
           AND NOT EXISTS(SELECT 1 FROM journal WHERE k=?)""",
                (
                    key,
                    source,
                    delivered,
                    delivered + 90,
                    payload,
                    key + "arrival",
                    key + "result",
                ),
            ).rowcount
            == 1
        )


def take(path, now):
    """Lease one overdue job. An interrupted assessment becomes eligible again."""
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM tide_inbox WHERE stamp<?", (now - 7 * 86400,))
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='tide_sights'"
        ).fetchone():
            db.execute("DELETE FROM tide_sights WHERE at<?", (now - 86400,))
        db.execute(
            """UPDATE tide_inbox SET payload='',status='待人工核对',issue='超出补审窗口，免罚'
                    WHERE payload<>'' AND stamp<?""",
            (now - 86400,),
        )
        row = db.execute(
            """SELECT k,payload FROM tide_inbox WHERE payload<>'' AND due<=?
                        ORDER BY due LIMIT 1""",
            (now,),
        ).fetchone()
        if not row:
            return
        k, raw = row
        done = db.execute(
            "SELECT entry FROM journal WHERE k=? AND EXISTS (select 1 from tide_inbox where k=? and status='排队')",
            (k + "result", k),
        ).fetchone()
        if done and json.loads(done[0]).get("status") == "已判断":
            db.execute(
                "UPDATE tide_inbox SET payload='',status='已判断' WHERE k=?", (k,)
            )
            return
        if (
            db.execute("SELECT tries FROM tide_inbox WHERE k=?", (k,)).fetchone()[0]
            >= 4
        ):
            db.execute(
                "UPDATE tide_inbox SET payload='',status='待人工核对',issue='补审已达上限，免罚' WHERE k=?",
                (k,),
            )
            return
        db.execute(
            "UPDATE tide_inbox SET due=?, tries=tries+1 WHERE k=?", (now + 180, k)
        )
        return json.loads(raw)


def finish(path, key, result, change, provider, recovery, now):
    """Retire or defer one delivery. Backfill only evidence still safe to apply."""
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        item = db.execute(
            "SELECT tries,source,stamp FROM tide_inbox WHERE k=? AND payload<>''",
            (key,),
        ).fetchone()
        if not item:
            return
        n, source, stamp = item
        status = result[1]
        issue = "" if status == "已判断" else status
        memo = ""
        if change.get("ambiguous") and not recovery:
            issue = "责任与登记结果不一致"
        if result[0] is None or (
            not recovery and (result[0] == "U" or change.get("ambiguous"))
        ):
            if n < 4 and now - stamp < 86400:
                delay = (60, 240, 900, 3600)[n]
                db.execute(
                    """UPDATE tide_inbox SET status='等候补审',issue=?,provider=?,due=?
                    WHERE k=?""",
                    (issue, provider, now + delay, key),
                )
                return
            status = "待人工核对"
        elif recovery:
            status = "已补审"
            info = change.get("info", {})
            if change.get("op") in ("失约", "修改", "取消") or result[0] == "U":
                status = "待人工核对"
                issue = "延迟结果不改旧约或追罚"
            elif db.execute("SELECT 1 FROM life WHERE id=?", (key,)).fetchone():
                memo = "已存在"
            elif (
                change.get("op") == "新增"
                and db.execute(
                    """SELECT 1 FROM life WHERE kind=? AND created>? AND created<=?
                    AND status IS NOT NULL""",
                    ("约定" if source == "用户" else "串门约定", stamp, now),
                ).fetchone()
            ):
                status = "待人工核对"
                issue = "已有后续安排，避免旧约覆盖或重建"
            else:
                if info:
                    info.update(recovered=True, level="临时", no_fault=True)
                memo = life.settle(
                    db, key, change, now, "约定" if source == "用户" else "串门约定"
                )
        else:
            receipt = db.execute(
                "SELECT entry FROM journal WHERE k=?", (key + "result",)
            ).fetchone()
            if receipt:
                memo = json.loads(receipt[0]).get("promise", "")
        db.execute(
            """UPDATE tide_inbox SET status=?,issue=CASE WHEN ?='' THEN issue ELSE ? END,
          payload='',result=?,provider=? WHERE k=?""",
            (status, issue, issue, memo, provider, key),
        )


def panel(path):
    """Return only counters, labels and times. Never expose pending text or model keys."""
    now = time.time()
    with closing(sqlite3.connect(path, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """SELECT source,stamp,tries,status,issue,result,provider,due
                        FROM tide_inbox WHERE stamp>=? ORDER BY stamp DESC""",
            (now - 86400,),
        ).fetchall()
        legacy = db.execute(
            """SELECT json_extract(entry,'$.source') source,json_extract(entry,'$.t') stamp,
                        json_extract(entry,'$.status') issue,'历史未判定' status
                        FROM journal WHERE json_extract(entry,'$.t')>=?
                        AND json_extract(entry,'$.kind')='result' AND json_extract(entry,'$.label')='未判定'
                        AND NOT EXISTS (SELECT 1 FROM tide_inbox WHERE tide_inbox.k=substr(journal.k,1,64))
                        ORDER BY id DESC LIMIT 100""",
            (now - 86400,),
        ).fetchall()
    waiting = sum(r["status"] in ("排队", "等候补审") for r in rows)
    fixed = sum(r["status"] == "已补审" for r in rows)
    open_count = sum(r["status"] == "待人工核对" for r in rows)
    recent = [
        dict(r) for r in [*rows, *legacy] if r["status"] != "已判断" or r["result"]
    ][:12]
    return {
        "total": len(rows),
        "waiting": waiting,
        "fixed": fixed,
        "review": open_count,
        "legacy": len(legacy),
        "provider": next((r["provider"] for r in rows if r["provider"]), ""),
        "recent": recent,
    }
