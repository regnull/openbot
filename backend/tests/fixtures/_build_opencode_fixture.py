"""Build tests/fixtures/opencode_turn.jsonl from a real `opencode run --format json` capture.

Usage: python3 _build_opencode_fixture.py <capture.jsonl> <out.jsonl>

Keeps every field, value and token count exactly as the CLI emitted them, and only rewrites what
would carry local detail: the session id, the `prt_`/`msg_`/`call_` ids and any path under the
capture's working directory. Re-run it to refresh the fixture from a newer CLI; the test file names
the CLI version the committed fixture came from.
"""
import json
import re
import sys
from pathlib import Path

src = Path(sys.argv[1]).read_text(encoding="utf-8").splitlines()
dst = Path(sys.argv[2])

SESSION = "ses_1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d"
# Any path that names where the capture was taken, in output, titles and metadata alike.
_LOCAL = re.compile(r"(/Users/[^ \n\"']*|/home/[^ \n\"']*|Users\\[^ \n\"']*|C:\\\\[^ \n\"']*)")

tables: dict[str, dict[str, str]] = {"prt": {}, "msg": {}, "call": {}}


def anon(value: str, prefix: str) -> str:
    table = tables[prefix]
    if value not in table:
        table[value] = f"{prefix}_{len(table) + 1:04d}" if prefix != "call" else f"call_{len(table):08x}"
    return table[value]


def scrub(value):
    if isinstance(value, str):
        return _LOCAL.sub("<workspace>", value)
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    return value


out = []
for line in src:
    if not line.strip():
        continue
    e = json.loads(line)
    e["sessionID"] = SESSION
    p = e.get("part")
    if isinstance(p, dict):
        p["sessionID"] = SESSION
        if "id" in p:
            p["id"] = anon(p["id"], "prt")
        if "messageID" in p:
            p["messageID"] = anon(p["messageID"], "msg")
        if "callID" in p:
            p["callID"] = anon(p["callID"], "call")
    out.append(json.dumps(scrub(e), separators=(",", ":")))

dst.write_text("\n".join(out) + "\n", encoding="utf-8")
print(f"wrote {len(out)} lines to {dst}")
