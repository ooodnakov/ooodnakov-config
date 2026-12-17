"""`oooconf secrets login` and `unlock` behavior with the native Python Bitwarden client."""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("render_secrets_login_test", ROOT / "scripts/generate/render_secrets.py")
assert _spec is not None
assert _spec.loader is not None
secrets = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = secrets
_spec.loader.exec_module(secrets)

import bitwarden_cli as bw_cli  # noqa: E402

SUCCESS = 0


class _Tty:
    encoding = "utf-8"

    def __init__(self, stream=None):
        self._stream = stream

    def isatty(self):
        return True

    def write(self, data):
        return self._stream.write(data) if self._stream else len(data)

    def flush(self):
        if self._stream:
            self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _args(**overrides) -> argparse.Namespace:
    values = {
        "server": "https://vault.example",
        "method": "apikey",
        "client_id": "user.cid",
        "client_secret": "csec",
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OOODNAKOV_KEYRING", "off")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("BW_SESSION", raising=False)
    monkeypatch.delenv("BW_PASSWORD", raising=False)
    monkeypatch.delenv("BW_CLIENTID", raising=False)
    monkeypatch.delenv("BW_CLIENTSECRET", raising=False)


def _interactive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(secrets.sys, "stdin", _Tty())
    monkeypatch.setattr(secrets.sys, "stdout", _Tty(secrets.sys.stdout))


def test_apikey_login_prompts_for_unlock_and_persists_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path)
    _interactive(monkeypatch)
    calls: list[tuple[str, object]] = []
    unlocked = {"value": False}

    monkeypatch.setattr(bw_cli, "config_server", lambda url: calls.append(("config", url)) or 0)
    monkeypatch.setattr(
        bw_cli,
        "login_apikey",
        lambda env, server=None: calls.append(("login_apikey", (env["BW_CLIENTID"], server))) or 0,
    )

    def fake_unlock_raw(password=None, *, persist=False, env=None):
        del env
        calls.append(("unlock", (password, persist)))
        unlocked["value"] = True
        return "b64-sym-key"

    monkeypatch.setattr(bw_cli, "unlock_raw", fake_unlock_raw)
    monkeypatch.setattr(
        bw_cli,
        "status",
        lambda env=None: {"status": "unlocked" if unlocked["value"] else "locked", "storage": "file"},
    )

    prompts: list[str] = []

    def fake_getpass(prompt=""):
        prompts.append(prompt)
        return "master-password"

    monkeypatch.setattr(secrets.getpass, "getpass", fake_getpass)

    assert secrets.login_command(_args()) == SUCCESS
    assert prompts == ["Bitwarden master password (unlock vault): "]
    assert ("login_apikey", ("user.cid", "https://vault.example")) in calls
    assert ("unlock", ("master-password", True)) in calls


def test_password_login_unlocks_in_one_step_without_second_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path)
    _interactive(monkeypatch)
    seen_server: list[str | None] = []
    monkeypatch.setattr(bw_cli, "config_server", lambda url: 0)
    monkeypatch.setattr(bw_cli, "login_password", lambda server=None: seen_server.append(server) or 0)
    monkeypatch.setattr(bw_cli, "status", lambda env=None: {"status": "unlocked", "storage": "keyring"})
    monkeypatch.setattr(
        secrets.getpass,
        "getpass",
        lambda prompt="": pytest.fail("password login already unlocks; must not prompt twice"),
    )

    assert secrets.login_command(_args(method="password", client_id=None, client_secret=None)) == SUCCESS
    assert seen_server == ["https://vault.example"]


def test_login_failure_does_not_prompt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path)
    _interactive(monkeypatch)
    monkeypatch.setattr(bw_cli, "config_server", lambda url: 0)

    def fail_login(env, server=None):
        del env, server
        raise bw_cli.BitwardenError("HTTP 400: Invalid API key")

    monkeypatch.setattr(bw_cli, "login_apikey", fail_login)
    monkeypatch.setattr(
        secrets.getpass,
        "getpass",
        lambda prompt="": pytest.fail("must not prompt after a failed login"),
    )

    assert secrets.login_command(_args()) == 1


