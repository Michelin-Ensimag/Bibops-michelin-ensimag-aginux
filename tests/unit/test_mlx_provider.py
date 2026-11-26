"""Unit tests for the Apple MLX chat provider.

MLX is served via an OpenAI-compatible HTTP server (mlx_lm.server), so the
`mlx` provider reuses the OpenAI client path. The official mlx_lm.server does
NOT enforce response_format/JSON mode, so the maestro must tolerate JSON that
arrives wrapped in prose or ```json fences.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# config — mlx provider is a first-class, validated provider
# ---------------------------------------------------------------------------

class TestMlxConfig:
    def test_normalize_provider_accepts_mlx(self):
        from src.common.config import normalize_provider

        assert normalize_provider("mlx") == "mlx"
        assert normalize_provider("MLX") == "mlx"

    def test_validate_chat_model_accepts_mlx_model(self):
        from src.common.config import SUPPORTED_MLX_MODELS, validate_chat_model

        model = SUPPORTED_MLX_MODELS[0]
        assert validate_chat_model("mlx", model) == ("mlx", model)

    def test_validate_chat_model_rejects_unknown_mlx_model(self):
        from src.common.config import validate_chat_model

        with pytest.raises(ValueError):
            validate_chat_model("mlx", "phi3:latest")

    def test_available_models_for_provider_returns_mlx_models(self):
        from src.common.config import SUPPORTED_MLX_MODELS, available_models_for_provider

        assert available_models_for_provider("mlx") == SUPPORTED_MLX_MODELS

    def test_mistral_7b_is_a_supported_mlx_model(self):
        from src.common.config import SUPPORTED_MLX_MODELS

        assert "mlx-community/Mistral-7B-Instruct-v0.3-4bit" in SUPPORTED_MLX_MODELS


# ---------------------------------------------------------------------------
# llm_clients — get_mlx_client builds an OpenAI client at the MLX server URL
# ---------------------------------------------------------------------------

class TestGetMlxClient:
    def test_constructs_openai_client_with_mlx_url(self, monkeypatch):
        import src.common.llm_clients as llm_clients

        monkeypatch.setattr(llm_clients, "_mlx_client_cache", None, raising=False)
        with patch("src.common.llm_clients.OpenAI") as MockOpenAI:
            llm_clients.get_mlx_client()
        kwargs = MockOpenAI.call_args.kwargs
        assert kwargs["base_url"] == llm_clients.MLX_BASE_URL
        assert kwargs["max_retries"] == 0

    def test_returns_singleton(self, monkeypatch):
        import src.common.llm_clients as llm_clients

        monkeypatch.setattr(llm_clients, "_mlx_client_cache", None, raising=False)
        with patch("src.common.llm_clients.OpenAI") as MockOpenAI:
            MockOpenAI.return_value = MagicMock(name="client")
            c1 = llm_clients.get_mlx_client()
            c2 = llm_clients.get_mlx_client()
        assert c1 is c2
        assert MockOpenAI.call_count == 1


# ---------------------------------------------------------------------------
# chat_models — provider="mlx" dispatches through the MLX OpenAI client
# ---------------------------------------------------------------------------

class TestCallChatModelMlx:
    def _openai_response(self, text="ok", prompt=3, completion=7):
        message = SimpleNamespace(content=text)
        choice = SimpleNamespace(message=message)
        usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion)
        return SimpleNamespace(choices=[choice], usage=usage)

    def test_mlx_provider_calls_mlx_client(self):
        from src.common.chat_models import ChatModelResponse, call_chat_model

        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = self._openai_response("mlx answer")

        with patch("src.common.chat_models.get_mlx_client", return_value=mock_client):
            result = call_chat_model(
                provider="mlx",
                model="mlx-community/Mistral-7B-Instruct-v0.3-4bit",
                messages=[{"role": "user", "content": "hi"}],
                validate=False,
            )
        assert isinstance(result, ChatModelResponse)
        assert result.text == "mlx answer"
        assert result.prompt_tokens == 3
        assert result.completion_tokens == 7

    def test_mlx_provider_does_not_touch_copilot_client(self):
        from src.common.chat_models import call_chat_model

        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = self._openai_response()

        with patch("src.common.chat_models.get_mlx_client", return_value=mock_client), \
             patch("src.common.chat_models.get_copilot_client") as mock_copilot:
            call_chat_model(
                provider="mlx",
                model="mlx-community/Mistral-7B-Instruct-v0.3-4bit",
                messages=[{"role": "user", "content": "hi"}],
                validate=False,
            )
        mock_copilot.assert_not_called()

    # The cached mlx-community Mistral-7B-Instruct-v0.3 chat template raises
    # "Conversation roles must alternate" on a [system, user] conversation, which
    # crashed every zero-shot call of `bench compare-archs` on the default config.
    def test_mlx_folds_system_message_into_first_user_turn(self):
        from src.common.chat_models import call_chat_model

        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = self._openai_response()

        with patch("src.common.chat_models.get_mlx_client", return_value=mock_client):
            call_chat_model(
                provider="mlx",
                model="mlx-community/Mistral-7B-Instruct-v0.3-4bit",
                messages=[{"role": "system", "content": "SYS"}, {"role": "user", "content": "hi"}],
                validate=False,
            )
        sent = mock_client.chat.completions.create.call_args.kwargs["messages"]
        assert sent == [{"role": "user", "content": "SYS\n\nhi"}]

    def test_copilot_keeps_system_message(self):
        from src.common.chat_models import call_chat_model

        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = self._openai_response()

        with patch("src.common.chat_models.get_copilot_client", return_value=mock_client):
            call_chat_model(
                provider="copilot",
                model="gpt-4o",
                messages=[{"role": "system", "content": "SYS"}, {"role": "user", "content": "hi"}],
                validate=False,
            )
        sent = mock_client.chat.completions.create.call_args.kwargs["messages"]
        assert [m["role"] for m in sent] == ["system", "user"]


class TestCallChatModelUsageReporting:
    """Token counts must be real: a backend that omits usage must not look like 0 tokens used."""

    def _call_mlx(self, response):
        from src.common.chat_models import call_chat_model

        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = response
        with patch("src.common.chat_models.get_mlx_client", return_value=mock_client):
            return call_chat_model(
                provider="mlx",
                model="mlx-community/Mistral-7B-Instruct-v0.3-4bit",
                messages=[{"role": "user", "content": "hi"}],
                validate=False,
            )

    def test_usage_reported_when_backend_returns_counts(self):
        message = SimpleNamespace(content="ok")
        usage = SimpleNamespace(prompt_tokens=3, completion_tokens=7)
        result = self._call_mlx(SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage))
        assert result.usage_reported is True

    def test_usage_not_reported_when_backend_omits_counts(self):
        message = SimpleNamespace(content="ok")
        result = self._call_mlx(SimpleNamespace(choices=[SimpleNamespace(message=message)]))
        assert result.usage_reported is False

    def test_ollama_usage_reported_only_with_native_counters(self):
        from src.common.chat_models import call_chat_model

        fake_client = MagicMock()
        fake_client.chat.side_effect = [
            {"message": {"content": "a"}, "prompt_eval_count": 4, "eval_count": 6},
            {"message": {"content": "b"}},
        ]
        with patch("src.common.chat_models.ollama.Client", return_value=fake_client):
            with_counts = call_chat_model(provider="ollama", model="phi3:latest",
                                          messages=[{"role": "user", "content": "x"}], validate=False)
            without_counts = call_chat_model(provider="ollama", model="phi3:latest",
                                             messages=[{"role": "user", "content": "x"}], validate=False)
        assert with_counts.usage_reported is True
        assert without_counts.usage_reported is False


# ---------------------------------------------------------------------------
# maestro — mlx client wiring + JSON-mode-tolerant parsing
# ---------------------------------------------------------------------------

def _fake_llm_client(content: str):
    """OpenAI-shaped client whose completion returns *content*."""
    message = SimpleNamespace(content=content)
    choice = SimpleNamespace(message=message)
    usage = SimpleNamespace(prompt_tokens=1, completion_tokens=2)
    client = MagicMock()
    client.chat.completions.create.return_value = SimpleNamespace(choices=[choice], usage=usage)
    return client


class TestMaestroMlxClient:
    def test_make_client_mlx_returns_mlx_client(self):
        from src.agent import maestro

        sentinel = object()
        with patch("src.agent.maestro.get_mlx_client", return_value=sentinel):
            assert maestro._make_client("mlx") is sentinel


class TestCallLlmJsonTolerance:
    def test_parses_clean_json_object(self):
        from src.agent.maestro import AgentDecision, _call_llm

        client = _fake_llm_client('{"final_answer": "tout est ok"}')
        result = _call_llm(client, "m", [{"role": "user", "content": "x"}], AgentDecision)
        assert result.final_answer == "tout est ok"

    def test_recovers_from_markdown_fenced_json(self):
        # The official mlx_lm.server ignores response_format, so a model may wrap
        # its JSON in prose / ```json fences. The maestro must still parse it.
        from src.agent.maestro import AgentDecision, _call_llm

        content = 'Voici ma decision:\n```json\n{"tool": "verifier_statut_serveur", "argument": "VPN"}\n```'
        client = _fake_llm_client(content)
        result = _call_llm(client, "m", [{"role": "user", "content": "x"}], AgentDecision)
        assert result.tool == "verifier_statut_serveur"
        assert result.argument == "VPN"

    def test_raises_when_no_json_present(self):
        from src.agent.maestro import AgentDecision, _call_llm

        client = _fake_llm_client("désolé, je n'ai aucune sortie structurée ici")
        with pytest.raises(Exception):
            _call_llm(client, "m", [{"role": "user", "content": "x"}], AgentDecision)


# ---------------------------------------------------------------------------
# maestro — Mistral chat-template normalization (mlx path only)
#
# Mistral instruct templates (as served by mlx_lm.server) require a
# conversation that starts with `user` and strictly alternates user/assistant.
# A standalone `system` message or consecutive same-role messages raise
# "Conversation roles must alternate user/assistant/...".
# ---------------------------------------------------------------------------

class TestMistralMessageNormalization:
    def test_folds_leading_system_into_first_user(self):
        from src.agent.maestro import _normalize_messages_for_mistral

        out = _normalize_messages_for_mistral(
            [{"role": "system", "content": "SYS"}, {"role": "user", "content": "hi"}]
        )
        assert out[0]["role"] == "user"
        assert "SYS" in out[0]["content"] and "hi" in out[0]["content"]
        assert all(m["role"] != "system" for m in out)

    def test_collapses_consecutive_user_messages(self):
        from src.agent.maestro import _normalize_messages_for_mistral

        out = _normalize_messages_for_mistral([
            {"role": "system", "content": "S"},
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": "b"},
            {"role": "user", "content": "c"},
            {"role": "user", "content": "d"},
        ])
        assert [m["role"] for m in out] == ["user", "assistant", "user"]
        assert "c" in out[-1]["content"] and "d" in out[-1]["content"]

    def test_promotes_orphan_system_to_user(self):
        from src.agent.maestro import _normalize_messages_for_mistral

        out = _normalize_messages_for_mistral([{"role": "system", "content": "only-sys"}])
        assert out == [{"role": "user", "content": "only-sys"}]

    def test_coerces_unknown_role_to_user(self):
        # Mistral only accepts user/assistant; any other role (e.g. "tool") must be coerced.
        from src.agent.maestro import _normalize_messages_for_mistral

        out = _normalize_messages_for_mistral([
            {"role": "user", "content": "x"},
            {"role": "tool", "content": "y"},
        ])
        assert all(m["role"] in {"user", "assistant"} for m in out)
        assert "y" in out[-1]["content"]

    def test_call_llm_mlx_normalizes_away_system_role(self):
        from src.agent.maestro import AgentDecision, _call_llm

        client = _fake_llm_client('{"final_answer": "ok"}')
        _call_llm(
            client,
            "mlx-community/Mistral-7B-Instruct-v0.3-4bit",
            [{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}],
            AgentDecision,
            provider="mlx",
        )
        sent = client.chat.completions.create.call_args.kwargs["messages"]
        assert sent[0]["role"] == "user"
        assert all(m["role"] != "system" for m in sent)

    def test_call_llm_non_mlx_keeps_system_role(self):
        from src.agent.maestro import AgentDecision, _call_llm

        client = _fake_llm_client('{"final_answer": "ok"}')
        _call_llm(
            client,
            "gpt-4o",
            [{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}],
            AgentDecision,
            provider="copilot",
        )
        sent = client.chat.completions.create.call_args.kwargs["messages"]
        assert sent[0]["role"] == "system"


# ---------------------------------------------------------------------------
# maestro — prose-answer fallback (mlx path only)
#
# The official mlx_lm.server does not enforce the AgentDecision schema, so a
# weaker local model often just answers in prose (sometimes JSON-string-encoded)
# instead of emitting the {tool, argument, final_answer} object. Rather than
# fail the turn, the mlx path treats that prose as the final answer.
# ---------------------------------------------------------------------------

class TestMlxProseFallback:
    def test_bare_json_string_becomes_final_answer(self):
        from src.agent.maestro import AgentDecision, _call_llm

        # A JSON *string* (valid JSON, but not an AgentDecision object).
        client = _fake_llm_client('"Voici la procedure: etape 1, etape 2."')
        result = _call_llm(client, "mlx-community/Mistral-7B-Instruct-v0.3-4bit",
                           [{"role": "user", "content": "x"}], AgentDecision, provider="mlx")
        assert result.tool is None
        assert result.final_answer == "Voici la procedure: etape 1, etape 2."

    def test_plain_prose_becomes_final_answer(self):
        from src.agent.maestro import AgentDecision, _call_llm

        client = _fake_llm_client("Redemarrez le poste puis escaladez au niveau 2.")
        result = _call_llm(client, "mlx-community/Mistral-7B-Instruct-v0.3-4bit",
                           [{"role": "user", "content": "x"}], AgentDecision, provider="mlx")
        assert result.final_answer == "Redemarrez le poste puis escaladez au niveau 2."

    def test_valid_tool_object_still_parsed_not_treated_as_prose(self):
        from src.agent.maestro import AgentDecision, _call_llm

        client = _fake_llm_client('{"tool": "verifier_statut_serveur", "argument": "VPN"}')
        result = _call_llm(client, "mlx-community/Mistral-7B-Instruct-v0.3-4bit",
                           [{"role": "user", "content": "x"}], AgentDecision, provider="mlx")
        assert result.tool == "verifier_statut_serveur"
        assert result.final_answer is None

    def test_non_mlx_provider_still_raises_on_unparseable_prose(self):
        from src.agent.maestro import AgentDecision, _call_llm

        client = _fake_llm_client("just prose, no json at all")
        with pytest.raises(Exception):
            _call_llm(client, "gpt-4o", [{"role": "user", "content": "x"}], AgentDecision, provider="copilot")


# ---------------------------------------------------------------------------
# maestro — key=value decisions (mlx path only)
#
# mlx_lm.server cannot constrain decoding, and Mistral-7B often writes its
# decision as `tool=… / argument=… / final_answer=…` lines instead of JSON.
# Treating that whole reply as prose made the agent show the raw lines to the
# user and never call a tool. The samples below are real replies from the
# 2026-11-26 compare-archs run.
# ---------------------------------------------------------------------------

_MLX_MODEL = "mlx-community/Mistral-7B-Instruct-v0.3-4bit"


def _mlx_decision(content: str):
    from src.agent.maestro import AgentDecision, _call_llm

    return _call_llm(_fake_llm_client(content), _MLX_MODEL, [{"role": "user", "content": "x"}],
                     AgentDecision, provider="mlx")


class TestMlxKeyValueDecisions:
    def test_tool_lines_become_a_tool_call(self):
        result = _mlx_decision(
            "tool=chercher_dans_kb\n"
            "argument=Mon imprimante affiche erreur 404.\n"
            "final_answer=null\n\n"
            "Pour résoudre ce problème, il est recommandé de vérifier les paramètres de votre imprimante."
        )
        assert result.tool == "chercher_dans_kb"
        assert result.argument == "Mon imprimante affiche erreur 404."
        assert result.final_answer is None

    def test_final_answer_line_after_prose_is_the_answer(self):
        result = _mlx_decision(
            "Bonjour,\n\nPour connaître le nombre de jours de congés restants, connectez-vous au portail.\n\n"
            "tool=null\n"
            "final_answer=Vous devez vous connecter au portail personnel de Michelin."
        )
        assert result.tool is None
        assert result.final_answer == "Vous devez vous connecter au portail personnel de Michelin."

    def test_echoed_rules_are_dropped_in_favour_of_the_final_answer(self):
        result = _mlx_decision(
            "1. Lisez le ticket de l'utilisateur.\n"
            "5. Si vous avez assez d'information, retournez tool=null et final_answer=<ma_réponse_en_francais>.\n\n"
            "final_answer: Pour vérifier le statut de votre VPN Cisco, vérifiez votre connexion Internet."
        )
        assert result.tool is None
        assert result.final_answer == "Pour vérifier le statut de votre VPN Cisco, vérifiez votre connexion Internet."

    def test_quoted_values_and_colon_separator(self):
        result = _mlx_decision('tool: "verifier_statut_serveur"\nargument: \'VPN\'')
        assert result.tool == "verifier_statut_serveur"
        assert result.argument == "VPN"

    def test_multiline_final_answer_keeps_its_steps(self):
        result = _mlx_decision("tool=null\nfinal_answer=Essayez ceci :\n1. Redémarrez Outlook.\n2. Vérifiez le réseau.")
        assert result.final_answer == "Essayez ceci :\n1. Redémarrez Outlook.\n2. Vérifiez le réseau."

    def test_key_mentioned_mid_sentence_is_still_prose(self):
        result = _mlx_decision("Le modèle répond tool=null quand il a fini ; redémarrez le poste.")
        assert result.tool is None
        assert result.final_answer == "Le modèle répond tool=null quand il a fini ; redémarrez le poste."

    def test_non_mlx_provider_does_not_parse_key_value_lines(self):
        from src.agent.maestro import AgentDecision, _call_llm

        with pytest.raises(Exception):
            _call_llm(_fake_llm_client("tool=chercher_dans_kb\nargument=VPN"), "gpt-4o",
                      [{"role": "user", "content": "x"}], AgentDecision, provider="copilot")
