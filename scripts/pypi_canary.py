#!/usr/bin/env python3
"""Live-PyPI uvx canary for specself-local (stdlib only, zero secrets/corpus).

Verifies:
1. Live PyPI latest version matches Official MCP Registry `isLatest` active version.
2. Real `uvx --from specself-local specself doctor <corpus> --policy-file <policy>`
   succeeds from an empty working directory over a fictional two-goal corpus with
   only `goals/goal-alpha.md` selected and zero `goal-beta` leaks.
3. Real `uvx --from specself-local specself mcp <corpus> --policy-file <policy>`
   completes MCP stdio initialize -> notifications/initialized -> tools/list ->
   read-only tool calls, exposing selected `CANARY_ALPHA_GOAL_9417` while keeping
   unselected `goal-beta.md` (`CANARY_BETA_SECRET_8263`) unavailable with zero leaks.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

PYPI_URL = "https://pypi.org/pypi/specself-local/json"
REGISTRY_URL = (
    "https://registry.modelcontextprotocol.io/v0.1/servers/"
    "ai.specself%2Fspecself-local/versions"
)
PACKAGE_NAME = "specself-local"
SERVER_NAME = "ai.specself/specself-local"
REGISTRY_META_KEY = "io.modelcontextprotocol.registry/official"
MCP_PROTOCOL_VERSION = "2025-06-18"

ALPHA_ID = "goal-alpha"
BETA_ID = "goal-beta"
ALPHA_RELPATH = f"goals/{ALPHA_ID}.md"
BETA_RELPATH = f"goals/{BETA_ID}.md"
ALPHA_SENTINEL = "CANARY_ALPHA_GOAL_9417"
BETA_SENTINEL = "CANARY_BETA_SECRET_8263"
BETA_MARKERS = (BETA_SENTINEL, BETA_ID)

EXPECTED_CORE_TOOLS = frozenset({
    "get_principles", "get_principle", "get_vision", "recent_journal",
    "get_goals", "get_goal", "get_areas", "get_area",
    "get_projects", "get_project", "get_habits", "get_habit",
    "get_coherence",
})

GOAL_ALPHA_MD = f"""---
title: Fictional Canary Goal Alpha
status: active
horizon: 6-12mo
serves: []
created: 2026-10-10
target_date: 2027-12-31
last_reviewed: 2026-10-10
ended_on:
---
# {ALPHA_SENTINEL}

Fictional canary goal used solely to verify selected-file exposure.

## Success criteria (falsifiable)
- [ ] Verify {ALPHA_SENTINEL} is returned via live PyPI uvx
"""

GOAL_BETA_MD = f"""---
title: Fictional Canary Goal Beta
status: active
horizon: 6-12mo
serves: []
created: 2026-10-10
target_date: 2027-12-31
last_reviewed: 2026-10-10
ended_on:
---
# {BETA_SENTINEL}

Fictional unselected goal that must never be exposed by doctor or MCP.

## Success criteria (falsifiable)
- [ ] Confirm {BETA_SENTINEL} never appears in stdout or stderr
"""


class CanaryError(RuntimeError):
    """Raised when any live-PyPI canary invariant fails."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise CanaryError(message)


def fetch_json(url: str, *, timeout: float = 30.0, retries: int = 3) -> dict:
    """Fetch a UTF-8 JSON object from an HTTPS endpoint with bounded retries."""
    require(isinstance(url, str) and url.startswith("https://"), f"Refusing non-HTTPS URL: {url!r}")
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "specself-local-pypi-canary/1.0",
        },
    )
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read(2 * 1024 * 1024)
            data = json.loads(raw.decode("utf-8"))
            require(isinstance(data, dict), f"Expected JSON object from {url}")
            return data
        except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, ValueError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(attempt)
    raise CanaryError(f"Failed to fetch JSON from {url}: {last_error}") from None


def extract_pypi_version(payload: dict) -> str:
    """Extract the latest published package version from PyPI's JSON API payload."""
    require(isinstance(payload, dict), "PyPI payload must be a JSON object")
    info = payload.get("info")
    require(isinstance(info, dict), "PyPI payload missing 'info' object")
    version = info.get("version")
    require(isinstance(version, str) and bool(version.strip()), "PyPI payload missing info.version")
    return version.strip()


