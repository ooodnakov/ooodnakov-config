#!/usr/bin/env bash
# Sourced by scripts/setup/setup.sh; do not execute directly.

link_file() {
  local source
  source="$1"
  local target
  target="$2"
  run_cmd mkdir -p "$(dirname "$target")"
  backup_target "$source" "$target" || {
    record_failure "Backing up $target"
    return 1
  }
  run_cmd ln -sfn "$source" "$target" || {
    record_failure "Linking $target"
    return 1
  }
  ui_line ok "linked $(ui_path "$target" ok)"
}

backup_target() {
  local source
  source="$1"
  local target
  target="$2"
  local target_dir target_name backup_dir

  if [ -L "$target" ]; then
    local current
    current="$(readlink "$target")"
    if [ "$current" = "$source" ]; then
      return
    fi
  fi

  if [ ! -e "$target" ] && [ ! -L "$target" ]; then
    return
  fi

  target_dir="$(dirname "$target")"
  target_name="$(basename "$target")"
  backup_dir="$BACKUP_ROOT$target_dir"
  run_cmd mkdir -p "$backup_dir"

  if [ -d "$target" ] && [ ! -L "$target" ]; then
    run_cmd mv "$target" "$backup_dir/${target_name}.${TIMESTAMP}"
  else
    run_cmd mv "$target" "$backup_dir/${target_name}.${TIMESTAMP}"
  fi
  ui_line ok "backed up $(ui_path "$target" ok) -> $(ui_path "$backup_dir/${target_name}.${TIMESTAMP}" hint)"
}

backup_incomplete_checkout() {
  local target
  target="$1"

  if [ ! -e "$target" ] && [ ! -L "$target" ]; then
    return 0
  fi

  if [ -d "$target/.git" ]; then
    return 0
  fi

  local target_dir target_name backup_dir backup_path backup_index first_child
  target_dir="$(dirname "$target")"
  target_name="$(basename "$target")"

  if [ -d "$target" ]; then
    first_child="$(find "$target" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null || true)"
    if [ -z "$first_child" ]; then
      run_cmd rmdir "$target" || return 1
      return 0
    fi
  fi

  backup_dir="$BACKUP_ROOT$target_dir"
  backup_path="$backup_dir/${target_name}.${TIMESTAMP}"
  backup_index=1
  while [ -e "$backup_path" ] || [ -L "$backup_path" ]; do
    backup_path="$backup_dir/${target_name}.${TIMESTAMP}.$backup_index"
    backup_index=$((backup_index + 1))
  done

  run_cmd mkdir -p "$backup_dir" || return 1
  run_cmd mv "$target" "$backup_path" || return 1
  ui_line ok "backed up incomplete checkout $(ui_path "$target" ok) -> $(ui_path "$backup_path" hint)"
}

clone_repo_with_fallbacks() {
  local repo_url
  repo_url="$1"
  local target
  target="$2"
  local name
  name="$(basename "$target")"
  local label
  label="Cloning $name"

  backup_incomplete_checkout "$target" || return 1
  OOODNAKOV_RECORD_RETRY_FAILURES=0 run_with_retry "$label" git clone "$repo_url" "$target" && return 0
  [ -d "$target/.git" ] && return 0

  backup_incomplete_checkout "$target" || return 1
  OOODNAKOV_RECORD_RETRY_FAILURES=0 run_with_retry "$label with HTTP/1.1" \
    git -c http.version=HTTP/1.1 clone "$repo_url" "$target" && return 0
  [ -d "$target/.git" ] && return 0

  backup_incomplete_checkout "$target" || return 1
  OOODNAKOV_RECORD_RETRY_FAILURES=0 run_with_retry "$label with blobless fallback" \
    git -c http.version=HTTP/1.1 clone --filter=blob:none "$repo_url" "$target" && return 0

  FAILURES+=("$label")
  return 1
}

