"""bridge/serve.py ingest staging and per-session job dedupe.

serve.py runs the MCP server on import, so it is loaded here with
mempalace.mcp_server and mempalace.daemon replaced by stubs.
Run: python -I -m pytest -o pythonpath= --rootdir=bridge/tests bridge/tests
"""

import os
import sys
import time
import types
from pathlib import Path

import pytest

SERVE = Path(__file__).resolve().parents[1] / "serve.py"


class _Daemon:
    """submit_job stand-in with the real queue's dedupe rule: a key that
    matches a queued or running job returns that job."""

    def __init__(self):
        self.jobs = {}
        self.keys = []

    def submit_job(
        self, kind, payload, *, palace_path=None, dedupe_key=None, wait=True, auto_start=False
    ):
        self.keys.append(dedupe_key)
        job = self.jobs.get(dedupe_key)
        if job and job["state"] in ("queued", "running"):
            return dict(job)
        job = {"id": f"job{len(self.keys)}", "state": "queued", "payload": payload}
        self.jobs[dedupe_key] = job
        return dict(job)


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMPALACE_INGEST_DIR", str(tmp_path / "ingest"))
    daemon = _Daemon()
    mcp_server = types.ModuleType("mempalace.mcp_server")
    mcp_server.TOOLS = {}
    mcp_server.main = lambda: None
    daemon_mod = types.ModuleType("mempalace.daemon")
    daemon_mod.submit_job = daemon.submit_job
    pkg = types.ModuleType("mempalace")
    pkg.mcp_server = mcp_server
    monkeypatch.setitem(sys.modules, "mempalace", pkg)
    monkeypatch.setitem(sys.modules, "mempalace.mcp_server", mcp_server)
    monkeypatch.setitem(sys.modules, "mempalace.daemon", daemon_mod)
    ns = {"__name__": "bridge_serve_under_test"}
    exec(compile(SERVE.read_text(encoding="utf-8"), str(SERVE), "exec"), ns)
    ingest = mcp_server.TOOLS["mempalace_ingest_transcript"]["handler"]
    return types.SimpleNamespace(ingest=ingest, daemon=daemon, ns=ns, root=tmp_path / "ingest")


def _staged(bridge, agent, session):
    return bridge.root / agent / session / f"{session}.jsonl"


def test_first_save_stages_a_stable_file_and_queues_a_job(bridge):
    reply = bridge.ingest('{"a":1}\n', filename="abc-123.jsonl", agent="gavin")

    staged = _staged(bridge, "gavin", "abc-123")
    assert reply["success"] and reply["via"] == "daemon"
    assert staged.read_text(encoding="utf-8") == '{"a":1}\n'
    job = bridge.daemon.jobs[bridge.daemon.keys[-1]]
    assert job["payload"]["source"] == str(staged.parent)


def test_save_while_queued_rewrites_the_file_and_reuses_the_job(bridge):
    first = bridge.ingest('{"a":1}\n', filename="abc-123.jsonl", agent="gavin")
    second = bridge.ingest('{"a":1}\n{"b":2}\n', filename="abc-123.jsonl", agent="gavin")

    staged = _staged(bridge, "gavin", "abc-123")
    assert second["job"] == first["job"] and second["state"] == "queued"
    assert staged.read_text(encoding="utf-8") == '{"a":1}\n{"b":2}\n'
    assert os.listdir(staged.parent) == [staged.name], "a temp file was left behind"


def test_save_while_running_queues_one_follow_up(bridge):
    first = bridge.ingest("1\n", filename="abc-123.jsonl", agent="gavin")
    key = bridge.daemon.keys[-1]
    bridge.daemon.jobs[key]["state"] = "running"

    second = bridge.ingest("1\n2\n", filename="abc-123.jsonl", agent="gavin")
    third = bridge.ingest("1\n2\n3\n", filename="abc-123.jsonl", agent="gavin")

    assert second["state"] == "queued" and second["job"] != first["job"]
    assert third["job"] == second["job"]
    assert bridge.daemon.keys[-1] == key + ":next"


def test_unchanged_save_keeps_the_mtime(bridge):
    bridge.ingest("same\n", filename="abc-123.jsonl", agent="gavin")
    staged = _staged(bridge, "gavin", "abc-123")
    old = time.time() - 600
    os.utime(staged, (old, old))

    bridge.ingest("same\n", filename="abc-123.jsonl", agent="gavin")

    assert os.path.getmtime(staged) == pytest.approx(old)


def test_hostile_names_stay_inside_the_staging_root(bridge, tmp_path):
    reply = bridge.ingest("x\n", filename="../../etc/passwd", agent="../../root")

    assert reply["success"]
    root = os.path.realpath(bridge.root)
    for dirpath, _dirs, files in os.walk(tmp_path):
        for name in files:
            assert os.path.realpath(os.path.join(dirpath, name)).startswith(root)


def test_gc_removes_idle_sessions_and_keeps_fresh_ones(bridge):
    bridge.ingest("fresh\n", filename="fresh.jsonl", agent="gavin")
    old_dir = bridge.root / "gavin" / "old"
    old_dir.mkdir()
    (old_dir / "old.jsonl").write_text("old\n", encoding="utf-8")
    ancient = time.time() - 8 * 24 * 3600
    os.utime(old_dir, (ancient, ancient))
    bridge.ns["_last_gc"][0] = 0.0

    bridge.ingest("another\n", filename="another.jsonl", agent="gavin")

    assert not old_dir.exists()
    assert _staged(bridge, "gavin", "fresh").exists()


def test_different_sessions_get_different_jobs(bridge):
    a = bridge.ingest("a\n", filename="s1.jsonl", agent="gavin")
    b = bridge.ingest("b\n", filename="s2.jsonl", agent="gavin")

    assert a["job"] != b["job"]
