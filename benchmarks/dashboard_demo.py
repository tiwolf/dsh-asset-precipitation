"""Dashboard demo bootstrap: seed representative data and serve the SPA.

Run with the plugin venv:

    python benchmarks/dashboard_demo.py --port 8770

Then open http://127.0.0.1:8770 and sign in as ``demo-maintainer`` (sees every
namespace) or ``demo-member`` (sees only ``team_data``). The seed exercises
the overview KPIs, dual trend line, domain/protocol donuts, leaderboard,
quadrant matrix, lineage tree and the review workbench (incl. a merge-candidate
diff and an all-four review-event classes).
"""

from __future__ import annotations

import argparse
import sys
from datetime import timedelta
from pathlib import Path

# Plugin-root bootstrap (mirrors conftest.py) so the script runs standalone
# via `python benchmarks/dashboard_demo.py` as well as `python -m ...`.
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from benchmarks.baseline_stubs import build_tool_asset
from core.models import (
    InvocationRecord,
    ReviewEvent,
    ReviewEventType,
    ToolAsset,
    ToolStatus,
    UserRole,
    Visibility,
)
from dashboard.api import DashboardApi, StaticDataSource
from dashboard.metrics import DashboardConfig, MetricsEngine
from dashboard.server import serve
from governance.audit import AuditWriter, RingBufferSink
from governance.rbac import RoleBasedAccessControl
from governance.review_workbench import InMemoryReviewStore, ReviewWorkbench

NOW_OFFSETS = [0.2, 1, 3, 6, 12, 24, 40, 72, 100, 140]


def _asset(idx: int, ns: str, status: ToolStatus, domain: str, protocol, **kw) -> ToolAsset:
    asset = build_tool_asset(
        tool_id=f"ast_demo_{idx:02d}",
        namespace=ns,
        name=kw.get("name", f"tool_{ns.split('/')[-1]}_{idx}"),
        version=kw.get("version", "1.0.0"),
        summary=kw.get("summary", f"Demonstration tool {idx} for {domain}."),
        code=f"def tool_{idx}(x):\n    return x + {idx}\n",
        domain=domain,
        protocol=protocol,
        env_vars=kw.get("env_vars", []),
    )
    updates = {"status": status, "owner_id": kw.get("owner_id", "demo-maintainer")}
    if kw.get("parent_version"):
        updates["parent_version"] = kw["parent_version"]
    asset = asset.model_copy(update=updates)
    if kw.get("invoke_count"):
        asset = asset.model_copy(
            update={"metrics": asset.metrics.model_copy(update={"invoke_count": kw["invoke_count"]})}
        )
    return asset


