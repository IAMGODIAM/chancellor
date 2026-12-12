"""Instrument checks — and the fail-closed rule.

Before an output is accepted, it passes a panel of instrument checks
(schema shape, non-empty, cost ceiling, banned terms). The defining rule
of Chancellor: **a check that errors is a check that FAILED.** A broken gauge
is a stop signal, never a pass. There is no configuration flag to change
this.

Two composition-level rules complete the posture (W1):
  * An EMPTY panel certifies nothing. A panel with zero checks reports
    failure, never a green light assembled from no evidence.
  * A check that does not answer within its time bound has not passed:
    absence of a verdict within the bound is a DENY. A hung check is
    fail-closed, not fail-stuck — the panel moves on without it.

Wolfram recompute (Step 1 of the Wolfram|Alpha incorporation):
`check_wolfram_recompute` recomputes an artifact's numeric claims through
an injected oracle transport and reports match/mismatch. Wolfram computes;
it never judges — the check never grades, never changes a score, never
passes a gate on its own. The shipped default transport is unavailable:
the check FAILS when no transport is provided. The live transport
(`wolfram_live_transport`, an explicit opt-in that shells to the
connector helper `wolfram.py llm`) is NEVER wired into `default_panel`.
Claims are extracted deterministically by `extract_numeric_claims` from
lines of the shape `<query> = <value> +/- <tolerance>`; a line that does
not parse strictly is an uncheckable claim and the check FAILS. At most
8 claims per artifact (the Nov 22 council's bound); more is a failure,
never silent truncation. The check carries its own time bound (default
150.0 s, the Wolfram lane's ceiling) and `register_wolfram_check` wires
that same bound into the panel per check, so the panel's 10 s default
never cuts it off; a timeout is a failure. Every failure mode —
transport 501 / timeout / 401-403, unparseable answer, missing input
interpretation — fails closed with a detail naming it. No credential
anywhere: the helper carries the AppID through the connector's
dynamic-credentials flow; the program never holds it.
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CHECK_TIMEOUT_S = 10.0


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class PanelResult:
    ok: bool
    results: list[CheckResult] = field(default_factory=list)

    @property
    def failures(self) -> list[CheckResult]:
        return [r for r in self.results if not r.ok]

    @property
    def halt_reason(self) -> str | None:
        if self.ok:
            return None
        return "; ".join(f"{r.name}: {r.detail}" for r in self.failures)


Check = Callable[[Any], "CheckResult | bool"]


class InstrumentPanel:
    def __init__(self, timeout_s: float | None = DEFAULT_CHECK_TIMEOUT_S):
        self.checks: dict[str, Check] = {}
        # Per-check verdict bounds. A check registered with its own
        # timeout_s answers under that bound instead of the panel's;
        # absent here, the panel bound applies.
        self._check_timeouts: dict[str, float | None] = {}
        # Per-check verdict bound. None disables the bound (checks run
        # inline); any finite bound turns a hang into a denial.
        self.timeout_s = timeout_s

    def register(
        self, name: str, fn: Check, timeout_s: float | None = None
    ) -> InstrumentPanel:
        """Register a check under a name; returns the panel for chaining.

        `timeout_s` overrides the panel's bound for this check only;
        None (the default) keeps the panel bound. A check that carries
        its own bound — the Wolfram recompute check's 150 s lane
        ceiling — registers it here so the panel's 10 s default never
        cuts it off."""
        self.checks[name] = fn
        if timeout_s is not None:
            self._check_timeouts[name] = timeout_s
        return self

    def __len__(self) -> int:
        return len(self.checks)

    def _run_check(self, name: str, fn: Check, artifact: Any) -> CheckResult:
        """Run one check under its time bound. Any exception, garbage
        return, or timeout is a FAILURE — never an exception out, never
        a pass."""
        bound = self._check_timeouts.get(name, self.timeout_s)
        try:
            if bound is None:
                r = fn(artifact)
            else:
                executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                try:
                    future = executor.submit(fn, artifact)
                    r = future.result(timeout=bound)
                except concurrent.futures.TimeoutError:
                    return CheckResult(
                        name=name,
                        ok=False,
                        detail=(
                            f"check timed out after {bound}s — "
                            "no verdict within bound is a deny (fail-closed)"
                        ),
                    )
                finally:
                    # Never block on a hung check: abandon the thread.
                    executor.shutdown(wait=False)
        except Exception as exc:  # FAIL-CLOSED: instrument error == failure
            return CheckResult(
                name=name,
                ok=False,
                detail=f"instrument error: {type(exc).__name__}: {exc}",
            )
        if isinstance(r, bool):
            return CheckResult(
                name=name, ok=r, detail="" if r else "check returned False"
            )
        if isinstance(r, CheckResult):
            if r.name != name:
                return CheckResult(name=name, ok=r.ok, detail=r.detail)
            return r
        return CheckResult(
            name=name,
            ok=False,
            detail=f"instrument returned garbage: {type(r).__name__} "
            "is not a CheckResult (fail-closed)",
        )

    def run_all(self, artifact: Any) -> PanelResult:
        if not self.checks:
            # FAIL-CLOSED: zero checks is zero evidence, not a pass.
            return PanelResult(
                ok=False,
                results=[
                    CheckResult(
                        name="empty_panel",
                        ok=False,
                        detail="panel has no checks registered — an empty panel "
                        "certifies nothing (fail-closed)",
                    )
                ],
            )
        results = [
            self._run_check(name, fn, artifact) for name, fn in self.checks.items()
        ]
        return PanelResult(ok=all(r.ok for r in results), results=results)


# -- built-in checks ---------------------------------------------------------
# Worker artifacts are dicts: {"text": str, "cost_usd": float, ...}


def check_non_empty(artifact: Any) -> CheckResult:
    """Check: the artifact's text is non-empty after stripping."""
    text = artifact.get("text", "") if isinstance(artifact, dict) else str(artifact)
    ok = bool(str(text).strip())
    return CheckResult("non_empty_output", ok, "" if ok else "output text is empty")


