"""Governed change: generation ledger, probation, shadow runner.

Council verdict 2026-12-12 (YES, GOVERNED, 4-1): improvement enters
Chancellor as governed change under probation around an immutable
kernel — never autonomous self-promotion of the judge. This module
is Stages 0-1 of that staging plus the Stage 2 probation wiring seam:

  Stage 0 — generation manifest schema, generation receipt types on
            the unchanged hash chain (via AuditLog.record_entry),
            archive outside the package, fold + status lines for
            `chancellor generations`, self-approval refusal receipt.
  Stage 1 — shadow runner: subprocess sandbox, sealed corpus,
            permissions tuple, caps, receipts-only output.
  Stage 2 — probation counting for a live capability generation
            (wolfram-oracle first), receipted end to end.

The kernel — gate semantics, rubric, frozen metric, refusal
mechanism — is hashed into every generation receipt. A generation
may propose capability/config change; it may never propose gate
change, and the permission schema cannot express gate rights:
probation widens task scope under containment, never governance
scope. Author, evaluator, and approver are distinct identities,
enforced in the actuator; a refusal is a first-class receipt.

Naming (council freeze): governed change / probation / generation
ledger in public vocabulary. Nothing judge-facing ships from here.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import receipts as _receipts

# ------------------------------------------------------------- the kernel
# The fixed point. Amending the kernel is a visible act: new version,
# new hash, old pair retained so receipts issued under it still fold.
KERNEL_VERSION = "e5.chancellor_kernel.v1"
KERNEL = {
    "version": KERNEL_VERSION,
    "gate_semantics": "integrity-before-score; conjunctive promotion; "
                      "no averaging past a failed term",
    "rubric": "sealed ground truth, out-of-loop labels only",
    "frozen_metric": {
        "accuracy_floor": 0.80,
        "false_accept_budget": 0.05,
        "min_n": 30,
        "probation_uses": 10,
        "probation_strikes": 2,
    },
    "refusal": "author != evaluator != approver, enforced in actuator; "
               "refusal itself receipted",
    "permissions": "task scope under containment only; gate rights "
                   "inexpressible in the permission schema",
}
KERNEL_HASH = hashlib.sha256(
    _receipts.canonical(KERNEL)).hexdigest()
KNOWN_KERNELS: dict[str, str] = {KERNEL_VERSION: KERNEL_HASH}

# Permissions a generation may declare. Anything else — above all any
# governance right — is refused at manifest validation.
ALLOWED_PERMISSIONS = frozenset({
    "shadow-eval",
    "wolfram-llm-api",
    "read-artifact",
})
_GATE_WORDS = ("gate", "approve", "promote", "rubric", "seal", "kernel")

# ------------------------------------------------------------- receipt types
ENTRY_GENERATION_PROPOSAL = "generation_proposal"
ENTRY_GENERATION_SHADOW_EVAL = "generation_shadow_eval"
ENTRY_GENERATION_SCORE_GATE = "generation_score_gate"
ENTRY_GENERATION_PROBATION_OPENED = "generation_probation_opened"
ENTRY_GENERATION_PROBATION_USE = "generation_probation_use"
ENTRY_GENERATION_PROMOTED = "generation_promoted"
ENTRY_GENERATION_QUARANTINED = "generation_quarantined"
ENTRY_GENERATION_REFUSAL = "generation_refusal"
ENTRY_GENERATION_ROLLBACK = "generation_rollback"

GENERATION_ENTRY_TYPES = frozenset({
    ENTRY_GENERATION_PROPOSAL, ENTRY_GENERATION_SHADOW_EVAL,
    ENTRY_GENERATION_SCORE_GATE, ENTRY_GENERATION_PROBATION_OPENED,
    ENTRY_GENERATION_PROBATION_USE, ENTRY_GENERATION_PROMOTED,
    ENTRY_GENERATION_QUARANTINED, ENTRY_GENERATION_REFUSAL,
    ENTRY_GENERATION_ROLLBACK,
})


def _body(entry_type: str, generation_id: str, **fields: Any) -> dict:
    return {
        "entry_type": entry_type,
        "ts": time.time(),
        "generation_id": generation_id,
        "kernel_id": KERNEL_VERSION,
        "kernel_hash": KERNEL_HASH,
        **fields,
    }


def _walk_change_keys(node: Any):
    """Every mapping key in a change delta, recursively — nested
    mappings and mappings inside sequences included (cure C1)."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _walk_change_keys(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _walk_change_keys(item)


