"""Wolfram recompute check — stubbed-transport tests (Step 1).

Every case runs offline against an injected transport: the oracle is a
stub, never the live helper. The live transport is exercised only
against a fake helper script written to tmp_path (no credential, no
network). All failure modes must fail closed — never a pass.
"""

import time

import pytest

from chancellor.instruments import (
    MAX_WOLFRAM_CLAIMS,
    WOLFRAM_CHECK_NAME,
    InstrumentPanel,
    OracleAnswer,
    OracleTransportError,
    UncheckableClaimError,
    check_wolfram_recompute,
    default_panel,
    extract_numeric_claims,
    parse_llm_answer,
    register_wolfram_check,
    wolfram_live_transport,
)

MATCH_QUERY = "perimeter of 14.02 by 25.72 rectangle"
MATCH_CLAIM = f"{MATCH_QUERY} = 79.48 +/- 0.01"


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


def test_match_reports_query_interpretation_and_both_values():
    check = check_wolfram_recompute(_matching_transport())
    result = check({"claims": [MATCH_CLAIM]})
    assert result.ok
    assert result.name == WOLFRAM_CHECK_NAME
    assert MATCH_QUERY in result.detail
    assert "perimeter of rectangle 14.02 by 25.72" in result.detail
    assert "79.48" in result.detail


def test_mismatch_fails_with_delta():
    check = check_wolfram_recompute(_stub({MATCH_QUERY: _answer(result=79.50)}))
    result = check({"claims": [MATCH_CLAIM]})
    assert not result.ok
    assert "mismatch" in result.detail
    assert "79.5" in result.detail
    assert "delta" in result.detail


def test_transport_501_fails_closed():
    err = OracleTransportError("Wolfram returned HTTP 501", status=501)
    check = check_wolfram_recompute(_stub({MATCH_QUERY: err}))
    result = check({"claims": [MATCH_CLAIM]})
    assert not result.ok
    assert "501" in result.detail


def test_transport_403_fails_closed():
    err = OracleTransportError("Wolfram returned HTTP 403", status=403)
    check = check_wolfram_recompute(_stub({MATCH_QUERY: err}))
    result = check({"claims": [MATCH_CLAIM]})
    assert not result.ok
    assert "403" in result.detail


def test_transport_timeout_fails_closed():
    def slow(query):
        time.sleep(2.0)
        return _answer()

    check = check_wolfram_recompute(slow, timeout_s=0.2)
    result = check({"claims": [MATCH_CLAIM]})
    assert not result.ok
    assert "timed out" in result.detail


def test_unparseable_answer_fails_closed():
    answer = OracleAnswer(result=None, interpretation="2+2", raw="gibberish")
    check = check_wolfram_recompute(_stub({MATCH_QUERY: answer}))
    result = check({"claims": [MATCH_CLAIM]})
    assert not result.ok
    assert "unparseable" in result.detail


def test_missing_interpretation_fails_closed():
    answer = OracleAnswer(result=79.48, interpretation=None, raw="79.48")
    check = check_wolfram_recompute(_stub({MATCH_QUERY: answer}))
    result = check({"claims": [MATCH_CLAIM]})
    assert not result.ok
    assert "interpretation" in result.detail


def test_empty_interpretation_fails_closed():
    answer = OracleAnswer(result=79.48, interpretation="", raw="79.48")
    check = check_wolfram_recompute(_stub({MATCH_QUERY: answer}))
    result = check({"claims": [MATCH_CLAIM]})
    assert not result.ok
    assert "interpretation" in result.detail


def test_no_transport_fails_closed():
    check = check_wolfram_recompute()
    result = check({"claims": [MATCH_CLAIM]})
    assert not result.ok
    assert "no oracle transport" in result.detail


def test_unparseable_claim_line_fails_closed():
    check = check_wolfram_recompute(_matching_transport())
    result = check({"claims": ["this is not a claim at all"]})
    assert not result.ok
    assert "uncheckable claim" in result.detail


