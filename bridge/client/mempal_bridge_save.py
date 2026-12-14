#!/usr/bin/env python3
"""MemPalace auto-save: Claude Code Stop hook -> cluster bridge.

Reads the hook payload from stdin, slims the session transcript to the parts
MemPalace mines, and POSTs it to the bridge's ``mempalace_ingest_transcript``
MCP tool, which mines it server-side into the shared pgvector palace.

Slimming exists because the bridge rejects request bodies over 16 MiB (HTTP
413) and long sessions grow far past that, mostly with data the miner never
reads. The slim transcript mines to exactly the same text as the original:

- Only ``user``/``human``/``assistant`` records are kept, and of those only
  ``type``, ``timestamp`` and ``message.role``/``message.content``. A last
  ``bridge-meta`` line carries the newest timestamp of the whole file, which
  the miner uses as the drawers' authored date.
- Assistant ``thinking`` blocks are dropped; the normalizer ignores them.
- ``tool_use`` inputs keep only the keys the normalizer prints for Bash, Read,
  Grep, Glob, Edit and Write (Write's file body, Edit's old/new strings and
  so on are dropped). The normalizer prints at most 200 characters of a Bash
  command or of any other tool's input JSON, so longer ones are cut to what
  prints the same line.
- ``tool_result`` bodies are cut the way the normalizer cuts them: Read, Edit
  and Write results are emptied; Bash keeps the first and last 20 lines and
  Grep/Glob the first 20 matches, with blank lines standing in for the rest
  so the "N lines omitted" and "N more matches" counts come out the same.
  Images become ``{"type": "image"}`` stubs.

Only if a transcript is still over the limit after that are long results of
other tools cut to 2048 characters (the miner keeps no more than that; only
the "[truncated, N chars]" count then differs).

Failures never break a session: the hook always exits 0. They are logged to
``~/.claude/logs/mempal_bridge_save.log`` (rotated at 1 MiB, one backup).
"""

import json
import logging
import logging.handlers
import os
import sys
import urllib.error
import urllib.request

URL = os.environ.get("MEMPALACE_BRIDGE_URL", "https://mempalace-bridge.nerdz.cloud/mcp")
AGENT = os.environ.get("MEMPAL_AGENT", "gavin")
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
TIMEOUT = 30
# mempalace.mcp_server._HTTP_MAX_REQUEST_BYTES is 16 MiB; leave room for the
# JSON-RPC envelope.
MAX_CONTENT_BYTES = 16 * 1024 * 1024 - 64 * 1024
LOG_PATH = os.environ.get(
    "MEMPAL_SAVE_LOG",
    os.path.join(os.path.expanduser("~"), ".claude", "logs", "mempal_bridge_save.log"),
)

# Mirrors mempalace.normalize: _format_tool_use / _format_tool_result.
TOOL_INPUT_KEYS = {
    "Bash": ("command",),
    "Read": ("file_path", "offset", "limit"),
    "Grep": ("pattern", "path", "glob"),
    "Glob": ("pattern",),
    "Edit": ("file_path",),
    "Write": ("file_path",),
}
TOOL_SUMMARY_CHARS = 200
RESULT_OMITTED_TOOLS = ("Read", "Edit", "Write")
BASH_HEAD_TAIL_LINES = 20
MATCH_TOOLS = ("Grep", "Glob")
MATCH_LINES = 20
OTHER_RESULT_CHARS = 2048
CONVERSATION_TYPES = ("user", "human", "assistant")

log = logging.getLogger("mempal_bridge_save")


def _setup_logging():
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            LOG_PATH, maxBytes=1024 * 1024, backupCount=1, encoding="utf-8"
        )
    except OSError:
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def _result_text(content):
    """The text the normalizer formats a tool_result from."""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", ""))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return str(content) if content else ""


