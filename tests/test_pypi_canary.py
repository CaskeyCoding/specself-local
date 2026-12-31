"""Unit tests for scripts/pypi_canary.py (pure helpers, zero network required)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


def canary_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "pypi_canary.py"
    assert path.is_file(), "scripts/pypi_canary.py must exist"
    spec = importlib.util.spec_from_file_location("pypi_canary", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_pypi_payload(version: str = "0.3.1") -> dict:
    return {"info": {"name": "specself-local", "version": version}}


def make_registry_payload(
    *,
    version: str = "0.3.1",
    pkg_version: str | None = None,
    status: str = "active",
    is_latest: bool = True,
    server_name: str = "ai.specself/specself-local",
) -> dict:
    return {
        "servers": [
            {
                "server": {
                    "name": server_name,
                    "version": version,
                    "packages": [
                        {
                            "registryType": "pypi",
                            "identifier": "specself-local",
                            "version": pkg_version if pkg_version is not None else version,
                            "transport": {"type": "stdio"},
                        }
                    ],
                },
                "_meta": {
                    "io.modelcontextprotocol.registry/official": {
                        "status": status,
                        "isLatest": is_latest,
                    }
                },
            }
        ],
        "metadata": {"count": 1},
    }


def make_mcp_stdout(
    mod,
    *,
    server_version: str = "0.3.1",
    listed_goal_ids: list[str] | None = None,
    alpha_markdown: str | None = None,
    beta_structured: dict | None = None,
    coherence_goals: int = 1,
    missing_tool: str | None = None,
) -> str:
    tools = [
        {"name": name}
        for name in sorted(mod.EXPECTED_CORE_TOOLS)
        if name != missing_tool
    ]
    alpha_md = alpha_markdown if alpha_markdown is not None else mod.GOAL_ALPHA_MD
    beta_sc = beta_structured if beta_structured is not None else {"available": False}
    goal_ids = listed_goal_ids if listed_goal_ids is not None else [mod.ALPHA_ID]

    replies = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "protocolVersion": mod.MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": mod.PACKAGE_NAME, "version": server_version},
                "instructions": "Follow the SpecSelf one rule: the human decides and authors.",
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {"tools": tools},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "result": {
                "content": [{"type": "text", "text": json.dumps({"goals": [{"id": gid} for gid in goal_ids]})}],
                "structuredContent": {"content_origin": "user-data", "goals": [{"id": gid} for gid in goal_ids]},
                "isError": False,
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "result": {
                "content": [{"type": "text", "text": json.dumps({"id": mod.ALPHA_ID, "markdown": alpha_md})}],
                "structuredContent": {"id": mod.ALPHA_ID, "markdown": alpha_md},
                "isError": False,
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "result": {
                "content": [{"type": "text", "text": json.dumps(beta_sc)}],
                "structuredContent": beta_sc,
                "isError": False,
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "result": {
                "content": [{"type": "text", "text": json.dumps({"advisory_only": True})}],
                "structuredContent": {
                    "advisory_only": True,
                    "counts": {"goals": coherence_goals},
                },
                "isError": False,
            },
        },
    ]
    return "\n".join(json.dumps(reply) for reply in replies) + "\n"


def test_version_parity_passes_for_matching_active_latest():
    mod = canary_module()
    result = mod.verify_version_parity(
        make_pypi_payload("0.3.1"),
        make_registry_payload(version="0.3.1", status="active", is_latest=True),
    )
    assert result == {
        "pypi_version": "0.3.1",
        "registry_version": "0.3.1",
        "registry_status": "active",
        "version_parity": True,
    }


def test_version_parity_picks_latest_among_multiple_registry_versions():
    mod = canary_module()
    old_entry = make_registry_payload(version="0.3.0", status="active", is_latest=False)["servers"][0]
    new_entry = make_registry_payload(version="0.3.1", status="active", is_latest=True)["servers"][0]
    result = mod.verify_version_parity(
        make_pypi_payload("0.3.1"),
        {"servers": [old_entry, new_entry], "metadata": {"count": 2}},
    )
    assert result["pypi_version"] == "0.3.1"
    assert result["registry_version"] == "0.3.1"
    assert result["version_parity"] is True


@pytest.mark.parametrize(
    "pypi_ver,reg_kwargs,expected_match",
    [
        ("0.3.2", {"version": "0.3.1"}, "does not match"),
        ("0.3.1", {"version": "0.3.1", "status": "deprecated"}, "status == 'active'"),
        ("0.3.1", {"version": "0.3.1", "is_latest": False}, "Expected exactly 1 Official MCP Registry isLatest"),
        ("0.3.1", {"version": "0.3.1", "pkg_version": "0.3.0"}, "Registry package version"),
        ("0.3.1", {"version": "0.3.1", "server_name": "ai.other/wrong"}, "server name mismatch"),
    ],
)
def test_version_parity_rejects_mismatches_and_inactive_entries(pypi_ver, reg_kwargs, expected_match):
    mod = canary_module()
    with pytest.raises(mod.CanaryError, match=expected_match):
        mod.verify_version_parity(
            make_pypi_payload(pypi_ver),
            make_registry_payload(**reg_kwargs),
        )


def test_version_parity_rejects_duplicate_is_latest():
    mod = canary_module()
    entry = make_registry_payload(version="0.3.1")["servers"][0]
    with pytest.raises(mod.CanaryError, match="Expected exactly 1"):
        mod.verify_version_parity(
            make_pypi_payload("0.3.1"),
            {"servers": [entry, entry]},
        )


def test_doctor_verification_passes_and_rejects_leaks():
    mod = canary_module()
    good_stdout = json.dumps({
        "scope": "selected-files",
        "valid": True,
        "files_checked": 1,
        "errors": [],
        "warnings": ["goals/goal-alpha.md: empty serves:"],
    })
    report = mod.verify_doctor_output(0, good_stdout, "Installed 1 package in 12ms\n")
    assert report["valid"] is True
    assert report["files_checked"] == 1

    with pytest.raises(mod.CanaryError, match="exit code 1"):
        mod.verify_doctor_output(1, good_stdout, "error")

    with pytest.raises(mod.CanaryError, match="beta markers leaked"):
        mod.verify_doctor_output(0, good_stdout, f"debug: {mod.BETA_SENTINEL}")

    with pytest.raises(mod.CanaryError, match="beta markers leaked"):
        mod.verify_doctor_output(0, good_stdout.replace("goal-alpha", "goal-beta"), "")


def test_mcp_session_verification_passes_for_clean_isolation():
    mod = canary_module()
    stdout = make_mcp_stdout(mod, server_version="0.3.1")
    summary = mod.verify_mcp_session(0, stdout, "", expected_version="0.3.1")
    assert summary == {
        "mcp_server_version": "0.3.1",
        "mcp_tool_count": len(mod.EXPECTED_CORE_TOOLS),
        "selected_goal_visible": True,
        "unselected_goal_blocked": True,
    }


def test_mcp_session_verification_rejects_beta_leak_or_visibility_failure():
    mod = canary_module()

    # Beta sentinel leaked on stderr
    with pytest.raises(mod.CanaryError, match="beta markers leaked"):
        mod.verify_mcp_session(0, make_mcp_stdout(mod), f"stderr leaked {mod.BETA_SENTINEL}", expected_version="0.3.1")

    # Beta filename leaked in stdout
    with pytest.raises(mod.CanaryError, match="beta markers leaked"):
        mod.verify_mcp_session(
            0,
            make_mcp_stdout(mod, listed_goal_ids=[mod.ALPHA_ID, mod.BETA_ID]),
            "",
            expected_version="0.3.1",
        )

    # Beta returned as available instead of {"available": False}
    with pytest.raises(mod.CanaryError, match="available"):
        mod.verify_mcp_session(
            0,
            make_mcp_stdout(mod, beta_structured={"available": True}),
            "",
            expected_version="0.3.1",
        )

    # Alpha sentinel missing
    with pytest.raises(mod.CanaryError, match="sentinel missing"):
        mod.verify_mcp_session(
            0,
            make_mcp_stdout(mod, alpha_markdown="# No sentinel here"),
            "",
            expected_version="0.3.1",
        )

    # Server version mismatch
    with pytest.raises(mod.CanaryError, match="serverInfo.version"):
        mod.verify_mcp_session(
            0,
            make_mcp_stdout(mod, server_version="0.3.0"),
            "",
            expected_version="0.3.1",
        )

    # Missing core tool
    with pytest.raises(mod.CanaryError, match="missing core tools"):
        mod.verify_mcp_session(
            0,
            make_mcp_stdout(mod, missing_tool="get_goal"),
            "",
            expected_version="0.3.1",
        )


def test_build_canary_corpus_validates_with_local_corpus_reader(tmp_path):
    """Verify the fictional canary corpus and policy manifest pass local SpecSelf validation."""
    from server.corpus import CorpusReader, ExposurePolicy, load_policy_file

    mod = canary_module()
    corpus_dir = tmp_path / "corpus"
    policy_path = tmp_path / "policy.json"
    mod.build_canary_corpus(corpus_dir, policy_path)

    manifest = load_policy_file(policy_path)
    assert manifest.allow == (mod.ALPHA_RELPATH,)
    assert manifest.layout == "flat"

    reader = CorpusReader(corpus_dir, ExposurePolicy(manifest.allow), layout=manifest.layout)
    report = reader.validate_snapshot()
    assert report["valid"] is True
    assert report["files_checked"] == 1
    assert [g["id"] for g in reader.list_goals()] == [mod.ALPHA_ID]
    assert mod.ALPHA_SENTINEL in reader.get_goal(mod.ALPHA_ID)["markdown"]
    assert reader.get_goal(mod.BETA_ID) is None
    assert mod.count_beta_marker_leaks(json.dumps(report), json.dumps(reader.get_goal(mod.ALPHA_ID))) == 0


def test_canary_subprocess_env_strips_local_checkout_vars(tmp_path, monkeypatch):
    mod = canary_module()
    monkeypatch.setenv("PYTHONPATH", "local-checkout")
    monkeypatch.setenv("SPECSELF_CORPUS_DIR", "private-corpus")
    monkeypatch.setenv("CORPUS_BUCKET", "private-bucket")
    cache_dir = tmp_path / "uv-cache"
    env = mod.canary_subprocess_env(cache_dir)
    assert "PYTHONPATH" not in env
    assert "SPECSELF_CORPUS_DIR" not in env
    assert "CORPUS_BUCKET" not in env
    assert env["UV_CACHE_DIR"] == str(cache_dir)
    assert env["PYTHONUTF8"] == "1"


def test_stripped_canary_subprocess_env_removes_processor_architecture(tmp_path, monkeypatch):
    mod = canary_module()
    monkeypatch.setenv("PYTHONPATH", "local-checkout")
    monkeypatch.setenv("SPECSELF_CORPUS_DIR", "private-corpus")
    monkeypatch.setenv("CORPUS_BUCKET", "private-bucket")
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")
    monkeypatch.setenv("PROCESSOR_ARCHITEW6432", "AMD64")
    cache_dir = tmp_path / "uv-cache"
    env = mod.stripped_canary_subprocess_env(cache_dir)
    upper_keys = {k.upper() for k in env}
    for blocked in (
        "PYTHONPATH",
        "SPECSELF_CORPUS_DIR",
        "CORPUS_BUCKET",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_ARCHITEW6432",
    ):
        assert blocked not in upper_keys
    assert env["UV_CACHE_DIR"] == str(cache_dir)
    assert env["PYTHONUTF8"] == "1"


@pytest.mark.parametrize(
    "version,os_name,expected",
    [
        ("0.3.2", "posix", True),
        ("0.3.3", "posix", True),
        ("0.3.2", "nt", False),
        ("0.3.3", "nt", True),
        ("0.4.0", "nt", True),
        ("1.0.0", "nt", True),
    ],
)
def test_should_require_stripped_env_version_and_os_gate(version, os_name, expected):
    mod = canary_module()
    assert mod.should_require_stripped_env(version, os_name=os_name) is expected


def test_run_canary_enforces_stripped_env_mcp_on_033_and_rejects_failure(monkeypatch):
    mod = canary_module()
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")
    monkeypatch.setenv("PROCESSOR_ARCHITEW6432", "AMD64")
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/uvx")
    monkeypatch.setattr(mod, "detect_uv_version", lambda cwd, env: "uv 0.6.0")
    monkeypatch.setattr(mod.platform, "system", lambda: "Windows")
    monkeypatch.setattr(mod.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(mod.platform, "python_version", lambda: "3.13.0")

    def fake_fetch(url):
        if "pypi.org" in url:
            return make_pypi_payload("0.3.3")
        return make_registry_payload(version="0.3.3")

    monkeypatch.setattr(mod, "fetch_json", fake_fetch)

    seen_envs = []

    class FakeProc:
        def __init__(self, returncode, stdout, stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, *, cwd, env, input=None, **kwargs):
        seen_envs.append(dict(env))
        if "doctor" in cmd:
            return FakeProc(0, json.dumps({
                "scope": "selected-files",
                "valid": True,
                "files_checked": 1,
                "errors": [],
                "warnings": [],
            }))
        return FakeProc(0, make_mcp_stdout(mod, server_version="0.3.3"))

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    receipt = mod.run_canary()
    assert receipt["pypi_version"] == "0.3.3"
    assert receipt["stripped_env_mcp_ok"] is True
    assert len(seen_envs) == 3
    stripped_keys = {k.upper() for k in seen_envs[2]}
    assert "PROCESSOR_ARCHITECTURE" not in stripped_keys
    assert "PROCESSOR_ARCHITEW6432" not in stripped_keys

    # If the stripped-env MCP call fails, run_canary must fail closed.
    calls = {"n": 0}

    def failing_stripped_run(cmd, *, cwd, env, input=None, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeProc(0, json.dumps({
                "scope": "selected-files",
                "valid": True,
                "files_checked": 1,
                "errors": [],
                "warnings": [],
            }))
        if calls["n"] == 2:
            return FakeProc(0, make_mcp_stdout(mod, server_version="0.3.3"))
        return FakeProc(1, "", "Policy file could not be read safely: This platform is unsupported for confined reads.")

    monkeypatch.setattr(mod.subprocess, "run", failing_stripped_run)
    with pytest.raises(mod.CanaryError, match="exit code 1"):
        mod.run_canary()