def test_artifact_with_no_claims_fails_closed():
    check = check_wolfram_recompute(_matching_transport())
    assert not check({"text": "some work, no numbers stated"}).ok
    assert not check({"claims": []}).ok
    assert not check({}).ok


def test_claims_read_from_text_claim_lines():
    check = check_wolfram_recompute(_matching_transport())
    artifact = {"text": "some work\nCLAIM: " + MATCH_CLAIM + "\n"}
    assert check(artifact).ok


def test_scalar_cap_breach_fails_without_calling_the_oracle():
    calls = []

    def counting(query):
        calls.append(query)
        return OracleAnswer(result=1.0, interpretation="one")

    claims = [f"q{i} = 1 +/- 0.01" for i in range(MAX_WOLFRAM_CLAIMS + 1)]
    check = check_wolfram_recompute(counting)
    result = check({"claims": claims})
    assert not result.ok
    assert "cap" in result.detail
    assert str(MAX_WOLFRAM_CLAIMS) in result.detail
    assert calls == []


def test_scalar_cap_exactly_eight_passes():
    def one(query):
        return OracleAnswer(result=1.0, interpretation="one")

    claims = [f"q{i} = 1 +/- 0.01" for i in range(MAX_WOLFRAM_CLAIMS)]
    assert check_wolfram_recompute(one)({"claims": claims}).ok


def test_tolerance_respected_per_claim():
    def oracle(query):
        return OracleAnswer(result=10.05, interpretation="ten point oh five")

    tight = check_wolfram_recompute(oracle)
    assert not tight({"claims": ["x = 10.0 +/- 0.01"]}).ok
    loose = check_wolfram_recompute(oracle)
    assert loose({"claims": ["x = 10.0 +/- 0.1"]}).ok


def test_delta_exactly_at_tolerance_passes():
    def oracle(query):
        return OracleAnswer(result=10.5, interpretation="ten point five")

    assert check_wolfram_recompute(oracle)({"claims": ["x = 10.0 +/- 0.5"]}).ok


def test_opt_in_registration_present_with_transport_absent_by_default():
    panel = InstrumentPanel()
    register_wolfram_check(panel, _matching_transport())
    assert WOLFRAM_CHECK_NAME in panel.checks
    assert panel.run_all({"claims": [MATCH_CLAIM]}).ok

    bare = InstrumentPanel()
    assert WOLFRAM_CHECK_NAME not in bare.checks
    assert not bare.run_all({"claims": [MATCH_CLAIM]}).ok


def test_default_panel_unchanged():
    panel = default_panel(max_cost_usd=1.0)
    assert WOLFRAM_CHECK_NAME not in panel.checks
    assert set(panel.checks) == {
        "non_empty_output",
        "required_keys",
        "cost_ceiling",
    }
    assert panel.run_all({"text": "hello", "cost_usd": 0.5}).ok


def test_panel_default_bound_does_not_apply_to_wolfram_check():
    def slow(query):
        time.sleep(0.5)
        return _answer()

    # Panel bound is 0.05 s; the Wolfram check's own bound is 5 s.
    panel = InstrumentPanel(timeout_s=0.05)
    register_wolfram_check(panel, slow, timeout_s=5.0)
    assert panel.run_all({"claims": [MATCH_CLAIM]}).ok


def test_check_own_bound_still_denies():
    def slow(query):
        time.sleep(1.0)
        return _answer()

    panel = InstrumentPanel(timeout_s=None)
    register_wolfram_check(panel, slow, timeout_s=0.1)
    result = panel.run_all({"claims": [MATCH_CLAIM]})
    assert not result.ok
    assert "timed out" in result.failures[0].detail


def test_extractor_parses_valid_line():
    claims = extract_numeric_claims({"claims": ["2+2 = 4 +/- 0.001"]})
    assert len(claims) == 1
    assert claims[0].query == "2+2"
    assert claims[0].claim_value == 4.0
    assert claims[0].tolerance == 0.001


