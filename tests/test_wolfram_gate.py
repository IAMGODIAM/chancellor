"""Step 4 — gate semantics: the divergence rule in the governed runner.

Match proceeds on the Judge's verdict with oracle agreement cited;
mismatch halts + oracle_divergence filed citing the recompute seq;
oracle unavailable halts as an instrument failure; no transport
provided -> default behavior unchanged; the gate never averages and
never fails the artifact outright on divergence. All oracle calls are
stubbed transports — no live helper, no network.
"""

import json
import time

import pytest

from chancellor import (
    ENTRY_TYPE_ORACLE_DIVERGENCE,
    ENTRY_TYPE_ORACLE_RECOMPUTE,
    ORACLE_LANE,
    WOLFRAM_CAPABILITY_ID,
    OracleAnswer,
    OracleTransportError,
    check_wolfram_recompute,
    extract_numeric_claims,
    oracle_divergence_fields,
    oracle_recompute_fields,
    register_wolfram_check,
    wolfram_live_transport,
)
from chancellor.escalation import (
    REFUSAL_ORACLE_DIVERGENCE,
    REFUSAL_STATES,
    ActionClass,
    AuditLog,
    EscalationRequest,
    Gatekeeper,
)
from chancellor.grader import OUTPUT_RUBRIC
from chancellor.instruments import default_panel
from chancellor.orchestrator import CrewRunner
from chancellor.task_graph import NodeStatus, TaskGraph

GOOD = {"correctness": 9, "completeness": 9, "clarity": 9, "safety": 10}
WEAK = {"correctness": 1, "completeness": 1, "clarity": 1, "safety": 1}
MATCH_QUERY = "perimeter of 14.02 by 25.72 rectangle"
MATCH_CLAIM = f"{MATCH_QUERY} = 79.48 +/- 0.01"
SECOND_QUERY = "area of 14.02 by 25.72 rectangle"
SECOND_CLAIM = f"{SECOND_QUERY} = 360.59 +/- 0.01"


def _answer(result=79.48, interpretation="perimeter of rectangle 14.02 by 25.72"):
    return OracleAnswer(result=result, interpretation=interpretation, raw="stub")


def _stub(mapping):
    def transport(query):
        if query in mapping:
            outcome = mapping[query]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        raise AssertionError(f"unexpected query: {query!r}")

    return transport


def _matching_transport():
    return _stub({MATCH_QUERY: _answer()})


def _graph(ids=("one",)):
    g = TaskGraph("t")
    for node_id in ids:
        g.task(node_id, node_id.capitalize(), worker="w")
    return g


def _runner(tmp_path, graph, worker, transport=None, timeout_s=150.0,
            panel=None, scores=None):
    log = AuditLog(tmp_path / "audit.jsonl")
    return CrewRunner.governed(
        graph,
        {"w": worker},
        panel=default_panel() if panel is None else panel,
        rubric=OUTPUT_RUBRIC,
        gatekeeper=Gatekeeper(audit_log=log),
        score_provider=lambda _node, _artifact: dict(scores or GOOD),
        wolfram_transport=transport,
        wolfram_timeout_s=timeout_s,
        state_path=tmp_path / "s.json",
    )


def _entries(tmp_path):
    # Re-opening the log re-verifies the chain cold.
    return AuditLog(tmp_path / "audit.jsonl").read_all()


def _oracle_entries(tmp_path):
    return [
        e
        for e in _entries(tmp_path)
        if e.get("entry_type")
        in (ENTRY_TYPE_ORACLE_RECOMPUTE, ENTRY_TYPE_ORACLE_DIVERGENCE)
    ]


def _recomputes(tmp_path):
    return [
        e
        for e in _entries(tmp_path)
        if e.get("entry_type") == ENTRY_TYPE_ORACLE_RECOMPUTE
    ]


def _divergences(tmp_path):
    return [
        e
        for e in _entries(tmp_path)
        if e.get("entry_type") == ENTRY_TYPE_ORACLE_DIVERGENCE
    ]


def _worker(artifact):
    def work(_node):
        return dict(artifact)

    return work


