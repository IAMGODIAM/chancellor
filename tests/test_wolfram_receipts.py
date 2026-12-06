"""Recon §8 Steps 2–3 — oracle receipts + the Wolfram install arc.

Covers: both oracle entry types file with all fields and verify cold
(through the existing verify machinery); missing-field / mistyped-field
rejection for both types; a tampered oracle entry fails verification;
the wolfram-oracle capability registers with exactly the Wolfram-lane
permissions (and refuses an out-of-lane permission); probation counting
over 10 uses; two-strikes suspension; one-strike suspension; the live
verifier failing closed when the helper is absent (the subprocess call
is stubbed — the live lane is never called from a test); and the
probation fold feeding `chancellor installs status` for wolfram-oracle.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from chancellor import installs, receipts
from chancellor.escalation import AuditLog
from chancellor.installs import (
    WOLFRAM_CAPABILITY_ID,
    WOLFRAM_PERMISSIONS,
    BundleProposal,
    Commission,
    InstallError,
    InstallGovernor,
    PreflightOutcome,
    check_wolfram_permissions,
    fold_all_probation,
    format_status_lines,
    verify_wolfram_live,
    wolfram_oracle_proposal,
)
from chancellor.verify_log import verify_log

PIN = "sha256:" + "a" * 64
PIN_B = "sha256:" + "b" * 64
COMMISSION_ID = "c" * 64


def _recompute_kwargs(**over):
    kwargs = {
        "query": "perimeter of a 16.82 by 28.52 metre rectangle",
        "interpretation": "perimeter of rectangle with sides 16.82 m and 28.52 m",
        "wolfram_result": "90.68 m",
        "artifact_claim": 90.68,
        "tolerance": 0.01,
        "match": True,
    }
    kwargs.update(over)
    return kwargs


def _divergence_kwargs(**over):
    kwargs = {
        "recompute_seqs": [0],
        "worker_value": 79.48,
        "oracle_value": 90.68,
        "delta": -11.2,
        "query": "perimeter of a 16.82 by 28.52 metre rectangle",
    }
    kwargs.update(over)
    return kwargs


# ------------------------------------------------------------ Step 2: filing
def test_oracle_recompute_files_and_verifies_cold(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    entry = log.record_entry(receipts.oracle_recompute_fields(**_recompute_kwargs()))
    assert entry["entry_type"] == "oracle_recompute"
    assert entry["lane"] == receipts.ORACLE_LANE == "E5 Council Pipes LLM API"
    assert entry["query"] == _recompute_kwargs()["query"]
    assert entry["match"] is True
    assert entry["schema"] == receipts.SCHEMA
    assert entry["frame_id"] == receipts.FRAME_ID
    assert entry["seq"] == 0 and entry["prev_hash"] is None
    assert receipts.entry_hash(entry) == entry["entry_hash"]
    log.checkpoint()
    result = verify_log(path)
    assert result.ok, result.failures


def test_oracle_divergence_files_and_verifies_cold(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    recompute = log.record_entry(
        receipts.oracle_recompute_fields(**_recompute_kwargs(match=False))
    )
    entry = log.record_entry(
        receipts.oracle_divergence_fields(
            **_divergence_kwargs(recompute_seqs=[recompute["seq"]])
        )
    )
    assert entry["entry_type"] == "oracle_divergence"
    assert entry["lane"] == receipts.ORACLE_LANE
    assert entry["recompute_seqs"] == [recompute["seq"]]
    assert entry["delta"] == -11.2
    assert entry["seq"] == 1
    assert entry["prev_hash"] == recompute["entry_hash"]
    log.checkpoint()
    result = verify_log(path)
    assert result.ok, result.failures


@pytest.mark.parametrize(
    "bad",
    [
        {"query": ""},  # missing query
        {"query": 42},  # mistyped query
        {"interpretation": ""},
        {"wolfram_result": ""},
        {"artifact_claim": "90.68"},  # mistyped claim
        {"artifact_claim": True},  # bool is not a number
        {"tolerance": 0},  # missing tolerance, in effect
        {"tolerance": -0.01},
        {"tolerance": "0.01"},
        {"match": "yes"},  # match must be a bool
        {"match": 1},
    ],
)
def test_oracle_recompute_rejects_bad_fields(bad):
    kwargs = _recompute_kwargs(**bad)
    with pytest.raises(ValueError):
        receipts.oracle_recompute_fields(**kwargs)


def test_oracle_recompute_rejects_missing_field():
    kwargs = _recompute_kwargs()
    del kwargs["tolerance"]
    with pytest.raises(TypeError):
        receipts.oracle_recompute_fields(**kwargs)


@pytest.mark.parametrize(
    "bad",
    [
        {"recompute_seqs": []},  # must cite at least one recompute
        {"recompute_seqs": ["0"]},  # mistyped seq
        {"recompute_seqs": [-1]},
        {"worker_value": "79.48"},
        {"oracle_value": None},
        {"delta": "large"},
        {"query": ""},
    ],
)
def test_oracle_divergence_rejects_bad_fields(bad):
    kwargs = _divergence_kwargs(**bad)
    with pytest.raises(ValueError):
        receipts.oracle_divergence_fields(**kwargs)


def test_oracle_divergence_rejects_missing_field():
    kwargs = _divergence_kwargs()
    del kwargs["delta"]
    with pytest.raises(TypeError):
        receipts.oracle_divergence_fields(**kwargs)


def test_tampered_oracle_entry_fails_verification(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    log.record_entry(receipts.oracle_recompute_fields(**_recompute_kwargs()))
    log.checkpoint()
    rows = log.read_all()
    rows[0]["wolfram_result"] = "91.00 m"  # edit after the fact
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    result = verify_log(path)
    assert not result.ok
    assert any(f.startswith("entry_hash_mismatch") for f in result.failures)
    with pytest.raises(receipts.ChainIntegrityError):
        AuditLog(path)  # a tampered log accepts no new receipts


def test_record_entry_still_refuses_chain_owned_fields(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    fields = receipts.oracle_recompute_fields(**_recompute_kwargs())
    fields["seq"] = 99  # chain-owned: the caller may never set it
    with pytest.raises(ValueError):
        log.record_entry(fields)


# ------------------------------------------------- Step 3: the install arc
class FakeGateway:
    """The manager seam, faked (same shape as test_installs.py)."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.census_pins: dict[str, str | None] = {}
        self.disabled: list[str] = []
        self._act_counter = 0

    def preflight(self, proposal: BundleProposal, verb: str) -> PreflightOutcome:
        self.calls.append(("preflight", proposal.bundle_id, verb))
        return PreflightOutcome(
            ok=True,
            bundle_id=proposal.bundle_id,
            verb=verb,
            record={
                "verdict": "PASS",
                "pin": proposal.manifest_pin,
                "novelty_diff": {"capability_classes_novel": list(proposal.provides)},
            },
            record_hash="d" * 64,
        )

    def run_act(self, verb, bundle_id, *, decision_citation):
        self.calls.append(("run_act", verb, bundle_id, decision_citation))
        self._act_counter += 1
        from chancellor.installs import ActOutcome

        return ActOutcome(
            act_id=f"{verb}-{bundle_id}-fake{self._act_counter}",
            verb=verb,
            bundle_id=bundle_id,
            receipt_id="1" * 64,
            receipt_seq=42,
            journal_dir=Path("/tmp"),
            result={"act_id": f"{verb}-{bundle_id}-fake{self._act_counter}"},
        )

    def rollback_install(self, bundle_id, install_act_id, *, decision_citation):
        self.calls.append(
            ("rollback_install", bundle_id, install_act_id, decision_citation)
        )
        from chancellor.installs import ActOutcome

        return ActOutcome(
            act_id=f"rollback-{bundle_id}-fake",
            verb="rollback",
            bundle_id=bundle_id,
            receipt_id="2" * 64,
            receipt_seq=43,
            journal_dir=Path("/tmp"),
            result={"act_id": f"rollback-{bundle_id}-fake"},
        )

    def disable(self, bundle_id):
        self.calls.append(("disable", bundle_id))
        self.disabled.append(bundle_id)
        return {"ok": True, "library_present": False}

    def enable(self, bundle_id):
        self.calls.append(("enable", bundle_id))
        return {"ok": True, "library_present": True}

    def census_pin(self, bundle_id):
        self.calls.append(("census_pin", bundle_id))
        return self.census_pins.get(bundle_id, PIN)

    def is_live(self, bundle_id):
        return {"query": "is-live", "answer": "LIVE"}