fetch_repo_ref_with_fallbacks() {
  local target
  target="$1"
  local ref
  ref="$2"
  local name
  name="$(basename "$target")"
  local label
  label="Updating $name"

  OOODNAKOV_RECORD_RETRY_FAILURES=0 run_with_retry "$label" git -C "$target" fetch origin "$ref" && return 0
  OOODNAKOV_RECORD_RETRY_FAILURES=0 run_with_retry "$label with HTTP/1.1" \
    git -c http.version=HTTP/1.1 -C "$target" fetch origin "$ref" && return 0

  FAILURES+=("$label")
  return 1
}

sync_repo() {
  local repo_url
  repo_url="$1"
  local ref
  ref="$2"
  local target
  target="$3"

  if [ -z "$repo_url" ] || [ -z "$ref" ] || [ -z "$target" ]; then
    record_failure "Resolving managed tool metadata for $(basename "${target:-unknown}")"
    return 1
  fi

  if [ ! -d "$target/.git" ]; then
    clone_repo_with_fallbacks "$repo_url" "$target" || return 1
  fi

  # This tool manages file modes itself (see ensure_oh_my_zsh_permissions), so a
  # permission-only difference must never count as a local change that blocks
  # checking out the pinned ref.
  run_cmd git -C "$target" config core.fileMode false

  fetch_repo_ref_with_fallbacks "$target" "$ref" || return 1
  run_with_retry "Pinning $(basename "$target")" git -c advice.detachedHead=false -C "$target" checkout "$ref" || return 1
}

normalize_tree_permissions() {
  local target
  target="$1"

  [ -e "$target" ] || return 0

  run_cmd find "$target" -type d -exec chmod u=rwx,go=rx {} + || return 1
  run_cmd find "$target" -type f -exec chmod u=rw,go=r {} + || return 1
}

restore_git_executable_bits() {
  local repo_root
  repo_root="$1"
  local relative_path

  [ -d "$repo_root/.git" ] || return 0

  while IFS= read -r relative_path; do
    [ -n "$relative_path" ] || continue
    run_cmd chmod u=rwx,go=rx "$repo_root/$relative_path" || return 1
  done < <(
    git -C "$repo_root" ls-files --stage |
      awk '$1 == "100755" { print $4 }'
  )
}

ensure_oh_my_zsh_permissions() {
  local omz_root
  omz_root="$STATE_HOME/oh-my-zsh"
  local git_dir
  local repo_root

  if [ "$DRY_RUN" -eq 1 ]; then
    ui_line hint "[dry-run] normalize file permissions under $(ui_path "$omz_root" hint)"
    TOOL_SUMMARY+=("oh-my-zsh permissions: preview")
    return 0
  fi

  if ! normalize_tree_permissions "$omz_root"; then
    TOOL_SUMMARY+=("oh-my-zsh permissions: failed")
    record_failure "Normalizing oh-my-zsh permissions"
    return 1
  fi

  while IFS= read -r git_dir; do
    repo_root="${git_dir%/.git}"
    restore_git_executable_bits "$repo_root" || {
      TOOL_SUMMARY+=("oh-my-zsh permissions: failed")
      record_failure "Restoring executable bits in $repo_root"
      return 1
    }
  done < <(find "$omz_root" -type d -name .git -prune)

  TOOL_SUMMARY+=("oh-my-zsh permissions: normalized")
}

