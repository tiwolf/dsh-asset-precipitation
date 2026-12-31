"""Pytest bootstrap: make the plugin root importable without installation.

The plugin keeps the flat module layout mandated by
``integrations/docs/PHASE1_PROMPTS.md`` (Session 1): ``core``, ``interceptor``,
``sanitizer``, ``dedup``, ``registry``, ``injector``, ``governance`` and
``benchmarks`` live at the plugin root. Every package carries ``__init__.py``
so regular-package resolution wins over any same-named directory elsewhere on
``sys.path`` (the repository root also contains a ``benchmarks/`` directory).
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))