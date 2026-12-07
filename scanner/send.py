"""Send the pushes a scan queued. Runs as its own step, after the scan's results are saved.

    python scanner/send.py

The scan writes what it wants pushed to docs/data/outbox.json and never pushes itself. That way a scan that
fails before saving has pushed nothing, and the next scan can find the same alerts again without doubling up."""
import json
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify  # noqa: E402

DATA = Path(os.environ.get("INSIDER_DATA") or (Path(__file__).resolve().parent.parent / "docs" / "data"))
MAX_AGE_HOURS = 24      # a push that has waited this long is old news: drop it
MAX_PER_RUN = 10


def _read(name, default):
    try:
        return json.loads((DATA / name).read_text())
    except (OSError, ValueError):
        return default


def _write(name, obj):
    tmp = DATA / (name + ".tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":"), ensure_ascii=False))
    os.replace(tmp, DATA / name)


def main(dry=False):
    box = _read("outbox.json", [])
    if not box:
        return 0
    now = datetime.now(timezone.utc)
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    log, keep, done = _read("pushlog.json", []), [], set(x["id"] for x in _read("pushlog.json", []))
    for item in box[:MAX_PER_RUN]:
        try:
            age = now - datetime.fromisoformat(item["at"])
        except (KeyError, ValueError):
            age = timedelta(0)
        if item.get("id") in done or age > timedelta(hours=MAX_AGE_HOURS):
            continue                                      # already sent once, or too old to be useful
        try:
            n = notify.send(item["msg"], repo, token, dry=dry)
            log.append({"at": now.isoformat(timespec="seconds"), "id": item.get("id"), "title": item["msg"]["title"], "devices": n})
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            keep.append(item)                             # try again next run
    _write("outbox.json", keep + box[MAX_PER_RUN:])
    _write("pushlog.json", log[-200:])
    return len(box) - len(keep)


if __name__ == "__main__":
    print("pushes handled:", main(dry="--dry" in sys.argv))
