---
name: herdr-tasks
description: "Use when delegating work inside Herdr, or when the user wants to see and supervise delegated work: create a `herdr-task`, spawn its agent as a labelled herdr-core terminal using the same harness you are running in, and publish every task's result as a `herdr-artifact`."
---

# Herdr tasks and artifacts

Herdr's Tasks panel lists the tasks of a folder, the live status of each task's agent, and the result artifact linked to that task. Two commands drive it:

- `herdr-task` — one task list per folder: `add`, `spawn`, `finish`, `label`, `bind`, `set`, `list`, `show`, `rm`, `kill`.
- `herdr-artifact` — versioned reports: `add`, `update`, `list`, `show`, `rm`. Artifacts may carry `task_id`.

Act on `--folder …`, else the current git worktree, else the cwd; `--json` is intended for scripts.

## Delegate: one task, one agent, the same harness

```sh
herdr-task add "Review the retry logic" --note "src/fetch.ts; report findings."
# prints: t-20261024-ab12cd  todo  Review the retry logic

herdr-task spawn t-20261024-ab12cd -- <your own agent CLI and prompt>
# prints: t-20261024-ab12cd  t12  Review the retry logic
```

**Spawn the harness you are running in, interactive.** Codex runs Codex (`codex "…"`), omp runs omp (`omp "…"`), Claude Code runs Claude Code (`claude "…"`) — the agent's real TUI, in a pane the human can watch and type into; never assume a different one is installed, and do not mix harnesses unless the user asks. Use the print modes (`omp -p`, `codex exec`, `claude -p`) only when the human asked for a machine-only run: those leave no interactive pane. The task's agent is then an ordinary herdr-core terminal, labelled `herdr.task=<slug>#<id>`:

```sh
hc wait t12                  # until it stops working (or --output "…")
hc read t12                  # its screen, to see what it said
hc send t12 "also check the timeout"
herdr-task set t-20261024-ab12cd blocked   # when it needs the human
```

For repo work add `--worktree` (worktrunk when installed, else `git worktree add`), so parallel tasks never share a checkout; `--keep-open` keeps the terminal readable after the program exits. If you started the terminal yourself, pass `--label "$(herdr-task label <id>)"` to `hc run` and then `herdr-task bind <id> <terminal>`.

## Order work with dependencies

When one task must wait for another, say so instead of remembering it:

```sh
herdr-task add "Run the migration" --after t-20261024-ab12cd   # waits for that id
herdr-task dep t-20261024-ef34gh t-20261024-ab12cd             # add a blocker later
herdr-task list --ready                                        # only tasks you may start
```

A task whose blockers are not `done` shows `after N` in the panel and a DEPENDS ON block in its detail; `spawn` refuses it until they finish (`--force` overrides), and the CLI rejects cycles. Do not start a waiting task: finish its blockers first, then `list --ready` again.

## Finish protocol and ownership

The child owns the report: it sees the real logs, screenshots, diff, and checks, so it SHOULD publish its own result before exiting:

```sh
herdr-task finish <task-id> --from /tmp/report.md
# creates a linked artifact, stores result_artifact on the task, and marks it done
```

Use `--text` for a short report. Use `herdr-artifact add/update --task <task-id>` when publishing or revising a report without closing the task. The report belongs in an artifact, not only in the terminal tail.

The parent verifies the linked artifact and the underlying evidence. It is a recovery owner, not the default owner: if the child is blocked by auth/permissions, exits before publishing, or leaves only a terminal report, the parent may publish or update the artifact and then close the task. If an artifact already exists, update it; do not create a duplicate.
## Windows

`herdr-task` and `herdr-artifact` are extensionless Python scripts. PowerShell and cmd resolve the `.ps1`/`.cmd` wrappers linked beside them, so plain `herdr-task …` and `herdr-artifact …` work there. The embedded bash on Windows cannot execute extensionless Python scripts directly; call them through Python:

```sh
herdr-task() { python "$HOME/.local/bin/herdr-task" "$@"; }
herdr-artifact() { python "$HOME/.local/bin/herdr-artifact" "$@"; }
```

## Rules

- One task per delegated piece of work, with a note containing the exact command, allowed files, acceptance checks, and required report fields.
- Never invent an id: `herdr-task list` first, or use the id printed by `add`.
- Keep status honest: `doing` while it runs, `blocked` when it needs the human, `done` only after a linked artifact exists.
- A child may finish its own task, but must not create unrelated or nested tasks unless explicitly asked.
- Agents you start from a task terminal are sub-agents automatically (`parent`) and count under the task.
- Don't `kill` a terminal the human opened or is typing into; the panel's Stop button is theirs.
- For room-creating QA, use one visible Herdr terminal at a time; direct background QA is not a delegated substitute.
