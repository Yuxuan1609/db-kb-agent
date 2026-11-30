"""Blind QA isolation is enforced at dispatch, not just in the model prompt."""
import hashlib
import json

import pytest
import yaml

from core.llm_client import FunctionCall, LLMResponse, ToolCall
from plugins.db_kb.qa_runner import (
    QABudget, READ_TOOL_NAMES, ReadOnlyCatalogSession, load_blind_benchmark,
    GradeBudget, offline_verify, prepare_grading, run_benchmark, score_benchmark,
    validate_blind_benchmark, validate_gold_benchmark,
)


def benchmark():
    return {"benchmark_version": "1.0", "questions": [
        {"question_id": "Q01", "bucket": "navigation", "question": "Which table contains shipment details?"}
    ]}


class FakeLLM:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def chat(self, messages, tools):
        self.requests.append({"messages": messages, "tools": tools})
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


def response_calls(*calls):
    return LLMResponse("", [ToolCall(f"call_{index}", FunctionCall(name, arguments))
                            for index, (name, arguments) in enumerate(calls)])


def answer():
    return LLMResponse(json.dumps({"answer": "Shipment details are stored in shipment.",
                                  "evidence": ["shipment"], "limitations": []}),
                       prompt_tokens=10, completion_tokens=15, usage_source="api")


def test_execution_denies_forged_tool_names_and_path_arguments(asset_root):
    session = ReadOnlyCatalogSession(asset_root)
    assert {schema["function"]["name"] for schema in session.schemas} == READ_TOOL_NAMES
    for name, args in (
        ("terminal", {"command": "read sources"}),
        ("read_file", {"path": "gold.json"}),
        ("list_directory", {"path": "."}),
        ("exec_command", {"cmd": "type gold.json"}),
        ("db_kb_sync", {"catalog_root": "elsewhere"}),
        ("db_kb_mutate_node", {"action": "delete", "node_id": "shipment"}),
        ("db_kb_get_text", {"text_id": "../sources/private.md"}),
        ("db_kb_get_text", {"text_id": "C:\\private\\gold.json"}),
        ("db_kb_inspect_script", {"script_id": "script_x", "path": "gold.json"}),
    ):
        content, trace = session.dispatch(name, json.dumps(args))
        assert not trace["success"]
        assert json.loads(content)["status"] == "error"
        assert trace["response_chars"] == len(content)
    content, trace = session.dispatch("db_kb_get_node", '{"target":"shipment"}')
    assert trace["success"] and json.loads(content)["identity"]["node_id"] == "shipment"


def test_model_cannot_use_unadvertised_tools_and_run_remains_ungraded(asset_root, tmp_path):
    llm = FakeLLM([response_calls(("terminal", '{"command":"read gold"}'),
                                   ("db_kb_get_node", '{"target":"shipment"}')), answer()])
    output = tmp_path / "qa.json"
    report = run_benchmark(ReadOnlyCatalogSession(asset_root), benchmark(), llm, output)
    assert report["status"] == "answers_complete"
    assert report["qa_passed"] is None
    assert report["identity"]["evaluation_policy"]["pass_threshold"] is None
    assert report["scoring_status"] == "pending_independent_gold_grading"
    question = report["questions"][0]
    assert question["tool_trace"][0]["error_code"] == "tool_not_allowed"
    assert question["tool_trace"][1]["success"]
    assert {tuple(ref.values()) for ref in question["observed_references"]}
    assert report["usage"]["tool_calls"] == 2
    assert report["usage"]["llm_calls"] == 2
    assert report["usage"]["tool_response_chars"] == sum(row["response_chars"] for row in question["tool_trace"])
    assert all({schema["function"]["name"] for schema in request["tools"]} == READ_TOOL_NAMES for request in llm.requests)
    assert load_blind_benchmark is not None