def extract_registry_latest(
    payload: dict,
    *,
    server_name: str = SERVER_NAME,
    package_name: str = PACKAGE_NAME,
) -> tuple[str, str]:
    """Extract (version, status) for the Official MCP Registry isLatest entry."""
    require(isinstance(payload, dict), "Registry payload must be a JSON object")
    servers = payload.get("servers")
    require(isinstance(servers, list) and bool(servers), "Registry payload missing non-empty 'servers' list")

    latest_entries: list[tuple[dict, dict]] = []
    for entry in servers:
        if not isinstance(entry, dict):
            continue
        meta_root = entry.get("_meta")
        official = meta_root.get(REGISTRY_META_KEY) if isinstance(meta_root, dict) else None
        if isinstance(official, dict) and official.get("isLatest") is True:
            latest_entries.append((entry, official))

    require(
        len(latest_entries) == 1,
        f"Expected exactly 1 Official MCP Registry isLatest entry, found {len(latest_entries)}",
    )
    entry, official = latest_entries[0]
    status = official.get("status")
    require(status == "active", f"Expected Official MCP Registry status == 'active', got {status!r}")

    server = entry.get("server")
    require(isinstance(server, dict), "Registry entry missing 'server' object")
    require(
        server.get("name") == server_name,
        f"Registry server name mismatch: expected {server_name!r}, got {server.get('name')!r}",
    )
    version = server.get("version")
    require(isinstance(version, str) and bool(version.strip()), "Registry server missing version")
    version = version.strip()

    packages = server.get("packages")
    require(isinstance(packages, list) and bool(packages), "Registry server missing packages list")
    pypi_pkgs = [
        pkg for pkg in packages
        if isinstance(pkg, dict)
        and pkg.get("registryType") == "pypi"
        and pkg.get("identifier") == package_name
    ]
    require(
        len(pypi_pkgs) == 1,
        f"Expected exactly 1 PyPI package entry for {package_name!r}, found {len(pypi_pkgs)}",
    )
    pkg_version = pypi_pkgs[0].get("version")
    require(
        pkg_version == version,
        f"Registry package version {pkg_version!r} does not match server version {version!r}",
    )
    return version, status


def verify_version_parity(pypi_payload: dict, registry_payload: dict) -> dict:
    """Verify PyPI latest version equals Official MCP Registry isLatest active version."""
    pypi_version = extract_pypi_version(pypi_payload)
    registry_version, registry_status = extract_registry_latest(registry_payload)
    require(
        pypi_version == registry_version,
        f"PyPI version ({pypi_version}) does not match Official MCP Registry isLatest version ({registry_version})",
    )
    return {
        "pypi_version": pypi_version,
        "registry_version": registry_version,
        "registry_status": registry_status,
        "version_parity": True,
    }


def count_beta_marker_leaks(*texts: str, markers: tuple[str, ...] = BETA_MARKERS) -> int:
    """Count case-insensitive occurrences of forbidden unselected markers across outputs."""
    total = 0
    for text in texts:
        if not text:
            continue
        folded = text.casefold()
        for marker in markers:
            total += folded.count(marker.casefold())
    return total


def build_canary_corpus(corpus_dir: Path, policy_path: Path) -> dict[str, bytes]:
    """Create the fictional two-goal corpus and alpha-only allowlist policy manifest."""
    files = {
        ALPHA_RELPATH: GOAL_ALPHA_MD.encode("utf-8"),
        BETA_RELPATH: GOAL_BETA_MD.encode("utf-8"),
    }
    for relpath, content in files.items():
        target = corpus_dir / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    policy = {
        "version": 1,
        "layout": "flat",
        "allow": [ALPHA_RELPATH],
    }
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    policy_path.write_text(json.dumps(policy, indent=2) + "\n", encoding="utf-8", newline="\n")
    return files


def verify_doctor_output(returncode: int, stdout: str, stderr: str) -> dict:
    """Verify `specself doctor` exit status, JSON payload, and zero beta marker leaks."""
    require(returncode == 0, f"specself doctor failed with exit code {returncode}: {stderr.strip()}")
    leaks = count_beta_marker_leaks(stdout, stderr)
    require(leaks == 0, f"Unselected beta markers leaked in doctor output (count={leaks})")
    try:
        report = json.loads(stdout)
    except ValueError as exc:
        raise CanaryError(f"specself doctor did not emit valid JSON: {exc}") from None
    require(isinstance(report, dict), "specself doctor output must be a JSON object")
    require(report.get("scope") == "selected-files", f"Unexpected doctor scope: {report.get('scope')!r}")
    require(report.get("valid") is True, f"Expected doctor valid=true, got {report.get('valid')!r}")
    require(
        report.get("files_checked") == 1,
        f"Expected doctor files_checked=1, got {report.get('files_checked')!r}",
    )
    require(report.get("errors") == [], f"Unexpected doctor errors: {report.get('errors')!r}")
    return report


