"""Module 7: Web dashboard (T7.1–T7.4).

Backend: :mod:`dashboard.metrics` (pre-aggregation engine),
:mod:`dashboard.api` (RBAC-filtered REST facade with TTL cache),
:mod:`dashboard.server` (stdlib ``http.server`` adapter + static hosting).
Frontend: dependency-free SPA in ``dashboard/static/`` (vanilla JS, SVG
charts, zero ``innerHTML`` sinks — every user string goes through
``textContent``).
"""

from dashboard.api import (
    ApiResponse,
    DashboardApi,
    DashboardDataSource,
    LiveDataSource,
    StaticDataSource,
    escape_csv_cell,
    render_csv,
)
from dashboard.metrics import DashboardConfig, MetricsEngine

__all__ = [
    "ApiResponse",
    "DashboardApi",
    "DashboardConfig",
    "DashboardDataSource",
    "LiveDataSource",
    "MetricsEngine",
    "StaticDataSource",
    "escape_csv_cell",
    "render_csv",
]