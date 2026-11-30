"""Published bytes -> versioned locations -> decoded reads -> observed references."""
import hashlib
import json
from pathlib import Path
import shutil

import pytest
import yaml

from core.text_io import decode_bytes_auto, matching_lines
from core.tools import file_tools
from plugins.db_kb.asset_projection import Projection
from plugins.db_kb.asset_queries import inspect_script, search
from plugins.db_kb.catalog_files import CatalogFiles, published_path
from plugins.db_kb.qa_runner import ReadOnlyCatalogSession, deterministic_reference_check


def register_script(root, code, *, encoding="utf-8-sig", versions=1):
    rows = []
    for i in range(versions):
        relative = f"scripts/arbitrary-folder/source-{i}.sql"
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = code.encode(encoding)
        path.write_bytes(raw)
        rows.append({"version_id": f"scriptver_{i:024x}", "source_version_id": "src-v1",
                     "code_path": relative, "content_sha256": hashlib.sha256(raw).hexdigest(),
                     "language": "sql", "validation": {"status": "unexecuted"}})
    metadata = {"text_id": "script_" + "a" * 24, "kind": "script", "title": "Encoded script",
                "links": [{"target_type": "node", "target_id": "shipment", "role": "describes"},
                          {"target_type": "edge", "target_id": "lineage-shipment", "role": "describes"}],
                "script_versions": rows}
    (root / "texts/not-the-asset-id.md").write_text(
        "---\n" + yaml.safe_dump(metadata, allow_unicode=True) + "---\n说明正文\n", encoding="utf-8")
    return metadata


@pytest.mark.parametrize("encoding", ["utf-8-sig", "gb18030"])
@pytest.mark.parametrize("backend", ["rg", "python"])
def test_version_location_decoding_and_file_evidence_roundtrip(asset_root, encoding, backend):
    if backend == "rg" and not shutil.which("rg"):
        pytest.skip("rg unavailable")
    code = "-- 原始说明\r\nSELECT '意向接听', id\r\nFROM ops.shipment;\r\n"
    raw = register_script(asset_root, code, encoding=encoding)
    session = ReadOnlyCatalogSession(asset_root)
    session.files.backend = backend
    assert len(session.schemas) == 10
    projection = Projection(session.assets)
    text = projection.get_text(raw["text_id"])
    location = text["script_versions"][0]
    assert location["document_id"] == raw["script_versions"][0]["version_id"]
    assert text["text_abs_path"].endswith("not-the-asset-id.md")
    assert projection.get_node("shipment")["linked_texts"][0]["abs_path"] == location["abs_path"]
    assert projection.get_edge("lineage-shipment")["linked_texts"][0]["abs_path"] == location["abs_path"]
    located = inspect_script(session.assets, scripts=[raw["text_id"]])
    document = located["documents"][location["version_id"]]
    assert document["abs_path"] == location["abs_path"]
    assert document["logical_matches"][0]["statement_lines"] == [2, 3]
    found = search(session.assets, "意向接听", asset_kinds=["script"], search_scopes=["script_code"])
    hits = [hit for domain in found["domains"] for asset in domain["assets"] for hit in asset["matches"]]
    assert hits[0]["locator"]["abs_path"] == location["abs_path"]
    content, trace = session.dispatch("read_file", json.dumps({"path": location["abs_path"], "offset": 2, "limit": 1}))
    read = json.loads(content)
    assert trace["success"] and read["lines"][0]["text"] == code.splitlines()[1]
    assert {"kind": "script_id", "value": raw["text_id"]} in trace["observed_references"]
    receipt = trace["observed_file_reads"][0]
    assert receipt["read_ranges"] == [{"start_line": 2, "end_line": 2, "column_start": 0, "column_end": len(code.splitlines()[1])}]
    result, found = session.dispatch("grep", json.dumps({"path": location["abs_path"], "pattern": "意向接听", "context_lines": 1}))
    result = json.loads(result)
    assert found["success"] and result["matches"][0]["hit_line"] == 2
    assert [r["text"] for r in result["matches"][0]["lines"]] == code.splitlines()
    assert result["matches"][0]["backend"] == backend
    text_content, text_trace = session.dispatch("read_file", json.dumps({"path": text["text_abs_path"]}))
    assert text_trace["success"]
    assert {"kind": "text_id", "value": raw["text_id"]} in text_trace["observed_references"]
    assert hashlib.sha256(Path(location["abs_path"]).read_bytes()).hexdigest() == location["content_sha256"]


def test_multiple_versions_are_not_collapsed_or_given_a_default_path(asset_root):
    raw = register_script(asset_root, "SELECT 1;", versions=2)
    session = ReadOnlyCatalogSession(asset_root)
    projection = Projection(session.assets)
    linked = projection.get_node("shipment")["linked_texts"][0]
    assert linked["version_count"] == 2 and "abs_path" not in linked
    versions = projection.get_text(**linked["versions_query"])["script_versions"]
    assert len({v["document_id"] for v in versions}) == 2
    assert len({v["abs_path"] for v in versions}) == 2
    inspected = inspect_script(session.assets, scripts=[raw["text_id"]])
    assert set(inspected["documents"]) == {version["version_id"] for version in versions}