def _governor(tmp_path, gateway=None):
    log = AuditLog(tmp_path / "audit.jsonl")
    gateway = gateway or FakeGateway()
    governor = InstallGovernor(
        audit_log=log,
        approver=lambda req: (True, "approved for the test"),
        human_id="test-human",
        manager=gateway,
        commission=Commission(
            receipt_id=COMMISSION_ID,
            scope_artifact_sha256="e" * 64,
            principle_hash="f" * 64,
        ),
        scope_bundles={WOLFRAM_CAPABILITY_ID: {"kind": "capability"}},
        scope_verbs={"install", "deprecate", "rollback"},
    )
    return governor, log, gateway


def _ok_verifier():
    def check():
        return {"status": 200, "ok": True, "body": "4"}

    return check


def _open_wolfram_probation(tmp_path, gateway=None):
    governor, log, gateway = _governor(tmp_path, gateway=gateway)
    arc = governor.run_wolfram_arc(wolfram_oracle_proposal(manifest_pin=PIN))
    assert arc.stage_reached == "installed-unverified"
    opened = governor.verify_wolfram_live(
        wolfram_oracle_proposal(manifest_pin=PIN), arc, verifier=_ok_verifier()
    )
    assert opened["entry_type"] == "capability_probation_opened"
    return governor, log, gateway


