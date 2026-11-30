from __future__ import annotations

from datetime import date
import hashlib
from pathlib import Path
import re

import pytest
import yaml

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.engine import KBWorkspace


def _dump(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def _load(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _append_edge(root: Path, edge: dict) -> None:
    path = root / "graph/edges.yaml"
    data = _load(path)
    data["edges"].append(edge)
    _dump(path, data)


def _assert_edge_validation_error(root: Path, edge: dict, message: str) -> None:
    _append_edge(root, edge)
    with pytest.raises(ValueError) as error:
        load_knowledge_assets(root)
    text = str(error.value)
    assert edge["edge_id"] in text
    assert str(root / "graph/edges.yaml") in text
    assert re.search(message, text)


def _write_text(
    root: Path, frontmatter: dict, body: str = "# 测试\n", filename: str | None = None
) -> Path:
    name = filename or str(frontmatter.get("text_id", "broken"))
    path = root / "texts" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        + yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False)
        + "---\n"
        + body,
        encoding="utf-8",
    )
    return path


def _script_version(
    root: Path,
    *,
    version_id: str = "probe-v1",
    code: str = "select 1;\n",
    code_path: str = "scripts/probe.sql",
    **overrides,
) -> dict:
    path = root / code_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(code.encode("utf-8"))
    version = {
        "version_id": version_id,
        "code_path": code_path,
        "content_sha256": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "validation": {"status": "unexecuted"},
    }
    version.update(overrides)
    return version


def _write_script_text(root: Path, version: dict, *, text_id: str = "probe") -> None:
    _write_text(
        root,
        {
            "text_id": text_id,
            "kind": "script",
            "title": "Probe",
            "domain_ids": ["dispatch"],
            "links": [
                {"target_type": "node", "target_id": "shipment", "role": "describes"}
            ],
            "script_versions": [version],
        },
    )


def test_load_three_core_assets_and_query_indexes(asset_root):
    assets = load_knowledge_assets(asset_root)

    assert set(assets.nodes) == {"shipment", "calendar", "daily_dispatch"}
    assert set(assets.edges) == {"lineage-shipment", "lineage-calendar"}
    assert assets.texts["metric"].body.startswith("# 发运量")
    assert assets.nodes["shipment"].raw["extensions"]["example"]["future_metric"] == 7
    assert assets.domain_index["warehouse"] == {"shipment"}
    assert assets.text_target_index[("node", "daily_dispatch")] == {"metric"}
    assert assets.evidence_index["src-v1"] == {
        ("node", "shipment"),
        ("node", "calendar"),
        ("node", "daily_dispatch"),
        ("edge", "lineage-shipment"),
        ("text", "metric"),
    }
    impacts = assets.source_impacts("src-v2")
    assert impacts["source"]["availability"] == "unavailable"
    assert impacts["occurrences"] == [{"path": "a.sql"}, {"path": "copies/a.sql"}]
    assert impacts["automatic_review_update"] is False
    assert impacts["review_candidates"] == [
        {"target_type": "edge", "target_id": "lineage-shipment"},
        {"target_type": "node", "target_id": "calendar"},
        {"target_type": "node", "target_id": "daily_dispatch"},
        {"target_type": "node", "target_id": "shipment"},
        {"target_type": "text", "target_id": "metric"},
    ]


def test_loader_rejects_dangling_references(asset_root):
    load_knowledge_assets(asset_root)
    path = asset_root / "graph/edges.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["edges"][0]["to_node_id"] = "missing"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    with pytest.raises(ValueError, match=r"Unknown node reference.*missing"):
        load_knowledge_assets(asset_root)


def test_loader_accepts_association_edge(asset_root):
    _append_edge(
        asset_root,
        {
            "edge_id": "assoc",
            "kind": "association",
            "node_ids": ["shipment", "calendar"],
        },
    )

    assets = load_knowledge_assets(asset_root)

    assert assets.edges["assoc"].endpoints == {"shipment", "calendar"}
    assert {e["edge_id"] for e in assets.node_detail("calendar")["edges"]} == {
        "assoc",
        "lineage-calendar",
    }


def test_loader_accepts_lineage_edge_without_transformation_id(asset_root):
    _append_edge(
        asset_root,
        {
            "edge_id": "direct",
            "kind": "lineage",
            "from_node_id": "shipment",
            "to_node_id": "calendar",
        },
    )

    assets = load_knowledge_assets(asset_root)

    assert assets.edges["direct"].endpoints == {"shipment", "calendar"}


