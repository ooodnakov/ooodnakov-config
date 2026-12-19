"""Local skills (`installer = "local"`) are linked into each agent's skills dir by `agents skills sync`."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts" / "cli"))

import agents_tool


def _symlinks_work(path: Path) -> bool:
    try:
        (path / "link").symlink_to(path, target_is_directory=True)
        return True
    except OSError:
        return False


def test_local_skill_links_each_agent_and_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not _symlinks_work(tmp_path):
        pytest.skip("this platform cannot create symlinks without extra privileges")

    repo = tmp_path / "repo"
    source = repo / "agents" / "skills" / "demo"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("---\nname: demo\n---\n", encoding="utf-8")

    dirs = {name: (name, str(tmp_path / f"home-{name}" / "skills")) for name in ("omp", "claude", "codex")}
    monkeypatch.setattr(agents_tool, "LOCAL_SKILL_DIRS", dirs)
    monkeypatch.setattr(agents_tool.shutil, "which", lambda name: f"/{name}" if name in dirs else None)

    spec = {"name": "demo", "installer": "local", "source": "agents/skills/demo", "agents": ["omp", "codex"]}
    assert agents_tool.sync_local_skills(repo, [spec], check_only=False, dry_run=False) == (2, 0, 0)

    for agent in ("omp", "codex"):
        link = tmp_path / f"home-{agent}" / "skills" / "demo"
        assert link.is_symlink()
        assert link.resolve() == source.resolve()
    assert not (tmp_path / "home-claude" / "skills" / "demo").exists()

    # Running again finds the links up to date and changes nothing.
    assert agents_tool.sync_local_skills(repo, [spec], check_only=False, dry_run=False) == (2, 0, 0)


def test_check_mode_only_plans_and_missing_source_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not _symlinks_work(tmp_path):
        pytest.skip("this platform cannot create symlinks without extra privileges")

    repo = tmp_path / "repo"
    source = repo / "skills" / "demo"
    source.mkdir(parents=True)
    dirs = {"codex": ("codex", str(tmp_path / "home-codex" / "skills"))}
    monkeypatch.setattr(agents_tool, "LOCAL_SKILL_DIRS", dirs)
    monkeypatch.setattr(agents_tool.shutil, "which", lambda name: "/codex" if name in dirs else None)

    good = {"name": "demo", "installer": "local", "source": "skills/demo", "agents": ["codex"]}
    assert agents_tool.sync_local_skills(repo, [good], check_only=True, dry_run=False) == (1, 0, 0)
    assert not (tmp_path / "home-codex" / "skills" / "demo").exists()

    missing = {"name": "gone", "installer": "local", "source": "skills/gone", "agents": ["codex"]}
    assert agents_tool.sync_local_skills(repo, [missing], check_only=False, dry_run=False) == (0, 0, 1)


def test_local_skill_dirs_includes_antigravity() -> None:
    assert agents_tool.LOCAL_SKILL_DIRS["antigravity"] == ("agy", "~/.gemini/config/skills")


def test_private_overlay_merges_skills_hubs_gateways_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    common_dir = repo / "home" / ".config" / "ooodnakov" / "agents"
    common_dir.mkdir(parents=True)
    (common_dir / "common-data.json").write_text(
        """{
  "mcp_servers": {
    "context7": {"type": "http", "url": "https://mcp.context7.com/mcp"},
    "emusks": {"type": "stdio", "command": "emusks-mcp-run", "args": []}
  },
  "skill_specs": [
    {"name": "herdr-tasks", "installer": "local", "source": "home/skills/herdr-tasks", "agents": ["omp", "codex"]}
  ],
  "skills": ["herdr-tasks"]
}""",
        encoding="utf-8",
    )

    private = tmp_path / "ooodnakov-config-private"
    (private / "agents").mkdir(parents=True)
    (private / "agents" / "data.json").write_text(
        """{
  "mcp_servers": {
    "engram": {"type": "stdio", "command": "engram", "args": ["mcp"], "agents": ["codex", "omp"]},
    "emusks": {"enabled": false}
  },
  "skill_specs": [
    {"name": "mipped-deals", "installer": "local", "source": "{PRIVATE_ROOT}/agents/skills/mipped-deals", "agents": ["antigravity", "codex", "omp"]}
  ],
  "skill_hubs": [
    {"source_dir": "{PRIVATE_ROOT}/agents/skills", "agents": ["antigravity", "codex", "omp"]}
  ],
  "mcp_gateways": [
    {"name": "local-gw", "dir": "~/mcp/gateway"}
  ]
}""",
        encoding="utf-8",
    )

    monkeypatch.setenv("OOOCONF_PRIVATE_DIR", str(private))
    monkeypatch.setattr(agents_tool.Path, "home", lambda: tmp_path / "no-home")
    config = {"common_data_file": "home/.config/ooodnakov/agents/common-data.json"}
    merged = agents_tool.load_common_data(repo, config, include_local=True)

    assert "engram" in merged["mcp_servers"]
    assert merged["mcp_servers"]["emusks"]["enabled"] is False
    assert {s["name"] for s in merged["skill_specs"]} == {"herdr-tasks", "mipped-deals"}
    assert len(merged["skill_hubs"]) == 1
    assert merged["mcp_gateways"][0]["name"] == "local-gw"


def test_skill_hubs_discovery_override_and_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not _symlinks_work(tmp_path):
        pytest.skip("this platform cannot create symlinks without extra privileges")

    repo = tmp_path / "repo"
    repo.mkdir()
    private = tmp_path / "private"
    for name in ("alpha", "beta", "only-agy"):
        skill_dir = private / "agents" / "skills" / name
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")

    monkeypatch.setenv("OOOCONF_PRIVATE_DIR", str(private))

    dirs = {
        "antigravity": ("agy", str(tmp_path / "home-agy" / "skills")),
        "codex": ("codex", str(tmp_path / "home-codex" / "skills")),
        "omp": ("omp", str(tmp_path / "home-omp" / "skills")),
    }
    monkeypatch.setattr(agents_tool, "LOCAL_SKILL_DIRS", dirs)
    monkeypatch.setattr(
        agents_tool.shutil, "which", lambda name: f"/{name}" if name in {"agy", "codex", "omp"} else None
    )

    explicit = [
        {
            "name": "only-agy",
            "installer": "local",
            "source": "{PRIVATE_ROOT}/agents/skills/only-agy",
            "agents": ["antigravity"],
        }
    ]
    hubs = [
        {
            "source_dir": "{PRIVATE_ROOT}/agents/skills",
            "agents": ["antigravity", "codex", "omp"],
            "exclude": ["beta"],
        }
    ]

    discovered = agents_tool.discover_hub_skill_specs(repo, hubs, explicit, private_root=private)
    assert [s["name"] for s in discovered] == ["alpha"]

    all_specs = explicit + discovered
    # Plant a broken symlink and a shadowing copy in codex skills dir.
    codex_dir = tmp_path / "home-codex" / "skills"
    codex_dir.mkdir(parents=True)
    (codex_dir / "broken-demo").symlink_to(tmp_path / "does-not-exist", target_is_directory=True)
    (codex_dir / "alpha").mkdir()
    (codex_dir / "alpha" / "SKILL.md").write_text("copy", encoding="utf-8")

    common_data = {"skill_specs": explicit, "skill_hubs": hubs}
    findings = agents_tool.audit_skills(repo, common_data)
    assert any("broken-demo" in item for item in findings["broken"])
    assert any("codex/alpha" in item for item in findings["shadowing"])

    fixed = agents_tool.audit_skills(repo, common_data, fix_broken=True)
    assert any("broken-demo" in item for item in fixed["fixed_broken"])
    assert not (codex_dir / "broken-demo").is_symlink()

    # Replace shadowing copy with sync and verify links.
    (codex_dir / "alpha" / "SKILL.md").unlink()
    (codex_dir / "alpha").rmdir()
    attempted, skipped, failed = agents_tool.sync_local_skills(repo, all_specs, check_only=False, dry_run=False)
    assert (attempted, skipped, failed) == (4, 0, 0)
    assert (tmp_path / "home-agy" / "skills" / "only-agy").is_symlink()
    assert not (tmp_path / "home-codex" / "skills" / "only-agy").exists()
    assert (tmp_path / "home-omp" / "skills" / "alpha").is_symlink()


def test_mcp_agent_filtering_and_gateway_owned_skip(tmp_path: Path) -> None:
    gw_dir = tmp_path / "gw"
    gw_dir.mkdir()
    (gw_dir / "servers.json").write_text(
        '{"servers": [{"name": "emusks", "port": 9315, "enabled": true}, {"name": "disabled-gw", "enabled": false}]}',
        encoding="utf-8",
    )

    common_data = {
        "mcp_servers": {
            "emusks": {"type": "stdio", "command": "emusks-mcp-run", "args": []},
            "engram": {"type": "stdio", "command": "engram", "args": ["mcp"], "agents": ["codex", "omp"]},
            "blender": {"type": "stdio", "command": "uvx", "args": ["mcp-for-blender"], "agents": ["antigravity"]},
        },
        "mcp_gateways": [{"name": "gw", "dir": str(gw_dir)}],
    }

    owned = agents_tool.load_gateway_owned_servers(common_data, tmp_path)
    assert owned == {"emusks"}

    codex_cfg = tmp_path / "codex.toml"
    codex_cfg.write_text("", encoding="utf-8")
    agy_cfg = tmp_path / "mcp_config.json"
    agy_cfg.write_text('{"mcpServers": {}}', encoding="utf-8")

    codex_target = agents_tool.AgentConfigTarget(
        name="OpenAI Codex CLI", format="toml", default_paths=[str(codex_cfg)], agents=("codex",)
    )
    agy_target = agents_tool.AgentConfigTarget(
        name="Antigravity",
        format="json",
        default_paths=[str(agy_cfg)],
        mcp_paths=[str(agy_cfg)],
        agents=("antigravity", "agy"),
    )

    count, _changed = agents_tool.sync_global_configs(
        tmp_path, [codex_target, agy_target], common_data, "", check_only=False
    )
    assert count == 2
    codex_text = codex_cfg.read_text(encoding="utf-8")
    assert "[mcp_servers.engram]" in codex_text
    assert "emusks" not in codex_text
    assert "blender" not in codex_text

    agy_text = agy_cfg.read_text(encoding="utf-8")
    assert '"blender"' in agy_text
    assert '"engram"' not in agy_text
    assert '"emusks"' not in agy_text

    # Doctor checks respect per-agent filtering too.
    missing_codex, _ = agents_tool.check_common_entries(codex_text, common_data, "toml", target=codex_target)
    assert "blender" not in missing_codex
    assert "engram" not in missing_codex
    missing_agy, _ = agents_tool.check_common_entries(agy_text, common_data, "json", target=agy_target)
    assert "engram" not in missing_agy
    assert "blender" not in missing_agy
