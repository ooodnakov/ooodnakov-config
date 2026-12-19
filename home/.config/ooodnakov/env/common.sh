# shellcheck shell=sh
if [ -z "$EDITOR" ]; then
  if [ -x "$HOME/.local/share/ooodnakov-config/bin/nvim" ]; then
    export EDITOR="$HOME/.local/share/ooodnakov-config/bin/nvim"
  else
    EDITOR="$(command -v nvim 2>/dev/null || echo '/usr/bin/nvim')"
    export EDITOR
  fi
fi
export VISUAL="${VISUAL:-$EDITOR}"
export PAGER="${PAGER:-less}"
export LESS="-FRX"
export YAZI_CONFIG_HOME="${YAZI_CONFIG_HOME:-$HOME/.config/yazi}"
export PILENS_DATA_DIR="${PILENS_DATA_DIR:-$HOME/.pi-lens/data}"
export SUDO_EDITOR="${SUDO_EDITOR:-$EDITOR}"
alias snvim="sudo -e"

path_prepend() {
  case ":$PATH:" in
  *":$1:"*) ;;
  *) export PATH="$1:$PATH" ;;
  esac
}

if [ -f "$HOME/.local/bin/env" ]; then
  . "$HOME/.local/bin/env"
fi

path_prepend "$HOME/.local/bin"
path_prepend "$HOME/.cargo/bin"
path_prepend "${XDG_DATA_HOME:-$HOME/.local/share}/ooodnakov-config/bin"

if [ -x /opt/homebrew/bin/brew ]; then
  eval "$(/opt/homebrew/bin/brew shellenv)"
elif [ -x /usr/local/bin/brew ]; then
  eval "$(/usr/local/bin/brew shellenv)"
elif [ -x /home/linuxbrew/.linuxbrew/bin/brew ]; then
  eval "$(/home/linuxbrew/.linuxbrew/bin/brew shellenv)"
fi

# npm globals stay independent of whichever Node.js runtime is active (pnpm
# runtime, a version manager such as fnm, or a system package). npm derives
# its global prefix from the `node` binary that launched it, so an unset
# prefix makes `npm i -g` write into a Node runtime directory or the pnpm
# content-addressed store.
# pnpm globals keep their own bin dir through PNPM_HOME below.
export NPM_CONFIG_PREFIX="${NPM_CONFIG_PREFIX:-$HOME/.npm-global}"
path_prepend "$NPM_CONFIG_PREFIX/bin"

export BUN_INSTALL="${BUN_INSTALL:-$HOME/.bun}"
path_prepend "$BUN_INSTALL/bin"
path_prepend "$HOME/.cache/.bun/bin"

export PNPM_HOME="${PNPM_HOME:-$HOME/.local/share/pnpm}"
path_prepend "$PNPM_HOME"
path_prepend "$PNPM_HOME/bin"

export GOPATH="${GOPATH:-$HOME/go}"
path_prepend "$GOPATH/bin"

# fnm (Fast Node Manager). `fnm env` spawns the binary (~70ms under
# MSYS2/Git Bash) and its output only changes when fnm is upgraded, so
# cache it like the zoxide/worktrunk init scripts in .zshrc.
if command -v fnm >/dev/null 2>&1; then
  export FNM_DIR="${FNM_DIR:-$HOME/.local/share/fnm}"
  _oooconf_fnm_cache="${XDG_CACHE_HOME:-$HOME/.cache}/ooodnakov-config/fnm-env.sh"
  mkdir -p "${_oooconf_fnm_cache%/*}" 2>/dev/null
  if [ ! -s "$_oooconf_fnm_cache" ] || [ "$(command -v fnm)" -nt "$_oooconf_fnm_cache" ]; then
    (fnm env --shell bash --use-on-cd 2>/dev/null || fnm env --shell bash) > "$_oooconf_fnm_cache" 2>/dev/null
  fi
  if [ -s "$_oooconf_fnm_cache" ]; then
    # shellcheck source=/dev/null
    . "$_oooconf_fnm_cache"
  else
    eval "$(fnm env --shell bash --use-on-cd 2>/dev/null || fnm env --shell bash)"
  fi
  unset _oooconf_fnm_cache
fi

if ! command -v o >/dev/null 2>&1 && command -v oooconf >/dev/null 2>&1; then
  o() {
    oooconf "$@"
  }
fi
# pnpm runtime set node lts -g
unset -f path_prepend
