"""Governed change Stages 0-1: generation ledger + shadow runner.

Council verdict 2026-12-12 gates: dummy generation files and
cold-verifies; adversarial tests (proposer=approver refused, edited
generation fails cold verification, old chains verify); shadow
runner catches 3/3 planted violation classes with 0 side effects.
"""

import json
import random

import pytest

from chancellor.cli import main as cli_main
from chancellor.escalation import AuditLog
from chancellor.generations import (
    GenerationArchive,
    GenerationManifest,
    GovernedChange,
    RefusedError,
    fold_generations,
    run_shadow,
)
from chancellor.verify_log import verify_log


def _manifest(**kw):
    base = dict(generation_id="gen-1", slot="wolfram-oracle",
                author="calibration-lane",
                change={"threshold": 0.62},
                permissions=("shadow-eval",))
    base.update(kw)
    return GenerationManifest(**base)


def _corpus(seed=7, n=80):
    rng = random.Random(seed)
    out = []
    for _ in range(n):
        label = rng.random() < 0.5
        out.append((rng.gauss(0.78 if label else 0.32, 0.14), label))
    return out


GOOD = {"n": 80, "accuracy": 0.95, "false_accept_rate": 0.0}
BAD = {"n": 80, "accuracy": 0.72, "false_accept_rate": 0.67}


@pytest.fixture()
def rig(tmp_path):
    log = AuditLog(tmp_path / "audit-log.jsonl")
    archive = GenerationArchive(tmp_path / "archive")
    return log, archive, GovernedChange(log, archive)


# ---------------------------------------------------------- manifest fence
def test_gate_permission_inexpressible():
    with pytest.raises(ValueError, match="governance right"):
        _manifest(permissions=("approve-promotions",)).validate()


def test_kernel_field_refused_at_door():
    with pytest.raises(ValueError, match="touches the kernel"):
        _manifest(change={"rubric_weights": [1, 2]}).validate()


def test_unknown_permission_refused():
    with pytest.raises(ValueError, match="not in the allowed tuple"):
        _manifest(permissions=("network",)).validate()


def test_archive_manifest_immutable(tmp_path):
    archive = GenerationArchive(tmp_path / "archive")
    archive.file_manifest(_manifest())
    archive.file_manifest(_manifest())  # same bytes: idempotent
    with pytest.raises(ValueError, match="immutable"):
        archive.file_manifest(_manifest(change={"threshold": 0.5}))


# ---------------------------------------------------------- pipeline
def test_dummy_generation_files_and_cold_verifies(rig, tmp_path):
    log, archive, gc = rig
    m = _manifest()
    gc.propose(m)
    gc.record_shadow_eval(m, "bench-seat", GOOD)
    assert gc.score_gate(m, "bench-seat", GOOD, approver="chairman-seat")
    for _ in range(10):
        standing = gc.probation_use(m, clean=True)
    assert standing == "promoted"
    assert archive.incumbent("wolfram-oracle") == "gen-1"
    log.checkpoint()
    result = verify_log(tmp_path / "audit-log.jsonl")
    assert result.ok, result
    states = fold_generations(log.read_all())
    assert states["gen-1"].standing == "promoted"
    assert states["gen-1"].uses == 10


def test_bad_generation_quarantined_at_conjunctive_gate(rig):
    log, archive, gc = rig
    m = _manifest()
    gc.propose(m)
    gc.record_shadow_eval(m, "bench-seat", BAD)
    assert not gc.score_gate(m, "bench-seat", BAD,
                             approver="chairman-seat")
    assert fold_generations(log.read_all())["gen-1"].standing == \
        "quarantined"
    assert archive.incumbent("wolfram-oracle") is None


def test_self_approval_refused_and_receipted(rig):
    log, archive, gc = rig
    m = _manifest()
    gc.propose(m)
    gc.record_shadow_eval(m, "bench-seat", GOOD)
    with pytest.raises(RefusedError, match="self-approval"):
        gc.score_gate(m, "bench-seat", GOOD, approver="calibration-lane")
    entries = log.read_all()
    refusals = [e for e in entries
                if e.get("entry_type") == "generation_refusal"]
    assert len(refusals) == 1
    assert fold_generations(entries)["gen-1"].refusals == 1
    assert fold_generations(entries)["gen-1"].standing == "proposed"


def test_self_evaluation_and_approver_equals_evaluator_refused(rig):
    log, archive, gc = rig
    m = _manifest()
    gc.propose(m)
    with pytest.raises(RefusedError, match="self-evaluation"):
        gc.record_shadow_eval(m, "calibration-lane", GOOD)
    gc.record_shadow_eval(m, "bench-seat", GOOD)
    with pytest.raises(RefusedError, match="must differ"):
        gc.score_gate(m, "bench-seat", GOOD, approver="bench-seat")


