"""specself-local: local, read-only SpecSelf corpus CLI and MCP server."""

__version__ = "0.3.3"


def __getattr__(name):
    # Setuptools calls this only while building. Normal runtime imports remain
    # standard-library-only. An explicit module list also excludes legacy smoke
    # scripts, which setuptools otherwise copies into wheels as package modules.
    if name != "PublicBuild":
        raise AttributeError(name)
    from setuptools.command.build_py import build_py

    class PublicBuild(build_py):
        def find_package_modules(self, package, package_dir):
            allowed = {
                "specself": {"__init__", "__main__", "cli", "confined", "corpus",
                             "setup", "snapshot", "tools_corpus", "mcp_server", "stdio_server"},
                "specself._vendor": {"__init__", "kit_validate"},
            }
            return [entry for entry in super().find_package_modules(package, package_dir)
                    if entry[1] in allowed.get(package, set())]

    return PublicBuild