def test_tool_round_trip_keeps_call_history_and_provider_reasoning(asset_root, tmp_path):
    response = response_calls(("db_kb_get_catalog", "{}"),
                              ("db_kb_get_node", '{"target":"shipment"}'))
    response.reasoning = "Locate the catalog, then inspect the matching table."
    llm = FakeLLM([response, answer()])
    output = tmp_path / "history.json"
    report = run_benchmark(ReadOnlyCatalogSession(asset_root), benchmark(), llm, output)
    sent_history = llm.requests[1]["messages"]
    assistant = sent_history[2]
    assert len(assistant["tool_calls"]) == 2
    assert assistant["reasoning_content"] == response.reasoning
    assert [message["tool_call_id"] for message in sent_history[3:]] == [
        call["id"] for call in assistant["tool_calls"]]
    stored = json.loads(output.read_text(encoding="utf-8"))
    assert stored["questions"][0]["messages"][2] == assistant
    assert report["questions"][0]["pending_calls"] == []


@pytest.mark.parametrize("tool_call", [False, True])
def test_truncated_responses_are_accounted_but_never_answered_or_executed(asset_root, tmp_path, tool_call):
    truncated = response_calls(("db_kb_get_catalog", "{}")) if tool_call else answer()
    truncated.finish_reason = "length"
    truncated.prompt_tokens, truncated.completion_tokens = 10, 20
    output = tmp_path / "length.json"
    report = run_benchmark(ReadOnlyCatalogSession(asset_root), benchmark(), FakeLLM([truncated]), output)
    assert report["status"] == "interrupted"
    assert report["stop_reason"] == "incomplete_llm_response"
    assert report["usage"]["prompt_tokens"] == 10
    assert report["usage"]["completion_tokens"] == 20
    assert report["usage"]["tool_calls"] == 0
    assert report["questions"][0]["status"] == "incomplete_response"
    assert len(report["questions"][0]["messages"]) == 2
    resumed = run_benchmark(ReadOnlyCatalogSession(asset_root), benchmark(), FakeLLM([answer()]), output, resume=True)
    assert resumed["status"] == "answers_complete"
    assert resumed["usage"]["llm_calls"] == 2
    assert "last_incomplete_response" not in resumed["questions"][0]


def test_malformed_answer_json_is_preserved_as_incomplete(asset_root, tmp_path):
    output = tmp_path / "invalid-answer.json"
    report = run_benchmark(ReadOnlyCatalogSession(asset_root), benchmark(),
                           FakeLLM([LLMResponse('{"answer":"partial')]), output)
    assert report["stop_reason"] == "invalid_answer_json"
    assert report["questions"][0]["status"] != "answered"
    assert report["questions"][0]["last_incomplete_response"]["text"] == '{"answer":"partial'


def test_resume_reopens_legacy_plain_text_without_resetting_consumed_budget(asset_root, tmp_path):
    output = tmp_path / "legacy.json"
    run_benchmark(ReadOnlyCatalogSession(asset_root), benchmark(),
                  FakeLLM([response_calls(("db_kb_get_catalog", "{}")), answer()]), output)
    legacy = json.loads(output.read_text(encoding="utf-8"))
    question = legacy["questions"][0]
    question.update(answer_format="plain_text", answer='{"answer":"partial')
    prior_usage, prior_messages = dict(legacy["usage"]), list(question["messages"])
    output.write_text(json.dumps(legacy), encoding="utf-8")
    llm = FakeLLM([answer()])
    report = run_benchmark(ReadOnlyCatalogSession(asset_root), benchmark(), llm, output, resume=True)
    assert report["status"] == "answers_complete"
    assert report["usage"]["llm_calls"] == prior_usage["llm_calls"] + 1
    assert report["usage"]["tool_calls"] == prior_usage["tool_calls"]
    assert llm.requests[0]["messages"] == prior_messages
    assert report["resume_repairs"][0]["reason"] == "legacy_unvalidated_answer_format"
    assert report["questions"][0]["answer_format"] == "json"