def test_extractor_rejects_bad_lines():
    with pytest.raises(UncheckableClaimError):
        extract_numeric_claims({"claims": ["2+2 = four +/- 0.01"]})
    with pytest.raises(UncheckableClaimError):
        extract_numeric_claims({"claims": ["2+2 = 4"]})
    with pytest.raises(UncheckableClaimError):
        extract_numeric_claims({"claims": ["2+2 = 4 +/- -0.01"]})
    with pytest.raises(UncheckableClaimError):
        extract_numeric_claims({"claims": ["= 4 +/- 0.01"]})
    with pytest.raises(UncheckableClaimError):
        extract_numeric_claims({"claims": "not a list"})
    with pytest.raises(UncheckableClaimError):
        extract_numeric_claims({"text": "no claim lines here"})


def test_parse_llm_answer_sections():
    body = "Input interpretation:\n2+2\n\nResult:\n4\n"
    parsed = parse_llm_answer(body)
    assert parsed.result == 4.0
    assert parsed.interpretation == "2+2"


def test_parse_llm_answer_same_line_header_and_units():
    body = (
        "Input interpretation: perimeter of rectangle\n\nResult:\n79.48 m\n"
    )
    parsed = parse_llm_answer(body)
    assert parsed.result == 79.48
    assert parsed.interpretation == "perimeter of rectangle"


def test_parse_llm_answer_prefers_decimal_approximation():
    body = (
        "Input interpretation: sqrt(2)\n\nResult:\nsqrt(2)\n\n"
        "Decimal approximation:\n1.41421356\n"
    )
    parsed = parse_llm_answer(body)
    assert parsed.result == 1.41421356


def test_parse_llm_answer_symbolic_result_is_unparseable():
    body = "Input interpretation: integrate x^2\n\nResult:\nx^3/3 + constant\n"
    parsed = parse_llm_answer(body)
    assert parsed.result is None
    assert parsed.interpretation == "integrate x^2"


def test_parse_llm_answer_missing_interpretation():
    body = "Result:\n4\n"
    parsed = parse_llm_answer(body)
    assert parsed.result == 4.0
    assert parsed.interpretation is None


def _fake_helper(tmp_path, stdout, exit_code=0):
    helper = tmp_path / "wolfram.py"
    helper.write_text(
        "import json, sys\n"
        f"print(json.dumps({stdout!r}))\n"
        f"sys.exit({exit_code})\n"
    )
    return helper


def test_live_transport_against_fake_helper(tmp_path):
    body = "Input interpretation: 2+2\n\nResult:\n4\n"
    helper = _fake_helper(
        tmp_path, {"status": 200, "body": body}
    )
    transport = wolfram_live_transport(helper_path=helper)
    answer = transport("2+2")
    assert answer.result == 4.0
    assert answer.interpretation == "2+2"

    check = check_wolfram_recompute(transport)
    assert check({"claims": ["2+2 = 4 +/- 0.001"]}).ok


def test_live_transport_501_from_fake_helper(tmp_path):
    helper = _fake_helper(tmp_path, {"status": 501, "body": "not implemented"})
    transport = wolfram_live_transport(helper_path=helper)
    with pytest.raises(OracleTransportError) as excinfo:
        transport("a compound multi-clause query, and another clause")
    assert excinfo.value.status == 501


def test_live_transport_helper_failure_is_typed_error(tmp_path):
    helper = _fake_helper(tmp_path, {"status": 200, "body": "ok"}, exit_code=3)
    transport = wolfram_live_transport(helper_path=helper)
    with pytest.raises(OracleTransportError):
        transport("2+2")


def test_live_transport_missing_helper_is_typed_error(tmp_path):
    transport = wolfram_live_transport(helper_path=tmp_path / "no-such-helper.py")
    with pytest.raises(OracleTransportError):
        transport("2+2")


def test_live_transport_never_invoked_by_default_panel():
    # The default panel must not shell to any helper: it carries no
    # wolfram check at all, so a run touches nothing external.
    panel = default_panel()
    assert WOLFRAM_CHECK_NAME not in panel.checks
    assert panel.run_all({"text": "hello"}).ok