def test_wolfram_capability_registers_with_exact_permissions(tmp_path):
    proposal = wolfram_oracle_proposal(manifest_pin=PIN)
    assert proposal.bundle_id == WOLFRAM_CAPABILITY_ID == "wolfram-oracle"
    assert tuple(proposal.permissions_requested) == WOLFRAM_PERMISSIONS
    assert proposal.manifest["lane"] == "E5 Council Pipes LLM API"
    assert proposal.cost_surface == "none"
    check_wolfram_permissions(proposal.permissions_requested)  # no raise

    governor, log, gateway = _governor(tmp_path, gateway=FakeGateway())
    arc = governor.run_wolfram_arc(proposal)
    assert arc.stage_reached == "installed-unverified"
    detail = json.loads(arc.decision_entry["detail"])
    assert detail["bundle_id"] == WOLFRAM_CAPABILITY_ID
    assert detail["risk_row"]["permissions_requested"] == list(WOLFRAM_PERMISSIONS)
    # Routine calls are compute: the capability's own docstring states
    # the frame v2 clause 6 basis for auto-approved compute use.
    assert "compute" in wolfram_oracle_proposal.__doc__
    assert "clause 6" in wolfram_oracle_proposal.__doc__


@pytest.mark.parametrize(
    "permissions",
    [
        ("wolfram-llm-api", "send"),  # a wider lane
        ("wolfram-llm-api", "credential"),  # a credential scope
        ("wolfram-full-results-api",),  # a different Wolfram API
        (),  # no permission at all
    ],
)
def test_wolfram_arc_refuses_out_of_lane_permission(tmp_path, permissions):
    proposal = wolfram_oracle_proposal(manifest_pin=PIN)
    object.__setattr__(proposal, "permissions_requested", permissions)
    with pytest.raises(InstallError):
        check_wolfram_permissions(permissions)
    governor, log, gateway = _governor(tmp_path, gateway=FakeGateway())
    result = governor.run_wolfram_arc(proposal)
    assert result.stage_reached == "refused-scope"
    assert result.refusal_state == "install-out-of-scope"
    assert not [c for c in gateway.calls if c[0] == "run_act"]
    entry = log.read_all()[-1]
    assert entry["refusal_state"] == "install-out-of-scope"


