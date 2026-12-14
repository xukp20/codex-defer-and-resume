# Codex Defer and Resume

Run a command or timer in the background, finish the current Codex turn, and
resume the same thread when the work ends. The chat remains available while
the command runs. No lifecycle hooks, cache keepalives or polling turns are
needed.

**Breaking change.** The default now requires [harness-mux](https://github.com/xukp20/harness-mux)
(`hmux`) with Codex queue support. A completion can start a new billable
turn. Use `--no-hook` when you only want the result files. The old `arm`,
`disarm`, and `attention` commands have been removed.

## Install

Use Python 3.9 or newer on Linux, macOS or Windows. For automatic resumes,
install hmux and make sure it can reach the owning Codex thread from the
same machine and account. The installer does not install hmux or change
your account settings.

```sh
git clone https://github.com/xukp20/codex-defer-and-resume.git
cd codex-defer-and-resume
python3 install.py
```

The installer honors `CODEX_HOME` (default `~/.codex`) and accepts
`--codex-home PATH`. Start a fresh Codex session to load the skill.
On Windows use `python` if that is the name of your Python interpreter.

## Use from a Codex thread

Ask Codex to use `$defer-and-resume` for an authorized task. For example,
ask it to run the test suite in the background, end the current turn and
report any failures once the suite finishes. The runner receives the thread
ID from Codex via `CODEX_THREAD_ID`.

```sh
runner="${CODEX_HOME:-$HOME/.codex}/skills/defer-and-resume/scripts/defer.py"
python3 "$runner" start --name "test suite" -- python3 -m unittest discover -s tests
```

The command prints a JSON handle with the task ID, task directory and worker
PID. Save the handle, finish any other useful work and end the turn normally.
The detached worker writes the result first. An idle thread can resume
immediately. While a wake is queued, later completions on this thread and
runtime share it, even when they finish minutes apart. A new prompt does
not cancel a running command.

On wake, use the request ID in the message to read the batch.

```sh
python3 "$runner" inbox --request-id "$request_id"
```

The inbox returns result paths, exit codes and timeout flags. Opening the
batch closes it to new arrivals. A result arriving during review can wake
the thread again. Acknowledge each handled task with `ack`. Reading the same
batch again skips acknowledged and cancelled results.

Other independent examples include a one-shot timer, a bounded wait and a
silent command.

```sh
python3 "$runner" start --name "check later" --after 900
python3 "$runner" start --name "build" --timeout 1800 -- make
python3 "$runner" start --no-hook --name "already monitored" -- make
```

- `--notify` explicitly selects the default. A missing hmux executable or
  invalid thread UUID stops a notifying start before the command launches.
- `--after SECONDS` takes the place of a command. `--timeout SECONDS` bounds
  the local command. The worker queues completion on failure and timeout too.
- For external jobs monitor the blocking wait command for the existing job.
  Keep the job ID. A submission command usually finishes before the job.
- Assign one completion owner. Native subagents without an independent
  thread should use `--no-hook` and hand the task directory to their owner.
  Avoid scheduling a wake for every intermediate step of a batch.

## Check and clean up

Set `task_dir` to the path from the handle. Run each command as needed.

```sh
python3 "$runner" list
python3 "$runner" status --task-dir "$task_dir"
python3 "$runner" inspect --task-dir "$task_dir"
python3 "$runner" cancel --task-dir "$task_dir"
python3 "$runner" ack --task-dir "$task_dir"
python3 "$runner" clean --task-dir "$task_dir"
python3 "$runner" gc --older-than-hours 168
```

Read `result.json` and the relevant part of `output.log` before acting.
Check newer instructions and skip work already handled. Cancel stops the
local worker and its process tree. Remote work and messages already queued
may remain. Acknowledgement runs garbage collection for old completed tasks.
Save important results outside the runtime directory before cleanup.

The default runtime is `.cache/codex-defer-and-resume` under the parent
of the Codex home. Set `CODEX_DEFER_RUNTIME` to use a dedicated directory.
Use a private location. Logs can contain sensitive output. The queued
message carries only a request ID and instructions for reading the batch.
Treat command output as untrusted data.

## Delivery and recovery

The worker needs the local machine and hmux connection to be available at
completion. An `accepted` receipt in `notify.json` confirms queue acceptance.
A receipt with `joined: true` shares an earlier wake. The runner checks
the pending request and submission IDs and message text via `hmux queue list`.
It never edits or deletes queued messages. If the queue cannot be verified,
a new completion can cause an extra wake to avoid losing it. A silent task
never joins a wake. Check the next turn for actual delivery. If a send is unconfirmed, copy the
request ID from the receipt and check the original queue.

```sh
hmux queue check --thread "$CODEX_THREAD_ID" --request-id "$request_id"
```

The runner does not retry uncertain sends. Check the result and thread
before manually continuing. Do not submit a second build just to recover a
missing message.

## Upgrade or uninstall

Finish older hook-based waits before upgrading. They cannot acquire a
notification retroactively. Run `git pull --ff-only` and `python3 install.py`.
The installer backs up the previous skill and saves a copy of `hooks.json`
when removing legacy entries. Other hook commands are preserved. On that
upgrade only, two inert scripts let sessions that cached the old commands
exit normally. Restart those sessions before reinstalling to clear the
scripts. Fresh installations have neither script.

Run `python3 uninstall.py` to remove the skill and retain results. The
uninstaller checks for incomplete tasks. Use `--force` only to abandon that
check. It does not cancel jobs. `--purge-runtime` removes the default and
legacy runtime directories, which may be shared by Codex homes with the
same parent. When `CODEX_DEFER_RUNTIME` is set, automatic purging is disabled.

## Development

```sh
python3 -m py_compile install.py uninstall.py skills/defer-and-resume/scripts/defer.py
python3 -m unittest discover -s tests -v
```

Tests use temporary homes and a fake queue. They never notify a real thread.