def build_demo():
    """Return (api, rbac) wired over a representative demo dataset."""
    from core.models import Protocol

    assets = [
        _asset(1, "team_data/proj_etl", ToolStatus.VERIFIED, "data_processing", Protocol.NATIVE_PYTHON, invoke_count=42),
        _asset(2, "team_data/proj_etl", ToolStatus.RECOMMENDED, "data_processing", Protocol.CLI_SCRIPT, invoke_count=31, version="1.1.0", parent_version="1.0.0"),
        _asset(3, "team_data/proj_etl", ToolStatus.QUARANTINED, "security", Protocol.HTTP_WRAPPER, invoke_count=8),
        _asset(4, "team_ops/proj_deploy", ToolStatus.VERIFIED, "devops", Protocol.MCP_TOOL, invoke_count=25),
        _asset(5, "team_ops/proj_deploy", ToolStatus.DEPRECATED, "devops", Protocol.DSL_RULE, invoke_count=3),
        _asset(6, "team_data/proj_ml", ToolStatus.VERIFIED, "ml_training", Protocol.NATIVE_PYTHON, invoke_count=18),
        _asset(7, "team_data/proj_ml", ToolStatus.DRAFT, "ml_training", Protocol.NATIVE_PYTHON, invoke_count=1),
    ]
    # Lineage family for tool 1/2 (1.0.0 -> 1.1.0) plus a v2 root.
    assets.append(_asset(8, "team_data/proj_etl", ToolStatus.VERIFIED, "data_processing", Protocol.NATIVE_PYTHON,
                         name="tool_etl_1", version="2.0.0", parent_version="1.1.0", invoke_count=12))

    from core.models import AuditActor, AuditTarget

    base = _now()
    audit_writer = AuditWriter(RingBufferSink(":memory:", capacity=500), batch_size=50)
    audit_actor = AuditActor(user_id="demo-member", role=UserRole.MAINTAINER)

    def add_rec(event_type, ts, tool_id, ns, action=None, level=None):
        detail = {"stage": event_type}
        if action:
            detail["action"] = action
        if level is not None:
            detail["level"] = level
        audit_writer.append(
            event_type, audit_actor,
            AuditTarget(tool_id=tool_id, version="1.0.0", namespace=ns),
            detail, timestamp=ts,
        )

    for i, off in enumerate(NOW_OFFSETS):
        ts = base - timedelta(hours=off)
        add_rec("TOOL_CAPTURED", ts, f"ast_demo_{(i % 7) + 1:02d}", "team_data/proj_etl")
        if i % 3 == 0:
            add_rec("DEDUP_DECISION", ts, f"ast_demo_{(i % 7) + 1:02d}", "team_data/proj_etl",
                    action="ACTION_REUSE_INC", level=1)
        elif i % 3 == 1:
            add_rec("DEDUP_DECISION", ts, f"ast_demo_{(i % 7) + 1:02d}", "team_data/proj_etl",
                    action="ACTION_CREATE_NEW", level=3)
        else:
            add_rec("TOOL_ASSET_CREATED", ts, f"ast_demo_{(i % 7) + 1:02d}", "team_ops/proj_deploy")
    audit_writer.flush(force=True)
    records = audit_writer.written_records()

    invocations = []
    for i in range(60):
        ts = base - timedelta(hours=(i * 3) % 160)
        tool = f"ast_demo_{(i % 7) + 1:02d}"
        ns = "team_data/proj_etl" if i % 2 == 0 else "team_ops/proj_deploy"
        invocations.append(InvocationRecord(
            tool_id=tool, namespace=ns, task_id=f"task_{i % 12}", user_id="demo-member",
            success=(i % 5 != 0), tokens_saved=80 + (i % 9) * 20, timestamp=ts,
        ))

    store = InMemoryReviewStore()
    rbac = RoleBasedAccessControl()
    rbac.register_user("demo-maintainer", UserRole.MAINTAINER, {"team_data/proj_etl", "team_data/proj_ml", "team_ops/proj_deploy"})
    rbac.register_user("demo-member", UserRole.MEMBER, {"team_data/proj_etl"})
    wb = ReviewWorkbench(store, rbac)
    wb.publish(ReviewEventType.MERGE_CANDIDATE_CONFIRM, reviewer_id="demo-maintainer",
               tool_id="ast_demo_02", namespace="team_data/proj_etl",
               detail={"old_code": "def tool_2(x):\n    return x + 2\n",
                       "new_code": "def tool_2(x):\n    return x + 2  # refined\n",
                       "labels": ["etl", "csv"]})
    wb.publish(ReviewEventType.NEW_TOOL_LABELS_PENDING, reviewer_id="demo-maintainer",
               tool_id="ast_demo_07", namespace="team_data/proj_ml",
               detail={"labels": []})
    wb.publish(ReviewEventType.REDACT_REVERT_REQUEST, reviewer_id="demo-maintainer",
               tool_id="ast_demo_03", namespace="team_data/proj_etl",
               detail={"reason": "false positive on test fixture"})
    wb.publish(ReviewEventType.BREAKER_ALERT, reviewer_id="demo-maintainer",
               tool_id="ast_demo_03", namespace="team_data/proj_etl",
               detail={"failures": 3})

    source = StaticDataSource(
        assets=assets, audit_records=records, invocations=invocations,
        review_events=store.list_review_events(),
    )
    api = DashboardApi(
        source, rbac, engine=MetricsEngine(DashboardConfig(), now_fn=_now),
        workbench=wb, audit_writer=audit_writer,
    )
    return api, rbac


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the demo dashboard.")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    api, _ = build_demo()
    server = serve(api, host=args.host, port=args.port)
    print(f"demo dashboard: http://{args.host}:{server.server_address[1]}  (actor: demo-maintainer / demo-member)")
    server.serve_forever()


if __name__ == "__main__":
    main()