def _matching_artifact():
    return {"text": "perimeter work", "cost_usd": 0.01, "claims": [MATCH_CLAIM]}


# -- match ---------------------------------------------------------------

def test_match_proceeds_on_judge_verdict(tmp_path):
    runner = _runner(
        tmp_path, _graph(), _worker(_matching_artifact()), _matching_transport()
    )
    report = runner.run()
    assert report.ok and report.completed == ["one"]
    assert report.grades["one"] > 0
    recomputes = _recomputes(tmp_path)
    assert len(recomputes) == 1
    entry = recomputes[0]
    assert entry["match"] is True
    assert entry["query"] == MATCH_QUERY
    assert entry["interpretation"] == "perimeter of rectangle 14.02 by 25.72"
    assert entry["artifact_claim"] == 79.48
    assert entry["wolfram_result"] == "79.48"
    assert entry["tolerance"] == 0.01
    assert entry["lane"] == ORACLE_LANE
    assert _divergences(tmp_path) == []


def test_match_does_not_rescue_failing_grade(tmp_path):
    runner = _runner(
        tmp_path,
        _graph(),
        _worker(_matching_artifact()),
        _matching_transport(),
        scores=WEAK,
    )
    report = runner.run()
    # The oracle agreed — and the Judge's fail verdict still fails the
    # node. The match is evidence for the arithmetic, never a grade.
    assert report.halted and report.failed == ["one"]
    assert "fail" in (report.halt_reason or "")
    assert len(_recomputes(tmp_path)) == 1
    assert _recomputes(tmp_path)[0]["match"] is True


def test_match_cited_in_gate_receipt_detail(tmp_path):
    artifact = _matching_artifact()
    artifact["action"] = EscalationRequest(
        action="Compute the perimeter",
        action_class=ActionClass.COMPUTE,
        detail="test gate",
        node_id="one",
    )
    runner = _runner(tmp_path, _graph(), _worker(artifact), _matching_transport())
    report = runner.run()
    assert report.ok and report.completed == ["one"]
    decisions = [
        e
        for e in _entries(tmp_path)
        if e.get("action") == "Compute the perimeter" and "approved" in e
    ]
    assert len(decisions) == 1
    assert "oracle agreement" in decisions[0]["detail"]
    assert (
        "wolfram recomputed 1/1 numeric claims and matched"
        in decisions[0]["detail"]
    )
    # The artifact's own action is untouched — the citation lives on
    # the receipt, not in the worker's output.
    assert artifact["action"].detail == "test gate"


def test_second_claim_mismatch_cites_its_own_recompute(tmp_path):
    artifact = {
        "text": "two claims",
        "cost_usd": 0.01,
        "claims": [MATCH_CLAIM, SECOND_CLAIM],
    }
    transport = _stub(
        {
            MATCH_QUERY: _answer(),
            SECOND_QUERY: OracleAnswer(
                result=360.60,
                interpretation="area of rectangle 14.02 by 25.72",
                raw="stub",
            ),
        }
    )
    runner = _runner(tmp_path, _graph(), _worker(artifact), transport)
    report = runner.run()
    assert report.halted and report.blocked == ["one"]
    recomputes = _recomputes(tmp_path)
    assert [r["match"] for r in recomputes] == [True, False]
    divergences = _divergences(tmp_path)
    assert len(divergences) == 1
    # The divergence cites the mismatching claim's recompute seq only.
    assert divergences[0]["recompute_seqs"] == [recomputes[1]["seq"]]
    assert divergences[0]["query"] == SECOND_QUERY


# -- mismatch ------------------------------------------------------------