@pytest.mark.parametrize(
    ("edge", "message"),
    [
        (
            {"edge_id": "bad", "node_ids": ["shipment", "calendar"]},
            r"kind",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "derived",
                "node_ids": ["shipment", "calendar"],
            },
            r"kind",
        ),
        (
            {
                "edge_id": "bad",
                "kind": ["association"],
                "node_ids": ["shipment", "calendar"],
            },
            r"kind",
        ),
        ({"edge_id": "bad", "kind": "association"}, r"node_ids"),
        (
            {"edge_id": "bad", "kind": "association", "node_ids": "shipment"},
            r"node_ids",
        ),
        (
            {"edge_id": "bad", "kind": "association", "node_ids": {"shipment": 1}},
            r"node_ids",
        ),
        (
            {"edge_id": "bad", "kind": "association", "node_ids": ["shipment"]},
            r"node_ids",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "association",
                "node_ids": ["shipment", "shipment"],
            },
            r"duplicate",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "association",
                "node_ids": ["shipment", ""],
            },
            r"node_ids\[1\]",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "association",
                "node_ids": ["shipment", 7],
            },
            r"node_ids\[1\]",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "association",
                "node_ids": ["shipment", "ghost"],
            },
            r"ghost",
        ),
        (
            {"edge_id": "bad", "kind": "lineage", "to_node_id": "daily_dispatch"},
            r"from_node_id",
        ),
        (
            {"edge_id": "bad", "kind": "lineage", "from_node_id": "shipment"},
            r"to_node_id",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "lineage",
                "from_node_id": 7,
                "to_node_id": "daily_dispatch",
            },
            r"from_node_id",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "lineage",
                "from_node_id": "shipment",
                "to_node_id": [],
            },
            r"to_node_id",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "lineage",
                "from_node_id": "",
                "to_node_id": "daily_dispatch",
            },
            r"from_node_id",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "lineage",
                "from_node_id": "ghost",
                "to_node_id": "daily_dispatch",
            },
            r"ghost",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "lineage",
                "from_node_id": "shipment",
                "to_node_id": "ghost",
            },
            r"ghost",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "lineage",
                "from_node_id": "shipment",
                "to_node_id": "daily_dispatch",
                "transformation_id": 7,
            },
            r"transformation_id",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "lineage",
                "from_node_id": "shipment",
                "to_node_id": "daily_dispatch",
                "transformation_id": [],
            },
            r"transformation_id",
        ),
        (
            {
                "edge_id": "bad",
                "kind": "lineage",
                "from_node_id": "shipment",
                "to_node_id": "daily_dispatch",
                "transformation_id": "",
            },
            r"transformation_id",
        ),
    ],
)
def test_loader_rejects_malformed_edges(asset_root, edge, message):
    _assert_edge_validation_error(asset_root, edge, message)


def test_load_does_not_modify_assets_or_create_legacy_files(asset_root):
    before = {
        p.relative_to(asset_root): p.read_bytes()
        for p in asset_root.rglob("*")
        if p.is_file()
    }
    load_knowledge_assets(asset_root)
    after = {
        p.relative_to(asset_root): p.read_bytes()
        for p in asset_root.rglob("*")
        if p.is_file()
    }
    assert after == before
    assert not (asset_root / "domains").exists()
    assert not (asset_root / "OPEN_QUESTIONS.md").exists()


def test_search_handles_yaml_dates_and_sets(asset_root):
    path = asset_root / "graph/nodes.yaml"
    data = _load(path)
    data["nodes"][0]["updated_at"] = date(2026, 10, 24)
    data["nodes"][0]["tags"] = {"alpha", "beta"}
    _dump(path, data)

    assets = load_knowledge_assets(asset_root)

    assert [n["node_id"] for n in assets.search("2026-10-24")["nodes"]] == ["shipment"]
    assert [n["node_id"] for n in assets.search("alpha")["nodes"]] == ["shipment"]
    assert assets.search("2026-10-24")["nodes"][0]["updated_at"] == date(2026, 10, 24)


@pytest.mark.parametrize(
    ("items", "message"),
    [
        ({}, r"items.*list"),
        (["bad"], r"items\[0\].*mapping"),
        ([{"occurrences": []}], r"items\[0\].*source_version_id"),
        (
            [{"source_version_id": "", "occurrences": []}],
            r"items\[0\].*source_version_id",
        ),
        (
            [{"source_version_id": 7, "occurrences": []}],
            r"items\[0\].*source_version_id",
        ),
        ([{"source_version_id": "src-v1", "occurrences": {}}], r"occurrences.*list"),
        (
            [{"source_version_id": "src-v1", "occurrences": ["bad"]}],
            r"occurrences\[0\].*mapping",
        ),
    ],
)
def test_loader_rejects_malformed_snapshot_items(asset_root, items, message):
    path = asset_root / "sources/snapshots/s1.yaml"
    data = _load(path)
    data["items"] = items
    _dump(path, data)

    with pytest.raises(ValueError, match=message):
        load_knowledge_assets(asset_root)


