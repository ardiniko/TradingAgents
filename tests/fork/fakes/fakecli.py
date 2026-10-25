"""Shared replay logic for the fake claude/grok/codex executables (stdlib only)."""

import json
import os
import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(cli):
    spec = os.environ.get("FAKE_CLI_SCRIPT") or f"{cli}_default"
    for path in (Path(spec), FIXTURES / spec, FIXTURES / f"{spec}.json"):
        if path.is_file():
            return json.loads(path.read_text())
    sys.stderr.write(f"fake {cli}: no fixture {spec!r}\n")
    sys.exit(97)


def main(cli):
    argv = sys.argv[1:]
    stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
    log = os.environ.get("FAKE_CLI_LOG")
    if log:
        with open(log, "a") as fh:
            entry = {"cli": cli, "argv": argv, "stdin": stdin}
            if "--prompt-file" in argv:  # what the real CLI would read, captured at call time
                entry["cwd"] = os.getcwd()
                try:
                    entry["prompt_file"] = Path(argv[argv.index("--prompt-file") + 1]).read_text()
                except (OSError, IndexError):
                    entry["prompt_file"] = None
            fh.write(json.dumps(entry) + "\n")
    if "--version" in argv:
        # FAKE_CLI_VERSION lets a test pose as another CLI version (default stays 0.0.0).
        print(f"{cli} {os.environ.get('FAKE_CLI_VERSION', '(fake) 0.0.0')}")
        return 0
    fixture = _load(cli)
    meta = fixture.pop("_fake", {})
    stream = fixture.pop("_stream", None)  # streaming-json: one event object per output line
    if stream is not None:
        if meta.get("stderr"):
            sys.stderr.write(meta["stderr"] + "\n")
        if meta.get("stdout", True):
            for event in stream:
                print(json.dumps(event))
        return int(meta.get("exit_code", 0))
    structured = fixture.pop("_structured", None)
    fixture.pop("_unmeasured", None)  # metadata: shape not measured against the real CLI
    wants_schema = "--json-schema" in argv
    if cli == "claude":
        fixture["structured_output"] = structured if wants_schema else None
    elif cli == "grok" and wants_schema and structured is not None:
        fixture["text"] = json.dumps(structured)
        fixture["structured_output"] = None
    if meta.get("stderr"):
        sys.stderr.write(meta["stderr"] + "\n")
    if meta.get("stdout", True):
        print(json.dumps(fixture))
    return int(meta.get("exit_code", 0))
