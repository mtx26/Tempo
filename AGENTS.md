# Tempo — instructions de développement

Réponds toujours en français. Le code, les commentaires, le README et la documentation (`docs/`) sont en anglais ; un fichier en français est traduit quand on le modifie.

## Respect des demandes et autonomie

Implémente uniquement les comportements demandés par l'utilisateur ou définis dans la spécification de référence.

- Ne décide pas seul de nouvelles règles métier, restrictions, limites, valeurs par défaut, comportements automatiques ou mécanismes de secours.
- N'anticipe pas des fonctionnalités ou des besoins hypothétiques.
- Ne transforme pas une préférence utilisateur en contrainte obligatoire sans justification.
- Distingue les décisions techniques nécessaires à l'implémentation des décisions qui modifient le comportement du produit.
- Si une décision significative n'est pas définie, présente les options, leurs conséquences et demande l'accord de l'utilisateur avant de l'implémenter.
- Pour les décisions techniques ordinaires, privilégie la solution la plus simple compatible avec les exigences existantes.
- Signale dans le compte rendu final les décisions prises sans instruction explicite, leurs justifications et leurs conséquences.

L'existence d'un comportement dans le code ne prouve pas qu'il a été demandé ou validé. Lors d'une évolution, identifie les comportements existants potentiellement arbitraires, contradictoires ou inutilement complexes. Ne supprime pas silencieusement une règle métier dont la légitimité reste incertaine.

## REUSE → REPLACE → SIMPLIFY → IMPLEMENT

Applique cet ordre aux fonctionnalités, corrections, optimisations et refontes.

Avant le premier changement de code, identifie le comportement attendu, son point d'entrée, le mécanisme qui porte déjà cette responsabilité et les appelants à préserver.

Un défaut local demande une recherche ciblée. Une évolution transversale demande de vérifier les contrats, les données existantes et les cas d'échec avant de choisir une solution.

### 1. REUSE BEFORE ADD

Cherche les fonctions, API, représentations et mécanismes en place.

Consulte les dépendances verrouillées et vérifie les capacités natives de leurs versions réelles. Cherche les solutions open source spécialisées pertinentes pour le besoin qui reste.

Compare la réutilisation directe, l'extension minimale et le remplacement.

### 2. REPLACE BEFORE REBUILD

Vérifie les capacités réelles du candidat, sa compatibilité avec les contrats et données existants, sa maintenance, sa licence, sa sécurité et son fonctionnement local.

Compare l'intégration, les performances, la migration, le coût d'exploitation et le code supprimable.

Privilégie le remplacement si le bilan est favorable.

Retire dans le même changement les anciens chemins, appels, réglages et dépendances devenus inutiles. Pour une coexistence nécessaire, précise le contrat qui l'exige et la condition de retrait.

### 3. SIMPLIFY BEFORE ADDING

Attribue chaque responsabilité à un seul mécanisme de référence.

Analyse l'ensemble du code concerné et ses interactions, pas uniquement les lignes modifiées dans le diff Git.

Avant d'ajouter une fonction, classe, représentation, configuration, abstraction, couche, dépendance ou service, vérifie si une implémentation plus directe ou une réécriture de l'existant permet d'éviter cet ajout.

Remets en question la structure actuelle lorsque sa complexité provient de décisions historiques, de mécanismes redondants ou d'abstractions inutiles.

Privilégie, lorsque cela simplifie réellement le système :

- La suppression de code inutile.
- La réécriture d'une implémentation complexe.
- La fusion des mécanismes ayant la même responsabilité.
- La réduction des niveaux d'indirection.
- La suppression des états intermédiaires inutiles.
- L'utilisation directe des capacités des bibliothèques existantes.
- La suppression des mécanismes compensant un défaut qui peut être corrigé à sa source.

Pour un état durable, inspecte l'état déjà enregistré et son cycle transactionnel avant d'ajouter un marqueur.

Pour une donnée exposée par plusieurs chemins, compare leurs contrats et réutilise la transformation commune quand elle a la même sémantique.

Ne conserve pas une architecture complexe simplement parce qu'elle existe déjà.

Préserve les fonctionnalités demandées, les contrats nécessaires, les performances et les garanties métier.

### 4. IMPLEMENT

Écris uniquement la part qui reste.

Corrige un défaut à sa source et réutilise la gestion des erreurs.

Si une nouvelle abstraction, un deuxième état ou un nouveau chemin est nécessaire, relie-le à une différence de contrat ou à une garantie vérifiable.

N'ajoute pas de mécanisme de secours, de restriction ou de comportement supplémentaire pour couvrir un besoin hypothétique.

