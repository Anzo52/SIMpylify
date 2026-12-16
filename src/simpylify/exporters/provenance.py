"""Directory locking and payload-free export transaction records."""

from contextlib import contextmanager
import fcntl
import importlib.metadata
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import uuid


class ExportStateError(ValueError):
    """The output directory cannot safely receive an export."""


@contextmanager
def output_lock(directory, name=".simpylify.lock"):
    """Hold one nonblocking advisory lock for the entire output directory."""
    if Path(name).name != name or not name.startswith(".simpylify"):
        raise ExportStateError("Invalid output lock name")
    path = directory / name
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) |
                 getattr(os, "O_NONBLOCK", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ExportStateError("Output lock is not a regular file")
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ExportStateError("Another export is using this output directory") from exc
        yield
    finally:
        os.close(fd)


def pysim_revision():
    """Read an installed VCS commit when available; never infer a tested revision."""
    module = sys.modules.get("pySim")
    filename = getattr(module, "__file__", None)
    if not filename:
        return "unknown"
    module_path = Path(filename).resolve()
    for name in importlib.metadata.packages_distributions().get("pySim", []):
        try:
            distribution = importlib.metadata.distribution(name)
            if Path(distribution.locate_file("pySim/__init__.py")).resolve() != module_path:
                continue
            raw = distribution.read_text("direct_url.json")
            data = json.loads(raw) if raw else {}
        except (importlib.metadata.PackageNotFoundError, ValueError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("vcs_info"), dict):
            continue
        vcs = data["vcs_info"]
        commit = vcs.get("commit_id")
        if vcs.get("vcs") == "git" and isinstance(commit, str) and re.fullmatch(r"[a-fA-F0-9]{40,64}", commit):
            return commit.lower()
    root = module_path.parent.parent
    try:
        top = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=5, check=True).stdout.strip()
        if Path(top).resolve() != root:
            return "unknown"
        status = subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false",
                                 "status", "--porcelain"],
                                capture_output=True, text=True, timeout=5, check=True).stdout
        commit = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                                capture_output=True, text=True, timeout=5, check=True).stdout.strip()
        if not status and re.fullmatch(r"[a-fA-F0-9]{40,64}", commit):
            return commit.lower()
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def sync_directory(directory):
    """Make prior renames durable before recording the next transaction state."""
    fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def state_path(directory, category):
    return directory / (".simpylify-" + category + ".json")


def read_state(directory, category):
    """Reject legacy, corrupt, or interrupted output rather than guessing."""
    path = state_path(directory, category)
    output = directory / (category + ".csv")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                     getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        if output.exists():
            raise ExportStateError(f"{category}: CSV has no provenance; use a new output directory")
        return {"version": 1, "category": category, "attempts": []}
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ExportStateError(f"{category}: provenance is not a regular file")
            state = json.load(stream)
    except (ValueError, UnicodeError) as exc:
        raise ExportStateError(f"{category}: invalid provenance") from exc
    if (not isinstance(state, dict) or state.get("version") != 1 or
            state.get("category") != category or not isinstance(state.get("attempts"), list)):
        raise ExportStateError(f"{category}: invalid provenance")
    for attempt in state["attempts"]:
        if not isinstance(attempt, dict) or attempt.get("status") not in ("pending", "complete", "failed"):
            raise ExportStateError(f"{category}: invalid provenance")
        if attempt["status"] == "pending":
            raise ExportStateError(f"{category}: interrupted transaction; inspect output and use a new directory")
    if any(attempt["status"] == "complete" for attempt in state["attempts"]) and not output.is_file():
        raise ExportStateError(f"{category}: completed CSV is missing")
    if output.exists() and not any(attempt["status"] == "complete" for attempt in state["attempts"]):
        raise ExportStateError(f"{category}: CSV has no completed transaction; use a new directory")
    return state


def save_state(directory, category, state):
    """Replace provenance atomically, retaining no card identity or payload."""
    fd, temp_path = tempfile.mkstemp(prefix=".simpylify-state-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, state_path(directory, category))
        sync_directory(directory)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def begin_attempt(directory, category, state, mode, revision):
    attempt = {"id": uuid.uuid4().hex, "status": "pending", "mode": mode,
               "pysim_revision": revision}
    state["attempts"].append(attempt)
    save_state(directory, category, state)
    return attempt
