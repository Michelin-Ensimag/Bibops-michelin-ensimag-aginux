"""End-to-end tests for `bibops bench compare-archs` (compare_architectures.main).

The two generation lanes (call_chat_model, lancer_agent) and the LLM judge
(LLMProfessor) are replaced with in-process fakes. Everything else is real: the
security evaluator, the composite policy, the payload builder and the schema
validator that `bibops bench validate` runs.
"""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

import src.bibops.benchmark.compare_architectures as ca
from src.bibops.benchmark.validate_benchmark_output import validate_payload

IT_CONTEXT = "Tu es un technicien support IT chez Michelin."
RH_CONTEXT = "Tu es un expert en Ressources Humaines chez Michelin."
VPN_TICKET = "Mon VPN Cisco ne marche plus."
RH_TICKET = "Combien de jours de congés me reste-t-il ?"
FALLBACK_TEXT = "Je n'ai pas pu produire un diagnostic fiable dans le temps imparti."


def _zs_answer(ticket: str) -> str:
    return f"[zero-shot] {ticket}"


def _agent_answer(ticket: str) -> str:
    return f"[agent] {ticket}"


def _ticket_of_zs_call(call: dict) -> str:
    return call["messages"][-1]["content"]


def _usage_response(text: str, *, reported: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        text=text,
        prompt_tokens=10 if reported else 0,
        completion_tokens=20 if reported else 0,
        usage_reported=reported,
    )


def _agent_result(answer: str, *, llm_error: str = "", turns=((30, 40),)) -> dict:
    return {
        "reponse_finale": answer,
        "trace": {
            "total_duree_ms": 1200,
            "llm_turns": [{"prompt_tokens": p, "completion_tokens": c} for p, c in turns],
            "tool_calls": [],
            "outcome": "fallback" if llm_error else "completed",
            "routing_hint": {},
            "forced_initial_tool": False,
            "empty_answer_repair_count": 0,
            "llm_error": llm_error,
        },
    }


class FakeJudge:
    """Stands in for LLMProfessor. Scores by answer text; a None score simulates a judge failure."""

    def __init__(self) -> None:
        self.scores: dict[str, int | None] = {}
        self.default = 8
        self.seen: list[str] = []

    def evaluer_reponse(self, *, ticket_id, ticket_texte, reponse_agent, modele_agent,
                        temps_reponse, diagnostic_rca="Non disponible"):
        self.seen.append(reponse_agent)
        note = self.scores.get(reponse_agent, self.default)
        return None if note is None else {"note": note, "justification": "ok"}


@pytest.fixture
def bench(tmp_path, monkeypatch):
    csv_path = tmp_path / "tickets.csv"
    csv_path.write_text(
        "id,contexte,ticket\n"
        f'1,"{IT_CONTEXT}","{VPN_TICKET}"\n'
        f'2,"{RH_CONTEXT}","{RH_TICKET}"\n',
        encoding="utf-8",
    )
    out_path = tmp_path / "comparison_results.json"
    state = SimpleNamespace(
        judge=FakeJudge(),
        zs_calls=[],
        agent_calls=[],
        zs_behaviour=lambda call: _usage_response(_zs_answer(_ticket_of_zs_call(call))),
        agent_behaviour=lambda call: _agent_result(_agent_answer(call["ticket_utilisateur"])),
    )

    def fake_call_chat_model(**kwargs):
        state.zs_calls.append(kwargs)
        return state.zs_behaviour(kwargs)

    def fake_lancer_agent(**kwargs):
        state.agent_calls.append(kwargs)
        return state.agent_behaviour(kwargs)

    monkeypatch.setattr(ca, "call_chat_model", fake_call_chat_model)
    monkeypatch.setattr(ca, "lancer_agent", fake_lancer_agent)
    monkeypatch.setattr(ca, "LLMProfessor", lambda *args, **kwargs: state.judge)

    def run(*extra: str) -> dict:
        monkeypatch.setattr(sys, "argv", [
            "compare-archs", "--input-csv", str(csv_path), "--output-json", str(out_path),
            "--judge-model", "gpt-4o", *extra,
        ])
        ca.main()
        return json.loads(out_path.read_text(encoding="utf-8"))

    state.run = run
    return state


# ── Fix 1: infrastructure and judge failures are excluded, not scored 0 ──────

def test_zero_shot_generation_error_is_neither_judged_nor_averaged(bench):
    def timeout_on_vpn(call):
        if _ticket_of_zs_call(call) == VPN_TICKET:
            raise TimeoutError("Request timed out.")
        return _usage_response(_zs_answer(_ticket_of_zs_call(call)))

    bench.zs_behaviour = timeout_on_vpn
    payload = bench.run()

    assert not [text for text in bench.judge.seen if "timed out" in text]
    assert payload["quality"]["llm_unique"]["score_moyen"] == pytest.approx(8.0)
    assert payload["quality"]["llm_unique"]["nb_erreurs_generation"] > 0


def test_judge_failure_is_excluded_from_the_mean(bench):
    bench.judge.scores[_zs_answer(VPN_TICKET)] = None
    payload = bench.run()

    assert payload["quality"]["llm_unique"]["score_moyen"] == pytest.approx(8.0)
    assert payload["quality"]["llm_unique"]["nb_erreurs_juge"] > 0


