"""Conservative assertion comparison and plan-bound offline review decisions."""
import re

from jsonschema import Draft202012Validator

from .shard_delivery import STRING, _array, _object


def _deadline(statement):
    """Recognise only a complete cutoff statement. Additional conditions stay verbatim."""
    compact = re.sub(r"\s+", "", statement)
    m = re.fullmatch(r"([01]?\d|2[0-3])[:：]([0-5]\d)截止[。.]?", compact)
    if m:
        return f"{int(m[1]):02d}:{m[2]}"
    m = re.fullmatch(r"(上午|下午)(十[一二]?|[一二三四五六七八九])点截止[。.]?", compact)
    if m:
        hours = dict(zip("一二三四五六七八九", range(1, 10)))
        hours.update({"十": 10, "十一": 11, "十二": 12})
        hour = hours[m[2]] % 12 + (12 if m[1] == "下午" else 0)
        return f"{hour:02d}:00"
    return None


def claim_terms(doc):
    scope, key, raw = doc["scope"], doc["claim_key"], doc["statement"]
    clock = _deadline(raw)
    scope_context = "现行" if scope in {"当前有效", "现行"} else scope
    typed = doc.get("assertion")
    if typed:
        if clock and clock != typed["value"]:
            raise ValueError("Typed cutoff value differs from the statement")
        return (typed["condition_id"], typed["question_id"],
                ("time_of_day", typed["value"], "" if clock else raw, scope_context, doc["basis"]))
    if key in {"截止时点", "结束时间"} and clock:
        return scope_context, "截止时点", ("time_of_day", clock, "", scope_context, doc["basis"])
    return scope, key, ("verbatim", raw, doc["basis"])


_DECISION = _object({
    "issue_id": STRING, "action": {"enum": [
        "select_contribution", "retain_ambiguity", "confirm_external", "confirm_manual_configuration"]},
    "reviewer": STRING, "source": STRING, "reason": STRING, "contribution_id": STRING,
}, ["issue_id", "action", "reviewer", "source", "reason"])
_REVIEW = _object({"plan_id": STRING, "decisions": _array(_DECISION)})


def review_by_issue(review, plan_id):
    if review is None:
        return {}
    error = next(Draft202012Validator(_REVIEW).iter_errors(review), None)
    if error:
        raise ValueError(f"Invalid review at {error.json_path}: {error.message}")
    if review["plan_id"] != plan_id:
        raise ValueError("Review belongs to another plan")
    decisions = {}
    for row in review["decisions"]:
        if row["issue_id"] in decisions:
            raise ValueError("Duplicate review decision for issue")
        if ("contribution_id" in row) != (row["action"] == "select_contribution"):
            raise ValueError("Only select_contribution takes a contribution_id")
        decisions[row["issue_id"]] = row
    return decisions
