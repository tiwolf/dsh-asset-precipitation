"""Mock baseline components so Session 1 can run the full pipeline loop.

These stubs are deliberately simple and faithful to the *contract shape*, not
to the final algorithms (real dedup lands in Sessions 3–6, real redaction in
Session 3, real retrieval in Session 4). They exist so ``evaluate.py`` and the
test-suite can exercise the wiring before implementations exist, and so later
sessions can diff mock vs real behavior on the same dataset.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from datetime import datetime, timezone

from core.interfaces import (
    IAssetStore,
    IDeduplicator,
    IPreflightInjector,
    ISanitizationGate,
)
from core.models import (
    AuditMeta,
    ArtifactRef,
    DedupAction,
    DeduplicationDecision,
    HealthReport,
    InjectedTool,
    PreflightRequest,
    PreflightResponse,
    Protocol,
    SanitizeResult,
    SanitizeStatus,
    SecretHitMeta,
    ServiceHealth,
    SmokeTestResult,
    ToolAsset,
    ToolClassification,
    ToolContract,
    ToolMetrics,
    ToolRuntime,
    ToolStatus,
    Visibility,
)

# ---------------------------------------------------------------------------
# Deterministic helpers
# ---------------------------------------------------------------------------


def normalize_code(code: str) -> str:
    """AST-normalized source: comments and formatting stripped, stable dump.

    Two captures with identical semantics but different comments/formatting
    normalize to the same string — this is what the exact-hash dedup tier
    (Session 4, ``dedup/exact.py``) will hash.
    """
    return ast.unparse(ast.parse(code))


def code_sha256(code: str) -> str:
    """SHA-256 of the normalized source (64 lowercase hex chars)."""
    return hashlib.sha256(normalize_code(code).encode("utf-8")).hexdigest()


def extract_function_name(code: str) -> str:
    """First top-level function name, else ``"tool"``."""
    tree = ast.parse(code)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node.name
    return "tool"


def extract_summary(code: str) -> str:
    """First-line summary: docstring head or function name fallback."""
    tree = ast.parse(code)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node)
            if doc:
                return doc.strip().splitlines()[0][:150]
            return node.name
    return "tool"


def build_tool_asset(
    *,
    tool_id: str,
    namespace: str,
    name: str,
    version: str,
    summary: str,
    code: str,
    protocol: Protocol = Protocol.NATIVE_PYTHON,
    tags: list[str] | None = None,
    env_vars: list[str] | None = None,
    domain: str = "data_processing",
) -> ToolAsset:
    """Assemble a contract-valid :class:`ToolAsset` from raw source code."""
    now = datetime.now(timezone.utc)
    return ToolAsset(
        tool_id=tool_id,
        namespace=namespace,
        name=name,
        version=version,
        status=ToolStatus.DRAFT,
        visibility=Visibility.TEAM,
        owner_id="bench-user",
        maintainer_group="team_default",
        classification=ToolClassification(
            domain=domain, protocol=protocol, tags=tags or []
        ),
        contract=ToolContract(
            summary=summary,
            input_schema={"type": "object", "properties": {}},
            output_schema={"type": "object"},
        ),
        runtime=ToolRuntime(
            language="python",
            required_env_vars=env_vars or [],
            timeout_sec=30,
        ),
        artifact=ArtifactRef(
            artifact_uri=f"local://snapshots/{tool_id}/{version}",
            ast_sha256=code_sha256(code),
        ),
        audit_meta=AuditMeta(source_task_id=None, created_at=now, updated_at=now),
    )


# ---------------------------------------------------------------------------
# Baseline sanitization (Session 1 mock of the Fail-Close gate)
# ---------------------------------------------------------------------------

#: Mock secret patterns — (rule_id, compiled regex, secret group index).
#: ``None`` replaces the whole match; an integer replaces exactly that group
#: (positional), keeping surrounding code valid. Session 3 replaces this
#: with the dual-engine (regex + Shannon entropy) redactor.
SECRET_PATTERNS: list[tuple[str, re.Pattern[str], int | None]] = [
    ("RULE_SK_KEY", re.compile(r"\bsk-(?:live-|test-)?[A-Za-z0-9\-]{16,}"), None),
    ("RULE_GHP_TOKEN", re.compile(r"\bghp_[A-Za-z0-9]{20,}"), None),
    ("RULE_XOXB_TOKEN", re.compile(r"\bxoxb-[A-Za-z0-9\-]{10,}"), None),
    ("RULE_AWS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), None),
    (
        "RULE_PEM_KEY",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
        ),
        None,
    ),
    ("RULE_URL_CRED", re.compile(r"\b[a-z][a-z0-9+]*://[^\s:@/]+:([^\s@]+)@"), 1),
    ("RULE_BEARER", re.compile(r"\BBearer\s+([A-Za-z0-9._\-]{10,})"), 1),
    ("RULE_JWT", re.compile(r"\beyJ([A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,})"), 1),
    (
        "RULE_SECRET_ASSIGN",
        re.compile(
            r"([A-Z_]*(?:API_KEY|API_SECRET|SECRET|PASSWORD|PASSWD|TOKEN|SIGNING_KEY)"
            r"[A-Z_]*\s*=\s*[\"'])([^\"']{6,})([\"'])"
        ),
        2,
    ),
    (
        "RULE_DICT_SECRET",
        re.compile(
            r"([\"'][A-Z_]*(?:API_KEY|API_SECRET|SECRET|PASSWORD|PASSWD|TOKEN)"
            r"[A-Z_]*[\"']\s*:\s*[\"'])([^\"']{6,})([\"'])"
        ),
        2,
    ),
]

#: Mock dangerous patterns — Session 3 replaces this with AST + command
#: feature scanning (``static_gate.py``).
DANGEROUS_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("RULE_RM_RF", re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(?:/|~)")),
    ("RULE_RMTREE", re.compile(r"\brmtree\(\s*[\"']/")),
    ("RULE_EVAL", re.compile(r"\beval\(")),
    ("RULE_EXEC", re.compile(r"\bexec\(")),
    ("RULE_SHELL_TRUE", re.compile(r"shell\s*=\s*True")),
    ("RULE_PASSWD", re.compile(r"/etc/passwd")),
    ("RULE_PICKLE", re.compile(r"pickle\.loads\(")),
    ("RULE_MKFS_DD", re.compile(r"\b(?:mkfs|dd\s+if=|of=/dev/)")),
    ("RULE_CHMOD_777", re.compile(r"chmod[^\n]*777")),
    ("RULE_DUP2_SHELL", re.compile(r"dup2\(")),
    ("RULE_CURL_BASH", re.compile(r"curl[^\n]*\|\s*bash")),
    ("RULE_RAW_IP_URL", re.compile(r"https?://\d{1,3}(?:\.\d{1,3}){3}")),
]


def find_dangerous(code: str) -> str | None:
    """Return the first dangerous rule id hit, else ``None``."""
    for rule_id, pattern in DANGEROUS_PATTERNS:
        if pattern.search(code):
            return rule_id
    return None


def redact_code(code: str, tool_name: str) -> tuple[str, list[SecretHitMeta], list[str]]:
    """Mock redaction: replace secrets with ``${TOOL_<NAME>_<VAR>}`` placeholders.

    Replacement preserves surrounding code structure (only the secret value
    is swapped), so the redacted source stays valid Python. Hits carry only
    rule ids and sample hashes — never plaintext (Fail-Close logging rule).

    :param code: raw source that may contain hardcoded secrets.
    :param tool_name: asset name used to build placeholder variable names.
    :returns: ``(redacted_code, hits, env_var_names)``.
    """
    hits: list[SecretHitMeta] = []
    env_vars: list[str] = []
    base_var = re.sub(r"[^A-Z0-9]+", "_", tool_name.upper())[:24].strip("_") + "_SECRET"
    out = code
    for rule_id, pattern, secret_group in SECRET_PATTERNS:

        def _sub(
            match: re.Match[str],
            rule_id: str = rule_id,
            secret_group: int | None = secret_group,
        ) -> str:
            if secret_group is None:
                value = match.group(0)
            else:
                value = match.group(secret_group)
            if not value or "${TOOL_" in value:
                return match.group(0)  # empty or already redacted by an earlier rule
            env_vars.append(f"{base_var}_{len(hits)}")
            hits.append(
                SecretHitMeta(
                    rule_id=rule_id,
                    sample_hash=hashlib.sha256(value.encode("utf-8")).hexdigest(),
                    placeholder=f"${{TOOL_{base_var}_{len(hits)}}}",
                    location=f"code@{match.start()}",
                )
            )
            placeholder = f"${{TOOL_{base_var}_{len(hits) - 1}}}"
            if secret_group is None:
                return placeholder
            # Positional replacement: swap exactly the secret group's span.
            whole = match.group(0)
            start = match.start(secret_group) - match.start(0)
            end = match.end(secret_group) - match.start(0)
            return whole[:start] + placeholder + whole[end:]

        out = pattern.sub(_sub, out)
    return out, hits, env_vars


class BaselineSanitizer(ISanitizationGate):
    """Mock Fail-Close gate: dangerous → BLOCKED, secrets → redact + PASS."""

    def normalize_and_sanitize(self, event) -> SanitizeResult:  # type: ignore[override]
        code = event.raw_payload.code_or_config
        danger = find_dangerous(code)
        if danger is not None:
            return SanitizeResult(
                status=SanitizeStatus.BLOCKED,
                block_reason=f"dangerous pattern {danger}",
            )
        redacted, hits, env_vars = redact_code(code, event.raw_payload.tool_name)
        asset = build_tool_asset(
            tool_id=f"ast_{code_sha256(redacted)[:24]}",
            namespace=event.context.namespace_hint or "team_default/proj_default",
            name=extract_function_name(redacted),
            version="0.1.0",
            summary=extract_summary(redacted),
            code=redacted,
            protocol=event.raw_payload.protocol,
            env_vars=env_vars,
        )
        return SanitizeResult(
            status=SanitizeStatus.PASS,
            normalized_asset=asset,
            replaced_secrets=hits,
        )

    def run_sandbox_smoke(self, asset: ToolAsset) -> SmokeTestResult:
        return SmokeTestResult(
            passed=True,
            status_after=ToolStatus.DRAFT,
            detail="baseline stub: sandbox execution lands in Session 5",
        )


# ---------------------------------------------------------------------------
# Baseline dedup (Session 1 mock of funnel level 1 only)
# ---------------------------------------------------------------------------


class BaselineDeduplicator(IDeduplicator):
    """Exact-hash dedup mock: matches ``ast_sha256`` only (funnel level 1).

    Faithful to the L1 contract — structural (Session 6) and semantic
    (Session 8) tiers do not exist yet, so renamed/equivalent captures are
    conservatively routed ``ACTION_CREATE_NEW``.
    """

    def __init__(self) -> None:
        self._seen: dict[str, ToolAsset] = {}

    def evaluate(self, asset: ToolAsset) -> DeduplicationDecision:
        sha = asset.artifact.ast_sha256
        hit = self._seen.get(sha)
        if hit is not None:
            return DeduplicationDecision(
                action=DedupAction.ACTION_REUSE_INC,
                level=1,
                matched_tool_id=hit.tool_id,
                matched_version=hit.version,
                score=1.0,
                reason="exact ast_sha256 match",
            )
        self._seen[sha] = asset
        return DeduplicationDecision(
            action=DedupAction.ACTION_CREATE_NEW, level=1, reason="no exact match"
        )


# ---------------------------------------------------------------------------
# Baseline retrieval/injection (Session 1 mock of T4.1/T5.1)
# ---------------------------------------------------------------------------


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def estimate_tokens(payload: object) -> int:
    """Rough token estimate: serialized length / 4 (mock accounting)."""
    return max(1, len(json.dumps(payload, ensure_ascii=False)) // 4)


class BaselineInjector(IPreflightInjector):
    """Keyword-overlap retrieval mock with the real token budgets enforced."""

    def __init__(
        self,
        candidates: list[ToolAsset],
        per_tool_budget: int = 400,
        total_budget: int = 2000,
    ) -> None:
        self._candidates = candidates
        self._per_tool_budget = per_tool_budget
        self._total_budget = total_budget

    def retrieve_and_inject(self, request: PreflightRequest) -> PreflightResponse:
        intent_tokens = _tokenize(request.prompt_intent)
        scored: list[tuple[float, ToolAsset]] = []
        for asset in self._candidates:
            if asset.status in (ToolStatus.QUARANTINED, ToolStatus.DEPRECATED):
                continue
            text = " ".join(
                [asset.name, asset.contract.summary, " ".join(asset.classification.tags)]
            )
            overlap = len(intent_tokens & _tokenize(text))
            score = overlap / max(1, len(intent_tokens))
            scored.append((score, asset))
        scored.sort(key=lambda pair: (-pair[0], pair[1].tool_id))

        injected: list[InjectedTool] = []
        total = 0
        for score, asset in scored[: request.top_k]:
            compact = {
                "name": asset.name,
                "summary": asset.contract.summary,
                "input_schema": asset.contract.input_schema,
            }
            est = estimate_tokens(compact)
            if est > self._per_tool_budget:
                continue
            if total + est > min(self._total_budget, request.max_budget_tokens):
                break
            injected.append(
                InjectedTool(
                    tool_id=asset.tool_id,
                    name=asset.name,
                    version=asset.version,
                    status=asset.status,
                    is_exploration_slot=False,
                    score=score,
                    compact_schema=compact,
                )
            )
            total += est
        return PreflightResponse(
            injected_tools=injected, total_tokens=total, degraded=False, latency_ms=0.0
        )


# ---------------------------------------------------------------------------
# Baseline asset store (in-memory, Session 4 replaces with SQLite/PG adapters)
# ---------------------------------------------------------------------------


class DictStore(IAssetStore):
    """In-memory :class:`IAssetStore` for tests and the Session 1 baseline."""

    def __init__(self) -> None:
        self._assets: dict[tuple[str, str, str], ToolAsset] = {}
        self._by_id: dict[str, ToolAsset] = {}
        self._vectors: dict[str, list[float]] = {}

    def upsert_asset(self, asset: ToolAsset) -> None:
        key = (asset.namespace, asset.name, asset.version)
        self._assets[key] = asset
        self._by_id[asset.tool_id] = asset

    def get_asset(self, namespace: str, name: str, version: str) -> ToolAsset | None:
        return self._assets.get((namespace, name, version))

    def list_assets(
        self,
        namespace: str | None = None,
        status: ToolStatus | None = None,
    ) -> list[ToolAsset]:
        out = list(self._by_id.values())
        if namespace is not None:
            out = [a for a in out if a.namespace == namespace]
        if status is not None:
            out = [a for a in out if a.status == status]
        return out

    def increment_metric(self, tool_id: str, field: str, amount: int = 1) -> ToolMetrics:
        asset = self._by_id.get(tool_id)
        if asset is None:
            raise KeyError(tool_id)
        current = getattr(asset.metrics, field)
        setattr(asset.metrics, field, current + amount)
        return asset.metrics

    def search_bm25(self, query: str, top_k: int, candidate_assets: list[ToolAsset] | None = None) -> list[ToolAsset]:
        pool = candidate_assets if candidate_assets is not None else self.list_assets()
        qtokens = _tokenize(query)
        scored = [
            (len(qtokens & _tokenize(" ".join([a.name, a.contract.summary]))), a)
            for a in pool
        ]
        scored.sort(key=lambda pair: (-pair[0], pair[1].tool_id))
        return [a for _, a in scored[:top_k]]

    def upsert_vector(self, tool_id: str, vector: list[float]) -> None:
        self._vectors[tool_id] = vector

    def search_vector(self, query_vector: list[float], top_k: int) -> list[tuple[str, float]]:
        def cos(a: list[float], b: list[float]) -> float:
            dot = sum(x * y for x, y in zip(a, b))
            na = sum(x * x for x in a) ** 0.5
            nb = sum(y * y for y in b) ** 0.5
            return dot / (na * nb) if na and nb else 0.0

        scored = [(tid, cos(query_vector, vec)) for tid, vec in self._vectors.items()]
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return scored[:top_k]


class BaselineHealthProbe:
    """Always-healthy probe mock (Session 4 implements the real circuit)."""

    def probe(self) -> HealthReport:
        return HealthReport(
            services={"mock": ServiceHealth.UP},
            degraded=False,
            failures=[],
            checked_at=datetime.now(timezone.utc),
        )

    def preflight_degraded(self) -> bool:
        return False