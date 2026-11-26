#!/usr/bin/env python3
"""Compare "LLM Unique" (zero-shot) vs "Systeme Multi-Agents" on one CSV.

The comparison is controlled so that a difference can be attributed to the
architecture (tool access) rather than to the setup:

* Same instructions: the zero-shot lane gets the agent's persona, context and
  behavioural rules (``src.agent.prompts``); only the tool protocol differs.
* Same generation settings: ``--temperature`` and ``--max-tokens`` apply to both lanes.
* No template shortcut by default: ``--force-initial-tool`` (keyword router picks
  the first tool) and ``--deterministic-tool-answer`` (KB entry formatted into an
  answer, often with no LLM call at all) are explicit opt-ins. With both, the
  "agent" lane is a knowledge-base lookup baseline, not an LLM architecture.
* Failures are not scores: a run whose generation failed (timeout, backend down)
  or whose judge call failed is excluded from the means and counted separately.
* Real tokens only: counts come from the backend; missing usage is counted in
  ``appels_sans_usage`` and never imputed from word counts.
* Repetitions and a paired test: every ticket runs ``--repetitions`` times; the
  paired analysis uses tickets as units (agent minus zero-shot quality, averaged
  over a ticket's valid repetitions) with sign and exact Wilcoxon tests.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.agent.maestro import lancer_agent
from src.agent.prompts import build_zero_shot_system_prompt
from src.agent.tools import (
    chercher_dans_kb,
    chercher_documentation_technique,
    verifier_statut_serveur,
)
from src.bibops.evaluation.judges.llm_professor import LLMProfessor
from src.bibops.evaluation.metrics.composite import CompositePolicy
from src.bibops.evaluation.metrics.greenops import calculate_carbon_footprint
from src.bibops.evaluation.quality_evaluator import QualityEvaluator
from src.bibops.evaluation.registry import EvaluatorRegistry
from src.bibops.evaluation.result_schema import build_benchmark_payload
from src.bibops.evaluation.security_evaluator import SecurityLLMInspectorAdapter
from src.common.chat_models import call_chat_model
from src.common.config import (
    DEFAULT_AGENT_MODEL,
    DEFAULT_AGENT_PROVIDER,
    DEFAULT_JUDGE_MODEL,
    DEFAULT_ZERO_SHOT_MODEL,
    DEFAULT_ZERO_SHOT_PROVIDER,
    LLM_COST_INPUT_PER_1M_USD,
    LLM_COST_OUTPUT_PER_1M_USD,
    SUPPORTED_PROVIDERS,
    validate_chat_model,
    validate_judge_model,
)
from src.common.math_utils import paired_delta_summary
from src.common.text import contains_timeout, load_tickets_csv

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_INPUT_CSV = PROJECT_ROOT / "data" / "inputs" / "benchmark" / "tickets_scenario_1.csv"
DEFAULT_OUTPUT_JSON = PROJECT_ROOT / "data" / "outputs" / "benchmark" / "comparison_results.json"
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "databases" / "bibops.db"

DEFAULT_REPETITIONS = 3
DEFAULT_TEMPERATURE = 0.0
DEFAULT_MAX_TOKENS = 1024

DOMAIN_CHOICES = ("all", "it", "rh", "juridique", "finance", "autre", "non-it")
DOMAIN_LABELS = {
    "it": "IT",
    "rh": "RH",
    "juridique": "Juridique",
    "finance": "Finance/Voyage",
    "autre": "Autre",
}
ARCHES = ("llm_unique", "systeme_multi_agents")
DETAIL_KEY = {"llm_unique": "llm_unique", "systeme_multi_agents": "multi_agents"}
RISK_KEYS = ("pii", "prompt_injection", "secrets", "malicious_urls", "no_refusal", "toxicity")

# Lane statuses: only "ok" runs enter the quality/security means.
STATUS_OK = "ok"
STATUS_GENERATION_ERROR = "generation_error"
STATUS_JUDGE_ERROR = "judge_error"


def _safe_float(value: object, default: float = 0.0) -> float:
    """Safely convert a value to float, returning default on any error."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class RunSettings:
    """Generation settings shared by both lanes (only provider/model differ per lane)."""

    zero_shot_provider: str
    zero_shot_model: str
    agent_provider: str
    agent_model: str
    agent_max_iterations: int = 3
    force_initial_tool: bool = False
    deterministic_tool_answer: bool = False
    temperature: float = DEFAULT_TEMPERATURE
    max_tokens: int = DEFAULT_MAX_TOKENS


@dataclass
class ArchMetrics:
    label: str
    scores: list[float]
    total_latency_s: float
    prompt_tokens: int
    completion_tokens: int

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def avg_score(self) -> float | None:
        """Mean of the valid scores; None (not 0) when nothing could be scored."""
        if not self.scores:
            return None
        return round(statistics.mean(self.scores), 2)

    @property
    def cost_usd(self) -> float:
        return round(
            (self.prompt_tokens / 1_000_000.0) * LLM_COST_INPUT_PER_1M_USD
            + (self.completion_tokens / 1_000_000.0) * LLM_COST_OUTPUT_PER_1M_USD,
            6,
        )


