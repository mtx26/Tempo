---
name: refactor
description: Execute an approved, behavior-preserving refactoring of Tempo step by step - characterization tests first, one step implemented by the refactorer agent, validation, independent review, metrics before/after, documentation and a local commit per step. Use only when the user asks to carry out an approved refactoring.
argument-hint: "[refactorisation approuvée ou étape]"
---

# refactor

Applique les [règles de Tempo](../../../AGENTS.md), notamment « Refactorisation ». Objet :
$ARGUMENTS

## Préalables (agent principal)

1. Retrouve dans la conversation ou dans ARCHITECTURE.md la cible approuvée et la liste des
   étapes. Sans accord explicite de l'utilisateur sur la cible, arrête-toi et demande-le.
2. Relève l'état Git. Si des fichiers sont déjà modifiés, ne les mélange pas au chantier :
   demande à l'utilisateur s'il faut les committer ou les mettre de côté.
3. Prends la référence de mesure (`metrics --label avant-<sujet>`) si elle n'existe pas.

## Pour chaque étape

1. **Caractérisation** : `tester` identifie les tests qui fixent les comportements de
   l'étape et écrit ceux qui manquent, cas d'échec compris. Ils passent sur le code actuel.
2. **Implémentation** : `refactorer` reçoit l'étape, les critères, les comportements à
   préserver et les tests. Des étapes indépendantes qui touchent des fichiers disjoints
   peuvent tourner en parallèle, chacune avec `isolation: "worktree"` sur un arbre
   committé ; sinon, une étape à la fois.
3. **Validation** : skill `validate` avec la référence de mesure (et le chemin du worktree).
4. **Revue indépendante** : `reviewer` reçoit la référence du diff et les critères, sans le
   raisonnement de l'implémentation. Un verdict `refusé` renvoie l'étape au point 2 avec les
   constats ; un désaccord sur un comportement remonte à l'utilisateur.
5. **Intégration** : relis le diff, intègre le worktree le cas échéant, puis committe
   localement l'étape validée (un commit par étape, message conforme à l'historique).
   Ne pousse pas sans accord.

Un changement de comportement découvert en cours de route sort du chantier : décris-le et
demande une décision.

## Clôture

Mesure finale avec `metrics --compare avant-<sujet>`, mise à jour d'ARCHITECTURE.md (sections de
structure ; le §12 porte l'état réel actuel, réécrit et non complété : il ne change que si cet
état change, et les chiffres avant/après d'une étape vont dans le compte rendu de la tâche ou la
pull request) et de la documentation (README, docs/), puis compte rendu final
selon AGENTS.md : étapes,
mécanismes supprimés ou remplacés, bilan mesuré avant/après, contrôles, décisions et limites.
