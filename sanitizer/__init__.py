"""Sanitizer package: extraction (T2.1a/b), redaction (T2.2), summaries
(T2.3), static gate (T2.4a) and sandbox smoke testing (T2.4b).

Public surface:

* :class:`sanitizer.gate.SanitizationGate` — the Fail-Close
  ``ISanitizationGate`` implementation used by the ingestion pipeline.
* :class:`sanitizer.extractor.AssetExtractor` — deterministic contract
  extraction per protocol.
* :class:`sanitizer.unstructured_extractor.UnstructuredExtractor` — T2.1b
  context stripping and parameterization of raw cli/dsl scripts.
* :class:`sanitizer.redactor.SecretRedactor` — dual-engine (regex + Shannon
  entropy) redaction with placeholder/env-var registration.
* :class:`sanitizer.summarizer.Summarizer` — T2.3 functional summaries and
  domain tags with the ≤150/≤400 token red line.
* :class:`sanitizer.static_gate.StaticSecurityGate` — AST + command-feature
  high-risk call scanning.
* :class:`sanitizer.sandbox_smoke.SandboxSmokeRunner` — T2.4b isolated
  smoke execution with the Draft/Verified status mapping.
"""

from sanitizer.extractor import (
    AssetExtractor,
    ExtractionError,
    ExtractedContract,
    normalize_source,
    sha256_hex,
)
from sanitizer.gate import INITIAL_VERSION, SanitizeConfig, SanitizationGate
from sanitizer.redactor import RedactConfig, RedactionResult, SecretRedactor, shannon_entropy
from sanitizer.sandbox_smoke import (
    SandboxConfig,
    SandboxSmokeRunner,
    SubprocessSandboxRunner,
)
from sanitizer.static_gate import (
    FindingSeverity,
    SecurityFinding,
    StaticGateConfig,
    StaticSecurityGate,
)
from sanitizer.summarizer import Summarizer, SummarizeConfig, classify_domain
from sanitizer.unstructured_extractor import (
    UnstructuredConfig,
    UnstructuredExtractor,
)

__all__ = [
    "AssetExtractor",
    "ExtractionError",
    "ExtractedContract",
    "INITIAL_VERSION",
    "RedactConfig",
    "RedactionResult",
    "SecretRedactor",
    "SecurityFinding",
    "FindingSeverity",
    "SanitizeConfig",
    "SanitizationGate",
    "SandboxConfig",
    "SandboxSmokeRunner",
    "StaticGateConfig",
    "StaticSecurityGate",
    "SubprocessSandboxRunner",
    "SummarizeConfig",
    "Summarizer",
    "UnstructuredConfig",
    "UnstructuredExtractor",
    "classify_domain",
    "normalize_source",
    "sha256_hex",
    "shannon_entropy",
]