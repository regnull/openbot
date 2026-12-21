"""Stands in for the `opencode` CLI in tests, so CI needs no install and no account.

FAKE_CLAUDE_DIR holds script.json (the claude fake's own step list) and this script reuses its first
step: it records argv, cwd and stdin to calls.jsonl and prints the step's lines, exactly as the claude
fake does. `opencode --version` answers with FAKE_OPENCODE_VERSION. Used by the tests that must prove
the system prompt actually reaches the CLI, which the parser-level tests cannot show.
"""
import json
import os
import sys
from pathlib import Path

home = Path(os.environ["FAKE_OPENCODE_DIR"])
if sys.argv[1:] == ["--version"]:
    print(os.environ.get("FAKE_OPENCODE_VERSION", "1.19.3"), flush=True)
    sys.exit(0)
calls = home / "calls.jsonl"
done = len(calls.read_text(encoding="utf-8").splitlines()) if calls.exists() else 0
steps = json.loads((home / "script.json").read_text(encoding="utf-8"))
step = steps[min(done, len(steps) - 1)]
argv = sys.argv[1:]
prompt = sys.stdin.buffer.read().decode("utf-8")
with calls.open("a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "stdin": prompt,
                        "permissions": os.environ.get("OPENCODE_PERMISSION")}) + "\n")
for line in step.get("lines", []):
    sys.stdout.buffer.write(line.rstrip("\n").encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()
if step.get("stderr"):
    sys.stderr.write(step["stderr"])
    sys.stderr.flush()
sys.exit(step.get("exit", 0))
