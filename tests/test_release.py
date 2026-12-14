from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
INSTALLER = REPOSITORY_ROOT / "install.py"
UNINSTALLER = REPOSITORY_ROOT / "uninstall.py"
SKILL_SOURCE = REPOSITORY_ROOT / "skills" / "defer-and-resume"


def run(
    *arguments: str,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    if env is None:
        env = dict(os.environ, CODEX_DEFER_RUNTIME="")
    completed = subprocess.run(
        list(arguments),
        cwd=REPOSITORY_ROOT,
        env=env,
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=15,
    )
    if check and completed.returncode != 0:
        raise AssertionError(
            f"command failed ({completed.returncode}): {arguments}\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
    return completed


class InstallerTests(unittest.TestCase):
    def test_malformed_hook_config_does_not_replace_existing_skill(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            codex_home = Path(temporary) / "codex"
            installed_skill = codex_home / "skills" / "defer-and-resume"
            installed_skill.mkdir(parents=True)
            marker = installed_skill / "marker.txt"
            marker.write_text("keep", encoding="utf-8")
            (codex_home / "hooks.json").write_text('{"hooks": []}', encoding="utf-8")

            completed = run(
                sys.executable,
                str(INSTALLER),
                "--codex-home",
                str(codex_home),
                check=False,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertTrue(marker.is_file())

    def test_clean_install_needs_no_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "codex"
            run(sys.executable, str(INSTALLER), "--codex-home", str(home))
            self.assertFalse((home / "hooks.json").exists())
            scripts = home / "skills" / "defer-and-resume" / "scripts"
            self.assertEqual([p.name for p in scripts.glob("*.py")], ["defer.py"])

    def test_upgrade_preserves_other_hooks_and_cached_commands(self) -> None:
        with tempfile.TemporaryDirectory(prefix="codex defer test ") as temporary:
            home = Path(temporary)
            unrelated = {"type": "command", "command": "/usr/bin/true"}
            old_stop = {"command": "python3 '/home/a b/skills/defer-and-resume/scripts/stop_hook.py'"}
            old_prompt = {"commandWindows": r'python "C:\skills\defer-and-resume\scripts\user_prompt_hook.py"'}
            hooks = home / "hooks.json"
            old = {"description": "custom", "hooks": {
                "Stop": [{"matcher": "*", "hooks": [old_stop, unrelated]}],
                "UserPromptSubmit": [{"hooks": [old_prompt]}],
                "SessionStart": [{"hooks": [unrelated]}],
            }}
            hooks.write_text(json.dumps(old), encoding="utf-8")
            expected = {"description": "custom", "hooks": {
                "Stop": [{"matcher": "*", "hooks": [unrelated]}],
                "SessionStart": [{"hooks": [unrelated]}],
            }}
            run(sys.executable, str(INSTALLER), "--codex-home", str(home))
            backup, = home.glob("hooks.json.backup-*")
            self.assertEqual(json.loads(backup.read_text()), old)
            self.assertEqual(json.loads(hooks.read_text()), expected)
            scripts = home / "skills" / "defer-and-resume" / "scripts"
            for name in ("stop_hook.py", "user_prompt_hook.py"):
                self.assertEqual(json.loads(run(sys.executable, str(scripts / name)).stdout),
                                 {"continue": True})
            run(sys.executable, str(INSTALLER), "--codex-home", str(home))
            self.assertFalse(list(scripts.glob("*_hook.py")))
            run(sys.executable, str(UNINSTALLER), "--codex-home", str(home))
            self.assertEqual(json.loads(hooks.read_text()), expected)
            self.assertEqual(list(home.glob("hooks.json.backup-*")), [backup])

    def test_custom_runtime_never_purged(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "codex"
            custom = Path(temporary) / "custom"
            task = custom / "thread" / "task"
            task.mkdir(parents=True)
            (task / "metadata.json").write_text("{}")
            env = dict(os.environ, CODEX_DEFER_RUNTIME=str(custom))
            args = [sys.executable, str(UNINSTALLER), "--codex-home", str(home), "--purge-runtime"]
            self.assertNotEqual(run(*args, env=env, check=False).returncode, 0)
            run(*args, "--force", env=env)
            self.assertTrue((task / "metadata.json").exists())

    def test_uninstall_refuses_incomplete_runtime_but_accepts_completed_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            codex_home = Path(temporary) / "codex"
            run(sys.executable, str(INSTALLER), "--codex-home", str(codex_home))
            task = codex_home.parent / ".cache" / "codex-defer-and-resume" / "thread" / "task"
            task.mkdir(parents=True)
            (task / "metadata.json").write_text("{}", encoding="utf-8")

            refused = run(
                sys.executable,
                str(UNINSTALLER),
                "--codex-home",
                str(codex_home),
                check=False,
            )
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("Refusing to uninstall", refused.stderr)
            self.assertTrue((codex_home / "skills" / "defer-and-resume").exists())

            (task / "result.json").write_text('{"exit_code": 0}', encoding="utf-8")
            run(sys.executable, str(UNINSTALLER), "--codex-home", str(codex_home))
            self.assertFalse((codex_home / "skills" / "defer-and-resume").exists())

            run(sys.executable, str(INSTALLER), "--codex-home", str(codex_home))
            run(
                sys.executable,
                str(UNINSTALLER),
                "--codex-home",
                str(codex_home),
                "--force",
                "--purge-runtime",
            )
            self.assertFalse((codex_home.parent / ".cache" / "codex-defer-and-resume").exists())


class DeferredRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.codex_home = Path(self.temporary.name) / "codex"
        run(sys.executable, str(INSTALLER), "--codex-home", str(self.codex_home))
        self.defer = self.codex_home / "skills" / "defer-and-resume" / "scripts" / "defer.py"
        self.environment = dict(os.environ, CODEX_DEFER_RUNTIME="")
        self.environment.update(
            {
                "CODEX_HOME": str(self.codex_home),
                "CODEX_THREAD_ID": "test-thread",
            }
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def start_task(self, seconds: str, timeout: str = "3") -> Path:
        started = run(
            sys.executable,
            str(self.defer),
            "start",
            "--no-hook",
            "--name",
            "test task",
            "--cwd",
            str(REPOSITORY_ROOT),
            "--timeout",
            timeout,
            "--",
            sys.executable,
            "-c",
            "import sys, time; time.sleep(float(sys.argv[1]))",
            seconds,
            env=self.environment,
        )
        return Path(json.loads(started.stdout)["task_dir"])

    def test_gc_collects_completed_state_without_ack(self) -> None:
        task_dir = self.codex_home.parent / ".cache" / "codex-defer-and-resume" / "test-thread" / "gc-task"
        task_dir.mkdir(parents=True)
        (task_dir / "metadata.json").write_text(
            json.dumps({"registered_at": "2000-01-01T00:00:00+00:00"}),
            encoding="utf-8",
        )
        (task_dir / "result.json").write_text(
            json.dumps({"completed_at": "2000-01-01T00:00:01+00:00", "exit_code": 0}),
            encoding="utf-8",
        )

        run(
            sys.executable,
            str(self.defer),
            "gc",
            "--older-than-hours",
            "0",
            env=self.environment,
        )
        self.assertFalse(task_dir.exists())

    def test_ack_runs_default_gc_and_keeps_current_task(self) -> None:
        old_task = self.codex_home.parent / ".cache" / "codex-defer-and-resume" / "old-thread" / "gc-task"
        old_task.mkdir(parents=True)
        (old_task / "metadata.json").write_text(
            json.dumps({"registered_at": "2000-01-01T00:00:00+00:00"}),
            encoding="utf-8",
        )
        (old_task / "result.json").write_text(
            json.dumps({"completed_at": "2000-01-01T00:00:01+00:00", "exit_code": 0}),
            encoding="utf-8",
        )

        current_task = self.start_task("0.01")
        deadline = time.monotonic() + 5
        while not (current_task / "result.json").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue((current_task / "result.json").exists())
        run(sys.executable, str(self.defer), "ack", "--task-dir", str(current_task), env=self.environment)

        self.assertFalse(old_task.exists())
        self.assertTrue(current_task.exists())
        self.assertTrue((current_task / "ack.json").exists())
        run(sys.executable, str(self.defer), "clean", "--task-dir", str(current_task), env=self.environment)

class SkillMetadataTests(unittest.TestCase):
    def test_skill_frontmatter_and_interface(self) -> None:
        skill = (SKILL_SOURCE / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(skill.startswith("---\n"))
        self.assertIn("\nname: defer-and-resume\n", skill)
        self.assertIn("\ndescription:", skill)
        interface = (SKILL_SOURCE / "agents" / "openai.yaml").read_text(encoding="utf-8")
        self.assertIn('display_name: "Defer and Resume"', interface)

    def test_public_text_contains_no_cjk_characters(self) -> None:
        cjk = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
        text_suffixes = {".md", ".py", ".yaml", ".yml", ".json", ".toml", ".txt"}
        violations: list[str] = []
        for path in REPOSITORY_ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or path.suffix not in text_suffixes:
                continue
            if cjk.search(path.read_text(encoding="utf-8")):
                violations.append(str(path.relative_to(REPOSITORY_ROOT)))
        self.assertEqual(violations, [], f"public text must remain English-only: {violations}")


if __name__ == "__main__":
    unittest.main()
