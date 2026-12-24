---
name: audit
description: Orchestrate a deep, read-only audit of Tempo or of one scope - measured complexity, architecture, simplification, reusable libraries, business rules and tests - with independent parallel analyses by specialized agents, a contradictory round, then a synthesis verified by the main agent. Use only when the user explicitly asks for an audit, an architecture review or the preparation of a refactoring. Never modifies code.
argument-hint: "[périmètre : tout, paquet, module ou question]"
---

# audit

Applique les [règles de Tempo](../../../AGENTS.md), notamment « Agents and tools ». Périmètre demandé : $ARGUMENTS (tout le backend et le contrat Home
Assistant s'il est vide).

L'audit ne modifie aucun fichier du projet. Seuls `.analysis/` et le graphe local évoluent.

## 0. Cadrage (agent principal)

1. Reformule le périmètre, les questions et ce qui est hors champ. Liste les sections
   d'ARCHITECTURE.md concernées et les points d'entrée (catalogue, API, worker, planification).
2. Note l'état Git : commit et fichiers modifiés. Un arbre modifié par l'utilisateur fait
   partie du constat, jamais de l'audit à corriger.
3. Actualise le graphe s'il existe (`graphify update .`) et prends la référence de mesure :
   skill `metrics` avec `--label audit-<sujet>`, et `--coverage` si une base de test est
   disponible.
4. Choisis les agents selon le périmètre ; une question locale n'exige pas tout l'effectif.

## 1. Analyses indépendantes (en parallèle)

Lance dans un seul message les agents retenus, sans leur transmettre les conclusions des
autres. Chaque consigne donne le périmètre, le dossier de mesure, les questions et le format
de constat ci-dessous.

| Agent | Question |
|---|---|
| `complexity-analyst` | Où se concentre la complexité mesurée et d'où vient-elle ? |
| `architect` | Les responsabilités, couches et contrats sont-ils uniques et cohérents avec ARCHITECTURE.md ? |
| `simplifier` | Que peut-on supprimer, fusionner ou réécrire sans changer le comportement ? |
| `domain-analyst` | Quelles règles le périmètre implémente-t-il, d'où viennent-elles, lesquelles sont douteuses ? |
| `library-scout` | Quels mécanismes maison couvrent un besoin déjà servi par une dépendance verrouillée ou une bibliothèque maintenue ? |
| `tester` | Quels comportements du périmètre ne sont fixés par aucun test ? (lecture seule pendant l'audit) |
| `scheduler`, `transport`, `integrations`, `security` | Selon les paquets touchés |

## 2. Contradiction

Pour chaque proposition significative (suppression, fusion, remplacement, déplacement de
responsabilité), demande une réfutation argumentée, par `SendMessage` à un agent déjà lancé
ou par un nouvel agent :

- `domain-analyst` : quels comportements observables changeraient ?
- `tester` : quels tests le prouveraient, lesquels manquent ?
- `architect` ou le spécialiste du domaine : la cible est-elle cohérente et réversible ?
- `security` pour une nouvelle dépendance ou un flux externe ; `library-scout` pour une
  bibliothèque citée sans preuve.

Une proposition non réfutée reste `supposée` tant que l'agent principal ne l'a pas vérifiée.

## 3. Synthèse (agent principal)

1. Vérifie toi-même dans les sources les constats qui portent une recommandation : ouvre
   `fichier:ligne`, relance la commande ou la mesure.
2. Fusionne les doublons. Classe chaque constat : `confirmé`, `contesté` (avec les deux
   positions) ou `rejeté` (avec la raison).
3. Présente :
   - l'état mesuré (indicateurs clés et points chauds) ;
   - les constats confirmés par gravité et gain, avec preuve ;
   - les règles métier dont la légitimité reste à confirmer et les décisions qui
     appartiennent à l'utilisateur ;
   - une séquence de refactorisations en étapes réversibles, chacune avec critères
     d'acceptation, comportements à préserver et tests à écrire ;
   - les désaccords non résolus et les limites de l'audit (contrôles indisponibles).
4. Livre la synthèse dans la conversation. Une décision retenue par l'utilisateur rejoint
   ARCHITECTURE.md par le skill `design-architecture` ou `refactor` ; sa mise en œuvre peut
   suivre les skills Superpowers `brainstorming` et `writing-plans` (`docs/superpowers/`).

## Format d'un constat

Chaque constat donne : emplacement (`fichier:ligne`), preuve (commande, mesure, extrait, ou
source externe avec sa version), statut `vérifié` ou `supposé`, impact, proposition et
garanties à préserver. Il se termine par les points non vérifiés et les questions pour
l'utilisateur.
