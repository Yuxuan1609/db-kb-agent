"""Shard-local worker paths, versioned return publication and legacy handoff."""
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from plugins.db_kb.clustering_lab.contracts import read_json, write_json
from plugins.db_kb.shard_assembly import pack_status, submit_work
from plugins.db_kb.shard_task_pack import serve_units
from plugins.db_kb.shard_work import publish_reply
from test_shard_assembly import _replies, handoff


def test_invalid_review_is_reported_locally_and_cannot_be_published(handoff):
    from plugins.db_kb.shard_drafts import status_local
    pack, units, _ = handoff
    work = pack / "tasks/A/work"
    draft = _replies(pack, units)[0]
    serve_units(pack, "A", [next(iter(units))])
    write_json(work / "return.json", draft)
    review = {**read_json(work.parent / "review.template.json"), "verdict": "需合并",
              "reason": "Review the shared source with another dispatched shard", "related_shards": ["B_truncated"]}
    write_json(work / "review.json", review)
    before = (work / "return.json").read_bytes()
    status = status_local(work)
    assert not status["ready_to_submit"] and "related_shards[0]" in status["review_errors"][0]
    assert "B_truncated" in status["review_errors"][0]
    with pytest.raises(ValueError, match=r"review.related_shards\[0\]"):
        submit_work(work)
    assert not (pack / "returns/A.json").exists() and (work / "return.json").read_bytes() == before
    assert "related_shards[0]" in pack_status(pack)["tasks"]["A"]["review_error"]
    # The caller fixes the ID; no validator rewrites its reason or judgement.
    review["related_shards"] = ["B"]
    write_json(work / "review.json", review)
    assert status_local(work)["ready_to_submit"]
    assert submit_work(work)["status"] == "accepted"
    assert read_json(work / "review.json") == review


def test_deferred_review_reference_is_identified_without_accepting_it():
    from plugins.db_kb.shard_assembly import validate_classification_review
    review = {"plan_id": "plan", "shard_id": "active", "verdict": "合理", "reason": "Needs a deferred source",
              "related_shards": ["deferred"]}
    with pytest.raises(ValueError, match="deferred shard"):
        validate_classification_review(review, plan_id="plan", shard_id="active",
                                       active_shards={"active"}, deferred_shards={"deferred"})
    review["related_shards"] = []
    validate_classification_review(review, plan_id="plan", shard_id="active", active_shards={"active"})


def test_entry_sets_process_workdir_temp_and_shard(handoff):
    pack, _, _ = handoff
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        pytest.skip("PowerShell session unavailable")
    for sid in ("A", "B"):
        folder = pack / "tasks" / sid
        assert read_json(folder / "work/return.json") == read_json(folder / "return.template.json")
        result = subprocess.run([
            shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
            ". $env:DBKB_TEST_ENTRY; @((Get-Location).Path, $env:TEMP, $env:TMP, $env:TMPDIR, "
            "$env:DBKB_PACK, $env:DBKB_SHARD) | ConvertTo-Json -Compress",
        ], env={**os.environ, "DBKB_TEST_ENTRY": str(folder / "enter.ps1")}, check=True, capture_output=True)
        work = folder / "work"
        assert json.loads(result.stdout) == [str(work), *[str(work / "tmp")] * 3, str(pack), sid]


@pytest.mark.parametrize("shell_name", ["pwsh", "powershell"])
def test_entry_native_json_pipeline_needs_no_bom_workaround(handoff, shell_name):
    shell = shutil.which(shell_name)
    if not shell:
        pytest.skip(f"{shell_name} unavailable")
    pack, _, _ = handoff
    result = subprocess.run([
        shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
        "$ErrorActionPreference = 'Stop'; . $env:DBKB_TEST_ENTRY; "
        "& $env:DBKB_TEST_PYTHON -c 'import json; print(json.dumps(dict(ok=True)))' | "
        "& $env:DBKB_TEST_PYTHON -c 'import json,sys; print(json.dumps(json.load(sys.stdin)))'; "
        "exit $LASTEXITCODE",
    ], env={**os.environ, "DBKB_TEST_ENTRY": str(pack / "tasks/A/enter.ps1"),
            "DBKB_TEST_PYTHON": sys.executable}, capture_output=True)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert not result.stdout.startswith(b"\xef\xbb\xbf")
    assert json.loads(result.stdout.decode("utf-8")) == {"ok": True}


def test_submit_binds_slot_validates_and_preserves_revisions(handoff):
    pack, units, _ = handoff
    slot = pack / "tasks/A"
    work = slot / "work"
    a, b = _replies(pack, units)
    dest = pack / "returns/A.json"
    write_json(work / "return.json", b)
    with pytest.raises(ValueError, match="assigned workspace"):
        submit_work(work)
    assert not (pack / "returns/B.json").exists()
    write_json(work / "return.json", a)
    with pytest.raises(ValueError, match="not been served"):
        submit_work(work)
    assert not dest.exists()
    serve_units(pack, "A", [next(iter(units))])
    first = submit_work(work)["revision"]
    assert submit_work(work)["revision"] == first
    assert read_json(slot / "revisions" / f"{first}.json") == a
    a["nodes"][0]["detail"] = "Rechecked the evidence"
    write_json(work / "return.json", a)
    with pytest.raises(ValueError, match=first):
        submit_work(work)
    assert read_json(dest) == read_json(slot / "revisions" / f"{first}.json")
    second = submit_work(work, replaces=first)["revision"]
    assert second != first and read_json(slot / "revisions" / f"{second}.json") == read_json(dest) == a
    (work / "note.md").write_text("optional", encoding="utf-8")
    review = {**read_json(slot / "review.template.json"), "verdict": "待判断", "reason": "cross-shard check"}
    write_json(work / "review.json", review)
    status = pack_status(pack, validate=True)
    assert status["tasks"]["A"]["revision"] == second and status["tasks"]["B"]["status"] == "missing"
    assert status["tasks"]["A"]["iteration_note"] == "tasks/A/work/note.md"
    assert status["tasks"]["A"]["review"] == review


def test_legacy_pack_has_no_worker_path_requirement(handoff):
    pack, units, _ = handoff
    manifest = read_json(pack / "manifest.json")
    manifest.pop("worker_layout")
    write_json(pack / "manifest.json", manifest)
    reply = _replies(pack, units)[0]
    write_json(pack / "returns/A.json", reply)
    serve_units(pack, "A", [next(iter(units))])
    (pack / "notes/A.md").write_text("older note", encoding="utf-8")
    status = pack_status(pack, validate=True)["tasks"]["A"]
    assert status["status"] == "validated" and status["iteration_note"] == "notes/A.md"


def test_parallel_publishers_cannot_silently_swap_the_first_return(tmp_path):
    slot = tmp_path / "tasks/A"
    slot.mkdir(parents=True)
    barrier = Barrier(2)
    def publish(detail):
        barrier.wait(timeout=10)
        try:
            return publish_reply(tmp_path, "A", {"detail": detail}, replaces=None)
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, ("one", "two")))
    revisions = [r for r in results if r is not None]
    assert len(revisions) == 1
    assert read_json(tmp_path / "returns/A.json") == read_json(slot / "revisions" / f"{revisions[0]}.json")
