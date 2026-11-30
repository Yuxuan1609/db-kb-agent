"""Question-scoped reading ranges over frozen SQL structure.

Ranges index the supplied Unicode text and never carry read receipts. A structure
overview can abbreviate long literal collections. A transformation explanation
keeps all its rules, and a literal lookup returns only matched items plus context.
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from copy import deepcopy
from difflib import SequenceMatcher

from .sql_structure import analyze_sql, _TOKEN, _KEYWORDS


def merge_ranges(ranges):
    merged = []
    for start, end in sorted(ranges):
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(end, merged[-1][1])
        else:
            merged.append([start, end])
    return merged


def _subtract(ranges, excluded):
    for cut_start, cut_end in merge_ranges(excluded):
        retained = []
        for start, end in ranges:
            if cut_start >= end or cut_end <= start:
                retained.append([start, end])
            else:
                if start < cut_start:
                    retained.append([start, cut_start])
                if cut_end < end:
                    retained.append([cut_end, end])
        ranges = retained
    return ranges


def _contains_literal(text, value):
    for match in re.finditer(r"'(?:''|\\.|[^'])*'|\b\d+(?:\.\d+)?\b", text):
        raw = match[0]
        decoded = raw[1:-1].replace("''", "'") if raw.startswith("'") else raw
        if decoded == str(value):
            return True
    return False


def plan_sql_read(text, structure=None, *, purpose="transformation", source_table=None,
                  target_table=None, literal_value=None, sample_items=3):
    """Plan exact original ranges, with explicit scope and conservative fallback.

    ``structure`` only establishes statement/collection shape; it does not prove
    all omitted values. ``literal_lookup`` proves the displayed matched rows.
    ``transformation`` preserves every clause in the selected statement(s).
    """
    if purpose not in {"structure", "transformation", "literal_lookup"}:
        raise ValueError("Unknown SQL reading purpose")
    if type(sample_items) is not int or sample_items < 1:
        raise ValueError("sample_items must be a positive integer")
    if purpose == "literal_lookup" and literal_value is None:
        raise ValueError("A literal lookup requires literal_value")
    parsed = structure if structure is not None else analyze_sql(text)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if parsed.get("text_sha256") != digest:
        raise ValueError("SQL structure belongs to a different source body")
    writes = [row for row in parsed["writes"]
              if (target_table is None or row["physical_target"] == target_table.casefold())
              and (source_table is None or source_table.casefold() in row["physical_reads"])]
    ranges = merge_ranges([row["char_range"] for row in writes])
    fallback = None
    if not writes:
        ranges = [[0, len(text)]] if text else []
        fallback = "No resolved write matches the requested identity; inspect the supplied unit."
    if parsed["status"] == "unsupported":
        fallback = "Unsupported SQL structure; the complete unit is required."
    result = {"schema_version": "sql-reading/1", "text_sha256": digest, "purpose": purpose,
              "required_ranges": ranges, "literal_groups": [], "fallback": fallback,
              "supports": "transformation" if purpose == "transformation" else "structure_only"}
    if fallback:
        result["supports"] = "inspection_only"
        result["planned_chars"] = sum(end - start for start, end in ranges)
        return result
    groups = [group for group in parsed["literal_groups"] if any(
        start <= group["char_range"][0] and group["char_range"][1] <= end for start, end in ranges)]
    if purpose == "structure":
        excluded = []
        for group in groups:
            if group["kind"] not in {"initialization_values", "membership_list"}:
                continue
            items = group["item_ranges"]
            omitted = items[sample_items:]
            if omitted:
                # Item separators carry no additional initialization semantics.
                # Keep one gap per collection rather than millions of comma-only
                # fragments in a large VALUES block.
                excluded.append([omitted[0][0], omitted[-1][1]])
                result["literal_groups"].append({**group, "shown_item_ranges": items[:sample_items],
                                                 "omitted_item_count": len(omitted)})
        ranges = _subtract(ranges, excluded)
    elif purpose == "literal_lookup":
        ranges = [row["header_range"] for row in writes]
        matches = []
        for group in groups:
            if group["kind"] not in {"initialization_values", "membership_list"}:
                continue
            items = [span for span in group["item_ranges"]
                     if _contains_literal(text[slice(*span)], literal_value)]
            ranges.extend(items)
            if items:
                matches.append({**group, "matched_item_ranges": items})
        result["literal_groups"] = matches
        result["supports"] = "matched_items_only"
        result["lookup_found"] = bool(matches)
        if not matches:
            result["fallback"] = "No indexed literal item matched; absence is limited to indexed collections."
    ranges = merge_ranges(ranges)
    result["required_ranges"] = ranges
    result["planned_chars"] = sum(end - start for start, end in ranges)
    return result


def _dated_identifier(value):
    return re.sub(r"20\d{6}|20\d{4}|20\d{2}[-_]\d{2}(?:[-_]\d{2})?", "{date}", value.casefold())


def _version_tokens(unit):
    """Include comments in comparison; whitespace is the only ignored material."""
    text = unit["text"]
    return [{"kind": m.lastgroup, "value": m[0], "char_range": [m.start(), m.end()]}
            for m in _TOKEN.finditer(text) if m.lastgroup != "space"]


def _version_difference(left, right, left_tokens, right_tokens):
    a = [(t["kind"], t["value"]) for t in left_tokens]
    b = [(t["kind"], t["value"]) for t in right_tokens]
    if not a or not b or min(len(a), len(b)) / max(len(a), len(b)) < 0.6:
        return None
    def shape(item):
        kind, value = item
        grammar = kind == "symbol" or kind == "word" and value.casefold() in _KEYWORDS
        return kind, value.casefold() if grammar else "*"
    same_shape = len(a) == len(b) and all(shape(x) == shape(y) for x, y in zip(a, b))
    if same_shape:
        opcodes, begin, previous = [], 0, None
        for index, (x, y) in enumerate(zip(a, b)):
            mode = "equal" if x == y else "replace"
            if previous is not None and mode != previous:
                opcodes.append((previous, begin, index, begin, index))
                begin = index
            previous = mode
        opcodes.append((previous, begin, len(a), begin, len(b)))
    else:
        matcher = SequenceMatcher(None, a, b, autojunk=False)
        if matcher.ratio() < 0.6:
            return None
        opcodes = matcher.get_opcodes()
    changed = sum(max(a1-a0, b1-b0) for op, a0, a1, b0, b1 in opcodes if op != "equal")
    if changed > max(len(a), len(b)) * 0.4:
        return None  # Major rewrites need the complete variant, not a patchwork.

    def span(tokens, start, end, text):
        if start == end:
            point = tokens[start]["char_range"][0] if start < len(tokens) else len(text)
            return [point, point]
        return [tokens[start]["char_range"][0], tokens[end-1]["char_range"][1]]

    differences, shared = [], []
    for op, a0, a1, b0, b1 in opcodes:
        item = {"baseline_range": span(left_tokens, a0, a1, left["text"]),
                "variant_range": span(right_tokens, b0, b1, right["text"])}
        if op == "equal":
            shared.append(item)
        else:
            # Empty insertion/deletion spans need their adjacent surviving
            # syntax as context; otherwise absence cannot be checked locally.
            item.update(operation=op,
                baseline_context_seed=span(left_tokens, max(0, a0-1) if a0 == a1 else a0,
                                           min(len(a), a1+1) if a0 == a1 else a1, left["text"]),
                variant_context_seed=span(right_tokens, max(0, b0-1) if b0 == b1 else b0,
                                          min(len(b), b1+1) if b0 == b1 else b1, right["text"]))
            differences.append(item)
    return differences, shared


def _change_context(unit, span):
    """Select a complete semantic construct; structural gaps expand outward."""
    facts, (lo, hi) = unit["sql_structure"], span
    contexts = [w["header_range"] for w in facts["writes"]]
    for block in facts.get("query_blocks", []):
        contexts += [row["char_range"] for row in [*block["outputs"], *block["clauses"], *block["sources"]]]
        contexts += [s for s in (block.get("projection_range"), block.get("from_range")) if s]
        contexts.append(block["char_range"])
    contexts += [w["char_range"] for w in facts["writes"]]
    matching = [s for s in contexts if s[0] <= lo and hi <= s[1]]
    return min(matching, key=lambda s: s[1]-s[0]) if matching else [0, len(unit["text"])]


def plan_sql_versions(units, reading_plan, *, group_mode="script_family"):
    """Share proven common syntax within one authorized script family and task.

    Every variant retains its own target/source bindings, changed expressions or
    clauses, and comments that differ. The returned mapping is an index, never a
    read receipt or an assertion that different versions are semantically equal.
    Unprovable/ambiguous comparisons retain the original complete reading plan.
    """
    if group_mode not in {"script_family", "write_target"}:
        raise ValueError("Unknown version comparison group mode")
    units = {u["unit_id"]: u for u in units} if not isinstance(units, dict) else units
    result, groups, token_cache = deepcopy(reading_plan), defaultdict(list), {}
    for uid in sorted(result):
        unit = units[uid]
        facts = unit.get("sql_structure", {})
        if (not unit.get("text_ids") or not facts.get("writes") or facts.get("status") == "unsupported"
                or any(d["code"].startswith(("unsupported", "invalid", "opaque", "unbalanced")) for d in facts.get("diagnostics", []))):
            continue
        digest = hashlib.sha256(unit["text"].encode("utf-8")).hexdigest()
        if digest != unit.get("text_sha256") or digest != facts.get("text_sha256"):
            raise ValueError("Version comparison body differs from its frozen SQL index")
        tokens = _version_tokens(unit)
        targets = tuple(
            (write["op_type"], _dated_identifier(write["physical_target"].rsplit(".", 1)[-1])) for write in facts["writes"])
        key = (tuple(sorted(unit["text_ids"])), targets) if group_mode == "script_family" else targets
        groups[key].append(uid)
        token_cache[uid] = tokens
    for ids in groups.values():
        baselines = []
        for uid in sorted(ids, key=lambda u: (units[u].get("rel_path", ""), u)):
            unit, facts = units[uid], units[uid]["sql_structure"]
            for baseline_id in baselines:
                baseline = units[baseline_id]
                if baseline["source_version_id"] == unit["source_version_id"]:
                    continue
                compared = _version_difference(baseline, unit, token_cache[baseline_id], token_cache[uid])
                if compared is None:
                    continue
                differences, shared = compared
                # A baseline with a sampled VALUES body cannot prove shared
                # transformation syntax. Keep sampled initialization separate.
                if result[baseline_id].get("supports") != "transformation":
                    continue
                ranges = [w["header_range"] for w in facts["writes"]]
                ranges += [s["char_range"] for block in facts.get("query_blocks", [])
                           for s in block["sources"] if s.get("kind") == "physical"]
                comment_spans = {tuple(t["char_range"]) for t in token_cache[uid] if t["kind"] == "comment"}
                base_comment_spans = {tuple(t["char_range"]) for t in token_cache[baseline_id] if t["kind"] == "comment"}
                for diff in differences:
                    v_seed = diff.pop("variant_context_seed")
                    b_seed = diff.pop("baseline_context_seed")
                    variant_context = list(v_seed) if tuple(v_seed) in comment_spans else _change_context(unit, v_seed)
                    baseline_context = list(b_seed) if tuple(b_seed) in base_comment_spans else _change_context(baseline, b_seed)
                    diff.update(variant_context_range=variant_context, baseline_context_range=baseline_context)
                    ranges.append(variant_context)
                # Leading whitespace is only included as comment context.
                first_code = next((t["char_range"][0] for t in token_cache[uid] if t["kind"] != "comment"), len(unit["text"]))
                if first_code:
                    ranges.append([0, first_code])
                ranges = merge_ranges(ranges)
                count = sum(hi - lo for lo, hi in ranges)
                original_count = result[uid]["planned_chars"]
                baseline_expansion = len(baseline["text"]) - result[baseline_id]["planned_chars"]
                if count >= original_count * 0.95 or original_count - count - baseline_expansion < 32:
                    continue
                result[baseline_id].update(required_ranges=[[0, len(baseline["text"])]],
                    planned_chars=len(baseline["text"]), version_baseline=True)
                result[uid].update(required_ranges=ranges, planned_chars=count, supports="version_bindings_and_differences",
                    version_diff={"schema_version": "sql-version-diff/1", "baseline_unit_id": baseline_id,
                        "baseline_source_version_id": baseline["source_version_id"],
                        "variant_source_version_id": unit["source_version_id"],
                        "baseline_text_sha256": baseline["text_sha256"], "variant_text_sha256": unit["text_sha256"],
                        "semantic_equivalence": "unverified", "differences": differences, "shared_ranges": shared,
                        "group_mode": group_mode,
                        "proof": "all_non_whitespace_tokens_compared_including_comments"})
                break
            else:
                baselines.append(uid)
    return result