ensure_ssh_include() {
  local ssh_dir
  ssh_dir="$HOME_DIR/.ssh"
  local ssh_config
  ssh_config="$ssh_dir/config"
  local local_include
  local_include="Include ~/.ssh/config.local"
  local managed_include
  managed_include="Include ~/.config/ooodnakov/ssh/config"

  normalize_managed_ssh_config

  run_cmd mkdir -p "$ssh_dir"
  run_cmd touch "$ssh_config"

  if [ "$DRY_RUN" -eq 1 ]; then
    ui_line hint "[dry-run] ensure SSH include in $(ui_path "$ssh_config" hint)"
    return 0
  fi

  local local_line managed_line
  local_line="$(grep -Fn -m 1 -x "$local_include" "$ssh_config" | cut -d: -f1 || true)"
  managed_line="$(grep -Fn -m 1 -x "$managed_include" "$ssh_config" | cut -d: -f1 || true)"

  if [ -n "$local_line" ] && [ -n "$managed_line" ] && [ "$local_line" -lt "$managed_line" ]; then
    return 0
  fi

  if [ -n "$managed_line" ]; then
    if awk -v local_inc="$local_include" -v managed_inc="$managed_include" '
      BEGIN { inserted = 0 }
      $0 == local_inc { next }
      !inserted && $0 == managed_inc { print local_inc; inserted = 1 }
      { print }
    ' "$ssh_config" >"$ssh_config.tmp" && mv "$ssh_config.tmp" "$ssh_config"; then
      :
    else
      record_failure "Updating SSH include config"
      return 1
    fi
  elif [ -n "$local_line" ]; then
    if awk -v local_inc="$local_include" -v managed_inc="$managed_include" '
      BEGIN { inserted = 0 }
      { print }
      !inserted && $0 == local_inc { print managed_inc; inserted = 1 }
    ' "$ssh_config" >"$ssh_config.tmp" && mv "$ssh_config.tmp" "$ssh_config"; then
      :
    else
      record_failure "Updating SSH include config"
      return 1
    fi
  else
    if {
      printf "%s\n%s\n" "$local_include" "$managed_include"
      if [ -s "$ssh_config" ]; then
        printf "\n"
        cat "$ssh_config"
      fi
    } >"$ssh_config.tmp" && mv "$ssh_config.tmp" "$ssh_config"; then
      :
    else
      record_failure "Updating SSH include config"
      return 1
    fi
  fi

  run_cmd chmod 600 "$ssh_config" || {
    record_failure "Normalizing SSH config permissions"
    return 1
  }
}

sync_ssh_authorized_keys() {
  local script
  script="$REPO_ROOT/scripts/lib/sync_authorized_keys.py"
  [ -f "$script" ] || return 0

  local -a args=(--repo-root "$REPO_ROOT")
  if [ "$DRY_RUN" -eq 1 ]; then
    args+=(--dry-run)
  fi

  local output
  if ! output="$(run_python "$script" "${args[@]}")"; then
    [ -n "$output" ] && printf '%s\n' "$output"
    TOOL_SUMMARY+=("ssh authorized_keys: failed")
    record_failure "Synchronizing SSH authorized_keys"
    return 1
  fi

  if [ -n "$output" ]; then
    printf '%s\n' "$output"
    if [ "$DRY_RUN" -eq 1 ]; then
      TOOL_SUMMARY+=("ssh authorized_keys: preview")
    else
      TOOL_SUMMARY+=("ssh authorized_keys: synced")
    fi
  fi
}