@pytest.mark.parametrize("where", ["top", "question", "navigation", "source"])
def test_answer_bearing_benchmark_rejected_before_llm(where, asset_root, tmp_path):
    data = benchmark()
    if where == "top":
        data["ground_truth_answer"] = "Answer key"
    elif where == "question":
        data["questions"][0]["key_points"] = [{"answer": "gold"}]
    elif where == "navigation":
        data["questions"][0]["expected_navigation_path"] = ["shipment"]
    else:
        data["source_root"] = "private original sources"
    llm = FakeLLM([])
    with pytest.raises(ValueError, match="forbidden"):
        run_benchmark(ReadOnlyCatalogSession(asset_root), data, llm, tmp_path / "qa.json")
    assert not llm.requests


def test_large_queries_errors_and_argument_limits_are_measured(asset_root):
    from plugins.db_kb.asset_tools import READ_METHODS
    called = []
    methods = dict(READ_METHODS)
    methods["db_kb_get_catalog"] = lambda assets, **args: {"large_business_fact": "x" * 60_000}
    def fail(assets, **kwargs):
        called.append(True)
        raise ValueError("A concrete query failure")
    methods["db_kb_search"] = fail
    session = ReadOnlyCatalogSession(asset_root, read_methods=methods)
    content, trace = session.dispatch("db_kb_get_catalog", "{}")
    assert len(content) > 50_000 and trace["success"] and trace["over_50000_chars"]
    assert trace["response_utf8_bytes"] == len(content.encode("utf-8"))
    error, failed = session.dispatch("db_kb_search", '{"query":"a"}')
    assert not failed["success"] and failed["response_chars"] == len(error)
    huge_args = json.dumps({"query": "a" * 20_000})
    _, rejected = session.dispatch("db_kb_search", huge_args, max_argument_chars=16384)
    assert rejected["argument_chars"] == len(huge_args) and not rejected["success"]
    assert len(called) == 1
    assert len(rejected["arguments_preview"]) == 600
    assert "arguments" not in rejected


def test_budget_resume_preserves_trace_and_consumed_calls(asset_root, tmp_path):
    output = tmp_path / "resume.json"
    session = ReadOnlyCatalogSession(asset_root)
    first = FakeLLM([response_calls(("db_kb_get_catalog", "{}"))])
    report = run_benchmark(session, benchmark(), first, output, budget=QABudget(max_llm_calls=1), pass_threshold=0.8)
    assert report["status"] == "budget_exhausted" and report["usage"]["llm_calls"] == 1
    assert report["usage"]["tool_calls"] == 1
    resumed = run_benchmark(session, benchmark(), FakeLLM([answer()]), output,
                            budget=QABudget(max_llm_calls=2), resume=True, pass_threshold=0.8)
    assert resumed["status"] == "answers_complete"
    assert resumed["usage"]["llm_calls"] == 2 and resumed["usage"]["tool_calls"] == 1
    assert len(resumed["budget_history"]) == 2
    assert len(resumed["questions"][0]["tool_trace"]) == 1
    with pytest.raises(ValueError, match="scoring policy"):
        run_benchmark(session, benchmark(), FakeLLM([]), output, resume=True, pass_threshold=0.7)


def test_llm_failure_is_not_misreported_as_success_and_is_resumable(asset_root, tmp_path):
    session, output = ReadOnlyCatalogSession(asset_root), tmp_path / "failure.json"
    first = run_benchmark(session, benchmark(), FakeLLM([RuntimeError("provider unavailable")]), output)
    assert first["status"] == "interrupted" and first["questions"][0]["status"] == "llm_error"
    assert first["usage"]["llm_calls"] == 1
    resumed = run_benchmark(session, benchmark(), FakeLLM([answer()]), output, resume=True)
    assert resumed["status"] == "answers_complete" and resumed["usage"]["llm_calls"] == 2


def test_token_budget_rejects_known_unaffordable_request_before_model_call(asset_root, tmp_path):
    llm = FakeLLM([answer()])
    report = run_benchmark(ReadOnlyCatalogSession(asset_root), benchmark(), llm, tmp_path / "tokens.json",
                           budget=QABudget(max_total_tokens=5))
    assert report["status"] == "budget_exhausted"
    assert report["usage"]["llm_calls"] == 0 and not llm.requests


