import os
import sqlite3

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../'))
DB_PATH = os.path.join(BASE_DIR, 'data', 'databases', 'bibops.db')

# Reference server statuses read by `verifier_statut_serveur`. The benchmark's
# VPN scenarios depend on the VPN outage row, so a fresh clone must get them too.
SERVEURS_REFERENCE: tuple[tuple[str, str, str], ...] = (
    ("VPN", "HORS LIGNE (Incident 4042)", "2026-02-26"),
    ("CISCO", "EN LIGNE", "2026-02-26"),
    ("OUTLOOK", "EN LIGNE", "2026-02-26"),
    ("IMPRIMANTE", "EN LIGNE", "2026-02-26"),
)

_SCHEMA = """
    CREATE TABLE IF NOT EXISTS serveurs_it (
        nom TEXT PRIMARY KEY,
        statut TEXT,
        derniere_mise_a_jour TEXT
    );
    -- Read and written by LLMProfessor (`bibops eval pending`, judge persistence).
    CREATE TABLE IF NOT EXISTS tickets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        contexte TEXT,
        texte_utilisateur TEXT
    );
    CREATE TABLE IF NOT EXISTS evaluations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id INTEGER,
        modele TEXT,
        reponse_ia TEXT,
        temps_reponse_s REAL,
        note_juge INTEGER,
        justification_juge TEXT,
        FOREIGN KEY(ticket_id) REFERENCES tickets(id)
    );
"""


def initialiser_base_de_donnees():
    print("Création de la base de données BibOps (SQLite)...")
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript(_SCHEMA)
        # OR IGNORE: re-running init never overwrites a locally edited status.
        conn.executemany(
            "INSERT OR IGNORE INTO serveurs_it (nom, statut, derniere_mise_a_jour) VALUES (?, ?, ?)",
            SERVEURS_REFERENCE,
        )
        conn.commit()

    print(f"Base de données prête : {DB_PATH}")


if __name__ == "__main__":
    initialiser_base_de_donnees()