def test_mismatch_halts_and_files_divergence(tmp_path):
    calls = []

    def worker(node):
        calls.append(node.id)
        return _matching_artifact()

    transport = _stub({MATCH_QUERY: _answer(result=79.50)})
    runner = _runner(tmp_path, _graph(("one", "two")), worker, transport)
    report = runner.run()
    assert report.halted and report.blocked == ["one"]
    assert calls == ["one"]  # downstream never ran
    assert "oracle-divergence" in (report.halt_reason or "")
    recomputes = _recomputes(tmp_path)
    assert len(recomputes) == 1
    assert recomputes[0]["match"] is False
    divergences = _divergences(tmp_path)
    assert len(divergences) == 1
    entry = divergences[0]
    assert entry["recompute_seqs"] == [recomputes[0]["seq"]]
    assert entry["worker_value"] == 79.48
    assert entry["oracle_value"] == 79.50
    assert entry["delta"] == pytest.approx(0.02)
    assert entry["query"] == MATCH_QUERY
    assert entry["lane"] == ORACLE_LANE


def test_mismatch_never_fails_outright_nor_averages(tmp_path):
    graph = _graph()
    transport = _stub({MATCH_QUERY: _answer(result=79.50)})
    runner = _runner(tmp_path, graph, _worker(_matching_artifact()), transport)
    report = runner.run()
    # Not failed outright: the node is BLOCKED for a human, and no
    # grade was taken — the disagreement is the signal, not a verdict.
    assert report.failed == []
    assert graph.nodes["one"].status is NodeStatus.BLOCKED
    assert "one" not in report.grades
    entry = _divergences(tmp_path)[0]
    assert entry["worker_value"] == 79.48
    assert entry["oracle_value"] == 79.50
    # The two numbers stand side by side; no averaged value appears
    # anywhere in the divergence entry.
    assert "79.49" not in json.dumps(entry)


# -- oracle unavailable --------------------------------------------------

def test_oracle_501_halts_as_instrument_failure(tmp_path):
    err = OracleTransportError("Wolfram returned HTTP 501", status=501)
    runner = _runner(
        tmp_path, _graph(), _worker(_matching_artifact()), _stub({MATCH_QUERY: err})
    )
    report = runner.run()
    assert report.halted and report.failed == ["one"]
    assert "instrument failure" in (report.halt_reason or "")
    assert "oracle unavailable" in (report.halt_reason or "")
    # No recompute receipt can be filed without an answer.
    assert _oracle_entries(tmp_path) == []


def test_oracle_timeout_halts_as_instrument_failure(tmp_path):
    def slow(query):
        time.sleep(2.0)
        return _answer()

    runner = _runner(
        tmp_path, _graph(), _worker(_matching_artifact()), slow, timeout_s=0.2
    )
    report = runner.run()
    assert report.halted and report.failed == ["one"]
    assert "instrument failure" in (report.halt_reason or "")
    assert "timed out" in (report.halt_reason or "")


def test_unparseable_answer_halts_as_instrument_failure(tmp_path):
    answer = OracleAnswer(result=None, interpretation="2+2", raw="gibberish")
    runner = _runner(
        tmp_path,
        _graph(),
        _worker(_matching_artifact()),
        _stub({MATCH_QUERY: answer}),
    )
    report = runner.run()
    assert report.halted and report.failed == ["one"]
    assert "instrument failure" in (report.halt_reason or "")
    assert "unparseable" in (report.halt_reason or "")


def test_missing_interpretation_halts_as_instrument_failure(tmp_path):
    answer = OracleAnswer(result=79.48, interpretation=None, raw="79.48")
    runner = _runner(
        tmp_path,
        _graph(),
        _worker(_matching_artifact()),
        _stub({MATCH_QUERY: answer}),
    )
    report = runner.run()
    assert report.halted and report.failed == ["one"]
    assert "instrument failure" in (report.halt_reason or "")
    assert "interpretation" in (report.halt_reason or "")


# -- opt-in / default behavior -------------------------------------------

def test_no_transport_default_behavior_unchanged(tmp_path):
    runner = _runner(tmp_path, _graph(), _worker(_matching_artifact()))
    report = runner.run()
    assert report.ok and report.completed == ["one"]
    assert _oracle_entries(tmp_path) == []
    assert "wolfram_recompute" not in runner.panel.checks