def test_sandbox_denies_unpublished_paths_and_unregistered_files(asset_root, tmp_path):
    register_script(asset_root, "SELECT 1;")
    (asset_root / "scripts/gold.json").write_text("secret", encoding="utf-8")
    outside = tmp_path / "gold.json"
    outside.write_text("secret", encoding="utf-8")
    session = ReadOnlyCatalogSession(asset_root)
    for path in ("sources/snapshots/s1.yaml", "graph/nodes.yaml", "catalog.yaml", "runs/gold.json",
                 "scripts/gold.json", "texts/unknown.md", "scripts/../sources/snapshots/s1.yaml",
                 "scripts/arbitrary-folder/source-0.sql:secret", str(outside), "."):
        for name, args in (("read_file", {"path": path}), ("grep", {"path": path, "pattern": "secret"})):
            content, trace = session.dispatch(name, json.dumps(args))
            assert not trace["success"], (path, content)
            assert not trace.get("observed_references")
    # Directory search cannot silently include an unregistered answer-bearing file.
    _, trace = session.dispatch("grep", '{"path":"scripts","pattern":"secret"}')
    assert not trace["success"]


def test_resolved_paths_cannot_cross_areas_through_links(asset_root, tmp_path):
    (asset_root / "scripts").mkdir()
    target = asset_root / "sources/snapshots/s1.yaml"
    link = asset_root / "scripts/escape.sql"
    try:
        link.symlink_to(target)
    except OSError:
        import _winapi
        bridge = asset_root / "scripts/bridge"
        _winapi.CreateJunction(str(asset_root / "sources"), str(bridge))
        with pytest.raises(PermissionError):
            published_path(asset_root, bridge / "snapshots/s1.yaml")
    else:
        with pytest.raises(PermissionError):
            published_path(asset_root, link)
    directory = asset_root / "views"
    try:
        directory.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        import _winapi
        _winapi.CreateJunction(str(tmp_path), str(directory))
    with pytest.raises(PermissionError):
        published_path(asset_root, directory, directory=True)


def test_file_windows_continue_long_lines_without_loss_and_empty_reads_observe_nothing(asset_root):
    code = "-- " + "长" * 26000 + "\nSELECT 1;\n"
    raw = register_script(asset_root, code, encoding="gb18030")
    session = ReadOnlyCatalogSession(asset_root)
    args = {"path": raw["script_versions"][0]["code_path"], "limit": 1}
    pieces = []
    while args:
        result, trace = session.dispatch("read_file", json.dumps(args))
        assert trace["success"] and len(result) < 50000
        result = json.loads(result)
        pieces.extend(row["text"] for row in result["lines"] if row["line_number"] == 1)
        args = result["next_query"]
    assert "".join(pieces) == code.splitlines()[0]
    _, trace = session.dispatch("read_file", json.dumps({"path": raw["script_versions"][0]["code_path"], "offset": 3}))
    assert trace["success"] and not trace["observed_references"] and not trace["observed_file_reads"]


def test_grep_pagination_is_complete_and_tracks_only_returned_ranges(asset_root):
    raw = register_script(asset_root, "\n".join(f"SELECT {i};" for i in range(60)))
    session = ReadOnlyCatalogSession(asset_root)
    session.files.backend = "python"
    args = {"path": "scripts", "pattern": "select", "case_sensitive": False, "context_lines": 0, "limit": 7}
    hits = []
    while args:
        result, trace = session.dispatch("grep", json.dumps(args))
        assert trace["success"]
        result = json.loads(result)
        hits.extend(m["hit_line"] for m in result["matches"])
        assert len(trace["observed_file_reads"]) == len(result["matches"])
        args = result["next_query"]
    assert hits == list(range(1, 61))
    _, trace = session.dispatch("grep", '{"path":"scripts","pattern":"absent"}')
    assert trace["success"] and not trace["observed_references"]


def test_many_short_lines_and_long_grep_contexts_stay_bounded(asset_root):
    raw = register_script(asset_root, "\n" * 2000 + ("SELECT " + "x" * 2000 + "\n") * 20)
    session = ReadOnlyCatalogSession(asset_root)
    session.files.backend = "python"
    path = raw["script_versions"][0]["code_path"]
    result, trace = session.dispatch("read_file", json.dumps({"path": path, "limit": 2000}))
    assert trace["success"] and len(result) < 50000
    args = {"path": path, "pattern": "SELECT", "context_lines": 5, "limit": 100}
    hits = []
    while args:
        content, trace = session.dispatch("grep", json.dumps(args))
        assert trace["success"] and len(content) < 50000
        result = json.loads(content)
        hits.extend(row["hit_line"] for row in result["matches"])
        args = result["next_query"]
    assert hits == list(range(2001, 2021))