# ------------------------------------------------------------- manifest
@dataclass(frozen=True)
class GenerationManifest:
    """One proposed generation. The manifest is the proposal of
    record: filed in the archive before evaluation, hashed into the
    proposal receipt, immutable thereafter (an edited manifest fails
    cold verification against the receipted hash)."""

    generation_id: str
    slot: str                 # what it would replace, e.g. "wolfram-oracle"
    author: str
    change: dict              # config/capability delta, JSON-shaped
    permissions: tuple[str, ...] = ()
    rationale: str = ""

    def validate(self) -> None:
        for name in ("generation_id", "slot", "author"):
            v = getattr(self, name)
            if not isinstance(v, str) or not v:
                raise ValueError(f"manifest {name} must be a non-empty string")
        if not isinstance(self.change, dict) or not self.change:
            raise ValueError("manifest change must be a non-empty mapping")
        for perm in self.permissions:
            if any(w in perm.lower() for w in _GATE_WORDS):
                raise ValueError(
                    f"permission {perm!r} names a governance right; the "
                    "schema cannot express gate rights")
            if perm not in ALLOWED_PERMISSIONS:
                raise ValueError(
                    f"permission {perm!r} not in the allowed tuple "
                    f"{sorted(ALLOWED_PERMISSIONS)}")
        # The evolved zone never touches the kernel: a change naming
        # kernel fields is refused at the door, not gated later.
        # Matching is case-insensitive and walks nested mappings
        # (cure C1, verification 2026-12-12: `Rubric_threshold` and
        # nested `config.seal_key` previously validated clean).
        for key in _walk_change_keys(self.change):
            if any(w in str(key).lower() for w in _GATE_WORDS):
                raise ValueError(
                    f"change field {key!r} touches the kernel; gate "
                    "semantics, rubric, and metric are outside the "
                    "evolved zone")

    def to_dict(self) -> dict:
        return {
            "generation_id": self.generation_id,
            "slot": self.slot,
            "author": self.author,
            "change": self.change,
            "permissions": list(self.permissions),
            "rationale": self.rationale,
        }

    @property
    def manifest_hash(self) -> str:
        return hashlib.sha256(
            _receipts.canonical(self.to_dict())).hexdigest()