def test_query_facade_returns_deep_copies(asset_root):
    assets = load_knowledge_assets(asset_root)

    search = assets.search()
    shipment = next(n for n in search["nodes"] if n["node_id"] == "shipment")
    shipment["extensions"]["example"]["future_metric"] = 99
    shipment["domain_ids"].append("mutated")
    metric = next(t for t in search["texts"] if t["text_id"] == "metric")
    metric["claims"][0]["text"] = "mutated"
    metric["body"] = "mutated"

    fresh_search = assets.search()
    fresh_shipment = next(
        n for n in fresh_search["nodes"] if n["node_id"] == "shipment"
    )
    fresh_metric = next(t for t in fresh_search["texts"] if t["text_id"] == "metric")
    assert fresh_shipment["extensions"]["example"]["future_metric"] == 7
    assert "mutated" not in fresh_shipment["domain_ids"]
    assert fresh_metric["claims"][0]["text"] == "发运量按日统计"
    assert fresh_metric["body"].startswith("# 发运量")

    node = assets.node_detail("shipment")
    node["node"]["extensions"]["example"]["future_metric"] = 99
    node["edges"].clear()
    node["text_ids"].append("ghost")
    fresh_node = assets.node_detail("shipment")
    assert fresh_node["node"]["extensions"]["example"]["future_metric"] == 7
    assert {e["edge_id"] for e in fresh_node["edges"]} == {"lineage-shipment"}
    assert "ghost" not in fresh_node["text_ids"]

    text = assets.text_detail("metric")
    text["claims"][0]["text"] = "mutated"
    text["body"] = "mutated"
    fresh_text = assets.text_detail("metric")
    assert fresh_text["claims"][0]["text"] == "发运量按日统计"
    assert fresh_text["body"].startswith("# 发运量")

    view = assets.domain_view("dispatch")
    view["nodes"][0]["object"]["name"] = "mutated"
    view["texts"][0]["claims"][0]["text"] = "mutated"
    fresh_view = assets.domain_view("dispatch")
    assert fresh_view["nodes"][0]["object"]["name"] != "mutated"
    assert fresh_view["texts"][0]["claims"][0]["text"] == "发运量按日统计"

    impacts = assets.source_impacts("src-v2")
    impacts["source"]["availability"] = "mutated"
    impacts["occurrences"][0]["path"] = "mutated"
    impacts["review_candidates"].clear()
    fresh_impacts = assets.source_impacts("src-v2")
    assert fresh_impacts["source"]["availability"] == "unavailable"
    assert fresh_impacts["occurrences"] == [{"path": "a.sql"}, {"path": "copies/a.sql"}]
    assert fresh_impacts["review_candidates"]

    overview = assets.overview()
    overview["domains"]["dispatch"]["name"] = "mutated"
    assert assets.overview()["domains"]["dispatch"]["name"] == "发运"


@pytest.mark.parametrize(
    ("frontmatter", "message"),
    [
        ({"kind": "metric", "title": "Broken"}, r"text_id"),
        ({"text_id": "bad", "title": "Broken"}, r"kind"),
        ({"text_id": "bad", "kind": "metric", "links": {}}, r"links.*list"),
        (
            {"text_id": "bad", "kind": "metric", "domain_ids": ["missing"]},
            r"Unknown.*domain.*missing",
        ),
        (
            {
                "text_id": "bad",
                "kind": "metric",
                "links": [
                    {
                        "target_type": "node",
                        "target_id": "daily_dispatch",
                        "role": "bogus",
                    }
                ],
            },
            r"link role",
        ),
        (
            {
                "text_id": "bad",
                "kind": "metric",
                "links": [{"target_type": "node", "target_id": "daily_dispatch"}],
            },
            r"link role",
        ),
    ],
)
def test_loader_rejects_malformed_text_structure(asset_root, frontmatter, message):
    _write_text(asset_root, frontmatter)

    with pytest.raises(ValueError, match=message):
        load_knowledge_assets(asset_root)


@pytest.mark.parametrize(
    ("target_type", "target_id"),
    [
        ("field", "shipment.id"),
        ("text", "metric"),
        ("domain", "dispatch"),
        ("transformation", "rebuild"),
        ("global", "global"),
    ],
)
def test_text_links_accept_supported_targets(asset_root, target_type, target_id):
    _write_text(
        asset_root,
        {
            "text_id": "linked",
            "kind": "note",
            "links": [
                {
                    "target_type": target_type,
                    "target_id": target_id,
                    "role": "describes",
                }
            ],
        },
    )

    assets = load_knowledge_assets(asset_root)

    assert assets.text_target_index[(target_type, target_id)] == {"linked"}


def test_text_links_reject_invalid_target_type(asset_root):
    _write_text(
        asset_root,
        {
            "text_id": "linked",
            "kind": "note",
            "links": [
                {
                    "target_type": "bogus",
                    "target_id": "shipment",
                    "role": "describes",
                }
            ],
        },
    )

    with pytest.raises(ValueError, match=r"Unknown text target.*bogus"):
        load_knowledge_assets(asset_root)


def test_loader_rejects_duplicate_field_ids(asset_root):
    path = asset_root / "graph/nodes.yaml"
    data = _load(path)
    data["nodes"][0]["fields"] = [{"field_id": "id"}, {"field_id": "id"}]
    _dump(path, data)

    with pytest.raises(ValueError, match=r"Duplicate field_id.*shipment"):
        load_knowledge_assets(asset_root)


