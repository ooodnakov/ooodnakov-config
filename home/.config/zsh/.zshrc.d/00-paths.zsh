# Intentionally empty of code.
#
# PATH and tool-environment setup lives in env/common.sh, which .zshrc sources
# exactly once, early, before the machine-local overrides in local/env.zsh.
# Do not source common.sh again here: it re-runs `brew shellenv` and `fnm env`,
# which costs startup time and can reorder PATH entries.
#
# This file is kept so the .zshrc.d glob order (00-paths -> 10-shell -> ...)
# stays stable and so future path-only tweaks have a home that does not need
# to duplicate common.sh.