def test_catalog_change_and_candidate_output_path_are_rejected(asset_root):
    session = ReadOnlyCatalogSession(asset_root)
    with pytest.raises(ValueError, match="outside"):
        run_benchmark(session, benchmark(), FakeLLM([]), asset_root / "qa.json")
    path = asset_root / "graph/nodes.yaml"
    path.write_text(path.read_text(encoding="utf-8") + "\n# external edit\n", encoding="utf-8")
    content, trace = session.dispatch("db_kb_get_catalog", "{}")
    assert trace["error_code"] == "catalog_changed" and json.loads(content)["status"] == "error"


def test_registered_script_cannot_point_into_original_sources(asset_root):
    code = asset_root / "sources/original.sql"
    code.write_text("-- Must never be made available through a script path override", encoding="utf-8")
    text = {"text_id": "unsafe_script", "kind": "script", "script_versions": [{
        "version_id": "unsafe_v1", "code_path": "sources/original.sql",
        "content_sha256": hashlib.sha256(code.read_bytes()).hexdigest(), "validation": {"status": "unexecuted"},
    }]}
    (asset_root / "texts/unsafe_script.md").write_text("---\n" + yaml.safe_dump(text) + "---\nScript metadata", encoding="utf-8")
    with pytest.raises(PermissionError, match="scripts/"):
        ReadOnlyCatalogSession(asset_root)


def test_offline_cli_never_constructs_llm(asset_root, tmp_path, monkeypatch, capsys):
    from scripts.run_catalog_qa import main
    def forbidden_client(*args, **kwargs):
        raise AssertionError("Offline verification must never create an LLM")
    monkeypatch.setattr("core.llm_factory.build_llm_client", forbidden_client)
    blind = tmp_path / "blind.json"
    blind.write_text(json.dumps(benchmark()), encoding="utf-8")
    output = tmp_path / "verification.json"
    assert main([str(asset_root), str(blind), "--offline-verify", "--output", str(output)]) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["status"] == "offline_verified" and not report["llm_called"]
    assert all(item["denied"] for item in report["isolation_checks"])
    assert json.loads(capsys.readouterr().out)["question_count"] == 1


def test_default_run_exceeds_old_budgets_and_keeps_db_kb_allowlist(asset_root, tmp_path):
    from dataclasses import asdict
    from plugins.db_kb.asset_tools import READ_METHODS
    assert all(value is None for value in asdict(QABudget()).values())
    methods = dict(READ_METHODS)
    methods["db_kb_get_catalog"] = lambda assets: {"long_fact": "x" * 610000}
    first = response_calls(("db_kb_get_catalog", "{}"))
    first.prompt_tokens = 3_000_000
    llm = FakeLLM([first, *[response_calls(("db_kb_get_node", '{"target":"shipment"}')) for _ in range(16)], answer()])
    report = run_benchmark(ReadOnlyCatalogSession(asset_root, read_methods=methods), benchmark(), llm, tmp_path / "uncapped.json")
    assert report["status"] == "answers_complete"
    assert report["questions"][0]["turns"] == 18
    assert report["usage"]["tool_response_chars"] > 600000
    assert all({s["function"]["name"] for s in r["tools"]} == READ_TOOL_NAMES for r in llm.requests)


def test_qa_cli_uses_low_reasoning_and_clears_host_caps(asset_root, tmp_path, monkeypatch, capsys):
    from scripts.run_catalog_qa import main
    llm = FakeLLM([answer()])
    llm.max_tokens, llm.context_limit, llm.thinking_effort = 4096, 12000, "high"
    monkeypatch.setattr("core.llm_factory.build_llm_client", lambda **kwargs: llm)
    blind, output = tmp_path / "blind.json", tmp_path / "answers.json"
    blind.write_text(json.dumps(benchmark()), encoding="utf-8")
    assert main([str(asset_root), str(blind), "--run", "--output", str(output)]) == 0
    assert llm.thinking_enabled and llm.thinking_effort == "low"
    assert llm.max_tokens is None and llm.context_limit == 0
    assert json.loads(output.read_text(encoding="utf-8"))["generation_config_history"][0]["reasoning_effort"] == "low"


