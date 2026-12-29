"""Use a single calendar for external event lookups."""

import sqlite3
import re
from datetime import datetime
from .tide import ZONE


def read(path):
    """Open an existing database, without creating a new one."""
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)


def date(at):
    """Resolve calendar references in the configured time zone."""
    return datetime.fromtimestamp(at, ZONE).strftime("%Y-%m-%d %H:%M")


def terms(text):
    """Extract terms solely for retrieval, never for deciding truth or blame."""
    return {
        s[i : i + 2]
        for s in re.findall(r"[\w]+", text.lower())
        for i in range(len(s) - 1)
    }
