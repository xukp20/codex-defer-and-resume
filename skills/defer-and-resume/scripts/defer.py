#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


RESULT_STALE_WORKER = 125
RESULT_TIMEOUT = 124
RESULT_CANCELLED = 130
DEFAULT_GC_OLDER_THAN_HOURS = 168.0


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME", "").strip()
    return Path(configured).expanduser().resolve() if configured else Path.home() / ".codex"


def runtime_root() -> Path:
    override = os.environ.get("CODEX_DEFER_RUNTIME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (codex_home().parent / ".cache" / "codex-defer-and-resume").resolve()


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)
    os.chmod(path, 0o600)


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def thread_id() -> str:
    value = os.environ.get("CODEX_THREAD_ID", "").strip()
    if not value:
        raise SystemExit("CODEX_THREAD_ID is not available; run this from a Codex task")
    return value


def validate_task_dir(value: str) -> Path:
    task_dir = Path(value).expanduser().resolve()
    root = runtime_root().resolve()
    if root not in task_dir.parents:
        raise SystemExit(f"task directory is outside runtime root: {task_dir}")
    if not (task_dir / "metadata.json").is_file():
        raise SystemExit(f"not a defer-and-resume task directory: {task_dir}")
    return task_dir


def process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True
            return exit_code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def detached_worker_options() -> dict[str, Any]:
    if os.name == "posix":
        return {"start_new_session": True}
    if os.name == "nt":
        return {
            "creationflags": (
                subprocess.CREATE_BREAKAWAY_FROM_JOB
                | subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.DETACHED_PROCESS
            )
        }
    raise SystemExit("defer-and-resume supports Windows, macOS, and Linux")