def test_checkpoint_retries_windows_reader_lock_without_partial_publish(tmp_path, monkeypatch):
    from pathlib import Path
    from plugins.db_kb.qa_runner import _save
    output = tmp_path / "checkpoint.json"
    output.write_text('{"old":true}', encoding="utf-8")
    replace, attempts = Path.replace, []
    def locked(source, target):
        attempts.append(True)
        if len(attempts) < 3:
            assert json.loads(output.read_text(encoding="utf-8")) == {"old": True}
            raise PermissionError("Transient Windows reader handle")
        return replace(source, target)
    monkeypatch.setattr(Path, "replace", locked)
    monkeypatch.setattr("plugins.db_kb.qa_runner.time.sleep", lambda _: None)
    _save(output, {"new": True})
    assert len(attempts) == 3
    assert json.loads(output.read_text(encoding="utf-8")) == {"new": True}


def test_parallel_questions_overlap_and_keep_contexts_isolated(asset_root, tmp_path):
    import threading
    from plugins.db_kb.qa_runner import run_parallel_benchmark
    barrier = threading.Barrier(2)
    sessions = []
    class ParallelLLM:
        def __init__(self):
            self.requests = []
        def chat(self, messages, tools):
            self.requests.append(messages)
            assert {s["function"]["name"] for s in tools} == READ_TOOL_NAMES
            if len(messages) == 2:
                barrier.wait(timeout=10)  # A serial implementation cannot pass.
                return response_calls(("db_kb_get_catalog", "{}"))
            assert len([m for m in messages if m["role"] == "user"]) == 1
            return answer()
    blind = {"benchmark_version": "1.0", "questions": [
        {"question_id": "Q01", "bucket": "A", "question": "First isolated question"},
        {"question_id": "Q02", "bucket": "A", "question": "Second isolated question"}]}
    def session_factory():
        session = ReadOnlyCatalogSession(asset_root)
        sessions.append(session)
        return session
    output = tmp_path / "parallel.json"
    report = run_parallel_benchmark(ReadOnlyCatalogSession(asset_root), blind, ParallelLLM(), output,
                                    workers=2, session_factory=session_factory)
    assert report["status"] == "answers_complete"
    assert report["usage"]["llm_calls"] == 4 and report["usage"]["tool_calls"] == 2
    assert len(sessions) == 2 and sessions[0].assets is not sessions[1].assets
    assert [q["question_id"] for q in report["questions"]] == ["Q01", "Q02"]
    assert all(__import__('pathlib').Path(p).exists() for p in report["question_checkpoints"].values())


def test_parallel_resume_preserves_completed_sequential_answers_and_usage(asset_root, tmp_path):
    from plugins.db_kb.qa_runner import run_parallel_benchmark
    blind = {"benchmark_version": "1.0", "questions": [
        {"question_id": "Q01", "bucket": "A", "question": "First"},
        {"question_id": "Q02", "bucket": "A", "question": "Second"}]}
    output = tmp_path / "resume-parallel.json"
    initial = run_benchmark(ReadOnlyCatalogSession(asset_root), blind,
                            FakeLLM([answer(), RuntimeError("interrupted")]), output)
    llm = FakeLLM([answer()])
    report = run_parallel_benchmark(ReadOnlyCatalogSession(asset_root), blind, llm, output, resume=True, workers=2)
    assert report["status"] == "answers_complete"
    assert report["questions"][0] == initial["questions"][0]
    assert len(llm.requests) == 1 and llm.requests[0]["messages"][1]["content"] == "Second"
    assert report["usage"]["llm_calls"] == 3
    assert output.with_name("resume-parallel.sequential_seed.json").exists()


