"""Phase 3 relation-profile candidate with hub suppression and horizontal stage cuts.

All logic is strictly deterministic and domain-agnostic (zero hardcoded table, schema,
or folder names). Follows the pluggable `shard_clustering` strategy contract.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from copy import deepcopy
from itertools import combinations
import math
from typing import Any

from ..processing_contracts import stable_id
from ..clustering_lab.flow_structure import dispersed_consumers
from .deterministic import route_documents
from .signals import build_signals, cosine, lexical_vectors
from .stages import bind_groups, horizontal_stages, sibling_pairs

ALGORITHM_ID = "anchor_relation_profile"
ALGORITHM_VERSION = "2"

DEFAULTS: dict[str, Any] = {
    "fusion": "direct",
    "merge_floor": 0.28,
    "attach_floor": 0.18,
    "ddl_attach_floor": 0.16,
    "defer_unattached_ddl": True,
    "peak_weight": 0.45,
    "sql_weight": 0.62,
    "database_weight": 0.18,
    "text_weight": 0.12,
    "path_weight": 0.08,
    "domain_floor": 0.45,
    "domain_blend": 0.25,
    "document_floor": 0.20,
    "document_routes": 3,
    "max_terms": 192,
    "hub_reader_family_floor": 8,
    "lineage_decay": 0.65,
    "max_shard_active_tables": 18,
    "min_stage_split_tables": 5,
    "write_owner_family_routing": True,
}


def resolve_parameters(parameters: dict[str, Any] | None = None) -> dict[str, Any]:
    supplied = dict(parameters or {})
    unknown = set(supplied) - DEFAULTS.keys()
    if unknown:
        raise ValueError(f"Unknown anchor_relation_profile parameters: {sorted(unknown)}")
    result = {**DEFAULTS, **supplied}
    if result["fusion"] not in {"direct", "coarse_domain"}:
        raise ValueError("Unknown fusion policy")
    for int_key in (
        "max_terms",
        "document_routes",
        "hub_reader_family_floor",
        "max_shard_active_tables",
        "min_stage_split_tables",
    ):
        val = result[int_key]
        if type(val) is not int or val < 1:
            raise ValueError(f"{int_key} must be a positive integer")
    for bool_key in ("defer_unattached_ddl", "write_owner_family_routing"):
        if not isinstance(result[bool_key], bool):
            raise ValueError(f"{bool_key} must be a boolean")
    for float_key in (
        "merge_floor",
        "attach_floor",
        "ddl_attach_floor",
        "peak_weight",
        "sql_weight",
        "database_weight",
        "text_weight",
        "path_weight",
        "domain_floor",
        "domain_blend",
        "document_floor",
        "lineage_decay",
    ):
        val = result[float_key]
        if type(val) not in (int, float) or not math.isfinite(val) or not 0.0 <= float(val) <= 1.0:
            raise ValueError(f"{float_key} must be finite and between 0 and 1")
    if result["merge_floor"] <= 0:
        raise ValueError("merge_floor must be positive")
    return result


def _extract_structural_graph(
    projection: dict[str, Any],
    base_signals: dict[str, Any],
    parameters: dict[str, Any],
) -> dict[str, Any]:
    """Extract directed read/write lineage, table roles, produced hubs, and DDL-only tables."""
    targets: list[str] = base_signals["targets"]
    target_set = set(targets)

    reads_by_fam: dict[str, set[str]] = defaultdict(set)
    writes_by_fam: dict[str, set[str]] = defaultdict(set)
    raw_lineage: set[tuple[str, str]] = set()
    write_evidence = defaultdict(set)
    inputs, identifiers = defaultdict(set), {}

    for row in projection.get("rows", []):
        if row['channel'] == 'D' and isinstance(row['value'], dict) and 'short_identifier' in row['value']:
            identifiers[row['object_id']] = row['value']['short_identifier']
        if row.get("channel") != "S":
            continue
        val = row.get("value")
        oid = row.get("object_id")
        if not isinstance(val, dict) or not oid:
            continue
        rel = val.get("relation")
        others = val.get("object_ids", [])
        if 'has_data_mutation_write' in val:
            write_evidence[oid].add(val['has_data_mutation_write'])
        if rel == "reads":
            reads_by_fam[oid].update(others)
        elif rel == "writes":
            writes_by_fam[oid].update(others)
        elif rel in {"lineage", "statement_lineage"}:
            for dst in others:
                if oid != dst:
                    raw_lineage.add((oid, dst))
        elif rel == 'statement_inputs':
            inputs[oid].update(others)

    all_fams = sorted(set(reads_by_fam) | set(writes_by_fam))
    # Distinguish transformation families (which both read and write, or write <= 4 tables)
    # from pure bulk DDL registry families (which write many tables and read nothing).
    bulk_ddl_fams: set[str] = set()
    transform_fams: set[str] = set()
    for f in all_fams:
        w_t = writes_by_fam[f] & target_set
        r_all = reads_by_fam[f]
        if w_t and not r_all and len(w_t) >= 5:
            bulk_ddl_fams.add(f)
        elif w_t:
            transform_fams.add(f)

    written_by_fams: dict[str, set[str]] = defaultdict(set)
    transform_written_by_fams: dict[str, set[str]] = defaultdict(set)
    read_by_fams: dict[str, set[str]] = defaultdict(set)

    for f in all_fams:
        for t in writes_by_fam[f] & target_set:
            written_by_fams[t].add(f)
            if f in transform_fams:
                transform_written_by_fams[t].add(f)
        for t in reads_by_fam[f] & target_set:
            read_by_fams[t].add(f)

    core_forward: dict[str, set[str]] = defaultdict(set)
    core_reverse: dict[str, set[str]] = defaultdict(set)
    all_upstreams: dict[str, set[str]] = defaultdict(set)

    for u, v in sorted(raw_lineage):
        if v in target_set and u != v:
            all_upstreams[v].add(u)
            if u in target_set:
                core_forward[u].add(v)
                core_reverse[v].add(u)

    for f in transform_fams:
        r_Set = reads_by_fam[f]
        for w in writes_by_fam[f] & target_set:
            all_upstreams[w].update(r_Set - {w})

    # 1. Identify pure DDL / config-only tables (no transformation writes, no reads, no lineage)
    ddl_only_targets: set[str] = set()
    for t in targets:
        has_transform_write = len(transform_written_by_fams[t]) > 0
        has_reads = len(read_by_fams[t]) > 0
        has_lineage = len(core_forward[t]) > 0 or len(core_reverse[t]) > 0
        if write_evidence[t]:
            if True not in write_evidence[t] and not has_reads and not has_lineage:
                ddl_only_targets.add(t)
        elif not has_transform_write and not has_reads and not has_lineage:
            ddl_only_targets.add(t)

    active_targets = [t for t in targets if t not in ddl_only_targets]
    active_set = set(active_targets)

    # 2. Identify Produced Utility / Platform Hubs (`produced_hub_interface`)
    # Tables read by >= hub_reader_family_floor distinct families where external readers dominate
    hub_floor = parameters["hub_reader_family_floor"]
    produced_hubs: set[str] = set()
    for t in active_targets:
        rf_count = len(read_by_fams[t])
        ext_readers = read_by_fams[t] - transform_written_by_fams[t]
        if (rf_count >= hub_floor and len(ext_readers) >= max(4, hub_floor // 2)
                and (len(core_forward[t] & active_set) >= 2
                     or dispersed_consumers(t, ext_readers, writes_by_fam, active_set))):
            produced_hubs.add(t)

    #Also include direct internal chain predecessors that exclusively feed a produced hub
    # (e.g., utility calendar staging tables feeding the final calendar hub)
    hub_support_nodes: set[str] = set(produced_hubs)
    changed = True
    while changed:
        changed = False
        for t in active_targets:
            if t in hub_support_nodes:
                continue
            downs = core_forward[t] & active_set
            if downs and downs <= hub_support_nodes and len(read_by_fams[t] - transform_written_by_fams[t]) <= 2:
                hub_support_nodes.add(t)
                changed = True

    return {
        "targets": targets,
        "active_targets": active_targets,
        "statement_inputs": inputs,
        "identifier_vectors": lexical_vectors(identifiers),
        "ddl_only_targets": sorted(ddl_only_targets),
        "produced_hubs": produced_hubs,
        "hub_support_nodes": hub_support_nodes,
        "reads_by_fam": reads_by_fam,
        "writes_by_fam": writes_by_fam,
        "bulk_ddl_fams": bulk_ddl_fams,
        "transform_fams": transform_fams,
        "written_by_fams": written_by_fams,
        "transform_written_by_fams": transform_written_by_fams,
        "read_by_fams": read_by_fams,
        "core_forward": core_forward,
        "core_reverse": core_reverse,
        "all_upstreams": all_upstreams,
    }


def _build_multi_view_relation_profile(
    struct: dict[str, Any],
    base_signals: dict[str, Any],
    parameters: dict[str, Any],
) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], dict[str, float]], list[tuple[str, ...]]]:
    """Compute 4-view Relation Profile R (direct, multihop, anchor_basin, semantic)."""
    targets = struct["targets"]
    active_set = set(struct["active_targets"])
    produced_hubs = struct["produced_hubs"]
    hub_support = struct["hub_support_nodes"]
    core_forward = struct["core_forward"]
    core_reverse = struct["core_reverse"]
    transform_fams = struct["transform_fams"]
    writes_by_fam = struct["writes_by_fam"]
    reads_by_fam = struct["reads_by_fam"]
    all_upstreams = struct["all_upstreams"]
    base_pairs = base_signals["pairs"]

    # 1. Hub-stopped directed graph on active_targets:
    # Outgoing edges FROM a `produced_hub` to non-hub downstream consumers are severed
    # so utility/calendar/message hubs do not chain unrelated pipelines together.
    eff_forward: dict[str, set[str]] = defaultdict(set)
    eff_reverse: dict[str, set[str]] = defaultdict(set)
    for u in struct["active_targets"]:
        for v in core_forward[u]:
            if v not in active_set or u == v:
                continue
            if u in produced_hubs and v not in hub_support:
                continue
            if (u in hub_support) != (v in hub_support) and u in produced_hubs:
                continue
            eff_forward[u].add(v)
            eff_reverse[v].add(u)

    # 2. Identify sink anchors on the hub-stopped graph and compute reverse basin vectors B[u, anchor]
    sinks = [
        u for u in struct["active_targets"]
        if len(eff_forward[u]) == 0
    ]
    decay = float(parameters["lineage_decay"])
    basin_vectors: dict[str, dict[str, float]] = defaultdict(dict)
    for sink in sinks:
        basin_vectors[sink][sink] = 1.0
        q: deque[tuple[str, int, float]] = deque([(sink, 0, 1.0)])
        visited_best: dict[str, float] = {sink: 1.0}
        while q:
            curr, dist, weight = q.popleft()
            if dist >= 6:
                continue
            for prev_u in eff_reverse[curr]:
                fanout = max(1, len(eff_forward[prev_u]))
                step_w = weight * decay / math.sqrt(fanout)
                if step_w > visited_best.get(prev_u, 0.0) + 1e-6:
                    visited_best[prev_u] = step_w
                    basin_vectors[prev_u][sink] = step_w
                    q.append((prev_u, dist + 1, step_w))

    # Normalize basin vectors for cosine comparison
    norm_basin: dict[str, dict[str, float]] = {}
    for u, vec in basin_vectors.items():
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        norm_basin[u] = {k: v / norm for k, v in vec.items()}

    # 3. Hub-suppressed transformation family co-occurrence
    # For each transformation family f, ignore `produced_hubs` when f is merely reading them!
    co_write_affinity: dict[tuple[str, str], float] = defaultdict(float)
    write_read_affinity: dict[tuple[str, str], float] = defaultdict(float)
    for f in transform_fams:
        w_nodes = sorted((writes_by_fam[f] & active_set))
        r_nodes = sorted((reads_by_fam[f] & active_set) - produced_hubs)
        if len(w_nodes) > 1:
            # Tables written by the same transformation script family (e.g. parallel batch outputs)
            w_strength = min(1.0, 6.0 / max(1, len(w_nodes) - 1))
            # If it's a single-script parallel sink batch (no internal reads among them), keep high cohesion
            if len(struct["written_by_fams"][w_nodes[0]] & transform_fams) == 1:
                w_strength = max(w_strength, 0.78)
            for a, b in combinations(w_nodes, 2):
                co_write_affinity[a, b] = max(co_write_affinity[a, b], w_strength)
        eff_members = sorted(set(w_nodes) | set(r_nodes))
        if len(eff_members) > 1:
            rw_strength = min(1.0, 4.0 / max(1, len(eff_members) - 1))
            for a, b in combinations(eff_members, 2):
                if (a in hub_support) != (b in hub_support):
                    continue
                write_read_affinity[a, b] = max(write_read_affinity[a, b], rw_strength)

    # 4. Hub-suppressed shared upstream IDF specificity
    filtered_upstreams: dict[str, set[str]] = {}
    for u in targets:
        ups = set(all_upstreams[u]) - produced_hubs - hub_support
        filtered_upstreams[u] = ups
    up_freq = Counter(x for ups in filtered_upstreams.values() for x in ups)
    # Exclude overly generic upstream sources read by >= hub_reader_family_floor targets
    hub_upstreams = {
        x for x, cnt in up_freq.items()
        if cnt >= max(8, parameters["hub_reader_family_floor"])
    }
    for u in targets:
        filtered_upstreams[u] -= hub_upstreams

    # 5. Optional coarse_domain candidates from business semantic channels (D, T, P)
    business_raw: dict[tuple[str, str], float] = {}
    for pair, v in base_pairs.items():
        business_raw[pair] = (
            parameters["database_weight"] * v["D"]
            + parameters["text_weight"] * v["T"]
            + parameters["path_weight"] * v["P"]
        )

    candidates: set[tuple[str, ...]] = set()
    if parameters["fusion"] == "coarse_domain":
        business_scale = max(
            1e-9,
            parameters["database_weight"] + parameters["text_weight"] + parameters["path_weight"],
        )
        for a in targets:
            grp = tuple(
                sorted(
                    {a}
                    | {
                        b
                        for b in targets
                        if b != a
                        and business_raw.get(tuple(sorted((a, b))), 0.0)
                        >= parameters["domain_floor"] * business_scale
                    }
                )
            )
            if len(grp) > 1:
                candidates.add(grp)

    domain_affinity: dict[tuple[str, str], float] = {}
    for grp in sorted(candidates):
        w = min(1.0, 4.0 / (len(grp) - 1))
        for pair in combinations(grp, 2):
            domain_affinity[pair] = max(domain_affinity.get(pair, 0.0), w)

    # Combine into pair scores and detailed signal breakdown
    pair_scores_out: dict[tuple[str, str], float] = {}
    pair_details: dict[tuple[str, str], dict[str, float]] = {}

    for a, b in combinations(targets, 2):
        pair = (a, b)
        base_v = base_pairs[pair]

        # Cross-boundary penalty between hub_support infrastructure tables and normal business tables
        is_hub_cross = (a in hub_support) != (b in hub_support) and (a in active_set and b in active_set)

        direct_edge = 1.0 if (b in eff_forward.get(a, ()) or a in eff_forward.get(b, ())) else 0.0
        r_direct = max(direct_edge, co_write_affinity.get(pair, 0.0), write_read_affinity.get(pair, 0.0))

        common_up = filtered_upstreams[a] & filtered_upstreams[b]
        union_up = filtered_upstreams[a] | filtered_upstreams[b]
        up_spec = (
            sum(1.0 / up_freq[x] for x in common_up) / sum(1.0 / up_freq[x] for x in union_up)
            if union_up
            else 0.0
        )

        r_anchor = cosine(norm_basin.get(a, {}), norm_basin.get(b, {})) if (a in norm_basin and b in norm_basin) else 0.0
        r_multihop = max(0.70 * up_spec, 0.75 * r_anchor)

        s_combined = max(r_direct, r_multihop)
        if is_hub_cross:
            s_combined *= 0.08

        semantic = business_raw[pair]
        inputs = struct['statement_inputs']
        vectors = struct['identifier_vectors']
        if (not direct_edge and not r_anchor and inputs[a] and inputs[b] and inputs[a].isdisjoint(inputs[b])
                and a in vectors and b in vectors):
            # Whole-file co-occurrence is weak evidence for two separate outputs
            # with different observed SQL inputs. Retain lexical corroboration.
            specificity = cosine(vectors[a], vectors[b])
            s_combined *= specificity
            semantic *= (0.5 + 0.5 * specificity)
        if parameters["fusion"] == "coarse_domain":
            semantic *= (
                1.0
                - parameters["domain_blend"]
                + parameters["domain_blend"] * domain_affinity.get(pair, 0.0)
            )
        if is_hub_cross:
            semantic *= 0.25

        total_score = parameters["sql_weight"] * s_combined + semantic
        pair_scores_out[pair] = total_score
        pair_details[pair] = {
            "S": round(s_combined, 6),
            "R_direct": round(r_direct, 6),
            "R_multihop": round(r_multihop, 6),
            "R_anchor": round(r_anchor, 6),
            "D": round(base_v["D"], 6),
            "T": round(base_v["T"], 6),
            "P": round(base_v["P"], 6),
        }

    return pair_scores_out, pair_details, sorted(candidates)




def _relation_groups(struct, parameters, pair_scores, pair_details):
    active_targets = struct['active_targets']
    # 1. Agglomerative basin growth on active_targets
    groups: dict[int, tuple[str, ...]] = {i: (t,) for i, t in enumerate(active_targets)}
    links: dict[tuple[int, int], tuple[float, float]] = {
        (i, j): (pair_scores[tuple(sorted((a, b)))], pair_scores[tuple(sorted((a, b)))])
        for i, a in enumerate(active_targets)
        for j, b in enumerate(active_targets)
        if i < j
    }
    decisions: list[dict[str, Any]] = []
    next_id = len(groups)

    while links:
        def _rank_item(item: tuple[tuple[int, int], tuple[float, float]]) -> tuple[float, tuple[str, ...]]:
            (a, b), (total, peak) = item
            avg = total / (len(groups[a]) * len(groups[b]))
            sc = (1.0 - parameters["peak_weight"]) * avg + parameters["peak_weight"] * peak
            return (-sc, tuple(sorted(groups[a] + groups[b])))

        (a, b), (total, peak) = min(links.items(), key=_rank_item)
        avg = total / (len(groups[a]) * len(groups[b]))
        sc = (1.0 - parameters["peak_weight"]) * avg + parameters["peak_weight"] * peak
        if sc < parameters["merge_floor"]:
            break

        merged = tuple(sorted(groups[a] + groups[b]))
        strongest = max(
            (tuple(sorted((x, y))) for x in groups[a] for y in groups[b]),
            key=lambda pair: (pair_scores[pair], pair),
        )
        decisions.append({
            "node_ids": list(merged),
            "phase": "anchor_relation_merge",
            "reason": "Merge exceeds hub-suppressed relation profile affinity floor.",
            "score": round(sc, 6),
            "average": round(avg, 6),
            "peak": round(peak, 6),
            "strongest_pair": list(strongest),
            "signals": pair_details[strongest],
        })
        for other in sorted(set(groups) - {a, b}):
            left = links[tuple(sorted((a, other)))]
            right = links[tuple(sorted((b, other)))]
            links[other, next_id] = (left[0] + right[0], max(left[1], right[1]))
        links = {k: v for k, v in links.items() if a not in k and b not in k}
        del groups[a], groups[b]
        groups[next_id] = merged
        next_id += 1

    current_groups = sorted(groups.values())

    # 2. Active Singleton Absorption: attach 1-table active islands that have strong
    # semantic/upstream affinity (>= attach_floor) to an existing multi-table Shard
    multi_groups = [list(g) for g in current_groups if len(g) > 1]
    single_groups = [g[0] for g in current_groups if len(g) == 1]
    remaining_singletons: list[tuple[str, ...]] = []

    if multi_groups:
        for s_node in single_groups:
            best_idx = -1
            best_score = 0.0
            for idx, m_grp in enumerate(multi_groups):
                affs = [pair_scores[tuple(sorted((s_node, m)))] for m in m_grp]
                sc = (
                    (1.0 - parameters["peak_weight"]) * (sum(affs) / len(affs))
                    + parameters["peak_weight"] * max(affs)
                )
                if sc > best_score:
                    best_score = sc
                    best_idx = idx
            if best_idx >= 0 and best_score >= parameters["attach_floor"]:
                multi_groups[best_idx] = sorted(multi_groups[best_idx] + [s_node])
                decisions.append({
                    "node_ids": list(multi_groups[best_idx]),
                    "phase": "active_singleton_absorption",
                    "score": round(best_score, 6),
                    "reason": "Absorb stranded active singleton via relation profile affinity.",
                })
            else:
                remaining_singletons.append((s_node,))
        current_groups = sorted([tuple(sorted(g)) for g in multi_groups] + remaining_singletons)
    return current_groups, decisions


def anchor_relation_partition(projection, base_signals, parameters, partitioner=None):
    struct = _extract_structural_graph(projection, base_signals, parameters)
    ddl_only_targets = struct['ddl_only_targets']
    if partitioner is None:
        pair_scores, details, domain_candidates = _build_multi_view_relation_profile(struct, base_signals, parameters)
        current_groups, decisions = _relation_groups(struct, parameters, pair_scores, details)
    else:
        current_groups, domain_candidates = partitioner(struct, base_signals, parameters)
        decisions = []

    # 3. Monolithic DAG Stage-Bottleneck Decomposition on oversized Shards
    post_split_groups: list[tuple[str, ...]] = []
    active_families = {n: struct['transform_written_by_fams'][n] & struct['read_by_fams'][n]
                       for n in struct['active_targets']}
    pairs = sibling_pairs(projection, struct['core_forward'], active_families)
    for grp in bind_groups(current_groups, pairs):
        stages, split_decs = horizontal_stages(grp, struct['core_forward'], pairs, parameters)
        post_split_groups.extend(stages)
        decisions.extend(split_decs)

    post_split_groups.sort()
    final_groups = [list(g) for g in post_split_groups]

    # 4. Handle `ddl_only_targets` (attach to highest-affinity active Shard if >= ddl_attach_floor,
    # otherwise defer to `unassigned_node_ids` or keep as standalone per parameter)
    deferred_ddl_nodes: list[str] = []
    for d_node in ddl_only_targets:
        if not post_split_groups:
            if parameters['defer_unattached_ddl']:
                deferred_ddl_nodes.append(d_node)
            else:
                final_groups.append([d_node])
            continue
        best_idx = -1
        best_peak = 0.0
        weights = (parameters['database_weight'], parameters['text_weight'], parameters['path_weight'])
        for idx, grp in enumerate(post_split_groups):
            # Only active members may anchor a companion. A first attachment
            # must not draw further DDL objects in by transitive affinity.
            peak_aff = max(sum(w * base_signals['pairs'][tuple(sorted((d_node, m)))][channel]
                               for w, channel in zip(weights, ('D', 'T', 'P'))) for m in grp)
            peak_aff /= sum(weights) or 1.0
            if peak_aff > best_peak:
                best_peak = peak_aff
                best_idx = idx
            elif peak_aff == best_peak:
                best_idx = -1
        if best_idx >= 0 and best_peak >= parameters["ddl_attach_floor"]:
            final_groups[best_idx] = sorted(final_groups[best_idx] + [d_node])
            decisions.append({
                "node_ids": list(final_groups[best_idx]),
                "phase": "ddl_companion_attachment",
                "peak_score": round(best_peak, 6),
                "reason": "Attach pure-DDL companion table to its host pipeline Shard.",
            })
        elif parameters["defer_unattached_ddl"]:
            deferred_ddl_nodes.append(d_node)
            decisions.append({
                "node_ids": [d_node],
                "phase": "ddl_deferred_pool",
                "best_peak_score": round(best_peak, 6),
                "reason": "Defer standalone pure-DDL table with no active SQL pipeline to micro-iteration pool.",
            })
        else:
            final_groups.append([d_node])

    sorted_final = sorted(tuple(sorted(g)) for g in final_groups)
    meta = {
        "struct": struct,
        "deferred_ddl_nodes": sorted(deferred_ddl_nodes),
    }
    return sorted_final, decisions, domain_candidates, meta


def _route_families_for_group(
    group: tuple[str, ...],
    signals: dict[str, Any],
    struct: dict[str, Any],
    parameters: dict[str, Any],
) -> list[str]:
    """Route script families to a Shard, avoiding upstream hub reader explosion."""
    members = set(group)
    if not parameters.get("write_owner_family_routing", True):
        return sorted(f for f, targets in signals["family_targets"].items() if members & targets)

    writes_by_fam = struct["writes_by_fam"]
    reads_by_fam = struct["reads_by_fam"]
    target_set = set(struct["targets"])
    routed: set[str] = set()

    for f, targets in signals["family_targets"].items():
        w_targets = writes_by_fam.get(f, set()) & target_set
        r_targets = reads_by_fam.get(f, set()) & target_set
        if w_targets:
            # If the script family writes core tables, route it to the Shard(s) owning its written tables!
            if w_targets & members:
                routed.add(f)
        else:
            # Read-only query/check family: route to the Shard(s) owning the queried tables
            if r_targets & members:
                routed.add(f)
    return sorted(routed)


def anchor_relation_strategy(
    projection: dict[str, Any],
    *,
    parameters: dict[str, Any] | None = None,
    rng: Any = None,
    features: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return _run_candidate(projection, parameters, features, None, ALGORITHM_ID)


def _run_candidate(projection, parameters, features, partitioner, algorithm_id):
    if features and features.get("status") != "disabled":
        raise ValueError(f"{algorithm_id} is deterministic only")
    resolved = resolve_parameters(parameters)
    proj_copy = deepcopy(projection)
    base_signals = build_signals(proj_copy, resolved)
    if features and "fixed_core_groups" in features:
        groups = features["fixed_core_groups"]
        decisions, candidates = [], []
        meta = {"struct": _extract_structural_graph(proj_copy, base_signals, resolved), "deferred_ddl_nodes": []}
    else:
        groups, decisions, candidates, meta = anchor_relation_partition(proj_copy, base_signals, resolved, partitioner)
    routes = route_documents(base_signals, groups, resolved)

    clusters = []
    for group, documents in zip(groups, routes, strict=True):
        fids = _route_families_for_group(group, base_signals, meta["struct"], resolved)
        clusters.append({
            "cluster_id": stable_id("cluster", sorted(group)),
            "member_ids": list(group),
            "family_ids": fids,
            "document_ids": documents,
            "document_scores": {
                d: round(max(base_signals["document_links"][d].get(t, 0.0) for t in group), 6)
                for d in documents
            },
            "rationale": f"{algorithm_id} membership with hub isolation and horizontal stage cuts.",
        })

    out: dict[str, Any] = {
        "clusters": clusters,
        "decisions": decisions,
        "domain_candidates": [
            {"candidate_id": stable_id("coarse", grp), "node_ids": list(grp)}
            for grp in candidates
        ],
        "notes": [
            f"Phase 3 Round 2 candidate: {algorithm_id}.",
            f"Produced hubs isolated count: {len(meta['struct']['produced_hubs'])}.",
            f"Deferred standalone DDL-only tables count: {len(meta['deferred_ddl_nodes'])}.",
        ],
    }
    if meta["deferred_ddl_nodes"]:
        out["unassigned_node_ids"] = meta["deferred_ddl_nodes"]
    return out
