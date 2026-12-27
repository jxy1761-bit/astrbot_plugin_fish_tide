"""Resolve only the verified workspace and canonical daily files."""

import re
from datetime import date
from pathlib import Path

from .settings import confined


def read_day(root: Path, selected: str, folder: str, name: str = "") -> dict:
    """List regular dated Markdown files in a single configured workspace directory."""
    directory = confined(root, folder)
    days = {}
    for path in directory.iterdir():
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.md", path.name):
            continue
        try:
            date.fromisoformat(path.stem)
            if path.is_file() and path.resolve() == path and path.stat().st_nlink == 1:
                days[path.stem] = path
        except (ValueError, OSError):
            continue
    dates = sorted(days, reverse=True)
    result = {"name": name, "dates": dates}
    if not dates:
        return result
    selected = selected or dates[0]
    path = days.get(selected)
    if path is None:
        return {**result, "error": "这一天没有独立日记。"}
    with path.open("rb") as stream:
        content = stream.read(1024 * 1024 + 1)
    if len(content) > 1024 * 1024:
        return {**result, "error": "这篇日记超过 1 MB，未加载。"}
    text = content.decode("utf-8-sig")
    return {**result, "date": selected, "text": text}
