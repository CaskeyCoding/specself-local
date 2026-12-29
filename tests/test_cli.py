"""Synthetic CLI integration and handle-creation regression tests."""
import json
import ctypes
import os
from pathlib import Path
import socket
import subprocess
import sys

import pytest

from server import cli
from server._vendor.kit_validate import DOMAIN_ENUM

REPO = Path(__file__).parents[1]
JOURNAL = "---\ndate: 2026-10-10\ntier: daily\n---\nSynthetic journal only.\n"


def run_cli(*args, data=b""):
    return subprocess.run([sys.executable, "-m", "server", *map(str, args)],
                          cwd=REPO, input=data, capture_output=True, timeout=20)


def tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*") if p.is_file()}


def put_journal(root, text=JOURNAL):
    (root / "journal").mkdir(exist_ok=True)
    (root / "journal" / "sample.md").write_bytes(text.encode())


@pytest.mark.parametrize("existing", [False, True])
def test_init_empty_corpus_and_exact_templates(tmp_path, existing):
    root = tmp_path / "kit"
    if existing:
        root.mkdir()
    result = run_cli("init", root)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"created": True, "corpus_files": 0}
    assert not result.stderr
    assert set(p.name for p in (root / "principles").iterdir()) == set(DOMAIN_ENUM)
    assert not list((root / "journal").iterdir())
    assert all(not list(p.iterdir()) for p in (root / "principles").iterdir())
    expected = {f"templates/{name}": (REPO / "server" / "_vendor" / "templates" / name).read_bytes()
                for name in cli.TEMPLATES}
    assert tree(root) == expected
    assert not (root / "vision.md").exists()


def test_init_starter_layout(tmp_path):
    root = tmp_path / "starter-kit"
    result = run_cli("init", root, "--layout", "starter")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"created": True, "corpus_files": 0}
    life = root / "your-life"
    assert set(p.name for p in (life / "principles").iterdir()) == set(DOMAIN_ENUM)
    for extra in ("goals", "areas", "projects", "habits", "journal"):
        assert (life / extra).is_dir()
        assert not list((life / extra).iterdir())
    expected = {f"templates/{name}": (REPO / "server" / "_vendor" / "templates" / name).read_bytes()
                for name in cli.TEMPLATES}
    assert tree(root) == expected


def test_init_populated_or_file_destination_is_unchanged(tmp_path):
    (tmp_path / "private.txt").write_bytes(b"UNCHANGED")
    before = tree(tmp_path)
    for root in (tmp_path, tmp_path / "private.txt"):
        result = run_cli("init", root)
        assert result.returncode == 1 and not result.stdout
        assert b"UNCHANGED" not in result.stderr
        assert tree(tmp_path) == before


@pytest.mark.skipif(os.name != "nt", reason="Windows canonical handle paths")
@pytest.mark.parametrize("existing", [False, True])
def test_init_canonicalizes_human_root_case(tmp_path, existing):
    parent = tmp_path / "MixedParent"
    parent.mkdir()
    root = parent / "MixedKit"
    if existing:
        root.mkdir()
    cli.init_corpus(str(root).swapcase())
    assert set(tree(root)) == {f"templates/{name}" for name in cli.TEMPLATES}


@pytest.mark.skipif(os.name != "nt", reason="Windows exclusive creation")
def test_init_holds_ancestry_root_and_template_directory(tmp_path, monkeypatch):
    parent = tmp_path / "parent"
    parent.mkdir()
    root = parent / "kit"
    original = cli._WindowsInit.write
    observed = []

    def write(creator, handle, data):
        for path in (parent, root, root / "templates"):
            with pytest.raises(OSError):
                path.rename(path.with_name(path.name + "-moved"))
            observed.append(path)
        return original(creator, handle, data)

    monkeypatch.setattr(cli._WindowsInit, "write", write)
    cli.init_corpus(str(root))
    assert len(observed) == 3 * len(cli.TEMPLATES)


@pytest.mark.skipif(os.name != "nt", reason="Windows reparse mutation protection")
def test_created_directories_deny_write_and_delete_before_children(tmp_path, monkeypatch):
    original = cli._WindowsInit.create_entry
    observed = []

    def create(creator, path, directory):
        handle = original(creator, path, directory)
        if directory:
            for access in (0x40000000, 0x10000):  # GENERIC_WRITE, DELETE
                competing = creator.create("\\\\?\\" + path, access, 7, None, 3,
                                            0x02000000 | 0x00200000, None)
                if competing not in (None, ctypes.c_void_p(-1).value):
                    creator.close(competing)
                    pytest.fail("Created directory permitted a mutating open")
                observed.append(path)
        return handle

    monkeypatch.setattr(cli._WindowsInit, "create_entry", create)
    cli.init_corpus(str(tmp_path / "kit"))
    assert len(observed) == 2 * (4 + len(DOMAIN_ENUM))


