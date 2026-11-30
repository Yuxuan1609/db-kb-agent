import time

import pytest

from plugins.db_kb.query_pattern_worker import PatternTimeout, match_rows, prepare_patterns, split_patterns


@pytest.mark.parametrize("query,expected", [
    ("意向.*接听|rt_tiao", ["意向.*接听|rt_tiao"]),
    ("外呼 意向.*接听", ["外呼", "意向.*接听"]),
    (r"a\ b (x y)|[z q] c{1, 2}", [r"a\ b", "(x y)|[z q]", "c{1, 2}"]),
    ("first (unclosed rest here", ["first", "(unclosed rest here"]),
    ("[ ]  a a", ["[ ]", "a"]),
    ("[] a] b", ["[] a]", "b"]),
    ("[^] a] b", ["[^] a]", "b"]),
])
def test_pattern_segmentation_preserves_regular_expression_structure(query, expected):
    assert split_patterns(query) == expected


def test_invalid_regex_literal_fallback_and_case_insensitive_unicode():
    patterns = prepare_patterns("( 客户ID")
    # An unclosed group keeps the rest as one literal pattern.
    assert patterns == [{"pattern_id": "p1", "original": "( 客户ID", "effective_mode": "literal", "compile_fallback": True}]
    assert match_rows(patterns, ["prefix ( 客户id suffix", "客户ID"])[0]["start"] == 7
    literal = prepare_patterns("A B", "literal")
    assert len(literal) == 1 and not literal[0]["compile_fallback"]
    assert [hit["row_index"] for hit in match_rows(literal, ["a b", "a---b"])] == [0]


def test_shared_selector_mode_does_not_split_or_add_weak_matches():
    patterns = prepare_patterns("cust_id | client_id", split=False)
    assert len(patterns) == 1
    assert match_rows(patterns, ["cust_id ", "cust_id", " client_id"])


def test_unclosed_brace_keeps_remaining_fragment_literal():
    pattern = prepare_patterns("literal{ word inside")[0]
    assert pattern["original"] == "literal{ word inside"
    assert pattern["compile_fallback"] and pattern["effective_mode"] == "literal"


def test_catastrophic_regex_is_terminated_instead_of_silently_changing_semantics():
    patterns = prepare_patterns("(a+)+$")
    assert patterns[0]["effective_mode"] == "regex"
    started = time.monotonic()
    with pytest.raises(PatternTimeout):
        match_rows(patterns, ["a" * 20000 + "!"], timeout=0.15)
    assert time.monotonic() - started < 3