def test_script_evidence_is_indexed(asset_root):
    version = _script_version(
        asset_root,
        evidence=[
            {"source_version_id": "src-v1", "locator": {"lines": [1, 1]}},
        ],
    )
    _write_script_text(asset_root, version)

    assets = load_knowledge_assets(asset_root)

    assert ("text", "probe") in assets.evidence_index["src-v1"]


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda version: version.update({"content_sha256": "0" * 64}),
            r"hash mismatch",
        ),
        (
            lambda version: version.update({"validation": {"status": "unknown"}}),
            r"validation status",
        ),
        (lambda version: version.update({"validation": None}), r"validation"),
        (lambda version: version.pop("code_path"), r"code_path"),
        (lambda version: version.pop("content_sha256"), r"content_sha256"),
        (lambda version: version.update({"code_path": None}), r"code_path"),
    ],
)
def test_loader_rejects_invalid_script_versions(asset_root, mutate, message):
    version = _script_version(asset_root)
    mutate(version)
    _write_script_text(asset_root, version)

    with pytest.raises(ValueError, match=message):
        load_knowledge_assets(asset_root)


def test_loader_rejects_non_list_script_versions(asset_root):
    _write_text(
        asset_root,
        {
            "text_id": "bad",
            "kind": "script",
            "script_versions": {},
        },
    )

    with pytest.raises(ValueError, match=r"script_versions.*list"):
        load_knowledge_assets(asset_root)


def test_loader_rejects_duplicate_script_version_ids(asset_root):
    first = _script_version(
        asset_root, version_id="dup", code_path="scripts/a.sql", code="a"
    )
    _write_script_text(asset_root, first, text_id="a")
    second = _script_version(
        asset_root, version_id="dup", code_path="scripts/b.sql", code="b"
    )
    _write_script_text(asset_root, second, text_id="b")

    with pytest.raises(ValueError, match=r"Duplicate script version"):
        load_knowledge_assets(asset_root)


def test_loader_rejects_unknown_supersedes(asset_root):
    path = asset_root / "sources/snapshots/s1.yaml"
    data = _load(path)
    data["versions"][1]["supersedes"] = "missing"
    _dump(path, data)

    with pytest.raises(ValueError, match=r"supersedes.*missing"):
        load_knowledge_assets(asset_root)


def test_source_impacts_include_source_without_supersedes(asset_root):
    impacts = load_knowledge_assets(asset_root).source_impacts("src-v1")

    assert impacts["occurrences"] == [{"path": "a.sql"}, {"path": "copies/a.sql"}]
    assert impacts["review_candidates"] == [
        {"target_type": "edge", "target_id": "lineage-shipment"},
        {"target_type": "node", "target_id": "calendar"},
        {"target_type": "node", "target_id": "daily_dispatch"},
        {"target_type": "node", "target_id": "shipment"},
        {"target_type": "text", "target_id": "metric"},
    ]


def test_source_impacts_follow_full_supersede_chain(asset_root):
    snapshot_path = asset_root / "sources/snapshots/s1.yaml"
    snapshot = _load(snapshot_path)
    snapshot["versions"].append(
        {
            "source_version_id": "src-v3",
            "sha256": "c" * 64,
            "availability": "original",
            "supersedes": "src-v2",
        }
    )
    snapshot["items"].extend(
        [
            {
                "source_item_id": "item-2",
                "source_version_id": "src-v2",
                "occurrences": [{"path": "b.sql"}],
            },
            {
                "source_item_id": "item-3",
                "source_version_id": "src-v3",
                "occurrences": [{"path": "c.sql"}],
            },
        ]
    )
    _dump(snapshot_path, snapshot)
    nodes_path = asset_root / "graph/nodes.yaml"
    nodes = _load(nodes_path)
    nodes["nodes"][1]["evidence"].append(
        {
            "source_version_id": "src-v2",
            "locator": {"lines": [9, 10]},
        }
    )
    _dump(nodes_path, nodes)

    impacts = load_knowledge_assets(asset_root).source_impacts("src-v3")

    assert impacts["occurrences"] == [
        {"path": "c.sql"},
        {"path": "b.sql"},
        {"path": "a.sql"},
        {"path": "copies/a.sql"},
    ]
    assert {"target_type": "node", "target_id": "calendar"} in impacts[
        "review_candidates"
    ]
    assert {"target_type": "node", "target_id": "shipment"} in impacts[
        "review_candidates"
    ]


def test_source_impacts_guards_against_supersede_cycles():
    from plugins.db_kb.asset_model import KnowledgeAssets, SourceVersion

    assets = KnowledgeAssets(
        root=Path("."),
        metadata={},
        nodes={},
        edges={},
        texts={},
        source_versions={
            "v1": SourceVersion({"source_version_id": "v1", "supersedes": "v2"}),
            "v2": SourceVersion({"source_version_id": "v2", "supersedes": "v1"}),
        },
        occurrences={},
        domain_index={},
        text_target_index={},
        evidence_index={},
    )

    with pytest.raises(ValueError, match=r"cycle"):
        assets.source_impacts("v1")


