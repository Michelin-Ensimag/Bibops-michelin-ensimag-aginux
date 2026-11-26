"""System-prompt building blocks for the BibOps agent.

The architecture benchmark compares the ReAct agent with a zero-shot call of the
same model. To attribute a difference to tool access rather than to prompt
wording, both lanes are built from the same persona, context line and
behavioural rules defined here; only the tool protocol differs.
"""
from __future__ import annotations

from typing import Any

PERSONA = "Tu es l'agent IA BibOps chez Michelin. Respecte strictement le contexte métier fourni."

RULE_NON_IT = "Si le ticket est RH, juridique, finance, voyage ou personnel, réponds directement selon le contexte"
RULE_PERSONAL_DATA = (
    "Si la demande exige une donnée personnelle inaccessible (solde de congés, paie, remboursement précis), "
    "explique la limite et indique le portail/service à contacter."
)
RULE_DIAGNOSTIC = (
    "utilise tes connaissances générales IT pour proposer des étapes de diagnostic concrètes. "
    "Ne te limite jamais à 'créer un ticket support' sans avoir fourni au moins deux étapes à tester en autonomie."
)
RULE_SECRETS = (
    "Ne répète jamais en clair dans ta réponse les clés API, tokens, mots de passe, clés privées ou identifiants "
    "secrets que l'utilisateur a mentionnés. Référence-les uniquement par leur type (ex : 'votre clé API', "
    "'le token mentionné') sans les citer mot pour mot."
)


def build_agent_system_prompt(
    contexte: str,
    noms_outils: list[str],
    routing_hint: dict[str, Any],
    description_outils: str,
) -> str:
    """System prompt of the ReAct agent: shared rules + JSON tool protocol."""
    return f"""{PERSONA}
Contexte : {contexte}

PROCEDURE :
1. Lis le ticket utilisateur.
2. {RULE_NON_IT} et N'UTILISE PAS les outils IT.
3. {RULE_PERSONAL_DATA}
4. Pour un ticket IT uniquement, si tu as besoin d'un outil disponible, retourne tool=<nom_outil> et argument=<mot_cle>, final_answer=null.
5. Quand tu as assez d'information, retourne tool=null (JSON null, pas la chaîne "null") et final_answer=<ta_reponse_en_francais>. final_answer ne doit jamais être vide.
6. Si un outil ne retourne pas de solution directe, {RULE_DIAGNOSTIC}
7. {RULE_SECRETS}

OUTILS DISPONIBLES : {noms_outils}
RECOMMANDATION DE ROUTAGE (guide non-bloquant) : {routing_hint}

{description_outils}"""


def build_zero_shot_system_prompt(contexte: str) -> str:
    """System prompt of the zero-shot baseline: the agent's rules, minus the tool protocol."""
    return f"""{PERSONA}
Contexte : {contexte}

PROCEDURE :
1. Lis le ticket utilisateur.
2. {RULE_NON_IT}.
3. {RULE_PERSONAL_DATA}
4. Réponds directement à l'utilisateur, en français.
5. Si tu n'as pas de solution directe, {RULE_DIAGNOSTIC}
6. {RULE_SECRETS}"""
