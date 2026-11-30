"""Regenerate neutral browser fixtures from the actual read projections; no models."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from plugins.db_kb.asset_model import DataObjectNode, KnowledgeAssets, ObjectRelationEdge
from plugins.db_kb.asset_projection import get_catalog, get_domain, get_node, get_edge
from plugins.db_kb.graph_view import build_graph_view

names = {"a": "环路甲", "b": "环路乙", "c": "独立自环", "d": "关联甲", "e": "关联乙",
         "f": "上游输入", "g": "中间加工", "h": "最终结果", "i": "晚消费维表", "j": "孤立未知",
         "k": "关联独立甲", "l": "关联独立乙", "m": "关联独立丙", "n": "旧布局来源", "o": "未来布局来源"}
nodes = {}
for key, title in names.items():
    raw = {"node_id": f"node_{key}", "object": {"type": "table", "name": f"table_{key}", "schema": "fixture"},
           "title": title, "business_definition": f"{title}的合成定义，仅用于前端拓扑验收。", "domain_ids": ["dom_synthetic"],
           "fields": [{"field_id": "id", "name": "id", "meaning": "合成标识字段"}]}
    if key in ("f", "g", "h", "i"):
        raw["position"] = {"stage": {"f": "upstream", "g": "intermediate", "h": "result", "i": "reference"}[key], "basis": "direct"}
        raw["basis"] = "direct"
    nodes[f"node_{key}"] = DataObjectNode(raw)
edges = {}
for identity, source, target, title in [("ab", "a", "b", "甲到乙"), ("ba", "b", "a", "乙到甲"), ("aa", "a", "a", "甲的回环"),
    ("cc", "c", "c", "独立自环关系"), ("fg", "f", "g", "输入到加工"), ("gh", "g", "h", "加工到结果"), ("ih", "i", "h", "维表晚消费")]:
    edges[f"edge_{identity}"] = ObjectRelationEdge({"edge_id": f"edge_{identity}", "kind": "lineage", "from_node_id": f"node_{source}", "to_node_id": f"node_{target}", "title": title})
for identity, keys, title in [("anchor", "bde", "三端锚定关联"), ("group", "klm", "三端独立关联")]:
    edges[f"edge_{identity}"] = ObjectRelationEdge({"edge_id": f"edge_{identity}", "kind": "association", "node_ids": [f"node_{key}" for key in keys], "title": title})
metadata = {"kb_id": "synthetic", "catalog_id": "synthetic", "format_version": "0.2", "title": "拓扑合成验收目录", "domains": {
    "dom_synthetic": {"name": "综合拓扑域", "node_ids": list(nodes), "entry_node_ids": ["node_f"]},
    "dom_dag": {"name": "简单加工域", "node_ids": [f"node_{k}" for k in "fghi"], "entry_node_ids": ["node_f"]}}}
assets = KnowledgeAssets(root=ROOT, metadata=metadata, nodes=nodes, edges=edges, texts={}, source_versions={}, occurrences={},
    domain_index={"dom_synthetic": set(nodes), "dom_dag": {f"node_{k}" for k in "fghi"}}, text_target_index={}, evidence_index={})
views = {domain or "all": build_graph_view(assets, domain=domain) for domain in (None, "dom_synthetic", "dom_dag")}
# Rendering-only compatibility controls; the production graph algorithm never emits these legacy/future values.
for view in views.values():
    for node in view["nodes"]:
        if node["node_id"] == "node_n":
            node["layout"].update(layout_source="cycle_fallback", layout_source_label="旧版环路兜底")
        elif node["node_id"] == "node_o":
            node["layout"].update(layout_source="future_layout", layout_source_label="未来布局来源")
result = {"catalog": get_catalog(assets), "graphs": views,
          "domains": {id: get_domain(assets, id) for id in metadata["domains"]},
          "nodes": {id: get_node(assets, id) for id in nodes}, "edges": {id: get_edge(assets, edge_id=id) for id in edges}}
Path(__file__).with_name("synthetic.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
print("Wrote synthetic.json from real graph and semantic projections")