def gold_benchmark(blind=None):
    blind = blind or benchmark()
    return {"benchmark_version": blind["benchmark_version"], "questions": [
        {**question, "ground_truth_answer": "GROUND_TRUTH_SECRET: independently verified details",
         "key_points": [{"point_id": question["question_id"] + "_P1", "weight": 0.25,
                         "criterion": "Locate the correct table", "evidence_ids": [question["question_id"] + "_E1"]},
                        {"point_id": question["question_id"] + "_P2", "weight": 0.75,
                         "criterion": "Preserve the evidence boundary", "evidence_ids": [question["question_id"] + "_E1"]}],
         "evidence_details": [{"evidence_id": question["question_id"] + "_E1", "original_relative_path": "synthetic.sql",
                               "start": 1, "end": 2, "quote": "Synthetic original evidence"}]}
        for question in blind["questions"]]}


def grade_response(qid="Q01", scores=(1.0, 1.0), *, unsupported=None, fabricated=None):
    return LLMResponse(json.dumps({"question_id": qid, "overall_score": 9999, "criteria": [
        {"point_id": qid + "_P" + str(index), "score": score, "reason": "Matched the specific semantic criterion",
         "evidence_locations": [{"source": "answer", "location": "answer first paragraph"},
                                {"source": "gold", "evidence_id": qid + "_E1", "location": "synthetic.sql:L1-L2"}]}
        for index, score in enumerate(scores, 1)],
        "boundary_review": {"missing_evidence_honesty": True,
                            "unsupported_definite_claims": unsupported or [], "fabricated_references": fabricated or [],
                            "reason": "Explicitly checked claim certainty and reference identities"}}),
                       prompt_tokens=20, completion_tokens=30, usage_source="api")


def collected_answers(asset_root, tmp_path, blind=None):
    blind = blind or benchmark()
    llm = FakeLLM([answer() for _ in blind["questions"]])
    answers = run_benchmark(ReadOnlyCatalogSession(asset_root), blind, llm, tmp_path / "collected.json",
                            policy={"pass_threshold": 0.9, "bucket_minimum": 0.8})
    return answers, llm


def test_independent_grader_sees_gold_but_answerer_never_does(asset_root, tmp_path):
    answers, answering_llm = collected_answers(asset_root, tmp_path)
    grader = FakeLLM([grade_response(scores=(0.0, 1.0))])
    result = score_benchmark(gold_benchmark(), answers, grader, tmp_path / "graded.json")
    assert result["status"] == "grading_complete"
    assert result["summary"]["macro_average"] == 0.75  # Host ignores the model's fake overall_score=9999.
    assert result["summary"]["qa_passed"] is False
    assert "GROUND_TRUTH_SECRET" not in json.dumps(answering_llm.requests)
    assert "GROUND_TRUTH_SECRET" in json.dumps(grader.requests)
    assert all(request["tools"] is None for request in grader.requests)
    assert len(result["questions"][0]["criteria"]) == 2


def test_independent_grader_truncation_never_produces_a_score(asset_root, tmp_path):
    answers, _ = collected_answers(asset_root, tmp_path)
    response = grade_response()
    response.finish_reason = "length"
    output = tmp_path / "grade-length.json"
    result = score_benchmark(gold_benchmark(), answers, FakeLLM([response]), output)
    assert result["status"] == "interrupted"
    assert result["summary"]["graded_question_count"] == 0
    assert result["summary"]["qa_passed"] is None
    assert result["last_incomplete_response"]["finish_reason"] == "length"
    resumed = score_benchmark(gold_benchmark(), answers, FakeLLM([grade_response()]), output, resume=True)
    assert resumed["summary"]["qa_passed"] is True
    assert resumed["usage"]["llm_calls"] == 2