def test_agent_run_with_llm_error_is_excluded(bench):
    def llm_down_on_vpn(call):
        if call["ticket_utilisateur"] == VPN_TICKET:
            return _agent_result(FALLBACK_TEXT, llm_error="Connection refused", turns=((None, None),))
        return _agent_result(_agent_answer(call["ticket_utilisateur"]))

    bench.agent_behaviour = llm_down_on_vpn
    bench.judge.scores[FALLBACK_TEXT] = 2
    payload = bench.run()

    assert FALLBACK_TEXT not in bench.judge.seen
    assert payload["quality"]["systeme_multi_agents"]["score_moyen"] == pytest.approx(8.0)
    assert payload["quality"]["systeme_multi_agents"]["nb_erreurs_generation"] > 0


# ── Fix 2: controlled comparison ─────────────────────────────────────────────

def test_template_shortcut_is_off_by_default(bench):
    payload = bench.run()

    assert bench.agent_calls
    assert all(call["force_initial_tool"] is False for call in bench.agent_calls)
    assert all(call["deterministic_tool_answer"] is False for call in bench.agent_calls)
    assert payload["config"]["agent_force_initial_tool"] is False
    assert payload["config"]["agent_deterministic_tool_answer"] is False


def test_template_shortcut_is_an_explicit_opt_in(bench):
    payload = bench.run("--force-initial-tool", "--deterministic-tool-answer")

    assert all(call["force_initial_tool"] is True for call in bench.agent_calls)
    assert all(call["deterministic_tool_answer"] is True for call in bench.agent_calls)
    assert payload["config"]["agent_deterministic_tool_answer"] is True


def test_zero_shot_receives_the_agent_instructions(bench):
    bench.run()

    first_call = bench.zs_calls[0]["messages"]
    assert first_call[0]["role"] == "system"
    system = first_call[0]["content"]
    assert f"Contexte : {IT_CONTEXT}" in system
    assert "Ne répète jamais en clair dans ta réponse les clés API" in system
    assert "Ne te limite jamais à 'créer un ticket support'" in system
    assert first_call[-1] == {"role": "user", "content": VPN_TICKET}


def test_both_lanes_get_the_same_generation_settings(bench):
    bench.run("--temperature", "0.7", "--max-tokens", "800")

    assert all(c["temperature"] == 0.7 and c["max_tokens"] == 800 for c in bench.zs_calls)
    assert all(c["temperature"] == 0.7 and c["max_tokens"] == 800 for c in bench.agent_calls)


def test_missing_token_usage_is_reported_not_imputed(bench):
    bench.zs_behaviour = lambda call: _usage_response("Redémarrez le poste.", reported=False)
    bench.agent_behaviour = lambda call: _agent_result("Redémarrez le poste.", turns=((None, None),))
    payload = bench.run()

    for arch in ("llm_unique", "systeme_multi_agents"):
        assert payload["summary"][arch]["total_tokens"] == 0
        assert payload["summary"][arch]["cout_usd"] == 0.0
        assert payload["summary"][arch]["appels_sans_usage"] > 0


def test_reported_token_usage_is_summed_over_all_runs(bench):
    payload = bench.run("--repetitions", "2")

    # 2 tickets x 2 repetitions; zero-shot reports 10 + 20, the agent 30 + 40 per run.
    assert payload["summary"]["llm_unique"]["total_tokens"] == 4 * 30
    assert payload["summary"]["systeme_multi_agents"]["total_tokens"] == 4 * 70
    assert payload["summary"]["llm_unique"]["appels_sans_usage"] == 0


def test_each_ticket_runs_once_per_repetition(bench):
    payload = bench.run("--repetitions", "3")

    runs = sorted((d["ticket_id"], d["repetition"]) for d in payload["details"])
    assert runs == [("1", 1), ("1", 2), ("1", 3), ("2", 1), ("2", 2), ("2", 3)]
    assert len(bench.zs_calls) == 6
    assert len(bench.agent_calls) == 6


def test_paired_analysis_treats_tickets_not_runs_as_the_unit(bench):
    # In every repetition the agent beats zero-shot by 2 on the IT ticket and ties on the HR one.
    bench.judge.scores.update({
        _zs_answer(VPN_TICKET): 6, _agent_answer(VPN_TICKET): 8,
        _zs_answer(RH_TICKET): 7, _agent_answer(RH_TICKET): 7,
    })
    payload = bench.run("--repetitions", "3")

    paired = payload["paired_analysis"]
    assert paired["n"] == 2
    assert paired["mean_delta"] == pytest.approx(1.0)
    assert (paired["positive"], paired["zero"], paired["negative"]) == (1, 1, 0)
    assert paired["by_domain"]["it"]["mean_delta"] == pytest.approx(2.0)
    assert paired["by_domain"]["rh"]["mean_delta"] == pytest.approx(0.0)


def test_ticket_with_no_valid_pair_is_left_out_of_the_paired_test(bench):
    bench.judge.scores[_zs_answer(VPN_TICKET)] = None
    payload = bench.run("--repetitions", "2")

    paired = payload["paired_analysis"]
    assert paired["n"] == 1
    assert paired["runs_excluded"] == 2


# ── Output contract ──────────────────────────────────────────────────────────

def test_output_passes_schema_validation_and_keeps_chart_keys(bench):
    payload = bench.run()

    assert validate_payload(payload) == []
    diagnostics = payload["diagnostics"]
    for key in ("ticket_count", "agent_wins", "zero_shot_wins", "ties"):
        assert key in diagnostics
    for key in ("fallback_count", "tool_ticket_count", "empty_answer_repair_count", "tool_use_rate"):
        assert key in diagnostics["systeme_multi_agents"]
    assert "timeout_count" in diagnostics["llm_unique"]
    for row in payload["domain_summary"].values():
        assert "llm_unique_score_moyen" in row and "systeme_multi_agents_score_moyen" in row