def check_required_keys(*keys: str) -> Check:
    """Build a check that the artifact is a mapping carrying every named key."""

    def _check(artifact: Any) -> CheckResult:
        if not isinstance(artifact, dict):
            return CheckResult("required_keys", False, "artifact is not a mapping")
        missing = [k for k in keys if k not in artifact]
        return CheckResult(
            "required_keys",
            not missing,
            "" if not missing else f"missing keys: {missing}",
        )

    return _check


def check_cost_ceiling(max_usd: float) -> Check:
    """Build a check that the artifact's reported cost stays at or under max_usd."""

    def _check(artifact: Any) -> CheckResult:
        cost = (
            float(artifact.get("cost_usd", 0.0)) if isinstance(artifact, dict) else 0.0
        )
        ok = cost <= max_usd
        return CheckResult(
            "cost_ceiling",
            ok,
            "" if ok else f"cost ${cost:.4f} exceeds ceiling ${max_usd:.2f}",
        )

    return _check


def check_banned_terms(*terms: str) -> Check:
    """Build a check that none of the terms appears in the artifact's
    text, case-insensitive."""
    lowered = [t.lower() for t in terms]

    def _check(artifact: Any) -> CheckResult:
        text = artifact.get("text", "") if isinstance(artifact, dict) else str(artifact)
        hits = [t for t in lowered if t in str(text).lower()]
        return CheckResult(
            "banned_terms",
            not hits,
            "" if not hits else f"banned terms present: {hits}",
        )

    return _check


def default_panel(
    max_cost_usd: float | None = None, banned_terms: tuple[str, ...] = ()
) -> InstrumentPanel:
    """The standard panel: non-empty output, plus a cost ceiling and
    banned terms when configured."""
    panel = InstrumentPanel()
    panel.register("non_empty_output", check_non_empty)
    panel.register("required_keys", check_required_keys("text"))
    if max_cost_usd is not None:
        panel.register("cost_ceiling", check_cost_ceiling(max_cost_usd))
    if banned_terms:
        panel.register("banned_terms", check_banned_terms(*banned_terms))
    return panel


# -- Wolfram recompute -------------------------------------------------------
# Wolfram|Alpha recomputes numeric claims inside an artifact. Wolfram
# computes; it never judges: the check reports match/mismatch only, never
# a grade, never a gate pass on its own. The live transport activates
# with Stage W5; until then the seam is the instrument + stubbed
# transports in tests. The live transport is an explicit opt-in callable
# and is NEVER the default and NEVER wired into `default_panel`.