def test_cancelled_unlock_keeps_login_successful(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path)
    _interactive(monkeypatch)
    monkeypatch.setattr(bw_cli, "config_server", lambda url: 0)
    monkeypatch.setattr(bw_cli, "login_apikey", lambda env, server=None: 0)
    monkeypatch.setattr(bw_cli, "status", lambda env=None: {"status": "locked", "storage": "file"})

    def cancel(prompt=""):
        del prompt
        raise KeyboardInterrupt

    monkeypatch.setattr(secrets.getpass, "getpass", cancel)

    assert secrets.login_command(_args()) == SUCCESS


def test_wrong_password_keeps_login_successful_without_unlock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path)
    _interactive(monkeypatch)
    monkeypatch.setattr(bw_cli, "config_server", lambda url: 0)
    monkeypatch.setattr(bw_cli, "login_apikey", lambda env, server=None: 0)
    monkeypatch.setattr(bw_cli, "status", lambda env=None: {"status": "locked", "storage": "file"})

    def bad_unlock(password=None, *, persist=False, env=None):
        del password, persist, env
        raise bw_cli.BitwardenError("wrong password")

    monkeypatch.setattr(bw_cli, "unlock_raw", bad_unlock)
    monkeypatch.setattr(secrets.getpass, "getpass", lambda prompt="": "wrong-password")

    assert secrets.login_command(_args()) == SUCCESS


def test_non_interactive_login_does_not_prompt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path)

    class _NotTty(_Tty):
        def isatty(self):
            return False

    monkeypatch.setattr(secrets.sys, "stdin", _Tty())
    monkeypatch.setattr(secrets.sys, "stdout", _NotTty())
    monkeypatch.setattr(bw_cli, "config_server", lambda url: 0)
    monkeypatch.setattr(bw_cli, "login_apikey", lambda env, server=None: 0)
    monkeypatch.setattr(bw_cli, "status", lambda env=None: {"status": "locked", "storage": "file"})
    monkeypatch.setattr(
        secrets.getpass,
        "getpass",
        lambda prompt="": pytest.fail("must not prompt without a tty"),
    )

    assert secrets.login_command(_args()) == SUCCESS