def terminate_process_tree(pid: int, grace_seconds: float) -> None:
    if os.name == "nt":
        taskkill = shutil.which("taskkill.exe") or "taskkill.exe"
        subprocess.run(
            [taskkill, "/PID", str(pid), "/T"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        deadline = time.monotonic() + grace_seconds
        while process_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        if process_alive(pid):
            subprocess.run(
                [taskkill, "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        return

    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + grace_seconds
    while process_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    if process_alive(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def create_log(path: Path) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.close(descriptor)
    os.chmod(path, 0o600)


def write_result_if_absent(task_dir: Path, value: dict[str, Any]) -> bool:
    result_path = task_dir / "result.json"
    if result_path.exists():
        return False
    write_json_atomic(result_path, value)
    return True


def stale_worker_result(task_dir: Path) -> dict[str, Any] | None:
    result_path = task_dir / "result.json"
    if result_path.exists():
        return read_json(result_path)
    worker_path = task_dir / "worker.json"
    if not worker_path.exists():
        return None
    worker_info = read_json(worker_path)
    pid = int(worker_info.get("pid", 0))
    if process_alive(pid):
        return None
    metadata = read_json(task_dir / "metadata.json")
    value = {
        "task_id": metadata["task_id"],
        "name": metadata["name"],
        "started_at": worker_info.get("started_at"),
        "completed_at": now_iso(),
        "exit_code": RESULT_STALE_WORKER,
        "error": "worker exited without writing result.json",
        "timed_out": False,
        "cancelled": False,
        "log_path": str(task_dir / "output.log"),
    }
    write_result_if_absent(task_dir, value)
    return read_json(task_dir / "result.json")


@contextmanager
def wake_slot(folder: Path):
    """Serialize queue publication and inbox reads, including across processes."""
    # This single row is a hint. Results and per-task receipts remain authoritative.
    with closing(sqlite3.connect(folder / ".wake.sqlite", timeout=90)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS wake (request TEXT, submission TEXT)")
        yield db


def wake_message(request: str) -> str:
    return f"Run defer.py inbox --request-id {request} and review the results before continuing."


def still_queued(hmux: str, owner: str, request: str, submission: str) -> bool:
    """Never attach to a consumed, edited, unrelated or unverifiable message."""
    try:
        p = subprocess.run(
            [hmux, "--external", "--as", "defer", "queue", "list", "--thread", owner,
             "--limit", "100"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        )
        view = json.loads(p.stdout)
        if p.returncode or view.get("threadId") != owner:
            return False
        return any(
            item.get("clientUserMessageId") == request
            and item.get("queuedSubmissionId") == submission
            and item.get("preview") == wake_message(request)
            for item in view["data"]
        )
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired, AttributeError):
        return False


def inbox(args: argparse.Namespace) -> int:
    """Seal just this wake. A late completion must acquire a new wake."""
    owner = thread_id()
    if owner in {".", ".."} or Path(owner).name != owner:
        raise SystemExit("Invalid Codex thread ID")
    folder = runtime_root() / owner
    items = []
    if folder.is_dir():
        with wake_slot(folder) as db:
            for path in sorted(folder.glob("*/notify.json")):
                try:
                    if read_json(path).get("request_id") != args.request_id:
                        continue
                    task = path.parent
                    if (task / "ack.json").exists() or (task / "cancel.json").exists():
                        continue
                    result = read_json(task / "result.json")
                    if not result["cancelled"]:
                        items.append({"result": str(task / "result.json"),
                                      "exit_code": result["exit_code"],
                                      "timed_out": result["timed_out"]})
                except FileNotFoundError:
                    continue  # Concurrent cleanup.
            db.execute("DELETE FROM wake WHERE request = ?", (args.request_id,))
    print(json.dumps(items, ensure_ascii=False))
    return 0


def notify_owner(task_dir: Path, hmux: str) -> None:
    owner = task_dir.parent.name
    if owner != thread_id():
        raise ValueError("defer notification belongs to another thread")
    # A separate marker keeps already-running pre-inbox workers independent.
    ready = task_dir / "inbox.ready"
    ready.touch(exist_ok=False, mode=0o600)
    time.sleep(1)
    with wake_slot(task_dir.parent) as db:
        if not ready.exists():
            return
        claimed = []
        for marker in sorted(task_dir.parent.glob("*/inbox.ready")):
            path = marker.parent
            if (path / "cancel.json").exists() or (path / "ack.json").exists():
                marker.unlink(missing_ok=True)
                continue
            claimed.append(path)
        if not claimed:
            return
        publish(db, hmux, owner, claimed)


def publish(db: sqlite3.Connection, hmux: str, owner: str, claimed: list[Path]) -> None:
    def record(request: str, state: str, **fields: Any) -> None:
        for path in claimed:
            write_json_atomic(path / "notify.json", dict(
                state=state, request_id=request, updated_at=now_iso(), **fields))
            (path / "inbox.ready").unlink(missing_ok=True)

    pending = db.execute("SELECT request, submission FROM wake").fetchone()
    if pending and still_queued(hmux, owner, *pending):
        record(pending[0], "accepted", submission_id=pending[1], joined=True)
        return

    request = "defer-" + claimed[0].name
    record(request, "sending")
    try:
        p = subprocess.run(
            [hmux, "--external", "--as", "defer", "send", "--thread", owner,
             "--mode", "queue", "--message-prefix", "none", "--request-id", request,
             "--message", wake_message(request), "--format", "json"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45,
        )
        receipt = json.loads(p.stdout)
        if (p.returncode or receipt.get("accepted") is not True or
                receipt.get("threadId") != owner or receipt.get("requestId") != request):
            record(request, "unconfirmed", exit_code=p.returncode)
            return
        submission = receipt.get("queuedSubmissionId")
        if submission:
            db.execute("DELETE FROM wake")
            db.execute("INSERT INTO wake VALUES (?, ?)", (request, submission))
        record(request, "accepted", submission_id=submission)
    except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError) as exc:
        record(request, "unconfirmed", error=type(exc).__name__)


def worker(task_dir: Path) -> int:
    metadata = read_json(task_dir / "metadata.json")
    command_payload = json.load(sys.stdin)
    if not isinstance(command_payload, list) or not all(isinstance(item, str) for item in command_payload):
        raise SystemExit("worker command payload must be a JSON string array")
    command = command_payload
    log_path = task_dir / "output.log"
    create_log(log_path)
    started_at = now_iso()
    exit_code = 127
    error: str | None = None
    timed_out = False
    try:
        with log_path.open("ab", buffering=0) as log_file:
            completed = subprocess.run(
                command,
                cwd=metadata["cwd"],
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=metadata.get("timeout_seconds"),
            )
            exit_code = completed.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        exit_code = RESULT_TIMEOUT
        error = f"command exceeded timeout of {metadata.get('timeout_seconds')} seconds"
        with log_path.open("ab", buffering=0) as log_file:
            log_file.write((error + "\n").encode())
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        with log_path.open("ab", buffering=0) as log_file:
            log_file.write((error + "\n").encode())

    finished = write_result_if_absent(
        task_dir,
        {
            "task_id": metadata["task_id"],
            "name": metadata["name"],
            "started_at": started_at,
            "completed_at": now_iso(),
            "exit_code": exit_code,
            "error": error,
            "timed_out": timed_out,
            "cancelled": False,
            "log_path": str(log_path),
        },
    )
    if finished and metadata.get("notify"):
        notify_owner(task_dir, metadata["notify"])
    return 0


def start(args: argparse.Namespace) -> int:
    if os.name not in {"nt", "posix"}:
        raise SystemExit("defer-and-resume supports Windows, macOS, and Linux")
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if args.after is not None:
        if command or not math.isfinite(args.after) or args.after <= 0:
            raise SystemExit("--after requires positive seconds and no command")
        command = [sys.executable, "-c", "import sys,time; time.sleep(float(sys.argv[1]))", str(args.after)]
    if not command:
        raise SystemExit("a command is required after --")
    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
        raise SystemExit("--timeout must be greater than zero")

    current_thread = thread_id()
    notify = None
    if not args.no_hook:
        notify = shutil.which("hmux")
        if not notify:
            raise SystemExit("completion notification requires hmux on PATH")
        try:
            owner = uuid.UUID(current_thread)
        except ValueError:
            raise SystemExit("completion notification requires a Codex thread UUID") from None
        if str(owner) != current_thread:
            raise SystemExit("completion notification requires a Codex thread UUID")
    if current_thread in {".", ".."} or Path(current_thread).name != current_thread:
        raise SystemExit("Invalid Codex thread ID")
    task_id = uuid.uuid4().hex
    task_dir = runtime_root() / current_thread / task_id
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise SystemExit(f"working directory does not exist: {cwd}")

    task_dir.mkdir(parents=True, mode=0o700)
    write_json_atomic(
        task_dir / "metadata.json",
        {
            "version": 3,
            "task_id": task_id,
            "thread_id": current_thread,
            "name": args.name,
            "cwd": str(cwd),
            "executable": Path(command[0]).name,
            "argument_count": max(0, len(command) - 1),
            "timeout_seconds": args.timeout,
            "notify": notify,
            "registered_at": now_iso(),
        },
    )
    create_log(task_dir / "output.log")

    child = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "_worker", str(task_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        text=True,
        **detached_worker_options(),
    )
    if child.stdin is None:
        raise SystemExit("failed to open worker command channel")
    child.stdin.write(json.dumps(command, ensure_ascii=False))
    child.stdin.close()
    write_json_atomic(task_dir / "worker.json", {"pid": child.pid, "started_at": now_iso()})
    print(json.dumps({"task_id": task_id, "task_dir": str(task_dir), "worker_pid": child.pid}, ensure_ascii=False))
    return 0


def task_status(task_dir: Path) -> dict[str, Any]:
    metadata = read_json(task_dir / "metadata.json")
    result = stale_worker_result(task_dir)
    worker_info = read_json(task_dir / "worker.json") if (task_dir / "worker.json").exists() else {}
    if (task_dir / "ack.json").exists():
        state = "acknowledged"
    elif result:
        state = "completed"
    elif process_alive(int(worker_info.get("pid", 0))):
        state = "running"
    else:
        state = "starting"
    value: dict[str, Any] = {
        "task_dir": str(task_dir),
        "task_id": metadata.get("task_id"),
        "thread_id": metadata.get("thread_id"),
        "name": metadata.get("name"),
        "state": state,
        "registered_at": metadata.get("registered_at"),
        "worker_pid": worker_info.get("pid"),
    }
    if metadata.get("notify"):
        receipt = task_dir / "notify.json"
        value["notification"] = read_json(receipt) if receipt.exists() else {
            "state": "cancelled" if (task_dir / "cancel.json").exists() else "pending"}
    if result:
        value.update(
            {
                "completed_at": result.get("completed_at"),
                "exit_code": result.get("exit_code"),
                "error": result.get("error"),
                "timed_out": result.get("timed_out", False),
                "cancelled": result.get("cancelled", False),
            }
        )
    return value


def inspect(args: argparse.Namespace) -> int:
    task_dir = validate_task_dir(args.task_dir)
    value: dict[str, Any] = {"task_dir": str(task_dir), "status": task_status(task_dir)}
    for name in ("metadata.json", "worker.json", "cancel.json", "result.json", "notify.json", "ack.json"):
        path = task_dir / name
        if path.exists():
            value[name.removesuffix(".json")] = read_json(path)
    print(json.dumps(value, ensure_ascii=False, indent=2))
    return 0


def status(args: argparse.Namespace) -> int:
    print(json.dumps(task_status(validate_task_dir(args.task_dir)), ensure_ascii=False, indent=2))
    return 0


def list_tasks(args: argparse.Namespace) -> int:
    root = runtime_root()
    task_dirs: list[Path] = []
    if args.all_threads:
        if root.is_dir():
            for thread_dir in root.iterdir():
                if thread_dir.is_dir():
                    task_dirs.extend(child for child in thread_dir.iterdir() if (child / "metadata.json").is_file())
    else:
        thread_dir = root / thread_id()
        if thread_dir.is_dir():
            task_dirs.extend(child for child in thread_dir.iterdir() if (child / "metadata.json").is_file())
    values = [task_status(path) for path in sorted(task_dirs)]
    print(json.dumps(values, ensure_ascii=False, indent=2))
    return 0


def acknowledge(args: argparse.Namespace) -> int:
    task_dir = validate_task_dir(args.task_dir)
    if not (task_dir / "result.json").exists():
        raise SystemExit("cannot acknowledge an incomplete task")
    write_json_atomic(task_dir / "ack.json", {"acknowledged_at": now_iso()})
    # Keep acknowledgement backwards-compatible while opportunistically
    # collecting completed state that has exceeded the default retention.
    # The just-written ack timestamp keeps this task out of the same sweep.
    try:
        collect_garbage(DEFAULT_GC_OLDER_THAN_HOURS)
    except OSError:
        # A cleanup failure must not turn a successful acknowledgement into a
        # failed operation. The next ack or explicit gc can retry it.
        pass
    print(json.dumps(task_status(task_dir), ensure_ascii=False))
    return 0


def cancel(args: argparse.Namespace) -> int:
    if args.grace_seconds < 0:
        raise SystemExit("--grace-seconds cannot be negative")
    task_dir = validate_task_dir(args.task_dir)
    write_json_atomic(task_dir / "cancel.json", {"cancelled_at": now_iso()})
    if (task_dir / "result.json").exists():
        print(json.dumps(task_status(task_dir), ensure_ascii=False))
        return 0
    metadata = read_json(task_dir / "metadata.json")
    worker_info = read_json(task_dir / "worker.json")
    pid = int(worker_info.get("pid", 0))
    if process_alive(pid):
        terminate_process_tree(pid, args.grace_seconds)
    write_result_if_absent(
        task_dir,
        {
            "task_id": metadata["task_id"],
            "name": metadata["name"],
            "started_at": worker_info.get("started_at"),
            "completed_at": now_iso(),
            "exit_code": RESULT_CANCELLED,
            "error": "cancelled by agent",
            "timed_out": False,
            "cancelled": True,
            "log_path": str(task_dir / "output.log"),
        },
    )
    print(json.dumps(task_status(task_dir), ensure_ascii=False))
    return 0


def clean(args: argparse.Namespace) -> int:
    task_dir = validate_task_dir(args.task_dir)
    if not args.force and not (task_dir / "result.json").exists():
        raise SystemExit("refusing to clean an incomplete task; wait for completion or use --force")
    worker_path = task_dir / "worker.json"
    if worker_path.is_file():
        pid = int(read_json(worker_path).get("pid", 0))
        deadline = time.monotonic() + 2.0
        while process_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        if not args.force and process_alive(pid):
            raise SystemExit("refusing to clean while the completed worker is still exiting")
    shutil.rmtree(task_dir)
    return 0


def collect_garbage(older_than_hours: float) -> list[str]:
    root = runtime_root()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=older_than_hours)
    removed: list[str] = []
    if root.is_dir():
        for metadata_path in root.glob("*/*/metadata.json"):
            task_dir = metadata_path.parent
            result_path = task_dir / "result.json"
            if not result_path.is_file():
                # Never collect a registration whose worker has not produced
                # a terminal result.
                continue
            worker_path = task_dir / "worker.json"
            if worker_path.is_file():
                try:
                    if process_alive(int(read_json(worker_path).get("pid", 0))):
                        continue
                except (TypeError, ValueError, OSError, json.JSONDecodeError):
                    continue
            try:
                ack_path = task_dir / "ack.json"
                if ack_path.is_file():
                    timestamp = read_json(ack_path).get("acknowledged_at")
                else:
                    timestamp = read_json(result_path).get("completed_at")
                if not isinstance(timestamp, str):
                    timestamp = read_json(metadata_path).get("registered_at")
                completed_at = parse_iso(str(timestamp))
            except Exception:
                continue
            if completed_at <= cutoff:
                shutil.rmtree(task_dir)
                removed.append(str(task_dir))
        for thread_dir in root.iterdir():
            if thread_dir.is_dir() and not any(thread_dir.iterdir()):
                thread_dir.rmdir()
    return removed


def gc(args: argparse.Namespace) -> int:
    if args.older_than_hours < 0:
        raise SystemExit("--older-than-hours cannot be negative")
    removed = collect_garbage(args.older_than_hours)
    print(json.dumps({"removed": removed, "count": len(removed)}, ensure_ascii=False))
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="action", required=True)

    start_parser = subparsers.add_parser("start")
    start_parser.add_argument("--name", required=True)
    start_parser.add_argument("--cwd", default=os.getcwd())
    start_parser.add_argument("--timeout", type=float)
    start_parser.add_argument("--after", type=float, metavar="SECONDS", help="use a one-shot timer instead of a command")
    mode = start_parser.add_mutually_exclusive_group()
    mode.add_argument("--notify", action="store_true", help="queue a completion message to this thread (default)")
    mode.add_argument(
        "--no-hook", action="store_true",
        help="run silently without a completion message",
    )
    start_parser.add_argument("command", nargs=argparse.REMAINDER)

    worker_parser = subparsers.add_parser("_worker")
    worker_parser.add_argument("task_dir")

    inbox_parser = subparsers.add_parser("inbox")
    inbox_parser.add_argument("--request-id", required=True)

    inspect_parser = subparsers.add_parser("inspect")
    inspect_parser.add_argument("--task-dir", required=True)

    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("--task-dir", required=True)

    list_parser = subparsers.add_parser("list")
    list_parser.add_argument("--all-threads", action="store_true")

    ack_parser = subparsers.add_parser("ack")
    ack_parser.add_argument("--task-dir", required=True)

    cancel_parser = subparsers.add_parser("cancel")
    cancel_parser.add_argument("--task-dir", required=True)
    cancel_parser.add_argument("--grace-seconds", type=float, default=1.0)

    clean_parser = subparsers.add_parser("clean")
    clean_parser.add_argument("--task-dir", required=True)
    clean_parser.add_argument("--force", action="store_true")

    gc_parser = subparsers.add_parser("gc")
    gc_parser.add_argument("--older-than-hours", type=float, default=DEFAULT_GC_OLDER_THAN_HOURS)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.action == "start":
        return start(args)
    if args.action == "_worker":
        return worker(validate_task_dir(args.task_dir))
    if args.action == "inbox":
        return inbox(args)
    if args.action == "inspect":
        return inspect(args)
    if args.action == "status":
        return status(args)
    if args.action == "list":
        return list_tasks(args)
    if args.action == "ack":
        return acknowledge(args)
    if args.action == "cancel":
        return cancel(args)
    if args.action == "clean":
        return clean(args)
    if args.action == "gc":
        return gc(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