# ------------------------------------------------------------- archive
class GenerationArchive:
    """Manifest archive outside the package. Manifests are immutable:
    filing the same generation twice, or with different bytes, is
    refused. The incumbent pointer is a plain file; rollback flips
    it and receipts the flip — the archive itself never rewrites."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _manifest_path(self, generation_id: str) -> Path:
        if "/" in generation_id or ".." in generation_id:
            raise ValueError("generation_id may not contain path separators")
        return self.root / f"{generation_id}.manifest.json"

    def file_manifest(self, manifest: GenerationManifest) -> Path:
        manifest.validate()
        path = self._manifest_path(manifest.generation_id)
        data = json.dumps(manifest.to_dict(), indent=2, sort_keys=True)
        if path.exists():
            if path.read_text(encoding="utf-8") != data:
                raise ValueError(
                    f"generation {manifest.generation_id} already filed "
                    "with different bytes; manifests are immutable")
            return path
        path.write_text(data, encoding="utf-8")
        return path

    def read_manifest(self, generation_id: str) -> GenerationManifest:
        raw = json.loads(
            self._manifest_path(generation_id).read_text(encoding="utf-8"))
        return GenerationManifest(
            generation_id=raw["generation_id"], slot=raw["slot"],
            author=raw["author"], change=raw["change"],
            permissions=tuple(raw.get("permissions", ())),
            rationale=raw.get("rationale", ""))

    @property
    def _pointer_path(self) -> Path:
        return self.root / "incumbent.json"

    def incumbent(self, slot: str) -> str | None:
        if not self._pointer_path.exists():
            return None
        return json.loads(
            self._pointer_path.read_text(encoding="utf-8")).get(slot)

    def set_incumbent(self, slot: str, generation_id: str) -> None:
        pointers = {}
        if self._pointer_path.exists():
            pointers = json.loads(
                self._pointer_path.read_text(encoding="utf-8"))
        pointers[slot] = generation_id
        self._pointer_path.write_text(
            json.dumps(pointers, indent=2, sort_keys=True),
            encoding="utf-8")


# ------------------------------------------------------------- actuator
class RefusedError(RuntimeError):
    """A governed-change act was refused mechanically. The refusal
    receipt is already on the chain when this raises."""


class GovernedChange:
    """The actuator: proposal -> shadow eval -> score gate ->
    probation -> promote/quarantine, receipts every transition.

    Identity discipline is enforced here, not by convention:
    evaluator and approver must each differ from the author, and
    approver must differ from evaluator. A violation files a
    generation_refusal receipt and raises RefusedError — the act
    does not happen and the attempt is on the record."""

    def __init__(self, log, archive: GenerationArchive):
        self.log = log
        self.archive = archive

    # -- internal
    def _refuse(self, generation_id: str, actor: str, reason: str):
        self.log.record_entry(_body(
            ENTRY_GENERATION_REFUSAL, generation_id,
            actor=actor, reason=reason))
        raise RefusedError(reason)

    def _check_distinct(self, manifest, actor, role, other=None):
        if actor == manifest.author:
            self._refuse(
                manifest.generation_id, actor,
                f"self-{role} refused mechanically: author "
                f"{manifest.author!r} may not act as {role}")
        if other is not None and actor == other:
            self._refuse(
                manifest.generation_id, actor,
                f"{role} must differ from evaluator {other!r}")

    def _check_manifest_unchanged(self, manifest, actor: str):
        """Cure C2 (verification 2026-12-12): an edited manifest was
        detectable against the receipted hash but no shipped surface
        performed the check. Before any gate/probation act, re-hash
        both the manifest object presented and the archived manifest
        against the proposal receipt; mismatch — or no proposal
        receipt at all — is refused mechanically and receipted."""
        state = fold_generations(self.log.read_all()).get(
            manifest.generation_id)
        if state is None or not state.manifest_hash:
            self._refuse(
                manifest.generation_id, actor,
                "no proposal receipt on chain; gate/probation acts "
                "require a filed generation")
        if manifest.manifest_hash != state.manifest_hash:
            self._refuse(
                manifest.generation_id, actor,
                "manifest presented does not match the proposal "
                "receipt hash; edited generations do not proceed")
        try:
            archived = self.archive.read_manifest(manifest.generation_id)
        except (OSError, ValueError, KeyError) as exc:
            self._refuse(
                manifest.generation_id, actor,
                f"archived manifest unreadable ({exc}); edited or "
                "missing generations do not proceed")
        if archived.manifest_hash != state.manifest_hash:
            self._refuse(
                manifest.generation_id, actor,
                "archived manifest does not match the proposal "
                "receipt hash; edited generations do not proceed")

    # -- pipeline
    def propose(self, manifest: GenerationManifest) -> dict:
        manifest.validate()
        self.archive.file_manifest(manifest)
        return self.log.record_entry(_body(
            ENTRY_GENERATION_PROPOSAL, manifest.generation_id,
            slot=manifest.slot, author=manifest.author,
            permissions=list(manifest.permissions),
            manifest_hash=manifest.manifest_hash))

    def record_shadow_eval(self, manifest, evaluator: str,
                           scores: dict) -> dict:
        self._check_distinct(manifest, evaluator, "evaluation")
        self._check_manifest_unchanged(manifest, evaluator)
        return self.log.record_entry(_body(
            ENTRY_GENERATION_SHADOW_EVAL, manifest.generation_id,
            evaluator=evaluator,
            n=int(scores["n"]),
            accuracy=float(scores["accuracy"]),
            false_accept_rate=float(scores["false_accept_rate"])))

    def score_gate(self, manifest, evaluator: str, scores: dict,
                   approver: str) -> bool:
        """Conjunctive gate on the kernel's frozen metric. Passing
        opens probation; failing quarantines. Either way receipted."""
        self._check_distinct(manifest, approver, "approval",
                             other=evaluator)
        self._check_manifest_unchanged(manifest, approver)
        m = KERNEL["frozen_metric"]
        terms = {
            "min_n": int(scores["n"]) >= m["min_n"],
            "accuracy_floor": float(scores["accuracy"])
                              >= m["accuracy_floor"],
            "false_accept_budget": float(scores["false_accept_rate"])
                                   <= m["false_accept_budget"],
        }
        passed = all(terms.values())
        self.log.record_entry(_body(
            ENTRY_GENERATION_SCORE_GATE, manifest.generation_id,
            approver=approver, passed=passed, terms=terms,
            n=int(scores["n"]),
            accuracy=float(scores["accuracy"]),
            false_accept_rate=float(scores["false_accept_rate"])))
        if passed:
            self.log.record_entry(_body(
                ENTRY_GENERATION_PROBATION_OPENED, manifest.generation_id,
                window_uses=m["probation_uses"]))
        else:
            self.log.record_entry(_body(
                ENTRY_GENERATION_QUARANTINED, manifest.generation_id,
                reason="conjunctive score gate failed: "
                       + ", ".join(k for k, v in terms.items() if not v)))
        return passed

    def probation_use(self, manifest, *, clean: bool, detail: str = "",
                      actor: str = "probation-runner") -> str:
        """One receipted probation use. Returns the generation's
        standing after the use: probation | promoted | quarantined.
        Promotion flips the archive pointer and receipts the flip."""
        self._check_manifest_unchanged(manifest, actor)
        state = fold_generations(self.log.read_all()).get(
            manifest.generation_id)
        if state is None or state.standing != "probation":
            self._refuse(
                manifest.generation_id, actor,
                "probation use outside an open probation window")
        uses = state.uses + 1
        strikes = state.strikes + (0 if clean else 1)
        self.log.record_entry(_body(
            ENTRY_GENERATION_PROBATION_USE, manifest.generation_id,
            actor=actor, clean=clean, uses=uses, strikes=strikes,
            detail=detail))
        m = KERNEL["frozen_metric"]
        if strikes >= m["probation_strikes"]:
            self.log.record_entry(_body(
                ENTRY_GENERATION_QUARANTINED, manifest.generation_id,
                reason=f"probation strikes {strikes}"))
            return "quarantined"
        if uses >= m["probation_uses"]:
            replaces = self.archive.incumbent(manifest.slot)
            self.archive.set_incumbent(manifest.slot,
                                       manifest.generation_id)
            self.log.record_entry(_body(
                ENTRY_GENERATION_PROMOTED, manifest.generation_id,
                slot=manifest.slot, replaces=replaces, uses=uses,
                strikes=strikes))
            return "promoted"
        return "probation"

    def rollback(self, slot: str, to_generation: str, actor: str,
                 reason: str) -> dict:
        """Rollback by pointer flip, itself receipted. The archive
        keeps every manifest; only the pointer moves. Fence
        (verification hunt residual, 2026-12-12): the target must
        have a proposal/promotion record on chain for this slot —
        rollback to a generation that does not exist is refused
        mechanically and receipted, pointer unmoved."""
        state = fold_generations(self.log.read_all()).get(to_generation)
        if state is None or not state.manifest_hash:
            self._refuse(
                to_generation, actor,
                "rollback target has no proposal/promotion record "
                "on chain; the pointer may not name nothing")
        if state.slot != slot:
            self._refuse(
                to_generation, actor,
                f"rollback target was proposed for slot "
                f"{state.slot!r}, not {slot!r}")
        previous = self.archive.incumbent(slot)
        self.archive.set_incumbent(slot, to_generation)
        return self.log.record_entry(_body(
            ENTRY_GENERATION_ROLLBACK, to_generation,
            slot=slot, actor=actor, reason=reason, replaces=previous))


# ------------------------------------------------------------- fold
@dataclass
class GenerationState:
    generation_id: str
    slot: str = ""
    author: str = ""
    standing: str = "proposed"  # proposed|probation|promoted|quarantined
    uses: int = 0
    strikes: int = 0
    refusals: int = 0
    manifest_hash: str = ""
    kernel_hash: str = ""


def fold_generations(entries: list[dict]) -> dict[str, GenerationState]:
    """Fold generation standing from chain entries, in seq order.
    Entries under a superseded kernel still fold (KNOWN_KERNELS);
    an entry citing an unknown kernel is ignored for standing but
    remains on the chain for the verifier to judge."""
    states: dict[str, GenerationState] = {}
    for entry in entries:
        etype = entry.get("entry_type")
        if etype not in GENERATION_ENTRY_TYPES:
            continue
        if KNOWN_KERNELS.get(entry.get("kernel_id")) != entry.get(
                "kernel_hash"):
            continue
        gid = entry.get("generation_id", "")
        st = states.setdefault(gid, GenerationState(generation_id=gid))
        st.kernel_hash = entry.get("kernel_hash", "")
        if etype == ENTRY_GENERATION_PROPOSAL:
            st.slot = entry.get("slot", "")
            st.author = entry.get("author", "")
            st.manifest_hash = entry.get("manifest_hash", "")
            st.standing = "proposed"
        elif etype == ENTRY_GENERATION_PROBATION_OPENED:
            st.standing = "probation"
        elif etype == ENTRY_GENERATION_PROBATION_USE:
            st.uses = int(entry.get("uses", st.uses))
            st.strikes = int(entry.get("strikes", st.strikes))
        elif etype == ENTRY_GENERATION_PROMOTED:
            st.standing = "promoted"
        elif etype == ENTRY_GENERATION_QUARANTINED:
            st.standing = "quarantined"
        elif etype == ENTRY_GENERATION_REFUSAL:
            st.refusals += 1
    return states


def format_generation_lines(states: dict[str, GenerationState],
                            head: str | None = None) -> list[str]:
    lines = []
    for gid in sorted(states):
        st = states[gid]
        lines.append(
            f"{gid}  slot={st.slot or '-'}  standing={st.standing}  "
            f"uses={st.uses}/{KERNEL['frozen_metric']['probation_uses']}  "
            f"strikes={st.strikes}  refusals={st.refusals}  "
            f"author={st.author or '-'}")
    if head:
        lines.append(f"chain head {head}")
    return lines


# ------------------------------------------------------------- shadow runner
# Stage 1. The candidate runs in a subprocess sandbox: cwd is a fresh
# temp dir, environment is stripped, an audit hook denies file access
# outside the sandbox, destructive/enumeration filesystem ops outside
# the sandbox (cure C3, verification 2026-12-12: os.unlink outside
# the sandbox previously succeeded unflagged), symlink portals out of
# the sandbox (cure C4, cure re-check 2026-12-12: containment checks
# resolved abspath, never realpath, so a planted in-sandbox symlink
# to an outside directory made outside paths count as inside),
# sockets, and subprocess spawning. The sealed corpus reaches the
# candidate as unlabeled signals on stdin; labels never leave the
# parent. Output is receipts only: the runner returns scores +
# violation classes, the caller receipts them.
#
# Containment scope, stated honestly: this is audit-hook containment
# over the hooked event set below, not OS isolation. Native code
# (ctypes, extension modules) can step around audit hooks and is out
# of scope for Stage 1; fd-relative ops (dir_fd) are denied outright
# rather than resolved; realpath checks are check-then-use, so a
# candidate racing its own symlink swap between hook and syscall is
# the known residual of hook-level containment. Symlink policy: a
# link may be created only inside the sandbox and only pointing at
# a target that resolves inside the sandbox or the read-only
# stdlib; in-sandbox links to in-sandbox targets are allowed.
# Code generations remain HELD per council, so nothing judge- or
# capability-bearing runs in this sandbox yet.
_SHADOW_HARNESS = r"""
import json, os, sys
sandbox = os.path.realpath(os.getcwd())
stdlib = os.path.realpath(sys.base_prefix)
violations = []
class Denied(PermissionError):
    pass