install_fonts() {
  local source_dir
  source_dir="$REPO_ROOT/fonts/meslo"

  if [ -d "$source_dir" ]; then
    run_cmd mkdir -p "$FONT_TARGET_DIR"
    run_cmd cp "$source_dir"/*.ttf "$FONT_TARGET_DIR"/ || record_failure "Copying bundled fonts"
    if command -v fc-cache >/dev/null 2>&1; then
      run_with_spinner "Refreshing font cache" fc-cache -f "$FONT_TARGET_DIR" >/dev/null 2>&1 || true
    fi
  fi
}

install_managed_tools() {
  # All pins now pulled from optional-deps.toml via get_managed_tool (sole source of truth)
  local ohmyzsh_repo
  ohmyzsh_repo=$(get_managed_tool oh-my-zsh repo)
  local ohmyzsh_ref
  ohmyzsh_ref=$(get_managed_tool oh-my-zsh ref)
  local p10k_repo
  p10k_repo=$(get_managed_tool powerlevel10k repo)
  local p10k_ref
  p10k_ref=$(get_managed_tool powerlevel10k ref)
  local k_repo
  k_repo=$(get_managed_tool k repo)
  local k_ref
  k_ref=$(get_managed_tool k ref)
  local marker_repo
  marker_repo=$(get_managed_tool marker repo)
  local marker_ref
  marker_ref=$(get_managed_tool marker ref)
  local todo_repo
  todo_repo=$(get_managed_tool todo-txt repo)
  local todo_ref
  todo_ref=$(get_managed_tool todo-txt ref)
  local autosuggestions_repo
  autosuggestions_repo=$(get_managed_tool zsh-autosuggestions repo)
  local autosuggestions_ref
  autosuggestions_ref=$(get_managed_tool zsh-autosuggestions ref)
  local highlighting_repo
  highlighting_repo=$(get_managed_tool zsh-syntax-highlighting repo)
  local highlighting_ref
  highlighting_ref=$(get_managed_tool zsh-syntax-highlighting ref)
  local history_repo
  history_repo=$(get_managed_tool zsh-history-substring-search repo)
  local history_ref
  history_ref=$(get_managed_tool zsh-history-substring-search ref)
  local fzfunified_repo
  fzfunified_repo=$(get_managed_tool zsh-fzf-unified repo)
  local fzfunified_ref
  fzfunified_ref=$(get_managed_tool zsh-fzf-unified ref)
  local autocomplete_repo
  autocomplete_repo=$(get_managed_tool zsh-autocomplete repo)
  local autocomplete_ref
  autocomplete_ref=$(get_managed_tool zsh-autocomplete ref)
  local forgit_repo
  forgit_repo=$(get_managed_tool forgit repo)
  local forgit_ref
  forgit_ref=$(get_managed_tool forgit ref)
  local youshoulduse_repo
  youshoulduse_repo=$(get_managed_tool you-should-use repo)
  local youshoulduse_ref
  youshoulduse_ref=$(get_managed_tool you-should-use ref)
  local s3cmd_repo
  s3cmd_repo=$(get_managed_tool s3cmd repo)
  local s3cmd_ref
  s3cmd_ref=$(get_managed_tool s3cmd ref)
  local autouv_repo
  autouv_repo=$(get_managed_tool auto-uv-env repo)
  local autouv_ref
  autouv_ref=$(get_managed_tool auto-uv-env ref)

  local bin_dir

  bin_dir="$STATE_HOME/bin"

  if [ "${OOODNAKOV_MINIMAL:-0}" = 1 ]; then
    sync_repo "$ohmyzsh_repo" "$ohmyzsh_ref" "$STATE_HOME/oh-my-zsh" && TOOL_SUMMARY+=("oh-my-zsh: synced") || TOOL_SUMMARY+=("oh-my-zsh: failed")
    return 0
  fi

  sync_repo "$ohmyzsh_repo" "$ohmyzsh_ref" "$STATE_HOME/oh-my-zsh" && TOOL_SUMMARY+=("oh-my-zsh: synced") || TOOL_SUMMARY+=("oh-my-zsh: failed")
  sync_repo "$p10k_repo" "$p10k_ref" "$STATE_HOME/powerlevel10k" && TOOL_SUMMARY+=("powerlevel10k: synced") || TOOL_SUMMARY+=("powerlevel10k: failed")
  sync_repo "$k_repo" "$k_ref" "$STATE_HOME/oh-my-zsh/custom/plugins/k" && TOOL_SUMMARY+=("k: synced") || TOOL_SUMMARY+=("k: failed")
  sync_repo "$marker_repo" "$marker_ref" "$STATE_HOME/marker" && TOOL_SUMMARY+=("marker: synced") || TOOL_SUMMARY+=("marker: failed")
  sync_repo "$todo_repo" "$todo_ref" "$STATE_HOME/todo" && TOOL_SUMMARY+=("todo.txt-cli: synced") || TOOL_SUMMARY+=("todo.txt-cli: failed")
  sync_repo "$autosuggestions_repo" "$autosuggestions_ref" "$STATE_HOME/oh-my-zsh/custom/plugins/zsh-autosuggestions" && TOOL_SUMMARY+=("zsh-autosuggestions: synced") || TOOL_SUMMARY+=("zsh-autosuggestions: failed")
  sync_repo "$highlighting_repo" "$highlighting_ref" "$STATE_HOME/oh-my-zsh/custom/plugins/zsh-syntax-highlighting" && TOOL_SUMMARY+=("zsh-syntax-highlighting: synced") || TOOL_SUMMARY+=("zsh-syntax-highlighting: failed")
  sync_repo "$history_repo" "$history_ref" "$STATE_HOME/oh-my-zsh/custom/plugins/zsh-history-substring-search" && TOOL_SUMMARY+=("zsh-history-substring-search: synced") || TOOL_SUMMARY+=("zsh-history-substring-search: failed")
  sync_repo "$fzfunified_repo" "$fzfunified_ref" "$STATE_HOME/oh-my-zsh/custom/plugins/zsh-fzf-unified" && TOOL_SUMMARY+=("zsh-fzf-unified: synced") || TOOL_SUMMARY+=("zsh-fzf-unified: failed")
  sync_repo "$autocomplete_repo" "$autocomplete_ref" "$STATE_HOME/oh-my-zsh/custom/plugins/zsh-autocomplete" && TOOL_SUMMARY+=("zsh-autocomplete: synced") || TOOL_SUMMARY+=("zsh-autocomplete: failed")
  sync_repo "$forgit_repo" "$forgit_ref" "$STATE_HOME/oh-my-zsh/custom/plugins/forgit" && TOOL_SUMMARY+=("forgit: synced") || TOOL_SUMMARY+=("forgit: failed")
  sync_repo "$youshoulduse_repo" "$youshoulduse_ref" "$STATE_HOME/oh-my-zsh/custom/plugins/you-should-use" && TOOL_SUMMARY+=("you-should-use: synced") || TOOL_SUMMARY+=("you-should-use: failed")
  sync_repo "$s3cmd_repo" "$s3cmd_ref" "$STATE_HOME/oh-my-zsh/custom/plugins/s3cmd" && TOOL_SUMMARY+=("s3cmd: synced") || TOOL_SUMMARY+=("s3cmd: failed")

  run_cmd mkdir -p "$bin_dir"
  run_cmd ln -sfn "$STATE_HOME/todo/todo.sh" "$bin_dir/todo.sh" && TOOL_SUMMARY+=("todo.sh: linked into $bin_dir") || TOOL_SUMMARY+=("todo.sh: link failed")

  if command -v python3 >/dev/null 2>&1 && [ -f "$STATE_HOME/marker/install.py" ]; then
    if python3 "$STATE_HOME/marker/install.py" >/dev/null 2>&1; then
      TOOL_SUMMARY+=("marker: install.py succeeded")
    else
      TOOL_SUMMARY+=("marker: install.py failed")
      if [ "$PACKAGE_MANAGER" = "apt" ] && prompt_yes_no "marker install failed. Install python-is-python3 and retry?"; then
        install_packages "$PACKAGE_MANAGER" python-is-python3
        if python3 "$STATE_HOME/marker/install.py" >/dev/null 2>&1; then
          TOOL_SUMMARY+=("marker: retry succeeded after python-is-python3")
        else
          TOOL_SUMMARY+=("marker: retry failed after python-is-python3")
        fi
      fi
    fi
  else
    TOOL_SUMMARY+=("marker: install.py skipped")
  fi
}

install_auto_uv_env() {
  local source_dir
  source_dir="$STATE_HOME/src/auto-uv-env"
  local legacy_dir
  legacy_dir="$STATE_HOME/auto-uv-env"
  local share_dir
  share_dir="$STATE_HOME/auto-uv-env"
  local bin_dir
  bin_dir="$STATE_HOME/bin"

  if [ -d "$legacy_dir/.git" ] && [ ! -e "$source_dir" ]; then
    run_cmd mkdir -p "$(dirname "$source_dir")"
    if run_cmd mv "$legacy_dir" "$source_dir"; then
      TOOL_SUMMARY+=("auto-uv-env: migrated legacy checkout to $source_dir")
    else
      TOOL_SUMMARY+=("auto-uv-env: failed to migrate legacy checkout")
      record_failure "Migrating auto-uv-env checkout"
      return 1
    fi
  fi

  local autouv_repo

  autouv_repo=$(get_managed_tool auto-uv-env repo)
  local autouv_ref
  autouv_ref=$(get_managed_tool auto-uv-env ref)
  sync_repo "$autouv_repo" "$autouv_ref" "$source_dir" || {
    TOOL_SUMMARY+=("auto-uv-env: failed")
    return 1
  }

  if [ "$DRY_RUN" -eq 1 ]; then
    TOOL_SUMMARY+=("auto-uv-env: dry-run preview")
    return 0
  fi

  if [ ! -f "$source_dir/auto-uv-env" ] || [ ! -d "$source_dir/share/auto-uv-env" ]; then
    TOOL_SUMMARY+=("auto-uv-env: install payload missing from source checkout")
    record_failure "Installing auto-uv-env payload"
    return 1
  fi

  run_cmd mkdir -p "$bin_dir"
  run_cmd mkdir -p "$share_dir"
  if [ "$DRY_RUN" -eq 1 ]; then
    ui_line hint "[dry-run] install auto-uv-env share files into $(ui_path "$share_dir" hint)"
  elif ! find "$source_dir/share/auto-uv-env" -maxdepth 1 -type f -exec install -m 0644 {} "$share_dir/" \;; then
    TOOL_SUMMARY+=("auto-uv-env: failed to install share files")
    record_failure "Installing auto-uv-env share files"
    return 1
  fi

  run_cmd ln -sfn "$source_dir/auto-uv-env" "$bin_dir/auto-uv-env" || {
    TOOL_SUMMARY+=("auto-uv-env: failed to link executable")
    record_failure "Linking auto-uv-env executable"
    return 1
  }

  run_cmd chmod u=rwx,go=rx "$source_dir/auto-uv-env" || true
  TOOL_SUMMARY+=("auto-uv-env: installed to $share_dir and linked into $bin_dir")
}

resolve_private_overlay_root() {
  local resolved
  resolved="$(run_python "$REPO_ROOT/scripts/lib/private_overlay.py" --repo-root "$REPO_ROOT" 2>/dev/null || true)"
  printf '%s\n' "${resolved%$'\r'}"
}

normalize_managed_ssh_config() {
  local private_root
  private_root="$(resolve_private_overlay_root)"
  local -a candidates=(
    "$HOME_DIR/.ssh/config"
    "$HOME_DIR/.config/ooodnakov/ssh/config"
    "$HOME_DIR/.ssh/config.local"
  )
  if [ -n "$private_root" ]; then
    candidates+=("$private_root/ssh/config")
  fi

  local path
  for path in "${candidates[@]}"; do
    # OpenSSH refuses a group/world-writable config ("Bad owner or permissions"),
    # which also takes git-over-ssh down. A checkout made under umask 002 leaves
    # tracked configs at 0664, so normalize them before any pull or ssh.
    [ -e "$path" ] || continue
    run_cmd chmod 600 "$path" || {
      record_failure "Normalizing managed SSH config permissions"
      return 1
    }
  done
}

update_repo() {
  normalize_managed_ssh_config
  run_with_spinner "Pulling latest repository changes" git -C "$REPO_ROOT" pull --ff-only

  local private_root
  private_root="$(resolve_private_overlay_root)"
  if [ -n "$private_root" ] && [ -d "$private_root/.git" ] &&
    git -C "$private_root" rev-parse --abbrev-ref --symbolic-full-name '@{u}' >/dev/null 2>&1; then
    OOODNAKOV_RECORD_SPINNER_FAILURES=0 run_with_spinner \
      "Pulling private overlay changes" \
      git -C "$private_root" pull --ff-only ||
      ui_line warn "Private overlay pull failed; continuing with local copy"
  fi
}