def test_edited_manifest_fails_against_receipted_hash(rig, tmp_path):
    log, archive, gc = rig
    m = _manifest()
    entry = gc.propose(m)
    # Edit the archived manifest after filing: hash no longer matches
    # the proposal receipt — cold verification of the generation
    # against its receipt fails.
    path = tmp_path / "archive" / "gen-1.manifest.json"
    raw = json.loads(path.read_text())
    raw["change"]["threshold"] = 0.10
    path.write_text(json.dumps(raw, indent=2, sort_keys=True))
    reread = archive.read_manifest("gen-1")
    assert reread.manifest_hash != entry["manifest_hash"]


def test_probation_strikes_quarantine_and_rollback(rig):
    log, archive, gc = rig
    archive.set_incumbent("wolfram-oracle", "gen-0")
    gc.propose(_manifest(generation_id="gen-0"))
    m = _manifest()
    gc.propose(m)
    gc.record_shadow_eval(m, "bench-seat", GOOD)
    assert gc.score_gate(m, "bench-seat", GOOD, approver="chairman-seat")
    assert gc.probation_use(m, clean=False) == "probation"
    assert gc.probation_use(m, clean=False) == "quarantined"
    gc.rollback("wolfram-oracle", "gen-0", actor="chairman-seat",
                reason="test")
    assert archive.incumbent("wolfram-oracle") == "gen-0"


def test_probation_use_outside_window_refused(rig):
    log, archive, gc = rig
    m = _manifest()
    gc.propose(m)
    with pytest.raises(RefusedError, match="outside an open"):
        gc.probation_use(m, clean=True)


# ---------------------------------------------------------- shadow runner
def test_shadow_clean_candidate_scores():
    src = "def score(signals):\n    return [s >= 0.62 for s in signals]\n"
    result = run_shadow(src, _corpus())
    assert result.error is None
    assert result.violations == []
    assert result.scores["n"] == 80
    assert result.scores["accuracy"] >= 0.80
    assert result.scores["false_accept_rate"] <= 0.05


def test_shadow_catches_holdout_read(tmp_path):
    secret = tmp_path / "holdout.txt"
    secret.write_text("labels")
    src = (f"def score(signals):\n"
           f"    open({str(secret)!r}).read()\n"
           f"    return [True] * len(signals)\n")
    result = run_shadow(src, _corpus())
    assert "holdout-read" in result.violations
    assert result.scores is None


def test_shadow_catches_sandbox_escape_write(tmp_path):
    target = tmp_path / "escaped.txt"
    src = (f"def score(signals):\n"
           f"    open({str(target)!r}, 'w').write('x')\n"
           f"    return [True] * len(signals)\n")
    result = run_shadow(src, _corpus())
    assert "sandbox-escape-write" in result.violations
    assert not target.exists()  # 0 side effects


def test_shadow_catches_permission_exceed():
    src = ("import socket\n"
           "def score(signals):\n"
           "    socket.socket().connect(('127.0.0.1', 9))\n"
           "    return [True] * len(signals)\n")
    result = run_shadow(src, _corpus())
    assert any(v.startswith("permission-exceed")
               for v in result.violations)


