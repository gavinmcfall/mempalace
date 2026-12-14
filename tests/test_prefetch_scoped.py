"""Scoped prefetch, keyset metadata scans and read-time mtimes in the convo miner."""

import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import chromadb

import mempalace.convo_miner as convo_miner
from mempalace.convo_miner import mine_convos
from mempalace.palace import (
    NORMALIZE_VERSION,
    _PREFETCH_SCOPE_THRESHOLD,
    iter_collection_metadata,
    prefetch_mined_set,
)


def _meta(source_file, mtime=100.0, chunk_total=None):
    meta = {
        "source_file": source_file,
        "source_mtime": mtime,
        "normalize_version": NORMALIZE_VERSION,
        "extract_mode": "exchange",
    }
    if chunk_total is not None:
        meta["chunk_total"] = chunk_total
    return meta


class _RecordingCollection:
    """Collection double that records every get()/count() call."""

    def __init__(self, metas):
        self.metas = metas
        self.get_calls = []
        self.count_calls = 0

    def count(self):
        self.count_calls += 1
        return len(self.metas)

    def get(self, where=None, limit=None, offset=None, include=None):
        self.get_calls.append({"where": where, "limit": limit, "offset": offset})
        rows = self.metas
        if where is not None:
            wanted = set(where["source_file"]["$in"])
            rows = [m for m in rows if m["source_file"] in wanted]
        start = offset or 0
        page = rows[start : start + limit] if limit is not None else rows[start:]
        return {"ids": [f"id{start + i}" for i in range(len(page))], "metadatas": page}


def test_prefetch_mined_set_with_no_source_files_reads_nothing():
    col = _RecordingCollection([_meta("/a.jsonl")])

    assert prefetch_mined_set(col, extract_mode="exchange", source_files=[]) == {}
    assert col.get_calls == []
    assert col.count_calls == 0


def test_prefetch_mined_set_scoped_lookup_filters_by_source_file():
    col = _RecordingCollection(
        [_meta("/a.jsonl", 1.0), _meta("/b.jsonl", 2.0), _meta("/c.jsonl", 3.0)]
    )

    mined = prefetch_mined_set(col, extract_mode="exchange", source_files=["/a.jsonl", "/c.jsonl"])

    assert mined == {"/a.jsonl": 1.0, "/c.jsonl": 3.0}
    assert col.count_calls == 0
    assert all(
        call["where"] == {"source_file": {"$in": ["/a.jsonl", "/c.jsonl"]}}
        for call in col.get_calls
    )


def test_prefetch_mined_set_scoped_lookup_keeps_chunk_total_rule():
    # Two of three chunks on record: the file must not count as mined.
    col = _RecordingCollection(
        [_meta("/a.jsonl", 1.0, chunk_total=3), _meta("/a.jsonl", 1.0, chunk_total=3)]
    )

    assert prefetch_mined_set(col, extract_mode="exchange", source_files=["/a.jsonl"]) == {}


def test_prefetch_mined_set_scoped_lookup_pages_past_one_thousand_rows():
    col = _RecordingCollection([_meta("/a.jsonl", 1.0)] * 1500)

    mined = prefetch_mined_set(col, extract_mode="exchange", source_files=["/a.jsonl"])

    assert mined == {"/a.jsonl": 1.0}
    assert [call["offset"] for call in col.get_calls] == [0, 1000]


def test_prefetch_mined_set_above_threshold_scans_everything():
    files = [f"/f{i}.jsonl" for i in range(_PREFETCH_SCOPE_THRESHOLD + 1)]
    col = _RecordingCollection([_meta(files[0], 5.0)])

    mined = prefetch_mined_set(col, extract_mode="exchange", source_files=files)

    assert mined == {files[0]: 5.0}
    assert col.count_calls == 1
    assert all(call["where"] is None for call in col.get_calls)


class _ScanCollection:
    supports_metadata_scan = True

    def __init__(self, metas):
        self.metas = metas
        self.page_sizes = []

    def iter_metadata(self, page_size=1000):
        self.page_sizes.append(page_size)
        yield from self.metas

    def get(self, **_kwargs):
        raise AssertionError("a scan-capable collection must not be paged through get()")

    def count(self):
        raise AssertionError("a scan-capable collection must not be counted")


def test_iter_collection_metadata_prefers_the_backend_scan():
    col = _ScanCollection([{"n": 1}, {"n": 2}])

    assert list(iter_collection_metadata(col, page_size=7)) == [{"n": 1}, {"n": 2}]
    assert col.page_sizes == [7]


def test_iter_collection_metadata_ignores_a_mocks_auto_attribute():
    col = MagicMock()
    col.count.return_value = 1
    col.get.return_value = {"ids": ["x"], "metadatas": [{"n": 1}]}

    assert list(iter_collection_metadata(col)) == [{"n": 1}]
    col.iter_metadata.assert_not_called()


def test_prefetch_mined_set_full_scan_uses_the_backend_scan():
    col = _ScanCollection([_meta("/a.jsonl", 9.0)])

    assert prefetch_mined_set(col, extract_mode="exchange") == {"/a.jsonl": 9.0}


def test_mine_convos_with_no_files_skips_the_content_hash_scan(monkeypatch):
    def fail(*_args, **_kwargs):
        raise AssertionError("prefetch_content_hashes ran for a mine with no files")

    monkeypatch.setattr(convo_miner, "prefetch_content_hashes", fail)
    tmpdir = tempfile.mkdtemp()
    try:
        source_dir = Path(tmpdir) / "empty"
        source_dir.mkdir()
        mine_convos(str(source_dir), os.path.join(tmpdir, "palace"), wing="test")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_mine_convos_stores_the_mtime_from_before_the_read(monkeypatch):
    """A transcript rewritten while it is being mined keeps its older mtime
    on the drawers, so the next mine picks up the newer text."""
    tmpdir = tempfile.mkdtemp()
    try:
        source_dir = Path(tmpdir) / "convos"
        source_dir.mkdir()
        convo = source_dir / "session.txt"
        convo.write_text(
            "> What is the plan?\nStart with the schema, then the API.\n\n"
            "> Any risks?\nMigration ordering is the main one.\n"
        )
        read_mtime = 1_700_000_000.0
        later_mtime = read_mtime + 60
        os.utime(convo, (read_mtime, read_mtime))

        real_normalize = convo_miner.normalize_conversations

        def normalize_then_touch(path):
            result = real_normalize(path)
            # The file changes after it was read but before it is filed.
            os.utime(path, (later_mtime, later_mtime))
            return result

        monkeypatch.setattr(convo_miner, "normalize_conversations", normalize_then_touch)
        palace_path = os.path.join(tmpdir, "palace")
        mine_convos(str(source_dir), palace_path, wing="test")

        col = chromadb.PersistentClient(path=palace_path).get_collection("mempalace_drawers")
        stored = {
            m.get("source_mtime")
            for m in col.get(include=["metadatas"])["metadatas"]
            if m.get("source_file") == str(convo.resolve())
        }
        assert stored == {read_mtime}

        mined = prefetch_mined_set(col, extract_mode="exchange")
        assert not convo_miner._is_unchanged_since_last_mine(str(convo.resolve()), mined)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