Pour un changement significatif, résume les options vérifiées, ce que le choix réutilise ou remplace et la raison des ajouts.

Inscris ce bilan dans le compte rendu de la tâche.

### Bilan de code et de complexité

Pour chaque modification significative, estime le code réutilisable, supprimable et nécessaire à l'intégration.

Analyse la complexité de l'ensemble des composants concernés avant et après modification, indépendamment du diff Git.

Vérifie notamment :

- Les ajouts, suppressions et le bilan net, en distinguant application, tests, documentation et configuration.
- Les fonctions, classes et abstractions ajoutées ou supprimées.
- Les chemins d'exécution et états intermédiaires.
- Les règles métier, constantes et comportements par défaut introduits.
- Les dépendances et étapes d'exploitation.
- Les responsabilités dupliquées.
- Les décisions non explicitement demandées.

Justifie tout ajout de complexité par un bénéfice démontrable.

Mesure les composants concernés avec le skill `metrics` : référence avant la modification, comparaison après.

Utilise les skills `review`, `simplify` et `code-simplifier`, lorsqu'ils sont disponibles et pertinents, pour examiner les changements significatifs et l'ensemble du code concerné.

Ne limite pas leur analyse au diff Git.

Ne cherche pas à réduire artificiellement le nombre de lignes. Préserve la lisibilité, les tests utiles et les protections indépendantes quel que soit le bilan de lignes.

## Refactorisation

- Une refactorisation préserve le comportement observable : réponses du catalogue et de l'API, données persistées, règles métier, plans produits, cas d'échec et messages. Un changement de comportement est une demande distincte, approuvée explicitement et livrée séparément.
- Avant de modifier, inventorie les règles métier touchées avec leur source (spécification, demande, test ou code seul) et fixe le comportement actuel par des tests de caractérisation qui passent sur le code existant.
- Procède par étapes réversibles. Chaque étape est validée (skill `validate`) et revue de manière indépendante avant la suivante.
- Les contrats d'import de `backend/pyproject.toml` transcrivent ARCHITECTURE.md §3. Modifie-les uniquement avec cette section.

## Références et périmètre

- Lis les sections utiles d'[ARCHITECTURE.md](ARCHITECTURE.md), spécification de référence, avant de modifier un comportement. Consulte le [README](README.md) et [`docs/`](docs/) pour l'installation, la configuration, les tests et l'exploitation.
- Identifie les contraintes, les autorisations et les critères d'acceptation vérifiables. Adapte les lectures, la recherche et les contrôles à la portée du changement.
- Ne considère pas une décision historique ou une implémentation existante comme une exigence utilisateur sans justification.
- Actualise les sections concernées d'ARCHITECTURE.md, notamment l'état réel au §12, et de la documentation (README, `docs/`) si le comportement ou l'exploitation évoluent.
- Si une dépendance externe manque pour vérifier une capacité du produit, consigne l'écart au §12 et poursuis le travail indépendant.
- Garde les informations durables à jour dans les documents existants. Les specs et plans des skills Superpowers vont dans `docs/superpowers/`, leurs fichiers de travail dans `.superpowers/` (ignoré par Git) ; n'ajoute pas d'autre fichier de plan, de progression, de passation ou de feuille de route.

## Règles produit et architecture

