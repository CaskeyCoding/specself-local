"""Wire-level and subprocess MCP regressions with synthetic data only."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from server import mcp_server as mcp, stdio_server as stdio, tools_corpus

REPO = Path(__file__).parents[1]
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2099-01-01", "capabilities": {},
                   "clientInfo": {"name": "synthetic-test", "version": "1"}}}
READY = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def request(method, params=None, id_=2):
    message = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        message["params"] = params
    return message


def wire(*messages):
    return b"".join(json.dumps(m).encode() + b"\n" for m in messages)


def ready():
    session = mcp.Session()
    assert session.handle_message(INIT)["result"]["protocolVersion"] == "2025-06-18"
    assert session.handle_message(READY) is None
    return session


class Reader:
    def __init__(self):
        self.calls = []

    def list_principles(self):
        self.calls.append("list")
        return []

    def get_principle(self, id):
        self.calls.append(id)
        return {"content_origin": "user-data", "markdown": "Synthetic data"}

    def recent_journal(self, limit=10):
        self.calls.append(limit)
        return []

    def get_vision(self):
        self.calls.append("vision")
        return None

    def list_goals(self):
        self.calls.append("goals")
        return []

    def get_goal(self, id):
        self.calls.append(("goal", id))
        return None

    def list_areas(self):
        self.calls.append("areas")
        return []

    def get_area(self, id):
        self.calls.append(("area", id))
        return None

    def list_projects(self):
        self.calls.append("projects")
        return []

    def get_project(self, id):
        self.calls.append(("project", id))
        return None

    def list_habits(self):
        self.calls.append("habits")
        return []

    def get_habit(self, id):
        self.calls.append(("habit", id))
        return None

    def get_coherence(self, **kwargs):
        self.calls.append(("coherence", kwargs))
        return {"content_origin": "user-data", "advisory_only": True}

    def get_snapshot_status(self):
        self.calls.append("snapshot_status")
        return {
            "snapshot_loaded_at": "2026-12-29T12:00:00Z",
            "snapshot_file_count": 0,
            "restart_hint": "Snapshot loaded at server start; restart the MCP server to pick up edited notes.",
        }


@pytest.fixture
def reader(monkeypatch):
    value = Reader()
    monkeypatch.setattr(tools_corpus, "_reader", value)
    return value


def transport(data):
    output = io.BytesIO()
    assert stdio.serve(io.BytesIO(data), output) == 0
    return [json.loads(line) for line in output.getvalue().splitlines()]


def test_lifecycle_is_per_session_and_negotiates():
    first, second = mcp.Session(), mcp.Session()
    assert first.handle_message(request("tools/list"))["error"]["code"] == -32600
    init_result = first.handle_message(INIT)["result"]
    assert init_result["protocolVersion"] == mcp.DEFAULT_PROTOCOL
    assert "human decides" in init_result["instructions"].lower()
    assert "user-data" in init_result["instructions"].lower()
    assert first.handle_message(request("tools/list"))["error"]["code"] == -32600
    first.handle_message(READY)
    listed = first.handle_message(request("tools/list"))["result"]["tools"]
    assert len(listed) == 14
    assert first.handle_message(INIT)["error"]["code"] == -32600
    assert second.handle_message(request("tools/list"))["error"]["code"] == -32600


def test_tools_list_accepts_optional_cursor():
    session = ready()
    full = session.handle_message(request("tools/list"))["result"]["tools"]
    assert session.handle_message(request("tools/list", {"cursor": ""}))["result"]["tools"] == full
    assert session.handle_message(request("tools/list", {"cursor": None}))["result"]["tools"] == full
    assert session.handle_message(request("tools/list", {"cursor": "next-page"}))["result"]["tools"] == []
    for bad in (123, True, [], {}, "x" * 257):
        assert session.handle_message(request("tools/list", {"cursor": bad}))["error"]["code"] == -32602


def test_expanded_horizon_and_coherence_tools(reader):
    session = ready()
    for name, args in [
        ("get_goals", {}), ("get_goal", {"id": "g1"}),
        ("get_areas", {}), ("get_area", {"id": "a1"}),
        ("get_projects", {}), ("get_project", {"id": "p1"}),
        ("get_habits", {}), ("get_habit", {"id": "h1"}),
        ("get_coherence", {"stale_days": 30, "project_ceiling": 5}),
        ("get_snapshot_status", {}),
    ]:
        res = session.handle_message(request("tools/call", {"name": name, "arguments": args}))
        assert res["result"]["isError"] is False
    for bad in ({"stale_days": 0}, {"stale_days": True}, {"unknown": 1}, {"project_ceiling": 101}):
        res = session.handle_message(request("tools/call", {"name": "get_coherence", "arguments": bad}))
        assert res["error"]["code"] == -32602
    bad_status = session.handle_message(request("tools/call", {"name": "get_snapshot_status", "arguments": {"extra": 1}}))
    assert bad_status["error"]["code"] == -32602


@pytest.mark.parametrize("params", [
    {}, {"protocolVersion": 3, "capabilities": {}, "clientInfo": {"name": "n", "version": "v"}},
    {"protocolVersion": "x", "capabilities": [], "clientInfo": {"name": "n", "version": "v"}},
    {"protocolVersion": "x", "capabilities": {}, "clientInfo": {"name": True, "version": "v"}},
    {"protocolVersion": "x", "capabilities": {}, "clientInfo": {"name": "n"}},
])
def test_initialize_parameters_required(params):
    session = mcp.Session()
    assert session.handle_message(request("initialize", params))["error"]["code"] == -32602
    assert session.state == "new"


@pytest.mark.parametrize("message", [
    [], [INIT], None, "text", 1,
    {"jsonrpc": "1.0", "id": 1, "method": "ping"},
    {"jsonrpc": "2.0", "id": True, "method": "ping"},
    {"jsonrpc": "2.0", "id": None, "method": "ping"},
    {"jsonrpc": "2.0", "id": 2**53, "method": "ping"},
    {"jsonrpc": "2.0", "id": "s" * 129, "method": "ping"},
    {"jsonrpc": "2.0", "id": 1, "method": []},
    {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []},
    {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": None},
])
def test_invalid_envelopes_are_bounded(message):
    response = mcp.Session().handle_message(message)
    assert response["error"]["code"] == -32600
    assert len(mcp.encode_response(response)) < 1024


@pytest.mark.parametrize("name,args", [
    ("missing-SECRET", {}), ([], {}), ("recent_journal", {"limit": True}),
    ("recent_journal", {"limit": 1.0}), ("recent_journal", {"limit": 0}),
    ("recent_journal", {"limit": 21}), ("recent_journal", {"limit": "10"}),
    ("recent_journal", []), ("recent_journal", None),
    ("get_principles", {"path": "SECRET"}), ("get_principle", {}),
    ("get_principle", {"id": 1}), ("get_principle", {"id": ""}),
    ("get_principle", {"id": "a" * 241}), ("get_vision", {"_meta": {}}),
])
def test_argument_validation_precedes_handlers(reader, name, args):
    result = ready().handle_message(request("tools/call", {"name": name, "arguments": args}))
    assert result["error"]["code"] == -32602
    assert reader.calls == []
    assert "SECRET" not in json.dumps(result)


def test_notifications_never_reply_or_call_tools(reader):
    session = ready()
    messages = [
        {"method": "tools/call", "params": {"name": "get_principles"}},
        {"method": "tools/call", "params": []},
        {"method": "ping"}, {"method": "initialize", "params": INIT["params"]},
        {"method": "tools/list"}, {"method": "unknown"},
    ]
    for message in messages:
        assert session.handle_message({"jsonrpc": "2.0", **message}) is None
        assert session.handle_message({"jsonrpc": "WRONG", **message}) is None
    assert reader.calls == []
    assert transport(b'{"jsonrpc":"2.0","method":"tools/call","params":{"name":"get_principles","name":"get_principles"}}\n') == []


def test_mcp_metadata_interoperability(reader):
    session = mcp.Session()
    session.handle_message(INIT)
    assert session.handle_message({**READY, "params": {"_meta": {"progressToken": "token"}}}) is None
    for method, params in [
        ("ping", {}), ("tools/list", {}),
        ("tools/call", {"name": "get_principles", "arguments": {}}),
    ]:
        result = session.handle_message(request(method, {**params, "_meta": {"progressToken": 7}}))
        assert "result" in result
        rejected = session.handle_message(request(method, {**params, "_meta": []}))
        assert rejected["error"]["code"] == -32602
    assert reader.calls == ["list"]


def test_unknown_methods_and_domain_errors_are_redacted(reader, monkeypatch):
    session = ready()
    assert session.handle_message(request("SECRET-METHOD"))["error"] == {
        "code": -32601, "message": "Method not found"}

    def fail():
        raise ValueError("PRIVATE path C:/private/secret.md")

    monkeypatch.setattr(reader, "get_vision", fail)
    result = session.handle_message(request("tools/call", {"name": "get_vision"}))
    assert result["result"]["isError"] is True
    assert "PRIVATE" not in json.dumps(result)
    assert "secret.md" not in json.dumps(result)


@pytest.mark.parametrize("text", ["x" * 300000, "\x00" * 50000, "😀" * 30000],
                         ids=["ascii", "escaped-controls", "astral-unicode"])
def test_complete_escaped_envelope_cap(reader, monkeypatch, text):
    monkeypatch.setattr(reader, "get_vision", lambda: {"markdown": text})
    response = ready().handle_message(request("tools/call", {"name": "get_vision"}, "s" * 128))
    encoded = mcp.encode_response(response)
    assert len(encoded) <= 512 * 1024
    assert json.loads(encoded)["result"]["isError"] is True
    assert len(encoded) < 1024


def test_transport_framing_recovery_and_eof(reader):
    malformed = [
        b"\xff\n", b"{bad}\n", b'{"id":1,"id":2}\n',
        b'{"jsonrpc":"2.0","id":2,"method":"ping","params":{"x":NaN}}\n',
        b'{"jsonrpc":"2.0","id":2,"method":"ping","params":{"x":Infinity}}\n',
        b'{"jsonrpc":"2.0","id":2,"method":"ping","params":{"x":1e999}}\n',
        b"[" * 2000 + b"\n",
    ]
    for data in malformed:
        result = transport(wire(INIT, READY) + data + wire(request("ping")))
        assert [item["id"] for item in result] == [1, None, 2]
        assert result[1]["error"]["code"] == -32700
        assert result[2]["result"] == {}
    assert transport(b"\n \r\n") == []
    assert transport(wire(request("ping")).rstrip(b"\n"))[0]["result"] == {}


def test_overlong_lines_are_drained_without_desynchronizing():
    class BoundedInput(io.BytesIO):
        def readline(self, size=-1):
            assert 0 < size <= stdio.MAX_INPUT_BYTES + 1
            return super().readline(size)

    output = io.BytesIO()
    data = b"x" * (stdio.MAX_INPUT_BYTES * 3) + b"\n" + wire(request("ping"))
    stdio.serve(BoundedInput(data), output)
    result = [json.loads(line) for line in output.getvalue().splitlines()]
    assert len(result) == 2 and result[0]["error"]["code"] == -32700
    assert result[1]["result"] == {}


def test_incoming_limit_includes_lf():
    ping = wire(request("ping")).rstrip(b"\n")
    assert len(transport(ping + b" " * (stdio.MAX_INPUT_BYTES - len(ping) - 1) + b"\n")) == 1
    result = transport(ping + b" " * (stdio.MAX_INPUT_BYTES - len(ping)) + b"\n")
    assert result[0]["error"]["code"] == -32700


def test_schema_is_closed_and_integer_limit_works(reader):
    session = ready()
    schemas = session.handle_message(request("tools/list"))["result"]["tools"]
    assert all(tool["inputSchema"]["additionalProperties"] is False for tool in schemas)
    assert session.handle_message(request("tools/call", {"name": "recent_journal"}))["result"]["isError"] is False
    assert session.handle_message(request("tools/call", {"name": "recent_journal", "arguments": {"limit": 20}}))["result"]["isError"] is False
    assert reader.calls == [10, 20]


def test_subprocess_full_handshake_zero_and_selected_exposure(tmp_path):
    (tmp_path / "journal").mkdir()
    text = "---\ndate: 2026-10-10\ntier: daily\n---\nSynthetic visible journal.\n"
    (tmp_path / "journal" / "sample.md").write_bytes(text.encode("utf-8"))
    (tmp_path / "private.md").write_text("UNSELECTED-SECRET", encoding="utf-8")
    payload = wire(
        INIT, {**READY, "params": {"_meta": {}}},
        request("tools/list", {"_meta": {"progressToken": "p"}}),
        {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "recent_journal"}},
        request("tools/call", {"name": "recent_journal", "_meta": {}}, 3),
        request("tools/call", {"name": "get_vision"}, 4),
    )
    for selected in [[], ["--allow", "journal/sample.md", "--journal-since", "2026-10-10"]]:
        result = subprocess.run([sys.executable, "-m", "server", "mcp", str(tmp_path), *selected],
                                cwd=REPO, input=payload, capture_output=True, timeout=20)
        assert result.returncode == 0 and not result.stderr
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        assert [response["id"] for response in responses] == [1, 2, 3, 4]
        entries = responses[2]["result"]["structuredContent"]["entries"]
        assert len(entries) == bool(selected)
        if selected:
            assert entries[0]["markdown"] == text
            assert entries[0]["content_origin"] == "user-data"
        assert responses[3]["result"]["structuredContent"] == {"available": False}
        assert b"UNSELECTED-SECRET" not in result.stdout


def test_two_file_selected_read_exposes_only_selected_file(tmp_path):
    """Two valid fictional files exist; selecting one never exposes the other."""
    principles = tmp_path / "principles" / "core"
    principles.mkdir(parents=True)
    alpha = (
        "---\n"
        "title: Fictional alpha principle\n"
        "status: draft\n"
        "kind: aspirational\n"
        "domain: core\n"
        "confidence: low\n"
        "serves: []\n"
        "created: 2026-10-10\n"
        "last_reviewed: 2026-10-10\n"
        "ended_on:\n"
        "supersedes: []\n"
        "---\n"
        "# Fictional alpha principle\n"
        "FICTIONAL_ALPHA_SELECTED_BODY\n"
        "## Why\nSynthetic selected file.\n"
        "## Evidence\n"
        "## Falsification\nSynthetic falsification.\n"
        "## Tensions\nNone.\n"
    )
    beta = (
        "---\n"
        "title: Fictional beta principle\n"
        "status: draft\n"
        "kind: aspirational\n"
        "domain: core\n"
        "confidence: low\n"
        "serves: []\n"
        "created: 2026-10-10\n"
        "last_reviewed: 2026-10-10\n"
        "ended_on:\n"
        "supersedes: []\n"
        "---\n"
        "# Fictional beta principle\n"
        "FICTIONAL_BETA_UNSELECTED_BODY\n"
        "## Why\nSynthetic unselected file that must never be returned.\n"
        "## Evidence\n"
        "## Falsification\nSynthetic falsification.\n"
        "## Tensions\nNone.\n"
    )
    (principles / "fictional-alpha.md").write_bytes(alpha.encode("utf-8"))
    (principles / "fictional-beta.md").write_bytes(beta.encode("utf-8"))
    payload = wire(
        INIT,
        READY,
        request("tools/call", {"name": "get_principles", "arguments": {}}, 2),
        request("tools/call", {"name": "get_principle", "arguments": {"id": "fictional-alpha"}}, 3),
        request("tools/call", {"name": "get_principle", "arguments": {"id": "fictional-beta"}}, 4),
        request("tools/call", {"name": "get_coherence", "arguments": {}}, 5),
        request("tools/call", {"name": "get_snapshot_status", "arguments": {}}, 6),
    )
    result = subprocess.run(
        [sys.executable, "-m", "server", "mcp", str(tmp_path), "--allow", "principles/core/fictional-alpha.md"],
        cwd=REPO,
        input=payload,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0 and not result.stderr
    responses = [json.loads(line) for line in result.stdout.splitlines()]
    assert [response["id"] for response in responses] == [1, 2, 3, 4, 5, 6]
    assert responses[0]["result"]["serverInfo"] == {"name": "specself-local", "version": "0.3.3"}
    listed = responses[1]["result"]["structuredContent"]["principles"]
    assert [item["id"] for item in listed] == ["fictional-alpha"]
    selected = responses[2]["result"]["structuredContent"]
    assert selected["id"] == "fictional-alpha"
    assert selected["markdown"] == alpha
    assert selected["content_origin"] == "user-data"
    assert "FICTIONAL_ALPHA_SELECTED_BODY" in selected["markdown"]
    assert responses[3]["result"]["structuredContent"] == {"available": False}
    assert responses[4]["result"]["structuredContent"]["counts"]["principles"] == 1
    status = responses[5]["result"]["structuredContent"]
    assert set(status.keys()) == {"snapshot_loaded_at", "snapshot_file_count", "restart_hint"}
    assert status["snapshot_file_count"] == 1
    assert status["snapshot_loaded_at"].endswith("Z")
    assert "restart" in status["restart_hint"].lower()
    status_wire = json.dumps(status).lower()
    for leaked in ("fictional-alpha", "fictional-beta", "principles", ".md", "selected_body"):
        assert leaked not in status_wire
    combined = result.stdout + result.stderr
    assert b"FICTIONAL_BETA_UNSELECTED_BODY" not in combined
    assert b"Fictional beta principle" not in combined
    assert b"fictional-beta" not in combined


def test_snapshot_status_zero_exposure_and_iso8601(tmp_path):
    from datetime import datetime
    payload = wire(
        INIT,
        READY,
        request("tools/call", {"name": "get_snapshot_status", "arguments": {}}, 2),
    )
    result = subprocess.run(
        [sys.executable, "-m", "server", "mcp", str(tmp_path)],
        cwd=REPO,
        input=payload,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0 and not result.stderr
    responses = [json.loads(line) for line in result.stdout.splitlines()]
    status = responses[1]["result"]["structuredContent"]
    assert set(status.keys()) == {"snapshot_loaded_at", "snapshot_file_count", "restart_hint"}
    assert status["snapshot_file_count"] == 0
    parsed = datetime.fromisoformat(status["snapshot_loaded_at"])
    assert parsed.tzinfo is not None
    assert status["restart_hint"] == "Snapshot loaded at server start; restart the MCP server to pick up edited notes."


@pytest.mark.parametrize("env_mode", ["no_processor_arch", "minimal"])
def test_subprocess_doctor_and_mcp_succeed_under_stripped_env(tmp_path, env_mode):
    """Codex CLI on Windows strips PROCESSOR_ARCHITECTURE; stripped envs must succeed."""
    from datetime import datetime

    def goal_doc(title: str, marker: str) -> str:
        return (
            "---\n"
            f"title: {title}\n"
            "status: active\n"
            "horizon: 6-12mo\n"
            "serves: []\n"
            "created: 2026-10-10\n"
            "target_date: 2027-12-31\n"
            "last_reviewed: 2026-10-10\n"
            "ended_on:\n"
            "---\n"
            f"# {title}\n"
            f"{marker}\n"
            "## Success criteria (falsifiable)\n"
            "- [ ] Synthetic stripped-env verification criterion\n"
        )

    corpus = tmp_path.resolve() / "corpus"
    goals = corpus / "goals"
    goals.mkdir(parents=True)
    (goals / "garden.md").write_text(
        goal_doc("Garden Goal", "SYNTHETIC_GARDEN_SELECTED_MARKER"),
        encoding="utf-8",
    )
    (goals / "radio.md").write_text(
        goal_doc("Radio Goal", "SYNTHETIC_RADIO_UNSELECTED_MARKER"),
        encoding="utf-8",
    )
    policy_path = corpus / "specself-policy.json"
    policy_path.write_text(
        json.dumps({"version": 1, "layout": "flat", "allow": ["goals/garden.md"]}),
        encoding="utf-8",
    )

    if env_mode == "no_processor_arch":
        child_env = {
            k: v for k, v in os.environ.items()
            if k.upper() not in {"PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432"}
        }
    else:
        child_env = {}

    doctor = subprocess.run(
        [sys.executable, "-m", "server", "doctor", str(corpus), "--policy-file", str(policy_path)],
        cwd=REPO,
        env=child_env,
        capture_output=True,
        timeout=20,
    )
    assert doctor.returncode == 0, doctor.stderr
    assert not doctor.stderr
    report = json.loads(doctor.stdout)
    assert report["scope"] == "selected-files"
    assert report["valid"] is True
    assert report["files_checked"] == 1
    assert report["snapshot_file_count"] == 1
    assert b"radio" not in (doctor.stdout + doctor.stderr).lower()
    assert b"synthetic_radio_unselected_marker" not in (doctor.stdout + doctor.stderr).lower()

    payload = wire(
        INIT,
        READY,
        request("tools/list", {}, 2),
        request("tools/call", {"name": "get_goals", "arguments": {}}, 3),
        request("tools/call", {"name": "get_goal", "arguments": {"id": "garden"}}, 4),
        request("tools/call", {"name": "get_goal", "arguments": {"id": "radio"}}, 5),
        request("tools/call", {"name": "get_snapshot_status", "arguments": {}}, 6),
    )
    mcp_proc = subprocess.run(
        [sys.executable, "-m", "server", "mcp", str(corpus), "--policy-file", str(policy_path)],
        cwd=REPO,
        env=child_env,
        input=payload,
        capture_output=True,
        timeout=20,
    )
    assert mcp_proc.returncode == 0, mcp_proc.stderr
    assert not mcp_proc.stderr
    combined = (mcp_proc.stdout + mcp_proc.stderr).lower()
    assert b"radio" not in combined
    assert b"synthetic_radio_unselected_marker" not in combined

    responses = [json.loads(line) for line in mcp_proc.stdout.splitlines()]
    assert [r["id"] for r in responses] == [1, 2, 3, 4, 5, 6]
    assert responses[0]["result"]["serverInfo"] == {"name": "specself-local", "version": "0.3.3"}
    tool_names = {t["name"] for t in responses[1]["result"]["tools"]}
    assert "get_snapshot_status" in tool_names and len(tool_names) == 14
    assert [g["id"] for g in responses[2]["result"]["structuredContent"]["goals"]] == ["garden"]
    garden = responses[3]["result"]["structuredContent"]
    assert garden["id"] == "garden"
    assert "SYNTHETIC_GARDEN_SELECTED_MARKER" in garden["markdown"]
    assert responses[4]["result"]["structuredContent"] == {"available": False}
    status = responses[5]["result"]["structuredContent"]
    assert set(status.keys()) == {"snapshot_loaded_at", "snapshot_file_count", "restart_hint"}
    assert status["snapshot_file_count"] == 1
    assert datetime.fromisoformat(status["snapshot_loaded_at"]).tzinfo is not None
    assert "restart" in status["restart_hint"].lower()
    status_wire = json.dumps(status).lower()
    for leaked in ("garden", "radio", "goals", ".md", "marker"):
        assert leaked not in status_wire