@pytest.mark.skipif(os.name != "nt", reason="Windows handle-directed rollback")
@pytest.mark.parametrize("existing", [False, True])
def test_init_failure_removes_only_own_entries(tmp_path, monkeypatch, existing):
    root = tmp_path / "kit"
    if existing:
        root.mkdir()

    def fail(*_):
        raise OSError("PRIVATE-EXCEPTION")

    monkeypatch.setattr(cli._WindowsInit, "write", fail)
    with pytest.raises(cli.InitError):
        cli.init_corpus(str(root))
    assert root.exists() == existing
    if existing:
        assert list(root.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows handle-directed rollback")
def test_init_collision_never_overwrites_or_removes_foreign_entry(tmp_path, monkeypatch):
    root = tmp_path / "kit"
    original = cli._WindowsInit.create_entry

    def collide(creator, path, directory):
        if not directory and Path(path).name == "principle.md":
            Path(path).write_bytes(b"FOREIGN-RACER")
        return original(creator, path, directory)

    monkeypatch.setattr(cli._WindowsInit, "create_entry", collide)
    with pytest.raises(cli.InitError):
        cli.init_corpus(str(root))
    assert tree(root) == {"templates/principle.md": b"FOREIGN-RACER"}


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions")
def test_init_rejects_link_root_and_ancestor(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    junction = tmp_path / "junction"
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
                            capture_output=True, timeout=10)
    assert result.returncode == 0
    try:
        for root in (junction, junction / "kit"):
            result = run_cli("init", root)
            assert result.returncode == 1
            assert list(outside.iterdir()) == []
    finally:
        # Removing the junction itself does not recurse into the target.
        os.rmdir(junction)


@pytest.mark.parametrize("suffix", ["..", "bad.", "bad ", "nul", "name:stream"])
def test_init_refuses_aliases_without_creation(tmp_path, suffix):
    before = tree(tmp_path)
    result = run_cli("init", str(tmp_path / suffix))
    assert result.returncode == 1
    assert tree(tmp_path) == before


def test_doctor_selected_scope_nonmutating_and_invalid_exit(tmp_path):
    put_journal(tmp_path)
    (tmp_path / "private.md").write_bytes(b"UNSELECTED-SECRET")
    before = tree(tmp_path)
    result = run_cli("doctor", tmp_path, "--allow", "journal/sample.md",
                     "--journal-since", "2026-10-10")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["scope"] == "selected-files" and report["valid"] is True
    assert report["files_checked"] == 1
    assert report["snapshot_file_count"] == 1
    assert isinstance(report["snapshot_loaded_at"], str) and report["snapshot_loaded_at"].endswith("Z")
    assert report["restart_hint"] == "Snapshot loaded at server start; restart the MCP server to pick up edited notes."
    assert tree(tmp_path) == before
    put_journal(tmp_path, JOURNAL.replace("daily", "INVALID-SECRET"))
    before = tree(tmp_path)
    result = run_cli("doctor", tmp_path, "--allow", "journal/sample.md",
                     "--journal-since", "2026-10-10")
    assert result.returncode == 1
    assert json.loads(result.stdout)["valid"] is False
    assert b"SECRET" not in result.stdout + result.stderr
    assert tree(tmp_path) == before


def test_doctor_missing_selection_usage_and_failed_snapshot(tmp_path):
    assert run_cli("doctor", tmp_path).returncode == 2
    for args in [
        ("doctor", tmp_path, "--allow", "vision.md"),
        ("doctor", tmp_path, "--allow", "../PRIVATE-SECRET"),
        ("doctor", tmp_path, "--allow", "journal/sample.md"),
    ]:
        result = run_cli(*args)
        assert result.returncode == 1
        assert json.loads(result.stdout)["scope"] == "selected-files"
        assert b"PRIVATE-SECRET" not in result.stdout + result.stderr


def test_no_ambient_source_or_authentication(tmp_path, monkeypatch):
    monkeypatch.setenv("SPECSELF_CORPUS_DIR", str(tmp_path))
    monkeypatch.setenv("CORPUS_BUCKET", "PRIVATE-SECRET")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "synthetic-not-a-key")
    for args in [(), ("mcp",), ("doctor",)]:
        result = run_cli(*args)
        assert result.returncode == 2
        assert not result.stdout
        assert b"Ambient/cloud sources are unsupported" in result.stderr
    legacy = subprocess.run([sys.executable, "server/stdio_server.py"], cwd=REPO,
                            capture_output=True, timeout=20)
    assert legacy.returncode == 2 and not legacy.stdout