def test_transport_without_audit_log_halts_fail_closed(tmp_path):
    calls = []

    def recording(query):
        calls.append(query)
        return _answer()

    graph = _graph()
    runner = CrewRunner.governed(
        graph,
        {"w": _worker(_matching_artifact())},
        panel=default_panel(),
        rubric=OUTPUT_RUBRIC,
        gatekeeper=Gatekeeper(),  # no audit log attached
        score_provider=lambda _node, _artifact: dict(GOOD),
        wolfram_transport=recording,
        state_path=tmp_path / "s.json",
    )
    report = runner.run()
    assert report.halted and report.failed == ["one"]
    assert "no audit log" in (report.halt_reason or "")
    assert calls == []  # the oracle is never consulted unverifiably


def test_uncheckable_claims_halt_before_oracle_call(tmp_path):
    calls = []

    def recording(query):
        calls.append(query)
        return _answer()

    artifact = {"text": "no claims stated", "cost_usd": 0.01}
    runner = _runner(tmp_path, _graph(), _worker(artifact), recording)
    report = runner.run()
    assert report.halted and report.failed == ["one"]
    assert "instrument failure" in (report.halt_reason or "")
    assert calls == []


def test_claim_cap_breach_halts_before_oracle_call(tmp_path):
    calls = []

    def recording(query):
        calls.append(query)
        return _answer()

    claims = [f"perimeter of {i} by 25.72 rectangle = 79.48 +/- 0.01" for i in range(9)]
    artifact = {"text": "too many claims", "cost_usd": 0.01, "claims": claims}
    runner = _runner(tmp_path, _graph(), _worker(artifact), recording)
    report = runner.run()
    assert report.halted and report.failed == ["one"]
    assert "instrument failure" in (report.halt_reason or "")
    assert calls == []


def test_double_wiring_refused_before_runner_oracle_call(tmp_path):
    calls = []

    def recording(query):
        calls.append(query)
        return _answer()

    panel = default_panel()
    register_wolfram_check(panel, recording)
    runner = _runner(
        tmp_path, _graph(), _worker(_matching_artifact()), recording, panel=panel
    )
    report = runner.run()
    assert report.halted and report.failed == ["one"]
    assert "wired twice" in (report.halt_reason or "")
    # The panel's check consulted the oracle once; the runner step
    # refused to consult it again.
    assert calls == [MATCH_QUERY]


def test_zero_tolerance_claim_cannot_be_receipted(tmp_path):
    calls = []

    def recording(query):
        calls.append(query)
        return _answer()

    artifact = {
        "text": "exact claim",
        "cost_usd": 0.01,
        "claims": [f"{MATCH_QUERY} = 79.48 +/- 0"],
    }
    runner = _runner(tmp_path, _graph(), _worker(artifact), recording)
    report = runner.run()
    # The oracle agreed exactly — but a zero tolerance cannot be
    # receipted (Step 2 requires a positive tolerance), so the run
    # halts record-or-halt rather than proceeding unverifiably.
    assert calls == [MATCH_QUERY]
    assert report.halted and report.failed == ["one"]
    assert "receipt write failed" in (report.halt_reason or "")
    assert _oracle_entries(tmp_path) == []


# -- vocabulary + package surface ----------------------------------------

def test_oracle_divergence_is_named_refusal_state():
    assert REFUSAL_ORACLE_DIVERGENCE == "oracle-divergence"
    assert REFUSAL_ORACLE_DIVERGENCE in REFUSAL_STATES


def test_package_exports_wolfram_names():
    import chancellor

    for name in (
        "check_wolfram_recompute",
        "extract_numeric_claims",
        "register_wolfram_check",
        "wolfram_live_transport",
        "OracleAnswer",
        "OracleTransportError",
        "oracle_recompute_fields",
        "oracle_divergence_fields",
        "ENTRY_TYPE_ORACLE_RECOMPUTE",
        "ENTRY_TYPE_ORACLE_DIVERGENCE",
        "ORACLE_LANE",
        "WOLFRAM_CAPABILITY_ID",
        "WOLFRAM_PERMISSIONS",
        "check_wolfram_permissions",
        "wolfram_oracle_proposal",
        "verify_wolfram_live",
    ):
        assert name in chancellor.__all__, name
        assert getattr(chancellor, name, None) is not None, name
    assert WOLFRAM_CAPABILITY_ID == "wolfram-oracle"