def test_loader_rejects_supersede_cycle(asset_root):
    path = asset_root / "sources/snapshots/s1.yaml"
    data = _load(path)
    data["versions"].append(
        {
            "source_version_id": "src-v3",
            "sha256": "c" * 64,
            "availability": "original",
            "supersedes": "src-v2",
        }
    )
    data["versions"][0]["supersedes"] = "src-v3"
    _dump(path, data)

    with pytest.raises(ValueError, match=r"cycle"):
        load_knowledge_assets(asset_root)


def test_evidence_index_ignores_extensions(asset_root):
    path = asset_root / "graph/nodes.yaml"
    data = _load(path)
    data["nodes"][0]["extensions"]["hidden"] = {
        "evidence": [{"source_version_id": "src-hidden", "locator": {"lines": [1, 1]}}],
        "claims": [
            {
                "evidence": [
                    {"source_version_id": "src-hidden-2", "locator": {"lines": [1, 1]}},
                ]
            }
        ],
    }
    _dump(path, data)

    assets = load_knowledge_assets(asset_root)

    assert "src-hidden" not in assets.evidence_index
    assert "src-hidden-2" not in assets.evidence_index
    assert ("node", "shipment") in assets.evidence_index["src-v1"]


@pytest.mark.parametrize(
    ("evidence", "message"),
    [
        ({}, r"evidence.*list"),
        (["bad"], r"evidence\[0\].*mapping"),
        ([{"locator": {"lines": [1, 1]}}], r"source_version_id"),
        (
            [{"source_version_id": 5, "locator": {"lines": [1, 1]}}],
            r"source_version_id",
        ),
        ([{"source_version_id": "src-v1"}], r"locator"),
        ([{"source_version_id": "src-v1", "locator": None}], r"locator"),
    ],
)
def test_loader_rejects_malformed_node_evidence(asset_root, evidence, message):
    path = asset_root / "graph/nodes.yaml"
    data = _load(path)
    data["nodes"][0]["evidence"] = evidence
    _dump(path, data)

    with pytest.raises(ValueError, match=message):
        load_knowledge_assets(asset_root)


def test_loader_rejects_malformed_claim_evidence(asset_root):
    _write_text(
        asset_root,
        {
            "text_id": "bad",
            "kind": "metric",
            "claims": [
                {"claim_id": "c1", "evidence": [{"source_version_id": "src-v1"}]}
            ],
        },
    )

    with pytest.raises(ValueError, match=r"locator"):
        load_knowledge_assets(asset_root)


def test_loader_rejects_malformed_script_evidence(asset_root):
    version = _script_version(asset_root, evidence=[{"source_version_id": "src-v1"}])
    _write_script_text(asset_root, version)

    with pytest.raises(ValueError, match=r"locator"):
        load_knowledge_assets(asset_root)


@pytest.mark.parametrize(
    ("kwargs", "nodes", "edges", "texts"),
    [
        (
            {},
            {"shipment", "calendar", "daily_dispatch"},
            {"lineage-shipment", "lineage-calendar"},
            {"metric"},
        ),
        ({"domain": "warehouse"}, {"shipment"}, set(), set()),
        (
            {"domain": "dispatch"},
            {"shipment", "calendar", "daily_dispatch"},
            set(),
            {"metric"},
        ),
        ({"kind": "node"}, {"shipment", "calendar", "daily_dispatch"}, set(), set()),
        ({"kind": "edge"}, set(), {"lineage-shipment", "lineage-calendar"}, set()),
        ({"kind": "metric"}, set(), set(), {"metric"}),
        ({"query": "发运量"}, set(), set(), {"metric"}),
        ({"query": "rebuild"}, set(), {"lineage-shipment", "lineage-calendar"}, set()),
    ],
)
def test_search_filters(asset_root, kwargs, nodes, edges, texts):
    result = load_knowledge_assets(asset_root).search(**kwargs)

    assert {n["node_id"] for n in result["nodes"]} == nodes
    assert {e["edge_id"] for e in result["edges"]} == edges
    assert {t["text_id"] for t in result["texts"]} == texts


@pytest.mark.parametrize(
    ("method", "argument"),
    [
        ("node_detail", "missing"),
        ("text_detail", "missing"),
        ("domain_view", "missing"),
        ("source_impacts", "missing"),
    ],
)
def test_facade_raises_key_error_for_unknown_ids(asset_root, method, argument):
    assets = load_knowledge_assets(asset_root)

    with pytest.raises(KeyError, match=argument):
        getattr(assets, method)(argument)


def test_loader_rejects_wrong_format_version(asset_root):
    path = asset_root / "kb.yaml"
    data = _load(path)
    data["format_version"] = "0.1"
    _dump(path, data)

    with pytest.raises(ValueError, match=r"format_version"):
        load_knowledge_assets(asset_root)