def test_views_and_index_are_readable_but_changes_invalidate_session(asset_root):
    (asset_root / "views").mkdir()
    view = asset_root / "views/domain.md"
    view.write_text("# Published view\n", encoding="utf-8")
    (asset_root / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    session = ReadOnlyCatalogSession(asset_root)
    for path in ("views/domain.md", "INDEX.md"):
        _, trace = session.dispatch("read_file", json.dumps({"path": path}))
        assert trace["success"] and trace["observed_file_reads"]
        assert not trace["observed_references"]  # Do not guess IDs from view filenames.
    view.write_text("changed view\n", encoding="utf-8")
    _, trace = session.dispatch("read_file", '{"path":"views/domain.md"}')
    assert trace["error_code"] == "catalog_changed"


def test_reference_check_does_not_accept_ids_only_in_arguments_or_errors():
    identity = "node_" + "b" * 24
    report = {"reported_evidence": [identity], "tool_trace": [
        {"success": False, "arguments": {"path": identity}, "arguments_preview": identity}],
        "messages": [{"role": "tool", "content": json.dumps({"status": "error", "error": identity})}]}
    checked = deterministic_reference_check(report)
    assert not checked["all_verified"] and checked["unobserved_references"] == [identity]
    report["messages"].append({"role": "tool", "content": json.dumps({"node_id": identity})})
    assert deterministic_reference_check(report)["all_verified"]


def test_file_paths_and_unobserved_q12_claim_are_not_evidence():
    identity = "script_" + "b" * 24
    claim = "claim_e85d6429889b2ecfa0ff6"  # Frozen Q12 unobserved-reference regression.
    report = {"reported_evidence": [identity, claim], "messages": [{"role": "tool", "content": json.dumps({
        "status": "ok", "path": f"scripts/{identity}/{claim}.sql", "lines": [{"text": "SELECT 1;"}],
        "file_reads": [{"references": [{"script_id": "script_" + "a" * 24}]}]})}]}
    assert deterministic_reference_check(report)["unobserved_references"] == [identity, claim]


@pytest.mark.parametrize("backend", ["rg", "python"])
def test_host_file_tools_share_encoding_and_line_numbers(tmp_path, monkeypatch, backend):
    if backend == "rg" and not shutil.which("rg"):
        pytest.skip("rg unavailable")
    path = tmp_path / "encoded.sql"
    code = "-- 首行\r\nSELECT '中文';\r\n-- 尾行\r\n"
    path.write_bytes(code.encode("gb18030"))
    handler = getattr(file_tools, "_grep_" + backend)
    kwargs = {"timeout": 10} if backend == "rg" else {}
    result = json.loads(handler(str(path), "中文", "*", context_lines=1, **kwargs))
    assert result["count"] == 1
    assert [row["text"] for row in result["context"][0]["lines"]] == code.splitlines()
    class Registry:
        def register(self, name, schema, handler, **kwargs):
            self.handler = handler
    registry = Registry()
    monkeypatch.setattr(file_tools, "_validate_path", lambda value: Path(value))
    file_tools.register_read_file(registry)
    read = json.loads(registry.handler({"path": str(path), "offset": 2, "limit": 1}))
    assert read["encoding"] == "gb18030" and read["content"] == "2: SELECT '中文';"


def test_auto_matching_falls_back_only_when_rg_is_missing(monkeypatch):
    import core.text_io as text_io
    def absent(*args, **kwargs):
        raise FileNotFoundError()
    monkeypatch.setattr(text_io.subprocess, "run", absent)
    hits, backend = matching_lines(["首行", "中文命中"], "中文")
    assert hits == [2] and backend == "python"
    assert decode_bytes_auto("中文".encode("gb18030"))[0] == "中文"


@pytest.mark.parametrize("encoding", ["utf-8-sig", "gb18030"])
def test_host_directory_grep_retains_rg_scope_with_decoding(tmp_path, encoding):
    if not shutil.which("rg"):
        pytest.skip("rg unavailable")
    (tmp_path / ".ignore").write_text("ignored.sql\n", encoding="utf-8")
    (tmp_path / "a.sql").write_bytes("SELECT '中文';\n".encode("utf-8-sig"))
    (tmp_path / "b.sql").write_bytes("-- 中文\n".encode(encoding))
    (tmp_path / "ignored.sql").write_bytes("-- 中文\n".encode(encoding))
    (tmp_path / "c.txt").write_text("SELECT 1;\n", encoding="utf-8")
    result = json.loads(file_tools._grep_rg(str(tmp_path), "中文", "*", timeout=10))
    assert result["count"] == 2
    assert {match.split(":", 1)[0] for match in result["matches"]} == {"a.sql", "b.sql"}
    narrowed = json.loads(file_tools._grep_rg(str(tmp_path), "中文", "b.sql", timeout=10))
    assert narrowed["count"] == 1 and narrowed["matches"][0].startswith("b.sql:")
