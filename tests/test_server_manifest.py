"""Official MCP Registry server.json manifest and PyPI ownership marker tests."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tomllib
from urllib.parse import urlparse
import zipfile

import server
from server import mcp_server

REPO = Path(__file__).resolve().parents[1]
EXPECTED_SCHEMA = "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json"
EXPECTED_NAME = "ai.specself/specself-local"
EXPECTED_MARKER = f"mcp-name: {EXPECTED_NAME}"
EXPECTED_CLASSIFIERS = (
    "Programming Language :: Python :: 3",
    "Programming Language :: Python :: 3.11",
    "Programming Language :: Python :: 3.12",
    "Programming Language :: Python :: 3.13",
)
VALID_FORMATS = {"string", "number", "boolean", "filepath"}
VALID_ICON_MIMES = {"image/png", "image/jpeg", "image/jpg", "image/svg+xml", "image/webp"}


def load_manifest() -> dict:
    return json.loads((REPO / "server.json").read_text(encoding="utf-8"))


def load_pyproject_version() -> str:
    data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]["version"]


def test_server_json_conforms_to_2025_12_11_registry_schema():
    raw = (REPO / "server.json").read_text(encoding="utf-8")
    assert "app.specself.com" not in raw.lower()
    assert "specself-mcp" not in raw.lower()

    manifest = json.loads(raw)
    version = load_pyproject_version()
    assert version == server.__version__ == mcp_server.SERVER_INFO["version"]

    assert manifest["$schema"] == EXPECTED_SCHEMA
    assert manifest["name"] == EXPECTED_NAME
    assert 3 <= len(manifest["name"]) <= 200
    assert re.fullmatch(r"[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+", manifest["name"])

    assert manifest["title"] == "SpecSelf Local"
    assert 1 <= len(manifest["title"]) <= 100

    description = manifest["description"]
    assert isinstance(description, str) and 1 <= len(description) <= 100

    assert manifest["version"] == version
    assert manifest["version"] != "latest"
    assert not any(tok in manifest["version"] for tok in ("^", "~", ">", "<", "*", "x"))

    assert manifest["websiteUrl"] == "https://specself.ai/"

    repo = manifest["repository"]
    assert repo["url"] == "https://github.com/CaskeyCoding/specself-local"
    assert repo["source"] == "github"
    if "id" in repo:
        assert isinstance(repo["id"], str) and repo["id"].isdigit()

    icons = manifest.get("icons", [])
    assert len(icons) >= 1
    for icon in icons:
        assert icon["src"].startswith("https://") and len(icon["src"]) <= 255
        assert "app.specself.com" not in icon["src"].lower()
        if "mimeType" in icon:
            assert icon["mimeType"] in VALID_ICON_MIMES
        if "sizes" in icon:
            assert isinstance(icon["sizes"], list) and icon["sizes"]
            for size in icon["sizes"]:
                assert re.fullmatch(r"(\d+x\d+|any)", size)

    packages = manifest["packages"]
    assert isinstance(packages, list) and len(packages) == 1
    pkg = packages[0]
    assert pkg["registryType"] == "pypi"
    assert pkg["registryBaseUrl"] == "https://pypi.org"
    assert pkg["identifier"] == "specself-local"
    assert pkg["version"] == version
    assert pkg["transport"] == {"type": "stdio"}
    if "runtimeHint" in pkg:
        assert isinstance(pkg["runtimeHint"], str) and pkg["runtimeHint"]

    args = pkg.get("packageArguments", [])
    assert isinstance(args, list) and len(args) >= 2
    assert args[0]["type"] == "positional" and args[0].get("value") == "mcp"
    for arg in args:
        arg_type = arg["type"]
        assert arg_type in {"positional", "named"}
        if arg_type == "positional":
            assert "value" in arg or "valueHint" in arg
        else:
            assert isinstance(arg.get("name"), str) and arg["name"].startswith("-")
        if "format" in arg:
            assert arg["format"] in VALID_FORMATS
        for flag in ("isRequired", "isRepeated", "isSecret"):
            if flag in arg:
                assert isinstance(arg[flag], bool)


def test_readme_contains_exact_mcp_name_ownership_marker():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "app.specself.com" not in readme.lower()
    pattern = re.compile(r"mcp-name:\s*ai\.specself/specself-local(?=$|\s|<|-->)", re.MULTILINE)
    assert pattern.search(readme), f"README.md must contain exact '{EXPECTED_MARKER}' with a valid boundary"
    top_30 = "\n".join(readme.splitlines()[:30])
    assert len(re.findall(r"\[!\[[^\]]+\]\([^)]+\)\]\([^)]+\)", top_30)) == 10
    assert "https://registry.modelcontextprotocol.io/v0.1/servers/ai.specself%2Fspecself-local/versions/latest" in top_30
    assert "versions/0.3.1" not in readme
    assert "[![SpecSelf Local MCP server](https://mcprush.com/badge/specself-local-mcp/card.svg)](https://toolindex.org/tools/specself-local)" in top_30

    # Extract the GitHub/Camo + PyPI badge image proxy disclosure blockquote.
    blocks: list[str] = []
    current: list[str] = []
    for line in readme.splitlines():
        if line.startswith(">"):
            current.append(line)
        elif current:
            blocks.append("\n".join(current))
            current = []
    if current:
        blocks.append("\n".join(current))
    disclosure_blocks = [b for b in blocks if "Camo" in b and "PyPI" in b]
    assert len(disclosure_blocks) == 1, "README.md must contain a GitHub/Camo and PyPI image proxy disclosure blockquote"
    disclosure = disclosure_blocks[0]

    expected_hosts = {
        "github.com",
        "img.shields.io",
        "toolindex.org",
        "mcprush.com",
        "mcp-index.tensorblock.co",
    }
    md_image_urls = re.findall(r"!\[[^\]]*\]\((https?://[^)\s]+)\)", readme)
    html_image_urls = re.findall(
        r"""<img\b[^>]*\bsrc=["'](https?://[^"'\s]+)["']""",
        readme,
        re.IGNORECASE,
    )
    extracted_hosts = {
        (urlparse(url).hostname or "").lower()
        for url in (*md_image_urls, *html_image_urls)
    }
    assert extracted_hosts and "" not in extracted_hosts
    assert extracted_hosts == expected_hosts
    undisclosed = sorted(host for host in extracted_hosts if f"`{host}`" not in disclosure)
    assert not undisclosed, f"README.md image proxy disclosure omits external image hosts: {undisclosed}"
    for host in sorted(expected_hosts):
        assert f"`{host}`" in disclosure
    assert "Camo" in disclosure and "PyPI" in disclosure


def test_pyproject_project_urls_and_readme_directory_links():
    data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    urls = data["project"]["urls"]
    expected_urls = {
        "Homepage": "https://specself.ai",
        "Documentation": "https://specself.ai/start",
        "Starter": "https://github.com/CaskeyCoding/specself-starter",
        "Repository": "https://github.com/CaskeyCoding/specself-local",
        "Registry": "https://registry.modelcontextprotocol.io/v0.1/servers/ai.specself%2Fspecself-local/versions/latest",
        "Author": "https://ericcaskey.com",
    }
    assert urls == expected_urls

    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "https://glama.ai/mcp/servers/CaskeyCoding/specself-local" in readme
    assert "https://mcptry.com/servers/ai.specself/specself-local" in readme


def test_built_distributions_preserve_mcp_name_marker_in_metadata(tmp_path):
    version = load_pyproject_version()
    outdir = tmp_path / "dist"
    subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--sdist", "--wheel", "--outdir", str(outdir), str(REPO)],
        check=True,
        capture_output=True,
    )
    wheel = outdir / f"specself_local-{version}-py3-none-any.whl"
    sdist = outdir / f"specself_local-{version}.tar.gz"
    assert wheel.is_file() and sdist.is_file()

    expected_project_urls = (
        "Project-URL: Homepage, https://specself.ai",
        "Project-URL: Documentation, https://specself.ai/start",
        "Project-URL: Starter, https://github.com/CaskeyCoding/specself-starter",
        "Project-URL: Repository, https://github.com/CaskeyCoding/specself-local",
        "Project-URL: Registry, https://registry.modelcontextprotocol.io/v0.1/servers/ai.specself%2Fspecself-local/versions/latest",
        "Project-URL: Author, https://ericcaskey.com",
    )

    with zipfile.ZipFile(wheel) as archive:
        metadata = archive.read(f"specself_local-{version}.dist-info/METADATA").decode("utf-8")
    assert EXPECTED_MARKER in metadata
    for classifier in EXPECTED_CLASSIFIERS:
        assert f"Classifier: {classifier}" in metadata
    for header in expected_project_urls:
        assert header in metadata

    with tarfile.open(sdist, "r:gz") as archive:
        pkg_info = archive.extractfile(f"specself_local-{version}/PKG-INFO").read().decode("utf-8")
        bundled_server_json = archive.extractfile(f"specself_local-{version}/server.json").read().decode("utf-8")
    assert EXPECTED_MARKER in pkg_info
    for classifier in EXPECTED_CLASSIFIERS:
        assert f"Classifier: {classifier}" in pkg_info
    for header in expected_project_urls:
        assert header in pkg_info
    assert json.loads(bundled_server_json)["name"] == EXPECTED_NAME