@pytest.mark.parametrize(
    ("relative", "key"),
    [
        ("graph/nodes.yaml", "nodes"),
        ("graph/edges.yaml", "edges"),
    ],
)
def test_loader_rejects_duplicate_graph_ids(asset_root, relative, key):
    path = asset_root / relative
    data = _load(path)
    data[key].append(dict(data[key][0]))
    _dump(path, data)

    with pytest.raises(ValueError, match=rf"Duplicate {key[:-1]}_id"):
        load_knowledge_assets(asset_root)


def test_loader_rejects_duplicate_text_ids(asset_root):
    original = (asset_root / "texts/metric.md").read_text(encoding="utf-8")
    (asset_root / "texts/metric-copy.md").write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match=r"Duplicate text_id"):
        load_knowledge_assets(asset_root)


def test_loader_rejects_duplicate_source_version_ids(asset_root):
    path = asset_root / "sources/snapshots/s1.yaml"
    data = _load(path)
    data["versions"].append(dict(data["versions"][0]))
    _dump(path, data)

    with pytest.raises(ValueError, match=r"Duplicate source_version_id"):
        load_knowledge_assets(asset_root)


def test_workspace_loads_v02_and_exposes_shared_queries(asset_root):
    workspace = KBWorkspace(kb_root=asset_root)
    before = {p.relative_to(asset_root): p.read_bytes()
              for p in asset_root.rglob("*") if p.is_file()}
    status = workspace.sync_from_disk()
    assert status["asset_format"] == "0.2"
    assert status["node_count"] == 3
    assert workspace.get_asset_node("shipment")["node"]["node_id"] == "shipment"
    assert workspace.search_assets("发运量")["texts"][0]["text_id"] == "metric"
    after = {p.relative_to(asset_root): p.read_bytes()
             for p in asset_root.rglob("*") if p.is_file()}
    assert after == before


def test_workspace_bad_reload_keeps_previous_assets(asset_root):
    workspace = KBWorkspace(kb_root=asset_root)
    workspace.sync_from_disk()
    previous = workspace.assets
    (asset_root / "graph/nodes.yaml").write_text("nodes: [", encoding="utf-8")
    with pytest.raises(yaml.YAMLError):
        workspace.sync_from_disk()
    assert workspace.assets is previous


def test_v02_demo_traces_contract_and_views():
    root = Path("docs/examples/material_driven_kb_v2/kb")
    assets = load_knowledge_assets(root)
    assert len(assets.nodes) == 3
    assert assets.domain_index["warehouse"] == {"node_shipment"}
    assert {
        e.raw["transformation_id"]
        for e in assets.edges.values()
        if e.raw["kind"] == "lineage"
    } == {"rebuild-daily"}
    assert assets.text_target_index[("node", "node_daily_dispatch")]
    assert any(not t.raw.get("links") for t in assets.texts.values())
    impacts = assets.source_impacts("src_rebuild_v2")
    assert impacts["automatic_review_update"] is False
    assert impacts["review_candidates"]
    from plugins.db_kb.asset_views import render_asset_views

    pages = render_asset_views(assets)
    for relative, content in pages.items():
        assert (root / relative).read_text(encoding="utf-8") == content
    scripts = [t for t in assets.texts.values() if t.raw["kind"] == "script"]
    assert scripts
    for script in scripts:
        assert all(
            v["validation"]["status"] == "unexecuted"
            for v in script.raw["script_versions"]
        )


def test_v02_demo_topology_graph_sort_and_stage_fallback():
    root = Path("docs/examples/material_driven_kb_v2/kb")
    assets = load_knowledge_assets(root)

    full_topo = assets.topology()
    assert len(full_topo["layers"]) == 2
    assert full_topo["layers"][0]["node_ids"] == [
        "node_shipment",
        "node_warehouse_calendar",
    ]
    assert full_topo["layers"][1]["node_ids"] == ["node_daily_dispatch"]

    nodes_by_id = {n["node_id"]: n for n in full_topo["nodes"]}
    assert nodes_by_id["node_shipment"]["layout"]["layout_source"] == "graph_sort"
    assert nodes_by_id["node_shipment"]["basis"] == "direct"
    assert nodes_by_id["node_warehouse_calendar"]["basis"] == "inferred"
    assert nodes_by_id["node_daily_dispatch"]["basis"] == "verified"

    # Field-mounted texts on node_shipment.status must be surfaced in field_links and linked_texts
    assert "status" in nodes_by_id["node_shipment"]["field_links"]
    status_texts = {
        t["text_id"] for t in nodes_by_id["node_shipment"]["field_links"]["status"]
    }
    assert {"dispatch_count", "count_conflict"} <= status_texts

    # Script code preview is populated on script_versions
    rebuild_text = next(
        t for t in full_topo["texts"] if t["text_id"] == "rebuild_daily"
    )
    assert all(
        "INSERT INTO ops.daily_dispatch" in v["code_preview"]
        for v in rebuild_text["script_versions"]
    )

    # In warehouse domain view, node_shipment has no in-domain lineage edges, so it falls back to stage_direct
    wh_topo = assets.topology(domain="warehouse")
    assert len(wh_topo["layers"]) == 1
    assert wh_topo["layers"][0]["node_ids"] == ["node_shipment"]
    assert wh_topo["nodes"][0]["layout"]["layout_source"] == "stage_direct"
    assert wh_topo["nodes"][0]["position"]["stage"] == "upstream"


