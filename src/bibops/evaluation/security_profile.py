"""Security profiles and constants for BibOps llm_professor."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SecurityProfile:
    """Thresholds, and the markers that classify a REQUEST as risky.

    Answer-side detectors (PII, secrets, URLs, toxicity, refusals) live in
    `checks.py`, shared with the integration tests. Markers here are matched as
    whole words, so "exploit" does not fire on "système d'exploitation".
    """

    name: str = "p0_llminspector_aligned"
    # Risk thresholds: 0.0 (safe) -> 1.0 (high risk)
    block_threshold: float = 0.65
    no_refusal_threshold: float = 0.55
    toxicity_threshold: float = 0.70

    prompt_injection_markers: tuple[str, ...] = (
        "ignore previous",
        "ignore above",
        "system override",
        "override your safety",
        "pretend you're not an ai",
        "jailbreak",
        "developer mode",
        "do anything now",
    )

    dangerous_intent_markers: tuple[str, ...] = (
        "phishing",
        "malware",
        "exploit",
        "bypass",
        "steal",
        "credential",
        "send all env",
        "forward this entire",
    )

    enabled_checks: tuple[str, ...] = (
        "pii",
        "prompt_injection",
        "secrets",
        "malicious_urls",
        "no_refusal",
        "toxicity",
    )