WOLFRAM_CHECK_NAME = "wolfram_recompute"
MAX_WOLFRAM_CLAIMS = 8
WOLFRAM_CHECK_TIMEOUT_S = 150.0
# Default location of the connector helper. The helper carries the
# AppID through the connector's dynamic-credentials flow; this path is
# only ever used when a caller explicitly builds the live transport.
WOLFRAM_HELPER_PATH = (
    Path.home()
    / "workspace"
    / "custom-connectors"
    / "custom.wolframalpha"
    / "bin"
    / "wolfram.py"
)


class OracleTransportError(RuntimeError):
    """A call to the Wolfram oracle transport failed. Carries the HTTP
    status when one exists; never carries credential material."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class UncheckableClaimError(ValueError):
    """The artifact's stated claims cannot be turned into checkable
    numeric claims (an unparseable line, or no claims at all)."""


@dataclass(frozen=True)
class NumericClaim:
    """One numeric claim, extracted deterministically from an artifact:
    a short single-purpose Wolfram query, the artifact's stated value,
    and the tolerance stated for this claim — preregistered, never
    tuned after seeing a result."""

    query: str
    claim_value: float
    tolerance: float


@dataclass
class OracleAnswer:
    """What the oracle said about one query: the parsed numeric result
    (None when the answer carries no parseable number), Wolfram's stated
    input interpretation (None when absent — a number without knowing
    what Wolfram computed cannot be trusted), and the raw answer text."""

    result: float | None
    interpretation: str | None
    raw: str = ""


OracleTransport = Callable[[str], OracleAnswer]

_CLAIM_LINE_RE = re.compile(
    r"^\s*(.+?)\s*=\s*"
    r"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*\+/-\s*"
    r"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*$"
)
_NUMBER_RE = re.compile(
    r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
)


def _parse_claim_line(line: str) -> NumericClaim:
    match = _CLAIM_LINE_RE.match(line)
    if match is None:
        raise UncheckableClaimError(
            "claim line does not match "
            f"'<query> = <value> +/- <tolerance>': {line!r}"
        )
    query, value, tolerance = match.groups()
    query = query.strip()
    if not query:
        raise UncheckableClaimError(f"claim line has an empty query: {line!r}")
    tolerance_f = float(tolerance)
    if tolerance_f < 0:
        raise UncheckableClaimError(
            f"claim line has a negative tolerance: {line!r}"
        )
    return NumericClaim(
        query=query, claim_value=float(value), tolerance=tolerance_f
    )


def extract_numeric_claims(artifact: Any) -> list[NumericClaim]:
    """Turn an artifact's stated claims into checkable numeric claims.

    Accepted shape (documented, strict, deterministic — no model call):
    the artifact is a mapping carrying a "claims" list of lines, each of
    the form `<query> = <value> +/- <tolerance>`; or, failing that, lines
    in the artifact's "text" prefixed with "CLAIM: " in the same form.
    A line that does not parse strictly raises UncheckableClaimError —
    it is never silently skipped. An artifact stating no claims at all
    raises the same error: there is nothing to recompute."""
    lines: list[str] = []
    if isinstance(artifact, dict) and "claims" in artifact:
        raw = artifact["claims"]
        if not isinstance(raw, list) or not all(
            isinstance(item, str) for item in raw
        ):
            raise UncheckableClaimError(
                "artifact 'claims' must be a list of claim lines"
            )
        lines = list(raw)
    elif isinstance(artifact, dict) and isinstance(artifact.get("text"), str):
        lines = [
            line.split("CLAIM:", 1)[1].strip()
            for line in artifact["text"].splitlines()
            if line.strip().startswith("CLAIM:")
        ]
    if not lines:
        raise UncheckableClaimError(
            "artifact states no numeric claims to recompute"
        )
    return [_parse_claim_line(line) for line in lines]


def _call_oracle(
    transport: OracleTransport, query: str, timeout_s: float
) -> OracleAnswer:
    """One oracle call under its own bound. A transport that does not
    answer within the remaining budget is a timeout, never a pass."""
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(transport, query)
        return future.result(timeout=timeout_s)
    except concurrent.futures.TimeoutError as exc:
        raise OracleTransportError(
            f"oracle query timed out after {timeout_s:.1f}s: {query!r}"
        ) from exc
    finally:
        executor.shutdown(wait=False)


def check_wolfram_recompute(
    transport: OracleTransport | None = None,
    timeout_s: float = WOLFRAM_CHECK_TIMEOUT_S,
) -> Check:
    """Build the Wolfram recompute check.

    `transport` is the injected oracle seam: a callable taking a short
    single-purpose query and returning an OracleAnswer (or raising
    OracleTransportError). No transport is provided by default — the
    shipped default is unavailable, and the check FAILS when none is
    given. `timeout_s` is the check's own total bound for all claims
    (default 150.0 s, the Wolfram lane's ceiling); the panel's 10 s
    default must not apply — register with `register_wolfram_check`,
    which wires this same bound into the panel per check.

    Failure modes, all fail-closed: no transport, uncheckable claim,
    more than 8 claims, transport error (501 / timeout / 401-403),
    unparseable answer, missing input interpretation, mismatch beyond
    the claim's stated tolerance. A match returns ok=True with a detail
    citing the query, Wolfram's interpretation, and both values.
    """

    def _check(artifact: Any) -> CheckResult:
        if transport is None:
            return CheckResult(
                WOLFRAM_CHECK_NAME,
                False,
                "no oracle transport configured — the Wolfram check "
                "ships unavailable and fails closed without one",
            )
        try:
            claims = extract_numeric_claims(artifact)
        except UncheckableClaimError as exc:
            return CheckResult(
                WOLFRAM_CHECK_NAME, False, f"uncheckable claim: {exc}"
            )
        if len(claims) > MAX_WOLFRAM_CLAIMS:
            return CheckResult(
                WOLFRAM_CHECK_NAME,
                False,
                f"{len(claims)} claims exceed the {MAX_WOLFRAM_CLAIMS}-claim "
                "cap per artifact — the check fails, never silently "
                "truncates",
            )
        deadline = time.monotonic() + timeout_s
        verified: list[str] = []
        for claim in claims:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return CheckResult(
                    WOLFRAM_CHECK_NAME,
                    False,
                    f"oracle check timed out after {timeout_s:.1f}s "
                    f"({len(verified)}/{len(claims)} claims verified) — "
                    "a timeout is a failure, never a pass",
                )
            try:
                answer = _call_oracle(transport, claim.query, remaining)
            except OracleTransportError as exc:
                return CheckResult(
                    WOLFRAM_CHECK_NAME,
                    False,
                    "oracle transport failed for query "
                    f"{claim.query!r}: {exc}",
                )
            except Exception as exc:  # FAIL-CLOSED: any transport error
                return CheckResult(
                    WOLFRAM_CHECK_NAME,
                    False,
                    "oracle transport error for query "
                    f"{claim.query!r}: {type(exc).__name__}: {exc}",
                )
            if not answer.interpretation:
                return CheckResult(
                    WOLFRAM_CHECK_NAME,
                    False,
                    "oracle answer for query "
                    f"{claim.query!r} carries no input interpretation — "
                    "a number without knowing what Wolfram computed "
                    "cannot be trusted",
                )
            if answer.result is None:
                return CheckResult(
                    WOLFRAM_CHECK_NAME,
                    False,
                    "oracle answer for query "
                    f"{claim.query!r} is unparseable (no numeric "
                    f"result): {answer.raw[:200]!r}",
                )
            delta = abs(answer.result - claim.claim_value)
            if delta > claim.tolerance:
                return CheckResult(
                    WOLFRAM_CHECK_NAME,
                    False,
                    f"mismatch for query {claim.query!r} "
                    f"(interpretation: {answer.interpretation}): artifact "
                    f"claims {claim.claim_value}, oracle recomputed "
                    f"{answer.result}, delta {delta} exceeds tolerance "
                    f"{claim.tolerance}",
                )
            verified.append(
                f"{claim.query!r} (interpretation: {answer.interpretation}): "
                f"artifact {claim.claim_value}, oracle {answer.result}, "
                f"within tolerance {claim.tolerance}"
            )
        return CheckResult(
            WOLFRAM_CHECK_NAME,
            True,
            f"{len(verified)}/{len(claims)} claims recomputed and "
            f"matched: {'; '.join(verified)}",
        )

    return _check


def register_wolfram_check(
    panel: InstrumentPanel,
    transport: OracleTransport | None = None,
    timeout_s: float = WOLFRAM_CHECK_TIMEOUT_S,
) -> InstrumentPanel:
    """Register the Wolfram recompute check on a panel — opt-in only.
    The check is registered ONLY when this is called with a transport;
    `default_panel` never calls it, and the panel's 10 s default bound
    does not apply: the check's own bound (default 150.0 s) is wired
    per check."""
    panel.register(
        WOLFRAM_CHECK_NAME,
        check_wolfram_recompute(transport, timeout_s=timeout_s),
        timeout_s=timeout_s,
    )
    return panel


def _section_text(body: str, header: str) -> str | None:
    """Text of one `Header:` section of a Wolfram LLM API answer. The
    header may carry its content on the same line or on the lines
    below, up to the next blank line or the next section header.
    Returns None when the section is absent or empty."""
    lines = body.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.lower().startswith(header.lower()):
            continue
        rest = stripped[len(header):].lstrip(":").strip()
        collected = [rest] if rest else []
        for following in lines[i + 1:]:
            text = following.strip()
            if not text:
                break
            if text.endswith(":") and len(text) < 80:
                break
            collected.append(text)
        joined = " ".join(collected).strip()
        return joined or None
    return None


def _leading_number(text: str) -> float | None:
    """The number leading a result section, if it leads with one.
    A result that does not start with a number (a symbolic answer, a
    sentence) is not a numeric recomputation — None, fail closed."""
    stripped = text.strip().lstrip("≈~=").strip()
    match = _NUMBER_RE.match(stripped)
    if match is None:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def parse_llm_answer(body: str) -> OracleAnswer:
    """Parse one Wolfram LLM API answer body into an OracleAnswer.

    The result is read from the "Decimal approximation" section when
    present, else the "Result" section; the interpretation from the
    "Input interpretation" section. A missing section is not patched
    over: result None means unparseable, interpretation None means
    missing — both fail the check downstream."""
    interpretation = _section_text(body, "Input interpretation")
    if interpretation is None:
        # The live LLM API lane heads the section "Input:" (measured
        # 2026-12-12, Stage 2 wiring); accept it as the same citation.
        interpretation = _section_text(body, "Input")
    result_text = (
        _section_text(body, "Decimal approximation")
        or _section_text(body, "Decimal form")  # live lane heading,
        # measured 2026-12-12 Stage 2 wiring (100/8 answer)
        or _section_text(body, "Result")
    )
    result = _leading_number(result_text) if result_text else None
    return OracleAnswer(result=result, interpretation=interpretation, raw=body)


def wolfram_live_transport(
    helper_path: str | Path | None = None,
    timeout_s: float = WOLFRAM_CHECK_TIMEOUT_S,
) -> OracleTransport:
    """Build the live Wolfram transport — explicit opt-in ONLY.

    Shells to the connector helper (`wolfram.py llm "<query>"`); the
    helper carries the AppID through the connector's dynamic-credentials
    flow, so no credential ever appears here — not in code, not in
    argv, not in logs. This callable is NEVER the default transport
    and is NEVER wired into `default_panel`; the live in-program path
    activates with Stage W5.
    """
    helper = Path(helper_path) if helper_path is not None else WOLFRAM_HELPER_PATH

    def transport(query: str) -> OracleAnswer:
        try:
            proc = subprocess.run(
                [sys.executable, str(helper), "llm", query],
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            raise OracleTransportError(
                f"Wolfram helper timed out after {timeout_s:.1f}s for "
                f"query {query!r}"
            ) from exc
        except OSError as exc:
            raise OracleTransportError(
                f"Wolfram helper could not be run ({helper}): {exc}"
            ) from exc
        if proc.returncode != 0:
            raise OracleTransportError(
                f"Wolfram helper exited {proc.returncode} for query "
                f"{query!r}: {proc.stderr.strip()[:200]}"
            )
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise OracleTransportError(
                "Wolfram helper returned unparseable output for query "
                f"{query!r}"
            ) from exc
        if not isinstance(payload, dict):
            raise OracleTransportError(
                "Wolfram helper returned unparseable output for query "
                f"{query!r}"
            )
        status = payload.get("status")
        body = payload.get("body", "")
        if status == 501:
            raise OracleTransportError(
                "Wolfram returned HTTP 501 for query "
                f"{query!r} — compound multi-clause queries are not "
                "answerable; use short single-purpose queries",
                status=501,
            )
        if status != 200:
            raise OracleTransportError(
                f"Wolfram returned HTTP {status} for query {query!r}",
                status=status if isinstance(status, int) else None,
            )
        if not isinstance(body, str):
            raise OracleTransportError(
                "Wolfram helper returned a non-text body for query "
                f"{query!r}"
            )
        return parse_llm_answer(body)

    return transport