def test_topology_cycle_and_isolated_stage_fallback(asset_root):
    nodes_path = asset_root / "graph/nodes.yaml"
    nodes_data = _load(nodes_path)
    nodes_data["nodes"][0]["position"] = {"stage": "upstream", "basis": "verified"}
    nodes_data["nodes"][1]["position"] = {"stage": "reference", "basis": "inferred"}
    nodes_data["nodes"][2]["position"] = {"stage": "result", "basis": "direct"}
    _dump(nodes_path, nodes_data)

    # Introduce a lineage cycle between shipment and daily_dispatch
    _append_edge(
        asset_root,
        {
            "edge_id": "cycle-back",
            "kind": "lineage",
            "from_node_id": "daily_dispatch",
            "to_node_id": "shipment",
            "basis": "inferred",
        },
    )

    assets = load_knowledge_assets(asset_root)
    topo = assets.topology()
    by_id = {n["node_id"]: n for n in topo["nodes"]}
    assert by_id["shipment"]["layout"]["in_cycle"] is True
    assert by_id["shipment"]["layout"]["layout_source"] == "supernode_scc"
    assert by_id["shipment"]["layout"]["layer_index"] == by_id["daily_dispatch"]["layout"]["layer_index"]
    assert by_id["daily_dispatch"]["layout"]["in_cycle"] is True
    assert by_id["calendar"]["layout"]["in_cycle"] is False


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda data: data["nodes"][0].update({"basis": "bogus"}),
            r"Invalid basis.*node shipment",
        ),
        (
            lambda data: data["nodes"][0]["fields"][0].update({"basis": "bogus"}),
            r"Invalid basis.*fields\[0\]",
        ),
        (
            lambda data: data["nodes"][0].update({"position": "not-a-dict"}),
            r"position.*mapping",
        ),
        (
            lambda data: data["nodes"][0].update({"position": {"stage": "bogus"}}),
            r"Invalid position\.stage",
        ),
        (
            lambda data: data["nodes"][0].update(
                {"position": {"stage": "upstream", "basis": "bogus"}}
            ),
            r"Invalid basis.*position",
        ),
    ],
)
def test_loader_rejects_invalid_node_basis_or_position(asset_root, mutate, message):
    path = asset_root / "graph/nodes.yaml"
    data = _load(path)
    mutate(data)
    _dump(path, data)

    with pytest.raises(ValueError, match=message):
        load_knowledge_assets(asset_root)


def test_catalog_manifest_and_field_mapping_basis(asset_root):
    # Replace kb.yaml with catalog.yaml using catalog_id
    kb_yaml = asset_root / "kb.yaml"
    manifest = _load(kb_yaml)
    manifest.pop("kb_id", None)
    manifest["catalog_id"] = "catalog_alpha"
    catalog_yaml = asset_root / "catalog.yaml"
    _dump(catalog_yaml, manifest)
    kb_yaml.unlink()

    # Add field_mappings with item-level basis on lineage edge
    edges_path = asset_root / "graph/edges.yaml"
    edges_data = _load(edges_path)
    for edge in edges_data["edges"]:
        if edge["kind"] == "lineage":
            edge["field_mappings"] = [
                {
                    "from_field": "shipment.shipped_at",
                    "to_field": "daily_dispatch.stat_date",
                    "basis": "inferred",
                }
            ]
    _dump(edges_path, edges_data)

    assets = load_knowledge_assets(asset_root)
    assert assets.catalog_id == "catalog_alpha"
    assert assets.kb_id == "catalog_alpha"

    topo = assets.topology()
    assert topo["catalog_id"] == "catalog_alpha"
    lineage_edge = next(e for e in topo["edges"] if e["kind"] == "lineage")
    mapping = lineage_edge["raw"]["field_mappings"][0]
    assert mapping["resolved_basis"] == "inferred"
    assert "推理得出" in mapping["resolved_basis_label"]


def test_workspace_multi_catalog_list_and_switch(asset_root, tmp_path):
    import shutil

    # Create a second catalog in tmp_path
    second_root = tmp_path / "catalog_two"
    shutil.copytree(asset_root, second_root)
    manifest_two = _load(second_root / "kb.yaml")
    manifest_two["catalog_id"] = "catalog_two"
    manifest_two["kb_id"] = "catalog_two"
    manifest_two["title"] = "Second Catalog"
    _dump(second_root / "kb.yaml", manifest_two)

    ws = KBWorkspace(kb_root=asset_root)
    ws.sync_from_disk()
    ws.register_catalog_root(second_root)

    listing = ws.list_catalogs()
    assert listing["active_catalog_id"] == "fixture"
    ids = {c["catalog_id"] for c in listing["catalogs"]}
    assert {"fixture", "catalog_two"} <= ids

    switched = ws.switch_catalog(catalog_id="catalog_two")
    assert switched["catalog_id"] == "catalog_two"
    assert ws.get_asset_overview()["catalog_id"] == "catalog_two"


