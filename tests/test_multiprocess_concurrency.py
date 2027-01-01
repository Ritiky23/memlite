import hashlib
import math
import multiprocessing
import re
import time
from typing import Dict, Any

from memlite.config import MemLiteConfig
from memlite.memory import Memory


def _hash_embed(text: str, dim: int = 16):
    vec = [0.0] * dim
    for tok in re.findall(r"[a-z0-9_./:-]+", (text or "").lower()):
        h = int(hashlib.sha256(tok.encode("utf-8")).hexdigest()[:8], 16)
        vec[h % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _make_proc_mem(db_path: str, user_id: str = "mp_user") -> Memory:
    cfg = MemLiteConfig(
        db_path=db_path,
        embedding_provider="openai",
        embedding_model="BAAI/bge-small-en-v1.5",
        openai_api_key="dummy-not-used",
    )
    mem = Memory(config=cfg, user_id=user_id)
    mem.embedder.embed_text = _hash_embed
    mem.embedder.embed_batch = lambda texts: [_hash_embed(t) for t in texts]
    mem._evaluate_memory_with_llm = mem._heuristic_evaluate
    return mem


def _worker_burst_writes(db_path: str, worker_id: int, count: int, barrier, out_q) -> None:
    try:
        mem = _make_proc_mem(db_path)
        barrier.wait(timeout=30)
        ids = []
        for i in range(count):
            item = mem.add(
                f"Worker {worker_id} decision #{i} for distributed lock check.",
                status="approved",
                metadata={"worker": worker_id, "seq": i},
                update_existing=False,
            )
            ids.append(item.id)
        out_q.put({"ok": True, "worker": worker_id, "count": len(ids)})
    except Exception as exc:
        out_q.put({"ok": False, "worker": worker_id, "error": repr(exc)})


def _worker_approve(db_path: str, mem_id: str, approver: str, out_q) -> None:
    try:
        mem = _make_proc_mem(db_path)
        updated = mem.approve(mem_id, approved_by=approver, revision="r2")
        out_q.put({"ok": updated is not None and updated.metadata.get("status") == "approved"})
    except Exception as exc:
        out_q.put({"ok": False, "error": repr(exc)})


def _worker_revoke(db_path: str, mem_id: str, reason: str, out_q) -> None:
    try:
        mem = _make_proc_mem(db_path)
        updated = mem.revoke(mem_id, reason=reason)
        out_q.put({"ok": updated is not None and updated.is_archived is True})
    except Exception as exc:
        out_q.put({"ok": False, "error": repr(exc)})


def _worker_reader_loop(db_path: str, loops: int, barrier, out_q) -> None:
    try:
        mem = _make_proc_mem(db_path)
        barrier.wait(timeout=30)
        seen = 0
        for _ in range(loops):
            res = mem.search("decision distributed lock", k=5, reinforce_hebbian=False)
            assert res["schema_version"] == "1.0"
            seen += len(res["details"])
            time.sleep(0.01)
        out_q.put({"ok": True, "seen": seen})
    except Exception as exc:
        out_q.put({"ok": False, "error": repr(exc)})


def test_four_processes_simultaneous_writes_no_lost_data(tmp_path):
    db_path = str(tmp_path / "mp_writes.db")
    # Initialize schema before spawning workers
    _make_proc_mem(db_path)

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    out_q = ctx.Queue()
    procs = [
        ctx.Process(target=_worker_burst_writes, args=(db_path, wid, 8, barrier, out_q))
        for wid in range(4)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0, f"Worker process exited with {p.exitcode}"

    results = [out_q.get(timeout=5) for _ in range(4)]
    errors = [r for r in results if not r["ok"]]
    assert not errors, f"Multi-process write errors: {errors}"

    mem = _make_proc_mem(db_path)
    active = mem.get_all(include_archived=False)
    assert len(active) == 32, f"Expected 32 active records from 4x8 writes, got {len(active)}"


def test_cross_process_approve_and_revoke_invalidate_reader_cache(tmp_path):
    db_path = str(tmp_path / "mp_lifecycle.db")
    reader = _make_proc_mem(db_path)
    item = reader.add("Rotate API keys every 30 days.", status="proposed")

    # Warm reader's cache
    r0 = reader.search("Rotate API keys", k=3, reinforce_hebbian=False)
    assert r0["details"][0]["id"] == item.id
    assert r0["details"][0]["status"] == "proposed"

    ctx = multiprocessing.get_context("spawn")
    q1 = ctx.Queue()
    p_app = ctx.Process(target=_worker_approve, args=(db_path, item.id, "sec-vp", q1))
    p_app.start()
    p_app.join(timeout=30)
    assert p_app.exitcode == 0
    assert q1.get(timeout=5)["ok"] is True

    # Reader MUST immediately observe status='approved' & approved_by='sec-vp'
    r1 = reader.search("Rotate API keys", k=3, reinforce_hebbian=False)
    assert r1["details"][0]["id"] == item.id
    assert r1["details"][0]["status"] == "approved"
    assert r1["details"][0]["approved_by"] == "sec-vp"
    assert r1["details"][0]["revision"] == "r2"

    q2 = ctx.Queue()
    p_rev = ctx.Process(target=_worker_revoke, args=(db_path, item.id, "replaced by vault", q2))
    p_rev.start()
    p_rev.join(timeout=30)
    assert p_rev.exitcode == 0
    assert q2.get(timeout=5)["ok"] is True

    # Reader MUST immediately stop seeing the revoked memory
    r2 = reader.search("Rotate API keys", k=3, reinforce_hebbian=False)
    assert all(d["id"] != item.id for d in r2["details"])


def test_mixed_readers_and_writers_across_four_processes(tmp_path):
    db_path = str(tmp_path / "mp_mixed.db")
    seed_mem = _make_proc_mem(db_path)
    seed_mem.add("Seed decision for distributed lock test.", status="approved")

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    out_q = ctx.Queue()
    procs = [
        ctx.Process(target=_worker_burst_writes, args=(db_path, 1, 6, barrier, out_q)),
        ctx.Process(target=_worker_burst_writes, args=(db_path, 2, 6, barrier, out_q)),
        ctx.Process(target=_worker_reader_loop, args=(db_path, 10, barrier, out_q)),
        ctx.Process(target=_worker_reader_loop, args=(db_path, 10, barrier, out_q)),
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0, f"Mixed worker exited with {p.exitcode}"

    results = [out_q.get(timeout=5) for _ in range(4)]
    errors = [r for r in results if not r["ok"]]
    assert not errors, f"Mixed reader/writer errors: {errors}"

    active = seed_mem.get_all(include_archived=False)
    assert len(active) == 13, f"Expected 1 seed + 12 writes = 13, got {len(active)}"
