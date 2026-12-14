---
name: defer-and-resume
description: Run a command or one-shot timer in the background. By default hmux queues a continuation to the originating Codex thread when it finishes. Use for long builds, queue waits, CI watchers and delayed checks.
---

# Defer and Resume

Use this for authorized work that should continue after the current turn ends. A detached process waits locally. The chat stays available for new messages. A completion queues a normal, potentially billable turn on the owning thread, including when the command fails or times out. If the thread is busy the message waits its turn. No keepalive is needed.

## Start

Use the installed runner from the owning Codex thread. Default notification needs a valid CODEX_THREAD_ID and hmux on PATH. An explicit `--notify` has the same behavior.

```bash
runner="${CODEX_HOME:-$HOME/.codex}/skills/defer-and-resume/scripts/defer.py"
python3 "$runner" start --name "build" -- make all
python3 "$runner" start --name "check later" --after 1800
```

Choose one command or one timer. For a submitted job wrap its blocking terminal wait, never its submit command. Use a suitable `--cwd` and optional `--timeout SECONDS` before the command separator. Save the returned `task_dir` and any remote job ID. Finish other useful work, then end the turn normally. Do not poll, wait for the timer inside the turn, or arrange a second callback for the same completion.

Use `start --no-hook` for silent results when another mechanism already handles delivery. Native subagents without an independent thread use silent mode and hand the task directory or job ID to the owner. Only an independent Codex thread can resume itself.

## Resume

On a wake, run the installed script with the exact request ID from the message.

```bash
runner="${CODEX_HOME:-$HOME/.codex}/skills/defer-and-resume/scripts/defer.py"
python3 "$runner" inbox --request-id "$request_id"
```

This returns all unacknowledged results for that wake, including failures and timeouts. Later completions get a new wake. Read each listed result.json and only the necessary part of output.log. Check current user instructions, job ID and whether another owner already acted. Respect cancellation and avoid duplicate work. Acknowledge handled results individually. Rereading a wake lists only remaining results. The runner sends a request ID only. Do not include secrets in names, output or prompts.

```bash
python3 "$runner" status --task-dir "$task_dir"
python3 "$runner" inspect --task-dir "$task_dir"
python3 "$runner" list
python3 "$runner" cancel --task-dir "$task_dir"
python3 "$runner" ack --task-dir "$task_dir"
python3 "$runner" clean --task-dir "$task_dir"
```

Use the appropriate command individually. Cancellation stops the local process tree. A remote job or a message already queued may still exist. Check that the result has been consumed before cleanup.

A notification marked `accepted` records queue acceptance. Verify the subsequent turn if delivery matters. For ambiguous delivery check `hmux queue check --thread "$CODEX_THREAD_ID" --request-id "$request_id"` using the ID in notify.json. Check the thread before retrying. Do not resubmit the job to repair a notification. The local host, hmux and the owning session must remain available.
