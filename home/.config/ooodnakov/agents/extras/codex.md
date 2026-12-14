### Codex

- If PowerShell profile startup adds noise or fails inside the sandbox, retry the relevant command with `login: false` when supported. Check command resolution in that same shell; profiles can change aliases and PATH.
- When resuming work, check the working tree, running commands and delegated tasks before restarting anything. Reuse completed results only if they match the current revision and inputs.
- For long checks, keep the session handle and capture verbose output in a temporary or ignored log. Confirm the exit code and inspect failures before summarizing.
