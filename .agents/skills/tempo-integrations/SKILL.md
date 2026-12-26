---
name: tempo-integrations
description: Build secure HA HACS integration, calendar/todo/sensors/conversation/actions, ICS idempotency and connected services writing their own elements through the API. No UI outside Home Assistant.
---

# tempo-integrations

Applique les [règles de Tempo](../../../AGENTS.md) au contrat Home Assistant et au
paquet HACS. Vérifie les fonctionnalités natives de la version de Home Assistant
prise en charge. Réutilise les intégrations et mécanismes existants pour Assist,
les calendriers, les notifications, les tâches et les capteurs lorsqu'ils couvrent
le besoin et les exigences de sécurité.

Garde les mutations métier dans la conversation Assist, la page « Tempo » de Home Assistant et le
formulaire natif des calendriers « Planning » et « Entraînements » (ARCHITECTURE.md §2, #77), et
l'API interne. Préserve
l'affichage passif et la configuration technique dans Home Assistant. Évite les
services intermédiaires sans responsabilité nécessaire. Supprime les
synchronisations redondantes une fois un chemin de référence vérifié.

Vérifie l'idempotence des imports ICS et le périmètre des services connectés
(éléments de leur source, par exemple les séances que coachbox envoie). Traite les
données importées comme des données et protège les identifiants, le contenu personnel
et le contrat de l'API interne.
