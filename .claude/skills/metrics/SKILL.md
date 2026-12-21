---
name: metrics
description: Measure the Tempo backend objectively - cyclomatic and cognitive complexity, maintainability, duplication, dead code, declared vs used dependencies, ARCHITECTURE.md import contracts, coupling, churn hotspots and optional branch coverage - and compare with a saved baseline. Use before and after a refactoring, at the start of an audit, or whenever a claim about complexity needs numbers.
argument-hint: "[--label NOM] [--coverage] [--compare NOM]"
---

# metrics

Applique les [règles de Tempo](../../../AGENTS.md). Les mesures sont des indicateurs :
aucun seuil n'est une règle du projet.

## Exécution

Depuis la racine du dépôt (Claude Code ou Codex) :

```bash
uv run --project backend --group analysis python .claude/skills/metrics/scripts/metrics.py $ARGUMENTS
```

- `--label NOM` : écrit dans `.analysis/NOM/` (ignoré par Git), horodatage par défaut.
  Nomme la référence d'un chantier, par exemple `--label avant-planning`.
- `--coverage` : ajoute pytest avec couverture des lignes et branches. Sans
  `TEMPO_TEST_DATABASE_URL`, les tests d'intégration sont ignorés et la couverture est
  partielle (démarrage de PostgreSQL : docs/development.md, « Tests and quality checks »).
- `--compare NOM` : tableau des écarts avec `.analysis/NOM/summary.json` et listes des
  entrées apparues ou disparues.

Le script affiche un résumé ; les sorties brutes de chaque outil restent dans le dossier.

## Indicateurs

| Indicateur | Outil | Lecture |
|---|---|---|
| `sloc`, `cc_*`, `top_cc` | radon `raw`, `cc` | taille et complexité cyclomatique par fonction |
| `mi_not_A_files`, `low_mi` | radon `mi` | fichiers à maintenabilité dégradée |
| `cognitive_*`, `top_cognitive` | complexipy | difficulté de lecture par fonction |
| `duplicated_*`, `top_clones` | jscpd 4.0.5 via `npx` | duplication littérale d'au moins 6 lignes |
| `dead_code` | vulture (60 %) | candidats à confirmer par recherche d'appelants |
| `dependency_findings` | deptry | dépendances inutilisées, manquantes ou transitives importées |
| `import_contracts_*` | import-linter | contrats qui transcrivent ARCHITECTURE.md §3 |
| `package_edges`, `top_fan_*` | grimp | couplage entre paquets et modules (`coupling.json`) |
| `hotspots` | git log 6 mois × CC max | complexité des fichiers les plus modifiés |
| `coverage_*` | pytest-cov | couverture des lignes et des branches |

La duplication de responsabilités (deux mécanismes pour un même besoin) échappe à ces
outils : elle relève de l'analyse des agents `simplifier` et `architect`.

La configuration est dans `backend/pyproject.toml` : groupe `analysis`, sections
`tool.vulture`, `tool.deptry` et `tool.importlinter`. Modifie un contrat d'import uniquement
avec la section d'ARCHITECTURE.md qu'il transcrit.

## Compte rendu

Cite le libellé, le commit et le nombre de fichiers backend modifiés affichés en tête : une
mesure prise sur un arbre modifié n'est pas une mesure du commit. Pour une comparaison,
explique chaque indicateur qui se dégrade.