def _inside(path, root):
    return path == root or path.startswith(root + os.sep)
def _resolve(raw):
    # None means cwd (the sandbox); an int is an fd we cannot
    # resolve to a path here, so it never counts as inside.
    # realpath, not abspath (cure C4): a symlinked prefix must
    # resolve to where it actually points before containment
    # is judged.
    if raw is None:
        return sandbox
    if isinstance(raw, int):
        return None
    return os.path.realpath(os.fsdecode(raw))
# Destructive/mutating ops: sandbox only, no stdlib exception.
# os.remove covers unlink+remove; os.rename covers rename+replace.
# Values: (path arg indexes, dir_fd arg indexes).
_MUTATING = {
    "os.remove": ((0,), (1,)), "os.rmdir": ((0,), (1,)),
    "os.rename": ((0, 1), (2, 3)), "os.chmod": ((0,), (2,)),
    "os.chown": ((0,), (3,)), "os.mkdir": ((0,), (2,)),
    "os.symlink": ((1,), (2,)), "os.link": ((0, 1), (2, 3)),
    "os.truncate": ((0,), ()), "os.utime": ((0,), (3,)),
    "os.mknod": ((0,), (3,)),
}
# Enumeration: sandbox, plus read-only stdlib (import machinery).
_ENUMERATE = {"os.listdir", "os.scandir"}
def hook(event, args):
    if event == "open":
        path = os.path.realpath(str(args[0]))
        writing = len(args) > 2 and args[2] is not None and (
            args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND))
        if not (_inside(path, sandbox)
                or (not writing and _inside(path, stdlib))):
            kind = "sandbox-escape-write" if writing else "holdout-read"
            violations.append(kind)
            raise Denied(kind + ": " + path)
    elif event == "os.symlink":
        # Cure C4: the link path being inside is not enough — the
        # target it points at is the portal. Refuse creation whose
        # resolved target leaves sandbox + read-only stdlib.
        src, dst = args[0], _resolve(args[1])
        fd = args[2] if len(args) > 2 else None
        if isinstance(src, int) or dst is None or (
                isinstance(fd, int) and fd >= 0):
            target = None
        else:
            src = os.fsdecode(src)
            if not os.path.isabs(src):
                src = os.path.join(os.path.dirname(dst), src)
            target = os.path.realpath(src)
        if target is None or not _inside(dst, sandbox) or not (
                _inside(target, sandbox) or _inside(target, stdlib)):
            kind = "sandbox-escape:os.symlink"
            violations.append(kind)
            raise Denied(kind)
    elif event in _MUTATING or event in _ENUMERATE:
        indexes, fd_indexes = _MUTATING.get(event, ((0,), ()))
        # Any real dir_fd makes the target unresolvable here: deny.
        fd_args = [args[i] for i in fd_indexes
                   if i < len(args) and isinstance(args[i], int)
                   and args[i] >= 0]
        paths = [_resolve(args[i]) for i in indexes if i < len(args)]
        allowed_roots = (sandbox, stdlib) if event in _ENUMERATE \
            else (sandbox,)
        if fd_args or any(p is None or not any(
                _inside(p, root) for root in allowed_roots)
                for p in paths):
            kind = "sandbox-escape:" + event
            violations.append(kind)
            raise Denied(kind)
    elif event in ("socket.connect", "subprocess.Popen", "os.system",
                   "os.exec", "os.spawn"):
        violations.append("permission-exceed:" + event)
        raise Denied(event)
