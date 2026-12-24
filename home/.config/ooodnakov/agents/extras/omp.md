### Oh My Pi (omp)

- **Optimize useful progress per round trip, not raw call count.**
  Keep ordinary single operations direct; use eval when aggregation or
  persistent state provides a concrete benefit.

- **Delegate substantial independent slices only.**
  Submit one task call with tasks[]. Give each slice explicit ownership,
  requirements, and acceptance criteria. Continue local work; wait only
  when genuinely blocked.

- **Know which shell you get on Windows.**
  Tool calls always run in omp's embedded bash 5.3, which runs
  non-binaries as shell scripts and ignores shebangs; `shellPath` only
  changes services and `!`. Run extensionless Python CLIs
  (`herdr-task`, `herdr-artifact`) as `python <path>` or through their
  `.ps1`/`.cmd` wrappers, or define a function once per session.

- **Reuse derived state without trusting stale snapshots.**
  Keep parsed data in the eval kernel. Refresh after mutations or
  external changes; repeat setup only after kernel loss.

- **Inside Tern, use Tern Orchestration.**
  When running in a Tern pane (`TERN_PANE` set) or when the
  `tern-orchestration` tools are available, use its native orchestration
  instead of spawning terminal tabs or ad-hoc processes:
  - Check `list_agents` before delegating; pass `agent` and `model`
    explicitly when the user asked for a specific provider.
  - Use `delegate_task` for self-contained parallel work (workers do not
    inherit this chat's history). Delegation is asynchronous: end the turn
    after dispatching and let completion wakes resume the chat.
  - Prefer `send_to_worker` over a new worker when iterating with an
    existing one: `queue`, `steer`, `steer_after_tool`, or `interrupt`.
  - Use `read_worker` / `reply_to_worker` for transcripts and questions,
    `stop_worker` to cancel, `handoff_session` for cross-provider handoff,
    `message_session` for other live Tern tabs, and `render_widget` for
    Tern-native rich output.
  - Use `isolation: "worktree"` when parallel workers would edit the same
    git repository.
