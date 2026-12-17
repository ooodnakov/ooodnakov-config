"""Tests for private-overlay SSH authorized_keys synchronization."""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from scripts.cli import operation_plan
from scripts.lib import sync_authorized_keys as sak

REPO_ROOT = Path(__file__).resolve().parent.parent


def _fake_pubkey(seed: str, key_type: str = "ssh-ed25519", comment: str = "user@host") -> str:
    payload = base64.b64encode((seed * 8).encode("utf-8")).decode("ascii")
    return f"{key_type} {payload} {comment}".strip()


KEY_ALPHA = _fake_pubkey("alpha-key-material", comment="alice@laptop")
KEY_BETA = _fake_pubkey("beta-key-material", key_type="ssh-rsa", comment="alice@desktop")
KEY_LOCAL = _fake_pubkey("local-cloud-init-key", comment="provider@vps")
KEY_AFTER = _fake_pubkey("trailing-local-key", comment="ci@runner")
KEY_WITH_OPTS = 'from="10.0.0.0/8",command="/usr/bin/env echo hello world" ' + _fake_pubkey(
    "options-key-material", key_type="sk-ssh-ed25519@openssh.com", comment="yubikey"
)


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    repo = tmp_path / "workspace" / "ooodnakov-config"
    repo.mkdir(parents=True)
    private = tmp_path / "workspace" / "ooodnakov-config-private"
    private.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local/share"))
    monkeypatch.delenv("OOOCONF_PRIVATE_DIR", raising=False)
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "ProgramData"))
    return repo, private, home


def test_parse_authorized_keys_file_validates_dedupes_and_supports_options(tmp_path: Path) -> None:
    source = tmp_path / "authorized_keys"
    source.write_text(
        f"\ufeff# Personal keys\r\n\r\n{KEY_ALPHA}\r\n{KEY_WITH_OPTS}\n  {KEY_ALPHA}  \n# comment\n{KEY_BETA}\n",
        encoding="utf-8",
    )

    assert sak.parse_authorized_keys_file(source) == [KEY_ALPHA, KEY_WITH_OPTS, KEY_BETA]


