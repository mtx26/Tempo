---
name: validate
description: Run and report Tempo's required checks for the current change - Ruff, mypy, pytest on a real PostgreSQL (plus MOTIS or the Home Assistant contract when touched), Alembic upgrade/downgrade for schema changes, import contracts and before/after metrics - and judge behavior preservation for a refactoring. Use before declaring a backend change done, before a commit, or after each refactoring step.
argument-hint: "[périmètre, chemin de worktree ou référence metrics]"
context: fork
agent: tester
background: false
---

# validate

Valide le changement courant selon les [règles de Tempo](../../../AGENTS.md), section
« Changing code ». Précisions de l'appelant : $ARGUMENTS

Ne modifie aucun fichier pendant la validation.

1. **Portée.** Dans le dépôt ou le worktree indiqué, lis `git status --short` et
   `git diff --stat`. Classe les zones touchées : backend, schéma (`db/models.py`,
   `db/alembic`), routage (`transport`), contrat Home Assistant (`api`, catalogue),
   intégration Home Assistant (`custom_components/tempo`, `homeassistant/`), documentation seule.
2. **Base de test.** Si `TEMPO_TEST_DATABASE_URL` est absent, démarre la base jetable de
   docs/development.md en arrière-plan depuis `backend/`
   (`uv run --no-project --python 3.12 --with pgserver python scripts/dev_postgres.py .pgdata`)
   et utilise l'URL affichée. En cas d'échec, poursuis et classe les tests d'intégration
   « non validés ».
3. **Contrôles backend** depuis `backend/`, tous exécutés même après un échec :
   - `uv run ruff format --check .`
   - `uv run ruff check .`
   - `uv run mypy src tests`
   - `uv run pytest -q --cov=tempo` (seuil de 90 % : `fail_under` de `[tool.coverage.report]`)
   - `uv run --group analysis lint-imports`
4. **Selon la portée** : `TEMPO_TEST_MOTIS_URL` pour le routage (le contrat Home Assistant
   s'exécute avec les tests backend), pour un schéma `uv run python -m tempo.db upgrade`, puis
   `downgrade <révision précédente>` et de nouveau `upgrade` sur la base de test (jamais une
   autre base), et pour l'intégration Home Assistant, depuis `homeassistant/`, Ruff
   (`. ../custom_components`), mypy strict et pytest sous Linux ou WSL. Une variable absente rend le contrôle
   « indisponible », jamais « réussi ».
5. **Refactorisation.** Si une référence de mesure est donnée, lance le skill `metrics` avec
   `--compare <référence>`. Vérifie que les tests de caractérisation existaient avant la
   modification et qu'aucun test n'a été affaibli, sauté ou supprimé (`git diff` des tests).

## Rapport

Tableau : contrôle, commande, statut (`réussi`, `échec`, `ignoré`, `indisponible`), résumé
de la sortie. Pour un échec, la sortie utile et le fichier en cause. Conclus par « validé »
uniquement si tous les contrôles requis par la portée ont réussi ; sinon liste ce qui manque.
