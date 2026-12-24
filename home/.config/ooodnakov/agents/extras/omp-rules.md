### Oh My Pi: search and execution

- Batch independent searches and reads in one turn with bounded concurrency. Keep dependent steps ordered. Reuse results already in context; refresh only stale or incomplete data.
- Prefer native `grep`, `glob` and `read` for files, and LSP for symbols. Start with the narrowest relevant paths. For repository-wide searches use native tools or ignore-aware `rg`/`fd`, not recursive shell `grep` or `find`. Skip dependencies, generated files, caches, logs and QA artifacts unless they are the target.
- Return only the matches and excerpts needed for the next decision. Preserve relevant errors and diagnostics. Check exit codes and result content, not just tool status.
- Diagnose failures before retrying. Never repeat an unchanged failing call. After two failed fetches of the same document, including different line ranges, use another source or report the gap.
- Rely on completion notifications for background work. Do not poll or rerun commands just to retrieve output.

- When delegated work in an indexed repo, reuse the supplied map. For missing cross-file context, ask `codegraph_explore` in English with symbols or paths and `maxFiles` 2–4. Fall back to native tools if unavailable or stale. Never create an index without permission.
