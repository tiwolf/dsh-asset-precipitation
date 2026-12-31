"""Session 8 governance tests: semantic judge (T3.3), breaker (T6.3), lifecycle (T6.4).

Covers the three mandated scenarios:
① LLM judge timeout auto-degrades to ``ACTION_CREATE_NEW``;
② consecutive caller-input errors never trip the breaker vs. three distinct
   tasks with tool-defect errors auto-quarantining the version;
③ Major upgrades fold the old version and 90-day idle assets auto-deprecate.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

from benchmarks.baseline_stubs import DictStore, build_tool_asset
from core.errors import ErrorCodeRegistryError
from core.interfaces import ILlmJudge
from core.models import (
    AuditMeta,
    DedupAction,
    JudgeVerdict,
    ReviewEventType,
    SmokeTestResult,
    ToolAsset,
    ToolContract,
    ToolMetrics,
    ToolStatus,
)
from dedup.exact import ExactDeduplicator
from dedup.router import FunnelRouter
from dedup.semantic import (
    BoundedLlmJudge,
    DailyTokenBudget,
    SemanticDedupConfig,
    SemanticDeduplicator,
    _cosine,
)
from governance.circuit_breaker import ToolCircuitBreaker
from governance.lifecycle import (
    BumpType,
    LifecyclePatrol,
    SemverUpgradePlanner,
    bump_version,
    diff_contracts,
    parse_semver,
    plan_upgrade,
)

NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
VOCAB = ("alpha", "beta", "gamma", "delta")


# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------


class StubEmbedder:
    """Word-presence vectors over a fixed vocab (deterministic, no I/O)."""

    model_name = "stub-bow"

    def __init__(self) -> None:
        self.calls = 0
        self.fail = False

    def embed(self, text: str) -> list[float]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("embedder down")
        words = set(text.lower().split())
        return [float(word in words) for word in VOCAB]


class StubJudge(ILlmJudge):
    """Configurable judge: result, verdict object, delay, or exception."""

    def __init__(
        self,
        result: object = True,
        delay: float = 0.0,
        raises: Exception | None = None,
    ) -> None:
        self.result = result
        self.delay = delay
        self.raises = raises
        self.calls = 0

    def judge_equivalence(self, candidate: ToolAsset, existing: ToolAsset) -> object:
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.raises is not None:
            raise self.raises
        return self.result


class RecordingNotifier:
    """Collects review events for assertions."""

    def __init__(self) -> None:
        self.events: list = []

    def notify(self, event) -> None:
        self.events.append(event)


def make_asset(
    tool_id: str,
    *,
    name: str = "tool",
    version: str = "1.0.0",
    summary: str = "alpha beta work",
    code: str = "def f():\n    return 1\n",
    status: ToolStatus = ToolStatus.DRAFT,
    contract: ToolContract | None = None,
) -> ToolAsset:
    """Build a valid asset, optionally overriding status/contract."""
    asset = build_tool_asset(
        tool_id=tool_id,
        namespace="team_t",
        name=name,
        version=version,
        summary=summary,
        code=code,
    )
    update: dict = {}
    if status is not ToolStatus.DRAFT:
        update["status"] = status
    if contract is not None:
        update["contract"] = contract
    return asset.model_copy(update=update) if update else asset


def make_contract(
    inp_props: dict | None = None,
    inp_req: list[str] | None = None,
    out_props: dict | None = None,
    summary: str = "s",
) -> ToolContract:
    """Build a contract with explicit input/output property maps."""
    inp: dict = {"type": "object", "properties": inp_props or {}}
    if inp_req is not None:
        inp["required"] = inp_req
    out: dict = {"type": "object", "properties": out_props or {}}
    return ToolContract(summary=summary, input_schema=inp, output_schema=out)


STR = {"type": "string"}
INT = {"type": "integer"}


# ---------------------------------------------------------------------------
# T3.3 semantic dedup + bounded LLM judge
# ---------------------------------------------------------------------------


def test_cosine_helper() -> None:
    assert _cosine([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert _cosine([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert _cosine([0.0, 0.0], [1.0, 0.0]) == 0.0


def test_below_threshold_routes_create_new_without_judge() -> None:
    judge = StubJudge(result=True)
    sem = SemanticDeduplicator(judge=judge, embedder=StubEmbedder())
    sem.register(make_asset("ast_a", summary="alpha beta work"))
    decision = sem.evaluate(make_asset("ast_b", summary="gamma delta work"))
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert decision.level == 3
    assert judge.calls == 0


def test_above_threshold_judge_approves_merge() -> None:
    judge = StubJudge(result=True)
    sem = SemanticDeduplicator(judge=judge, embedder=StubEmbedder())
    sem.register(make_asset("ast_a", summary="alpha beta work"))
    decision = sem.evaluate(make_asset("ast_b", summary="alpha beta work"))
    assert decision.action is DedupAction.ACTION_CANDIDATE_MERGE
    assert decision.level == 3
    assert decision.matched_tool_id == "ast_a"
    assert decision.score == pytest.approx(1.0)
    assert judge.calls == 1


def test_judge_declines_routes_create_new_and_registers() -> None:
    judge = StubJudge(result=False)
    sem = SemanticDeduplicator(judge=judge, embedder=StubEmbedder())
    sem.register(make_asset("ast_a", summary="alpha beta work"))
    decision = sem.evaluate(make_asset("ast_b", summary="alpha beta work"))
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert "declined" in (decision.reason or "")
    assert sem.registered == 2


def test_judge_timeout_auto_degrades() -> None:
    """Scenario ①: a stuck judge must degrade, never block or merge."""
    judge = StubJudge(result=True, delay=0.3)
    config = SemanticDedupConfig(judge_timeout_sec=0.05)
    sem = SemanticDeduplicator(judge=judge, embedder=StubEmbedder(), config=config)
    sem.register(make_asset("ast_a", summary="alpha beta work"))
    started = time.perf_counter()
    decision = sem.evaluate(make_asset("ast_b", summary="alpha beta work"))
    elapsed = time.perf_counter() - started
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert "timed out" in (decision.reason or "")
    assert sem._bounded.timeouts == 1
    assert elapsed < 0.25  # the hard timeout, not the judge's sleep, bounded us


def test_judge_unavailable_degrades() -> None:
    judge = StubJudge(raises=RuntimeError("endpoint 503"))
    sem = SemanticDeduplicator(judge=judge, embedder=StubEmbedder())
    sem.register(make_asset("ast_a", summary="alpha beta work"))
    decision = sem.evaluate(make_asset("ast_b", summary="alpha beta work"))
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert "unavailable" in (decision.reason or "")


def test_verdict_contract_incompatible_declines() -> None:
    verdict = JudgeVerdict(
        equivalent=True, contract_compatible=False, reason="input contract changed"
    )
    sem = SemanticDeduplicator(
        judge=StubJudge(result=verdict), embedder=StubEmbedder()
    )
    sem.register(make_asset("ast_a", summary="alpha beta work"))
    decision = sem.evaluate(make_asset("ast_b", summary="alpha beta work"))
    assert decision.action is DedupAction.ACTION_CREATE_NEW


def test_verdict_equivalent_compatible_merges() -> None:
    verdict = JudgeVerdict(equivalent=True, contract_compatible=True, reason="same")
    sem = SemanticDeduplicator(
        judge=StubJudge(result=verdict), embedder=StubEmbedder()
    )
    sem.register(make_asset("ast_a", summary="alpha beta work"))
    decision = sem.evaluate(make_asset("ast_b", summary="alpha beta work"))
    assert decision.action is DedupAction.ACTION_CANDIDATE_MERGE


def test_budget_exhaustion_skips_judge() -> None:
    judge = StubJudge(result=True)
    config = SemanticDedupConfig(daily_token_budget=10)
    sem = SemanticDeduplicator(judge=judge, embedder=StubEmbedder(), config=config)
    assert sem.budget.try_consume(8) is True  # spend most of the day's budget
    sem.register(make_asset("ast_a", summary="alpha beta work"))
    decision = sem.evaluate(make_asset("ast_b", summary="alpha beta work"))
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert "budget" in (decision.reason or "")
    assert judge.calls == 0
    assert sem.budget.remaining == 2  # the refusal consumed nothing


def test_budget_all_or_nothing() -> None:
    budget = DailyTokenBudget(100)
    assert budget.try_consume(60) is True
    assert budget.remaining == 40
    assert budget.try_consume(60) is False  # refused, nothing consumed
    assert budget.remaining == 40
    assert budget.try_consume(40) is True
    assert budget.remaining == 0


def test_budget_rollover_resets_daily_spent(monkeypatch) -> None:
    import dedup.semantic as semantic_module

    day_one = NOW
    day_two = NOW + timedelta(days=1)
    monkeypatch.setattr(semantic_module, "utcnow", lambda: day_one)
    budget = DailyTokenBudget(10)
    assert budget.try_consume(10) is True
    assert budget.try_consume(1) is False
    monkeypatch.setattr(semantic_module, "utcnow", lambda: day_two)
    assert budget.try_consume(5) is True  # UTC-day rollover reset the spend
    assert budget.spent == 5


def test_empty_registry_creates_new() -> None:
    sem = SemanticDeduplicator(judge=StubJudge(), embedder=StubEmbedder())
    decision = sem.evaluate(make_asset("ast_a"))
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert decision.level == 3


def test_embedder_failure_fails_safe() -> None:
    embedder = StubEmbedder()
    embedder.fail = True
    sem = SemanticDeduplicator(judge=StubJudge(result=True), embedder=embedder)
    decision = sem.evaluate(make_asset("ast_a"))
    assert decision.action is DedupAction.ACTION_CREATE_NEW
    assert "failed" in (decision.reason or "")


def test_config_validation_fails_loud() -> None:
    with pytest.raises(ValueError):
        SemanticDedupConfig(cosine_threshold=0.0)
    with pytest.raises(ValueError):
        SemanticDedupConfig(judge_timeout_sec=-1.0)
    with pytest.raises(ValueError):
        SemanticDedupConfig(daily_token_budget=0)
    with pytest.raises(ValueError):
        SemanticDedupConfig(chars_per_token=0)
    with pytest.raises(ValueError):
        DailyTokenBudget(0)


def test_reset_clears_registry_and_counters() -> None:
    sem = SemanticDeduplicator(judge=StubJudge(), embedder=StubEmbedder())
    sem.register(make_asset("ast_a", summary="alpha beta work"))
    sem.reset()
    assert sem.registered == 0
    assert sem.judge_calls == 0


def test_router_level3_passthrough_and_name_recording() -> None:
    """L3 merge passes through the funnel; L3 create-new feeds T3.4 names."""
    sem = SemanticDeduplicator(judge=StubJudge(result=True), embedder=StubEmbedder())
    sem.register(make_asset("ast_a", summary="alpha beta work"))
    router = FunnelRouter(exact=ExactDeduplicator(), semantic=sem)
    # Different code -> exact/structural miss -> semantic approves merge.
    decision = router.evaluate(
        make_asset("ast_b", summary="alpha beta work", code="def g():\n    return 2\n")
    )
    assert decision.action is DedupAction.ACTION_CANDIDATE_MERGE
    assert decision.level == 3
    # A distinct create-new at L3 records the name for governed_name.
    sem2 = SemanticDeduplicator(judge=StubJudge(result=False), embedder=StubEmbedder())
    router2 = FunnelRouter(exact=ExactDeduplicator(), semantic=sem2)
    router2.evaluate(
        make_asset("ast_c", name="dup", summary="alpha beta work", code="def h():\n    pass\n")
    )
    assert router2.governed_name("team_t", "dup") == "dup_v2"


# ---------------------------------------------------------------------------
# T6.3 precise failure-attribution circuit breaker
# ---------------------------------------------------------------------------


def test_caller_input_errors_never_count() -> None:
    """Scenario ②a: 3 caller-input errors across tasks must NOT quarantine."""
    store = DictStore()
    asset = make_asset("ast_a")
    store.upsert_asset(asset)
    breaker = ToolCircuitBreaker(store=store)
    for task in ("task_1", "task_2", "task_3"):
        outcome = breaker.record_failure(
            "ast_a", "1.0.0", task, "ERR_CALLER_INPUT_INVALID_ARG"
        )
        assert outcome.counted is False
        assert outcome.just_quarantined is False
    assert breaker.status_of("ast_a", "1.0.0") is None
    assert breaker.non_defect_counts() == {"ERR_CALLER_INPUT": 3}
    assert store.get_asset("team_t", "tool", "1.0.0").status is ToolStatus.DRAFT


def test_ext_dep_errors_never_count() -> None:
    store = DictStore()
    store.upsert_asset(make_asset("ast_a"))
    breaker = ToolCircuitBreaker(store=store)
    for task in ("task_1", "task_2", "task_3"):
        outcome = breaker.record_failure(
            "ast_a", "1.0.0", task, "ERR_EXT_DEP_TIMEOUT"
        )
        assert outcome.counted is False
    assert breaker.status_of("ast_a", "1.0.0") is None
    assert breaker.non_defect_counts() == {"ERR_EXT_DEP": 3}


def test_three_distinct_defect_tasks_quarantine_and_alert() -> None:
    """Scenario ②b: 3 distinct tasks with tool defects -> Quarantined + alert."""
    store = DictStore()
    store.upsert_asset(make_asset("ast_a"))
    notifier = RecordingNotifier()
    breaker = ToolCircuitBreaker(store=store, notifier=notifier)
    outcomes = [
        breaker.record_failure("ast_a", "1.0.0", task, "ERR_TOOL_DEFECT_SYNTAX")
        for task in ("task_1", "task_2", "task_3")
    ]
    assert [o.just_quarantined for o in outcomes] == [False, False, True]
    assert outcomes[-1].defect_tasks == ("task_1", "task_2", "task_3")
    assert breaker.status_of("ast_a", "1.0.0") is ToolStatus.QUARANTINED
    stored = store.get_asset("team_t", "tool", "1.0.0")
    assert stored.status is ToolStatus.QUARANTINED
    assert stored.metrics.consecutive_defect_failures == 3
    assert len(notifier.events) == 1
    event = notifier.events[0]
    assert event.event_type is ReviewEventType.BREAKER_ALERT
    assert event.tool_id == "ast_a"
    assert event.detail["version"] == "1.0.0"
    assert event.detail["defect_task_ids"] == ["task_1", "task_2", "task_3"]


def test_same_task_repeats_do_not_trip() -> None:
    store = DictStore()
    store.upsert_asset(make_asset("ast_a"))
    breaker = ToolCircuitBreaker(store=store)
    for _ in range(3):
        outcome = breaker.record_failure(
            "ast_a", "1.0.0", "task_1", "ERR_TOOL_DEFECT_IMPORT"
        )
        assert outcome.just_quarantined is False
    assert breaker.status_of("ast_a", "1.0.0") is None


def test_success_resets_the_chain() -> None:
    store = DictStore()
    store.upsert_asset(make_asset("ast_a"))
    breaker = ToolCircuitBreaker(store=store)
    breaker.record_failure("ast_a", "1.0.0", "task_1", "ERR_TOOL_DEFECT_SYNTAX")
    breaker.record_failure("ast_a", "1.0.0", "task_2", "ERR_TOOL_DEFECT_SYNTAX")
    breaker.record_success("ast_a", "1.0.0")
    breaker.record_failure("ast_a", "1.0.0", "task_3", "ERR_TOOL_DEFECT_SYNTAX")
    breaker.record_failure("ast_a", "1.0.0", "task_4", "ERR_TOOL_DEFECT_SYNTAX")
    assert breaker.status_of("ast_a", "1.0.0") is None  # chain was reset
    breaker.record_failure("ast_a", "1.0.0", "task_5", "ERR_TOOL_DEFECT_SYNTAX")
    assert breaker.status_of("ast_a", "1.0.0") is ToolStatus.QUARANTINED


def test_non_defect_failure_does_not_touch_chain() -> None:
    store = DictStore()
    store.upsert_asset(make_asset("ast_a"))
    breaker = ToolCircuitBreaker(store=store)
    breaker.record_failure("ast_a", "1.0.0", "task_1", "ERR_TOOL_DEFECT_SYNTAX")
    breaker.record_failure("ast_a", "1.0.0", "task_2", "ERR_CALLER_INPUT_FILE_NOT_FOUND")
    outcome = breaker.record_failure(
        "ast_a", "1.0.0", "task_3", "ERR_TOOL_DEFECT_SYNTAX"
    )
    assert outcome.counted is True
    assert outcome.defect_tasks == ("task_1", "task_3")  # caller error skipped


def test_release_quarantine_requires_passing_smoke() -> None:
    store = DictStore()
    store.upsert_asset(make_asset("ast_a"))
    breaker = ToolCircuitBreaker(store=store)
    for task in ("task_1", "task_2", "task_3"):
        breaker.record_failure("ast_a", "1.0.0", task, "ERR_TOOL_DEFECT_SYNTAX")
    failed = SmokeTestResult(passed=False, status_after=ToolStatus.DRAFT)
    assert breaker.release_quarantine("ast_a", "1.0.0", failed) is False
    assert breaker.status_of("ast_a", "1.0.0") is ToolStatus.QUARANTINED
    passed = SmokeTestResult(passed=True, status_after=ToolStatus.VERIFIED)
    assert breaker.release_quarantine("ast_a", "1.0.0", passed) is True
    assert breaker.status_of("ast_a", "1.0.0") is None
    assert store.get_asset("team_t", "tool", "1.0.0").status is ToolStatus.VERIFIED


def test_unknown_error_code_fails_loud() -> None:
    breaker = ToolCircuitBreaker()
    with pytest.raises(ErrorCodeRegistryError):
        breaker.record_failure("ast_a", "1.0.0", "task_1", "ERR_WAT_UNKNOWN")


def test_breaker_without_store_or_notifier_stays_internal() -> None:
    breaker = ToolCircuitBreaker()
    for task in ("task_1", "task_2", "task_3"):
        breaker.record_failure("ast_a", "1.0.0", task, "ERR_TOOL_DEFECT_SCHEMA_MISMATCH")
    assert breaker.status_of("ast_a", "1.0.0") is ToolStatus.QUARANTINED
    breaker.reset()
    assert breaker.status_of("ast_a", "1.0.0") is None


# ---------------------------------------------------------------------------
# T6.4 SemVer diff planner + idle/low-success patrol
# ---------------------------------------------------------------------------


def test_diff_identical_contracts_is_patch() -> None:
    old = make_contract({"path": STR}, ["path"], {"result": STR})
    new = make_contract({"path": STR}, ["path"], {"result": STR})
    assert diff_contracts(old, new).bump == BumpType.PATCH


def test_diff_optional_input_addition_is_minor() -> None:
    old = make_contract({"path": STR}, ["path"], {"result": STR})
    new = make_contract({"path": STR, "limit": INT}, ["path"], {"result": STR})
    diff = diff_contracts(old, new)
    assert diff.bump == BumpType.MINOR
    assert diff.additive_changes == ("input optional parameter added: limit",)


def test_diff_required_input_addition_is_major() -> None:
    old = make_contract({"path": STR}, ["path"], {"result": STR})
    new = make_contract({"path": STR, "mode": STR}, ["path", "mode"], {"result": STR})
    assert diff_contracts(old, new).bump == BumpType.MAJOR


def test_diff_parameter_removal_is_major() -> None:
    old = make_contract({"path": STR, "extra": INT}, ["path"], {"result": STR})
    new = make_contract({"path": STR}, ["path"], {"result": STR})
    assert diff_contracts(old, new).bump == BumpType.MAJOR


def test_diff_type_change_is_major() -> None:
    old = make_contract({"path": STR}, ["path"], {"result": STR})
    new = make_contract({"path": INT}, ["path"], {"result": STR})
    assert diff_contracts(old, new).bump == BumpType.MAJOR


def test_diff_requiredness_flip_is_major() -> None:
    old = make_contract({"path": STR, "limit": INT}, ["path"], {"result": STR})
    new = make_contract({"path": STR, "limit": INT}, ["path", "limit"], {"result": STR})
    assert diff_contracts(old, new).bump == BumpType.MAJOR


def test_diff_output_addition_minor_removal_major() -> None:
    old = make_contract({}, None, {"result": STR})
    added = make_contract({}, None, {"result": STR, "count": INT})
    removed = make_contract({}, None, {"result": STR})
    assert diff_contracts(old, added).bump == BumpType.MINOR
    assert diff_contracts(added, removed).bump == BumpType.MAJOR


def test_bump_version_arithmetic_and_validation() -> None:
    assert bump_version("1.2.3", BumpType.PATCH) == "1.2.4"
    assert bump_version("1.2.3", BumpType.MINOR) == "1.3.0"
    assert bump_version("1.2.3", BumpType.MAJOR) == "2.0.0"
    with pytest.raises(ValueError):
        parse_semver("1.2")
    with pytest.raises(ValueError):
        bump_version("abc", BumpType.PATCH)


def test_plan_upgrade_folds_only_on_major() -> None:
    old_contract = make_contract({"path": STR}, ["path"], {"result": STR})
    old = make_asset("ast_a", version="1.0.0", contract=old_contract)
    minor_new = make_contract({"path": STR, "limit": INT}, ["path"], {"result": STR})
    plan = plan_upgrade(old, minor_new)
    assert plan.new_version == "1.1.0"
    assert plan.folds_old is False
    major_new = make_contract(
        {"path": STR, "limit": INT}, ["path", "limit"], {"result": STR}
    )
    plan = plan_upgrade(old, major_new)
    assert plan.new_version == "2.0.0"
    assert plan.folds_old is True


def test_commit_upgrade_persists_versions_and_folds_on_major() -> None:
    """Scenario ③a: Major upgrade folds the old version."""
    store = DictStore()
    old_contract = make_contract({"path": STR}, ["path"], {"result": STR})
    old = make_asset(
        "ast_a", version="1.0.0", status=ToolStatus.VERIFIED, contract=old_contract
    )
    store.upsert_asset(old)
    planner = SemverUpgradePlanner(store)
    minor_contract = make_contract(
        {"path": STR, "limit": INT}, ["path"], {"result": STR}
    )
    upgraded = old.model_copy(update={"contract": minor_contract})
    plan = planner.commit_upgrade(old, upgraded)
    assert plan.bump == BumpType.MINOR
    committed = store.get_asset("team_t", "tool", "1.1.0")
    assert committed is not None
    assert committed.parent_version == "1.0.0"
    assert committed.status is ToolStatus.DRAFT
    # Minor upgrade does NOT fold the predecessor.
    assert store.get_asset("team_t", "tool", "1.0.0").status is ToolStatus.VERIFIED
    # Major upgrade folds the old version.
    major_contract = make_contract(
        {"path": STR, "limit": INT}, ["path", "limit"], {"result": STR}
    )
    upgraded2 = committed.model_copy(update={"contract": major_contract})
    plan2 = planner.commit_upgrade(committed, upgraded2)
    assert plan2.bump == BumpType.MAJOR
    assert store.get_asset("team_t", "tool", "2.0.0") is not None
    # The fold deprecates the immediate predecessor (1.1.0), not the grandparent.
    assert store.get_asset("team_t", "tool", "1.1.0").status is ToolStatus.DEPRECATED
    assert store.get_asset("team_t", "tool", "1.0.0").status is ToolStatus.VERIFIED


def test_commit_upgrade_crosses_family_loud() -> None:
    store = DictStore()
    planner = SemverUpgradePlanner(store)
    old = make_asset("ast_a")
    other = make_asset("ast_b")
    with pytest.raises(ValueError):
        planner.commit_upgrade(old, other)


def patrol_asset(
    tool_id: str,
    *,
    status: ToolStatus = ToolStatus.VERIFIED,
    last_used: datetime | None = None,
    created: datetime = NOW,
    updated: datetime | None = None,
) -> ToolAsset:
    """Asset with explicit activity timestamps for patrol tests."""
    asset = make_asset(tool_id, status=status)
    return asset.model_copy(
        update={
            "metrics": ToolMetrics(last_used_at=last_used),
            "audit_meta": AuditMeta(
                created_at=created, updated_at=updated or created
            ),
        }
    )


def test_patrol_idle_90_days_deprecates() -> None:
    """Scenario ③b: 90 days zero calls -> Deprecated."""
    store = DictStore()
    store.upsert_asset(
        patrol_asset("ast_old", last_used=NOW - timedelta(days=91))
    )
    store.upsert_asset(
        patrol_asset("ast_recent", last_used=NOW - timedelta(days=89))
    )
    patrol = LifecyclePatrol(store=store, now_fn=lambda: NOW)
    report = patrol.patrol()
    assert report.scanned == 2
    assert [(t, v, r) for t, v, r in report.deprecated] == [
        ("ast_old", "1.0.0", "idle_90d")
    ]
    assert store.get_asset("team_t", "tool", "1.0.0") is not None
    deprecated = [
        a for a in store.list_assets() if a.status is ToolStatus.DEPRECATED
    ]
    assert {a.tool_id for a in deprecated} == {"ast_old"}


def test_patrol_never_called_uses_created_at() -> None:
    store = DictStore()
    store.upsert_asset(
        patrol_asset("ast_ghost", created=NOW - timedelta(days=95))
    )
    patrol = LifecyclePatrol(store=store, now_fn=lambda: NOW)
    report = patrol.patrol()
    assert [(t, r) for t, _, r in report.deprecated] == [("ast_ghost", "idle_90d")]


def test_patrol_low_success_rate_deprecates() -> None:
    store = DictStore()
    store.upsert_asset(patrol_asset("ast_low", last_used=NOW))
    store.upsert_asset(patrol_asset("ast_ok", last_used=NOW))
    patrol = LifecyclePatrol(store=store, now_fn=lambda: NOW)
    # 11/20 = 55% < 60% -> retire; 12/20 = 60% -> stays (strict <).
    for i in range(20):
        patrol.record_invocation("ast_low", "1.0.0", success=i < 11)
        patrol.record_invocation("ast_ok", "1.0.0", success=i < 12)
    assert patrol.success_rate("ast_low", "1.0.0") == pytest.approx(0.55)
    report = patrol.patrol()
    assert [(t, r) for t, _, r in report.deprecated] == [
        ("ast_low", "low_success_rate")
    ]


def test_patrol_is_idempotent() -> None:
    store = DictStore()
    store.upsert_asset(patrol_asset("ast_old", last_used=NOW - timedelta(days=91)))
    patrol = LifecyclePatrol(store=store, now_fn=lambda: NOW)
    first = patrol.patrol()
    second = patrol.patrol()
    assert len(first.deprecated) == 1
    assert second.deprecated == ()  # re-run flips nothing
    assert second.scanned == 1


def test_patrol_skips_draft_and_quarantined() -> None:
    store = DictStore()
    store.upsert_asset(
        patrol_asset("ast_draft", status=ToolStatus.DRAFT, created=NOW - timedelta(days=200))
    )
    store.upsert_asset(
        patrol_asset(
            "ast_quar", status=ToolStatus.QUARANTINED, last_used=NOW - timedelta(days=200)
        )
    )
    patrol = LifecyclePatrol(store=store, now_fn=lambda: NOW)
    report = patrol.patrol()
    assert report.deprecated == ()


def test_success_rate_window_is_bounded_and_observed() -> None:
    store = DictStore()
    patrol = LifecyclePatrol(store=store, now_fn=lambda: NOW)
    assert patrol.success_rate("ast_x", "1.0.0") is None
    # 25 observations: the first 5 failures roll out of the 20-window.
    for i in range(5):
        patrol.record_invocation("ast_x", "1.0.0", success=False)
    for _ in range(20):
        patrol.record_invocation("ast_x", "1.0.0", success=True)
    assert patrol.success_rate("ast_x", "1.0.0") == pytest.approx(1.0)