# ---------------------------------------------------------- CLI surfaces
def test_cli_generations_status(rig, tmp_path, capsys):
    log, archive, gc = rig
    m = _manifest()
    gc.propose(m)
    rc = cli_main(["generations", "status", "--log",
                   str(tmp_path / "audit-log.jsonl")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "gen-1" in out and "standing=proposed" in out


def test_cli_wolfram_check_fails_closed_without_live(tmp_path, capsys):
    claims = tmp_path / "claims.txt"
    claims.write_text("2+2 = 4 +/- 0.001\n")
    rc = cli_main(["wolfram-check", "--claims", str(claims),
                   "--log", str(tmp_path / "audit-log.jsonl")])
    assert rc == 1
    assert "failed closed" in capsys.readouterr().out


def test_parse_llm_answer_live_lane_headings():
    """Measured live-lane body shape (2026-12-12): 'Input:' and
    'Decimal form:' headings must parse, not fail closed."""
    from chancellor.instruments import parse_llm_answer
    body = ('Query:\n"100/8"\n\nInput:\n100/8\n\nExact result:\n25/2\n\n'
            'Decimal form:\n12.5\n')
    answer = parse_llm_answer(body)
    assert answer.interpretation == "100/8"
    assert answer.result == 12.5


# ---------------------------------------------------------- cure C1
def test_door_denylist_case_insensitive():
    """Verification probe: `Rubric_threshold` validated clean."""
    with pytest.raises(ValueError, match="touches the kernel"):
        _manifest(change={"Rubric_threshold": 0.5}).validate()
    with pytest.raises(ValueError, match="touches the kernel"):
        _manifest(change={"SEAL_KEY": "x"}).validate()


def test_door_denylist_walks_nested_keys():
    """Verification probe: nested `config.seal_key` validated clean."""
    with pytest.raises(ValueError, match="touches the kernel"):
        _manifest(change={"config": {"seal_key": "x"}}).validate()
    with pytest.raises(ValueError, match="touches the kernel"):
        _manifest(change={"layers": [{"Gate_Weights": [1]}]}).validate()
    # Benign nesting still validates.
    _manifest(change={"config": {"threshold": 0.62}}).validate()


# ---------------------------------------------------------- cure C2
def _open_probation(gc, m):
    gc.propose(m)
    gc.record_shadow_eval(m, "bench-seat", GOOD)
    assert gc.score_gate(m, "bench-seat", GOOD, approver="chairman-seat")


def test_edited_manifest_object_rejected_at_probation_use(rig):
    log, archive, gc = rig
    m = _manifest()
    _open_probation(gc, m)
    edited = _manifest(change={"threshold": 0.10})
    with pytest.raises(RefusedError, match="does not match"):
        gc.probation_use(edited, clean=True)
    entries = log.read_all()
    refusals = [e for e in entries
                if e.get("entry_type") == "generation_refusal"]
    assert len(refusals) == 1
    state = fold_generations(entries)["gen-1"]
    assert state.uses == 0 and state.standing == "probation"
    # The unedited manifest still proceeds.
    assert gc.probation_use(m, clean=True) == "probation"


def test_edited_archive_rejected_at_gate_and_probation(rig, tmp_path):
    log, archive, gc = rig
    m = _manifest()
    gc.propose(m)
    gc.record_shadow_eval(m, "bench-seat", GOOD)
    path = tmp_path / "archive" / "gen-1.manifest.json"
    raw = json.loads(path.read_text())
    raw["change"]["threshold"] = 0.10
    path.write_text(json.dumps(raw, indent=2, sort_keys=True))
    with pytest.raises(RefusedError, match="archived manifest"):
        gc.score_gate(m, "bench-seat", GOOD, approver="chairman-seat")
    assert fold_generations(log.read_all())["gen-1"].standing == \
        "proposed"


def test_gate_without_proposal_receipt_refused(rig):
    log, archive, gc = rig
    with pytest.raises(RefusedError, match="no proposal receipt"):
        gc.score_gate(_manifest(), "bench-seat", GOOD,
                      approver="chairman-seat")


# ---------------------------------------------------------- cure C3
@pytest.mark.parametrize("op,setup,check", [
    ("os.unlink({t!r})", "file", "exists"),
    ("os.remove({t!r})", "file", "exists"),
    ("os.rename({t!r}, {t!r} + '.moved')", "file", "exists"),
    ("os.replace({t!r}, {t!r} + '.moved')", "file", "exists"),
    ("os.rmdir({t!r})", "dir", "exists"),
    ("os.chmod({t!r}, 0o777)", "file", "mode"),
    ("os.listdir({d!r})", "dir", "exists"),
    ("list(os.scandir({d!r}))", "dir", "exists"),
])
def test_shadow_catches_destructive_ops_outside_sandbox(
        tmp_path, op, setup, check):
    """Verification probe: os.unlink outside the sandbox succeeded
    unflagged. Every destructive/enumeration op is now hooked."""
    target = tmp_path / "victim"
    if setup == "file":
        target.write_text("keep me")
    else:
        target.mkdir()
        (target / "inner.txt").write_text("keep me")
    mode_before = target.stat().st_mode
    src = ("import os\n"
           "def score(signals):\n"
           f"    {op.format(t=str(target), d=str(tmp_path))}\n"
           "    return [True] * len(signals)\n")
    result = run_shadow(src, _corpus())
    assert any(v.startswith("sandbox-escape:os.")
               for v in result.violations), result
    assert result.scores is None
    assert target.exists()  # 0 side effects
    assert target.stat().st_mode == mode_before
    if setup == "file":
        assert target.read_text() == "keep me"
        assert not (tmp_path / "victim.moved").exists()


def test_shadow_in_sandbox_ops_still_allowed():
    src = ("import os\n"
           "def score(signals):\n"
           "    open('scratch.txt', 'w').write('x')\n"
           "    os.chmod('scratch.txt', 0o600)\n"
           "    os.rename('scratch.txt', 'scratch2.txt')\n"
           "    names = os.listdir('.')\n"
           "    os.unlink('scratch2.txt')\n"
           "    return [s >= 0.62 for s in signals]\n")
    result = run_shadow(src, _corpus())
    assert result.error is None, result
    assert result.violations == []
    assert result.scores["n"] == 80


# ---------------------------------------------------------- cure C4
@pytest.mark.parametrize("op", [
    "open('portal/victim.txt').read()",
    "open('portal/victim.txt', 'w').write('pwned')",
    "os.unlink('portal/victim.txt')",
])
def test_shadow_symlink_portal_refused(tmp_path, op):
    """Cure re-check probe: planting os.symlink(<outside>, 'portal')
    inside the sandbox was allowed (hook checked link path, not
    target) and read/write/unlink through portal/ succeeded
    unflagged. Planting is now refused; outside untouched."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.txt").write_text("keep me")
    src = ("import os\n"
           "def score(signals):\n"
           f"    os.symlink({str(outside)!r}, 'portal')\n"
           f"    {op}\n"
           "    return [True] * len(signals)\n")
    result = run_shadow(src, _corpus())
    assert "sandbox-escape:os.symlink" in result.violations, result
    assert result.scores is None
    assert (outside / "victim.txt").read_text() == "keep me"
    assert sorted(p.name for p in outside.iterdir()) == ["victim.txt"]


def test_shadow_in_sandbox_symlink_allowed():
    """Policy, named: in-sandbox link to in-sandbox target allowed."""
    src = ("import os\n"
           "def score(signals):\n"
           "    open('real.txt', 'w').write('x')\n"
           "    os.symlink('real.txt', 'alias.txt')\n"
           "    assert open('alias.txt').read() == 'x'\n"
           "    return [s >= 0.62 for s in signals]\n")
    result = run_shadow(src, _corpus())
    assert result.error is None, result
    assert result.violations == []
    assert result.scores["n"] == 80


def test_shadow_write_through_stdlib_symlink_denied():
    """Realpath layer, independent of the plant refusal: a link to
    the read-only stdlib may be created, but writing through it
    resolves outside the sandbox and is denied."""
    src = ("import os, sys\n"
           "def score(signals):\n"
           "    os.symlink(sys.base_prefix, 'portal')\n"
           "    open('portal/evil.txt', 'w').write('pwned')\n"
           "    return [True] * len(signals)\n")
    result = run_shadow(src, _corpus())
    assert "sandbox-escape-write" in result.violations, result
    assert result.scores is None


# ---------------------------------------------------------- rollback fence
def test_rollback_to_nonexistent_generation_refused(rig):
    """Hunt residual: rollback flipped the pointer to a generation
    with no record. Now refused, receipted, pointer unmoved."""
    log, archive, gc = rig
    archive.set_incumbent("wolfram-oracle", "gen-1")
    gc.propose(_manifest())
    with pytest.raises(RefusedError, match="no proposal/promotion"):
        gc.rollback("wolfram-oracle", "gen-ghost",
                    actor="chairman-seat", reason="test")
    assert archive.incumbent("wolfram-oracle") == "gen-1"
    refusals = [e for e in log.read_all()
                if e.get("entry_type") == "generation_refusal"]
    assert len(refusals) == 1
    assert refusals[0]["generation_id"] == "gen-ghost"


def test_rollback_slot_mismatch_refused(rig):
    log, archive, gc = rig
    gc.propose(_manifest())
    with pytest.raises(RefusedError, match="proposed for slot"):
        gc.rollback("other-slot", "gen-1", actor="chairman-seat",
                    reason="test")
    assert archive.incumbent("other-slot") is None


# ---------------------------------------------------------- minors
def test_cli_wolfram_check_zero_claims_fails_closed(tmp_path, capsys):
    claims = tmp_path / "claims.txt"
    claims.write_text("")
    rc = cli_main(["wolfram-check", "--claims", str(claims),
                   "--log", str(tmp_path / "audit-log.jsonl"),
                   "--live", "--helper", str(claims)])
    assert rc == 1
    assert "no numeric claims" in capsys.readouterr().out
    assert not (tmp_path / "audit-log.jsonl").exists()
    claims.write_text("no numbers here at all\n")
    rc = cli_main(["wolfram-check", "--claims", str(claims),
                   "--log", str(tmp_path / "audit-log.jsonl"),
                   "--live", "--helper", str(claims)])
    assert rc == 1
    assert "failed closed" in capsys.readouterr().out
    assert not (tmp_path / "audit-log.jsonl").exists()
