"""MemPalace bridge entrypoint.

Imports the upstream MCP server, registers the bridge's own
``mempalace_ingest_transcript`` tool, then runs the server via ``M.main()``.

``mempalace_status`` is stock upstream: since MemPalace#2038 (v3.7.0) the
pgvector backend implements ``facet_counts``, so status tallies wing/room with
a SQL ``GROUP BY`` natively. That replaced this file's old status monkeypatch.

Run as ``python serve.py``, not ``python -m mempalace.mcp_server``: the latter
never imports this file, so the ingest tool would not be registered."""

import sys

import mempalace.mcp_server as M


# --- Auto-save ingest tool (B-ii) -------------------------------------------
# Remote clients can't write the shared palace directly (mempalace abspaths the
# local palace path, so a client's palace.id never matches the bridge's
# /data/palace -> a different table). So expose an ingest tool: clients POST a
# conversation transcript and the bridge mines it server-side, with the correct
# palace identity. The mine runs DETACHED so it never blocks the stdio MCP loop
# (reads stay responsive); the full pipeline (chunk/entity/AAAK/dedup) is reused.
#
# Staging: each session is written to ONE stable path on the /data PVC,
# /data/ingest/<agent>/<session>/<session>.jsonl, replaced atomically on every
# save. The path is the drawers' source_file, so a re-mine replaces that
# session's drawers instead of filing another full copy next to them, and the
# file outlives pod restarts (/tmp is an emptyDir that a restart wipes, which
# left queued jobs pointing at nothing). One job per session waits in the
# queue at a time: later saves rewrite the file and the queued job mines the
# newest text. If that session's job is already running, one follow-up job is
# queued so the text written after it started is not missed.
try:
    import os as _os
    import re as _re
    import threading as _threading
    import time as _time

    _INGEST_ROOT = _os.environ.get("MEMPALACE_INGEST_DIR", "/data/ingest")
    # A staged file is rewritten on every save, so its age is the time since
    # that session last saved. Far longer than any queue wait.
    _INGEST_KEEP_SECONDS = 7 * 24 * 3600
    _GC_INTERVAL_SECONDS = 3600
    _gc_lock = _threading.Lock()
    _last_gc = [0.0]

    def _safe_name(value, fallback):
        name = _re.sub(r"[^A-Za-z0-9._-]", "_", str(value or ""))[:120].strip("._")
        return name or fallback

    def _gc_staged(now):
        """Remove session dirs not saved for _INGEST_KEEP_SECONDS (hourly)."""
        with _gc_lock:
            if now - _last_gc[0] < _GC_INTERVAL_SECONDS:
                return
            _last_gc[0] = now
        import shutil

        cutoff = now - _INGEST_KEEP_SECONDS
        try:
            agents = list(_os.scandir(_INGEST_ROOT))
        except OSError:
            return
        for agent_dir in agents:
            if not agent_dir.is_dir(follow_symlinks=False):
                continue
            for session_dir in _os.scandir(agent_dir.path):
                try:
                    if session_dir.stat(follow_symlinks=False).st_mtime < cutoff:
                        shutil.rmtree(session_dir.path, ignore_errors=True)
                except OSError:
                    pass

    def _stage(content, filename, agent):
        """Atomically write ``content`` to the session's stable staging path.

        Returns (session_dir, staged_file). The file is replaced only when its
        bytes change, so an unchanged save keeps the old mtime and the miner
        skips it."""
        import tempfile

        stem = _os.path.basename(filename or "session.jsonl")
        if stem.endswith(".jsonl"):
            stem = stem[: -len(".jsonl")]
        stem = _safe_name(stem, "session")
        session_dir = _os.path.join(_INGEST_ROOT, _safe_name(agent, "mempalace"), stem)
        _os.makedirs(session_dir, exist_ok=True)
        staged = _os.path.join(session_dir, stem + ".jsonl")
        data = (content or "").encode("utf-8", "replace")
        try:
            with open(staged, "rb") as existing:
                if existing.read() == data:
                    return session_dir, staged
        except OSError:
            pass
        fd, tmp = tempfile.mkstemp(dir=session_dir, prefix=".incoming-", suffix=".part")
        try:
            with _os.fdopen(fd, "wb") as f:
                f.write(data)
            # The miner scans *.jsonl, so the half-written ".part" file is never
            # picked up; the rename makes the new text appear all at once.
            _os.replace(tmp, staged)
        except BaseException:
            try:
                _os.unlink(tmp)
            except OSError:
                pass
            raise
        return session_dir, staged

    def _spawn_subprocess_mine(d, palace_path, wg, ag):
        # Fallback path (daemon unavailable): one-shot DETACHED mine that loads
        # onnxruntime fresh (~2GB). repr() makes interpolations safe literals; the
        # flock serializes concurrent fallbacks so they don't double-load and OOM.
        # The staged dir is left in place: later saves of the session reuse it.
        import subprocess

        code = (
            "import fcntl;"
            "lf = open('/data/mine.lock', 'a');"
            "fcntl.flock(lf, fcntl.LOCK_EX);"
            "from mempalace.convo_miner import mine_convos;"
            f"mine_convos({d!r}, palace_path={palace_path!r}, wing={wg!r}, "
            f"agent={ag!r}, extract_mode='exchange')"
        )
        log = open("/data/ingest.log", "a")
        subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=log,
            stderr=log,
            env=_os.environ,
            start_new_session=True,
        )

    def tool_ingest_transcript(content, filename="session.jsonl", agent=None, wing="projects"):
        import hashlib

        try:
            palace_path = _os.environ.get("MEMPALACE_PALACE_PATH", "/data/palace")
            ag = agent or _os.environ.get("MEMPAL_AGENT") or "mempalace"
            # Default wing "projects" matches the existing conversation corpus
            # (the original `mine ~/.claude/projects` put convos under "projects").
            wg = wing or "projects"
            _gc_staged(_time.time())
            d, staged = _stage(content, filename, ag)
            # Preferred path: hand the mine to the local daemon — ONE long-lived
            # process loads the embedder once and serializes mines, instead of a
            # fresh ~2GB onnxruntime subprocess per ingest (which OOM-killed the
            # pod). auto_start spins the daemon up on first use and reuses it.
            try:
                from mempalace.daemon import submit_job

                dk = (
                    "bridge-ingest:"
                    + hashlib.sha256(
                        "\x00".join((ag, wg, staged)).encode("utf-8", "surrogatepass")
                    ).hexdigest()[:24]
                )
                payload = {
                    "source": d,
                    "mode": "convos",
                    "wing": wg,
                    "agent": ag,
                    "extract": "exchange",
                    "limit": 0,
                    "dry_run": False,
                }
                job = submit_job(
                    "mine",
                    payload,
                    palace_path=palace_path,
                    dedupe_key=dk,
                    wait=False,
                    auto_start=True,
                )
                if job.get("state") == "running":
                    # It may have read the file before this save replaced it.
                    job = submit_job(
                        "mine",
                        payload,
                        palace_path=palace_path,
                        dedupe_key=dk + ":next",
                        wait=False,
                        auto_start=True,
                    )
                return {
                    "success": True,
                    "queued": True,
                    "via": "daemon",
                    "job": job.get("id"),
                    "state": job.get("state"),
                    "bytes": len(content or ""),
                    "agent": ag,
                }
            except Exception as exc:  # daemon unavailable -> degraded but works
                print(
                    f"[serve.py] daemon submit failed ({exc!r}); falling back "
                    f"to one-shot subprocess mine",
                    file=sys.stderr,
                )
                _spawn_subprocess_mine(d, palace_path, wg, ag)
                return {
                    "success": True,
                    "queued": True,
                    "via": "subprocess",
                    "bytes": len(content or ""),
                    "agent": ag,
                }
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": str(exc)}

    M.TOOLS["mempalace_ingest_transcript"] = {
        "description": (
            "Ingest a conversation transcript (Claude .jsonl content) into the "
            "shared palace. Mined server-side (chunk/entity/AAAK/dedup) with the "
            "correct palace identity; runs in the background. Use for auto-save "
            "from remote clients that cannot write the shared backend directly."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Raw transcript file content (.jsonl)",
                },
                "filename": {"type": "string", "description": "Original filename (optional)"},
                "agent": {"type": "string", "description": "Attribution agent name, e.g. gavin"},
                "wing": {"type": "string", "description": "Target wing (default 'projects')"},
            },
            "required": ["content"],
        },
        "handler": tool_ingest_transcript,
    }
    print("[serve.py] ingest tool registered", file=sys.stderr)
except Exception as exc:  # never let the ingest tool break startup
    print(f"[serve.py] ingest tool NOT registered ({exc!r})", file=sys.stderr)

M.main()
