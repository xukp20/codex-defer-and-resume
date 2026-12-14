#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SKILL_NAME = "defer-and-resume"


def timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def default_codex_home() -> Path:
    configured = os.environ.get("CODEX_HOME", "").strip()
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def read_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise SystemExit(f"{path} must contain a JSON object")
    return value


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)
    os.chmod(path, 0o600)


def is_defer_hook(hook: Any) -> bool:
    if not isinstance(hook, dict):
        return False
    for key in ("command", "commandWindows", "command_windows"):
        command = str(hook.get(key, "")).replace("\\", "/").rstrip().rstrip("\"'")
        if command.endswith(("/defer-and-resume/scripts/stop_hook.py",
                             "/defer-and-resume/scripts/user_prompt_hook.py")):
            return True
    return False


def remove_hook(codex_home: Path) -> Path | None:
    hooks_path = codex_home / "hooks.json"
    if not hooks_path.exists():
        return None
    config = read_object(hooks_path)
    hooks = config.get("hooks")
    if hooks is None:
        return None
    if not isinstance(hooks, dict):
        raise SystemExit(f"{hooks_path}: 'hooks' must be a JSON object")
    changed = False
    retained_by_event: dict[str, list[Any]] = {}
    for event_name in ("Stop", "UserPromptSubmit"):
        event_groups = hooks.get(event_name)
        if event_groups is None:
            continue
        if not isinstance(event_groups, list):
            raise SystemExit(f"{hooks_path}: 'hooks.{event_name}' must be a JSON array")
        retained_groups: list[Any] = []
        for group in event_groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                retained_groups.append(group)
                continue
            remaining = [hook for hook in group["hooks"] if not is_defer_hook(hook)]
            if len(remaining) == len(group["hooks"]):
                retained_groups.append(group)
                continue
            changed = True
            if remaining:
                updated = dict(group)
                updated["hooks"] = remaining
                retained_groups.append(updated)
        retained_by_event[event_name] = retained_groups
    if not changed:
        return None

    backup = hooks_path.with_name(f"hooks.json.backup-{timestamp()}-{uuid.uuid4().hex[:8]}")
    shutil.copy2(hooks_path, backup)
    os.chmod(backup, 0o600)
    for event_name, retained_groups in retained_by_event.items():
        if retained_groups:
            hooks[event_name] = retained_groups
        else:
            hooks.pop(event_name, None)
    write_json_atomic(hooks_path, config)
    return backup


def incomplete_tasks(runtime_root: Path) -> list[Path]:
    if not runtime_root.is_dir():
        return []
    return [
        metadata.parent
        for metadata in runtime_root.glob("*/*/metadata.json")
        if not (metadata.parent / "result.json").exists()
    ]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Uninstall the defer-and-resume Codex skill"
    )
    parser.add_argument("--codex-home", type=Path, default=default_codex_home())
    parser.add_argument("--purge-runtime", action="store_true")
    parser.add_argument("--force", action="store_true", help="Abandon incomplete deferred tasks")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    codex_home = args.codex_home.expanduser().resolve()
    override = os.environ.get("CODEX_DEFER_RUNTIME", "").strip()
    roots = [] if override else [
        codex_home.parent / ".cache" / "codex-defer-and-resume",
        codex_home / "runtime" / SKILL_NAME,
    ]
    active_roots = [Path(override).expanduser()] if override else roots
    active = [task for root in active_roots for task in incomplete_tasks(root)]
    if active and not args.force:
        names = "\n".join(f"- {path}" for path in active)
        raise SystemExit(
            "Refusing to uninstall while deferred tasks are incomplete. "
            "Wait for or cancel them first, or rerun with --force:\n" + names
        )

    hook_backup = remove_hook(codex_home)
    skill_path = codex_home / "skills" / SKILL_NAME
    if skill_path.exists():
        shutil.rmtree(skill_path)
        print(f"Removed Skill: {skill_path}")
    else:
        print(f"Skill was not installed: {skill_path}")

    for root in roots:
        if args.purge_runtime and root.is_dir() and not root.is_symlink():
            shutil.rmtree(root)
            print(f"Removed runtime state: {root}")
        elif root.exists():
            print(f"Retained runtime state: {root}")
    if override:
        print("Custom runtime directories are never automatically removed.")
    if hook_backup:
        print(f"Removed legacy hooks. Previous config backup: {hook_backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
