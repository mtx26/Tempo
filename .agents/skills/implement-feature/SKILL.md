---
name: implement-feature
description: Implement an approved Tempo feature end-to-end. Reuse existing mechanisms, simplify architecture, avoid unauthorized decisions, preserve contracts, test and document changes.
---

# implement-feature

Applique les [règles de Tempo](../../../AGENTS.md) pour livrer la fonctionnalité approuvée.

1. Définis les critères d'acceptation, les contrats et les points d'entrée concernés. Identifie les décisions fonctionnelles non définies et demande leur validation avant de les implémenter.

2. Analyse l'ensemble du code concerné, pas uniquement le diff Git. Identifie les mécanismes réutilisables, les responsabilités redondantes et les décisions existantes non justifiées. Vérifie les capacités natives des dépendances et les solutions open source pertinentes.

3. Compare la réutilisation, le remplacement, la simplification et la réécriture de l'existant. Remets en question la nécessité de chaque nouvelle classe, fonction, abstraction, constante ou état. Choisis l'implémentation la plus simple répondant exactement au besoin.

4. Implémente uniquement le nécessaire. Supprime les mécanismes remplacés. N'introduis aucune règle métier, restriction, valeur par défaut ou fonctionnalité supplémentaire sans autorisation.

5. Utilise les skills `review`, `simplify` et `code-simplifier`, lorsqu'ils sont disponibles et pertinents, pour simplifier l'ensemble du code concerné. Préserve les fonctionnalités approuvées, les contrats, les performances et les garanties métier.

6. Vérifie les critères d'acceptation, exécute les contrôles requis (skill `validate`) et actualise la documentation conformément aux règles de Tempo.

7. Présente le bilan des mécanismes réutilisés, supprimés, réécrits et ajoutés, de la complexité avant/après mesurée avec le skill `metrics`, des décisions prises sans instruction explicite et des limitations restantes.