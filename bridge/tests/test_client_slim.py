"""bridge/client/mempal_bridge_save.py: the slim transcript mines like the original.

Needs the pinned mempalace installed (the one the image ships). The repo's
pytest config puts this checkout's own mempalace/ on sys.path, so override it:
    python -I -m pytest -o pythonpath= --rootdir=bridge/tests bridge/tests
"""

import importlib.util
import json
from pathlib import Path

import pytest

normalize = pytest.importorskip("mempalace.normalize")
convo_miner = pytest.importorskip("mempalace.convo_miner")

HOOK = Path(__file__).resolve().parents[1] / "client" / "mempal_bridge_save.py"
_spec = importlib.util.spec_from_file_location("mempal_bridge_save", HOOK)
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


def _line(**entry):
    return json.dumps(entry)


def _assistant(ts, *blocks):
    return _line(
        type="assistant",
        timestamp=ts,
        message={"role": "assistant", "content": list(blocks)},
        requestId="r",
    )


def _user(ts, content):
    return _line(
        type="user",
        timestamp=ts,
        message={"role": "user", "content": content},
        toolUseResult={"stdout": "x" * 5000},
    )


def _mined(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return normalize.normalize_conversations(str(path)), convo_miner._extract_authored_at(path)


def _transcript():
    bash_out = "\n".join(f"line {i}" for i in range(500))
    grep_out = "\n".join(f"src/f{i}.py:1: hit" for i in range(80))
    big_file = "print('x')\n" * 4000
    return (
        "\n".join(
            [
                _line(type="summary", summary="ignored", leafUuid="u"),
                _user("2026-12-01T00:00:00.000Z", "Please fix the build and explain the error."),
                _assistant(
                    "2026-12-01T00:00:01.000Z",
                    {
                        "type": "thinking",
                        "thinking": "secret reasoning " * 500,
                        "signature": "s" * 900,
                    },
                    {"type": "text", "text": "Looking at the build log first."},
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Bash",
                        "input": {
                            "command": "make build 2>&1" + " && echo ok" * 400,
                            "description": "Build",
                        },
                    },
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "Grep",
                        "input": {"pattern": "hit", "path": "src", "output_mode": "content"},
                    },
                    {
                        "type": "tool_use",
                        "id": "t3",
                        "name": "Read",
                        "input": {"file_path": "/a.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "t4",
                        "name": "Write",
                        "input": {"file_path": "/b.py", "content": big_file},
                    },
                    {
                        "type": "tool_use",
                        "id": "t5",
                        "name": "mcp__thing__fetch",
                        "input": {
                            "url": "https://example.invalid",
                            "q": "z" * 3000,
                            "after": "w" * 900,
                        },
                    },
                ),
                _user(
                    "2026-12-01T00:00:02.000Z",
                    [
                        {"type": "tool_result", "tool_use_id": "t1", "content": bash_out},
                        {
                            "type": "tool_result",
                            "tool_use_id": "t2",
                            "content": [
                                {"type": "text", "text": grep_out},
                                {"type": "image", "source": {"data": "A" * 9000}},
                            ],
                        },
                        {"type": "tool_result", "tool_use_id": "t3", "content": big_file},
                        {"type": "tool_result", "tool_use_id": "t4", "content": "File written"},
                        {"type": "tool_result", "tool_use_id": "t5", "content": "y" * 3000},
                    ],
                ),
                _user(
                    "2026-12-01T00:00:03.000Z",
                    [
                        {"type": "text", "text": "Here is a screenshot."},
                        {"type": "image", "source": {"data": "B" * 9000}},
                    ],
                ),
                _assistant(
                    "2026-12-01T00:00:04.000Z",
                    {"type": "text", "text": "The error is a missing header."},
                ),
                _line(type="system", timestamp="2026-12-01T00:09:59.000Z", content="hook ran"),
                "not json at all",
            ]
        )
        + "\n"
    )


def test_slim_transcript_mines_to_the_same_text_and_date(tmp_path):
    raw = _transcript()
    slim = hook.slim_transcript(raw)

    assert _mined(tmp_path, "orig.jsonl", raw) == _mined(tmp_path, "slim.jsonl", slim)
    assert len(slim) < len(raw) / 3


def test_slim_transcript_keeps_the_newest_timestamp_of_any_record(tmp_path):
    slim = hook.slim_transcript(_transcript())

    _text, authored = _mined(tmp_path, "slim.jsonl", slim)
    assert authored == "2026-12-01T00:09:59.000Z"


def test_slim_transcript_drops_what_the_miner_never_reads():
    slim = hook.slim_transcript(_transcript())

    assert "secret reasoning" not in slim
    assert "toolUseResult" not in slim
    assert "print('x')" not in slim
    assert "AAAA" not in slim and "BBBB" not in slim
    assert "echo ok" * 30 not in slim  # Bash command cut to what is printed
    assert "z" * 400 not in slim and "w" * 10 not in slim  # same for other tools' input


def test_cap_other_cuts_only_the_untruncated_count(tmp_path):
    raw = _transcript()
    (orig,), _ = _mined(tmp_path, "orig.jsonl", raw)
    (capped,), _ = _mined(tmp_path, "capped.jsonl", hook.slim_transcript(raw, cap_other=True))

    assert orig.replace("[truncated, 3000 chars]", "[truncated, 2049 chars]") == capped


def test_tool_failure_reads_errors_out_of_a_200_reply():
    ok = {"result": {"content": [{"type": "text", "text": '{"success": true}'}]}}
    failed = {
        "result": {
            "content": [{"type": "text", "text": '{"success": false, "error": "disk full"}'}]
        }
    }

    assert hook._tool_failure(ok) is None
    assert "disk full" in hook._tool_failure(failed)
    assert "JSON-RPC error" in hook._tool_failure({"error": {"code": -1}})
