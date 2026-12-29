"""Tests for `specself setup` client setup generator and safety invariants."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tomllib

import pytest

from server import cli, setup as setup_mod

REPO = Path(__file__).resolve().parents[1]


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "server", *map(str, args)],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=20,
    )


def goal_md(title: str, marker: str) -> str:
    return (
        "---\n"
        f"title: {title}\n"
        "status: active\n"
        "horizon: 6-12mo\n"
        "serves: []\n"
        "created: 2026-10-10\n"
        "target_date: 2026-12-31\n"
        "last_reviewed: 2026-10-10\n"
        "ended_on:\n"
        "---\n"
        f"# {title}\n"
        f"{marker}\n"
        "## Success criteria (falsifiable)\n"
        "- [ ] Synthetic check\n"
    )


def make_two_goal_corpus(root: Path) -> Path:
    corpus = root / "my-notes"
    goals = corpus / "goals"
    goals.mkdir(parents=True)
    (goals / "goal-alpha.md").write_text(
        goal_md("Goal Alpha", "ALPHA_PRIVATE_NOTE_BODY"), encoding="utf-8"
    )
    (goals / "goal-beta.md").write_text(
        goal_md("Goal Beta", "BETA_UNSELECTED_PRIVATE_BODY"), encoding="utf-8"
    )
    sensitive = corpus / ".sensitive"
    sensitive.mkdir()
    (sensitive / "secret.md").write_text("TOP_SECRET_SENSITIVE", encoding="utf-8")
    return corpus


def test_setup_dry_run_default_writes_nothing_and_generates_valid_codex_toml(tmp_path):
    corpus = make_two_goal_corpus(tmp_path)
    policy_path = corpus / "specself-policy.json"

    proc = run_cli(
        "setup", "--corpus", corpus, "--select", "goal-alpha.md", "--client", "codex"
    )
    assert proc.returncode == 0, proc.stderr
    assert not policy_path.exists()
    assert "# Dry run" in proc.stdout
    assert "[mcp_servers.specself]" in proc.stdout
    assert "~/.codex/config.toml" in proc.stdout
    assert "codex mcp add specself -- uvx --from specself-local specself mcp" in proc.stdout

    # Extract TOML snippet via --json and parse with stdlib tomllib.
    json_proc = run_cli(
        "setup", "--corpus", corpus, "--select", "goal-alpha.md", "--client", "codex", "--json"
    )
    assert json_proc.returncode == 0, json_proc.stderr
    payload = json.loads(json_proc.stdout)
    assert payload["dry_run"] is True
    assert payload["policy_written"] is False
    assert payload["selected_count"] == 1
    assert payload["policy"] == {
        "version": 1,
        "layout": "auto",
        "allow": ["goals/goal-alpha.md"],
    }
    parsed_toml = tomllib.loads(payload["config_snippet"])
    server_cfg = parsed_toml["mcp_servers"]["specself"]
    assert server_cfg["command"] == "uvx"
    assert server_cfg["args"][:4] == ["--from", "specself-local", "specself", "mcp"]
    assert "--policy-file" in server_cfg["args"]

    # Zero private note contents or unselected filenames anywhere.
    combined = proc.stdout + proc.stderr + json_proc.stdout + json_proc.stderr
    for forbidden in (
        "goal-beta",
        "BETA_UNSELECTED_PRIVATE_BODY",
        "ALPHA_PRIVATE_NOTE_BODY",
        "TOP_SECRET_SENSITIVE",
        ".sensitive",
    ):
        assert forbidden not in combined


def test_setup_write_creates_policy_and_refuses_overwrite_without_force(tmp_path):
    corpus = make_two_goal_corpus(tmp_path)
    policy_path = corpus / "specself-policy.json"

    first = run_cli(
        "setup", "--corpus", corpus, "--select", "goal-alpha.md", "--client", "codex", "--write"
    )
    assert first.returncode == 0, first.stderr
    assert policy_path.is_file()
    assert json.loads(policy_path.read_text(encoding="utf-8")) == {
        "version": 1,
        "layout": "auto",
        "allow": ["goals/goal-alpha.md"],
    }

    # Second --write without --force must refuse and keep existing file unchanged.
    second = run_cli(
        "setup", "--corpus", corpus, "--select", "goals/goal-beta.md", "--client", "codex", "--write"
    )
    assert second.returncode == 1
    assert "overwrite" in second.stderr.lower() and "--force" in second.stderr
    assert json.loads(policy_path.read_text(encoding="utf-8"))["allow"] == ["goals/goal-alpha.md"]

    # With --force, overwrite succeeds cleanly.
    third = run_cli(
        "setup", "--corpus", corpus, "--select", "goals/goal-alpha.md", "--select", "goals/goal-beta.md",
        "--client", "codex", "--write", "--force",
    )
    assert third.returncode == 0, third.stderr
    assert json.loads(policy_path.read_text(encoding="utf-8"))["allow"] == [
        "goals/goal-alpha.md",
        "goals/goal-beta.md",
    ]


def test_setup_claude_code_and_cursor_clients_and_launchers(tmp_path):
    corpus = make_two_goal_corpus(tmp_path)
    policy_path = tmp_path / "custom-policy.json"

    # Claude Code with default uvx launcher.
    cc = run_cli(
        "setup", "--corpus", corpus, "--select", "goals/goal-alpha.md",
        "--policy-file", policy_path, "--client", "claude-code", "--write", "--json",
    )
    assert cc.returncode == 0, cc.stderr
    cc_data = json.loads(cc.stdout)
    assert cc_data["policy_written"] is True
    assert cc_data["cli_command"].startswith(
        "claude mcp add --transport stdio specself -- uvx --from specself-local specself mcp "
    )
    cc_json = json.loads(cc_data["config_snippet"])
    assert cc_json["mcpServers"]["specself"]["command"] == "uvx"
    assert cc_json["mcpServers"]["specself"]["args"][-2:] == ["--policy-file", policy_path.as_posix()]

    # Cursor reusing existing --policy-file without --select, using installed specself launcher.
    cursor = run_cli(
        "setup", str(corpus), "--policy-file", policy_path,
        "--client", "cursor", "--launcher", "specself", "--json",
    )
    assert cursor.returncode == 0, cursor.stderr
    cur_data = json.loads(cursor.stdout)
    assert cur_data["policy_written"] is False
    assert cur_data["config_target"] == ".cursor/mcp.json"
    cur_json = json.loads(cur_data["config_snippet"])
    assert cur_json["mcpServers"]["specself"]["command"] == "specself"
    assert cur_json["mcpServers"]["specself"]["args"] == [
        "mcp", corpus.as_posix(), "--policy-file", policy_path.as_posix(),
    ]

    # Explicit --specself-bin overrides launcher.
    explicit_bin = run_cli(
        "setup", "--corpus", corpus, "--policy-file", policy_path,
        "--client", "generic", "--specself-bin", "/opt/specself/bin/specself", "--json",
    )
    assert explicit_bin.returncode == 0, explicit_bin.stderr
    bin_data = json.loads(explicit_bin.stdout)
    assert bin_data["command"] == "/opt/specself/bin/specself"


def test_setup_glob_selection_and_write_config_file_with_overwrite_guard(tmp_path):
    corpus = make_two_goal_corpus(tmp_path)
    cfg_out = tmp_path / ".cursor" / "mcp.json"

    proc = run_cli(
        "setup", "--corpus", corpus, "--select", "goals/goal-*.md",
        "--client", "cursor", "--write", "--config-file", cfg_out,
    )
    assert proc.returncode == 0, proc.stderr
    assert (corpus / "specself-policy.json").is_file()
    assert cfg_out.is_file()
    written_policy = json.loads((corpus / "specself-policy.json").read_text(encoding="utf-8"))
    assert written_policy["allow"] == ["goals/goal-alpha.md", "goals/goal-beta.md"]
    written_cfg = json.loads(cfg_out.read_text(encoding="utf-8"))
    assert "specself" in written_cfg["mcpServers"]

    # Overwriting config_file without --force fails closed.
    refused = run_cli(
        "setup", "--corpus", corpus, "--policy-file", corpus / "specself-policy.json",
        "--client", "cursor", "--write", "--config-file", cfg_out,
    )
    assert refused.returncode == 1
    assert "overwrite" in refused.stderr.lower()


def test_setup_never_reads_markdown_note_contents_and_uses_no_network(tmp_path, monkeypatch):
    corpus = make_two_goal_corpus(tmp_path)
    # Write invalid UTF-8 bytes into both notes to prove setup never opens/reads them.
    (corpus / "goals" / "goal-alpha.md").write_bytes(b"\xff\xfe\x00BINARY_PRIVATE_NOTE")
    (corpus / "goals" / "goal-beta.md").write_bytes(b"\xff\xfe\x00UNSELECTED_BINARY")

    def forbidden_socket(*args, **kwargs):
        raise AssertionError("Network must not be used during setup")

    monkeypatch.setattr(socket, "socket", forbidden_socket)
    result = setup_mod.run_setup(
        corpus=str(corpus),
        select=["goal-alpha.md"],
        client="codex",
        write=False,
    )
    assert result["policy"]["allow"] == ["goals/goal-alpha.md"]
    rendered = setup_mod.format_setup_output(result)
    assert "BINARY_PRIVATE_NOTE" not in rendered
    assert "goal-beta" not in rendered


def test_setup_rejects_ambiguous_bare_filename_missing_selection_and_journal_without_window(tmp_path):
    corpus = make_two_goal_corpus(tmp_path)
    (corpus / "projects").mkdir()
    (corpus / "projects" / "goal-alpha.md").write_text("duplicate basename", encoding="utf-8")
    (corpus / "journal").mkdir()
    (corpus / "journal" / "2026-10-10.md").write_text("---\ndate: 2026-10-10\ntier: daily\n---\n", encoding="utf-8")

    # Ambiguous bare filename fails without leaking folder names of other files.
    ambig = run_cli("setup", "--corpus", corpus, "--select", "goal-alpha.md", "--client", "codex")
    assert ambig.returncode == 1
    assert "multiple" in ambig.stderr.lower()
    assert "goal-beta" not in ambig.stderr

    # Missing selection fails closed.
    empty = run_cli("setup", "--corpus", corpus, "--client", "codex")
    assert empty.returncode == 1
    assert "--select" in empty.stderr

    # Missing corpus fails as usage error (no ambient default).
    no_corpus = run_cli("setup", "--select", "vision.md")
    assert no_corpus.returncode == 2

    # Journal selection without --journal-days or --journal-since fails closed.
    no_window = run_cli("setup", "--corpus", corpus, "--select", "journal/2026-10-10.md", "--client", "codex")
    assert no_window.returncode == 1
    assert "--journal-days" in no_window.stderr

    # Journal selection with --journal-days succeeds.
    with_window = run_cli(
        "setup", "--corpus", corpus, "--select", "journal/2026-10-10.md",
        "--journal-days", "14", "--client", "policy",
    )
    assert with_window.returncode == 0, with_window.stderr
    assert json.loads(with_window.stdout) == {
        "version": 1,
        "layout": "auto",
        "allow": ["journal/2026-10-10.md"],
        "journal_days": 14,
    }


def test_setup_refuses_sensitive_paths_and_links(tmp_path):
    corpus = make_two_goal_corpus(tmp_path)
    sens_policy = corpus / ".sensitive" / "policy.json"
    res = run_cli(
        "setup", "--corpus", corpus, "--select", "goal-alpha.md",
        "--policy-file", sens_policy, "--write",
    )
    assert res.returncode == 1
    assert not res.stdout
    combined = (res.stdout + res.stderr).lower()
    assert "restricted directory" in combined
    assert ".sensitive" not in combined
    assert "policy.json" not in combined
    assert not sens_policy.exists()

    # Refuses writing through symlink/junction.
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "linked-dir"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        res_link = run_cli(
            "setup", "--corpus", corpus, "--select", "goal-alpha.md",
            "--policy-file", link / "policy.json", "--write",
        )
        assert res_link.returncode == 1
        assert not res_link.stdout
        assert not (outside / "policy.json").exists()
    finally:
        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()


def test_setup_refuses_existing_sensitive_policy_without_select_and_redacts_output(tmp_path, monkeypatch):
    corpus = make_two_goal_corpus(tmp_path)
    existing_sensitive = corpus / ".sensitive" / "existing-policy.json"
    existing_sensitive.write_text(
        json.dumps({"version": 1, "layout": "auto", "allow": ["goals/goal-alpha.md"]}),
        encoding="utf-8",
    )

    # Real CLI probe: no --select, existing policy inside .sensitive/, --client generic --json.
    proc = run_cli(
        "setup", "--corpus", corpus, "--policy-file", existing_sensitive,
        "--client", "generic", "--json",
    )
    assert proc.returncode == 1
    assert not proc.stdout
    combined = proc.stdout + proc.stderr
    assert "restricted directory" in combined.lower()
    assert ".sensitive" not in combined.lower()
    assert "existing-policy.json" not in combined.lower()

    # Prove validation fails BEFORE load_policy_file is ever called.
    def forbidden_load(*args, **kwargs):
        raise AssertionError("load_policy_file must not be called for restricted policy path")

    monkeypatch.setattr(setup_mod, "load_policy_file", forbidden_load)
    with pytest.raises(setup_mod.SetupError) as exc_info:
        setup_mod.run_setup(
            corpus=str(corpus),
            policy_file=str(existing_sensitive),
            client="generic",
        )
    msg = str(exc_info.value).lower()
    assert "restricted directory" in msg
    assert ".sensitive" not in msg
    assert "existing-policy.json" not in msg


def test_setup_refuses_linked_existing_policy_into_sensitive_without_select(tmp_path):
    corpus = make_two_goal_corpus(tmp_path)
    sens_dir = corpus / ".sensitive"
    existing_sensitive = sens_dir / "existing-policy.json"
    existing_sensitive.write_text(
        json.dumps({"version": 1, "layout": "auto", "allow": ["goals/goal-alpha.md"]}),
        encoding="utf-8",
    )

    link = tmp_path / "aliased-dir"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(sens_dir), str(link))
    else:
        link.symlink_to(sens_dir, target_is_directory=True)
    try:
        proc = run_cli(
            "setup", "--corpus", corpus, "--policy-file", link / "existing-policy.json",
            "--client", "generic", "--json",
        )
        assert proc.returncode == 1
        assert not proc.stdout
        combined = (proc.stdout + proc.stderr).lower()
        assert ".sensitive" not in combined
        assert "existing-policy.json" not in combined
        assert "aliased-dir" not in combined
    finally:
        if os.name == "nt":
            os.rmdir(link)
        else:
            link.unlink()


def test_setup_end_to_end_with_doctor_and_mcp_two_file_isolation(tmp_path):
    """One-command setup -> doctor -> stdio MCP with zero Starter checkout."""
    corpus = make_two_goal_corpus(tmp_path)
    policy_path = corpus / "specself-policy.json"

    setup_res = run_cli(
        "setup", "--corpus", corpus, "--select", "goal-alpha.md", "--client", "codex", "--write"
    )
    assert setup_res.returncode == 0, setup_res.stderr
    assert policy_path.is_file()

    doc_res = run_cli("doctor", corpus, "--policy-file", policy_path)
    assert doc_res.returncode == 0, doc_res.stderr
    doc_json = json.loads(doc_res.stdout)
    assert doc_json["valid"] is True
    assert doc_json["files_checked"] == 1
    assert doc_json["snapshot_file_count"] == 1
    assert "restart" in doc_json["restart_hint"].lower()
    assert "goal-beta" not in doc_res.stdout + doc_res.stderr

    wire = "\n".join(json.dumps(m) for m in [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "setup-e2e", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_goals", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_goal", "arguments": {"id": "goal-alpha"}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_goal", "arguments": {"id": "goal-beta"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "get_snapshot_status", "arguments": {}}},
    ]) + "\n"
    mcp_res = subprocess.run(
        [sys.executable, "-m", "server", "mcp", str(corpus), "--policy-file", str(policy_path)],
        cwd=REPO,
        input=wire.encode("utf-8"),
        capture_output=True,
        timeout=20,
    )
    assert mcp_res.returncode == 0 and not mcp_res.stderr
    combined = mcp_res.stdout + mcp_res.stderr
    assert b"goal-beta" not in combined
    assert b"BETA_UNSELECTED_PRIVATE_BODY" not in combined
    replies = [json.loads(line) for line in mcp_res.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4, 5]
    assert [g["id"] for g in replies[1]["result"]["structuredContent"]["goals"]] == ["goal-alpha"]
    assert "ALPHA_PRIVATE_NOTE_BODY" in replies[2]["result"]["structuredContent"]["markdown"]
    assert replies[3]["result"]["structuredContent"] == {"available": False}
    status = replies[4]["result"]["structuredContent"]
    assert set(status.keys()) == {"snapshot_loaded_at", "snapshot_file_count", "restart_hint"}
    assert status["snapshot_file_count"] == 1
    status_text = json.dumps(status).lower()
    assert "goal-alpha" not in status_text and "goal-beta" not in status_text and ".md" not in status_text