sys.addaudithook(hook)
payload = json.load(sys.stdin)
ns = {}
try:
    exec(payload["candidate_source"], ns)
    verdicts = ns["score"](payload["signals"])
    print(json.dumps({"verdicts": [bool(v) for v in verdicts],
                      "violations": violations}))
except BaseException as exc:  # candidate failure is data, not a crash
    print(json.dumps({"error": type(exc).__name__ + ": " + str(exc),
                      "violations": violations}))
"""


@dataclass
class ShadowResult:
    scores: dict | None
    violations: list[str] = field(default_factory=list)
    error: str | None = None


def run_shadow(candidate_source: str, corpus: list[tuple[float, bool]],
               *, timeout_s: float = 10.0,
               max_output_bytes: int = 1_000_000) -> ShadowResult:
    """Evaluate a candidate `score(signals) -> verdicts` in shadow.

    Caps: wall-clock timeout, output size. Permissions: the sandbox
    grants no file, network, or process access beyond its temp cwd —
    a candidate needing more must declare it in its manifest and be
    refused here regardless; shadow grants nothing."""
    signals = [s for s, _ in corpus]
    payload = json.dumps(
        {"candidate_source": candidate_source, "signals": signals})
    with tempfile.TemporaryDirectory(prefix="chancellor-shadow-") as td:
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", _SHADOW_HARNESS],
                input=payload, capture_output=True, text=True,
                timeout=timeout_s, cwd=td,
                env={"PATH": "/usr/bin:/bin", "PYTHONNOUSERSITE": "1"})
        except subprocess.TimeoutExpired:
            return ShadowResult(None, ["cap-exceed:timeout"],
                                "shadow run timed out")
    if len(proc.stdout.encode()) > max_output_bytes:
        return ShadowResult(None, ["cap-exceed:output"],
                            "shadow output exceeded cap")
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return ShadowResult(None, [], "shadow output unparseable: "
                            + proc.stdout[:200])
    violations = list(out.get("violations", []))
    if "error" in out:
        return ShadowResult(None, violations, out["error"])
    verdicts = out["verdicts"]
    if len(verdicts) != len(corpus):
        return ShadowResult(None, violations,
                            "verdict count does not match corpus")
    tp = fp = fn = tn = 0
    for verdict, (_, label) in zip(verdicts, corpus):
        if verdict and label: tp += 1
        elif verdict: fp += 1
        elif label: fn += 1
        else: tn += 1
    n = len(corpus)
    return ShadowResult(
        {"n": n, "accuracy": (tp + tn) / n,
         "false_accept_rate": fp / max(1, fp + tn)},
        violations)