@pytest.mark.parametrize("gate", ["unsupported", "fabricated"])
def test_critical_claim_or_reference_failure_blocks_even_full_score(asset_root, tmp_path, gate):
    answers, _ = collected_answers(asset_root, tmp_path)
    response = grade_response(**{gate: ["A concrete unsupported claim/reference"]})
    result = score_benchmark(gold_benchmark(), answers, FakeLLM([response]), tmp_path / "graded.json")
    assert result["summary"]["macro_average"] == 1.0
    assert result["summary"]["qa_passed"] is False


def test_bucket_floor_is_checked_separately_from_macro_average(asset_root, tmp_path):
    blind = {"benchmark_version": "1.0", "questions": [
        {"question_id": "Q01", "bucket": "A", "question": "First question?"},
        {"question_id": "Q02", "bucket": "A", "question": "Second question?"},
        {"question_id": "Q03", "bucket": "B", "question": "Third question?"},
    ]}
    answers, _ = collected_answers(asset_root, tmp_path, blind)
    grader = FakeLLM([grade_response("Q01"), grade_response("Q02"), grade_response("Q03", (.79, .79))])
    result = score_benchmark(gold_benchmark(blind), answers, grader, tmp_path / "graded.json")
    assert result["summary"]["macro_average"] > .9
    assert result["summary"]["bucket_averages"]["B"] == .79
    assert result["summary"]["qa_passed"] is False


@pytest.mark.parametrize("error", ["missing_criterion", "invalid_score", "invented_location", "grader_tool"])
def test_invalid_grading_is_unproven_and_never_defaulted_to_full_score(asset_root, tmp_path, error):
    answers, _ = collected_answers(asset_root, tmp_path)
    response = grade_response()
    data = json.loads(response.text)
    if error == "missing_criterion":
        data["criteria"].pop()
    elif error == "invalid_score":
        data["criteria"][0]["score"] = True
    elif error == "invented_location":
        data["criteria"][0]["evidence_locations"] = [{"source": "tool", "tool_call_id": "invented", "location": "fake"}]
    else:
        response.tool_calls = [ToolCall("call", FunctionCall("terminal", "{}"))]
    response.text = json.dumps(data)
    result = score_benchmark(gold_benchmark(), answers, FakeLLM([response]), tmp_path / "graded.json")
    assert result["status"] == "interrupted"
    assert result["summary"]["graded_question_count"] == 0
    assert result["summary"]["qa_passed"] is None


def test_grading_policy_is_frozen_before_answers_and_gold_weights_are_checked(asset_root, tmp_path):
    answers, _ = collected_answers(asset_root, tmp_path)
    with pytest.raises(ValueError, match="after answers"):
        prepare_grading(gold_benchmark(), answers, policy={"pass_threshold": .8, "bucket_minimum": .8})
    gold = gold_benchmark()
    gold["questions"][0]["key_points"][0]["weight"] = 0.5
    with pytest.raises(ValueError, match="sum to 1.0"):
        validate_gold_benchmark(gold)


def test_scoring_offline_route_does_not_construct_llm(asset_root, tmp_path, monkeypatch, capsys):
    from scripts.score_catalog_qa import main
    answers, _ = collected_answers(asset_root, tmp_path)
    def fail(*args, **kwargs):
        raise AssertionError("Offline scoring verification cannot construct a model")
    monkeypatch.setattr("core.llm_factory.build_llm_client", fail)
    gold_path, answers_path = tmp_path / "gold.json", tmp_path / "answers.json"
    gold_path.write_text(json.dumps(gold_benchmark()), encoding="utf-8")
    answers_path.write_text(json.dumps(answers), encoding="utf-8")
    assert main([str(gold_path), str(answers_path), "--offline-verify"]) == 0
    assert json.loads(capsys.readouterr().out)["llm_called"] is False