def _slim_result(content, tool_name, cap_other):
    if not isinstance(content, (list, str)) and content:
        return content  # an unusual shape: pass it through untouched
    text = _result_text(content).strip()
    if not text or tool_name in RESULT_OMITTED_TOOLS:
        return ""
    lines = text.split("\n")
    if tool_name == "Bash" and len(lines) > 2 * BASH_HEAD_TAIL_LINES:
        n = BASH_HEAD_TAIL_LINES
        return "\n".join(lines[:n] + [""] * (len(lines) - 2 * n) + lines[-n:])
    if tool_name in MATCH_TOOLS and len(lines) > MATCH_LINES:
        # Blank fillers keep the line count; the real last line stays last so
        # the server's strip() does not drop them.
        return "\n".join(lines[:MATCH_LINES] + [""] * (len(lines) - MATCH_LINES - 1) + lines[-1:])
    if cap_other and tool_name not in ("Bash",) + MATCH_TOOLS and len(text) > OTHER_RESULT_CHARS:
        return text[:OTHER_RESULT_CHARS] + "."
    return text


def _summary_json(inp):
    # The normalizer's own serialization of another tool's input.
    return json.dumps(inp, separators=(",", ":"))


def _slim_other_input(inp):
    """A smaller input that prints the same summary line.

    The normalizer prints another tool's input as its compact JSON, cut to
    TOOL_SUMMARY_CHARS characters with "..." after when longer. Keep the keys
    up to the one that crosses the cut, shorten that one if it is a string,
    and use the result only if it prints exactly the same."""
    full = _summary_json(inp)
    if len(full) <= TOOL_SUMMARY_CHARS:
        return inp
    out = {}
    for key, value in inp.items():
        out[key] = value
        if len(_summary_json(out)) > TOOL_SUMMARY_CHARS:
            if isinstance(value, str):
                out[key] = value[: TOOL_SUMMARY_CHARS + 1]
            break
    short = _summary_json(out)
    if len(short) > TOOL_SUMMARY_CHARS and short[:TOOL_SUMMARY_CHARS] == full[:TOOL_SUMMARY_CHARS]:
        return out
    return inp


def _slim_tool_use(block):
    name = block.get("name", "Unknown")
    inp = block.get("input", {})
    if isinstance(inp, dict):
        keys = TOOL_INPUT_KEYS.get(name)
        if keys is not None:
            inp = {k: inp[k] for k in keys if k in inp}
            command = inp.get("command")
            if name == "Bash" and isinstance(command, str) and len(command) > TOOL_SUMMARY_CHARS:
                # Printed as command[:200] + "..." either way.
                inp["command"] = command[: TOOL_SUMMARY_CHARS + 1]
        else:
            inp = _slim_other_input(inp)
    return {"type": "tool_use", "id": block.get("id", ""), "name": name, "input": inp}


def _slim_block(block, msg_type, tool_names, cap_other):
    """A content block as the normalizer needs it, or None to drop it."""
    if not isinstance(block, dict):
        return block
    kind = block.get("type")
    if kind == "text":
        return {"type": "text", "text": block.get("text", "")}
    if kind == "tool_use":
        return _slim_tool_use(block)
    if kind == "tool_result":
        tool_id = block.get("tool_use_id", "")
        content = _slim_result(
            block.get("content", ""), tool_names.get(tool_id, "Unknown"), cap_other
        )
        return {"type": "tool_result", "tool_use_id": tool_id, "content": content}
    if msg_type == "assistant":
        return None  # thinking and the like: never read from assistant turns
    # In a user turn every block counts toward "is this turn only tool
    # results?", so keep a stub of the right type.
    return {"type": kind}


