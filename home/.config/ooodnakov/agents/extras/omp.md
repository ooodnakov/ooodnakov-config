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