@pytest.mark.parametrize(
    "bad_line",
    [
        "not-a-valid-line",
        "ssh-unknown AAAAAAAAAAAAAAAAAAAAAAAA user@host",
        "ssh-ed25519 not-valid-base64!!! user@host",
        "ssh-ed25519 short user@host",
        'from="unterminated ssh-ed25519 AAAAAAAAAAAAAAAAAAAAAAAA user@host',
    ],
)
def test_parse_authorized_keys_file_rejects_invalid_entries(tmp_path: Path, bad_line: str) -> None:
    source = tmp_path / "authorized_keys"
    source.write_text(f"{KEY_ALPHA}\n{bad_line}\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r":2:"):
        sak.parse_authorized_keys_file(source)


def test_merge_preserves_external_keys_updates_block_and_is_idempotent() -> None:
    # 1. Create fresh content
    created = sak.merge_authorized_keys(None, [KEY_ALPHA])
    assert sak.MANAGED_BLOCK_START in created
    assert sak.MANAGED_BLOCK_END in created
    assert KEY_ALPHA in created
    assert sak.merge_authorized_keys(created, [KEY_ALPHA]) == created

    # 2. Append to existing local keys without touching them
    existing = f"{KEY_LOCAL}\n"
    appended = sak.merge_authorized_keys(existing, [KEY_ALPHA, KEY_BETA])
    assert appended.startswith(f"{KEY_LOCAL}\n\n{sak.MANAGED_BLOCK_START}\n")
    assert KEY_ALPHA in appended
    assert KEY_BETA in appended
    assert sak.merge_authorized_keys(appended, [KEY_ALPHA, KEY_BETA]) == appended

    # 3. Preserve lines both before and after the block when rotating/revoking keys
    with_trailing = f"{appended}\n{KEY_AFTER}\n"
    rotated = sak.merge_authorized_keys(with_trailing, [KEY_BETA])
    assert KEY_LOCAL in rotated
    assert KEY_AFTER in rotated
    assert KEY_BETA in rotated
    assert KEY_ALPHA not in rotated
    assert rotated.index(KEY_LOCAL) < rotated.index(sak.MANAGED_BLOCK_START)
    assert rotated.index(sak.MANAGED_BLOCK_END) < rotated.index(KEY_AFTER)


@pytest.mark.parametrize(
    "broken",
    [
        f"{sak.MANAGED_BLOCK_START}\n{KEY_ALPHA}\n",
        f"{sak.MANAGED_BLOCK_END}\n{sak.MANAGED_BLOCK_START}\n",
        f"{sak.MANAGED_BLOCK_START}\n{sak.MANAGED_BLOCK_START}\n{sak.MANAGED_BLOCK_END}\n",
    ],
)
def test_merge_rejects_malformed_markers(broken: str) -> None:
    with pytest.raises(ValueError, match="malformed"):
        sak.merge_authorized_keys(broken, [KEY_ALPHA])


def test_sync_skips_cleanly_when_private_file_missing_or_comment_only(
    isolated_env: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, private, home = isolated_env

    # No ssh/authorized_keys in private overlay -> silent exit 0
    assert sak.main(["--repo-root", str(repo), "--platform", "linux"]) == 0
    assert capsys.readouterr().out == ""
    assert not (home / ".ssh/authorized_keys").exists()

    # Comment-only file -> warning, exit 0, target untouched
    source = private / "ssh/authorized_keys"
    source.parent.mkdir(parents=True)
    source.write_text("# Add SSH public keys here\n\n", encoding="utf-8")
    assert sak.main(["--repo-root", str(repo), "--platform", "linux"]) == 0
    out = capsys.readouterr().out
    assert "skipped" in out
    assert not (home / ".ssh/authorized_keys").exists()


def test_sync_creates_updates_heals_bom_crlf_and_refuses_symlinks(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    repo, private, home = isolated_env
    source = private / "ssh/authorized_keys"
    source.parent.mkdir(parents=True)
    source.write_text(f"{KEY_ALPHA}\n", encoding="utf-8")

    # Dry-run creates nothing
    _src, keys, dry_results = sak.sync_authorized_keys(repo, platform="linux", home=home, dry_run=True)
    assert keys == [KEY_ALPHA]
    assert len(dry_results) == 1
    assert dry_results[0].status == "dry-run"
    assert dry_results[0].detail == "would create"
    assert not (home / ".ssh/authorized_keys").exists()

    # Real run creates target
    _src, _keys, results = sak.sync_authorized_keys(repo, platform="linux", home=home)
    target = home / ".ssh/authorized_keys"
    assert results[0].status == "created"
    assert target.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # Second run is unchanged
    _src, _keys, second = sak.sync_authorized_keys(repo, platform="linux", home=home)
    assert second[0].status == "unchanged"

    # BOM + CRLF in target is healed to clean UTF-8 LF
    clean_text = target.read_text(encoding="utf-8")
    target.write_bytes(b"\xef\xbb\xbf" + clean_text.replace("\n", "\r\n").encode("utf-8"))
    _src, _keys, healed = sak.sync_authorized_keys(repo, platform="linux", home=home)
    assert healed[0].status == "updated"
    raw_bytes = target.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw_bytes

    # Symlinked authorized_keys is rejected safely
    decoy = home / "decoy_keys"
    decoy.write_text("untouched\n", encoding="utf-8")
    target.unlink()
    target.symlink_to(decoy)
    _src, _keys, sym_results = sak.sync_authorized_keys(repo, platform="linux", home=home)
    assert sym_results[0].status == "error"
    assert "symlink" in sym_results[0].detail
    assert decoy.read_text(encoding="utf-8") == "untouched\n"


def test_windows_targets_include_administrators_authorized_keys_with_elevation_handling(
    isolated_env: tuple[Path, Path, Path],
    tmp_path: Path,
) -> None:
    repo, private, home = isolated_env
    source = private / "ssh/authorized_keys"
    source.parent.mkdir(parents=True)
    source.write_text(f"{KEY_ALPHA}\n{KEY_BETA}\n", encoding="utf-8")

    programdata = tmp_path / "ProgramData"

    # Without ProgramData\ssh, only user target is resolved
    assert [t.kind for t in sak.resolve_targets(platform="windows", home=home, programdata=programdata)] == ["user"]

    # With ProgramData\ssh, both user and windows-admin targets are resolved
    admin_ssh_dir = programdata / "ssh"
    admin_ssh_dir.mkdir(parents=True)
    admin_target = admin_ssh_dir / "administrators_authorized_keys"
    admin_target.write_text(f"{KEY_LOCAL}\n", encoding="utf-8")

    targets = sak.resolve_targets(platform="windows", home=home, programdata=programdata)
    assert [(t.kind, t.path) for t in targets] == [
        ("user", home / ".ssh/authorized_keys"),
        ("windows-admin", admin_target),
    ]

    # Non-elevated: user file syncs, admin file skips cleanly without failing
    _src, _keys, non_admin_results = sak.sync_authorized_keys(
        repo,
        platform="windows",
        home=home,
        programdata=programdata,
        admin_check=lambda: False,
    )
    assert [r.status for r in non_admin_results] == ["created", "skipped-elevation"]
    assert KEY_ALPHA in (home / ".ssh/authorized_keys").read_text(encoding="utf-8")
    assert admin_target.read_text(encoding="utf-8") == f"{KEY_LOCAL}\n"

    # Elevated: admin file syncs, preserves external keys, and locks down ACL via acl_setter
    acl_calls: list[Path] = []

    def fake_acl(path: Path) -> None:
        assert path.exists()
        acl_calls.append(path)

    _src, _keys, admin_results = sak.sync_authorized_keys(
        repo,
        platform="windows",
        home=home,
        programdata=programdata,
        admin_check=lambda: True,
        acl_setter=fake_acl,
    )
    assert [r.status for r in admin_results] == ["unchanged", "updated"]
    admin_text = admin_target.read_text(encoding="utf-8")
    assert KEY_LOCAL in admin_text
    assert KEY_ALPHA in admin_text
    assert KEY_BETA in admin_text
    # ACL was applied to the temp file inside ProgramData\ssh prior to atomic replace
    assert len(acl_calls) == 1
    assert acl_calls[0].parent == admin_ssh_dir
    assert acl_calls[0].name.startswith(".administrators_authorized_keys.")

    # Subsequent elevated run is unchanged and still verifies/re-applies ACL directly on target
    acl_calls.clear()
    _src, _keys, second_admin = sak.sync_authorized_keys(
        repo,
        platform="windows",
        home=home,
        programdata=programdata,
        admin_check=lambda: True,
        acl_setter=fake_acl,
    )
    assert [r.status for r in second_admin] == ["unchanged", "unchanged"]
    assert acl_calls == [admin_target]


def test_apply_windows_admin_acl_uses_locale_independent_sids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "administrators_authorized_keys"
    target.write_text("", encoding="utf-8")
    captured: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="processed", stderr="")

    monkeypatch.setattr(sak.subprocess, "run", fake_run)
    monkeypatch.setattr(sak.shutil, "which", lambda _name: "icacls.exe")

    sak.apply_windows_admin_acl(target)
    assert captured == [
        [
            "icacls.exe",
            str(target),
            "/inheritance:r",
            "/grant:r",
            "*S-1-5-18:F",
            "/grant:r",
            "*S-1-5-32-544:F",
        ]
    ]


def test_cli_json_output_and_operation_plan_integration(
    isolated_env: tuple[Path, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, private, _home = isolated_env
    source = private / "ssh/authorized_keys"
    source.parent.mkdir(parents=True)
    source.write_text(f"{KEY_ALPHA}\n", encoding="utf-8")

    # CLI JSON output
    rc = sak.main(["--repo-root", str(repo), "--platform", "linux", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["key_count"] == 1
    assert payload["targets"][0]["status"] == "created"

    # Operation plan includes authorized_keys operations when private source exists
    programdata = tmp_path / "ProgramData"
    (programdata / "ssh").mkdir(parents=True)
    monkeypatch.setenv("OOOCONF_PRIVATE_DIR", str(private))
    monkeypatch.setenv("PROGRAMDATA", str(programdata))

    linux_plan = operation_plan.build_plan(REPO_ROOT, platform="linux", scope="install")
    linux_operations = linux_plan["operations"]
    assert isinstance(linux_operations, list)
    linux_ids = [op["id"] for op in linux_operations]
    assert "render:ssh-authorized-keys" in linux_ids
    assert "render:ssh-admin-authorized-keys" not in linux_ids

    win_plan = operation_plan.build_plan(REPO_ROOT, platform="windows", scope="install")
    win_operations = win_plan["operations"]
    assert isinstance(win_operations, list)
    win_ops = {op["id"]: op for op in win_operations}
    assert "render:ssh-authorized-keys" in win_ops
    assert win_ops["render:ssh-authorized-keys"]["requires_elevation"] is False
    assert "render:ssh-admin-authorized-keys" in win_ops
    assert win_ops["render:ssh-admin-authorized-keys"]["requires_elevation"] is True
    assert win_ops["render:ssh-admin-authorized-keys"]["target"] == str(
        programdata / "ssh" / "administrators_authorized_keys"
    )


def test_setup_scripts_wire_authorized_keys_sync() -> None:
    unix_setup = (REPO_ROOT / "scripts/setup/setup.sh").read_text(encoding="utf-8")
    unix_links = (REPO_ROOT / "scripts/setup/lib/setup-links.sh").read_text(encoding="utf-8")
    ps_dispatch = (REPO_ROOT / "scripts/setup/lib/setup-dispatch.ps1").read_text(encoding="utf-8")
    ps_links = (REPO_ROOT / "scripts/setup/lib/setup-links.ps1").read_text(encoding="utf-8")

    assert "sync_ssh_authorized_keys" in unix_setup
    assert "sync_authorized_keys.py" in unix_links
    assert "Sync-SshAuthorizedKeys" in ps_dispatch
    assert "sync_authorized_keys.py" in ps_links