def slim_transcript(raw, cap_other=False):
    """Reduce a Claude Code JSONL transcript to what MemPalace mines."""
    out = []
    tool_names = {}
    latest = None
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        ts = entry.get("timestamp")
        if isinstance(ts, str) and (latest is None or ts > latest):
            latest = ts
        msg_type = entry.get("type", "")
        message = entry.get("message", {})
        if msg_type not in CONVERSATION_TYPES or not isinstance(message, dict):
            continue
        content = message.get("content", "")
        if isinstance(content, list):
            if msg_type == "assistant":
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        if block.get("id", ""):
                            tool_names[block["id"]] = block.get("name", "Unknown")
            slimmed = []
            for block in content:
                kept = _slim_block(block, msg_type, tool_names, cap_other)
                if kept is not None:
                    slimmed.append(kept)
            content = slimmed
        record = {"type": msg_type, "message": {"role": message.get("role"), "content": content}}
        if isinstance(ts, str):
            record["timestamp"] = ts
        out.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    if latest is not None:
        out.append(json.dumps({"type": "bridge-meta", "timestamp": latest}))
    return "\n".join(out) + "\n" if out else ""


def _encode(body):
    text = json.dumps(body, ensure_ascii=False)
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate somewhere: escape everything
        return json.dumps(body).encode("utf-8")


def _post(body, headers):
    req = urllib.request.Request(URL, method="POST", data=_encode(body), headers=headers)
    return urllib.request.urlopen(req, timeout=TIMEOUT)


def _parse(raw):
    for line in raw.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(raw) if raw.strip() else None


def mcp_call(tool, arguments):
    init = _post(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "mempal-save", "version": "2"},
            },
        },
        HEADERS,
    )
    sid = init.headers.get("mcp-session-id")
    init.read()
    h = dict(HEADERS)
    if sid:
        h["mcp-session-id"] = sid
    _post({"jsonrpc": "2.0", "method": "notifications/initialized"}, h).read()
    r = _post(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        h,
    )
    return _parse(r.read().decode("utf-8", errors="replace"))


def _tool_failure(reply):
    """A description of what went wrong inside a 200 reply, or None."""
    if not isinstance(reply, dict):
        return f"unexpected reply {reply!r:.200}"
    if "error" in reply:
        return f"JSON-RPC error {reply['error']!r:.300}"
    result = reply.get("result") or {}
    texts = [c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict)]
    if result.get("isError"):
        return f"tool error {' '.join(texts)[:300]}"
    for text in texts:
        try:
            payload = json.loads(text)
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("success") is False:
            return f"ingest failed {payload.get('error')!r:.300}"
    return None


def save(transcript_path):
    name = os.path.basename(transcript_path)
    with open(transcript_path, encoding="utf-8", errors="replace") as f:
        raw = f.read()
    if not raw.strip():
        return
    content = slim_transcript(raw)
    if len(content.encode("utf-8", "replace")) > MAX_CONTENT_BYTES:
        content = slim_transcript(raw, cap_other=True)
        size = len(content.encode("utf-8", "replace"))
        if size > MAX_CONTENT_BYTES:
            log.warning(
                "%s: not sent, %.1f MiB after slimming (raw %.1f MiB) is over the "
                "bridge limit of 16 MiB",
                name,
                size / 2**20,
                len(raw) / 2**20,
            )
            return
        log.info("%s: long tool results cut to %d chars to fit", name, OTHER_RESULT_CHARS)
    if not content:
        return
    try:
        reply = mcp_call(
            "mempalace_ingest_transcript",
            {"content": content, "filename": name, "agent": AGENT},
        )
    except urllib.error.HTTPError as exc:
        log.warning(
            "%s: HTTP %s %s (%.1f MiB sent)",
            name,
            exc.code,
            exc.reason,
            len(content.encode("utf-8", "replace")) / 2**20,
        )
        return
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log.warning("%s: %s", name, exc)
        return
    problem = _tool_failure(reply)
    if problem:
        log.warning("%s: %s", name, problem)


def main():
    _setup_logging()
    try:
        data = json.load(sys.stdin)
    except Exception:  # noqa: BLE001 - no payload, nothing to save
        return
    tp = data.get("transcript_path") or data.get("transcriptPath")
    if not tp or not os.path.isfile(tp):
        return
    try:
        save(tp)
    except Exception:  # noqa: BLE001 - a save must never break the session
        log.exception("%s: unexpected failure", os.path.basename(tp))


if __name__ == "__main__":
    main()