def test_powershell_assignment_prevents_injection_and_roundtrips(tmp_path: Path) -> None:
    unsafe_payloads = [
        "line1\n'@\n$env:PWNED = 'yes'\n$x = @'\nline2",
        "line1\r'@; $env:PWNED = 'yes'",
        "left\u2018; $env:PWNED = 'yes'; \u2018right",
        "left\u2019; $env:PWNED = 'yes'; \u2019right",
        "left\u201a; $env:PWNED = 'yes'; \u201aright",
        "left\u201b; $env:PWNED = 'yes'; \u201bright",
    ]
    for payload in unsafe_payloads:
        rendered = secrets.powershell_assignment("TEST_SECRET", payload)
        assert "[System.Convert]::FromBase64String(" in rendered
        assert "$env:PWNED" not in rendered
        assert "@'" not in rendered

    normal_payload = "plain'quote"
    assert secrets.powershell_assignment("TEST_SECRET", normal_payload) == "$env:TEST_SECRET = 'plain''quote'"

    pwsh = shutil.which("pwsh")
    if pwsh is not None:
        for idx, payload in enumerate([*unsafe_payloads, normal_payload]):
            rendered = secrets.powershell_assignment("TEST_SECRET", payload)
            verify_script = tmp_path / f"verify_{idx}.ps1"
            out_file = tmp_path / f"out_{idx}.txt"
            verify_script.write_text(
                "Remove-Item Env:PWNED -ErrorAction SilentlyContinue\n"
                f"{rendered}\n"
                "if (Test-Path Env:PWNED) { exit 42 }\n"
                "[System.IO.File]::WriteAllText($args[0], $env:TEST_SECRET, [System.Text.UTF8Encoding]::new($false))\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(verify_script), str(out_file)],
                capture_output=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
            assert out_file.read_bytes().decode("utf-8") == payload


def test_unlock_pwsh_uses_safe_powershell_assignment(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    token = "tok\u2019; $env:PWNED = 'yes'"
    monkeypatch.setattr(bw_cli, "unlock_raw", lambda password=None, *, persist=False, env=None: token)

    rc = secrets.unlock_command(
        argparse.Namespace(password=None, shell="pwsh", raw=False, explicit_shell=True, explicit_raw=False)
    )
    assert rc == SUCCESS
    out = capsys.readouterr().out.strip()
    assert out == secrets.powershell_assignment("BW_SESSION", token)
    assert "$env:PWNED" not in out


def test_write_session_and_write_file_atomic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path)

    session_path = bw_cli.write_session("session-1")
    assert session_path == tmp_path / ".config/ooodnakov/local/bw-session"
    assert session_path.read_text(encoding="utf-8") == "session-1\n"
    assert list(session_path.parent.iterdir()) == [session_path]
    if os.name != "nt":
        assert (session_path.stat().st_mode & 0o777) == 0o600
        assert (session_path.parent.stat().st_mode & 0o777) == 0o700

    with monkeypatch.context() as mp:

        def fail_replace(src, dst):
            del src, dst
            raise OSError("simulated replace failure")

        mp.setattr(secrets.os, "replace", fail_replace)
        with pytest.raises(OSError, match="simulated replace failure"):
            bw_cli.write_session("session-2")

    assert session_path.read_text(encoding="utf-8") == "session-1\n"
    assert list(session_path.parent.iterdir()) == [session_path]

    env_file = tmp_path / "local/env.zsh"
    assert secrets.write_file(env_file, "export A=1\n", force=False) == "created"
    assert list(env_file.parent.iterdir()) == [env_file]
    assert secrets.write_file(env_file, "export A=2\n", force=False) == "updated"
    assert list(env_file.parent.iterdir()) == [env_file]
    if os.name != "nt":
        assert (env_file.stat().st_mode & 0o777) == 0o600

    with monkeypatch.context() as mp:
        mp.setattr(secrets.os, "replace", lambda src, dst: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            secrets.write_file(env_file, "export A=3\n", force=False)

    assert "export A=2\n" in env_file.read_text(encoding="utf-8")
    assert list(env_file.parent.iterdir()) == [env_file]


def test_cli_secret_args_warn_and_preserve_behavior(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    _isolate(monkeypatch, tmp_path)
    unlock_calls: list[tuple[str | None, bool]] = []
    login_calls: list[dict[str, str]] = []

    monkeypatch.setattr(
        bw_cli,
        "unlock_raw",
        lambda password=None, *, persist=False, env=None: (
            unlock_calls.append((password, persist)) or "cli-unlock-token"
        ),
    )
    monkeypatch.setattr(bw_cli, "status", lambda env=None: {"status": "unlocked", "storage": "file"})

    rc_unlock = secrets.unlock_command(
        argparse.Namespace(password="cli-pw", shell="sh", raw=False, explicit_shell=False, explicit_raw=False)
    )
    assert rc_unlock == SUCCESS
    unlock_out = capsys.readouterr().out
    assert "BW_PASSWORD" in unlock_out
    assert "command line" in unlock_out.lower()
    assert unlock_calls == [("cli-pw", True)]

    class _NotTty(_Tty):
        def isatty(self):
            return False

    monkeypatch.setattr(secrets.sys, "stdout", _NotTty(secrets.sys.stdout))
    monkeypatch.setattr(bw_cli, "config_server", lambda url: 0)
    monkeypatch.setattr(bw_cli, "login_apikey", lambda env, server=None: login_calls.append(dict(env)) or 0)
    monkeypatch.setattr(bw_cli, "status", lambda env=None: {"status": "locked", "storage": "file"})

    rc_login = secrets.login_command(_args(method="apikey", client_id="cli-id", client_secret="cli-secret"))
    assert rc_login == SUCCESS
    login_out = capsys.readouterr().out
    assert "--client-secret" in login_out
    assert "BW_CLIENTSECRET" in login_out
    assert login_calls[-1]["BW_CLIENTID"] == "cli-id"
    assert login_calls[-1]["BW_CLIENTSECRET"] == "cli-secret"
