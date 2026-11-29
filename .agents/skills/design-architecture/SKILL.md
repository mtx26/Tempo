---
name: design-architecture
description: Design a target architecture or a component replacement for Tempo from audit findings or a stated problem - compared options including the status quo, verified library capabilities, business-rule preservation, adversarial review, then an ADR recorded in ARCHITECTURE.md after user approval and a sequence of reversible refactoring steps. Use when the user asks to design, restructure or replace part of Tempo.
argument-hint: "[problème ou constat d'audit à traiter]"
---

# design-architecture

Applique les [règles de Tempo](../../../AGENTS.md). Sujet : $ARGUMENTS

Aucun code applicatif n'est modifié ici.

1. **Problème.** Énonce le problème en termes vérifiables : constats et mesures (skill
   `metrics`), contrats et données concernés, appelants, contraintes d'ARCHITECTURE.md et
   d'AGENTS.md. Sans constat d'audit, lance d'abord les analyses utiles du skill `audit`
   sur ce seul périmètre.
2. **Options en parallèle.** Dans un seul message :
   - `architect` : deux ou trois options dont le statu quo ;
   - `library-scout` : capacités natives des dépendances verrouillées et candidats externes
     pour le besoin ;
   - `domain-analyst` : registre des règles que toute option doit préserver.
3. **Contre-analyse.** Soumets l'option recommandée à `reviewer` (ou à un agent neuf) comme
   adversaire : hypothèses fragiles, coûts sous-estimés, comportements modifiés, alternative
   plus simple. Ajoute `security` et le spécialiste du domaine si la cible les touche.
4. **Décision.** Présente à l'utilisateur une comparaison : responsabilités, code
   supprimable, migration des données et contrats, risques, réversibilité, exploitation,
   points contestés. Demande son choix ; ne tranche pas une règle métier à sa place.
5. **Après accord.** Consigne la décision au §13 d'ARCHITECTURE.md (contexte, options,
   choix, conséquences) et ajuste les sections de structure. Découpe la migration en étapes
   réversibles avec critères d'acceptation, comportements à préserver et tests de
   caractérisation ; leur exécution relève du skill `refactor`.