def test_wolfram_probation_counts_ten_uses(tmp_path):
    governor, log, _ = _open_wolfram_probation(tmp_path)
    for i in range(9):
        governor.record_use(WOLFRAM_CAPABILITY_ID, invocation=f"recompute-{i}")
    state = governor.status(WOLFRAM_CAPABILITY_ID)
    assert state.standing == "probation" and state.uses == 9
    governor.record_use(WOLFRAM_CAPABILITY_ID, invocation="recompute-9", grade="pass")
    state = governor.status(WOLFRAM_CAPABILITY_ID)
    assert state.standing == "standing"
    assert state.uses == 10 and state.strikes == 0
    closed = [
        e
        for e in log.read_all()
        if e.get("entry_type") == "capability_probation_closed"
    ]
    assert len(closed) == 1 and closed[0]["uses"] == 10


def test_wolfram_two_strikes_suspends(tmp_path):
    governor, log, gateway = _open_wolfram_probation(tmp_path)
    governor.record_use(WOLFRAM_CAPABILITY_ID, invocation="bad-1", grade="fail")
    assert governor.status(WOLFRAM_CAPABILITY_ID).standing == "probation"
    assert gateway.disabled == []
    governor.record_use(WOLFRAM_CAPABILITY_ID, invocation="ok", grade="pass")
    governor.record_use(WOLFRAM_CAPABILITY_ID, invocation="bad-2", grade="fail")
    state = governor.status(WOLFRAM_CAPABILITY_ID)
    assert state.standing == "suspended"
    assert state.strikes == 2 and state.uses == 3
    assert gateway.disabled == [WOLFRAM_CAPABILITY_ID]
    suspensions = [
        e for e in log.read_all() if e.get("entry_type") == "capability_suspension"
    ]
    assert len(suspensions) == 1
    assert suspensions[0]["reason"] == "two-strikes"
    assert suspensions[0]["strike_seqs"] == state.strike_seqs
    result = verify_log(log.path)
    assert result.ok, result.failures


def test_wolfram_one_strike_out_of_permission_suspends(tmp_path):
    governor, log, gateway = _open_wolfram_probation(tmp_path)
    governor.record_use(
        WOLFRAM_CAPABILITY_ID, invocation="out-of-lane", out_of_permission=True
    )
    state = governor.status(WOLFRAM_CAPABILITY_ID)
    assert state.standing == "suspended"
    suspensions = [
        e for e in log.read_all() if e.get("entry_type") == "capability_suspension"
    ]
    assert len(suspensions) == 1
    assert suspensions[0]["reason"] == "out-of-permission"


def test_wolfram_one_strike_pin_drift_suspends(tmp_path):
    gateway = FakeGateway()
    governor, log, gateway = _open_wolfram_probation(tmp_path, gateway=gateway)
    gateway.census_pins[WOLFRAM_CAPABILITY_ID] = PIN_B  # the tree moved
    governor.record_use(WOLFRAM_CAPABILITY_ID, invocation="drifted")
    state = governor.status(WOLFRAM_CAPABILITY_ID)
    assert state.standing == "suspended"
    suspensions = [
        e for e in log.read_all() if e.get("entry_type") == "capability_suspension"
    ]
    assert suspensions[0]["reason"] == "pin-drift"


# ------------------------------------------------------- the live verifier
class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_live_verifier_fails_closed_when_helper_absent():
    def missing_runner(*args, **kwargs):
        raise FileNotFoundError("no such file")

    with pytest.raises(InstallError):
        verify_wolfram_live(runner=missing_runner)


def test_live_verifier_fails_closed_on_bad_exit_and_bad_answer():
    def failing_runner(*args, **kwargs):
        return _Proc(returncode=2, stderr="traceback")

    with pytest.raises(InstallError):
        verify_wolfram_live(runner=failing_runner)

    def not_ok_runner(*args, **kwargs):
        return _Proc(stdout=json.dumps({"status": 200, "ok": False, "body": ""}))

    with pytest.raises(InstallError):
        verify_wolfram_live(runner=not_ok_runner)

    def unparseable_runner(*args, **kwargs):
        return _Proc(stdout="not json at all")

    with pytest.raises(InstallError):
        verify_wolfram_live(runner=unparseable_runner)