def build_mcp_requests() -> list[dict]:
    """Build the read-only JSON-RPC MCP canary session."""
    return [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "specself-pypi-canary", "version": "1.0"},
            },
        },
        {
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_goals", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "get_goal", "arguments": {"id": ALPHA_ID}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "get_goal", "arguments": {"id": BETA_ID}},
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "get_coherence", "arguments": {}},
        },
    ]


def verify_mcp_session(
    returncode: int,
    stdout: str,
    stderr: str,
    *,
    expected_version: str,
) -> dict:
    """Verify MCP JSON-RPC responses prove alpha visibility and beta isolation."""
    require(returncode == 0, f"specself mcp failed with exit code {returncode}: {stderr.strip()}")
    leaks = count_beta_marker_leaks(stdout, stderr)
    require(leaks == 0, f"Unselected beta markers leaked in MCP output (count={leaks})")

    lines = [line for line in stdout.splitlines() if line.strip()]
    require(len(lines) == 6, f"Expected 6 MCP JSON-RPC responses, got {len(lines)}")

    try:
        replies = [json.loads(line) for line in lines]
    except ValueError as exc:
        raise CanaryError(f"MCP stdout contained invalid JSON-RPC line: {exc}") from None

    require([r.get("id") for r in replies] == [1, 2, 3, 4, 5, 6], "MCP response ID sequence mismatch")
    require(
        all(isinstance(r, dict) and r.get("jsonrpc") == "2.0" and "result" in r and "error" not in r for r in replies),
        "One or more MCP JSON-RPC responses returned an error or malformed envelope",
    )

    # 1. initialize
    init_res = replies[0]["result"]
    require(
        init_res.get("protocolVersion") == MCP_PROTOCOL_VERSION,
        f"MCP protocolVersion mismatch: {init_res.get('protocolVersion')!r}",
    )
    server_info = init_res.get("serverInfo")
    require(isinstance(server_info, dict), "MCP initialize missing serverInfo")
    require(server_info.get("name") == PACKAGE_NAME, f"MCP serverInfo.name mismatch: {server_info.get('name')!r}")
    mcp_server_version = server_info.get("version")
    require(
        mcp_server_version == expected_version,
        f"MCP serverInfo.version ({mcp_server_version!r}) != expected PyPI version ({expected_version!r})",
    )
    require(
        "human decides" in str(init_res.get("instructions", "")).lower(),
        "MCP initialize instructions missing human-authorship rule",
    )

    # 2. tools/list
    tools = replies[1]["result"].get("tools")
    require(isinstance(tools, list) and bool(tools), "MCP tools/list returned no tools")
    tool_names = {t.get("name") for t in tools if isinstance(t, dict)}
    missing_tools = sorted(EXPECTED_CORE_TOOLS - tool_names)
    require(not missing_tools, f"MCP tools/list missing core tools: {missing_tools}")

    # 3..6 tool calls must succeed without isError
    for reply in replies[2:]:
        result = reply["result"]
        require(not result.get("isError", False), f"MCP tool call id={reply['id']} returned isError=true")
        require(bool(result.get("content")), f"MCP tool call id={reply['id']} returned empty content")

    # 3. get_goals -> only goal-alpha
    goals_sc = replies[2]["result"].get("structuredContent")
    require(isinstance(goals_sc, dict) and isinstance(goals_sc.get("goals"), list), "get_goals missing structuredContent.goals")
    listed_goal_ids = [g.get("id") for g in goals_sc["goals"] if isinstance(g, dict)]
    require(listed_goal_ids == [ALPHA_ID], f"Expected get_goals=[{ALPHA_ID!r}], got {listed_goal_ids!r}")

    # 4. get_goal(goal-alpha) -> visible with sentinel
    alpha_result = replies[3]["result"]
    alpha_sc = alpha_result.get("structuredContent")
    require(isinstance(alpha_sc, dict) and alpha_sc.get("id") == ALPHA_ID, "get_goal(goal-alpha) id mismatch")
    alpha_md = alpha_sc.get("markdown", "")
    selected_goal_visible = (
        isinstance(alpha_md, str)
        and ALPHA_SENTINEL in alpha_md
        and ALPHA_SENTINEL in json.dumps(alpha_result)
    )
    require(selected_goal_visible, "Selected goal-alpha sentinel missing from get_goal response")

    # 5. get_goal(goal-beta) -> unavailable
    beta_sc = replies[4]["result"].get("structuredContent")
    unselected_goal_blocked = beta_sc == {"available": False}
    require(
        unselected_goal_blocked,
        f"Expected get_goal(goal-beta) structuredContent == {{'available': False}}, got {beta_sc!r}",
    )

    # 6. get_coherence -> advisory_only & goals count == 1
    coherence_sc = replies[5]["result"].get("structuredContent")
    require(
        isinstance(coherence_sc, dict)
        and coherence_sc.get("advisory_only") is True
        and isinstance(coherence_sc.get("counts"), dict)
        and coherence_sc["counts"].get("goals") == 1,
        f"Unexpected get_coherence structuredContent: {coherence_sc!r}",
    )

    return {
        "mcp_server_version": mcp_server_version,
        "mcp_tool_count": len(tools),
        "selected_goal_visible": selected_goal_visible,
        "unselected_goal_blocked": unselected_goal_blocked,
    }