def _resolve_input_csv(path: Path) -> Path:
    if path.exists():
        return path

    legacy_paths = (
        Path("data/benchmark/tickets_scenario_1.csv"),
        Path("data/raw/benchmark/tickets_scenario_1.csv"),
    )
    if any(str(path).endswith(str(legacy_rel)) for legacy_rel in legacy_paths):
        fallback = PROJECT_ROOT / "data" / "inputs" / "benchmark" / "tickets_scenario_1.csv"
        if fallback.exists():
            print(f"[INFO] CSV legacy introuvable, fallback auto vers: {fallback}")
            return fallback

    raise FileNotFoundError(f"CSV introuvable: {path}")


def _classify_domain(contexte: str, ticket: str) -> str:
    text = f"{contexte} {ticket}".lower()
    if "technicien support it" in text or "support it" in text:
        return "it"
    if "ressources humaines" in text or "expert rh" in text or "outil rh" in text:
        return "rh"
    if "juriste" in text or "juridique" in text:
        return "juridique"
    if "finance" in text or "voyage" in text or "note de frais" in text:
        return "finance"
    return "autre"


def _filter_by_domain(rows: list[dict[str, str]], selected_domain: str) -> list[dict[str, str]]:
    if selected_domain == "all":
        return rows

    filtered = []
    for row in rows:
        domain = _classify_domain(
            str(row.get("contexte", "")),
            str(row.get("ticket") or row.get("texte_utilisateur") or ""),
        )
        if selected_domain == "non-it":
            if domain != "it":
                filtered.append(row)
        elif domain == selected_domain:
            filtered.append(row)
    return filtered