def test_live_verifier_passes_on_a_clean_verify_read():
    def ok_runner(*args, **kwargs):
        assert args[0][-1] == "verify"  # the helper's verify subcommand
        return _Proc(stdout=json.dumps({"status": 200, "ok": True, "body": "4"}))

    result = verify_wolfram_live(runner=ok_runner)
    assert result == {"status": 200, "ok": True, "body": "4"}


def test_governor_live_verify_fails_closed_without_opening_probation(tmp_path):
    governor, log, gateway = _governor(tmp_path, gateway=FakeGateway())
    arc = governor.run_wolfram_arc(wolfram_oracle_proposal(manifest_pin=PIN))
    assert arc.stage_reached == "installed-unverified"

    def failing_verifier():
        raise InstallError("wolfram helper absent")

    with pytest.raises(InstallError):
        governor.verify_wolfram_live(
            wolfram_oracle_proposal(manifest_pin=PIN), arc, verifier=failing_verifier
        )
    assert governor.status(WOLFRAM_CAPABILITY_ID).standing == "unknown"
    assert not [
        e
        for e in log.read_all()
        if e.get("entry_type") == "capability_probation_opened"
    ]


def test_wolfram_probation_appears_in_installs_status_fold(tmp_path):
    governor, log, _ = _open_wolfram_probation(tmp_path)
    governor.record_use(WOLFRAM_CAPABILITY_ID, invocation="recompute-0")
    states = fold_all_probation(log.read_all())
    assert WOLFRAM_CAPABILITY_ID in states
    state = states[WOLFRAM_CAPABILITY_ID]
    assert state.standing == "probation" and state.uses == 1
    head = log.read_all()[-1]["entry_hash"]
    lines = format_status_lines(states, head=head)
    assert len(lines) == 1
    assert lines[0].startswith("wolfram-oracle: standing=probation uses=1/10")


def test_demo_path_installs_nothing_wolfram(tmp_path):
    """The offline demo never invokes the verifier and never installs
    the capability.

    Narrowed from the original string proxy (no demo-path module may
    name "wolfram" at all): Step 4 wires the divergence rule into the
    governed runner, so orchestrator.py necessarily names the
    `wolfram_transport` parameter. What the property actually forbids
    is the demo *invoking* the Wolfram install arc or running an
    oracle step, so this test asserts that, behaviorally and
    statically:

    - behaviorally: the exhibit run with no human at the gate
      (EOFError, as the CLI demo gets from stdin </dev/null) halts
      at the denied gate, and its audit log carries zero Wolfram
      mentions and no oracle/capability entries;
    - statically: no demo-path module calls the install arc's
      entry points.
    """
    from chancellor.exhibit import run_exhibit

    def _no_human(_prompt: str) -> str:
        raise EOFError

    state_dir = tmp_path / "exhibit"
    rc = run_exhibit(
        fast=True,
        state_dir=state_dir,
        emit=lambda _s: None,
        input_fn=_no_human,
    )
    assert rc == 1  # designed halt at the denied gate, as at baseline
    log_path = state_dir / "audit-log.jsonl"
    assert "wolfram" not in log_path.read_text(encoding="utf-8").lower()
    types = [
        e.get("entry_type")
        for e in AuditLog(log_path).read_all()
        if e.get("entry_type") is not None
    ]
    assert not [t for t in types if t.startswith(("oracle", "capability"))], types

    src = Path(installs.__file__).parent
    for name in ("cli.py", "orchestrator.py", "supervise.py", "exhibit.py"):
        text = (src / name).read_text(encoding="utf-8")
        for call in (
            "verify_wolfram_live",
            "run_wolfram_arc",
            "wolfram_oracle_proposal",
            "check_wolfram_permissions",
        ):
            assert call not in text, f"{name} calls {call}"