def test_doctor_has_no_network_or_corpus_writes(tmp_path, monkeypatch, capsys):
    put_journal(tmp_path)
    before = tree(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("Network must not be used")

    monkeypatch.setattr(socket, "socket", forbidden)
    assert cli.main(["doctor", str(tmp_path), "--allow", "journal/sample.md",
                     "--journal-since", "2026-10-10"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True
    assert tree(tmp_path) == before


@pytest.mark.skipif(os.name != "posix", reason="POSIX confined init")
def test_posix_init_rejects_symlink_root_and_ancestor(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)
    for root in (link, link / "kit"):
        result = run_cli("init", root)
        assert result.returncode == 1
        assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX confined rollback")
@pytest.mark.parametrize("existing", [False, True])
def test_posix_init_failure_removes_only_own_entries(tmp_path, monkeypatch, existing):
    root = tmp_path / "kit"
    if existing:
        root.mkdir()

    def fail(*_):
        raise OSError("PRIVATE-EXCEPTION")

    monkeypatch.setattr(cli._PosixInit, "write", fail)
    with pytest.raises(cli.InitError):
        cli.init_corpus(str(root))
    assert root.exists() == existing
    if existing:
        assert list(root.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX confined rollback")
def test_posix_init_collision_never_overwrites_or_removes_foreign_entry(tmp_path, monkeypatch):
    root = tmp_path / "kit"
    original = cli._PosixInit.create_file

    def collide(creator, parent_fd, name):
        if name == "principle.md":
            (root / "templates" / "principle.md").write_bytes(b"FOREIGN-RACER")
        return original(creator, parent_fd, name)

    monkeypatch.setattr(cli._PosixInit, "create_file", collide)
    with pytest.raises(cli.InitError):
        cli.init_corpus(str(root))
    assert tree(root) == {"templates/principle.md": b"FOREIGN-RACER"}


def test_mcp_startup_fails_fast_on_invalid_snapshot(tmp_path):
    (tmp_path / "principles" / "core").mkdir(parents=True)
    bad = "---\nstatus: active\nkind: aspirational\ndomain: core\nconfidence: low\nserves: []\ncreated: 2026-10-10\nlast_reviewed: 2026-10-10\nended_on:\nsupersedes: []\n---\n# Missing title\n## Why\nX\n## Evidence\n## Falsification\nX\n## Tensions\nX\n"
    (tmp_path / "principles" / "core" / "bad.md").write_bytes(bad.encode())
    init_msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "t", "version": "1"}}}) + "\n"
    result = run_cli("mcp", tmp_path, "--allow", "principles/core/bad.md", data=init_msg.encode())
    assert result.returncode == 1
    assert not result.stdout
    assert b"missing required field 'title'" in result.stderr
    assert b"principles/core/bad.md" in result.stderr


def test_doctor_and_mcp_with_policy_file_journal_days_and_starter_layout(tmp_path):
    from datetime import date
    today = date.today().isoformat()
    life = tmp_path / "your-life"
    (life / "journal").mkdir(parents=True)
    (life / "journal" / "today.md").write_bytes(f"---\ndate: {today}\ntier: daily\n---\nSynthetic today.\n".encode())
    policy = tmp_path / "SpecSelf-Policy.json"
    policy.write_text(json.dumps({
        "version": 1,
        "layout": "auto",
        "allow": ["journal/today.md"],
        "journal_days": 7,
    }), encoding="utf-8")
    doc = run_cli("doctor", tmp_path, "--policy-file", policy)
    assert doc.returncode == 0, doc.stderr
    report = json.loads(doc.stdout)
    assert report["valid"] is True and report["files_checked"] == 1
    # Combining both --journal-since and --journal-days on CLI is a usage error.
    bad = run_cli("doctor", tmp_path, "--allow", "journal/today.md",
                  "--journal-since", today, "--journal-days", "7")
    assert bad.returncode == 2
    # Explicit --layout flat refuses starter-only files.
    flat = run_cli("doctor", tmp_path, "--allow", "journal/today.md",
                   "--journal-days", "7", "--layout", "flat")
    assert flat.returncode == 1
    # Explicit --layout starter succeeds.
    starter = run_cli("doctor", tmp_path, "--allow", "journal/today.md",
                      "--journal-days", "7", "--layout", "starter")
    assert starter.returncode == 0, starter.stderr


def test_doctor_actionable_diagnostics_preserve_schema_and_redact_values(tmp_path):
    (tmp_path / "principles" / "core").mkdir(parents=True)
    bad = "---\nstatus: SECRET-STATUS\nkind: aspirational\ndomain: core\nconfidence: low\nserves: []\ncreated: 2026-10-10\nlast_reviewed: 2026-10-10\nended_on:\nsupersedes: []\n---\n# Body\n## Evidence\n## Falsification\nX\n## Tensions\nX\n"
    (tmp_path / "principles" / "core" / "demo.md").write_bytes(bad.encode())
    result = run_cli("doctor", tmp_path, "--allow", "principles/core/demo.md")
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["valid"] is False
    joined = "\n".join(report["errors"])
    assert "principles/core/demo.md: missing required field 'title'" in joined
    assert "principles/core/demo.md: missing required section '## Why'" in joined
    assert "principles/core/demo.md: status '[redacted]' not in principle enum" in joined
    assert "SECRET-STATUS" not in joined