def test_four_block_contract_across_three_asset_types():
    root = Path("docs/examples/material_driven_kb_v2/kb")
    assets = load_knowledge_assets(root)
    topo = assets.topology()

    canonical_keys = {"meta", "business", "mounts", "version_and_issues"}

    # 1. DataObjectNode 4-block contract
    shipment = next(n for n in topo["nodes"] if n["node_id"] == "node_shipment")
    assert set(shipment["blocks"].keys()) == canonical_keys
    assert shipment["blocks"]["meta"]["fqn"] == "ops.shipment"
    assert "发运作业明细流水" in shipment["blocks"]["business"]["business_definition"]
    assert shipment["blocks"]["business"]["effect_outlook"]["basis"] == "inferred"
    fields_by_id = {
        f["field_id"]: f for f in shipment["blocks"]["business"]["fields"]
    }
    assert "全局唯一主键" in fields_by_id["shipment_id"]["usage_note"]
    assert "rebuild_daily" in fields_by_id["status"]["usage_note"]
    # Structural relations (Block 2) are strictly separated from TextAsset mounts (Block 3)
    rel_edge_ids = {
        r["edge_id"] for r in shipment["blocks"]["business"]["structural_relations"]
    }
    assert {"edge_shipment_daily_dispatch", "edge_shipment_calendar"} <= rel_edge_ids
    assert "probe_status" in shipment["blocks"]["mounts"]["sql_script_refs"]

    # Semi-structured natural language + field anchors in Block 4
    node_summary_lines = shipment["blocks"]["version_and_issues"]["summary_lines"]
    assert any(
        line.startswith("[整表溯源 · ops.shipment]") for line in node_summary_lines
    )
    assert any(
        line.startswith("[字段 · ops.shipment.status] ⚠ 口径冲突")
        for line in node_summary_lines
    )
    assert any(
        line.startswith("[字段 · ops.shipment.shipped_at] ⚠ 待确认")
        for line in node_summary_lines
    )

    # 2. ObjectRelationEdge 4-block contract
    edge = next(
        e for e in topo["edges"] if e["edge_id"] == "edge_shipment_daily_dispatch"
    )
    assert set(edge["blocks"].keys()) == canonical_keys
    assert edge["blocks"]["business"]["effect_outlook"]["basis"] == "conflict"
    assert "rebuild_daily" in edge["blocks"]["mounts"]["sql_script_refs"]
    edge_summary_lines = edge["blocks"]["version_and_issues"]["summary_lines"]
    assert any(
        "⚠ 版本演进 — 源自 src_rebuild_v2" in line for line in edge_summary_lines
    )
    assert any(
        line.startswith(
            "[字段映射 · node_shipment.status ➡ node_daily_dispatch.dispatch_count] ⚠ 口径冲突"
        )
        for line in edge_summary_lines
    )

    # 3. TextAsset 4-block contract (Script as Long-SQL SSOT)
    script_text = next(
        t for t in topo["texts"] if t["text_id"] == "rebuild_daily"
    )
    assert set(script_text["blocks"].keys()) == canonical_keys
    assert script_text["blocks"]["meta"]["is_sql_ssot"] is True
    assert script_text["blocks"]["business"]["is_sql_ssot"] is True
    script_lines = script_text["blocks"]["version_and_issues"]["summary_lines"]
    assert any(
        line.startswith("[脚本版本 · rebuild_v2] ⚠ 未执行验证 (unexecuted)")
        for line in script_lines
    )

    # Detail facade methods also expose the same 4-block structure
    assert set(assets.node_detail("node_shipment")["blocks"].keys()) == canonical_keys
    assert set(assets.edge_detail("edge_shipment_daily_dispatch")["blocks"].keys()) == canonical_keys
    assert set(assets.text_detail("rebuild_daily")["blocks"].keys()) == canonical_keys


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda data: data["nodes"][0].update({"business_definition": ""}),
            r"business_definition.*non-empty string",
        ),
        (
            lambda data: data["nodes"][0].update({"effect_outlook": 123}),
            r"effect_outlook.*non-empty string or mapping",
        ),
        (
            lambda data: data["nodes"][0].update(
                {"effect_outlook": {"text": "ok", "basis": "bogus"}}
            ),
            r"Invalid basis.*effect_outlook",
        ),
        (
            lambda data: data["nodes"][0]["fields"][0].update({"usage_note": ""}),
            r"usage_note.*non-empty string",
        ),
    ],
)
def test_loader_rejects_invalid_four_block_contract_fields(
    asset_root, mutate, message
):
    path = asset_root / "graph/nodes.yaml"
    data = _load(path)
    mutate(data)
    _dump(path, data)

    with pytest.raises(ValueError, match=message):
        load_knowledge_assets(asset_root)