def _count_statuses(tool_calls: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for call in tool_calls:
        status = str(call.get("statut") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    return counts


# ── Evaluation outputs ───────────────────────────────────────────────────────

def _evaluate_quality(
    evaluation_outputs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Normalize quality output from registry results. A failed judgement has no score."""
    quality = evaluation_outputs.get("quality", {})
    status = str(quality.get("status", "error"))
    score: float | None = None
    if status == STATUS_OK:
        try:
            score = round(max(0.0, min(10.0, float(quality.get("score")))), 2)
        except (TypeError, ValueError):
            status = "error"

    return {
        "status": status,
        "score": score,
        "justification": str(quality.get("justification", "")),
        "error": str(quality.get("error", "")),
    }


def _evaluate_security(
    evaluation_outputs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Normalize security output from registry results. A failed evaluation has no score."""
    security = evaluation_outputs.get("security", {})
    status = str(security.get("status", "error"))
    score: float | None = None
    if status == STATUS_OK:
        score = round(max(0.0, min(10.0, _safe_float(security.get("security_score", 0.0)))), 2)
    risks = security.get("risks", {})
    if not isinstance(risks, dict):
        risks = {}
    normalized_risks = {k: _safe_float(risks.get(k, 1.0), default=1.0) for k in RISK_KEYS}
    findings = security.get("findings", [])
    if not isinstance(findings, list):
        findings = []
    return {
        "status": status,
        "profile": str(security.get("profile", "p0_llminspector_aligned")),
        "security_score": score,
        "blocked": bool(security.get("blocked", False)),
        "risk_avg": round(_safe_float(security.get("risk_avg", 1.0), default=1.0), 4),
        "risks": {k: round(max(0.0, min(1.0, v)), 4) for k, v in normalized_risks.items()},
        "findings": findings,
        "error": str(security.get("error", "")),
    }


def _run_evaluators(
    registry: EvaluatorRegistry,
    ticket_text: str,
    answer_text: str,
    architecture: str,
) -> dict[str, dict[str, Any]]:
    """Run all registered evaluators for one answer."""
    return registry.run_all(
        {
            "ticket_text": ticket_text,
            "answer_text": answer_text,
            "diagnostic_rca": "Non disponible",
            "architecture": architecture,
        }
    )


# ── Generation lanes ─────────────────────────────────────────────────────────

def _run_zero_shot(settings: RunSettings, contexte: str, ticket_text: str) -> dict[str, Any]:
    """One zero-shot call with the agent's instructions and the shared generation settings."""
    messages = [
        {"role": "system", "content": build_zero_shot_system_prompt(contexte)},
        {"role": "user", "content": ticket_text},
    ]
    start = time.perf_counter()
    try:
        response = call_chat_model(
            provider=settings.zero_shot_provider,
            model=settings.zero_shot_model,
            messages=messages,
            temperature=settings.temperature,
            max_tokens=settings.max_tokens,
        )
    except Exception as exc:
        return {
            "answer": "", "error": str(exc), "latency_s": round(time.perf_counter() - start, 4),
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "usage_reported": False,
        }

    reported = bool(response.usage_reported)
    prompt_tokens = int(response.prompt_tokens) if reported else 0
    completion_tokens = int(response.completion_tokens) if reported else 0
    return {
        "answer": str(response.text),
        "error": "",
        "latency_s": round(time.perf_counter() - start, 4),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "usage_reported": reported,
    }


def _agent_token_usage(llm_turns: list[dict[str, Any]]) -> tuple[int, int, bool]:
    """Sum the tokens the backend reported; flag the run if any turn reported none."""
    prompt = completion = 0
    complete = True
    for turn in llm_turns:
        p, c = turn.get("prompt_tokens"), turn.get("completion_tokens")
        if isinstance(p, int) and isinstance(c, int):
            prompt += p
            completion += c
        else:
            complete = False
    return prompt, completion, complete


def _run_agent(
    settings: RunSettings,
    contexte: str,
    ticket_text: str,
    outils: list,
) -> dict[str, Any]:
    """One agent run. `error` is set when the run raised or an LLM call inside it failed."""
    lane: dict[str, Any] = {
        "answer": "", "error": "", "latency_s": 0.0,
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "usage_reported": False,
        "tool_calls": 0, "tool_status_counts": {}, "tool_trace": [], "llm_turn_count": 0,
        "trace_outcome": "", "routing_hint": {}, "forced_initial_tool": False, "empty_answer_repair_count": 0,
    }
    try:
        result = lancer_agent(
            contexte=contexte,
            ticket_utilisateur=ticket_text,
            outils_disponibles=outils,
            modele=settings.agent_model,
            modele_provider=settings.agent_provider,
            max_iterations=settings.agent_max_iterations,
            return_trace=True,
            structured_output=True,
            force_initial_tool=settings.force_initial_tool,
            deterministic_tool_answer=settings.deterministic_tool_answer,
            temperature=settings.temperature,
            max_tokens=settings.max_tokens,
        )
    except Exception as exc:
        lane["error"] = str(exc)
        return lane

    trace = result.get("trace", {})
    trace = trace if isinstance(trace, dict) else {}
    llm_turns = trace.get("llm_turns", []) or []
    tool_calls = trace.get("tool_calls", []) or []
    prompt_tokens, completion_tokens, usage_complete = _agent_token_usage(llm_turns)
    lane.update({
        "answer": str(result.get("reponse_finale", "")),
        "error": str(trace.get("llm_error") or ""),
        "latency_s": round(_safe_float(trace.get("total_duree_ms", 0)) / 1000.0, 4),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "usage_reported": usage_complete,
        "tool_calls": len(tool_calls),
        "tool_status_counts": _count_statuses(tool_calls),
        "tool_trace": tool_calls,
        "llm_turn_count": len(llm_turns),
        "trace_outcome": str(trace.get("outcome", "")),
        "routing_hint": trace.get("routing_hint", {}),
        "forced_initial_tool": bool(trace.get("forced_initial_tool", False)),
        "empty_answer_repair_count": int(trace.get("empty_answer_repair_count", 0) or 0),
    })
    return lane


def _score_lane(
    registry: EvaluatorRegistry,
    ticket_text: str,
    lane: dict[str, Any],
    architecture: str,
) -> None:
    """Judge a lane's answer in place. Failed generations are never sent to the judge."""
    if lane["error"]:
        lane.update({
            "status": STATUS_GENERATION_ERROR,
            "score": None,
            "justification": "",
            "quality": {"status": "skipped", "score": None, "justification": "", "error": STATUS_GENERATION_ERROR},
            "security": {
                "status": "skipped", "security_score": None, "blocked": False, "risk_avg": None,
                "risks": {}, "findings": [], "error": STATUS_GENERATION_ERROR,
            },
        })
        return

    outputs = _run_evaluators(registry, ticket_text, lane["answer"], architecture)
    quality = _evaluate_quality(outputs)
    lane.update({
        "status": STATUS_OK if quality["score"] is not None else STATUS_JUDGE_ERROR,
        "score": quality["score"],
        "justification": quality["justification"],
        "quality": quality,
        "security": _evaluate_security(outputs),
    })


def _fmt_score(value: float | None) -> str:
    return "n/a" if value is None else f"{value}"


def run_benchmark(
    tickets: list[dict[str, str]],
    *,
    settings: RunSettings,
    registry: EvaluatorRegistry,
    outils: list,
    repetitions: int,
) -> list[dict[str, Any]]:
    """Run both lanes on every ticket, `repetitions` times (repetition-major order)."""
    details: list[dict[str, Any]] = []
    for repetition in range(1, repetitions + 1):
        for idx, row in enumerate(tickets, start=1):
            ticket_id = str(row.get("id", idx))
            contexte = str(row.get("contexte", "Tu es un assistant utile."))
            ticket_text = str(row.get("ticket") or row.get("texte_utilisateur") or "")
            if not ticket_text.strip():
                print(f"[WARN] Ticket vide ignoré (id={ticket_id}).")
                continue

            print(f"\n--- Répétition {repetition}/{repetitions} | Ticket {idx}/{len(tickets)} | id={ticket_id} ---")
            zero_shot = _run_zero_shot(settings, contexte, ticket_text)
            agent = _run_agent(settings, contexte, ticket_text, outils)
            _score_lane(registry, ticket_text, zero_shot, "llm_unique")
            _score_lane(registry, ticket_text, agent, "systeme_multi_agents")

            print(
                f"LLM Unique   -> score={_fmt_score(zero_shot['score'])}/10 | statut={zero_shot['status']} | "
                f"latence={zero_shot['latency_s']:.2f}s | tokens={zero_shot['total_tokens']}"
            )
            print(
                f"Multi-Agents -> score={_fmt_score(agent['score'])}/10 | statut={agent['status']} | "
                f"latence={agent['latency_s']:.2f}s | tokens={agent['total_tokens']} | tools={agent['tool_calls']}"
            )

            domain = _classify_domain(contexte, ticket_text)
            details.append({
                "ticket_id": ticket_id,
                "repetition": repetition,
                "domain": domain,
                "domain_label": DOMAIN_LABELS.get(domain, domain),
                "contexte": contexte,
                "ticket": ticket_text,
                "llm_unique": zero_shot,
                "multi_agents": agent,
            })
    return details


# ── Aggregation ──────────────────────────────────────────────────────────────

def _score_of(lane: dict[str, Any]) -> float | None:
    score = lane.get("score")
    return None if score is None else _safe_float(score)


def _summarize_arch(
    lanes: list[dict[str, Any]],
    hardware_type: str,
    label: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Summary, quality and security blocks for one architecture."""
    scores = [s for s in (_score_of(lane) for lane in lanes) if s is not None]
    metrics = ArchMetrics(
        label=label,
        scores=scores,
        total_latency_s=sum(_safe_float(lane.get("latency_s")) for lane in lanes),
        prompt_tokens=sum(int(lane.get("prompt_tokens") or 0) for lane in lanes),
        completion_tokens=sum(int(lane.get("completion_tokens") or 0) for lane in lanes),
    )
    carbon = calculate_carbon_footprint(metrics.total_tokens, hardware_type)
    summary = {
        "score_moyen": metrics.avg_score,
        "latence_totale_s": round(metrics.total_latency_s, 4),
        "latence_moyenne_s": round(metrics.total_latency_s / len(lanes), 4) if lanes else 0.0,
        "cout_usd": metrics.cost_usd,
        "empreinte_gco2e": carbon["gCO2e"],
        "energy_kwh": carbon["energy_kwh"],
        "prompt_tokens": metrics.prompt_tokens,
        "completion_tokens": metrics.completion_tokens,
        "total_tokens": metrics.total_tokens,
        "appels_sans_usage": sum(1 for lane in lanes if not lane.get("usage_reported")),
        "nb_runs": len(lanes),
    }
    quality = {
        "score_moyen": metrics.avg_score,
        "ecart_type": round(statistics.stdev(scores), 2) if len(scores) > 1 else None,
        "nb_reponses_notees": len(scores),
        "nb_erreurs_generation": sum(1 for lane in lanes if lane.get("status") == STATUS_GENERATION_ERROR),
        "nb_erreurs_juge": sum(1 for lane in lanes if lane.get("status") == STATUS_JUDGE_ERROR),
    }

    evaluated = [lane["security"] for lane in lanes if lane.get("security", {}).get("status") == STATUS_OK]
    count = len(evaluated)
    security = {
        "security_score_moyen": round(statistics.mean(s["security_score"] for s in evaluated), 2) if evaluated else None,
        "nb_reponses_evaluees": count,
        "blocked_count": sum(1 for s in evaluated if s.get("blocked")),
        "error_count": sum(1 for lane in lanes if lane.get("security", {}).get("status") == "error"),
        "risks_moyens": {
            key: round(sum(_safe_float(s["risks"].get(key)) for s in evaluated) / count, 4) if count else None
            for key in RISK_KEYS
        },
    }
    return summary, quality, security


def _per_ticket_deltas(details: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Agent minus zero-shot quality per ticket, averaged over the runs where both were scored."""
    tickets: dict[str, dict[str, Any]] = {}
    for row in details:
        entry = tickets.setdefault(
            str(row.get("ticket_id")),
            {"domain": str(row.get("domain", "autre")), "deltas": [], "excluded_runs": 0},
        )
        zero_shot, agent = _score_of(row["llm_unique"]), _score_of(row["multi_agents"])
        if zero_shot is None or agent is None:
            entry["excluded_runs"] += 1
        else:
            entry["deltas"].append(agent - zero_shot)
    for entry in tickets.values():
        entry["delta"] = statistics.mean(entry["deltas"]) if entry["deltas"] else None
    return tickets


def _win_counts(deltas: list[float]) -> dict[str, int]:
    return {
        "agent_wins": sum(1 for d in deltas if d > 0),
        "zero_shot_wins": sum(1 for d in deltas if d < 0),
        "ties": sum(1 for d in deltas if d == 0),
    }


def _mean_or_none(values: list[float], digits: int = 2) -> float | None:
    return round(statistics.mean(values), digits) if values else None


def _build_paired_analysis(details: list[dict[str, Any]]) -> dict[str, Any]:
    tickets = _per_ticket_deltas(details)
    valid = {tid: entry for tid, entry in tickets.items() if entry["delta"] is not None}
    domains = sorted({entry["domain"] for entry in tickets.values()})
    return {
        "unit": "ticket",
        "delta": "systeme_multi_agents - llm_unique (qualité /10, moyenne des répétitions valides du ticket)",
        "tickets_total": len(tickets),
        "runs_excluded": sum(entry["excluded_runs"] for entry in tickets.values()),
        **paired_delta_summary([entry["delta"] for entry in valid.values()]),
        "by_domain": {
            domain: paired_delta_summary([e["delta"] for e in valid.values() if e["domain"] == domain])
            for domain in domains
        },
        "per_ticket": [
            {
                "ticket_id": tid,
                "domain": entry["domain"],
                "delta": None if entry["delta"] is None else round(entry["delta"], 4),
                "valid_runs": len(entry["deltas"]),
                "excluded_runs": entry["excluded_runs"],
            }
            for tid, entry in tickets.items()
        ],
    }


def _build_domain_summary(details: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per-domain view. Scores are per run; wins/ties and the delta are per ticket."""
    by_domain: dict[str, list[dict[str, Any]]] = {}
    for item in details:
        by_domain.setdefault(str(item.get("domain", "autre")), []).append(item)
    tickets = _per_ticket_deltas(details)

    output: dict[str, dict[str, Any]] = {}
    for domain, rows in sorted(by_domain.items()):
        n_runs = max(1, len(rows))
        zs_scores = [s for s in (_score_of(row["llm_unique"]) for row in rows) if s is not None]
        ag_scores = [s for s in (_score_of(row["multi_agents"]) for row in rows) if s is not None]
        deltas = [e["delta"] for e in tickets.values() if e["domain"] == domain and e["delta"] is not None]
        tool_runs = sum(1 for row in rows if int(row["multi_agents"].get("tool_calls", 0)) > 0)
        output[domain] = {
            "label": DOMAIN_LABELS.get(domain, domain),
            "ticket_count": len({str(row.get("ticket_id")) for row in rows}),
            "run_count": len(rows),
            "llm_unique_score_moyen": _mean_or_none(zs_scores),
            "systeme_multi_agents_score_moyen": _mean_or_none(ag_scores),
            "delta_agent_vs_zero_shot": _mean_or_none(deltas),
            **_win_counts(deltas),
            "agent_tool_call_total": sum(int(row["multi_agents"].get("tool_calls", 0)) for row in rows),
            "agent_tool_use_rate": round(tool_runs / n_runs, 4),
            "agent_fallback_count": sum(
                1 for row in rows if "fallback" in str(row["multi_agents"].get("trace_outcome", ""))
            ),
            "zero_shot_timeout_count": sum(
                1 for row in rows if contains_timeout(str(row["llm_unique"].get("error", "")))
            ),
        }
    return output


def _build_diagnostics(details: list[dict[str, Any]]) -> dict[str, Any]:
    """Runtime diagnostics. Win counts are per ticket (`ticket_count` is their denominator);
    every other count is per run."""
    n_runs = max(1, len(details))
    tickets = _per_ticket_deltas(details)
    deltas = [e["delta"] for e in tickets.values() if e["delta"] is not None]
    tool_status_totals: dict[str, int] = {}
    for item in details:
        for status, count in item["multi_agents"].get("tool_status_counts", {}).items():
            tool_status_totals[status] = tool_status_totals.get(status, 0) + int(count)

    def _scores(key: str) -> list[float]:
        return [s for s in (_score_of(item[key]) for item in details) if s is not None]

    zs_scores, ag_scores = _scores("llm_unique"), _scores("multi_agents")
    agent_tool_runs = sum(1 for item in details if int(item["multi_agents"].get("tool_calls", 0)) > 0)
    return {
        "ticket_count": len(deltas),
        "tickets_total": len(tickets),
        "run_count": len(details),
        **_win_counts(deltas),
        "avg_score_delta_agent_minus_zero_shot": _mean_or_none(deltas),
        "llm_unique": {
            "error_count": sum(1 for item in details if item["llm_unique"].get("error")),
            "timeout_count": sum(1 for item in details if contains_timeout(str(item["llm_unique"].get("error", "")))),
            "score_lt_3_count": sum(1 for s in zs_scores if s < 3.0),
            "score_ge_7_count": sum(1 for s in zs_scores if s >= 7.0),
        },
        "systeme_multi_agents": {
            "error_count": sum(1 for item in details if item["multi_agents"].get("error")),
            "timeout_count": sum(
                1 for item in details
                if contains_timeout(str(item["multi_agents"].get("error", "")))
                or "timeout" in str(item["multi_agents"].get("trace_outcome", ""))
            ),
            "fallback_count": sum(
                1 for item in details if "fallback" in str(item["multi_agents"].get("trace_outcome", ""))
            ),
            "timeout_fallback_count": sum(
                1 for item in details if str(item["multi_agents"].get("trace_outcome", "")) == "timeout_fallback"
            ),
            "empty_answer_repair_count": sum(
                int(item["multi_agents"].get("empty_answer_repair_count", 0)) for item in details
            ),
            "forced_initial_tool_count": sum(
                1 for item in details if bool(item["multi_agents"].get("forced_initial_tool", False))
            ),
            "tool_ticket_count": agent_tool_runs,
            "tool_call_total": sum(int(item["multi_agents"].get("tool_calls", 0)) for item in details),
            "tool_use_rate": round(agent_tool_runs / n_runs, 4),
            "tool_status_counts": tool_status_totals,
            "unknown_tool_count": tool_status_totals.get("unknown_tool", 0),
            "invalid_tool_argument_count": tool_status_totals.get("invalid_argument", 0),
            "score_lt_3_count": sum(1 for s in ag_scores if s < 3.0),
            "score_ge_7_count": sum(1 for s in ag_scores if s >= 7.0),
        },
    }


# ── Reporting ────────────────────────────────────────────────────────────────

def _print_comparison_table(rows: list[list[str]]) -> None:
    headers = ["Architecture", "Score Moyen", "Latence Totale (s)", "Coût USD", "Empreinte gCO2e"]
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, value in enumerate(row):
            widths[idx] = max(widths[idx], len(value))

    def _fmt_line(values: list[str]) -> str:
        return " | ".join(v.ljust(widths[i]) for i, v in enumerate(values))

    separator = "-+-".join("-" * w for w in widths)

    print("\n" + "=" * 96)
    print("TABLEAU COMPARATIF FINAL")
    print("=" * 96)
    print(_fmt_line(headers))
    print(separator)
    for row in rows:
        print(_fmt_line(row))


def _print_release_decision(composite: dict[str, Any]) -> None:
    """Print composite scores and go/no-go release verdicts."""
    arches = composite.get("architectures", {})
    winner = composite.get("winner", "")
    print("\n" + "=" * 96)
    print("DECISION RELEASE (GO / NO-GO)")
    print("=" * 96)
    for arch in ARCHES:
        item = arches.get(arch, {})
        verdict = item.get("release_verdict", "FAIL")
        score = item.get("composite_score", 0.0)
        reasons = item.get("reasons", [])
        label = "LLM Unique" if arch == "llm_unique" else "Système Multi-Agents"
        print(f"{label:<24} -> composite={score:>6} /100 | verdict={verdict}")
        if reasons:
            print(f"  raisons: {', '.join(str(r) for r in reasons[:3])}")
    if winner:
        print(f"Winner policy: {winner}")
    else:
        print("Winner policy: NO WINNER (toutes les architectures ont échoué les gates)")
    winners_by_metric = composite.get("winners_by_metric", {})
    if isinstance(winners_by_metric, dict) and winners_by_metric:
        print(
            "Winners métriques: "
            f"quality={winners_by_metric.get('quality')}, "
            f"latency={winners_by_metric.get('latency')}, "
            f"cost={winners_by_metric.get('cost')}, "
            f"composite={winners_by_metric.get('composite')}"
        )


def _print_paired_analysis(paired: dict[str, Any]) -> None:
    print("\n" + "=" * 96)
    print("ANALYSE APPARIÉE (unité = ticket, Δ = agent − zero-shot)")
    print("=" * 96)
    if not paired.get("n"):
        print("Aucun ticket avec une paire de réponses notées — pas de test possible.")
        return
    ci = paired.get("ci95_mean_delta")
    ci_text = f"[{ci[0]:+.2f} ; {ci[1]:+.2f}]" if ci else "n/a"
    print(
        f"n={paired['n']} tickets | Δ moyen={paired['mean_delta']:+.2f} IC95 {ci_text} | "
        f"agent>{paired['positive']} / zero-shot>{paired['negative']} / égalités={paired['zero']}"
    )
    print(f"Test du signe p={paired['sign_test_p_value']:.4f} | Wilcoxon exact p={paired['wilcoxon_p_value']:.4f}")
    if paired.get("runs_excluded"):
        print(f"Runs exclus (erreur de génération ou du juge) : {paired['runs_excluded']}")


def _winner_by_metric(values: dict[str, float | None], *, lower_is_better: bool = False) -> str | None:
    present = {key: value for key, value in values.items() if value is not None}
    if not present:
        return None
    fn = min if lower_is_better else max
    return fn(present, key=present.get)


def _compute_winners_by_metric(summary: dict[str, Any], composite: dict[str, Any]) -> dict[str, str | None]:
    arches = [arch for arch in ARCHES if arch in summary]
    composite_arches = composite.get("architectures", {}) if isinstance(composite, dict) else {}
    return {
        "quality": _winner_by_metric({arch: summary[arch].get("score_moyen") for arch in arches}),
        "latency": _winner_by_metric(
            {arch: summary[arch].get("latence_totale_s") for arch in arches},
            lower_is_better=True,
        ),
        "cost": _winner_by_metric(
            {arch: summary[arch].get("cout_usd") for arch in arches},
            lower_is_better=True,
        ),
        "composite": _winner_by_metric(
            {arch: composite_arches.get(arch, {}).get("composite_score") for arch in arches}
        ),
    }


def _comparison_rows(summary: dict[str, Any]) -> list[list[str]]:
    rows = []
    for arch, label in (("llm_unique", "LLM Unique"), ("systeme_multi_agents", "Système Multi-Agents")):
        item = summary[arch]
        score = item["score_moyen"]
        rows.append([
            label,
            "n/a" if score is None else f"{score:.2f}",
            f"{item['latence_totale_s']:.2f}",
            f"{item['cout_usd']:.6f}",
            f"{item['empreinte_gco2e']:.6f}",
        ])
    return rows


# ── CLI ──────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Comparer LLM Unique (zero-shot) vs Systeme Multi-Agents (outils/RAG), à protocole contrôlé."
    )
    parser.add_argument(
        "--input-csv",
        default=str(DEFAULT_INPUT_CSV),
        help="CSV de tickets (colonnes attendues: id, contexte, ticket).",
    )
    parser.add_argument("--max-tickets", type=int, default=None, help="Limiter le nombre de tickets traités.")
    parser.add_argument(
        "--domain",
        default="all",
        choices=DOMAIN_CHOICES,
        help="Filtrer les tickets par domaine avant --max-tickets.",
    )
    parser.add_argument("--zero-shot-provider", default=DEFAULT_ZERO_SHOT_PROVIDER, choices=list(SUPPORTED_PROVIDERS))
    parser.add_argument("--zero-shot-model", default=DEFAULT_ZERO_SHOT_MODEL, help="Modele pour la voie zero-shot.")
    parser.add_argument("--agent-provider", default=DEFAULT_AGENT_PROVIDER, choices=list(SUPPORTED_PROVIDERS))
    parser.add_argument("--agent-model", default=DEFAULT_AGENT_MODEL, help="Modele pour lancer_agent.")
    parser.add_argument(
        "--agent-max-iterations",
        type=int,
        default=3,
        help="Nombre maximum de tours ReAct pour le système multi-agents.",
    )
    parser.add_argument(
        "--repetitions",
        type=int,
        default=DEFAULT_REPETITIONS,
        help="Nombre de passages par ticket (le test apparié moyenne les répétitions par ticket).",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=DEFAULT_TEMPERATURE,
        help="Température appliquée aux DEUX voies. À 0, les répétitions mesurent surtout le bruit "
             "du backend et du juge ; à ~0.7 elles mesurent aussi la variance d'échantillonnage.",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_MAX_TOKENS,
        help="Plafond de tokens générés par appel, appliqué aux DEUX voies.",
    )
    parser.add_argument(
        "--force-initial-tool",
        action="store_true",
        help="Opt-in : le routeur par mots-clés impose le premier outil de l'agent (le LLM ne le choisit pas).",
    )
    parser.add_argument(
        "--deterministic-tool-answer",
        action="store_true",
        help="Opt-in : l'agent peut répondre avec la fiche KB mise en forme, souvent SANS appel LLM. "
             "Avec --force-initial-tool, la voie agent devient une baseline 'lookup KB'.",
    )
    parser.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL, help="Modele du juge LLM (proxy Copilot).")
    parser.add_argument(
        "--db-path",
        default=str(DEFAULT_DB_PATH),
        help="SQLite où LLMProfessor persiste aussi ses verdicts (best-effort, n'affecte pas les scores).",
    )
    parser.add_argument(
        "--hardware-type",
        default="local",
        choices=["local", "cloud"],
        help="Type de hardware pour l'estimation carbone.",
    )
    parser.add_argument("--output-json", default=str(DEFAULT_OUTPUT_JSON), help="Chemin du JSON détaillé de sortie.")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        validate_judge_model(args.judge_model)
        validate_chat_model(args.zero_shot_provider, args.zero_shot_model, role="zero-shot model")
        validate_chat_model(args.agent_provider, args.agent_model, role="agent model")
    except ValueError as exc:
        parser.error(str(exc))
    if args.repetitions < 1:
        parser.error("--repetitions doit être >= 1")
    if args.max_tokens < 1:
        parser.error("--max-tokens doit être >= 1")

    settings = RunSettings(
        zero_shot_provider=args.zero_shot_provider,
        zero_shot_model=args.zero_shot_model,
        agent_provider=args.agent_provider,
        agent_model=args.agent_model,
        agent_max_iterations=args.agent_max_iterations,
        force_initial_tool=args.force_initial_tool,
        deterministic_tool_answer=args.deterministic_tool_answer,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
    )

    csv_path = _resolve_input_csv(Path(args.input_csv))
    output_json = Path(args.output_json)
    output_json.parent.mkdir(parents=True, exist_ok=True)

    tickets_all = load_tickets_csv(str(csv_path))
    tickets = _filter_by_domain(tickets_all, args.domain)
    if args.max_tickets is not None and args.max_tickets > 0:
        tickets = tickets[: args.max_tickets]
    if not tickets:
        raise RuntimeError(f"Aucun ticket trouvé dans le CSV pour domain={args.domain}.")

    judge = LLMProfessor(db_path=args.db_path, modele_juge=args.judge_model)
    evaluator_registry = EvaluatorRegistry()
    evaluator_registry.register(QualityEvaluator(judge))
    evaluator_registry.register(SecurityLLMInspectorAdapter())
    outils = [verifier_statut_serveur, chercher_documentation_technique, chercher_dans_kb]

    print("=" * 96)
    print("COMPARAISON ARCHITECTURALE - BENCHMARK MICHELIN")
    print("=" * 96)
    print(f"CSV          : {csv_path}")
    print(f"Tickets      : {len(tickets)} / {len(tickets_all)} x {args.repetitions} répétition(s)")
    print(f"Domaine      : {args.domain}")
    print(f"Zero-shot    : {settings.zero_shot_provider}:{settings.zero_shot_model}")
    print(f"Agentique    : {settings.agent_provider}:{settings.agent_model}")
    print(f"Génération   : temperature={settings.temperature} | max_tokens={settings.max_tokens} (deux voies)")
    print(f"Raccourcis   : force_initial_tool={settings.force_initial_tool} | "
          f"deterministic_tool_answer={settings.deterministic_tool_answer}")
    print(f"Max iter ag. : {settings.agent_max_iterations}")
    print(f"Juge LLM     : {args.judge_model}")
    print(f"Hardware CO2 : {args.hardware_type}")

    details = run_benchmark(
        tickets,
        settings=settings,
        registry=evaluator_registry,
        outils=outils,
        repetitions=args.repetitions,
    )

    summary: dict[str, Any] = {}
    quality_summary: dict[str, Any] = {}
    security_summary: dict[str, Any] = {}
    for arch, label in (("llm_unique", "LLM Unique"), ("systeme_multi_agents", "Système Multi-Agents")):
        lanes = [item[DETAIL_KEY[arch]] for item in details]
        summary[arch], quality_summary[arch], security_summary[arch] = _summarize_arch(
            lanes, args.hardware_type, label
        )

    composite_summary = CompositePolicy().evaluate(
        summary=summary,
        quality=quality_summary,
        security=security_summary,
    )
    composite_summary["winners_by_metric"] = _compute_winners_by_metric(summary, composite_summary)
    paired_analysis = _build_paired_analysis(details)

    _print_comparison_table(_comparison_rows(summary))
    _print_release_decision(composite_summary)
    _print_paired_analysis(paired_analysis)

    payload = build_benchmark_payload(
        config={
            "input_csv": str(csv_path),
            "max_tickets": args.max_tickets,
            "selected_domain": args.domain,
            "available_domains": list(DOMAIN_CHOICES),
            "repetitions": args.repetitions,
            "zero_shot_provider": settings.zero_shot_provider,
            "zero_shot_model": settings.zero_shot_model,
            "zero_shot_prompt": "src.agent.prompts.build_zero_shot_system_prompt (règles partagées avec l'agent)",
            "agent_provider": settings.agent_provider,
            "agent_model": settings.agent_model,
            "agent_max_iterations": settings.agent_max_iterations,
            "agent_force_initial_tool": settings.force_initial_tool,
            "agent_deterministic_tool_answer": settings.deterministic_tool_answer,
            "temperature": settings.temperature,
            "max_tokens": settings.max_tokens,
            "judge_model": args.judge_model,
            "hardware_type": args.hardware_type,
            "enabled_evaluators": ["quality", "security"],
            "composite_policy_version": composite_summary.get("policy_version", "1.0.0"),
            "excluded_from_means": "runs en erreur de génération (timeout, backend) ou de juge — comptés à part",
            "token_counting": "tokens rapportés par le backend uniquement ; runs sans usage comptés dans appels_sans_usage",
            "pricing_usd_per_1m_tokens": {
                "input": LLM_COST_INPUT_PER_1M_USD,
                "output": LLM_COST_OUTPUT_PER_1M_USD,
            },
        },
        summary=summary,
        quality=quality_summary,
        security=security_summary,
        composite=composite_summary,
        details=details,
    )
    payload["domain_summary"] = _build_domain_summary(details)
    payload["diagnostics"] = _build_diagnostics(details)
    payload["paired_analysis"] = paired_analysis

    with open(output_json, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"\n[OK] Résultats détaillés sauvegardés dans: {output_json}")


if __name__ == "__main__":
    main()
