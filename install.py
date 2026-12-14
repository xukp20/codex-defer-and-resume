#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import shutil
import uuid
from pathlib import Path

from uninstall import SKILL_NAME, default_codex_home, remove_hook, timestamp


def install_skill(source: Path, destination: Path, backup_root: Path) -> Path | None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = destination.parent / f".{SKILL_NAME}.install-{uuid.uuid4().hex}"
    shutil.copytree(
        source,
        staging,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
    )
    backup: Path | None = None
    if destination.exists():
        backup_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup = backup_root / f"{SKILL_NAME}-{timestamp()}-{uuid.uuid4().hex[:8]}"
        destination.replace(backup)
    staging.replace(destination)
    return backup


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Install the defer-and-resume Codex skill"
    )
    parser.add_argument("--codex-home", type=Path, default=default_codex_home())
    return parser.parse_args()


def main() -> int:
    if os.name not in {"nt", "posix"}:
        raise SystemExit("defer-and-resume supports Windows, macOS, and Linux")
    args = parse_args()
    codex_home = args.codex_home.expanduser().resolve()
    repository_root = Path(__file__).resolve().parent
    source_skill = repository_root / "skills" / SKILL_NAME
    if not (source_skill / "SKILL.md").is_file():
        raise SystemExit(f"Skill source is missing: {source_skill}")

    hook_backup = remove_hook(codex_home)
    destination = codex_home / "skills" / SKILL_NAME
    backup_root = codex_home / "backups" / SKILL_NAME
    skill_backup = install_skill(source_skill, destination, backup_root)
    # An already running Codex process may still invoke its cached commands.
    # Only upgrades need these inert paths. Fresh installs have no hook files.
    if hook_backup:
        for name in ("stop_hook.py", "user_prompt_hook.py"):
            (destination / "scripts" / name).write_text(
                """print('{"continue":true}')\n""", encoding="utf-8"
            )
        print("Restart older Codex sessions before reinstalling to remove the exit stubs.")

    print(f"Installed Skill: {destination}")
    if not shutil.which("hmux"):
        print("Install hmux on PATH for completion messages. Silent mode is available with --no-hook.")
    if skill_backup:
        print(f"Previous Skill backup: {skill_backup}")
    if hook_backup:
        print(f"Previous Hook backup: {hook_backup}")
    print("Start a new Codex task to use the installed Skill.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
