"""Descriptive, comparable metrics; none is a semantic acceptance score."""
from __future__ import annotations

from collections import Counter
from math import comb
from statistics import median

from .contracts import validate_judgments, validate_result


def _owners(result):
    return {nid: c["cluster_id"] for c in result["clusters"] for nid in c["member_ids"]}


def _partition_comparison(current, baseline):
    a, b = _owners(current), _owners(baseline)
    # Partial experiments compare only assigned targets; report coverage separately.
    b = {nid: b[nid] for nid in a}
    pairs = comb(len(a), 2)
    both = sum(comb(n, 2) for n in Counter((a[k], b[k]) for k in a).values())
    same_a = sum(comb(n, 2) for n in Counter(a.values()).values())
    same_b = sum(comb(n, 2) for n in Counter(b.values()).values())
    expected = same_a * same_b / pairs if pairs else 0
    denominator = (same_a + same_b) / 2 - expected
    return {"pair_agreement": (pairs - same_a - same_b + 2 * both) / pairs if pairs else 1.0,
            "adjusted_rand_index": (both - expected) / denominator if denominator else 1.0,
            "split_pairs": same_b - both, "merged_pairs": same_a - both,
            "overlap_counts": [{"cluster_id": ca, "baseline_cluster_id": cb, "member_count": n}
                               for (ca, cb), n in sorted(Counter((a[k], b[k]) for k in a).items())]}


def evaluate(case, result, judgments=None, *, allow_unassigned=False):
    validate_result(result, case, allow_unassigned=allow_unassigned)
    owners = _owners(result)
    unassigned = sorted(set(case['target_node_ids']) - owners.keys())
    name_ids = {t["table_name"]: t["node_id"] for t in case["tables"]}
    core_edges, external_edges, cuts = 0, 0, 0
    for edge in case["sql_view"]["compressed_lineage_edges"]:
        left, right = name_ids.get(edge["from_table"]), name_ids.get(edge["to_table"])
        if left in owners and right in owners:
            core_edges += 1
            cuts += owners[left] != owners[right]
        else:
            external_edges += 1
    docs = {d["document_id"]: d for d in case["documents"]}
    families = {f["family_id"]: f for f in case["families"]}
    tables = {t["node_id"]: t for t in case["tables"]}
    unit_chars = {u["unit_id"]: u["char_count"] for u in case["evidence_units"]}
    doc_counts, reads = Counter(), Counter()
    workload = []
    for cluster in result["clusters"]:
        doc_counts.update(cluster.get("document_ids", []))
        unit_ids = set(cluster.get("evidence_unit_ids", []))
        for ids, lookup in ((cluster["member_ids"], tables), (cluster.get("document_ids", []), docs),
                            (cluster.get("family_ids", []), families)):
            for item in ids:
                unit_ids.update(lookup[item]["evidence_unit_ids"])
        reads.update(unit_ids)
        workload.append({"cluster_id": cluster["cluster_id"], "core_tables": len(cluster["member_ids"]),
                         "documents": len(cluster.get("document_ids", [])),
                         "evidence_units": len(unit_ids), "evidence_chars": sum(unit_chars[u] for u in unit_ids)})
    sizes = [row["core_tables"] for row in workload]
    chars = [row["evidence_chars"] for row in workload]
    evaluation = {"status": "not_evaluated", "pairs": 0, "accuracy": None, "violations": []}
    if judgments is not None:
        pairs = validate_judgments(judgments, case)
        excluded = [p for p in pairs if p['left'] not in owners or p['right'] not in owners]
        pairs = [p for p in pairs if p['left'] in owners and p['right'] in owners]
        violations = [p for p in pairs if (owners[p["left"]] == owners[p["right"]]) != (p["expected"] == "together")]
        evaluation = {"status": "evaluated" if pairs else "not_evaluated", "pairs": len(pairs),
                      "accuracy": (len(pairs) - len(violations)) / len(pairs) if pairs else None,
                      "violations": violations, "unassigned_pairs_excluded": excluded}
    return {"case_id": case["case_id"], "cluster_count": len(sizes), "target_count": len(owners),
            "size": {"min": min(sizes, default=0), "median": median(sizes) if sizes else 0,
                     "max": max(sizes, default=0), "singletons": sizes.count(1)},
            "sql_structure": {"core_core_edges": core_edges, "cut_edges": cuts,
                              "cut_ratio": cuts / core_edges if core_edges else None,
                              "external_edges_excluded": external_edges},
            "documents": {"total": len(docs), "assigned": len(doc_counts),
                          "unassigned_ids": sorted(set(docs) - doc_counts.keys()),
                          "assignments": sum(doc_counts.values()),
                          "repeated_assignments": sum(n - 1 for n in doc_counts.values()),
                          "baseline_unmatched_routes": len(case.get("baseline_unmatched_documents", []))},
            "reading_proxy": {"total_chars": sum(chars), "max_cluster_chars": max(chars, default=0),
                              "unique_chars": sum(unit_chars[u] for u in reads),
                              "repeated_chars": sum(unit_chars[u] * (n - 1) for u, n in reads.items()),
                              "note": "Evidence union by ownership/routing; not tokens or actual agent cost."},
            "clusters": workload, "baseline_comparison": _partition_comparison(result, case["baseline"]),
            "business_judgments": evaluation, "domain_candidate_count": len(result.get("domain_candidates", [])),
            "coverage": {"total_targets": len(case['target_node_ids']), "assigned_targets": len(owners),
                         "unassigned_node_ids": unassigned,
                         "comparison_scope": "assigned_targets" if unassigned else "all_targets"},
            "notes": ["Low cut ratio or high baseline agreement alone does not imply good business boundaries.",
                      "Unassigned documents may be standalone knowledge; coverage is not a maximize-all objective."]}