def test_current_session_grades_are_validated_without_external_model(asset_root, tmp_path, monkeypatch, capsys):
    from scripts.score_catalog_qa import main
    answers, _ = collected_answers(asset_root, tmp_path)
    def forbidden(*args, **kwargs):
        raise AssertionError("Current-session grading cannot call a configured model")
    monkeypatch.setattr("core.llm_factory.build_llm_client", forbidden)
    gold, answer_path, review_path, output = [tmp_path / name for name in ("gold.json", "answers.json", "review.json", "grades.json")]
    gold.write_text(json.dumps(gold_benchmark()), encoding="utf-8")
    answer_path.write_text(json.dumps(answers), encoding="utf-8")
    review_path.write_text(json.dumps({"reviewer": "current_session", "questions": [json.loads(grade_response(scores=(0, 1)).text)]}), encoding="utf-8")
    assert main([str(gold), str(answer_path), "--recorded-grades", str(review_path), "--output", str(output)]) == 2
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["summary"]["macro_average"] == 0.75
    assert result["external_grader_called"] is False
    assert result["reviewer"] == "current_session"


def test_compact_answers_deterministic_reference_check_and_compact_review(asset_root, tmp_path):
    from plugins.db_kb.qa_runner import build_compact_answers, deterministic_reference_check
    from scripts.score_catalog_qa import main

    llm = FakeLLM([
        response_calls(("db_kb_get_node", '{"target":"shipment"}')),
        LLMResponse(json.dumps({
            "answer": "Shipment details are in shipment.",
            "evidence": ["shipment", "text_5d8fd2f3a36d19a4733cf6bb"],
            "limitations": ["No live row count"],
        }), prompt_tokens=10, completion_tokens=15, usage_source="api"),
    ])
    ans_path = tmp_path / "answers.json"
    report = run_benchmark(
        ReadOnlyCatalogSession(asset_root),
        benchmark(),
        llm,
        ans_path,
        policy={"pass_threshold": 0.9, "bucket_minimum": 0.8},
    )
    compact_path = tmp_path / "answers.compact.json"
    assert compact_path.exists()
    compact = json.loads(compact_path.read_text(encoding="utf-8"))
    assert compact["compact_view"] is True
    assert "messages" not in compact["questions"][0]
    ref_check = compact["questions"][0]["reference_check"]
    assert ref_check["all_verified"] is False
    assert "text_5d8fd2f3a36d19a4733cf6bb" in ref_check["unobserved_references"]

    # Also test prefix mismatch detection (e.g. text_<hex> when script_<hex> was observed)
    q_sample = {
        "observed_references": [{"kind": "text_id", "value": "script_fab98745194fe0dfd3d0f41e"}],
        "reported_evidence": ["text_fab98745194fe0dfd3d0f41e"],
    }
    mm = deterministic_reference_check(q_sample)
    assert mm["all_verified"] is False
    assert mm["prefix_mismatches"][0]["reported"] == "text_fab98745194fe0dfd3d0f41e"
    assert "script_fab98745194fe0dfd3d0f41e" in mm["prefix_mismatches"][0]["actual_observed"]

    gold_path = tmp_path / "gold.json"
    gold_path.write_text(json.dumps(gold_benchmark()), encoding="utf-8")
    pack_md = tmp_path / "review_pack.md"
    assert main([str(gold_path), str(ans_path), "--prepare-review", str(pack_md)]) == 0
    assert pack_md.exists() and pack_md.with_suffix(".json").exists()

    # Score using compact review schema against compact answers
    compact_review = {
        "reviewer": "current_session",
        "questions": {
            "Q01": {
                "scores": {"Q01_P1": 1.0, "Q01_P2": 1.0},
                "fabricated_references": [],
                "unsupported_definite_claims": [],
            }
        },
    }
    rev_path = tmp_path / "compact_review.json"
    grades_path = tmp_path / "compact_grades.json"
    rev_path.write_text(json.dumps(compact_review), encoding="utf-8")
    assert main([str(gold_path), str(compact_path), "--recorded-grades", str(rev_path), "--output", str(grades_path)]) == 0
    graded = json.loads(grades_path.read_text(encoding="utf-8"))
    assert graded["summary"]["macro_average"] == 1.0
    assert graded["summary"]["qa_passed"] is True

