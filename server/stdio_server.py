"""UTF-8 newline JSON transport. No environment-selected corpus or network."""
from __future__ import annotations

import json
import math
import sys

try:
    from .mcp_server import Session, _error, encode_response
except ImportError:
    from mcp_server import Session, _error, encode_response

MAX_INPUT_BYTES = 128 * 1024


def _decode(line):
    invalid = False

    def pairs(items):
        nonlocal invalid
        result = {}
        for key, value in items:
            if key in result:
                invalid = True
            result[key] = value
        return result

    def constant(_):
        nonlocal invalid
        invalid = True
        return None

    def number(value):
        result = float(value)
        if not math.isfinite(result):
            return constant(value)
        return result

    msg = json.loads(line.decode("utf-8"), object_pairs_hook=pairs,
                     parse_constant=constant, parse_float=number)
    return msg, invalid


def serve(incoming=None, outgoing=None):
    if __package__:
        from . import tools_corpus  # noqa: F401
    else:
        import tools_corpus  # noqa: F401
    incoming = incoming if incoming is not None else sys.stdin.buffer
    outgoing = outgoing if outgoing is not None else sys.stdout.buffer
    session = Session()
    while True:
        line = incoming.readline(MAX_INPUT_BYTES + 1)
        if not line:
            return 0
        if len(line) > MAX_INPUT_BYTES:
            while line and not line.endswith(b"\n"):
                line = incoming.readline(MAX_INPUT_BYTES + 1)
            response = _error(None, -32700, "Input line exceeds limit")
        elif not line.strip():
            continue
        else:
            try:
                msg, invalid = _decode(line)
                if invalid:
                    response = (None if isinstance(msg, dict) and "id" not in msg
                                else _error(None, -32700, "Parse error"))
                else:
                    response = session.handle_message(msg)
            except (UnicodeError, ValueError, RecursionError):
                response = _error(None, -32700, "Parse error")
        if response is not None:
            outgoing.write(encode_response(response))
            outgoing.flush()


def main():
    if __package__:
        from .cli import main as cli_main
    else:
        from cli import main as cli_main
    return cli_main(["mcp", *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())
