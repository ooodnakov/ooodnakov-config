"""Static smoke checks for managed terminal/editor config and completions."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SUBPROCESS_TIMEOUT_SECONDS = int(os.environ.get("OOOCONF_TEST_TIMEOUT", "60"))


@pytest.mark.parametrize(
    "path",
    [
        Path("home/.config/nvim/lazy-lock.json"),
        Path("home/.config/nvim/lazyvim.json"),
    ],
)
def test_managed_neovim_json_is_valid(path: Path) -> None:
    """Validate tracked Neovim JSON files without launching Neovim."""
    json.loads((REPO_ROOT / path).read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "path",
    [
        Path("home/.config/nvim/init.lua"),
        Path("home/.config/nvim/lua/config/lazy.lua"),
        Path("home/.config/wezterm/wezterm.lua"),
        Path("home/.config/wezterm/config/init.lua"),
        Path("home/.config/ghostty/config"),
        Path("home/.config/ghostty/themes/Noctalia"),
    ],
)
def test_managed_terminal_entrypoints_exist(path: Path) -> None:
    """Catch accidental removal of core managed Neovim/WezTerm/Ghostty entrypoints."""
    assert (REPO_ROOT / path).is_file()


def _parse_ghostty_entries(path: Path) -> list[tuple[str, str]]:
    """Parse Ghostty's `key = value` syntax, rejecting malformed managed lines."""
    entries: list[tuple[str, str]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        assert "=" in line, f"{path}:{lineno}: expected key = value, got {line!r}"
        key, value = line.split("=", 1)
        entries.append((key.strip(), value.strip()))
    return entries


def test_managed_ghostty_config_and_theme_are_consistent() -> None:
    """Ghostty has no tracked runtime validator, so check references statically."""
    ghostty_dir = REPO_ROOT / "home/.config/ghostty"
    config = _parse_ghostty_entries(ghostty_dir / "config")

    settings = dict(config)
    assert settings["theme"] == "Noctalia"
    assert (ghostty_dir / "themes" / settings["theme"]).is_file()
    assert settings["config-file"].startswith("?"), "local override include must be optional"

    for trigger, action in (value.split("=", 1) for key, value in config if key == "keybind"):
        assert trigger.strip(), "keybind trigger missing"
        assert action.strip(), f"keybind {trigger!r} has no action"

    for _key, shader in (entry for entry in config if entry[0] == "custom-shader"):
        shader_path = ghostty_dir / shader.lstrip("?")
        assert shader_path.is_file(), f"custom-shader not found: {shader_path}"
        assert "void mainImage" in shader_path.read_text(encoding="utf-8")

    theme = _parse_ghostty_entries(ghostty_dir / "themes" / "Noctalia")
    assert not any(key in {"theme", "config-file"} for key, _ in theme)
    palette = {int(value.split("=", 1)[0]): value.split("=", 1)[1] for key, value in theme if key == "palette"}
    assert set(range(16)) <= set(palette)
    for index, color in palette.items():
        assert re.fullmatch(r"#[0-9a-fA-F]{6}", color), f"palette {index} is not a hex color: {color}"


def test_setup_entrypoint_module_references_exist() -> None:
    """Keep sourced/dot-sourced setup modules in sync with their thin entrypoints."""
    referenced: set[Path] = set()
    for entrypoint in ["scripts/setup/setup.sh", "scripts/setup/ooodnakov.sh"]:
        content = (REPO_ROOT / entrypoint).read_text(encoding="utf-8")
        referenced.update(Path(match) for match in re.findall(r'source "\$REPO_ROOT/([^"]+)"', content))

    for entrypoint in ["scripts/setup/setup.ps1", "scripts/setup/ooodnakov.ps1"]:
        content = (REPO_ROOT / entrypoint).read_text(encoding="utf-8")
        referenced.update(
            Path(match)
            for match in re.findall(r'Join-Path \$RepoRoot "([^"]+)"', content)
            if match.startswith("scripts/setup/lib/")
        )

    assert referenced, "No setup modules were referenced by entrypoints"
    missing = [path for path in sorted(referenced) if not (REPO_ROOT / path).is_file()]
    assert not missing, f"Missing sourced setup modules: {missing}"


def test_unix_help_smoke() -> None:
    """Verify the Unix CLI help surface renders key commands cleanly."""
    if sys.platform == "win32" or not shutil.which("bash"):
        pytest.skip("bash is not available")

    result = subprocess.run(
        ["bash", "scripts/setup/ooodnakov.sh", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        env={"OOODNAKOV_REPO_ROOT": str(REPO_ROOT)},
    )
    assert result.returncode == 0, result.stderr
    assert "oooconf install" in result.stdout
    assert "oooconf deps" in result.stdout


@pytest.mark.parametrize("command", ["deps", "secrets", "agents"])
def test_unix_command_help_smoke(command: str) -> None:
    """Verify command-specific help examples render for major command groups."""
    if sys.platform == "win32" or not shutil.which("bash"):
        pytest.skip("bash is not available")

    result = subprocess.run(
        ["bash", "scripts/setup/ooodnakov.sh", "help", command],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        env={"OOODNAKOV_REPO_ROOT": str(REPO_ROOT)},
    )
    assert result.returncode == 0, result.stderr
    assert "Examples:" in result.stdout


def test_powershell_completion_file_loads() -> None:
    """Dot-source the managed PowerShell completion file to catch parse/load errors."""
    if not shutil.which("pwsh"):
        pytest.skip("pwsh is not available")

    completion_path = REPO_ROOT / "home/.config/ooodnakov/completions/oooconf-completions.ps1"
    result = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-Command",
            f". '{completion_path.as_posix()}'; 'loaded'",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, result.stderr
    assert "loaded" in result.stdout


def test_powershell_profile_parses_cleanly_in_ps51_and_pwsh() -> None:
    """Keep the shared PowerShell profile and env script ASCII-safe and clean in both PS 5.1 and pwsh."""
    ps_files = [
        REPO_ROOT / "home/.config/powershell/Microsoft.PowerShell_profile.ps1",
        REPO_ROOT / "home/.config/ooodnakov/env/common.ps1",
        REPO_ROOT / "home/.config/ooodnakov/bin/ssh-forward.ps1",
    ]
    for path in ps_files:
        non_ascii = [b for b in path.read_bytes() if b >= 0x80]
        assert not non_ascii, (
            f"{path.relative_to(REPO_ROOT)} must stay pure ASCII (no raw UTF-8 without BOM) "
            "so Windows PowerShell 5.1 does not misparse multibyte bytes as smart quotes."
        )

    shells = [shell for shell in ("powershell.exe", "pwsh") if shutil.which(shell)]
    if not shells:
        pytest.skip("neither powershell.exe nor pwsh is available")

    for shell in shells:
        for path in ps_files:
            parse_cmd = (
                f"$t=$null;$e=$null;"
                f"[void][System.Management.Automation.Language.Parser]::ParseFile('{path.as_posix()}',[ref]$t,[ref]$e);"
                f"if($e.Count -gt 0){{$e|ForEach-Object{{Write-Error $_.Message}};exit 1}};'ok'"
            )
            result = subprocess.run(
                [shell, "-NoProfile", "-Command", parse_cmd],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=SUBPROCESS_TIMEOUT_SECONDS,
            )
            assert result.returncode == 0, f"{shell} parse failed for {path.name}:\n{result.stderr}"
            assert "ok" in result.stdout

        if shell == "powershell.exe" or (sys.platform == "win32" and shell == "pwsh"):
            load_cmd = (
                f"$Error.Clear(); "
                f". '{ps_files[0].as_posix()}'; "
                f". '{ps_files[1].as_posix()}'; "
                f"$bad = @($Error | Where-Object {{ $_.InvocationInfo.ScriptName -like '*common.ps1' }}); "
                f"if ($bad.Count -gt 0) {{ $bad | ForEach-Object {{ Write-Error $_.Exception.Message }}; exit 1 }}; "
                f'"loaded:$([Console]::OutputEncoding.CodePage)"'
            )
            loaded = subprocess.run(
                [shell, "-NoProfile", "-Command", load_cmd],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=SUBPROCESS_TIMEOUT_SECONDS,
            )
            assert loaded.returncode == 0, f"{shell} load failed:\n{loaded.stderr}"
            assert loaded.stderr.strip() == "", f"{shell} profile emitted stderr:\n{loaded.stderr}"
            assert "loaded:65001" in loaded.stdout, f"{shell} did not switch output encoding to UTF-8:\n{loaded.stdout}"


def test_managed_zshrc_tolerates_missing_oh_my_zsh(tmp_path: Path) -> None:
    """A failed/partial bootstrap should not leave new shells with source errors."""
    if sys.platform == "win32" or not shutil.which("zsh"):
        pytest.skip("zsh is not available")

    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "ZDOTDIR": str(REPO_ROOT / "home/.config/zsh"),
            "XDG_DATA_HOME": str(tmp_path / "share"),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "OOOCONF_ZSH_PROMPT": "p10k",
        }
    )
    result = subprocess.run(
        ["zsh", "-dfc", "source home/.config/zsh/.zshrc"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, result.stderr
    assert "no such file or directory" not in result.stderr
    assert "oh-my-zsh is missing" in result.stderr


def test_powershell_font_dry_run_does_not_mutate(tmp_path: Path) -> None:
    """Previewing font installation must not copy files or write the registry."""
    if not shutil.which("pwsh"):
        pytest.skip("pwsh is not available")

    script = tmp_path / "font-dry-run.ps1"
    script.write_text(
        r"""param([string]$RepoRoot, [string]$FontHome)
$ErrorActionPreference = 'Stop'
$DryRun = $true
$env:LOCALAPPDATA = $FontHome
function Invoke-Action { param($Description, $Action) return $true }
function Write-UiLine { param($Role, $Message) Write-Output $Message }
function Add-ToolSummary { param($Message) }
. (Join-Path $RepoRoot 'scripts/setup/lib/setup-links.ps1')
function Copy-Item { throw 'dry-run attempted to copy a font' }
function New-Item { throw 'dry-run attempted to create a file or registry key' }
function New-ItemProperty { throw 'dry-run attempted to register a font' }
function Send-FontChangeBroadcast { throw 'dry-run attempted to notify applications' }
Install-MesloFontsIfMissing
""",
        encoding="utf-8",
    )
    font_home = tmp_path / "font-home"
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-File", str(script), str(REPO_ROOT), str(font_home)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[dry-run]" in result.stdout
    assert not font_home.exists()


def test_unix_agents_dry_run_is_forwarded_to_subcommands() -> None:
    """The dispatcher hoists --dry-run for agents; it must reach the Python subcommand."""
    if sys.platform == "win32" or not shutil.which("bash"):
        pytest.skip("bash is not available")

    env = os.environ.copy()
    env["OOODNAKOV_REPO_ROOT"] = str(REPO_ROOT)
    result = subprocess.run(
        ["bash", "scripts/setup/ooodnakov.sh", "-n", "agents", "detect"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "is not supported for agents" not in result.stdout + result.stderr
    assert "dry-run" in result.stdout.lower()


def test_powershell_agents_dry_run_is_forwarded_to_subcommands() -> None:
    """Mirror of the Bash check: PowerShell must forward --dry-run to agents subcommands."""
    if not shutil.which("pwsh"):
        pytest.skip("pwsh is not available")

    env = os.environ.copy()
    env["OOODNAKOV_REPO_ROOT"] = str(REPO_ROOT)
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-File", "scripts/setup/ooodnakov.ps1", "-n", "agents", "detect"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "is not supported for agents" not in result.stdout + result.stderr
    assert "dry-run" in result.stdout.lower()