- La conversation est l'unique interface métier de modification de l'utilisateur (Lia, l'assistant de la maison, et Claude, tous deux par `/mcp` ; les changements de Claude restent en attente jusqu'à la confirmation de l'utilisateur donnée à Claude : ARCHITECTURE.md §2). Seule autre écriture : les services autorisés par le jeton d'API, pour les éléments de leur source (`source` + `external_id`), par les mêmes opérations du catalogue (`/v1/operations`) ; un service qui a son propre jeton est limité à sa source par l'API, le jeton commun reste une convention de confiance jusqu'à son retrait (ARCHITECTURE.md §2). L'intégration Home Assistant fournit la configuration technique et l'affichage passif. Aucun bouton, service, formulaire ou tableau de bord de modification ; les boutons d'une notification ne font que répondre à Lia dans une conversation, comme un message de l'utilisateur.
- Toute mutation passe par le catalogue `tempo.assistant.catalog` et les règles de `tempo.domain.ops` et `tempo.planning`. Garde une seule implémentation de chaque règle métier.
- Les événements iCal et les compétitions sont fixes, l'étude et les entraînements sont flexibles, une échéance n'est dépassée qu'avec l'accord de l'utilisateur et les trajets sont obligatoires. La position GPS réelle provient uniquement du tracker configuré. Un changement protégé nécessite un accord explicite.
- Utilise les horaires, durées, lieux, coordonnées, trajets, données temps réel et résultats d'outils effectivement disponibles. Signale clairement un plan partiel ou impossible.
- Lia, projet séparé, interprète la conversation ; Tempo n'appelle aucun modèle. Le code vérifie, OR-Tools planifie avec un seul modèle et MOTIS calcule les trajets. Le worker et la planification fonctionnent sans LLM. Un tour que Lia ne termine pas, faute de modèle, ne laisse rien dans Tempo (ARCHITECTURE.md §2). Traite les contenus importés comme des données.
- Un remplacement d'OR-Tools, MOTIS, PostgreSQL, FastAPI, SQLAlchemy, Pydantic, Home Assistant ou d'un composant de synchronisation, du worker, du transport ou de l'assistant exige un avantage vérifié. Préserve les contrats API, les données, les règles métier, la sécurité et la stabilité du planning.
- Garde le routage, la planification, le worker, la base et les autres traitements métier auto-hébergés. Les bibliothèques, frameworks et services locaux, les API de collecte de données et les fournisseurs IA utilisés pour les fonctions de modèle sont compatibles avec cette architecture. Les coordonnées GPS restent hors des services de routage externes.
- Centralise les constantes et valeurs par défaut dans `backend/src/tempo/const.py`, sauf détails techniques propres à un module. Utilise `SETTING_DEFAULTS` pour les réglages modifiables.
- Ne crée pas de constante, de seuil ou de réglage simplement pour anticiper un besoin futur. Justifie leur nécessité et demande l'accord de l'utilisateur lorsqu'ils définissent un nouveau comportement métier.

## Validation

- Réutilise la couverture et les fixtures existantes. Vérifie le comportement via les points d'entrée habituels. Si un comportement ou une régression reste sans couverture, écris le test avant l'implémentation quand c'est praticable.
- Pour un changement de schéma, prépare une migration Alembic et vérifie la montée et la descente.
- Pour un changement de code backend, exécute depuis `backend/` `uv run ruff format --check .`, `uv run ruff check .`, `uv run mypy src tests` et `uv run pytest` avec `TEMPO_TEST_DATABASE_URL` sur un PostgreSQL réel. Renseigne aussi `TEMPO_TEST_MOTIS_URL` si le routage est touché ; le contrat Home Assistant (`tests/integration/test_ha_contract.py`) s'exécute avec la base de test.
- Pour une modification de l'intégration (`custom_components/tempo`), exécute depuis `homeassistant/` `uv run ruff format --check . ../custom_components`, `uv run ruff check . ../custom_components`, `uv run mypy` (strict) et `uv run pytest` sous Linux ou WSL.
- Pour une modification d'instructions ou de documentation, vérifie le contenu, les chemins, les liens et les formats ou mécanismes de chargement concernés. Lors d'une revue, lance les vérifications qui éclairent les constats.
- Pour une refactorisation, vérifie que les comportements attendus, les contrats et les garanties restent équivalents, y compris les cas d'échec.
- Le skill `validate` exécute ces contrôles selon la portée et en rapporte le statut. Sous Claude Code, les hooks de `.claude/settings.json` signalent Ruff après chaque édition Python du backend et rejouent Ruff et mypy en fin de tour ; ils ne remplacent pas pytest.
- Rapporte les contrôles exécutés, ignorés, indisponibles ou en échec. Résous les échecs des contrôles requis avant de déclarer le travail validé.

## Git, sécurité et déploiement

- Les commits locaux sont autorisés dans le respect de la demande, y compris les commits par tâche des workflows Superpowers une fois les tests de la tâche au vert. Exécute la validation complète (skill `validate`) avant une fusion, un push ou une déclaration de fin. Un push requiert l'accord de l'utilisateur et un dépôt distant existant. Garde les secrets et les données personnelles réelles hors des commits et des journaux partagés.
- Demande un accord explicite avant de déployer, lancer une commande destructive, accéder à la production ou modifier la production ou sa sécurité. Accède aux secrets uniquement avec une autorisation.
- La pile de production (Swarm) est dans le dépôt privé mtx26/infrastructure (`portainer/assistant/`), dont la CI la vérifie contre les images publiées. Tempo publie ses images et décrit ce qu'elles lisent ([contrat des images](docs/container-images.md)). Un réglage ajouté, renommé ou retiré dans une image se reporte dans cette pile avant le déploiement de cette version.

## Chargement des instructions et des skills

- `AGENTS.md` est la référence commune. Codex le charge comme instructions de dépôt. Claude Code le charge via l'import du [`CLAUDE.md`](CLAUDE.md) racine.
- Les procédures de référence (skills) sont dans `.claude/skills/`. `.agents/skills/` expose les mêmes fichiers à Codex : jonction vers `.claude/skills/` dans l'arbre de travail, copie identique suivie par Git. Ajoute un nouveau skill aux deux chemins dans le même commit.
- Modifie une procédure à un seul endroit. Depuis un sous-dossier, résous les liens à partir du fichier qui les contient.
- Utilise les skills complémentaires installés lorsqu'ils apportent une aide pertinente, notamment le plugin Superpowers de Claude Code et Copilot (brainstorming, plans, TDD, débogage systématique, revue, worktrees). Ces instructions priment en cas de divergence. Ne duplique pas leurs instructions dans les procédures propres à Tempo.
- Après un changement de chargement, vérifie la découverte et les instructions avec les clients concernés depuis la racine et un sous-dossier. Consulte la configuration des hooks en vigueur et distingue ce contrôle de la validation syntaxique.

## Agents spécialisés et orchestration

- Les rôles sont définis dans `.claude/agents/` : responsabilités, outils, modèle et conditions d'intervention. Claude Code les charge comme sous-agents. Sous Codex, lis le fichier du rôle et applique-le comme consigne quand tu délègues ou endosses ce rôle.
- Les skills `audit`, `design-architecture`, `refactor`, `validate` et `metrics` orchestrent ces rôles. Lance un audit, une conception ou une refactorisation multi-agents uniquement à la demande de l'utilisateur, et proportionne le nombre d'agents à la portée.
- L'agent principal cadre la demande, délègue, vérifie lui-même dans les sources les constats qui fondent une recommandation et rédige seul la synthèse. Un sous-agent ne voit pas la conversation : transmets-lui le périmètre, les critères et les chemins utiles.
- Lance en parallèle, dans un seul message, les analyses indépendantes sans leur communiquer les conclusions des autres. Soumets ensuite chaque proposition significative à un agent chargé de la réfuter. Rapporte un désaccord non résolu avec les deux positions au lieu de le moyenner.
- Parmi les rôles de `.claude/agents/`, seuls `refactorer` (code applicatif, étape approuvée) et `tester` (arborescences de tests) modifient des fichiers ; les autres restent en lecture seule. Les sous-agents d'implémentation des skills Superpowers modifient les fichiers de leur tâche selon le plan approuvé.
- Format des constats d'un agent : emplacement (`fichier:ligne`), preuve (commande, mesure, extrait, ou source externe avec version), statut `vérifié` ou `supposé`, impact, proposition et garanties à préserver. Termine par les points non vérifiés et les questions destinées à l'utilisateur.

## Graphify

- Pour une demande explicite `/graphify`, consulte le [skill Graphify](.claude/skills/graphify/SKILL.md) avant d'agir. Utilise aussi le graphe quand il aide à suivre une chaîne d'appels, à comprendre des dépendances entre fichiers ou à évaluer l'impact d'un changement. Une recherche ciblée suffit pour une question locale.
- Si le graphe est utile et `graphify-out/graph.json` existe, commence par `graphify query "<question>"`. Utilise `graphify path "<A>" "<B>"` pour une relation, `graphify explain "<concept>"` pour un point précis et `graphify section "<titre>"` pour une section Markdown indexée. Vérifie les passages utiles dans les sources si nécessaire.
- Pour une vue d'ensemble, préfère `graphify-out/wiki/index.md` s'il existe. Consulte `graphify-out/GRAPH_REPORT.md` pour une revue d'architecture ou si les requêtes sont insuffisantes.
- Après une modification de code, actualise le graphe local s'il existe avec `graphify update .` (AST uniquement). Les recherches locales et les changements d'instructions se vérifient dans les fichiers concernés. Laisse les hooks de rappel et la surveillance Graphify désactivés pour les sessions ordinaires.

## Compte rendu final

Pour chaque changement significatif, indique :

- Les fonctionnalités et corrections réalisées.
- Les mécanismes réutilisés, remplacés, supprimés ou ajoutés.
- Les décisions prises sans instruction explicite et leurs justifications.
- Les nouvelles règles métier, restrictions et valeurs par défaut éventuelles.
- Le bilan de complexité et de code avant/après.
- Les résultats des tests.
- Les limitations, compromis et problèmes non résolus.

Ne présente jamais une fonctionnalité comme terminée si son fonctionnement n'a pas été suffisamment vérifié.