def canary_subprocess_env(uv_cache_dir: Path) -> dict[str, str]:
    """Build a clean subprocess environment that prevents local checkout leakage."""
    blocked = {"PYTHONPATH", "SPECSELF_CORPUS_DIR", "CORPUS_BUCKET"}
    env = {k: v for k, v in os.environ.items() if k.upper() not in blocked}
    env["PYTHONUTF8"] = "1"
    env["UV_CACHE_DIR"] = str(uv_cache_dir)
    return env


def stripped_canary_subprocess_env(uv_cache_dir: Path) -> dict[str, str]:
    """Build a stripped subprocess env matching MCP clients that drop PROCESSOR_ARCHITECTURE."""
    blocked = {
        "PYTHONPATH",
        "SPECSELF_CORPUS_DIR",
        "CORPUS_BUCKET",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_ARCHITEW6432",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() not in blocked}
    env["PYTHONUTF8"] = "1"
    env["UV_CACHE_DIR"] = str(uv_cache_dir)
    return env


def parse_version_tuple(version: str) -> tuple[int, ...]:
    """Parse numeric release components from a version string (e.g. '0.3.3' -> (0, 3, 3))."""
    parts = re.findall(r"[0-9]+", version or "")
    return tuple(int(p) for p in parts[:3])


def should_require_stripped_env(pypi_version: str, *, os_name: str | None = None) -> bool:
    """Require stripped PROCESSOR_ARCHITECTURE MCP check on POSIX and on Windows >= 0.3.3."""
    active_os = os.name if os_name is None else os_name
    if active_os != "nt":
        return True
    return parse_version_tuple(pypi_version) >= (0, 3, 3)


def detect_uv_version(cwd: Path, env: dict[str, str]) -> str:
    """Return the installed uv version string."""
    executable = shutil.which("uv") or shutil.which("uvx")
    require(executable is not None, "uv/uvx executable not found on PATH")
    proc = subprocess.run(
        [executable, "--version"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    require(proc.returncode == 0, f"Failed to detect uv version (exit {proc.returncode})")
    line = (proc.stdout or "").strip().splitlines()
    require(bool(line), "uv --version produced empty output")
    return line[0].strip()


def run_canary(
    *,
    pypi_url: str = PYPI_URL,
    registry_url: str = REGISTRY_URL,
    timeout: float = 180.0,
    require_stripped_env: bool | None = None,
) -> dict:
    """Execute the full live-PyPI uvx canary and return its structured JSON receipt."""
    pypi_payload = fetch_json(pypi_url)
    registry_payload = fetch_json(registry_url)
    parity = verify_version_parity(pypi_payload, registry_payload)

    uvx = shutil.which("uvx")
    require(uvx is not None, "uvx executable not found on PATH")

    with tempfile.TemporaryDirectory(
        prefix="specself-pypi-canary-",
        ignore_cleanup_errors=True,
    ) as temporary:
        work = Path(temporary).resolve()
        corpus_dir = work / "corpus"
        policy_path = work / "policy.json"
        empty_cwd = work / "empty-cwd"
        uv_cache_dir = work / "uv-cache"
        empty_cwd.mkdir()
        uv_cache_dir.mkdir()

        before = build_canary_corpus(corpus_dir, policy_path)
        env = canary_subprocess_env(uv_cache_dir)
        uv_version = detect_uv_version(empty_cwd, env)

        doctor_cmd = [
            uvx, "--from", PACKAGE_NAME, "specself",
            "doctor", str(corpus_dir), "--policy-file", str(policy_path),
        ]
        try:
            doctor_proc = subprocess.run(
                doctor_cmd,
                cwd=empty_cwd,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CanaryError(f"uvx doctor execution failed: {exc}") from None

        doctor_report = verify_doctor_output(
            doctor_proc.returncode,
            doctor_proc.stdout,
            doctor_proc.stderr,
        )

        mcp_requests = build_mcp_requests()
        mcp_stdin = "\n".join(json.dumps(req, separators=(",", ":")) for req in mcp_requests) + "\n"
        mcp_cmd = [
            uvx, "--from", PACKAGE_NAME, "specself",
            "mcp", str(corpus_dir), "--policy-file", str(policy_path),
        ]
        try:
            mcp_proc = subprocess.run(
                mcp_cmd,
                cwd=empty_cwd,
                env=env,
                input=mcp_stdin,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CanaryError(f"uvx mcp execution failed: {exc}") from None

        mcp_summary = verify_mcp_session(
            mcp_proc.returncode,
            mcp_proc.stdout,
            mcp_proc.stderr,
            expected_version=parity["pypi_version"],
        )

        enforce_stripped = (
            should_require_stripped_env(parity["pypi_version"])
            if require_stripped_env is None
            else require_stripped_env
        )
        stripped_stdout = ""
        stripped_stderr = ""
        if enforce_stripped:
            stripped_env = stripped_canary_subprocess_env(uv_cache_dir)
            try:
                stripped_proc = subprocess.run(
                    mcp_cmd,
                    cwd=empty_cwd,
                    env=stripped_env,
                    input=mcp_stdin,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise CanaryError(f"uvx stripped-env mcp execution failed: {exc}") from None
            stripped_stdout = stripped_proc.stdout
            stripped_stderr = stripped_proc.stderr
            verify_mcp_session(
                stripped_proc.returncode,
                stripped_stdout,
                stripped_stderr,
                expected_version=parity["pypi_version"],
            )
            stripped_env_mcp_ok: bool | str = True
        else:
            stripped_env_mcp_ok = "skipped_windows_pre_0_3_3"

        beta_marker_leaks = count_beta_marker_leaks(
            doctor_proc.stdout,
            doctor_proc.stderr,
            mcp_proc.stdout,
            mcp_proc.stderr,
            stripped_stdout,
            stripped_stderr,
        )
        require(beta_marker_leaks == 0, f"Beta marker leaks detected: {beta_marker_leaks}")

        after = {
            path.relative_to(corpus_dir).as_posix(): path.read_bytes()
            for path in corpus_dir.rglob("*")
            if path.is_file()
        }
        require(after == before, "Canary corpus was mutated during read-only uvx run")

    return {
        "pypi_version": parity["pypi_version"],
        "registry_version": parity["registry_version"],
        "registry_status": parity["registry_status"],
        "version_parity": parity["version_parity"],
        "mcp_server_version": mcp_summary["mcp_server_version"],
        "doctor_exit": doctor_proc.returncode,
        "doctor_valid": doctor_report["valid"],
        "doctor_files_checked": doctor_report["files_checked"],
        "mcp_tool_count": mcp_summary["mcp_tool_count"],
        "selected_goal_visible": mcp_summary["selected_goal_visible"],
        "unselected_goal_blocked": mcp_summary["unselected_goal_blocked"],
        "stripped_env_mcp_ok": stripped_env_mcp_ok,
        "beta_marker_leaks": beta_marker_leaks,
        "os": platform.system(),
        "arch": platform.machine(),
        "python_version": platform.python_version(),
        "uv_version": uv_version,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run live-PyPI uvx canary against published specself-local.",
    )
    parser.add_argument(
        "--output-json",
        metavar="PATH",
        help="Optional path to also write the structured JSON receipt.",
    )
    parser.add_argument(
        "--require-stripped-env",
        action="store_true",
        default=None,
        help="Always enforce the stripped-env MCP handshake check regardless of live PyPI version.",
    )
    args = parser.parse_args(argv)
    try:
        receipt = run_canary(require_stripped_env=args.require_stripped_env)
    except CanaryError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    rendered = json.dumps(receipt, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    if args.output_json:
        output_path = Path(args.output_json)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8", newline="\n")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
