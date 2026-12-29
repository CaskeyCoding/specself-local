"""Explicit local CLI. Initialization creates only empty structure and templates."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import ctypes
import json
import ntpath
import os
from pathlib import Path
import stat
import sys

try:
    from . import confined
    from .corpus import CorpusError, CorpusReader, ExposurePolicy, load_policy_file
    from .setup import (
        SetupError,
        VALID_CLIENTS,
        VALID_LAUNCHERS,
        format_setup_output,
        run_setup,
    )
    from ._vendor.kit_validate import DOMAIN_ENUM
except ImportError:  # Support the old script entry point with explicit arguments.
    import confined
    from corpus import CorpusError, CorpusReader, ExposurePolicy, load_policy_file
    from setup import (
        SetupError,
        VALID_CLIENTS,
        VALID_LAUNCHERS,
        format_setup_output,
        run_setup,
    )
    from _vendor.kit_validate import DOMAIN_ENUM

TEMPLATES = ("principle.md", "vision.md", "journal-entry.md")
_STARTER_EXTRA_DIRS = ("goals", "areas", "projects", "habits")


class InitError(ValueError):
    """Content-free initialization failure."""

    def __init__(self, message: str = "initialization refused or failed safely.", *, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


class _WindowsInit(confined._Windows):
    """Exclusive creation returns the same handle we inspect and retain.

    NtCreateFile FILE_CREATE creates directories atomically with an open handle;
    mkdir followed by an unrelated open cannot prove ownership under substitution.
    All handles share neither writing nor deletion, blocking reparse mutation too.
    Failure cleanup uses the creation handles, never a name-based recursive delete.
    """

    def __init__(self, handles):
        super().__init__(handles)
        from ctypes import wintypes as w

        class UnicodeString(ctypes.Structure):
            _fields_ = [("length", w.USHORT), ("maximum", w.USHORT),
                        ("buffer", w.LPWSTR)]

        class ObjectAttributes(ctypes.Structure):
            _fields_ = [("length", w.ULONG), ("root", w.HANDLE),
                        ("name", ctypes.POINTER(UnicodeString)), ("attributes", w.ULONG),
                        ("security", ctypes.c_void_p), ("quality", ctypes.c_void_p)]

        class IOStatus(ctypes.Structure):
            _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]

        self.UnicodeString, self.ObjectAttributes, self.IOStatus = UnicodeString, ObjectAttributes, IOStatus
        self.ntcreate = ctypes.WinDLL("ntdll").NtCreateFile
        self.ntcreate.argtypes = [ctypes.POINTER(w.HANDLE), w.DWORD,
                                 ctypes.POINTER(ObjectAttributes), ctypes.POINTER(IOStatus),
                                 ctypes.c_void_p, w.DWORD, w.DWORD, w.DWORD, w.DWORD,
                                 ctypes.c_void_p, w.DWORD]
        self.ntcreate.restype = w.LONG
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.write_file = kernel.WriteFile
        self.write_file.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD,
                                    ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        self.write_file.restype = w.BOOL
        self.set_info = kernel.SetFileInformationByHandle
        self.set_info.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        self.set_info.restype = w.BOOL
        self.created = []
        self.closed = set()

    def _close_created(self, handle):
        if handle not in self.closed:
            self.close(handle)
            self.closed.add(handle)

    def create_entry(self, path, directory):
        from ctypes import wintypes as w
        self.check_dirs()
        # Every ancestor was inspected and is still held without delete sharing.
        name_text = "\\??\\" + path
        buffer = ctypes.create_unicode_buffer(name_text)
        length = len(name_text.encode("utf-16-le"))
        if length > 65532:
            raise InitError()
        name = self.UnicodeString(length, length + 2, ctypes.cast(buffer, w.LPWSTR))
        attributes = self.ObjectAttributes(ctypes.sizeof(self.ObjectAttributes), None,
                                            ctypes.pointer(name), 0x40, None, None)
        handle, status = w.HANDLE(), self.IOStatus()
        # DELETE permits cleanup through this exact handle, never through a path.
        access = 0x10000 | 0x100000 | 0x80 | (1 if directory else 0x40000000)
        result = self.ntcreate(ctypes.byref(handle), access, ctypes.byref(attributes),
                               ctypes.byref(status), None, 0x80, 1,
                               2, 0x00200000 | 0x20 | (1 if directory else 0x40), None, 0)
        if result < 0:
            if result & 0xFFFFFFFF == 0xC0000035:
                raise FileExistsError()
            raise InitError()
        value = handle.value
        self.handles.callback(self._close_created, value)
        self.created.append((value, path, directory))
        state = self._inspect(value, path, directory)
        if directory:
            self.dirs[path] = (value, state.identity)
        return value

    def write(self, handle, data):
        offset = 0
        while offset < len(data):
            chunk = data[offset:offset + 65536]
            buffer = ctypes.create_string_buffer(chunk)
            written = ctypes.c_ulong()
            if (not self.write_file(handle, buffer, len(chunk), ctypes.byref(written), None)
                    or not 0 < written.value <= len(chunk)):
                raise InitError()
            offset += written.value

    def rollback(self):
        # The handles identify exactly our entries even during a failed operation.
        # A nonempty directory (including a concurrently added foreign file) stays.
        for handle, path, directory in reversed(self.created):
            try:
                self._inspect(handle, path, directory)
                delete = ctypes.c_ubyte(1)
                self.set_info(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete))
            except Exception:
                pass
            finally:
                self._close_created(handle)


class _PosixInit(confined._Posix):
    """Confined POSIX creation anchored on O_NOFOLLOW directory descriptors.

    Every directory and template file is created relative to a verified parent
    dir_fd (mkdirat / openat with O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC).
    Rollback verifies that each descriptor and its directory entry still share
    the exact created inode identity before unlinking/removing via dir_fd;
    nonempty directories and foreign entries are never overwritten or removed.
    """

    def __init__(self, handles):
        super().__init__(handles)
        if (os.mkdir not in os.supports_dir_fd
                or os.unlink not in os.supports_dir_fd
                or os.rmdir not in os.supports_dir_fd
                or os.listdir not in os.supports_fd):
            raise InitError("POSIX directory-descriptor operations are unavailable.")
        self.created = []

    def create_dir(self, parent_fd, name):
        self.check_dirs()
        os.mkdir(name, 0o755, dir_fd=parent_fd)
        fd = self._dir(parent_fd, name)
        identity = self._identity(os.fstat(fd))
        self.created.append((parent_fd, name, fd, True, identity))
        return fd

    def open_existing_dir(self, parent_fd, name):
        self.check_dirs()
        return self._dir(parent_fd, name)

    def create_file(self, parent_fd, name):
        self.check_dirs()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = self._hold(os.open(name, flags, 0o644, dir_fd=parent_fd))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise InitError()
        identity = self._identity(info)
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if self._identity(named) != identity or named.st_nlink != 1:
            raise InitError()
        self.created.append((parent_fd, name, fd, False, identity))
        return fd, identity

    def write(self, fd, data):
        view = memoryview(data)
        offset = 0
        while offset < len(data):
            written = os.write(fd, view[offset:offset + 65536])
            if written <= 0:
                raise InitError()
            offset += written

    def verify_file(self, parent_fd, name, fd, identity, expected_size):
        info = os.fstat(fd)
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (self._identity(info) != identity or self._identity(named) != identity
                or info.st_nlink != 1 or named.st_nlink != 1 or info.st_size != expected_size):
            raise InitError()

    def rollback(self):
        for parent_fd, name, fd, is_dir, identity in reversed(self.created):
            try:
                if (self._identity(os.fstat(fd)) == identity
                        and self._identity(os.stat(name, dir_fd=parent_fd, follow_symlinks=False)) == identity):
                    if is_dir:
                        os.rmdir(name, dir_fd=parent_fd)
                    else:
                        os.unlink(name, dir_fd=parent_fd)
            except OSError:
                pass


def _bad_component(part):
    return (part == ".." or part.endswith((".", " "))
            or ":" in part or part.split(".")[0].lower() in confined._RESERVED)


def _init_root(root):
    if not isinstance(root, str) or not root or "\x00" in root or len(root) > 30000:
        raise InitError()
    root = root.replace("/", "\\")
    drive, tail = ntpath.splitdrive(root)
    if root.startswith("\\\\") or (drive and not tail.startswith("\\")):
        raise InitError()
    for part in tail.split("\\"):
        if part and part != "." and _bad_component(part):
            raise InitError()
    absolute = ntpath.abspath(root)
    parent, name = ntpath.split(absolute.rstrip("\\"))
    if not parent or not name or name.endswith(":"):
        raise InitError()
    return parent, ntpath.join(parent, name)


def _init_root_posix(root):
    if not isinstance(root, str) or not root or "\x00" in root or len(root) > 4096:
        raise InitError()
    if root.startswith("//"):
        raise InitError()
    for part in root.split("/"):
        if part and part != "." and _bad_component(part):
            raise InitError()
    absolute = os.path.abspath(root)
    parent, name = os.path.split(absolute.rstrip("/"))
    if not parent or not name or _bad_component(name):
        raise InitError()
    return parent, name


def _init_windows(root, templates, layout):
    parent, root = _init_root(root)
    with ExitStack() as handles:
        creator = _WindowsInit(handles)
        try:
            creator.prepare(parent)
        except confined.ConfinedError as exc:
            raise InitError(str(exc), hint=exc.hint) from None
        root = ntpath.join(creator.root, ntpath.basename(root))
        try:
            try:
                creator.create_entry(root, True)
            except FileExistsError:
                _, root = creator._open_root_dir(root)
            if os.listdir(root):
                raise InitError("destination directory must be absent or empty.")
            expected = {}
            if layout == "starter":
                expected[root] = {"your-life", "templates"}
                corpus_dir = ntpath.join(root, "your-life")
                creator.create_entry(corpus_dir, True)
                expected[corpus_dir] = {"principles", "journal", *_STARTER_EXTRA_DIRS}
            else:
                expected[root] = {"principles", "journal", "templates"}
                corpus_dir = root
            principles = ntpath.join(corpus_dir, "principles")
            creator.create_entry(principles, True)
            expected[principles] = set(DOMAIN_ENUM)
            for domain in sorted(DOMAIN_ENUM):
                path = ntpath.join(principles, domain)
                creator.create_entry(path, True)
                expected[path] = set()
            journal = ntpath.join(corpus_dir, "journal")
            creator.create_entry(journal, True)
            expected[journal] = set()
            if layout == "starter":
                for extra in _STARTER_EXTRA_DIRS:
                    path = ntpath.join(corpus_dir, extra)
                    creator.create_entry(path, True)
                    expected[path] = set()
            template_dir = ntpath.join(root, "templates")
            creator.create_entry(template_dir, True)
            expected[template_dir] = set(TEMPLATES)
            for name in TEMPLATES:
                path = ntpath.join(template_dir, name)
                handle = creator.create_entry(path, False)
                creator.write(handle, templates[name])
                creator._inspect(handle, path, False)
            creator.check_dirs()
            if any(set(os.listdir(path)) != names for path, names in expected.items()):
                raise InitError()
        except InitError:
            creator.rollback()
            raise
        except confined.ConfinedError as exc:
            creator.rollback()
            raise InitError(str(exc), hint=exc.hint) from None
        except Exception:
            creator.rollback()
            raise InitError() from None


def _init_posix(root, templates, layout):
    parent, name = _init_root_posix(root)
    with ExitStack() as handles:
        creator = _PosixInit(handles)
        try:
            creator.prepare(parent)
        except confined.ConfinedError as exc:
            raise InitError(str(exc), hint=exc.hint) from None
        parent_fd = creator.dirs[()]
        try:
            try:
                root_fd = creator.create_dir(parent_fd, name)
            except FileExistsError:
                root_fd = creator.open_existing_dir(parent_fd, name)
            if os.listdir(root_fd):
                raise InitError("destination directory must be absent or empty.")
            expected = {}
            if layout == "starter":
                expected[root_fd] = {"your-life", "templates"}
                corpus_fd = creator.create_dir(root_fd, "your-life")
                expected[corpus_fd] = {"principles", "journal", *_STARTER_EXTRA_DIRS}
            else:
                expected[root_fd] = {"principles", "journal", "templates"}
                corpus_fd = root_fd
            principles_fd = creator.create_dir(corpus_fd, "principles")
            expected[principles_fd] = set(DOMAIN_ENUM)
            for domain in sorted(DOMAIN_ENUM):
                domain_fd = creator.create_dir(principles_fd, domain)
                expected[domain_fd] = set()
            journal_fd = creator.create_dir(corpus_fd, "journal")
            expected[journal_fd] = set()
            if layout == "starter":
                for extra in _STARTER_EXTRA_DIRS:
                    extra_fd = creator.create_dir(corpus_fd, extra)
                    expected[extra_fd] = set()
            template_fd = creator.create_dir(root_fd, "templates")
            expected[template_fd] = set(TEMPLATES)
            for tname in TEMPLATES:
                file_fd, identity = creator.create_file(template_fd, tname)
                creator.write(file_fd, templates[tname])
                creator.verify_file(template_fd, tname, file_fd, identity, len(templates[tname]))
            creator.check_dirs()
            if any(set(os.listdir(fd)) != names for fd, names in expected.items()):
                raise InitError()
        except InitError:
            creator.rollback()
            raise
        except confined.ConfinedError as exc:
            creator.rollback()
            raise InitError(str(exc), hint=exc.hint) from None
        except Exception:
            creator.rollback()
            raise InitError() from None


def init_corpus(root, *, layout="flat"):
    if layout not in ("flat", "starter"):
        raise InitError("layout must be flat or starter.")
    backend = confined._platform()
    if backend not in ("windows", "posix"):
        raise InitError("unsupported platform for confined initialization.")
    templates_root = Path(__file__).resolve().parent / "_vendor" / "templates"
    try:
        templates = confined.read_selected(templates_root, list(TEMPLATES))
    except confined.ConfinedError as exc:
        raise InitError(str(exc), hint=exc.hint) from None
    if backend == "windows":
        _init_windows(root, templates, layout)
    else:
        _init_posix(root, templates, layout)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default error can echo arbitrary caller-supplied paths.
        self.exit(2, "specself: invalid arguments. Use init ROOT [--layout flat|starter], "
                  "setup --corpus ROOT --select PATTERN [--client codex|claude-code|cursor] [--write], "
                  "doctor ROOT [--policy-file FILE | --allow RELPATH], "
                  "or mcp ROOT [--policy-file FILE | --allow RELPATH]. "
                  "Ambient/cloud sources are unsupported.\n")


def _parser():
    parser = _Parser(prog="specself", description="Explicitly selected local Markdown; no cloud or ambient defaults.")
    commands = parser.add_subparsers(dest="command", required=True)
    init_cmd = commands.add_parser("init", help="Create empty structure and unchanged templates.")
    init_cmd.add_argument("root")
    init_cmd.add_argument("--layout", choices=("flat", "starter"), default="flat")
    setup_cmd = commands.add_parser(
        "setup",
        help="Generate an explicit allowlist policy and MCP client configuration (dry-run by default).",
    )
    setup_cmd.add_argument("root", nargs="?", default=None, help="Explicit local corpus directory.")
    setup_cmd.add_argument("--corpus", default=None, metavar="PATH", help="Explicit local corpus directory.")
    setup_cmd.add_argument(
        "--select",
        "--allow",
        dest="select",
        action="append",
        default=[],
        metavar="PATTERN",
        help="Explicit relative path, unique Markdown filename, or glob pattern to allow (repeatable).",
    )
    setup_cmd.add_argument("--policy-file", default=None, metavar="PATH", help="Policy manifest path.")
    setup_cmd.add_argument("--client", choices=VALID_CLIENTS, default="generic", help="Target MCP client format.")
    setup_cmd.add_argument("--launcher", choices=VALID_LAUNCHERS, default="uvx", help="MCP server launcher.")
    setup_cmd.add_argument("--specself-bin", default=None, metavar="PATH", help="Explicit specself executable path.")
    setup_cmd.add_argument("--server-name", default="specself", help="MCP server name in client config.")
    setup_cmd.add_argument("--layout", choices=("auto", "flat", "starter"), default="auto")
    setup_cmd.add_argument("--journal-days", type=int, default=None, metavar="DAYS")
    setup_cmd.add_argument("--journal-since", default=None, metavar="YYYY-MM-DD")
    setup_cmd.add_argument("--write", action="store_true", help="Write the generated policy (and --config-file if set).")
    setup_cmd.add_argument("--force", action="store_true", help="Allow overwriting an existing file with --write.")
    setup_cmd.add_argument("--config-file", default=None, metavar="PATH", help="Optional client config file path for --write.")
    setup_cmd.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON output.")
    for command in ("doctor", "mcp"):
        child = commands.add_parser(command)
        child.add_argument("root")
        child.add_argument("--allow", action="append", default=[], metavar="RELPATH")
        child.add_argument("--policy-file", metavar="PATH")
        child.add_argument("--journal-since", metavar="YYYY-MM-DD")
        child.add_argument("--journal-days", type=int, metavar="DAYS")
        child.add_argument("--layout", choices=("auto", "flat", "starter"), default=None)
    return parser


def _invalid_snapshot(message="Selected snapshot could not be validated safely.", hint=None):
    return {
        "scope": "selected-files",
        "valid": False,
        "files_checked": 0,
        "errors": [message],
        "warnings": [hint] if hint else [],
    }


def _resolve_options(args, parser):
    if args.journal_since is not None and args.journal_days is not None:
        parser.error("Cannot specify both --journal-since and --journal-days")
    manifest = load_policy_file(args.policy_file) if args.policy_file else None
    allow = (list(manifest.allow) if manifest else []) + list(args.allow)
    layout = args.layout or (manifest.layout if manifest and manifest.layout else "auto")
    if args.journal_since is not None:
        journal_since, journal_days = args.journal_since, None
    elif args.journal_days is not None:
        journal_since, journal_days = None, args.journal_days
    elif manifest is not None:
        journal_since, journal_days = manifest.journal_since, manifest.journal_days
    else:
        journal_since, journal_days = None, None
    return allow, journal_since, journal_days, layout


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "init":
        try:
            init_corpus(args.root, layout=args.layout)
        except InitError as exc:
            print(f"specself: {exc}", file=sys.stderr)
            if exc.hint:
                print(f"specself: hint: {exc.hint}", file=sys.stderr)
            return 1
        except Exception:
            print("specself: initialization refused or failed safely.", file=sys.stderr)
            return 1
        print(json.dumps({"created": True, "corpus_files": 0}))
        return 0
    if args.command == "setup":
        if args.root is not None and args.corpus is not None:
            parser.error("Specify either positional ROOT or --corpus, not both")
        corpus_path = args.corpus if args.corpus is not None else args.root
        if not corpus_path:
            parser.error("Explicit corpus root required")
        try:
            result = run_setup(
                corpus=corpus_path,
                select=args.select,
                policy_file=args.policy_file,
                client=args.client,
                launcher=args.launcher,
                specself_bin=args.specself_bin,
                server_name=args.server_name,
                layout=args.layout,
                journal_days=args.journal_days,
                journal_since=args.journal_since,
                write=args.write,
                force=args.force,
                config_file=args.config_file,
            )
        except SetupError as exc:
            print(f"specself: {exc}", file=sys.stderr)
            if exc.hint:
                print(f"specself: hint: {exc.hint}", file=sys.stderr)
            return 1
        except Exception:
            print("specself: setup could not complete safely.", file=sys.stderr)
            return 1
        sys.stdout.write(format_setup_output(result, as_json=args.as_json))
        return 0
    if args.command == "doctor" and not args.allow and not args.policy_file:
        parser.error("Explicit selection required")
    try:
        allow, journal_since, journal_days, layout = _resolve_options(args, parser)
        if args.command == "doctor" and not allow:
            parser.error("Explicit selection required")
        policy = ExposurePolicy(allow, journal_since, journal_days=journal_days)
        reader = CorpusReader(args.root, policy, layout=layout)
        report = reader.validate_snapshot()
        if args.command == "doctor":
            print(json.dumps(report, ensure_ascii=True, allow_nan=False))
            return 0 if report["valid"] else 1
        if not report["valid"]:
            print("specself: selected snapshot failed validation:", file=sys.stderr)
            for err in report["errors"]:
                print(f"  - {err}", file=sys.stderr)
            print("specself: run `specself doctor` for full JSON diagnostics.", file=sys.stderr)
            return 1
        if __package__:
            from . import tools_corpus
            from .stdio_server import serve
        else:
            import tools_corpus
            from stdio_server import serve
        tools_corpus.set_reader(reader)
        try:
            return serve()
        finally:
            tools_corpus.set_reader(None)
    except CorpusError as exc:
        if args.command == "doctor":
            print(json.dumps(_invalid_snapshot(str(exc), exc.hint), ensure_ascii=True, allow_nan=False))
        else:
            print(f"specself: {exc}", file=sys.stderr)
            if exc.hint:
                print(f"specself: hint: {exc.hint}", file=sys.stderr)
        return 1
    except Exception:
        if args.command == "doctor":
            print(json.dumps(_invalid_snapshot()))
        else:
            print("specself: local session could not run safely.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
