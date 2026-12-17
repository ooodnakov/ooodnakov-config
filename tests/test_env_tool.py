from __future__ import annotations

import os
import shutil
import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "scripts/cli/env_tool.py"
SPEC = spec_from_file_location("env_tool", TOOL)
assert SPEC is not None
assert SPEC.loader is not None
env_tool = module_from_spec(SPEC)
SPEC.loader.exec_module(env_tool)

import bitwarden_cli as bw_cli  # noqa: E402


def run_env(config_home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(config_home)
    return subprocess.run(
        [sys.executable, str(TOOL), *args],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )


def test_env_writes_and_updates_both_local_override_files(tmp_path: Path) -> None:
    first = run_env(tmp_path, "SUPER_TOKEN", "a value's $HOME")
    assert first.returncode == 0, first.stderr

    zsh = tmp_path / "ooodnakov/local/env.zsh"
    ps1 = tmp_path / "ooodnakov/local/env.ps1"
    assert "export SUPER_TOKEN='a value'\"'\"'s $HOME'" in zsh.read_text(encoding="utf-8")
    assert "$env:SUPER_TOKEN = 'a value''s $HOME'" in ps1.read_text(encoding="utf-8")

    second = run_env(tmp_path, "SUPER_TOKEN", "replacement")
    assert second.returncode == 0, second.stderr
    assert zsh.read_text(encoding="utf-8").count("export SUPER_TOKEN=") == 1
    assert "export SUPER_TOKEN=replacement" in zsh.read_text(encoding="utf-8")
    assert ps1.read_text(encoding="utf-8").count("$env:SUPER_TOKEN = ") == 1


def test_env_preserves_content_outside_managed_block(tmp_path: Path) -> None:
    target = tmp_path / "ooodnakov/local/env.zsh"
    target.parent.mkdir(parents=True)
    target.write_text(f"generated\n{START}\nexport OLD=yes\n{END}\ntail\n", encoding="utf-8")

    result = run_env(tmp_path, "NEW", "yes")
    assert result.returncode == 0, result.stderr
    assert target.read_text(encoding="utf-8").startswith("generated\n")
    assert target.read_text(encoding="utf-8").endswith("tail\n")


def test_env_help_alias_and_invalid_key(tmp_path: Path) -> None:
    help_result = run_env(tmp_path, "help")
    assert help_result.returncode == 0
    assert "oooconf env" in help_result.stdout
    invalid = run_env(tmp_path, "BAD-NAME", "value")
    assert invalid.returncode == 1
    assert "invalid environment variable name" in invalid.stderr


def test_env_rejects_multiline_values_before_writing(tmp_path: Path) -> None:
    result = run_env(tmp_path, "CERT", "first\nsecond")

    assert result.returncode == 1
    assert "multiline environment variable values are not supported" in result.stderr
    assert not (tmp_path / "ooodnakov/local/env.zsh").exists()
    assert not (tmp_path / "ooodnakov/local/env.ps1").exists()


def test_empty_xdg_config_home_uses_home_config(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["XDG_CONFIG_HOME"] = ""
    result = subprocess.run(
        [sys.executable, str(TOOL), "EMPTY_XDG", "value"],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".config/ooodnakov/local/env.zsh").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Bash entrypoint is Unix-only")
def test_global_dry_run_rejects_env_without_writing(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(tmp_path)
    result = subprocess.run(
        [str(REPO_ROOT / "scripts/setup/ooodnakov.sh"), "--dry-run", "env", "KEY", "value"],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )

    assert result.returncode == 1
    assert "--dry-run is not supported for env" in result.stderr
    assert not (tmp_path / "ooodnakov/local/env.zsh").exists()


def test_powershell_dispatch_rejects_global_dry_run_for_env() -> None:
    dispatch = (REPO_ROOT / "scripts/setup/ooodnakov.ps1").read_text(encoding="utf-8")
    env_branch = dispatch.split('    "env" {', 1)[1].split("    }", 1)[0]

    assert 'Assert-NoDryRun -CommandName "env"' in env_branch


def test_windows_write_does_not_call_fchmod(tmp_path: Path) -> None:
    with patch.object(env_tool.os, "name", "nt"), patch.object(env_tool.os, "fchmod", create=True) as fchmod:
        env_tool.write_override(tmp_path / "env.zsh", "KEY", "export KEY=value")

    fchmod.assert_not_called()


def test_bitwarden_upload_updates_existing_natively(tmp_path: Path) -> None:
    calls: list[tuple[str, object]] = []

    def fake_list_items(*, env=None, search=None):
        calls.append(("list_items", search))
        return [{"id": "existing", "name": "oooconf env: TOKEN", "folderId": "folder-1"}]

    def fake_save_item(item_id, item, *, env=None):
        calls.append(("save_item", (item_id, item)))
        return {"id": item_id or "created-1", "name": item["name"]}

    with (
        patch.object(env_tool.Path, "home", return_value=tmp_path),
        patch.object(bw_cli, "list_items", side_effect=fake_list_items),
        patch.object(bw_cli, "save_item", side_effect=fake_save_item),
    ):
        assert env_tool.upload_to_bitwarden("TOKEN", "plaintext") == "existing"

    assert calls[0] == ("list_items", "oooconf env: TOKEN")
    saved_id, saved_item = calls[1][1]
    assert saved_id == "existing"
    assert saved_item["notes"] == "plaintext"
    assert saved_item["folderId"] == "folder-1"


def test_env_curly_quotes_use_safe_powershell_assignment(tmp_path: Path) -> None:
    payload = "before\u2019; $env:PWNED = 'yes'; \u2018after"
    result = run_env(tmp_path, "CURLY_TOKEN", payload)
    assert result.returncode == 0, result.stderr

    ps1 = tmp_path / "ooodnakov/local/env.ps1"
    ps1_text = ps1.read_text(encoding="utf-8")
    assert "$env:CURLY_TOKEN = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String(" in ps1_text
    assert "$env:PWNED" not in ps1_text

    for quote in ("\u2018", "\u2019", "\u201a", "\u201b"):
        line = env_tool.powershell_assignment("TEST_CURLY", f"v{quote}; $env:PWNED = 'yes'")
        assert "[System.Convert]::FromBase64String(" in line
        assert "$env:PWNED" not in line

    pwsh = shutil.which("pwsh")
    if pwsh is not None:
        verify_script = tmp_path / "verify.ps1"
        out_file = tmp_path / "out.txt"
        verify_script.write_text(
            "Remove-Item Env:PWNED -ErrorAction SilentlyContinue\n"
            f"{ps1_text}\n"
            "if (Test-Path Env:PWNED) { exit 42 }\n"
            "[System.IO.File]::WriteAllText($args[0], $env:CURLY_TOKEN, [System.Text.UTF8Encoding]::new($false))\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(verify_script), str(out_file)],
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
        assert out_file.read_bytes().decode("utf-8") == payload

    updated = run_env(tmp_path, "CURLY_TOKEN", "plain")
    assert updated.returncode == 0, updated.stderr
    assert ps1.read_text(encoding="utf-8").count("$env:CURLY_TOKEN = ") == 1


START = "# --- LOCAL OVERRIDES START ---"
END = "# --- LOCAL OVERRIDES END ---"
