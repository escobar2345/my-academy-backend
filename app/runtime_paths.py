"""Pick a directory the process is actually allowed to write.

Vercel's Python runtime mounts the deployment read-only and only `/tmp` is
writable. Creating `logs/`, upload folders, or the classroom data dir on the
project path raises `OSError: Read-only file system` during import and the
function never starts. Railway and local dev can still use the original path.

This module stays outside `app.utils` on purpose: `app.utils` imports the
LLM client, which imports `app.config`. Config needs this helper while it
is still loading, so it cannot go through that package.
"""

import os
from pathlib import Path


def pick_writable_dir(candidates):
    """Return the first candidate that can be created and written.

    `candidates` is an iterable of path-like values, most preferred first.
    The last candidate is returned even when every probe fails, so callers
    still have a path to report.
    """
    last = None
    for raw in candidates:
        path = Path(raw)
        last = path
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return path
        except OSError:
            continue
    return last


def writable_runtime_dir(preferred, fallback):
    """Prefer `preferred` and fall back when this host cannot write there."""
    return str(pick_writable_dir((preferred, fallback)))


def vercel_runtime():
    """True when this process is a Vercel Function (read-only app dir, /tmp writable)."""
    return bool(os.environ.get("VERCEL"))
