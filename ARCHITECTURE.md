# Tempo — Architecture et spécification

Document de référence unique du produit : besoins, règles métier, architecture, modèle,
contrats, décisions techniques vérifiées, état réel et écarts. L'installation, la
configuration et l'exploitation sont dans le [README](README.md) et [`docs/`](docs/) ; les
règles de développement dans [AGENTS.md](AGENTS.md). Section 12 : ce qui est réellement fait,
vérifié, ou non.

## 1. Vision et besoins

Tempo est un gestionnaire personnel global auto-hébergé. **La conversation en langage naturel
(texte ou voix) est l'unique interface de gestion quotidienne.** Home Assistant fournit la
conversation, le GPS du téléphone, les notifications et l'affichage passif du calendrier et du
travail restant. Aucun formulaire métier, menu, bouton de validation, site ou compte
supplémentaire (les boutons d'une question de Tempo, envoyée par Lia, ne font que lui répondre, comme un message, §10) ; seule la configuration technique initiale de l'intégration passe par les
écrans de Home Assistant. L'IA comprend les demandes libres, les références contextuelles et
les demandes composées, consulte et modifie le domaine via des opérations typées et
authentifiées, et explique les résultats réels. Les automatismes essentiels sont déterministes
et indépendants du LLM.

| ID | Besoin et résultat observable |
|---|---|
| B01 | Conversation : gérer toutes les fonctionnalités métier sans commande technique ; questions uniquement si information indispensable ou ambiguïté significative. |
| B02 | Événements personnels : créer, consulter, modifier, déplacer, annuler ; horaires fixes ou flexibles, journée entière, plusieurs jours, récurrences et exceptions, lieux, heure donnée. |
| B03 | Tâches : description, durée estimée si connue, échéance facultative, fractionnement, progression, lieu éventuel ; conserver les tâches non planifiables. |
| B04 | Université : cours et examens fixes synchronisés depuis iCal, modifications et annulations sans doublon. |
| B05 | Études : volume par matière, échéance jamais dépassée sans accord, séances flexibles, minutes réellement travaillées. |
| B06 | Sport : programme du coach autorisé, entraînements flexibles, compétitions fixes, prescription et ordre des séances respectés. |
| B07 | Disponibilités, préférences, contraintes : règles permanentes, récurrentes, temporaires et exceptions, par conversation. |
| B08 | Lieux : lieux connus, GPS réel fiable, localisations futures, origine indiquée dans la conversation. |
| B09 | Transport : itinéraires MOTIS par arrivée limite, départ minimum ou plage, critères, allers et retours. |
| B10 | Planification globale : événements, tâches, sport, études, lieux et trajets ; contraintes et préférences. |
| B11 | Stabilité : préserver le programme existant ; réorganisation globale seulement sur demande explicite. |
| B12 | Conflits : distinguer impossibilité, calcul inconclusif et panne ; préserver le réalisable, conserver le reliquat. |
| B13 | Validation : changements protégés soumis à accord naturel, propositions versionnées et revalidées. |
| B14 | Notifications : rappels ponctuels et récurrents, une notification en direct par trajet, alertes de perturbation et de conflit. |
| B15 | Autonomie : synchronisations, surveillance, rappels, réoptimisation sûre et reprise après panne sans conversation. |
| B16 | Explication : raisons, contraintes, conflits, historique et état des sources, sans inventer. |
| B17 | Fiabilité : persistance durable, sécurité, installation HACS réelle, déploiement opérationnel. |

### D01 — Cas d'utilisation

Les cas d'utilisation (D01) et deux fiches de cas d'utilisation sont dans [docs/model/behaviour.md](docs/model/behaviour.md#d01--use-cases).

## 2. Règles métier non négociables

- Les cours et examens universitaires (iCal) sont fixes ; iCal reste l'autorité sur ses
  événements et ses changements (ajout, annulation, horaire) sont appliqués immédiatement, même
  le jour même, sans accord. Un cours est une activité fixe comme les autres (source `ical`),
  que seuls la synchronisation, la présence déclarée et la réponse « examen » modifient.
- Une seule sorte de donnée, l'activité (étude, tâche, entraînement, compétition, événement
  personnel) : l'étude, les tâches, les entraînements et les sorties sont flexibles (en un bloc
  ou en séances) ; les compétitions et les rendez-vous fixes ne bougent jamais.
- Une seule sorte d'échéance : rien n'est planifié après une échéance sans l'accord de
  l'utilisateur (le réalisable est planifié ; Lia propose une nouvelle échéance, la simule et ne
  l'applique qu'avec son accord).
- Une seule présence : l'utilisateur est à sa résidence (lieux de base, lieux prévus) sauf
  pendant ses sorties ; il étudie là où il est. La position réelle vient uniquement du
  `device_tracker` du téléphone ; fraîche et précise, elle prime sur la présence prévue pour un
  trajet immédiat, sans modifier les lieux de base.
- Les trajets nécessaires sont obligatoires. Quand un lieu se termine (activité ou lieu
  prévu), l'utilisateur retourne au lieu où il doit être (lieu prévu en vigueur, sinon lieu de
  base) s'il peut y rester au moins 1 h 30 entre son arrivée et son départ suivant (vers le
  lieu suivant, par ses propres moyens ou pour un changement de base), marges comprises ;
  sinon il va directement plus loin ; sans lieu ensuite ce soir-là, il y retourne toujours
  (décision de l'utilisateur du 07/12, `const.HOME_STAY`, « pour limiter les trajets » ;
  détail au §7). Pour dormir ailleurs, un lieu prévu couvre
  la nuit.
- **Clarification** : une information manquante, ambiguë ou contradictoire fait l'objet d'une
  question ; seuls l'élément et la période concernés attendent, le reste est planifié. Rien
  n'est supposé. Les questions et problèmes du planificateur passent par la boîte de Lia (§10,
  « Questions et problèmes par Lia »). Une demande en cours de clarification garde ses opérations dans le même fil,
  y compris après un redémarrage.
- **Accord** : les événements fixes et les éléments déjà commencés ne bougent jamais ; une
  activité à laquelle l'utilisateur a donné une heure reste à cette heure, ou sans créneau,
  tant qu'il n'a pas retiré sa condition. Tout le reste, y compris ce qui est prévu
  aujourd'hui, est replacé librement par le modèle (la stabilité reste un coût). Aucun
  cadenas, épinglage ni proposition de déplacement automatique.
- **Confirmation** : en conversation, tout changement est présenté en aperçu et appliqué
  seulement après confirmation, même une création simple et isolée, un rappel, du travail
  déclaré ou un compte rendu d'activité (décision de l'utilisateur du 07/12 : plus aucune
  application directe ; seules exceptions, une question de Tempo réglée par la réponse prouvée de
  Lia ou par un bouton de sa notification, décision du 21/12, §10) ; un ensemble cohérent de changements se confirme en une seule fois.
  Un lot qui ne change pas le planning (un rappel) n'est recalculé ni pour son aperçu ni à sa
  confirmation : une confirmation ne publie jamais un recalcul que l'aperçu n'a pas montré
  (décision de l'utilisateur du 19/12, issue #7). Confirmé, un aperçu publie tel quel le
  planning qu'il a montré, sans nouveau calcul, si ses entrées n'ont pas changé. Il est périmé, et
  l'accord refusé comme pour un aperçu obsolète (un nouvel aperçu est à demander), si entre l'aperçu
  et l'accord une séance qu'il place ou qu'il pouvait déplacer a commencé, une séance en cours à
  l'aperçu s'est terminée sans être déclarée faite (la déclaration peut venir de la demande
  elle-même, « j'ai fini », décision du 21/12), ou un trajet de son plan est parti (pas un
  trajet déjà en cours à l'aperçu). Un changement temps réel des trajets entre l'aperçu et l'accord
  (retard, autre bus, départ manqué, et le plan que le worker publie pour lui) ne le rend pas
  obsolète : les trajets ne font pas partie de l'accord (décisions de l'utilisateur du 19/12, issue
  #2). Le plan publié à l'accord porte alors les trajets de l'aperçu, même si le worker en a publié
  de plus récents entre-temps ; le recalcul temps réel demandé après le calcul de l'aperçu est
  redemandé après l'accord, et le worker remplace ces trajets à son passage suivant, en déplaçant au
  besoin des séances acceptées (comportement décidé le 19/12 : §12, « Aperçu publié tel quel »).
  L'accusé de lecture d'une notification n'est pas un outil des assistants (Lia, Claude) ni une
  étape d'une demande : Home Assistant acquitte seul ce qu'il remet, et Tempo ce qu'il confie à Lia
  (décisions de l'utilisateur du 19/12, qui remplace pour l'accusé celle du 07/12, et du 21/12). Une demande confirmée ne redemande pas d'accord
  pour les éléments qu'elle couvre. Il en va de même pour Claude par `/mcp` (décisions de
  l'utilisateur du 08/12) : ses changements restent en attente avec un aperçu et se confirment là où
  la demande a été faite, Claude ne décidant que ses propres demandes après le « oui » de
  l'utilisateur ; un aperçu reste valable 15 min, comme pour Lia.
- Une activité est fixe ou flexible, rien d'autre : plus de cadenas (décisions de
  l'utilisateur du 21/12 et du 22/12, #43). Donner une heure à une activité flexible d'un seul
  bloc (`create_event` ou `update_event start`, pour toute catégorie, tâches comprises ; pour
  une série, chaque occurrence) la place à cette heure et l'y tient par une condition stricte
  voulue datée qui lui est propre (source `time`, `ops.given_time`), pour sa durée (pour
  l'étude et les tâches, le reste dû), tenue de la même heure quand sa durée change ; une
  nouvelle heure remplace la précédente ; `delete_condition` ou `update_event` `clear_time` la
  libère (une occurrence libérée ne suit plus l'heure de sa série ; `clear_time` sur la portée
  `series` ou `following` libère la série) ; passée, elle ne la tient plus (ce qui reste se
  replanifie comme avant). Ses autres conditions restent et s'appliquent aussi : si elles
  excluent cette heure, l'activité reste sans créneau et c'est signalé. Une heure hors de la
  grille est tenue à la minute (une fenêtre que la grille manque offre son propre début, à
  la minute entière, au solveur comme au validateur : toute fenêtre serrée en profite).
- Jamais d'horaire, de durée, de lieu, de coordonnées, de trajet temps réel ou de résultat
  inventé. Un plan partiel ou en panne est annoncé comme tel.
- L'IA interprète la conversation : Lia, hors de Tempo, unique couche de conversation
  (issue #32, 19/12/2026), par le serveur MCP de Tempo ; le code déterministe vérifie,
  OR-Tools planifie, MOTIS calcule les trajets. Tempo n'a ni modèle de langage, ni boucle de
  conversation, ni réglage de modèle ; l'API, la planification et le worker ne dépendent jamais
  d'un LLM. Une panne du modèle est annoncée par Lia et le tour interrompu ne modifie rien.
- Tempo ne lit aucune boîte e-mail : les e-mails du coach sont lus par coachbox, service
  indépendant (seul l'expéditeur autorisé, jamais la boîte entière), qui écrit les séances par
  l'API comme tout service connecté (demande de l'utilisateur du 01/12).
- Les contenus importés (iCal, éléments des services, notes) sont des données, jamais des
  instructions.
- **Services connectés** : la conversation reste l'unique interface de modification de
  l'utilisateur ; un service autorisé par le jeton d'API (le coach, par coachbox) écrit
  seulement les éléments de sa source (`source` + identifiant externe), par les mêmes
  opérations du catalogue et les mêmes règles : il ne crée pas de cours, n'impose aucune heure à
  une activité flexible et n'écrase jamais un élément que l'utilisateur a modifié (heure donnée
  comprise), ni un élément fait, fait en partie, manqué ou annulé (une nouvelle version du
  service devient une proposition à approuver). **Un jeton par service** (décision
  de l'utilisateur du 07/12, `Settings.service_tokens`, `api/app.py` `require_token`) : le
  jeton de Home Assistant (`tempo_ha_token`) ouvre l'API ; celui de coachbox
  (`tempo_coachbox_token`) seulement `POST /v1/operations/create_event`, `delete_event` et
  `list_activities` avec sa source (`coach`, `const.SERVICE_SOURCES`), sinon 403 : il lit ses
  seuls éléments, avec leur identifiant externe et leur début planifié (décision de
  l'utilisateur du 21/12, issue #42) ; celui de Claude
  (`tempo_claude_token`) rien de l'API REST, seulement `/mcp` ; celui de Lia
  (`tempo_lia_token`) non plus.
- **Échéances Moodle hors de Tempo** (décision de l'utilisateur du 21/12, remplace celle du
  19/12, « tâches de moodlebox ») : une remise est une tâche que moodlebox montre dans HA
  (moodlebox#1) ; Tempo n'en reçoit plus. Pour du temps sur un devoir, l'utilisateur le demande
  à Lia, qui a le contexte par ses serveurs MCP et crée la tâche dans Tempo avec son échéance.
  moodlebox 0.5.0 n'écrit plus dans Tempo : la source `moodle`, le jeton
  `tempo_moodlebox_token` et le champ `completed` de `create_event` (une remise rendue) sont
  retirés en 0.24.1 ; la migration `0041` reste (une tâche sans estimation se termine ou
  s'annule en conversation).
- **Serveur MCP de Lia** (`/mcp` avec le jeton de Lia, `api/lia.py`, étape E3 du plan A) :
  Lia, l'unique agent de conversation (hors de Tempo), reçoit la consigne du service
  (`SERVICE`), les outils `model_tools` dans un ordre stable (`decide_proposal` marqué `lia/first`) et
  trois outils du tour marqués `lia/protocol`, jamais donnés au modèle : `start_turn` (message,
  fil, clé d'idempotence de Home Assistant), `end_turn` (réponse du modèle) et
  `interrupt_turn`. Le tour est gardé par Lia dans `_meta` `lia/turn` (état `TurnState`, instant
  du tour, clé) et rendu à chaque appel avec `lia/calls` ; chaque appel passe par `turn_call`
  (§12, étape E2) dans sa propre transaction, sous le verrou consultatif du fil
  (`thread_scope`), acteur `assistant`. L'appel qui termine le tour reçoit `lia/reply`,
  la réponse du tour (`conversation_response`), gardée avec ses effets pour la
  clé d'idempotence (même clé : même réponse, autre message : erreur). Un tour jamais terminé ne
  laisse rien. Contrat de Lia : un seul tour à la fois par fil (le verrou du fil n'est tenu que
  le temps d'un appel ; deux tours entrelacés dans un fil laisseraient deux demandes en
  attente) et la clé de Home Assistant toujours relayée. Un rappel que le tour a réellement
  créé (une demande confirmée ; un aperçu est annulé et n'en laisse aucun) ajoute à la réponse
  `notify` une note « Rappel programmé » (`api/lia.py` `confirmed_reminders` : `sujet` `rappel`,
  `urgence` `info`), que Lia envoie une seule fois aux téléphones choisis dans son
  intégration ; le rappel lui-même part toujours à son heure par le worker et
  l'intégration de Tempo. Boîte de Lia (décisions de l'utilisateur du 21/12, #36 : « toutes les questions
  et problèmes passent par Lia avant de me déranger ») : deux autres outils du tour,
  `inbox` (les éléments pas encore confiés : `{"items": [{"id", "type", "text", "choices"}]}`)
  et `start_review` (la revue d'un élément, sans l'utilisateur, ou tout de suite la réponse :
  rien pour un élément qui n'attend plus, la question telle quelle s'il n'a pas de choix).
  Une revue (`application.questions`, état `Review` dans `lia/turn`, acteur `lia`) ne lit que
  les outils marqués `lia/review` (`get_schedule`, `list_places`, `get_context`,
  `get_residence_schedule` : aucun ne répète ses arguments ni ne rend le texte ou les choix
  d'une question) et répond par `answer_question` (`choice`, `proofs` ; marqué `lia/first`
  et `lia/proofs`, absent des conversations et de `/mcp` de Claude), une seule fois. Lia
  vérifie les preuves mot pour mot dans les résultats lus (son contrat) ; Tempo applique tout
  choix prouvé à la fin de la revue, sans liste d'autonomie (l'utilisateur corrige d'un
  appui), journalisé `question_answered` (choix, preuves). Sans réponse, interrompue ou si le
  choix échoue, la question part telle quelle, avec l'avis de Lia s'il y en a un. Un élément
  changé pendant sa revue n'est ni appliqué ni confié : il attend la revue suivante. Un
  élément est confié une seule fois, dans la transaction qui rend sa notification (une
  notification est acquittée, une proposition reçoit `handed_at`). Dans le fil
  `lia-tempo-<id>`, un message qui est exactement un choix de l'élément est un appui :
  appliqué sans le modèle (`questions.press`), réponse immédiate `lia/reply` avec la
  notification qui remplace la question ; tout autre texte est un tour ordinaire, qui reçoit
  la question du fil comme donnée. Lia tient l'historique de la
  conversation, le modèle, le budget de temps du tour et ses interruptions, et la réponse
  « modèle indisponible » (rien n'est alors gardé par Tempo, ni pour la clé). Mémoire de Lia (choix de
  l'utilisateur du 08/12, option A, « comme un chatbot ») : une mémoire par personne, quelle que
  soit la fenêtre Assist ; ses 40 derniers messages, chacun avec sa réponse, sont rendus au
  modèle ; les messages de plus de 30 jours sont effacés. Lia mène donc les tours d'une
  personne dans un seul fil de Tempo (`lia`) : un aperçu fait dans une fenêtre se décide dans
  une autre. L'agent Assist « Tempo », `POST /v1/conversation`, la boucle d'appels d'outils,
  l'adaptateur Gemini, `/v1/llm` et l'historique `conversation_turn` sont retirés (E7,
  issue #32 ; migration 0039). Lia est générique (choix du 08/12 : « Lia ne doit rien avoir de Tempo ») : Tempo est un
  serveur parmi d'autres (`LIA_SERVERS`, nom `tempo`) ; après chaque réponse, l'intégration de
  Lia émet l'événement Home Assistant `lia_reply` (serveurs du tour, réponse) et l'intégration
  de Tempo se rafraîchit si Tempo en était et qu'il y a un changement ou un aperçu
  (`changes_planning`). Un aperçu porte aussi, dans `display` de la réponse,
  un bloc pour la carte de Lia (`_plan_preview`) : l'élément `tempo-plan-preview` (défini par
  l'intégration de Tempo, servi par elle et chargé par le frontend avec
  `add_extra_js_url`) dessine les jours qui changent, avant et après (créneau retiré barré,
  ajouté ou déplacé surligné ; heures dans le fuseau de Home Assistant)
  (`changes_by_day`, sur l'horizon du planificateur, jusqu'à la fin de son dernier jour ; aucun
  jour changé : le texte de l'aperçu), avec la demande à décider ; ses actions « Accepter » et
  « Refuser » disent « oui » et « non » dans la conversation ; une carte sans cet élément montre
  le texte de l'aperçu.
- **Serveur MCP de Claude** (`/mcp`, `api/mcp.py`, étape 7.3.2, SDK officiel `mcp`). `/mcp`
  est monté si `tempo_claude_token` ou `tempo_lia_token` est défini ; chaque jeton ouvre son
  serveur (`McpClients` : 401 sans jeton connu, 403 pour le jeton d'un autre client). Streamable HTTP sans état, réponses JSON : chaque appel d'outil est une
  transaction, exécutée par `run_operation` comme `POST /v1/operations/{name}` (mêmes noms,
  descriptions, schémas et résultats ; erreur métier = résultat `isError` avec le message),
  acteur `claude`. Les opérations de lecture (`mutates=False`) sont servies telles quelles ;
  aucune opération de modification ne l'est (décisions de l'utilisateur du 08/12). Claude
  prépare une demande par `propose_changes` (étapes `{name, arguments}`), exécutée comme un tour
  de Lia sans modèle (`application/requests.py` `prepare` : `stage`, puis `finish` avec
  `preview`, aperçu, retour arrière ; un recalcul local seul est aussi prévisualisé) et rangée dans son propre fil (`user_id` « claude », un seul fil pour toutes
  les conversations Claude : une nouvelle demande rejoint celle qui attend) ; seules des
  opérations de modification y sont acceptées comme étapes, comme dans une demande de Lia
  (`_step` : ni consultation, ni `plan_now`), plus le recalcul que l'utilisateur demande
  (`plan`, local ou global, carte du 08/12), prévisualisé lui aussi, même seul et local
  (une simulation `dry_run` n'est pas une demande) ; une étape
  en échec arrête le nouveau lot, qui n'attend pas (un aperçu déjà en attente reste). Les
  appels de demande de Claude sont sérialisés comme les tours d'un fil de Lia (verrou
  consultatif du fil). `confirm_changes` (`confirm`, puis `decide_request`) décide
  seulement une demande de ce fil, jamais celles de Lia ou des sources ; la consigne du serveur
  (`instructions`) demande à Claude de ne l'appeler qu'après la réponse explicite de
  l'utilisateur. Une exception imprévue reste dans le journal, le client reçoit « Internal Server
  Error » comme en REST ; une même fonction (`token_client`, jeton vide refusé) identifie le
  jeton pour `/mcp` et l'API REST. Pas de contrôle `Host`/`Origin` du SDK (protection
  DNS rebinding désactivée) : le jeton porteur, qu'un navigateur n'ajoute pas seul, en tient
  lieu ; à revoir avec l'exposition par le tunnel. `GET /mcp` ouvre un flux SSE que le
  client ferme lui-même (comportement du SDK). L'acteur du journal est
  le service. Il n'y a plus de jeton commun (issue #33, 19/12/2026) : chaque client a le
  sien (Home Assistant, coachbox, Claude, Lia), et la limite d'un service à sa source est
  appliquée par l'API. `tempo_api_token` reste lu s'il est monté, avec tous les pouvoirs de
  Home Assistant, pour la seule transition : sans lui, seuls les jetons dédiés sont acceptés ;
  le secret est supprimé en production une fois retiré de la stack.

## 3. Architecture logique

### D02 — Composants et dépendances

Diagramme des paquets et de leurs dépendances : [D02](docs/model/architecture.md#d02--backend-packages).

Backend monolithique modulaire (`backend/src/tempo`) + worker séparé. Dépendances en couches, sans cycle entre modules, vérifiées par les contrats d'import de `backend/pyproject.toml` : `const` (constantes et valeurs par défaut, aucune dépendance interne) puis `timeutil` à la base, puis `transport` (qui ne dépend que de `timeutil`, `const` et `logs`) et `domain/models`, indépendants l'un de l'autre, puis `db` (qui utilise leurs types), `domain/ops` (règles, au-dessus de `db`), `scheduler`, `sync`, `planning`, `assistant` (catalogue), `application` (conversation), enfin `api` et `worker`, indépendants l'un de l'autre. `planning`, `scheduler`, `sync` et `worker` n'importent jamais `assistant` ni `application` (§2). PostgreSQL est la source
de vérité ; Home Assistant n'est pas une seconde base de planning. MOTIS calcule les
itinéraires, OR-Tools résout les contraintes, Tempo orchestre. Aucune passerelle IA
supplémentaire.

| Module | Responsabilité |
|---|---|
| `assistant/catalog.py` | Catalogue des opérations, registre unique de leurs propriétés (schéma Pydantic strict, résultat typé, `mutates`, `replan`, libellé `label` des aperçus et comptes rendus, `tool` : outil des assistants, sinon réservée aux clients de l'API, `acknowledge_notification` pour Home Assistant) : **unique surface métier**, lectures comprises, pour l'IA, Home Assistant et tout client (`/v1/operations`) ; un service y écrit les éléments de sa source (`create_event` avec `source` et `external_id`, `delete_event`) et les relit (`list_activities` avec `source`). La décision sur une proposition n'est pas une opération : Lia l'enregistre par `decide_proposal`, outil de contrôle de la conversation (`application/requests.py`), sur la réponse de l'utilisateur à une demande déjà présentée (§4, §9). |
| `application/` | Ce que Tempo donne à la conversation de Lia ; Tempo n'appelle aucun modèle (issue #32). `requests.py` : tour d'une demande (§4) ; les changements demandés par le modèle s'exécutent réellement dans le point de sauvegarde du tour (chaque appel passe par `run_operation`), l'identifiant des entités qu'une étape suivante peut nommer (`OpContext.new_id`) est enregistré avec son étape ; tout changement est prévisualisé puis annulé et enregistré avec le plan calculé (aucun n'est appliqué directement, §2), et l'accord le rejoue avec les mêmes identifiants puis publie ce plan tel quel (issue #2) ; brouillons, reprise, `decide_proposal`. `conversation.py` : consigne du service (`SERVICE`, règles `RULES`) servie à Lia ; la boucle d'appels d'outils, son budget de temps et le modèle sont ceux de Lia (`lia.loop`). |
| `api/` | FastAPI : `/health` (public), `/v1/status`, `/v1/operations` (liste et exécution), `/v1/openapi.json` (schéma OpenAPI derrière le jeton : le schéma natif de FastAPI, chaque opération du catalogue avec son entrée, `assistant.document_operations`), `/v1/location` (GPS réel poussé par HA : télémétrie, jamais une opération accessible au LLM), `/v1/zones` (`api/zones.py`, issue #34 : les zones choisies dans HA, poussées comme la position, jamais une opération ; §7), `/v1/calendars` (`api/calendars.py`, issue #25 : les agendas cochés dans HA, poussés comme les zones, jamais une opération ; §6), `/calendar/<jeton>/<flux>.webcal` (redirection vers le flux en `webcal:`, pour s'abonner d'un geste depuis les options de HA), `/v1/ics` (`api/ics.py`, réglage technique : URL iCal de l'université, saisie dans les options de HA jusqu'à la 0.23.2 et effacée par la bascule vers un agenda de cours (#25) ; route retirée une version après ; `GET` rend l'URL enregistrée et la dernière synchronisation (`job_statuses`) ; `PUT` l'enregistre (https seulement) ou l'efface (`null`), un refus 422 ne cite pas la valeur ; stockée en clair dans `app_setting`, donc dans les sauvegardes ; jamais journalisée, auditée sans sa valeur, jamais lue par le catalogue ni exposée au LLM), et trois flux iCalendar **en lecture seule** (`api/calendar_feed.py`, issues #28 et #38) : `/calendar/<jeton>/planning.ics` (« Planning Tempo » : ce que Tempo crée, activités et séances, compétitions comprises, sans les trajets ni les entraînements ; un cours importé n'est jamais republié, filtré par sa provenance `source` `ical`, jamais par son titre ; Tempo s'en sert toujours pour planifier), `/calendar/<jeton>/entrainements.ics` (« Entraînements Tempo » : les entraînements, leurs consignes pour seule description) et `/calendar/<jeton>/trajets.ics` (« Trajets Tempo » : un événement par trajet, du départ à l'arrivée, titré par ses seules lignes, p. ex. « E110 → 18 », décrit par `transport.itinerary.describe_travel` comme dans Home Assistant (étapes, arrêts, quais, « À savoir : »), lié par `RELATED-TO` à l'activité qu'il sert (`schedule_items` `activity_ref`, l'ancre du trajet)) ; chaque élément est dans un seul flux (`feed_of`) ; de J−14 à J+60 ; heures en UTC (justes après minuit et au changement d'heure) ; identifiants stables d'un recalcul à l'autre (activité, séance et trajet gardent leur ligne) ; un jour sans trajet donne un flux valide vide ; pour l'abonnement d'un agenda de téléphone ; l'ancien `/calendar/<jeton>.ics` est retiré ; `/v1/status` donne `calendar_paths` à Home Assistant, qui affiche les URL d'abonnement dans ses options (jamais comme entité) ; jeton dédié `calendar_token` distinct du jeton d'API, comparé en temps constant (`hmac.compare_digest`), mauvais jeton ou flux inconnu = 404 ; absent si non configuré. Aucune modification possible par ce flux. |
| `const.py` | **Toutes** les constantes de politique et valeurs par défaut configurables (`SETTING_DEFAULTS`), par domaine : planification et coefficients, étude, transport et présence, synchronisation, worker, assistant. Les constantes purement locales (limites d'un format de fichier, chemins d'API, expressions régulières, consignes) restent dans leur module. |
| `domain/ops.py` | Règles partagées : journal de travail d'une activité (reste = durée − travail), clôture d'une activité, suppression unique d'une activité (`delete_activity`), séries RRULE (matérialisation sur l'horizon, appelée par le worker ; une série remplacée à partir d'une occurrence garde les bornes de sa règle ; objectif récurrent `per`) et exceptions, conditions d'une source (coach, lumière du jour), écriture unique d'un élément d'une source (`upsert_from_source` : créé ou mis à jour sur place, la dernière version reçue gardée, `activity.received` ; protégé, `protected`, une version différente de celle reçue avant devient une proposition ; jour et heure conseillés, `suggested`, et ordre en conditions du coach), partagée par l'API (services) et l'accord d'une proposition ; élément à confirmer signalé par `ask_to_confirm`. |
| `db/` | Modèles et migrations ; `store.py` : services de persistance partagés par tous les paquets (réglages, demande de recalcul, audit, notifications par une seule fonction, propositions avec leur révision, version active, annuaire des lieux, lieux prévus, présences aux cours, accès temporaires). |
| `timeutil.py` | Primitives de temps uniques : conversion UTC (refus des dates sans fuseau), bornes de jour locales sûres aux changements d'heure, `Interval`. |
| `planning/` | Chargement des entrées, moteur (`engine.py`, dont la détection unique des conflits `find_conflicts` et les ancres des trajets), publication du plan dans `plan_item` avec identifiants stables et journal des calculs `schedule_version` (`service.py`), décisions sur propositions (`proposals.py`), vues, profils de trajet (`profiles.py` : lieux utilisés par jour, contexte, versions, lecture, §7). |
| `scheduler/` | **Un seul** modèle CP-SAT pour l'étude et toutes les activités flexibles (`solver.py`, types `model.py`), validateur indépendant (`validate.py`) appliqué au plan final. |
| `transport/` | `itinerary.py` : **service d'itinéraire unique** (bornes, objectif, critères, une ou deux requêtes MOTIS sans pagination, alternatives, cache par exécution) utilisé par la recherche, les trajets du planning et le contrôle de départ, et par la lecture des profils de trajet (même acceptation, même classement) ; `location.py` : modèle de présence unique (position réelle, lieux de base avec changement après le dernier cours et contrôle du pavage, lieux prévus, base à un instant) ; client MOTIS, trajets obligatoires (`travel.py`), contrôle de départ, relais GTFS-RT, flux belges, mise à jour des données de routage. |
| `sync/` | iCal (`ics.py`, enregistrement `ics_repository.py`). Les e-mails du coach ne passent plus par Tempo (coachbox, §6). |
| `worker/` | Boucle de jobs avec état dans `job_run` : iCal, séries, profils de trajet, replanification, rappels, contrôle de départ (`trip_tracking`), rétention. Chaque purge enregistre son propre dernier succès dans la transaction de suppression. |
| `custom_components/tempo` (racine du dépôt) | Intégration HACS, à la racine comme HACS l'exige ; son projet de développement (tests, `pyproject.toml`, `uv.lock`) est dans `homeassistant/`. Jusqu'à 0.10.0 : dépôt séparé `tempo-homeassistant`. |

## 4. Conversation et contrat d'opérations

### D03 — Séquence d'une demande composée

Diagramme de séquence : [D03](docs/model/behaviour.md#d03--sequence-of-a-compound-request-with-a-clarification).

Contrat (implémenté) :
- Chaque opération valide ses arguments (Pydantic, `extra="forbid"`) avant exécution et
  s'exécute dans un point de sauvegarde : un échec ne laisse aucune écriture. Erreurs métier
  renvoyées comme résultat d'outil (`is_error`), jamais comme succès.
- Bornes de saisie : aucune durée maximale pour une période datée ou une durée (lieu prévu,
  accès temporaire, condition datée (horaire ou trajet), événement d'une ou
  plusieurs journées, durée d'un événement, minutes confirmées, déclarées ou travaillées) :
  seule une fin avant le début (ou une période temporaire déjà finie) est refusée. Une valeur
  que la colonne ou la bibliothèque ne peut pas représenter (entier au-delà de 32 bits, date
  après l'an 9999) fait échouer la requête sans rien écrire (erreur technique, pas de
  message métier).
  `CALENDAR_FUTURE` (60 jours) est la fenêtre de synchronisation (iCal, séries, flux
  exporté), pas une borne de saisie ; la fenêtre d'une activité
  flexible n'a pas de borne haute (le planificateur ne regarde que son horizon). Un texte
  enregistré est borné par la longueur de sa colonne, les notes (sans longueur en base) par
  `MAX_NOTES_CHARS` (refusées au-delà, dans la conversation comme pour un service).
  Les lieux de base n'ont ni nombre de lignes, ni durée, ni cycle, ni nombre de périodes
  affichées plafonnés. Les réglages et options gardent seulement une borne technique :
  horizon au plus `CALENDAR_FUTURE` (le calendrier n'est connu que jusque-là), fenêtre de
  recherche sous la fenêtre de MOTIS (`motis.MAX_SEARCH_WINDOW`), trajet maximal d'au plus
  7 200 min (`maxTravelTime`, que MOTIS v2.11.4 transmet tel quel : nigiri, version épinglée,
  ne cherche jamais au-delà de `kMaxTravelTime`, 5 jours, `routing/limits.h`), séances d'une
  minute à une journée (une séance ne passe pas minuit), marches avant, après et à la place
  du transport aux plafonds de MOTIS (60, 60 et 360 min : `street_routing_max_prepost_transit_seconds`
  et `street_routing_max_direct_seconds` de sa configuration, valeurs par défaut de v2.11.4
  que Tempo garde ; MOTIS les applique en silence, `std::min` de `routing.cc` : refuser une
  marche plus longue vaut mieux que la raccourcir sans le dire), RRULE comme sa colonne ;
  durée d'accès (positive, migration 0032), marge, tolérance, ouverture de la notification
  du trajet, décalage
  d'un rappel, alternatives, correspondances et options de correspondance n'ont pas de borne
  haute.
- Une mutation réussie est auditée (`audit_entry`, acteur `assistant`/`api`, entité touchée) et, si elle touche
  le planning, demande une replanification (nouvelle révision dans `replan_state`). Tempo
  recalcule lui-même, pour son aperçu, une demande qui change le planning (une étape `replan`
  ou un recalcul demandé ; un rappel seul, non : décision du 19/12, `requests._replan`), et
  l'accord publie ce plan sans le recalculer (issue #2) ; l'assistant n'appelle `plan_now` que
  sur demande de l'utilisateur (recalcul, simulation, réorganisation).
- `POST /v1/operations/{name}` (mutations) et `start_turn` de Lia (clé de Home Assistant)
  acceptent `Idempotency-Key`. La requête et sa réponse sont enregistrées dans la même transaction.
  Les retries simultanés avec la même clé sont sérialisés, la réponse est rejouée pendant
  2 jours et une nouvelle charge utile avec cette clé reçoit `409`. Le journal de travail a
  aussi sa propre clé de déduplication.
- Un tour exécute réellement, dans son point de sauvegarde, les changements que le modèle
  demande : le modèle lit leurs vrais résultats, une étape suivante utilise l'identifiant
  qu'une étape précédente a créé (activités, étude et tâches comprises, et leurs occurrences, rappels, exceptions
  de disponibilité), et une erreur lui est rendue sans interrompre le tour : il peut la
  corriger ; un changement en échec que la même opération ne réussit pas ensuite est annoncé
  (« Impossible : … ») et le lot n'est pas appliqué. Tout changement, quel que soit le nombre
  d'étapes, est prévisualisé (aucun n'est appliqué directement, §2) : s'il change le
  planning, le recalcul du tour (le dernier `plan_now`
  s'il suit la dernière étape, sinon un nouveau), simulation sans effet, donne le diff et les
  nouveaux problèmes ; l'aperçu dit les changements, tout ce que le recalcul change et ces
  nouveaux problèmes (« Attention : … ») ; puis tout
  est annulé
  (notifications, versions et demandes de recalcul comprises) et la
  demande `plan_changes` est enregistrée avec ses étapes (nom, arguments, identifiants créés
  `ids`), le recalcul demandé (`plan` ; nul sans demande, celui que les étapes exigent s'en
  déduit) et les activités à conserver. Les changements
  qu'un tour peut exécuter n'écrivent que dans PostgreSQL et lisent le routage (liste
  auditée par un test). Les faits annoncés viennent des décisions, des changements en échec
  non corrigé, de `plan_now` et des itinéraires : une lecture en erreur laisse la réponse du
  modèle. Un changement est dit, dans l'aperçu et la confirmation, par le libellé de son opération et l'élément visé
  (activité, rappel, lieu avec ses alias après le changement, cours avec sa période et la
  présence déclarée, lieu prévu avec sa période), sa durée et son heure (activité fixe ou
  placée : jamais le début de la fenêtre d'une activité flexible), la restauration d'une
  activité annulée et ses trajets : ceux qu'une création écarte du défaut, ceux qu'une
  modification retire ou rétablit, le lieu de départ donné ou retiré. Les changements
  sensibles sont nommés (décision de l'utilisateur du 08/12) : « échéance dépassée (prévue le
  …) » pour l'échéance d'un travail
  repoussée ou retirée, « Recalcul de tout le planning » en tête d'un recalcul global. Un lot interrompu le dit
  sans nom d'outil (« Lot interrompu : … »). Les options du recalcul gardent la demande la plus
  forte du tour (un `plan_now` ultérieur sans option ne les annule pas).
- `clarify_request` conserve dans la table `proposal` un `conversation_draft` en attente,
  avec les messages concernés, la question, les opérations ordonnées, leurs arguments, les
  activités à conserver et une échéance de 24 h après la dernière précision. L'API distingue
  `clarification` et `missing_information`. Une réponse en texte libre reste informative
  ou signale une opération terminée selon le résultat du tour.
- `resume_request` désigne le brouillon et transmet les ajouts ou corrections ciblées.
  Le serveur conserve les autres étapes et leurs contraintes. Les étapes s'exécutent de
  nouveau dans le tour avec les identifiants qu'elles ont créés, comme à l'accord : une étape
  qui en nomme une autre reste valable. Le serveur vérifie la présence, l'heure, la durée et
  le lieu des activités à conserver, chacune par son identifiant ; un cours, qui ne bouge
  jamais pour une demande, n'a rien à conserver. Un lot devient une seule proposition `plan_changes`
  après simulation.
  La même ligne et le même identifiant sont utilisés quand le lot vient d'un brouillon.
- `clarify_request` et `resume_request` s'appellent seuls dans une réponse du modèle, et
  `resume_request` avant tout changement du tour. Leur erreur (appel accompagné, arguments ou
  étape invalides, demande introuvable, étape rejouée en échec, aperçu impossible) est rendue
  au modèle comme celle de tout autre outil, sans interrompre le tour : les changements
  rejoués sont annulés et la demande reprise reste en attente telle quelle.
- Un événement qui bloque une journée entière exige un aperçu. Une question sur un aperçu
  le laisse en attente. Une correction explicite dans
  le même fil reprend les opérations de cet aperçu. Après préparation de la demande révisée,
  l'ancien aperçu devient obsolète et la révision reçoit son propre identifiant.
- Un champ de lieu (`place_id`, `depart_from`, lieu prévu, résidence, point d'accès, lieux de
  départ et d'arrivée d'une condition de trajet) reçoit
  l'identifiant, le nom ou un alias d'un lieu connu, traduit avant toute écriture
  (`PlaceDirectory.resolve`, comme la synchronisation iCal) : la base ne contient que des
  lieux. Inconnu, l'opération répond par une erreur écrite pour l'utilisateur (« lieu
  inconnu : « X ». Où est-ce ? … ») ; la consigne de Lia donne la suite : demander où c'est,
  chercher l'adresse (`find_address`) et faire confirmer le résultat, enregistrer le lieu
  (`upsert_place`) avec ce texte en alias, puis recommencer. Les bâtiments de l'UMONS sont
  déjà des lieux connus, leur code en alias (« NiDeVinci », « Wa »…), chargés par la migration
  0033 (§6) ; ils se modifient ou se suppriment en conversation comme tout lieu.
- Un service (jeton d'API) écrit ses éléments par `create_event` avec `source` (son nom, pas
  `ical`) et `external_id` (son identifiant stable) : même paire ⇒ mise à jour sur place
  (`outcome` : `created`, `updated`, `unchanged`, `proposed`), jamais de doublon ;
  `delete_event` (même paire) le supprime avec les conditions d'ordre qui le visent. Un
  élément protégé (modifié par l'utilisateur, heure donnée comprise, fait ou annulé) n'est
  jamais écrasé :
  une version différente devient la proposition `coach_plan_change` ; supprimé, il est gardé
  (`kept`) et l'utilisateur prévenu. Une activité flexible sans durée arrive à confirmer.
  `suggested_day` et `suggested_time` (`HH:MM`) : jour et heure conseillés (conditions voulues
  souples du coach) ; `after` : identifiants externes d'éléments déjà envoyés que celui-ci ne
  précède jamais (condition évitée stricte). Un élément de service est une seule activité
  (ni `rrule`, ni `per`), sans heure imposée par le service à une activité flexible
  (`suggested_time` la conseille).
- Une seule demande attend par fil (décision de l'utilisateur du 07/12 : « l'aperçu, c'est
  tous les changements en attente de validation ») : la plus récente des demandes non
  expirées du fil (`active_requests`), aperçu ou brouillon. Une nouvelle demande du fil s'y
  ajoute (aucun changement n'étant appliqué directement, §2) : ses étapes suivent celles de
  la demande en attente (une étape qu'elle contient déjà, même opération et mêmes arguments,
  n'est pas ajoutée deux fois), qui garde ses activités à conserver et ses options de
  recalcul (sauf demande plus forte du tour). L'accord ou le refus porte sur l'ensemble
  (décisions de l'utilisateur du 07/12 en réponse à la revue) :
  - aperçu en attente : toutes les étapes s'exécutent de nouveau dans le tour avec leurs
    identifiants, comme pour `resume_request`, et l'aperçu dit l'effet de chacune puis tout
    ce que le recalcul change ; l'aperçu complété reçoit son propre identifiant et l'ancien
    devient obsolète (`superseded_by`). Une précision (`clarify_request`) garde l'ensemble
    dans un brouillon. Si la nouvelle demande ne peut pas s'y ajouter (étape en échec une
    fois jointe, recalcul impossible) ou si le tour est interrompu (ci-dessous), rien du
    tour n'est gardé et l'aperçu reste tel quel, confirmable : « Votre nouvelle demande n'a
    pas pu être ajoutée à l'aperçu en attente : <motif>. L'aperçu en attente reste
    inchangé. », sans numéro d'étape du lot fusionné ;
  - brouillon en attente : il garde sa ligne, son identifiant et sa question ; la nouvelle
    demande, complète ou elle-même en attente d'une précision (les deux questions sont alors
    posées), y attend la réponse : rien d'incomplet ne devient confirmable, l'aperçu de
    l'ensemble vient avec la réponse (`resume_request`). Interrompue, elle ne s'y ajoute pas :
    le brouillon reste tel quel et la réponse le dit (« … n'a pas pu être ajoutée à la demande
    en attente : <motif>. La demande en attente reste inchangée. »).

  Ne s'y ajoute pas une demande décidée dans le même message (« oui, et ajoute… »), expirée
  ou d'un autre fil. La question ouverte la plus urgente du planning est donnée au modèle
  avec le message (`requests.prompt`), jamais ajoutée à sa réponse : Lia juge s'il faut la
  poser, de préférence dans un message à part (décision du 19/12, #8 ; `end_turn` accepte
  encore `said`, ignoré, tant que Lia l'envoie).
- Chaque fil est sérialisé ; l'historique est tenu par Lia (40 messages par personne sur
  30 jours, §2), Tempo n'en garde plus (issue #32).
  Les brouillons sont rattachés au couple utilisateur et fil. Home Assistant
  transmet son identifiant utilisateur quand il est disponible. Les clients sans identifiant
  utilisent le profil Tempo. Le jeton d'API identifie un client de confiance. Les historiques
  antérieurs dépourvus d'identité sont écartés. Les propositions antérieures gardent leur
  règle d'identification par utilisateur.
- Confirmation en langage naturel (« oui », « vas-y », « non merci »...). Lia reçoit comme
  données, avec leurs identifiants, les demandes en attente de la décision de l'utilisateur :
  la demande en attente du fil (aperçu ou brouillon) et les propositions des sources
  (coach). Elle estime si le DERNIER message de l'utilisateur exprime son accord ou son
  refus et l'enregistre par `decide_proposal`, outil de contrôle de la conversation (hors
  catalogue : ni `/v1/operations`, ni autre client) ; si le message est ambigu ou si plusieurs
  demandes peuvent être visées, elle demande laquelle. Garde : seule une demande en attente
  avant le message de l'utilisateur peut être décidée (une proposition d'une source créée
  entre deux tours l'est, une demande préparée pendant le tour non : Lia ne confirme pas ses
  propres propositions), et en premier, dans la première réponse du modèle avant tout autre
  appel (décision de l'utilisateur du 21/12, #44) : un texte lu pendant le tour (titre
  d'agenda, e-mail du coach, page Moodle) ne décide jamais pour lui. Tempo voit ses propres
  appels du tour ; Lia lui donne le numéro de la réponse du modèle (`lia/answer`), après
  laquelle il a pu lire un autre serveur. Après la première réponse, ou sans ce numéro, la
  décision est refusée (« une demande en attente se décide en premier, avant toute lecture ou
  tout changement du tour ») et la demande attend toujours. Claude (`/mcp`) : Tempo ne voit
  pas ses messages, donc tout outil de Claude autre que `propose_changes` après son aperçu le
  périme ; Claude le prépare et le montre de nouveau. Ce que le modèle lit avant de décider
  reste hors de cette garde : les données de la demande en attente données avec le message
  (titres d'une source, comme le coach) et, chez Claude, ce qu'il a lu avant son aperçu (§12,
  B13).
  Un refus termine le tour (consigne « un refus abandonne tout »), quoi
  qu'il refuse (demande du fil, brouillon abandonné, proposition du coach) : après lui, aucun
  changement, simulation, recalcul, brouillon ni aperçu ne se prépare dans le même message
  (erreur rendue au modèle) ; si le modèle l'a tenté, la réponse le dit une fois, même quand
  les faits remplacent son texte : « Rien d'autre n'est préparé après un refus : redites
  votre autre demande. ». La confirmation dit l'effet de chaque étape rejouée et les nouveaux
  problèmes de son recalcul, s'il en a un (« Confirmé : … »). Un même message peut confirmer une
  demande et en formuler une nouvelle (« oui, et ajoute le dentiste demain ») : Lia décide d'abord,
  sans redemander un accord déjà clair, puis traite la nouvelle demande selon la règle habituelle
  (aperçu et accord au message suivant). La décision s'applique aussitôt, au niveau du tour, avant
  les changements qu'il prépare : rien de ce qui est annulé ensuite (aperçu requis, interruption) ne
  la défait ; demandée après un autre appel du tour, elle est refusée (garde ci-dessus) ;
  une panne du modèle (tour interrompu par Lia) annule tout le tour, décision comprise. Le backend relit la proposition sous le verrou du planificateur,
  vérifie fil, échéance (15 min pour un aperçu, 24 h pour un brouillon, aucune pour le planificateur
  et le coach) et révision, puis rejoue les étapes approuvées ensemble, à l'heure où le plan de
  l'aperçu a été calculé (`planned_at` : les mêmes occurrences d'une série ou d'un objectif par
  période, sous les mêmes identifiants, même si une fenêtre s'est ouverte ou si minuit est passé
  entre-temps), et publie ce plan tel quel, à l'heure de l'accord, sans le recalculer
  (`catalog.publish_plan`, par la publication unique `planning.service.publish` ; décision de
  l'utilisateur du 19/12, issue #2) ; en cas d'échec, la décision et le lot sont annulés ensemble.
  L'aperçu garde pour cela le plan calculé (`details.publication`, jamais montré par
  `proposal_out`). L'aperçu est périmé, et l'accord refusé comme obsolète (« Cette demande n'est
  plus valable ; aucune modification. Demandez un nouvel aperçu. », `requests._out_of_date`), quand
  avant l'accord (décisions de l'utilisateur du 19/12) :
  - une séance que l'aperçu place, ou qu'il pouvait déplacer (planifiée, encore à venir à
    l'aperçu), a commencé, même si la demande la supprime ou la déplace ;
  - une séance en cours à l'aperçu, que son plan garde telle quelle, s'est terminée sans être
    déclarée faite, même marquée manquée entre-temps par un plan du worker : publié tel quel, le
    plan la laisserait marquer manquée sans replanifier son travail. Sauf si la demande déclare
    elle-même son activité (`report_activity`, « j'ai fini », décision du 21/12, #2) et que la
    séance est encore prévue : son plan a été calculé avec la séance déclarée. Marquée manquée
    entre-temps, la déclaration ne s'applique plus (`report_activity` ne lit que les séances
    prévues) : l'aperçu est périmé ;
  - un trajet de son plan est parti (le début de son bloc). Un trajet déjà en cours à l'aperçu ne
    compte pas, ni celui sur lequel est l'utilisateur (« je suis sur le trajet », depuis sa position
    ou l'arrêt suivant du véhicule : `engine.under_way`, reconnu comme par le worker).

  Une séance en cours à l'aperçu et encore en cours à l'accord ne le périme pas. Un aperçu
  enregistré avant le 19/12 sans son plan est refusé de même. La réponse est le fait réel (confirmé,
  refusé, plus valable). Un brouillon ne se confirme pas (il attend sa précision) mais peut être
  abandonné. Une décision passe par le modèle de Lia : pendant une panne, rien n'est décidé (tour
  interrompu). Consignes du 08/12 : un accord sur un aperçu ou un refus passe par `decide_proposal`,
  jamais par un recalcul, et rien n'est annoncé qu'aucun outil n'a fait ; `delete_place` vient après
  les étapes du même lot qui retirent ses usages.
- Une panne ou un refus du modèle annule le tour (Lia appelle `interrupt_turn`). Une sortie
  tronquée, le budget de temps épuisé, une opération répétée ou un changement en échec non
  corrigé annule aussi toutes les écritures métier du tour. Rien du tour n'est gardé (décision de l'utilisateur du 08/12 : un lot en échec
  ne laisse aucun brouillon en attente, qui retiendrait les demandes suivantes du fil) ; une
  demande en attente du fil (aperçu ou brouillon) reste telle quelle et, si le tour avait
  préparé un changement, la réponse dit que la nouvelle demande n'y a pas été ajoutée. La planification et le worker fonctionnent sans
  aucun modèle.
- Durée : le budget de temps du tour est celui de Lia (aucun nouvel appel au modèle au-delà,
  `lia.loop`) ; Tempo ne borne pas un tour. Ce
  budget est la seule borne d'un tour : ni nombre d'étapes, ni nombre de changements, ni
  nombre d'activités à conserver n'est plafonné.
- Limites de la conversation : seules restent celles du modèle et de Lia (budget du tour,
  historique, taille d'un résultat d'outil) et les longueurs dérivées des colonnes. Ni le message de
  l'utilisateur, ni un message de l'historique, ni la question d'un brouillon, ni un texte
  de recherche (titre, adresse, extrémité d'un trajet), ni une liste (alias, plages d'une
  condition), ni la période de `get_schedule`, ni le
  nombre de notifications ou d'entrées d'historique demandées (`limit`, 20 par défaut) n'est
  plafonné ; la note d'un travail déclaré et
  celle d'une condition (colonnes sans longueur) suivent `MAX_NOTES_CHARS`.

| Domaine | Opérations |
|---|---|
| Lecture | `get_context`, `get_schedule`, `free_time` (temps libre sur une période : les trous du planning publié ; cours suivis, activités fixes, séances placées, flexibles comprises, et trajets occupés ; la nuit est libre ; un cours où l'utilisateur est absent et un événement d'une journée informatif ne bloquent rien ; décisions du 04/12 et du 07/12), `get_summary` (dont, issue #22, `departures` : le premier trajet encore à venir d'aujourd'hui et de demain, jours locaux, `status` `planned` / `none` (aucun trajet, calcul en ordre) / `unavailable` (aucun itinéraire, ou dernier recalcul en échec, ou jamais calculé : jamais lu comme « pas de trajet »), départ conseillé, étapes (lignes, arrêts, quais), `computed_at`, `information_at` ; `home` : le lieu d'où part le premier trajet, sinon la base du jour ; `class_changes` : changements de cours encore à venir relevés par la synchronisation sur 2 jours (`CLASS_CHANGES_PAST`, lus dans son audit), le dernier par cours, typés `moved`, `changed`, `disappeared` (à vérifier : la source ne dit pas pourquoi ; une panne ou un flux suspect ne retire rien) ou `restored`, avec l'identifiant stable `activity:<id>`, les heures d'avant le changement (`previous_start`, `previous_end`) et la salle telle que l'agenda l'écrit (`room`), issue #38), `list_activities` (séances, travail fait et restant de l'étude et des tâches ; sans date : à venir et tout le travail ouvert ; filtre `source`, identifiant `external_id` et début planifié `planned_start` de chaque élément, issue #42), `list_places`, `get_location`, `get_rules`, `list_proposals`, `list_notifications`, `list_reminders`, `explain_plan`, `get_sources_status`, `get_history` |
| Activités (une seule famille) | `create_event` (étude ou tâche : durée totale, échéance `deadline`, fractionnable et bornes des séances, objectif récurrent `per` ; événement fixe/flexible, journée entière occupée/informative, plusieurs jours, RRULE, distanciel ; entraînement, compétition), `update_event` (portée occurrence / suivantes / série ; heure `start` d'une activité flexible d'un seul bloc, travail compris : placée et tenue à cette heure par une condition stricte ; étude et tâches : estimation, échéance, découpage, `completed`), `cancel_event`, `delete_event` (élément d'un service : `source`, `external_id` ; `create_event` les accepte aussi), `report_activity` (séance commencée de l'étude ou d'une tâche, sinon l'activité), `confirm_activity`, `log_work` (séance entière ou partielle, minutes, correction négative) |
| Lieux et règles | `upsert_place` (dont alias ajoutés ou retirés), `delete_place`, `update_settings`, `set_condition` (crée, ou remplace par id), `delete_condition`, `set_planned_location`, `clear_planned_location`, `set_residence_alternation` (tours égaux), `set_base_locations` (rythmes quelconques), `set_residence_switch` (heure d'un seul jour de changement), `clear_residence_alternation`, `get_residence_schedule`, `find_address`, `set_place_access`, `clear_place_access` (point d'accès permanent ou daté), `set_exam`, `set_class_attendance` (une occurrence de cours : absent, sans trajet et temps libéré ; partielle, arrivée plus tard ou départ plus tôt aux heures dites, dans le cours ; entière, retour à la normale ; le cours lui-même ne change jamais) |
| Rappels et validation | `create_reminder`, `cancel_reminder`, `acknowledge_notification` (Home Assistant seulement, à la remise : pas un outil des assistants, décision du 19/12 ; la décision sur une proposition passe par l'outil de contrôle `decide_proposal` de la conversation, hors catalogue) |
| Planning et transport | `plan_now` (local / global, simulation `dry_run`), `search_journey` |

## 5. Modèle métier

### D04 — Classes conceptuelles

Diagrammes des données persistantes : [D04](docs/model/data.md#d04--activities-plan-and-requests) (activités, plan, demandes) et [D17](docs/model/data.md#d17--places-and-presence) (lieux et présence).

Correspondance avec PostgreSQL (`db/models.py`, migrations Alembic jusqu'à `0044`) :
`activity` (la seule sorte de donnée planifiée : catégories `study`, `task`, `training`,
`race`, `personal`, `class` ; `scheduling` fixe/flexible ; une compétition est toujours fixe
par contrainte de base ; un cours est une activité fixe de catégorie `class`, écrite par la
seule synchronisation iCal, de source `ical`),
`work_log`, `recurrence_series`, `plan_item` (le plan publié : séances des activités
flexibles et trajets, §8), `schedule_version` (journal des calculs : issue, diagnostics et
différences de chaque calcul), `place`, `place_alias`, `base_location` (lieux de base, les
résidences), `planned_location` (lieux prévus), `travel_profile` (trajets d'une journée entre deux lieux, sur l'horaire statique),
`place_access` (points d'accès aux transports, permanents ou temporaires), `class_attendance` (présence déclarée à une
occurrence de cours), `phone_position`, `slot` (les conditions d'horaire et de trajet),
`proposal`, `notification`, `reminder`, `audit_entry`, `job_run`,
`sync_run` (une synchronisation d'un flux iCal, nommé), `replan_state` (ligne unique :
demande de recalcul, ses motifs et dernière tentative du worker), `app_setting` (réglages, heures
données pour des jours de changement de lieu de base `residence_switches`, valeurs générales des
séances `session_preferences`).

Règles du modèle :
- **Conditions** (`slot`, une ligne par condition ; un seul mécanisme depuis l'étape D1 de la
  refonte U) : une condition est voulue ou évitée, stricte (`weight` NULL) ou souple avec un
  poids (`PREFERRED_WEIGHT`, 15 000 par défaut, modifiable), et porte sur tout ce qui est
  flexible (étude et activités), une catégorie (`study`, `training`, `personal`, `task`) ou
  une activité. Ses plages (`ranges`, JSON validé par `domain.models.Range`, une suffit) ont
  chacune des jours de semaine, une période datée (`from`/`to` : dates incluses ou instants
  locaux, `to` exclu) et des heures (`start`/`end`), chacun facultatif, en heure locale ;
  ou bien `{after: activité}` (évitée stricte d'une activité : jamais avant la fin de cette
  activité, l'ordre ; la seule suppression d'une activité, `domain.ops.delete_activity`,
  retire les plages `{after}` qui la visent et une condition restée sans plage). Évitée
  stricte : aucun placement flexible concerné ne chevauche une
  plage ; voulue stricte : entièrement dans une plage ; voulue souple : gratuit dans une plage,
  sinon poids + 10 par minute d'écart à la plage la plus proche (entre jours aussi) ; évitée
  souple : poids + 10 par minute de chevauchement. Une condition dont toutes les plages sont
  datées ne concerne que les séances de ces jours-là ; plusieurs conditions comptent chacune.
  Une condition stricte voulue datée d'une activité la tient tout entière dans ses plages
  (décision de l'utilisateur du 22/12, #43 : c'est ainsi qu'une heure donnée la tient) ; une
  condition datée dont les dates sont passées ne s'applique plus.
  Jamais appliquées aux heures fixes, éléments commencés, ni aux trajets. La
  nuit (« Nuit », évitée stricte pour tout, 22:00-06:00 par défaut) en est une. `source` dit
  qui l'écrit (`user`, `coach` : jour conseillé et ordre de la semaine, `daylight` : lumière
  du jour d'un entraînement dehors, `time` : l'heure donnée par l'utilisateur) ; chaque
  écrivain ne remplace que ses conditions, une
  condition modifiée à la main garde sa source.
- **Conditions de trajet** (`slot.trips`, étape T1 de la refonte U ; les préférences de
  transport) : sur tous les trajets, ou sur ceux d'une activité (`activity_id` : l'aller vers
  elle et le retour depuis elle), jamais une catégorie. Ce qu'est un trajet voulu ou évité est
  dans `criteria` (`transport.itinerary.Criteria`, tout se lit ensemble) : ligne, mode, arrêt
  (montée, descente ou passage), étape (`via` : une correspondance à cet arrêt),
  correspondances au plus, fenêtres d'heure d'embarquement (bornes comprises ; deux autour de
  minuit), départ pas avant, arrivée au plus tard (heures locales, le jour du départ) ; ligne,
  mode, arrêt et heure d'embarquement sur un même tronçon. Lieu de départ et d'arrivée
  (`from_place`, `to_place`, facultatifs) disent quels trajets elle concerne. Ses plages disent
  QUAND elle s'applique, lues au départ du trajet (jours de semaine, période datée ; aucune :
  toujours ; pas d'heures, elles sont dans `criteria`). Stricte : un trajet qui la manque n'est
  jamais pris ; souple : il paie son poids (`PREFERRED_WEIGHT` par défaut). Évaluées hors du
  modèle CP-SAT (§7, §8).
- Lumière du jour : un entraînement flexible actif dehors (`indoor` faux) reçoit une condition
  voulue par jour local de sa fenêtre, du lever au coucher du soleil à son lieu (sinon le lieu
  de base de ce jour ; `astral`), poids `DAYLIGHT_WEIGHT` (30 000), source `daylight`, écrites
  par `domain.ops.daylight` à sa création et quand sa fenêtre, son lieu, `indoor`, sa catégorie,
  son mode ou son statut change (catalogue, séries, services, propositions),
  jamais à chaque calcul ; supprimées s'il n'est plus un entraînement dehors actif.
- Une seule sorte de donnée (étape D2 de la refonte U, décision de l'utilisateur du 03/12) :
  l'activité. Catégorie (`study`, `task`, `training`, `race`, `personal`, `class` : un cours,
  ni travail ni portée d'une condition, son heure fixe), mode
  (fixe/flexible) sont indépendants. Une activité fixe occupe
  `earliest_start_at..latest_end_at` ; une flexible se place dans cette fenêtre, dont la fin est
  son échéance (`latest_end_at` NULL : sans échéance, elle utilise le temps disponible), en
  séances : un seul bloc de toute sa durée, ou découpée en séances de `session_min` à
  `session_max` minutes (étude et tâches fractionnables : par défaut jusqu'à 120, sans séance
  minimale, `MIN_SESSION_MINUTES` = 1 : issue #47) pour sa durée
  totale (`duration_minutes`, NULL : à confirmer, conservée mais non planifiée). Ses séances
  sont des lignes `plan_item` écrites par la publication, `ActivityRow.place` (heure donnée
  par `create_event` ou `update_event` à une activité d'un seul bloc, de toute catégorie,
  `ops.given_time` : placée à cette heure et tenue par sa condition `time` ; l'heure donnée est
  celle de l'utilisateur, même passée : la fenêtre s'élargit jusqu'à elle, seule l'échéance de
  l'étude ou d'une tâche n'est jamais dépassée sans son accord ; pour l'étude et les tâches, un
  bloc du reste dû ; découpées, l'heure est refusée :
  leurs heures se donnent par une condition ; une occurrence d'objectif d'un seul bloc prend
  une heure comme une autre activité ; une série flexible garde l'heure donnée, décalage depuis
  le début de la fenêtre de chaque occurrence, `time_minutes` du modèle ; une heure donnée à
  toute la série d'un objectif d'un seul bloc tient chaque période à venir à ce jour et à cette
  heure, sans déplacer les périodes ni toucher à la période en cours, et elle est refusée si
  elle ne finit pas dans chaque période (un objectif par mois : le 28 au plus tard) ou si
  l'objectif est découpé (issue #41) ; décisions de l'utilisateur du 21/12, du 22/12 et du
  23/12) et les comptes rendus.
- Étude et tâches (catégories de travail, `const.WORK_CATEGORIES`) : le reste dû = durée −
  somme du `work_log` de l'activité (aucun cache, une seule fonction `domain.ops.logged` et
  `remaining`) ; l'atteindre la termine (`done`) et une
  correction la rouvre. Fractionnable ou non selon sa nature et la demande, jamais selon son
  lieu ; avec un lieu, chaque séance a ses trajets. Déclarée terminée (`update_event
  completed`) ou abandonnée (`cancel_event`) : toutes ses séances restantes sont annulées (`cancelled`), jamais signalées manquées ; l'historique est
  conservé. Une séance passée non déclarée devient `missed` et son temps est replanifié ; une
  échéance passée avec du travail restant est signalée (`deadline_passed`). Un objectif
  récurrent (« 8 h par semaine ») est une série (`recurrence_series`, gabarit `per`) dont chaque
  occurrence dure sa période : son reste ne compte que le travail de cette occurrence, la
  période finie n'est plus signalée. Les autres catégories sont des événements : ce qui s'est
  passé se déclare (`report_activity`) ; déclaré de nouveau, le dernier compte rendu compte,
  sur l'activité et sa séance (décision du propriétaire du 22/12), sauf une activité annulée ;
  une séance passée non déclarée est replacée tant que la fenêtre le permet.
- Plan publié (`plan_item`) : chaque élément garde son identifiant d'un calcul à l'autre (UID
  du calendrier HA et iCal). Une séance (`session`) garde l'identifiant de sa ligne, ses
  états (`planned`, `done`, `partial`, `missed`, `cancelled`) ; une séance passée
  reste, quel que soit son état (celle d'une activité de travail jusqu'à la rétention, §10).
  Le calendrier montre chaque séance par `block:<séance>` (une activité fixe par
  `activity:<activité>`) ; la raison d'une séance sans trajet est gardée sous cet identifiant
  à la publication. Un trajet (`travel`) est identifié par son ancre : ce qu'il
  dessert (`to:<événement>`, `stay-in:` / `stay-out:<lieu prévu>` sauf `travel_to` /
  `travel_back` faux, `back:<lieu prévu>` pour le
  retour vers un lieu prévu avant sa fin dans la journée, `switch:<jour>` pour le changement de
  résidence de ce jour de changement, `home:<événement>` pour un retour à la base entre deux
  lieux du même jour, `home:<jour>` pour le retour du soir) ; `journey` est l'itinéraire
  publié, `observed` la dernière observation du worker. `work_log.block_id` référence la séance
  (`ON DELETE SET NULL`).
- Événement journée entière : `busy` le fait bloquer ses jours, sinon il est seulement affiché.
- Trajets d'une activité, cours compris (étape T2, décision de l'utilisateur du 03/12 : un
  trajet appartient toujours à son activité) : `travel_to` (aller ; faux : l'utilisateur s'y
  rend par ses propres moyens), `travel_back` (retour ; faux : il rentre par ses propres
  moyens et se trouve à sa base après elle) et `depart_place_id` (départ depuis ce lieu, après
  l'événement précédent ; `ON DELETE SET NULL`). Par défaut : aller et retour, sans lieu de
  départ. Les gabarits de série portent les mêmes clés ; une occurrence de cours ajoutée par
  la synchronisation reprend ceux de la dernière occurrence de sa série (§7).
- Demande conversationnelle (`proposal` de type `conversation_draft` ou `plan_changes`) :
  propriétaire `user_id`, fil `conversation_id` et échéance `expires_at` en colonnes ; le
  contenu reste dans `details` : étapes `plan_changes` (nom, arguments, identifiants créés
  `ids`), options du recalcul `plan`, activités conservées, question, messages, différence.
  Une proposition d'une source (coach) n'a ni propriétaire ni échéance (NULL). Un fil
  NULL désigne une demande antérieure aux fils : son propriétaire la voit et la décide depuis
  tout fil, mais aucun fil ne la reprend (la reprise exige le même fil).
- Les activités passées ne sont jamais purgées : seules les données techniques le sont (§10). Les vues
  courantes commencent au présent : la liste « à confirmer » (résumé, donc statut Home
  Assistant et Lia) garde les séances jusqu'à 7 jours après leur fenêtre
  (`TO_CONFIRM_PAST`), et `list_activities` sans date part de maintenant (avec tout le travail
  ouvert, quelle que soit son échéance ; d'un objectif récurrent, la seule période en cours,
  comme le reste du résumé, `ActivityRow.current`) ; l'historique se consulte en donnant une
  date de début. Au recalcul, l'occurrence d'un objectif dont la période est finie est close
  (`service.close_periods` : en partie faite ou manquée selon son travail ; faite dès que son
  travail atteint sa durée).
- Rien n'est supprimé en silence : un lieu encore utilisé (lieu de base, activités,
  séries ayant encore une occurrence à venir, conditions de trajet qui en partent ou y
  arrivent, disponibilités, lieux prévus et accès temporaires en cours ou à venir) ne peut pas
  être supprimé ; les clés étrangères `RESTRICT` de `base_location`, `planned_location` et
  `place_access` le garantissent en base, et leurs lignes passées, comme son propre point d'accès permanent,
  partent avec le lieu ; ses alias sont conservés quand une
  mise à jour ne les mentionne pas.
- Séries : RRULE (python-dateutil) développée en heure locale du fuseau de la série (sûr au
  changement d'heure), matérialisée sur 60 jours glissants, sans nombre maximal
  d'occurrences ; l'identité d'une occurrence est son heure locale d'origine (une ligne par
  occurrence, contrainte `series_id` + `occurrence_key`). Une exception est l'état de la ligne
  de l'occurrence elle-même (annulée : `cancelled` ; modifiée seule : ses champs et
  `user_modified`) : la réexpansion ne recrée ni n'écrase une occurrence existante, une
  modification de toute la série ne touche pas une occurrence modifiée seule ; « cette
  occurrence et les suivantes » coupe la série (UNTIL) et en crée une nouvelle. Les lignes
  annulées restent pour l'historique.

### D05 — Cycle de vie d'une activité

Diagrammes d'états : [D05](docs/model/behaviour.md#d05--activity) (activité) et [D21](docs/model/behaviour.md#d21--session-of-an-activity) (séance).

Statuts stockés : `active` (non placée sans séance), `to_confirm` (durée du coach ou estimation
d'une tâche inconnue), `done`, `partial`, `missed`, `cancelled` ; une séance porte les mêmes
états (`planned` au lieu d'`active`), `cancelled` quand son activité est close. Une contrainte
CHECK de chaque table n'admet que ces valeurs (migration 0044). Un travail
réalisé n'est jamais déduit du passage de l'heure : une séance passée non déclarée de l'étude
ou d'une tâche devient `missed`, son temps est replanifié, et l'utilisateur peut encore la
déclarer faite.

## 6. Entrées par domaine

### D06 — Synchronisation des sources

Diagramme d'activité : [D06](docs/model/behaviour.md#d06--synchronisation-of-the-imported-calendars).

- **Université** (`sync/ics.py`, `sync/ics_repository.py`) : chaque occurrence est une
  activité fixe de catégorie `class`, de source `ical` (même identifiant d'une synchronisation à
  l'autre) ; identité `source_ref` = flux, UID, RECURRENCE-ID UTC (`occurrence_ref`) ; titre =
  SUMMARY (300 caractères au plus), lieu = LOCATION traduit par les alias avant l'écriture
  (`place_id`, seul lu par le planificateur et le routage ; le texte écrit par l'agenda est
  gardé à côté, `ActivityRow.room` dans `received`, uniquement pour annoncer et publier un
  changement de salle : issue #38) ; chaque salle n'y compte que par son bâtiment, la
  partie avant son premier point (« NiDeVinci.Vaughan, NiDeVinci.Russel » → « NiDeVinci »,
  `ics_repository.buildings`), les alias des cours étant des codes de bâtiment. Les
  26 bâtiments de l'UMONS sont des lieux dès la migration 0033 (données dans la migration,
  rien dans le code : un lieu par bâtiment, ses codes en alias, sans doublon avec un lieu qui
  nommait déjà le bâtiment ; les alias de salle, avec un point, supprimés ; §12, « Lot du
  04/12, point 3 ») : un cours dans l'un d'eux trouve son lieu sans question ;
  « Cha.BioPark.* » est « Cha », le campus de Charleroi (le Biopark de Gosselies, à ~6,5 km,
  n'a pas de code propre). Une LOCATION qu'aucun alias ne traduit laisse le cours
  sans lieu (temps bloqué, pas de trajet) et la synchronisation demande où il a lieu, une fois
  par texte (le premier cours qui le porte, échéance à son début, clé
  `location:<flux>:<empreinte>`) ; dès que l'utilisateur a enregistré le lieu avec cet alias,
  la synchronisation suivante (au plus `ICS_INTERVAL_MINUTES`, 30 min, plus tard) place les
  cours et résout la question ; un alias changé met aussi à jour les cours à la
  synchronisation suivante. L'avis « … modifié » porte sur tout changement d'un événement des
  7 jours à venir (`NEAR_TERM_CHANGE`), cours ou engagement d'un autre agenda : ajouté ou
  supprimé, sinon tout ce qui diffère, ancienne valeur → nouvelle : titre, heures, lieu, salle
  (issue #38, décision de l'utilisateur du 20/12 confirmée le 22/12 : tout changement est
  annoncé, sans règle particulière ; `ics_repository._told`). Une
  synchronisation ne demande un recalcul que pour un changement annoncé, ou si l'ancienne ou la
  nouvelle heure d'un cours changé commence avant la limite de ce que le calcul lit
  (`planning.service.read_until` : la fin du jour de l'horizon, ou de la dernière échéance
  d'une activité flexible que le calcul lit, si elle est plus loin ; un cours déjà passé
  compte, il fixe le changement de résidence de son jour) ; un cours qui entre dans la fenêtre
  glissante, ou change bien plus tard, attend le recalcul de nuit (issue #9, étape O1). Un
  événement TENTATIVE est un cours comme un autre ; disparition ou
  annulation dans le flux ⇒ `cancelled` (historique gardé), réapparition ⇒ `active` ; une
  seule règle contre les suppressions massives :
  un flux vide alors que des cours sont actifs ⇒ sync `suspect`, suppressions retenues (les
  vraies annulations, même nombreuses, s'appliquent) ; UID invalides jamais supprimés ; événements journée
  entière et repères de durée nulle (congés, échéances) jamais traités comme des engagements,
  signalés seulement s'ils tombent dans la fenêtre synchronisée ; verrou consultatif par
  source ; heures inexistantes (passage à l'heure d'été) normalisées, ambiguës résolues sur la
  première occurrence, avec avertissement ; une série déplacée est appariée par UID et mise à
  jour en place. Une panne ou un import partiel n'est jamais une suppression générale. L'URL
  du flux était saisie dans les options de l'intégration HA jusqu'à la 0.23.2 (`PUT /v1/ics`,
  §3) ; un agenda de cours de HA la remplace (« Agendas de Home Assistant » ci-dessous) ; le
  worker la lit
  en base à chaque tour et synchronise une URL nouvelle dès ce tour, sans attendre
  `ICS_INTERVAL_MINUTES`. Sans URL, rien n'est synchronisé ; effacer l'URL laisse les cours
  déjà importés.
- **Agendas de Home Assistant** (issue #25, `api.calendars`) : l'utilisateur coche ses agendas
  une fois dans les options de l'intégration, en « Agendas de cours » (des cours) ou « Autres
  agendas (occupés) » (des engagements fixes, catégorie `personal`). L'intégration les lit dans
  HA (`async_get_events` de l'entité : uid et recurrence_id, que `calendar.get_events` ne rend
  pas) de la veille à 67 jours, et les pousse par `PUT /v1/calendars` quand leur contenu change,
  au moins une fois par jour. Chaque agenda est rapproché comme le flux iCal
  (`sync.ics_repository.sync_feed`, flux = son entité, mêmes avis, même recalcul, mêmes
  questions de lieu) ; les sept derniers jours lus servent seulement à apparier un événement
  déplacé. Un événement journée entière est affiché, jamais du temps occupé (catégorie
  `personal`, `all_day`) ; sans UID ou de durée nulle, il est signalé, jamais gardé. Un agenda
  que HA n'a pas pu lire arrive « indisponible » et garde ses événements ; un agenda vide alors
  qu'il en avait est `suspect` ; un agenda décoché perd ses événements sur la période lue. La
  catégorie suit la liste de l'agenda. Le lieu d'un cours se lit par ses bâtiments, celui d'un
  autre engagement tel qu'il est écrit ; un événement journée entière n'a ni trajet ni question
  de lieu ; « Changements de cours » ne publie que des cours. L'agenda fait autorité sur chacun
  de ses événements, comme l'iCal sur un cours : en conversation, on ne les modifie ni ne les
  annule, la lecture suivante déferait le changement (`catalog.IMPORTED_CHANGES`) ; seuls leurs
  trajets changent, et un autre engagement se déclare fait ou manqué comme toute activité. Bascule
  (`sync.ics_repository.take_over`, jugée une fois pour tous les agendas de cours d'une
  poussée) : tant que le flux iCal du worker a des cours sur la période lue, les agendas de
  cours ne s'appliquent que si l'un d'eux en nomme un (même UID, même début) ; sinon c'est
  signalé « horaire non reconnu » et rien ne change (lecture vide, agenda mal choisi). Quand
  ils s'appliquent, chaque cours nommé devient celui de son agenda, avec la réponse de
  l'utilisateur sur un examen et ses trajets ; les autres cours du flux sont retirés sur la
  période lue et l'URL iCal est effacée, donc le worker s'arrête ; un téléchargement en cours
  dont l'URL n'est plus celle enregistrée n'importe rien. L'intégration lit les agendas au
  plus toutes les 5 min (un agenda CalDAV interroge son serveur à chaque lecture).
- **Sport** : entraînements et compétitions se disent dans la conversation ou arrivent d'un
  service connecté (§4). Décision de l'utilisateur du 21/12 (« par Tempo, dès le mail ») :
  coachbox envoie les séances à Tempo à chaque e-mail du coach, Tempo les place et HA les
  affiche par Tempo ; Lia et claude.ai lisent leur détail par le MCP de coachbox ; ni liste
  coachbox dans HA, ni MQTT (HA n'en tire ni agenda ni liste). Tempo ne lit plus les e-mails du coach (demande de l'utilisateur du
  01/12) : le service indépendant coachbox (dépôt séparé) lit la boîte (expéditeur exact,
  verdict DMARC/DKIM du serveur de réception de l'utilisateur, lecture seule), fait lire chaque
  e-mail et ses `.docx` par Claude (depuis coachbox 0.7.0 ; avant, Gemini ; sortie
  structurée stricte, un champ incertain reste vide, jamais deviné) et envoie chaque séance
  par `create_event` (source `coach`, identifiant externe `<Message-ID>#<n>`, durée calculée
  d'après les étapes, dont le texte va dans les notes ; une séance avec jour, heure et durée
  arrive en entraînement fixe, une autre flexible avec son jour conseillé, ordre `after`) ; une correction
  renvoie le même identifiant, une annulation passe par `delete_event`. Dans Tempo, chaque
  séance est l'élément d'un service (`domain.ops.upsert_from_source`) : jour et heure
  conseillés = conditions voulues souples du coach ; ordre de la semaine = condition évitée
  stricte du coach (jamais avant la fin des séances précédentes) ; durée absente ⇒
  `to_confirm` (jamais devinée), l'utilisateur prévenu ; une compétition sans départ arrive
  « à confirmer » sur la fenêtre de son jour ; renvoi ⇒ mise à jour sur place, sans doublon ;
  un élément modifié (heure donnée comprise), fait ou annulé par l'utilisateur n'est jamais écrasé
  (proposition `coach_plan_change` quand le coach l'a changé depuis la version reçue) ni
  supprimé (gardé, signalé). Les séances importées par Tempo avant l'étape M2 (sources
  `coach_plan`, `email`, `email_llm`) restent telles quelles : historique, le coach ne les met
  plus à jour (§12, étape M2). coachbox ne lit pas les e-mails envoyés avant la bascule
  (`COACHBOX_SINCE`, l'heure du déploiement de Tempo sans e-mails), déjà importés par Tempo.
  Limite : une correction ou une annulation du coach envoyée après la bascule sur une séance
  importée par l'ancien Tempo crée une séance `coach` en double, ou n'annule rien (aucun
  identifiant commun) : nettoyage à la main dans la conversation.
- **Études** : une étude peut être sans matière (« Étude ») ; un objectif récurrent (`per` :
  jour, semaine ou mois, par exemple 8 h par semaine) est dû à chaque période de l'horizon,
  chacune à partir de son début ; la période courante ne compte que son travail, l'objectif
  n'est jamais terminé et se renouvelle avant chaque calcul. Une période qui déborde de
  l'horizon y place sa part proportionnelle, comme une échéance lointaine.
  Sans condition propre à l'étude, elle se place hors de la nuit autour des engagements : la
  disponibilité n'est jamais demandée. Le résumé du plan donne le temps
  libre, le volume planifié et la moyenne hebdomadaire (`study_capacity`). Volume par tâche,
  échéance jamais dépassée sans accord ; une échéance au-delà de
  l'horizon ne planifie que sa part proportionnelle à la capacité d'étude (tout le reste quand
  il serait plus court qu'une séance qui n'est pas brève, la moitié de la séance préférée :
  issue #47) ; journal de travail
  idempotent, corrections négatives. **Examens** reconnus au titre iCal (« examen »,
  « partiel », « interrogation »… : `const.EXAM_WORDS`) : retard non toléré. Titre
  ambigu (« test », « évaluation », « contrôle », « épreuve », « QCM », « oral »… :
  `const.EXAM_DOUBT_WORDS`) ⇒ question « est-ce un examen ? » avant le cours, et en attendant
  retard non toléré (côté sûr). Le cours porte la réponse dans son « retard toléré »
  (`activity.late_allowed`, écrit à la synchronisation : non pour un examen, NULL en cas de
  doute, oui sinon). La réponse (`set_exam`) est écrite sur toutes les occurrences de la
  série iCal (même flux et même UID, `user_modified`) et reprise par une occurrence ajoutée
  ensuite, depuis l'occurrence enregistrée de la série qui commence le plus tard : un cours qui
  n'est pas un examen tolère le retard. Le planificateur ne lit que
  `Commitment.late_allowed` (le genre cours ou examen ne sert qu'aux libellés), comme le
  « retard toléré » des activités (§7).
- **Personnel** : rendez-vous fixes, sorties/activités flexibles dans une fenêtre ; durée
  inconnue ⇒ question, jamais de durée arbitraire.
- **Disponibilités** (un seul mécanisme, `planning.service.load_rules`) : fenêtres
  hebdomadaires d'étude (horaires seulement : l'utilisateur étudie là où il est), fenêtres de
  catégorie des activités, exceptions datées (un jour ou une plage) générales (toutes les
  activités flexibles) ou d'une catégorie, temps bloqué ou temps supplémentaire. Les
  engagements fixes restent prioritaires.

## 7. Localisation et transport

### D07 — Résolution de la localisation

Diagramme d'activité : [D07](docs/model/behaviour.md#d07--where-the-user-is-at-an-instant).

**Les zones de Home Assistant sont les lieux connus** (issue #34, `api/zones.py`) : les zones
choisies dans les options de l'intégration lui sont poussées (`PUT /v1/zones`, au démarrage de
Home Assistant et à chaque changement d'une zone, pas de son état). Chacune est liée à un lieu
(`place.zone`, unique) : le lieu déjà lié, sinon celui dont l'identifiant est celui de la zone
(`zone.home` -> `home`), sinon celui que son nom ou un alias désigne, sinon celui aux mêmes
coordonnées, sinon un nouveau lieu. Le nom, les coordonnées et le rayon (`place.radius_m`) de la
zone sont écrits sur le lieu ; l'ancien nom devient un alias ; l'arrêt MOTIS, les alias et les
accès restent ceux de Tempo. Le catalogue refuse de renommer, déplacer ou supprimer un lieu lié
(`upsert_place`, `delete_place` : « se change dans Home Assistant ») ; `list_places` donne `zone`
et `radius_m`. Une zone retirée des options laisse son lieu, délié. Un changement demande un
recalcul (`place`). **La présence dans une zone est décidée une fois, par Home Assistant** :
chaque position poussée dit les zones choisies où est le téléphone (`in_zones`, règle de HA :
distance au centre moins la précision, dans le rayon ; `phone_position.in_zones`). `place_at`
prend alors le lieu de cette zone (la plus petite si elles se recouvrent) et ne mesure plus que
les lieux sans zone ; sans `in_zones` (intégration plus ancienne), il mesure tous les lieux, une
zone dans son rayon. Le lieu de base atteint par le téléphone (`phone_place`) est le domicile du
jour publié (`summary` `departures.today.home`) et l'origine du premier trajet du matin.

**Un seul modèle de présence** (`transport/location.py`, `planning/engine.route_outings`),
partagé par l'étude, le sport, les trajets, les résidences et les séjours :
- position réelle seulement si fraîche et précise (`assess_position`, aussi pour
  le champ `gps` de `get_location`, qui donne l'âge et la fiabilité sans les coordonnées), pour les trajets
  immédiats ; le worker enregistre le dernier lieu connu qu'elle atteint (le plus proche à
  moins de 150 m, ou de sa précision si elle est plus large ; pour un lieu d'une zone de Home
  Assistant, le verdict de HA, `in_zones` : `place_at` ; état `phone_place`)
  et demande un recalcul dès qu'il change (décision de l'utilisateur du 09/12 ; le premier
  lieu vu est seulement enregistré ; des lieux à moins de 300 m l'un de l'autre, comme les
  bâtiments d'un campus, comptent pour un seul, `ACCESS_SNAP_RADIUS_M`,
  `location.same_place`). Tant qu'aucun changement de base déclaré ne le suit, ce
  lieu est celui où l'utilisateur est maintenant, même quand la position vieillit : le premier
  trajet du plan en part, au plus tôt maintenant, quelle que soit l'heure de l'engagement
  (avant un lieu prévu en cours et le dernier arrêt prévu ; sauf changement de base avant
  l'engagement ou lieu de départ propre à l'activité, `first_origin`) ; ailleurs, la position
  ne modifie pas la présence prévue ;
- présence prévue : une chaîne chronologique relie les engagements situés ; un lieu prévu
  qui commence entre deux engagements crée une étape avec une heure d'arrivée. Règle du retour
  (décision de l'utilisateur du 07/12, qui remplace la règle du 29/11 « entre deux journées, le
  dernier lieu reste l'origine ; aucun retour n'est inventé », C19 « jamais de retour
  seulement parce qu'il y a le temps » et le « retour à la base chaque soir » du 06/12), une
  seule décision pour la chaîne (`engine.leaving`, un seul appel dont se déduisent la
  destination, l'heure limite et l'ancre) et le modèle (`_Network`, solveur) :
  `engine._back_to`. Quand un lieu est fini (activité ou lieu prévu), l'utilisateur retourne
  au lieu où il doit être : les bases en vigueur après la fin (le lieu prévu en vigueur, sinon
  le lieu de base : `engine._base`) sont parcourues dans l'ordre et il s'arrête à la première
  où il est déjà, ou qu'il atteint avant qu'elle change et où il peut rester au moins
  `const.HOME_STAY` (1 h 30, valeur de l'utilisateur, pas un réglage) avant son départ
  suivant, marges comprises, quel qu'il soit : le trajet vers l'événement suivant, depuis son
  lieu de départ s'il en a un (l'utilisateur doit y être à ce moment), le début de cet
  événement quand l'utilisateur y va par ses propres moyens ou y est conduit (`_departure`,
  seul calcul de ce départ, aussi pour les changements faits plus tard : `_early`), ou le
  trajet d'un changement de base (`_change_departure`).
  Une résidence où il ne peut pas rester assez est passée : directement à la base suivante,
  ou à l'événement suivant quand il n'en reste pas ; un lieu prévu en vigueur n'est jamais
  passé (sa fin est l'arrêt suivant, `_leaves_from`), un lieu prévu qui commence non plus (il
  y est conduit, ou le rejoint par son trajet `stay-in:` qui doit arriver à son début : une
  arrivée plus tardive est signalée, `no_return`, plan partiel ; `engine.joins`, aussi pour
  l'arrêt `home` du modèle), ni passé pour une base inconnue avant lui ; un lieu prévu
  atteint une fois fini l'est. Un lieu prévu là où est déjà la base (à la résidence) ne change
  rien (`_changes`) : ni heure limite ni trajet. S'il n'y a plus de lieu ensuite ce soir-là,
  il retourne toujours à la base d'après le dernier changement avant l'événement suivant :
  seules les bases qui changent avant lui peuvent être passées, la dernière est gardée même
  sans transport pour l'atteindre (`no_return`) et jamais remplacée par une base en vigueur
  seulement après cet événement (issue #21). Quand rien ne suit, la base en vigueur ce
  soir-là (la résidence, ou le lieu prévu en vigueur) n'est jamais passée pour une base en
  vigueur seulement après minuit : sans transport, son retour est signalé (`no_return`), et le
  modèle ne place une activité que là où son retour existe (décision de l'utilisateur du
  22/12, issue #21). Un lieu prévu qui commence plus tard garde sa règle : il est rejoint
  directement, ce soir, après minuit ou un autre jour. Le lieu suivant est le prochain engagement situé
  du même jour (activité, cours), ou un lieu prévu qui commence plus tard ce jour-là ; une
  séance d'étude sans lieu n'en est pas un. Exemples : cours jusqu'à 10 h puis événement à
  19 h rejoint par ses propres moyens : retour à la maison ; deux lieux prévus de suite (ami
  8 h-12 h, club dès 13 h) : directement de l'un à l'autre ; changement de résidence à 14 h
  puis club à 19 h : retour à la maison, changement à son heure, club depuis la nouvelle
  résidence. La décision se prend sur les trajets à l'heure, tels que le modèle les a
  (arrivée au plus tôt `_arrival_at`, départ au plus tard, comparés à la seconde par
  `_fits` ; la tolérance de publication n'y entre pas). Un engagement tenu à la base
  elle-même n'a pas de trajet (son départ est son début). Arrivé à une base avant qu'elle
  soit en vigueur, l'utilisateur y reste jusqu'à ce changement (`engine._late`, aussi dans
  le modèle). La même règle juge la fin d'un lieu prévu (`_leaves_from`, plus bas), un
  changement de base pendant un événement (`leaving` : faute de temps à la nouvelle base, il
  est fait après l'événement suivant) et les changements faits plus tard (`_made_later`, plus
  bas). Retours ancrés à l'événement quitté (`home:<événement>`, aussi avant un lieu prévu
  pour la nuit), celui du soir après lequel rien ne suit à son jour (`home:<jour>`,
  `engine.home_tonight` : un lieu prévu couvre la fin, ou aucun ne commence plus tard ce
  soir-là). Un engagement fini à minuit appartient au jour d'avant (`engine.evening` : le jour
  de sa dernière minute). Le lendemain, la chaîne repart de la base. Le réseau du modèle
  décide par départ les arcs qui touchent un nœud fixe (`_Network.arrive`, `leave`, `pause`,
  mêmes fonctions que la chaîne) ; entre deux activités insérées le même jour, le solveur lit
  à chaque début la base choisie et l'arrivée après la première (`TravelNetwork.returns`) et
  le départ vers la seconde (`departs`), en secondes, calculés seulement aux débuts où une
  autre activité peut suivre ou précéder le même jour : l'arrêt `home` (pause vers la base,
  reprise depuis la base) exige au moins `HOME_STAY` entre les deux, ou l'utilisateur déjà à
  cette base avant qu'elle soit en vigueur (`solver._held`, comme `_back_to` et `_late`), le
  lien direct l'inverse, un trajet impossible ne tenant pas ; de nuit, `Chain.home_tonight` interdit le lien direct,
  comme un changement de base pendant la première quand la règle renvoie à la nouvelle base.
  La pause vers la base, partagée par toutes les activités qui peuvent suivre, suit la règle
  sans événement suivant ; de nuit, le solveur ne la garde que si l'activité suivante commence
  après le changement de base qu'elle rejoint (`solver._later`, période lue par `returns`) :
  elle est alors celle de la chaîne, bornée à l'événement suivant ; sinon ce lien par la base
  est refusé (issue #21). Le validateur vérifie seulement la continuité des trajets. Après un
  changement, le trajet suivant part de la base déclarée et le changement part de la base
  active. Ce trajet part une fois l'utilisateur à la nouvelle base (`engine._since`, aussi
  pour un départ depuis un autre lieu) : au changement lui-même pour un lieu prévu qui
  commence (le trajet de changement y arrive à son début), à l'arrivée du trajet de changement
  sinon (fin d'un lieu prévu, résidence suivante à l'heure donnée), quel qu'ait été l'arrêt
  précédent (veille, retour non, aucun) ; un changement qui laisse l'utilisateur au même
  endroit (lieu prévu à la résidence, deux lieux prévus de suite au même endroit) n'a pas de
  trajet, ne retarde rien et n'en est pas un pour la chaîne ni pour le modèle : la chaîne
  continue d'un jour à l'autre comme sans lui (`engine._last_change`, seule notion de
  changement : départ entre deux jours, premier trajet du plan, attente, trajets hors chaîne,
  segments du modèle). Un lieu prévu pour la nuit est rejoint après le dernier
  engagement du jour, un changement de base pendant un engagement (changement de résidence
  après le dernier cours) juste après celui-ci. Cette règle s'étend à la durée du trajet de
  changement : si le trajet vers l'engagement suivant (depuis la nouvelle base, ou son lieu de
  départ) doit partir avant que ce trajet (hors chaîne, ou vers la nouvelle base après un
  engagement) arrive, l'utilisateur part de l'ancienne base (ou de l'engagement) vers celui-ci
  et rejoint la nouvelle base juste après ; un engagement à la nouvelle base même qui commence
  à l'arrivée s'y tient. À la fin d'un lieu prévu, l'utilisateur doit en plus pouvoir rester
  `HOME_STAY` à la nouvelle base avant ce départ (règle du retour, `engine._stay`) ; un
  changement de résidence, un lieu prévu qui commence ou un changement sans trajet demandent
  seulement d'y être avant de repartir. À la publication, une activité insérée qui coupe la chaîne là où la
  chaîne fixe passait un changement (rejointe par les moyens de l'utilisateur) ne fait pas
  apparaître le trajet de ce changement : il reste joint après la partie, comme sur la chaîne
  fixe (`engine._joined_after`). S'il arrive après le départ du trajet du changement suivant,
  ou après un changement suivant sans trajet (l'utilisateur y est conduit ou ramené à cet
  instant), les deux changements se font ensemble, de l'ancienne base à la dernière, que
  l'utilisateur soit en sortie ou non (`engine._made_later`, `_defer`). Un changement sans
  trajet (`_taken` : lieu prévu où l'utilisateur est conduit, fin d'un lieu prévu « je rentre
  avec ma mère ») n'est jamais fait plus tard : il ramène ou conduit l'utilisateur à son
  instant, le trajet suivant part de là une fois ce changement fait (`_since`), une arrivée
  en retard signalée (décision du 07/12, contre-revue du point 4) ; ramené de la sorte quand
  un lieu prévu avec trajet aller commence au même instant, il est à la base comme si ce lieu
  ne commençait pas et le trajet vers celui-ci part de là, son début pour heure limite, une
  fois finie la partie de chaîne en cours (ce changement n'en est pas un arrêt, `_covered`)
  (`_taken_to`, `_move`, chaîne et validateur ; revue du point 4) ; ramené sans trajet au
  moment où finit un événement au même lieu, l'utilisateur n'a pas de retour
  (`_taken_back`, chaîne et validateur). Le calcul fixe ces changements sur la chaîne des
  engagements (`Outings.later`, `engine.joined`) et planifie tout avec eux, modèle compris ; la
  publication ne les cherche plus. Un lieu prévu où l'utilisateur n'est jamais est signalé
  (`stay_unreachable` avec ses heures déclarées, plan partiel), jamais écarté en silence : laissé
  sans durée par ces changements (base intermédiaire d'un changement fait avec le suivant, ou
  lieu prévu rejoint après un engagement qui finit après lui), compris tout entier dans un
  engagement ou une séance ailleurs, ou commencé pendant une partie de la chaîne dont le retour
  y arriverait une fois fini (base passée par `_back_to`). Une base intermédiaire qui est une résidence n'a rien à
  signaler. Deux engagements simultanés (un conflit, `find_conflicts`) se suivent dans la
  chaîne sans arrêt entre eux, même quand le second est rejoint par les moyens de l'utilisateur
  ou depuis un lieu de départ (l'utilisateur est au premier) ; le trajet suivant part une fois
  fini celui qui finit le dernier et, à fin égale, celui dont Tempo planifie le retour clôt la
  partie (`engine._last`, la règle du validateur). Aucun seuil horaire n'intervient : à chaque replanification,
  l'origine prévisionnelle est le dernier lieu atteint depuis le dernier changement de base
  déclaré (`last_change`), quel que soit le nombre de jours écoulés, sauf position réelle
  plus fiable. Ce lieu est la destination d'un trajet terminé du plan, ou le lieu d'un cours
  ou d'une activité suivie en personne, une fois finie : prévue, déclarée faite ou faite en
  partie. Une activité manquée, annulée ou sur la journée n'en est jamais un ; après une
  activité dont l'utilisateur rentre par ses propres moyens, il est à sa base.
  La résidence habituelle donne un point de départ en l'absence d'une présence
  plus précise. Le planificateur ne voit que des lieux : un cours dont la LOCATION n'est
  traduite par aucun alias n'a pas de lieu (temps bloqué, sans trajet, hors de la chaîne) et sa
  question vient de la synchronisation (§6). Une présence déduite de cette chaîne est affichée
  comme telle ;
- aller, retour et départ d'une activité (§5, étape T2), valables pour les cours : par défaut
  les trajets sont automatiques et directs selon la continuité de présence. Retour non :
  aucun temps n'est réservé pour rentrer, l'utilisateur est à sa base dès la fin de
  l'activité, sauf si un autre arrêt au même lieu continue ou finit en même temps avec son
  retour planifié (`engine.leaving` rend `(None, fin, "")`) ; le trajet suivant part de la base
  après cette fin, et la fin d'un lieu prévu le juge à sa base (`_at_end`). Aller non : la
  chaîne est coupée avant l'activité comme devant un début inconnu, sans question ni trajet ;
  le validateur n'exige aucune continuité avant elle. Départ depuis un lieu : la chaîne est
  coupée avant l'activité, son trajet part de ce lieu une fois finis les événements précédents
  et leur retour, sans trajet vers ce lieu (« depuis la base » pour le validateur) ; une
  position GPS fraîche prime pour le premier trajet du plan (`first_origin`). Les conditions
  de trajet s'appliquent aux trajets qui restent ; l'avis de départ vérifie le trajet publié
  (aucun pour un aller propre, celui du lieu de départ sinon) ;
- un lieu prévu est toujours une base, jamais une obligation : Tempo ne pose aucune question
  « base ou obligation » ; une obligation se déclare par une activité à heure fixe ;
- un entraînement sans lieu (« à la résidence ») a lieu à la base en vigueur, lieu prévu
  compris ; il n'est jamais placé quand cette base est inconnue (période incertaine, lieux
  prévus qui se chevauchent). Pendant une sortie, il reste possible : les trajets vers la base
  et retour sont alors planifiés pour lui. L'étude se fait là où est
  l'utilisateur (résidence, université, lieu prévu) ;
- une chaîne part de la base juste avant son premier événement : un événement au début exact
  d'un lieu prévu se rejoint depuis là où l'utilisateur était (une seule présence à la fois) ;
  quand la partie d'avant ne finit qu'à cet instant (changement fait à la fin d'un engagement),
  depuis la base alors en vigueur, où son arrêt a conduit l'utilisateur (`engine._origin`).
  Chaque partie de la chaîne part une fois la précédente finie, son dernier trajet arrivé
  (`engine._start`, seul calcul du début d'une partie : lieu de départ, aller propre, base
  déclarée, premier trajet du plan) ;
- la fin d'un lieu prévu est un point de départ seulement si l'utilisateur y est à cette fin
  (`engine._at_end`) : la partie de chaîne précédente s'y termine strictement avant (dernier
  événement sur place à sa fin officielle, ou retour qui y arrive), ou s'est terminée avant
  son début (le changement de base l'y amène). La chaîne repart alors de là
  (`Outings.starts`) : si l'événement suivant est le même jour, sans autre changement de base
  entre-temps, et que l'utilisateur ne peut pas rester 1 h 30 à la base entre le retour du
  lieu prévu et le départ vers cet événement (règle du retour, `engine._leaves_from`), son
  trajet part du lieu prévu après sa fin et remplace le retour ; sinon le retour se fait à la
  fin du lieu prévu. Sinon, aucun point de départ : la chaîne continue depuis le dernier
  événement, jamais en repassant par le lieu prévu après sa fin ;
- un retour vers la base de fin d'un événement qui y arriverait une fois cette base changée
  (lieu prévu terminé à l'arrivée ou avant) va vers la base en vigueur à cette arrivée, par
  exemple du campus à la maison, jamais par le lieu prévu terminé (`engine._back_to` passe
  cette base, dans la chaîne comme dans le modèle). L'arrivée est jugée comme un départ au plus
  tôt à la fin officielle de l'événement : le modèle part toujours à l'heure, et la publication
  qui quitte un cours plus tôt avec la tolérance décide de la même base que lui. C'est le
  retour ordinaire à la base : un événement suivant le même jour suit la règle du retour. Ce
  changement de base est un arrêt
  de la chaîne : aucun trajet ne part du lieu prévu à sa fin, même si la base en vigueur est
  atteinte avant ;
- **changement de base hors chaîne** : aller à un lieu prévu (arrivée à son début, départ une
  fois finie la partie de chaîne d'avant, par exemple un engagement en « retour non » : sinon
  trajet impossible, signalé), en revenir
  (départ à sa fin), passer à la résidence suivante à l'heure de changement donnée (départ à
  cette heure) sont des trajets obligatoires qui partent de la base active (`engine._move`).
  Le validateur accepte ce départ sans trajet inventé depuis le dernier lieu. Un changement
  est déjà un arrêt de la chaîne quand une partie est en cours à cet instant : commencée
  strictement avant (juste avant son premier événement compris, là où `_origin` place
  l'utilisateur) et pas finie. Une partie qui part de la nouvelle base ne le couvre donc
  jamais : son trajet de changement est fait et la partie attend son arrivée. Un seul
  changement par instant : quand un lieu prévu en suit un autre, un seul trajet de l'un à
  l'autre, arrivé à son début (`_change_anchor`), et la fin du premier n'est pas un point de
  départ ;
- deux lieux prévus qui se chevauchent à des endroits différents (toujours, qu'un trajet en
  dépende ou non ; au même endroit, aucune ambiguïté) ou un lieu iCal inconnu ⇒ question ;
  seule la période concernée est incertaine (base inconnue, `Outings.unknown_base` : là où
  `base_at` n'a pas de lieu, chevauchement, et périodes d'origine inconnue ; jusqu'à la fin du
  calcul, horizon ou dernière échéance d'une activité, une séance pouvant être placée après
  l'horizon ; la question seulement jusqu'au dernier événement). La position de
  l'utilisateur devient inconnue à la fin de cette période (il est à la base de nouveau
  connue, par un moyen inconnu). Le validateur n'accepte une position inconnue que pour une
  raison que le plan signale : question, alerte (trajet impossible) ou conflit.
`get_location` donne à l'assistant où l'utilisateur est ou sera à un instant (GPS réel
maintenant, sinon trajet ou activité située, présence déclarée, dernier arrêt connu
ou lieu de base du moment, source `residence_alternation`), avec la source utilisée et sa nature (`position`) :
`real` (GPS frais confirmé), `planned` (déduite du planning, jamais présentée comme
confirmée), `residence` (résidence active) ou `unknown`. `search_journey` peut reprendre
ce point de départ avec `origin="planned"` et une heure. Un GPS fiable qui change la
faisabilité du prochain trajet déclenche une nouvelle vérification. Le calcul utilise
le GPS pour le premier trajet proche et laisse les étapes futures intactes.

Résidences multiples (générique, rien de personnel dans le code) :
- **Lieux de base** (table `base_location`, `transport.location.Alternation`) : une ligne par
  lieu et par rythme, `place_id` pendant `length_days` jours tous les `every_days` jours, une
  de ses périodes commençant le `start_day` ; le rythme court aussi avant ce jour (ancre de
  phase dans les deux sens : « ce vendredi je vais chez papa » vaut aussi pour les semaines
  d'avant). Les rythmes peuvent être inégaux (« un week-end sur deux ») et un lieu peut avoir
  plusieurs lignes. À l'écriture (`db.store.set_base_locations`, `tiling_problem`), chaque
  jour a exactement un lieu de base : durée d'au moins un jour et au plus le cycle, deux lignes
  ne partagent aucun jour sur un cycle complet (test arithmétique par le PGCD des cycles,
  théorème chinois des restes), et leurs parts de jours font exactement un (fractions
  exactes) ; sinon refus avec la raison. Un jour de changement est un jour dont le lieu
  diffère de celui de la veille (deux lignes du même lieu qui se suivent ne font pas de
  changement). Le jour du changement, l'utilisateur part du lieu en cours, va à l'université
  et rejoint le suivant **après la fin officielle du dernier cours** (`db.store.residence_alternation`
  résout ce moment depuis l'emploi du temps, présence partielle comprise). Un jour de
  changement sans cours change à 12 h (`const.SWITCH_WITHOUT_CLASS`, pas un réglage ;
  décision de l'utilisateur du 19/12, issue #8, qui remplace la question « à quelle
  heure ? » de la réponse 11 de l'utilisateur) : Tempo ne pose plus cette question, et celle
  qui restait ouverte se résout au calcul suivant, comme toute question qu'il ne soulève plus.
  Une heure que l'utilisateur donne pour un jour de changement (« vendredi, je change de
  résidence à 15 h » : `set_residence_switch`, réglage `residence_switches`, décision du 19/12,
  issue #8) vaut pour ce seul changement, avec ou sans cours, et passe avant la fin du dernier
  cours et avant 12 h ; sans heure (`at` omis), elle est retirée. Un jour qui n'est pas un jour
  de changement est refusé, et les heures des jours passés sont oubliées à l'écriture suivante.
  Le moment d'un changement est donc toujours connu (`Alternation.switch_moment`). Un seul lieu =
  jamais de changement. `set_residence_alternation` reste l'entrée du cas courant (résidences
  à tour égal depuis une déclaration datée : la ligne `i` de `n` commence `i·period_days` jours
  après, dure `period_days` jours tous les `n·period_days`) ; `set_base_locations` écrit des
  lignes pour un rythme quelconque ; chacune remplace toutes les lignes (changement définitif).
  `get_residence_schedule` montre les lignes, les heures données et les périodes à venir entre
  deux changements (un seul lieu : une période sans bornes), avec leurs exceptions ;
  `get_context.residences` (Home Assistant) donne les lieux par `start_day`. Les **lieux prévus**
  (`set_planned_location`, table `planned_location`) sont des exceptions temporaires, du début
  à la fin que l'utilisateur donne (jamais une journée entière par défaut ; une fin inconnue
  se demande ; dormir ailleurs est un lieu prévu qui couvre la nuit) : ils priment sans
  décaler la récurrence ; une nouvelle exception (ou `clear_planned_location`)
  ne retire que la période qu'elle recouvre, en découpant les lignes existantes, et retire les
  lieux prévus déjà passés. Deux lieux prévus qui se chevauchent (données antérieures, ou
  entrées directes du moteur comme le fuzz) rendent la base inconnue et font poser une
  question (`AmbiguousLocationError`, gardée).
- **Point d'accès aux transports** par lieu, un seul par défaut et persistant. Une seule
  opération l'enregistre, `set_place_access` : le point d'accès (`access_place_id`) et la
  durée pour le rejoindre (`access_minutes`, donnée par l'utilisateur, jamais devinée) sont
  toujours obligatoires ; sans dates, il remplace l'accès permanent du lieu ; avec `start` et
  `end` (les deux ou aucun), il ne vaut que pour cette **période** (« cette semaine on me
  dépose à la gare ») : une nouvelle période ne découpe que celles du même lieu et retire ses
  périodes passées, et elle s'applique aux trajets planifiés et aux départs de cette période,
  prioritaire sur l'accès permanent qui reste inchangé. `clear_place_access` retire l'accès
  permanent (sans dates) ou les accès datés d'une période (parties hors période gardées).
  Une seule table `place_access` porte l'accès permanent (ligne sans dates, au plus une par
  lieu, index unique partiel) et les accès datés. Un point d'accès différent pour **un seul**
  trajet se donne en conversation (`search_journey` : `access_place_id`, `access_minutes`,
  `access_side`) et n'est jamais enregistré ; il prime sur tout accès enregistré. Un seul adaptateur de routage
  (`transport/access.py`, `db.store.access_routing`) interroge MOTIS depuis/vers le point
  d'accès et ajoute une étape `ACCESS` de durée fixe. Un accès enregistré est **un chemin parmi
  d'autres** (10/12) : le lieu lui-même est aussi cherché et le classement garde le meilleur
  trajet (le bus qui s'arrête près du campus avant la gare) ; un accès donné pour un seul trajet
  reste le seul chemin. L'adaptateur sert à la planification, aux trajets
  du jour, au contrôle de départ (GPS à moins de 300 m du lieu compris) et aux recherches.
  Si le point d'accès porte un identifiant d'arrêt MOTIS, le transport part de ses quais ou y
  arrive (`fromOffsets`/`toOffsets` de durée nulle), sans marche depuis sa position ni arrêt
  voisin. Sans identifiant, MOTIS part de ses coordonnées et compte la marche jusqu'au quai.
  La disponibilité s'évalue à l'heure de départ pour l'accès initial et à l'heure d'arrivée
  pour l'accès final. Seuls les régimes compatibles avec la fenêtre du trajet sont cherchés,
  chacun par sa propre recherche par chemin (par l'accès ou direct ; une ou deux requêtes chacune). Une panne sur l'un d'eux rend tout le
  trajet indisponible, sans meilleur trajet partiel. Le calcul du planning s'arrête alors et le
  plan publié reste (§8). La conversation répond `error`.
  Les durées d'accès réduisent le budget natif et décalent les bornes transmises à MOTIS.
  Si elles dépassent à elles seules la fenêtre du trajet, Tempo évite l'appel par l'accès.
- **Résidences** : uniquement les lieux de base, tous à égalité ; plus de réglage
  `home_place_id` ni d'option HA « zone domicile ». Sans lieu de base, la planification demande
  où l'utilisateur habite. Le lieu de base du jour concerné sert de référence à la lumière du
  jour d'un entraînement dehors sans lieu et à `find_address` sans `near_place_id` (le jour
  même).
- **Trajets** : automatiques pour toute activité qui a un lieu, cours compris ; l'utilisateur
  dit qu'il s'y rend ou en rentre par ses propres moyens, ou d'où il part (`travel_to`,
  `travel_back`, `depart_from` de `create_event` et `update_event` ; pour un cours, seuls
  ces champs se modifient, pour l'occurrence, les suivantes ou toute sa série). Un lieu prévu
  a les mêmes `travel_to` et `travel_back` (décision de l'utilisateur du 07/12, migration
  0036) : faux, « on m'y conduit » (l'utilisateur y est dès son début, d'où qu'il vienne,
  comme téléporté, sans trajet `stay-in:`) ou « je rentre avec ma mère » (à sa base dès sa
  fin, sans trajet `stay-out:`) ; un trajet sans rien à faire sur place (« l'aller en bus, le
  retour en voiture ») est un lieu prévu, jamais une activité. Consigne de la conversation
  (demande de l'utilisateur du 08/12) : « je n'y suis pas allé » retire le lieu prévu
  (`clear_planned_location`), pas seulement son trajet ; « j'y suis déjà » avance son début à
  maintenant, sans trajet aller, sa fin et son retour gardés. Le GPS n'intervient pas (option A du 08/12).
  « Je suis sur le trajet » / « j'y vais maintenant » (décision de l'utilisateur du 11/12,
  option B ; « J'y vais » seul, en réponse à « Tu vas au cours ? », n'en est pas un : §10,
  décision du 19/12) : lieu prévu qui commence maintenant avec son trajet aller, même quand
  l'alternance y place déjà l'utilisateur (sans lui, il reste au dernier lieu atteint par le
  téléphone) ; pour sa résidence du jour, jusqu'à minuit (la résidence est la même
  ensuite : la fin n'est pas un changement de base). Ce trajet en cours (`engine.Heading`,
  `heading_journey`, `planning.service._heading`) part de l'arrêt suivant du véhicule où le
  contrôle de départ a trouvé l'utilisateur à bord avec la même position
  (`vehicle_sighting.ride`, écrit par `worker.trip_tracking.departure_job`), sinon de la position
  fraîche du téléphone, maintenant ; il arrive au plus tôt, il est suivi comme un trajet vers
  un engagement (contrôle de départ, à bord) et le trajet suivant part une fois arrivé. Plus de
  trajet en cours quand le dernier lieu atteint par le téléphone (`phone_place`) est ce lieu
  (même avant son début : l'utilisateur y est allé, puis il est sorti) ou un lieu connu atteint
  depuis son début (il est alors là), sans position fraîche, à moins de 150 m (ou de la
  précision) du lieu, ou sans itinéraire trouvé (l'utilisateur est alors sur place, comme
  avant). Le contrôle de départ ne donne aucune alerte de départ pour ce trajet : seulement le
  suivi à bord. Limite : depuis la position, la recherche d'itinéraire couvre 2 h
  (`DEPARTURE_LOOKAHEAD`) ; un trajet en cours introuvable disparaît sans être signalé ;
  rentrer au dernier lieu connu atteint (« je rentre au kot, je suis sur le trajet » après
  être parti du kot) ne donne pas de trajet en cours (prix de la règle de la promenade : sans
  arrivée mémorisée par lieu prévu, Tempo ne distingue pas les deux) ; passer près d'un lieu
  connu en route arrête le trajet en cours. Revue indépendante du 11/12 : trajet fantôme d'un long lieu prévu
  et alerte « ce sera juste » sur un trajet déjà en cours, corrigés avant publication.
  Consignes du 08/12 (incidents de Lia) : `place_id` `""` retire le lieu d'une activité, à sa
  création comme pour toutes ses portées (un entraînement sans lieu se fait à la base en
  vigueur) ; un trajet vers le lieu d'une activité se corrige sur l'activité, jamais par un lieu
  prévu ; « je suis chez X jusqu'à… » se vérifie d'abord sur l'alternance
  (`get_residence_schedule`).
- **Entraînements** : aucune préférence automatique de jour ni de moment (jours sans cours,
  entre deux cours, matin : retirés à l'étape R5, avec le réglage `training_preferences`).
  Une séance extérieure (`indoor` faux) porte ses conditions de lumière du jour (§5), données
  visibles et modifiables : préférence forte, jamais interdiction (§8). Le jour conseillé et
  l'ordre de la semaine du coach sont ses conditions (source `coach`) ; la semaine reste la
  fenêtre de la séance.
- **Heures transmises au modèle** : les horodatages des résultats d'outils sont convertis
  dans le fuseau configuré avant d'être donnés au modèle (constaté en production : le modèle
  lisait des heures UTC comme locales, cours de l'après-midi et bus annoncés une heure trop
  tôt).
- **Clarification** (dans la conversation, sans couche supplémentaire) : une seule règle de
  la consigne système de l'agent : chaque valeur passée à une modification vient de
  l'utilisateur, d'un résultat d'outil, ou est omise pour garder le défaut documenté du champ ;
  si une valeur manque ou si plusieurs lectures changent ce qui serait modifié (ponctuel ou
  permanent, période, lieu, élément), aucune modification, même réversible : une question, puis
  exécution avec la réponse combinée à la demande en attente. Les champs obligatoires des
  opérations (ex. durée d'accès) restent refusés s'ils manquent. Le modèle est réglé par Lia.
  Vérification faite en 0.6.2, quand Tempo appelait lui-même Gemini, avant Lia :
  avec le vrai Gemini (`gemini-3.5-flash-lite` et `gemini-3.5-flash`, raisonnement « medium »),
  il ne posait plus 18:00 pour « vendredi soir » et demandait « Je vais chez papa » (loger ou
  trajet ? dès maintenant ?) au lieu de créer une exception ; limite constatée alors : le modèle
  léger interprétait parfois une réponse groupée (« juste ce week-end ») pour deux questions à
  la fois. Non refaite avec Claude, le modèle de Lia depuis sa 0.3.0.
- **Itinéraires irréalistes** rejetés : durée porte-à-porte maximale `max_journey_minutes`
  (180 par défaut, réglable en conversation). MOTIS reçoit `maxTravelTime` et utilise son
  plafond natif pour les trajets directs. Tempo renseigne `maxDirectTime` si le budget
  restant est plus court ou si l'utilisateur demande un plafond direct. Tempo revérifie la
  durée du trajet assemblé avec les accès personnels.
  Toutes les activités situées (cours, rendez-vous, entraînements, compétitions,
sessions de tâches situées, études hors base) reçoivent leurs trajets. Un texte de lieu iCal inconnu
bloque le temps sans trajet et est demandé par la synchronisation (ajouter un alias, §6). Un
texte ou un champ de lieu est traduit avant l'écriture par une seule fonction
(`PlaceDirectory.resolve` : identifiant, nom, alias). Un texte qui liste plusieurs
salles (« A.1, A.2 ») désigne le lieu de ses salles quand chacune est un alias du même lieu.
`upsert_place` ajoute (`add_aliases`) ou retire (`remove_aliases`) des alias sans répéter
les autres ni renvoyer les coordonnées ; un nouveau lieu aux mêmes
coordonnées ou au même arrêt MOTIS qu'un lieu connu est refusé (alias à ajouter). La
proximité n'est pas une identité : un arrêt d'accès près de la résidence est un lieu à part,
et deux lieux peuvent porter le même nom. Coordonnées jamais devinées. Une
adresse dite par l'utilisateur est cherchée par `find_address` dans le géocodeur local de MOTIS
(`geocoding: true`, données OpenStreetMap du graphe, rien n'est envoyé ailleurs) ; l'assistant
relit les correspondances et ne crée le lieu qu'avec celle que l'utilisateur confirme.
Un résultat STOP transporte son identifiant MOTIS jusqu'au routage. Le géocodeur déduplique
par identifiant et préserve les gares, quais ou arrêts homonymes distincts. Une destination
dont l'identifiant est devenu introuvable doit être confirmée à nouveau. Les adresses, le GPS
et les lieux saisis manuellement restent routés par coordonnées.

### Données et moteur de transport

Le flux des données de routage est décrit dans [docs/routing.md](docs/routing.md), le relais dans la séquence [D25](docs/model/behaviour.md#d25--sequence-of-the-real-time-relay) et le déploiement dans [D16](docs/model/architecture.md#d16--deployment).

Faits vérifiés par requêtes réelles (23 et 25/11/2026) :
- Belgian Mobility Open Data : 4 GTFS statiques + TripUpdates et Alerts pour TEC, SNCB et
  De Lijn, uniquement par la passerelle authentifiée
  `api-management-opendata-production.azure-api.net/api/gtfs/feed/<op>/...` (centralisée dans
  `transport/feeds.py`), clé **obligatoire** dans l'en-tête `bmc-partner-key`, envoyée à ce
  seul hôte. Aucun accès anonyme. `?format=protobuf` obligatoire pour le temps réel ;
  TripUpdates avec `unroll=off` (arrêts sans prévision omis, données identiques, ~30 % plus
  léger). STIB : GTFS statique seulement. MOTIS est la seule source d'itinéraires : les
  trajets STIB (et tout exploitant sans temps réel) suivent le GTFS statique.
- Quota indicatif (conditions d'utilisation §5) : Standard 12 000/jour et 500/min ; au-delà,
  la passerelle peut répondre 429.
- Clé absente : le relais refuse de démarrer et la mise à jour des données s'arrête, chacun
  avec un message nommant le secret `tempo_bmc_partner_key` ; clé refusée (401/403) :
  journalisée et visible dans `/health` du relais, ou dans le rapport de la mise à jour.
- `/health` distingue `operational`, `degraded`, `stale`, `unavailable` et `invalid` par flux.
  Il publie la date de dernière récupération valide, le timestamp et l'âge du message, la
  latence du portail, les échecs consécutifs, les compteurs des messages et les opérateurs ayant
  seulement du statique. Les compteurs de rapprochement restent dans les journaux MOTIS.
- Les étapes transmettent les heures et quais prévus, les quais indiqués par MOTIS, les arrêts
  intermédiaires signalés supprimés et l'origine de chaque horaire quand MOTIS la publie.
  Les correspondances exposent le temps restant après les étapes de transfert. Le planning
  indique aussi le temps jusqu'au début de l'engagement. iCal et Home Assistant utilisent le
  même rendu, y compris pour un itinéraire de secours, des arrêts supprimés et des marges
  de correspondance. Une marge calculée ne garantit pas la correspondance.
  MOTIS v2.11.4 expose la provenance de la prévision mais ne transmet pas le timestamp
  de l'entité GTFS-RT. Tempo qualifie donc la fraîcheur individuelle de ces prévisions
  d'inconnue dès le calcul et de périmée après 90 s au plus. Ce traitement couvre également
  les prévisions dans les anciennes versions.
- Interrogation : TripUpdates toutes les minutes (l'éditeur publie toutes les 30 s), alertes
  toutes les 5 min, pour les six flux : 5 184 requêtes/jour, soit 43 % du quota (54 % du
  plafond de 80 % que le relais s'impose) ; s'y ajoutent au plus 4 téléchargements statiques
  par jour. MOTIS interroge le relais (interne, gratuit) toutes les 30 s.
- Ce que fait MOTIS nativement (v2.11.4, sources lues) et que Tempo ne refait pas : interrogation
  à intervalle fixe, en-têtes par flux, abandon du temps réel d'un flux en échec
  (`incremental_rt_update: false`), donc retour aux horaires statiques. Ce qu'il ne fait pas,
  seule raison d'être du relais : quota, 429/`Retry-After`, rejet d'un flux périmé, réparation
  des `start_time` TEC.
- Relais (`transport/rt_relay.py`, une seule réplique) : détient la clé, plafonne à 80 % du
  quota, recul linéaire plafonné (5 min par échec consécutif, 1 h au plus). Un 429 suspend
  **tous** les flux (le quota est par compte) jusqu'à `Retry-After` (secondes ou date HTTP,
  jamais raccourci, au moins 5 min) ; un 401/403 est journalisé comme clé refusée. Le relais
  sert les copies pendant 3 min pour les TripUpdates (`RT_FEED_MAX_AGE` : une minute
  d'interrogation plus le retard du portail, jusqu'à 115 s pour le TEC, mesuré le 16/12,
  issue #20) et 10 min pour les alertes. Une copie déjà trop vieille à sa récupération n'est
  pas une panne : il redemande au tour suivant, sans recul, et remet le compteur d'échecs à
  zéro. Il vérifie aussi chaque timestamp de TripUpdate au moment du service. Un en-tête frais permet de relayer les entités sans horodatage individuel et
  les annulations. Les prévisions datées périmées et les timestamps au-delà de la tolérance
  de deux minutes sont filtrés. Le relais répond 503 si un instantané non vide perd toutes
  ses entités utilisables. Les alertes sans timestamp restent consultatives.
  À expiration de l'en-tête, le relais répond 503, puis MOTIS revient
  au statique à sa prochaine interrogation. Le relais rejette les instantanés incomplets ou différentiels, les
  timestamps incohérents et les retours en arrière. Il retire `start_time` des TEC (décalage
  de 12 h en amont, résolution 50 % → 100 %). [Recommandations GTFS Realtime](https://gtfs.org/documentation/realtime/realtime-best-practices/).
- MOTIS route en mode `REALTIME` et fournit les heures et quais actualisés. Une réponse
  contenant un tronçon annulé est une réponse invalide. Les alertes associées par MOTIS sont
  consultatives et celles dont la période chevauche le tronçon sont signalées. Les avis sans
  période sont regroupés par exploitant. Les avis ne changent pas le classement.
- Le worker interroge `/api/v6/refresh-itinerary` sur les itinéraires natifs proches
  (chaque minute dans les deux heures, puis toutes les cinq minutes jusqu'à six heures).
  Les observations enrichissent le trajet publié : le worker n'écrit que `plan_item.observed`
  du trajet, et seulement s'il n'a pas été republié entre-temps. Un trajet par un point
  d'accès garde son itinéraire MOTIS (`access.around`) ; MOTIS ne rafraîchit que la partie
  entre les points de transport, et les étapes d'accès publiées l'entourent de nouveau
  (`access.published_access`) : départ, arrivée et marges restent de porte à porte (issue
  #18). Les créneaux planifiés et les horaires théoriques restent disponibles pour la
  validation et l'affichage. Un changement de quai
  déclenche une notification « Trajet vers … », comme un trajet compromis ; celles d'un même
  trajet se remplacent sur le téléphone (`transport:<trajet>:<message>`, `notification_tag`).
  Comme pour les alertes de départ, les avis et retards de ligne restent dans la description du
  trajet, jamais dans une notification ; un avis s'y écrit dans les mots de l'exploitant
  (« Avis : … »), sans les codes de MOTIS (demande du 11/12). Un trajet compromis (règle au
  §10, « Trajets publiés rafraîchis ») déclenche la replanification locale.
- Les préférences de transport sont des conditions de trajet (§5 ; `set_condition` avec
  `trips`, `delete_condition`, listées par `get_rules`), permanentes ou datées, voulues ou
  évitées. Une stricte retire les trajets qui la manquent ; les poids des souples manquées
  (somme) classent les trajets restants avant l'objectif. Un seul score par trajet
  (`TripConditions.scorer`), le même pour le modèle, la publication (`class_trip`), la
  recherche de la conversation (`search_journey` : tous les trajets, et ceux de l'activité
  d'où il part ou où il arrive) et l'avis de départ (celles que le modèle a appliquées au
  trajet prévu : tous les trajets, les activités qu'il dessert, son lieu de départ prévu,
  quelle que soit la position du téléphone).
- MOTIS national (29/11/2026, De Lijn compris) : import 2 min 47 s sous la limite de 6 Go,
  graphe 2,2 Go, serveur 0,95 Go.

Le pipeline conserve le téléchargement conditionnel et les identifiants des opérateurs.
Il vérifie les colonnes des archives et les références `trip_id`, `stop_id` et
`service_id`, en plus de l'intégrité, d'un effondrement de taille et de la couverture des
dates. Aucune taille maximale arbitraire : le téléchargement et la lecture sont en flux.
`zipfile` (Python 3.13) borne chaque membre à sa taille déclarée, vérifie son CRC et
refuse les entrées qui se chevauchent ; les noms dangereux ou dupliqués sont refusés.
Un disque plein (`ENOSPC`) fait échouer la source sans rien publier. MOTIS charge chaque
membre en mémoire sans limite : un import en échec laisse le graphe courant en service.
Il publie par remplacement de `READY` un lot versionné contenant toutes les sources
requises. Un échec laisse le lot précédent en service. Le superviseur importe le lot exact,
démarre le candidat sur la boucle locale et vérifie santé, itinéraire de référence, arrêts
des opérateurs et routage piéton. Il essaie ensuite le port de service et restaure le
lien précédent en cas d'échec.
Le catalogue belge de Transitous emploie des variantes de sources et, pour la SNCB, un script de
transformation. Son pipeline `gtfsclean` sait réparer et minimiser des flux. Sa compatibilité
avec les identifiants des quatre flux de Tempo demande une recette sur les archives réelles.
Le validateur MobilityData apporterait des contrôles de conformité plus étendus avec un
runtime Java supplémentaire. [Catalogue belge Transitous](https://github.com/public-transport/transitous/blob/main/feeds/be.json) ·
[gtfsclean](https://github.com/public-transport/gtfsclean) ·
[Validateur MobilityData](https://github.com/MobilityData/gtfs-validator).

Contrat de recherche (`search_journey`) : origine et destination quelconques (`place:<id>`,
`activity:<id>`, un cours compris, `gps` pour un trajet immédiat, ou toute
adresse, nom de lieu ou coordonnées cherchés comme par `find_address`, sans rien
enregistrer) ; origine par défaut : la position pertinente au départ (réelle si fraîche et
immédiate, sinon prévisionnelle, réévaluée à l'heure de départ du trajet trouvé ; une
position qui change encore est demandée). Une recherche ne modifie rien : l'ajout au planning reste
un changement distinct et confirmé. Bornes : arrivée
avant, départ après ou plage, par défaut déduites des activités (fin de l'origine, début de la
destination) ; une borne seule ⇒ fenêtre réglable (`window_minutes`, 2 h par défaut, sous la
fenêtre de MOTIS) ; objectif (durée minimale par défaut, arrivée au plus tôt, départ au plus
tard) ; critères (correspondances, marche, profil piéton) ; nombre d'alternatives
(`max_alternatives`, 3 par défaut) ; retour facultatif. Une recherche envoie une ou deux requêtes
`POST /api/v6/plan` avec RAPTOR, sans pagination :
- **Toute la plage** pour le plus court trajet, un objectif opposé au sens de recherche, un
  classement propre au contexte ou une limite de marche totale. `searchWindow` et
  `numItineraries=0` font calculer exactement cette fenêtre en une réponse.
- **Les premiers trajets** pour le départ au plus tard et l'arrivée au plus tôt, sans
  classement ni limite de marche. `numItineraries` compte le meilleur et les alternatives
  voulues : `max_alternatives` en conversation, `JOURNEY_ALTERNATIVES` (3) pour le planning,
  soit 4 par défaut. MOTIS prolonge alors lui-même sa fenêtre jusqu'à les obtenir. Pour N trajets, nigiri (version épinglée par MOTIS v2.11.4) cherche d'emblée
  N + 1 heures : une plage plus étroite est donc calculée en entier.
- **Une seconde requête, au plus.** La prolongation native s'arrête si ses N + 1 premières
  heures sont vides, comme pour Bastogne–Liège la nuit. Si sa réponse n'a aucun trajet
  acceptable avant la borne, Tempo calcule une fois toute la plage. L'intervalle parcouru se
  lit dans le curseur de page de la réponse, qui ne sert jamais à paginer.
- **Limite de MOTIS.** MOTIS refuse une fenêtre de 5 760 min ou plus (`MAX_SEARCH_WINDOW`
  du client MOTIS).
  - La conversation refuse une plage plus longue avec un message clair.
  - La prolongation native n'y est pas soumise.
  - Rien n'est tronqué : une requête de toute la plage plus longue serait refusée par MOTIS,
    donc signalée comme une panne.
  - Les requêtes du planning restent en deçà : une journée locale par table de trajets
    (`day_query`), `DEPARTURE_LOOKAHEAD` depuis la position GPS. `max_journey` borne la durée
    du trajet (`maxTravelTime`), pas la fenêtre.
  - Seule la recherche de faisabilité d'un trajet impossible vers une activité flexible
    s'étend jusqu'à la fin de sa fenêtre (arrivée au plus tôt). Sur une plage plus longue
    dont la requête native revient vide, elle est traitée comme une panne.

Les bornes sont vérifiées aux deux extrémités. Un trajet direct conserve sa durée MOTIS et
peut être placé à l'heure compatible avec l'objectif. Le statut `ok` donne le meilleur trajet
et ses alternatives. Le statut `no_candidate` signale une réponse de MOTIS sans trajet utile
dans la plage, avec la cause quand MOTIS a refusé la requête (HTTP 4xx, réponse mal formée).
Le service indisponible (connexion, délai, HTTP 5xx) donne `error` (routage indisponible). Le
statut `unavailable` indique que le moteur est absent. Les statuts `place_unknown` et
`origin_unknown` signalent une donnée manquante.
Toute sélection d'itinéraire passe par `itinerary.find_trips` (MOTIS calcule, Tempo choisit
selon le contexte) :

| Contexte | Bornes | Objectif |
|---|---|---|
| Aller vers un engagement | départ après l'engagement précédent, arrivée avant le début − marge (10 min) | départ au plus tard |
| Trajet direct entre deux engagements | départ après le premier, arrivée avant le second − marge | départ au plus tard |
| Présence annoncée ou changement de résidence | départ après la fin, arrivée à l'heure annoncée (sinon 6 h) | arrivée au plus tôt |
| Contrôle de départ | départ maintenant, arrivée avant le début − marge ; sinon au plus tôt | départ au plus tard, puis arrivée au plus tôt |
| Recherche en conversation | choisies par l'utilisateur (2 h autour d'une borne seule) | choisi par l'utilisateur |

MOTIS, en mode `timetableView=true` par défaut, calcule le départ porte-à-porte à partir
de l'heure du premier véhicule et de la durée d'accès. Tempo reprend les horaires de
l'itinéraire, établis avec les marches et les attentes de correspondance. MOTIS applique
le nombre maximal de correspondances, la marche par étape, la marche directe et les
paramètres natifs de correspondance et de profil piéton. Tempo contrôle la marche
cumulée si une limite totale est demandée. Le client demande `detailedLegs=false`.
[Contrat MOTIS v2.11.4](https://raw.githubusercontent.com/motis-project/motis/refs/tags/v2.11.4/openapi.yaml#L685).

Un bloc de retour confirmé occupe le planning du départ porte-à-porte à l'arrivée. Le temps
entre la fin de l'engagement et ce départ est disponible au lieu de départ. Pour les activités
flexibles, le passage de correction réserve le retour calculé à ses horaires réels en cas de
chevauchement avec une séance d'étude. Le calendrier iCal et Home Assistant reçoivent les
horaires publiés du bloc. Le capteur de prochain départ utilise le même départ porte-à-porte.

**Retard toléré** (`activity.late_allowed`, « retard toléré » ; décision 7 de la refonte U) :
oui par défaut, non par défaut pour une compétition ; donné ou changé par `create_event` et
`update_event` (une occurrence, ou les modèles de séries), montré par `list_activities` et
`get_schedule`. Pour un cours iCal, il se déduit de l'examen (§6) ; une présence partielle
explicite (« j'arrive à 10 h ») remplace les heures et ne tolère pas de retard en plus. Règle
obligatoire : aucun retard sur un engagement dont le retard n'est pas toléré.

Tolérance (`class_tolerance_minutes`, 10 min par défaut, au plus 30, réglée en conversation) :
pour un engagement à heure fixe ou commencé dont le retard est toléré,
l'utilisateur accepte au plus d'arriver ce nombre de minutes après le début et de partir autant
avant la fin. Elle ne sert qu'au **choix du trajet publié** (`planner._Legs._publish`) : le
modèle CP-SAT réserve toujours le trajet à l'heure (début moins la marge), et le trajet publié
peut être échangé, sur le même arc, contre un trajet qui utilise la tolérance, dans le temps que
le modèle lui a gardé et celui de l'engagement, sans croiser l'étude ni les activités placées.
Tempo cherche dans une seule fenêtre couvrant les bornes tolérées ; le classement
(`travel.class_trip`) ajoute `TOLERANCE_PER_MINUTE` (6, `tempo/const.py`) minutes au coût
d'attente ou de trajet par minute d'écart à la fin officielle ou au début officiel marge
comprise : la tolérance n'est utilisée que pour un meilleur trajet (dix minutes contre plus
d'une heure). Les horaires officiels
priment à coût égal. Un arc fixe impossible à l'heure mais faisable avec la tolérance est publié
avec le trajet toléré (le modèle a gardé le temps du trajet impossible). Le trajet publié se
termine au début officiel, ou après lui seulement de ce qui est réellement consommé. Le
validateur n'accepte un trajet sur un engagement qu'en dehors de sa partie suivie (la
tolérance après son début et avant sa fin, `Stop.tolerance`, nulle si le retard n'est pas
toléré). La tolérance ne change jamais l'heure affichée : les trajets publiés portent l'heure
officielle de début (`event_start`), seule montrée avec l'heure de départ dans les
notifications.

Présence à une séance de cours (`set_class_attendance`, table `class_attendance`, une ligne
par occurrence, clé étrangère vers son activité) : « absent » (pas de trajet, le créneau est
libre), « partiel » (heures d'arrivée et/ou de départ dites par l'utilisateur, dans le cours,
sans tolérance en plus ; ex. partir à 16h pour un train) ou « complet » (retour à la normale,
ligne retirée). Chaque déclaration retire aussi les présences des cours déjà terminés. Un cours
retiré du flux garde sa présence s'il revient. Le cours iCal lui-même n'est jamais modifié ;
`get_schedule` montre la présence déclarée sur la séance.

Le nombre de correspondances sert au départage. Les trois alternatives suivantes
(`JOURNEY_ALTERNATIVES`, aussi le nombre par défaut de la conversation) sont conservées sur
chaque trajet publié. Un trajet publié est `routed` (avec son itinéraire) ou `impossible` :
une réponse de MOTIS sans trajet donne `impossible`, le temps restant bloqué. Si la requête
échoue, aucun plan n'est calculé et le plan publié reste (§8, panne MOTIS). Aucune durée de
trajet n'est inventée. Un trajet impossible empêche le statut `complete`. Une exécution de planification
partage un cache : une requête identique n'atteint MOTIS qu'une fois.

**Profils de trajet** (table `travel_profile`, `planning/profiles.py`, construits par le worker ;
lus par le planificateur de l'étape 6, `planning/planner.py`, encore à côté du moteur en
production) :
- **Contenu.** Pour chaque date de l'horizon de planification et chaque paire ordonnée de
  lieux utilisés ce jour-là, une seule recherche de toute la plage : tous les départs de la
  journée locale, arrivées jusqu'au trajet maximal après minuit, horaire théorique
  (`realtimeMode=OFF`). Elle passe par `itinerary.search` et `AccessRouting` : une requête
  par régime d'accès et par chemin, comme toute recherche. Les réponses sont gardées porte à porte (étapes
  `ACCESS` comprises) avec `journey_payload(complete=True)`. Chaque étape garde mode, ligne,
  direction, opérateur, course et arrêts MOTIS, noms, heures, quais, origine des horaires et arrêts
  intermédiaires ; chaque trajet garde son nombre de correspondances et son identifiant d'itinéraire,
  rafraîchissable par `refresh-itinerary`. Un trajet relu (`journey_from_payload`) se publie
  comme le trajet d'une recherche directe du même horaire (test). Le reste est recalculé à la
  publication (marges de correspondance, avertissements, fraîcheur et statut des horaires) ou
  égal à un champ gardé sur l'horaire théorique (heures et quais prévus ; ni temps réel, ni
  étape supprimée, ni arrêt supprimé, mesuré sur 3 306 étapes). Les avis de service, le temps
  réel et la position GPS ne sont jamais stockés.
- **Lieux utilisés un jour donné** : le ou les lieux de base (les deux un jour de
  changement, quelle que soit l'heure), les lieux prévus qui couvrent une partie du jour, les
  lieux des cours suivis (traduits à la synchronisation) et des activités actives avec trajet (lieu connu,
  aller ou retour, pas sur la journée, durée connue) dont la fenêtre rencontre le jour, avec
  leur lieu de départ. Une activité
  fixe a pour fenêtre son occurrence, une activité flexible peut être placée n'importe quel jour
  de sa fenêtre. Une paire d'un jour part aussi d'un lieu utilisé la veille (un retour après
  minuit). Aucun jour ne part plus d'un lieu d'un jour antérieur (retour à la base chaque soir,
  `engine.home_tonight`) : les paires depuis les lieux du dernier jour antérieur qui en
  utilisait (règle du 29/11) sont retirées ; une paire absente serait cherchée directement.
- **Lecture** (`reader`, `TravelProfile.trips`) : `build_input` lit en
  une requête les profils des dates de l'horizon (et de la veille), en texte, et n'en décode
  un qu'à sa première lecture par le planificateur. La même acceptation
  et le même classement que `find_trips` (`Answer.acceptable`) : bornes de la requête, trajet
  direct placé dans ces bornes, critères, conditions de trajet strictes filtrées, moindre
  poids des souples manquées, puis l'objectif. Les conditions de trajet sont évaluées à la
  lecture : en changer ne demande aucune requête. Une lecture se fait dans la journée du
  profil. Une absence de profil n'est jamais une erreur : le trajet est
  routé en direct.
- **Clé et invalidation.** La clé comprend la version du graphe servi (`feed_version`), les deux
  lieux (clés étrangères supprimées en cascade), la date et `context_hash`. Ce dernier condense
  l'identité de routage des deux lieux (coordonnées, arrêt MOTIS), les régimes d'accès du jour
  (accès par défaut et temporaires, durée, point d'accès) et le trajet porte-à-porte maximal.
  Une modification de lieu, d'arrêt ou d'accès invalide les paires de ce lieu. Un accès
  temporaire invalide seulement les dates qu'il touche, et un nouveau trajet maximal, tout le
  contexte. Une nouvelle date de l'horizon s'ajoute. Les dates passées, les paires inutilisées
  et les contextes changés sont supprimés. Un profil invalidé est absent, jamais faux : la
  lecture recalcule `context_hash`.
- **Version servie.** Le worker n'a pas accès au volume de `READY`, et un nouveau `READY` n'est
  servi qu'après un import réussi. La version est donc lue chez MOTIS : condensé des jauges
  `nigiri_timetable_*` de `/metrics` (premier et dernier jour, lieux, courses, courses × jours
  par jeu de données). MOTIS v2.11.4 les calcule une fois depuis l'horaire statique chargé
  (`src/endpoints/metrics.cc`) : elles ne changent ni avec le temps réel ni au redémarrage, mais
  à chaque import (`first_day: TODAY`). Les dates après le dernier jour servi ne sont pas
  construites. Limite : un nouvel import le même jour, avec seulement un nouvel OpenStreetMap,
  garde la même version.
- **Versions.** Seule la version servie est gardée. Quand MOTIS répond à `/metrics`, chaque
  tour du job supprime d'abord les lignes de toute autre version, puis complète la version
  servie. Après un nouvel import, les paires pas encore reconstruites sont absentes, donc
  routées en direct. Quand MOTIS ne répond pas, rien n'est supprimé ; aucun plan n'est alors
  calculé (§8, panne MOTIS), les profils ne remplacent jamais MOTIS en panne. La lecture
  n'interroge jamais MOTIS, et la table ne garde jamais deux versions.

## 8. Planification

### D10 — Replanification

Diagramme d'activité : [D10](docs/model/behaviour.md#d10--replanning).

`replan` appelle le planificateur unique, à trajets intégrés (`planning/planner.py`, `plan`,
fonction pure, décrit plus bas). `planning/engine.py` porte ses entrées et son résultat
(`PlanningInput`, `PlanningOutcome`) et les règles partagées : chaîne des trajets et présence
(`route_outings`), conclusion, capacités et validation. Engagements fixes (cours, examens,
compétitions, activités fixes et en cours) → chaîne des trajets lus dans les
tables → un seul modèle (`scheduler/solver.py`) pour les séances de toutes les activités
flexibles, une seule forme de demande (`scheduler.model.Demand` : minutes à placer, bornes des
séances, un bloc ayant min = max = minutes, début, échéance, intervalles permis, conditions
souples, prédécesseurs, séances publiées), et leurs trajets → validateur indépendant
(`scheduler/validate.py`, une seule validation) sur le plan final. Deux encodages d'une
demande : découpée et sans trajet, des familles quotidiennes de séances de début et de durée
variables ; sinon des séances de durée fixe à des débuts énumérés (un bloc, ou les séances
d'une demande découpée située, coupées par la seule fonction `scheduler.model.split`, aussi
utilisée par le démarrage glouton). Les séances en cours d'une activité sans
trajet restent des séances gardées (`PlanningInput.kept`) ; les autres sont des engagements de
la chaîne. MOTIS
indisponible (sa sonde au début du calcul, ou une recherche sans réponse : connexion, délai,
HTTP 5xx) : aucun plan n'est calculé, le plan publié reste tel quel (« Pannes » plus bas). Une
requête que MOTIS refuse (HTTP 4xx, réponse mal formée) n'est pas une panne : aucun trajet pour
elle, le trajet est impossible avec cette cause et le plan est publié. Les tables lisent les profils de
trajet (§7, `TravelProfile.trips`). Domaine
d'une lecture de profil :
- `TravelProfile.trips` applique les bornes, la marche maximale et les conditions de
  trajet. Il n'applique ni `max_transfers` ni `options` : MOTIS applique ces critères
  pendant la recherche, et le profil a été cherché sans eux.
- Il ne contient aucun temps réel : horaire théorique seulement.
- Une fenêtre se limite à la journée du profil : départs de la journée locale, arrivées
  jusqu'au trajet maximal après minuit.
- Le planificateur route en direct ce qui sort de ce domaine : origine GPS ou paire sans
  profil (une recherche de la journée, temps réel compris).

Un changement du format stocké ou des paramètres de la recherche des profils (fenêtre, mode
théorique, critères transmis à MOTIS) impose de vider `travel_profile` dans la migration qui
l'accompagne : ni la version servie ni `context_hash` ne les couvrent.

La demande de recalcul porte une révision (`replan_state.revision`, nouvelle à chaque
demande). Le service acquitte la révision lue avec les entrées dans la transaction qui publie
le plan. Un calcul rejeté, une simulation ou un arrêt laisse la demande disponible. Une
écriture concurrente est préservée.

Chaque demande dit ce qui l'a faite (`replan_state.reasons` : `ics`, `transport`, `place`,
`departure`, `series`, `proposal`, `operation`), cumulé sans doublon tant qu'elle attend, dans
l'écriture même (une demande concurrente garde son motif). L'audit `replan` de chaque calcul
porte `reason` (qui l'a lancé : `requested`, `nightly`, `stale`, `assistant`…), `causes` (les
motifs de la demande lue, absents sans demande), `solver_status`, `objective`, `bound` (meilleure
borne prouvée), `prepared_seconds` (du début du calcul au solveur, trajets compris) et
`solver_seconds`, réponse du solveur absente comprise (issue #9). L'unité est le calcul : un plan
rejeté, ou une demande arrivée pendant le calcul, garde ses motifs pour l'essai suivant, qui les
audite de nouveau.

**Contraintes dures** (solveur et validateur, jamais relâchées) :
- aucun chevauchement entre engagements, trajets, périodes incertaines, séances et activités ;
- les conditions strictes (§5) : chaque séance tient dans une plage continue de ce que les
  conditions strictes de son activité permettent (`allowed` : sa fenêtre moins ses évitées
  strictes, dans ses voulues strictes, la nuit comprise, moins la base inconnue pour un
  entraînement sans lieu : période incertaine, lieux prévus qui se chevauchent) ; les
  trous d'une journée entre deux intervalles permis ont leur propre non-chevauchement avec les
  séances, partagé par les demandes aux mêmes trous. Jamais sur un engagement fixe, un élément
  commencé, ni sur un trajet ;
- échéances (une seule sorte) : aucun travail après sans l'accord de l'utilisateur ;
- un entraînement par jour (demande du 08/12) : le calcul ne place jamais un entraînement
  flexible le jour local d'un autre entraînement. Les jours des entraînements fixés (heure fixe
  ou commencés : décidés par l'utilisateur) sortent de son `allowed` (`engine._demand`) ; entre
  flexibles, au plus un par jour (`solver._add_training_days`, vérifié par `validate_plan`).
  Deux entraînements le même jour ne viennent que d'une décision de l'utilisateur (les deux
  fixés ou commencés ; un entraînement tenu à une heure donnée reste flexible pour cette
  règle). Sans autre jour possible, l'entraînement flexible n'est pas placé
  (signalé). Une compétition n'est pas un entraînement. Les séances d'une même activité
  découpée peuvent tomber le même jour : c'est un seul entraînement (réponse de l'utilisateur
  du 09/12) ;
- éléments en cours gardés tels quels ;
- l'ordre (`{after}`) : une séance jamais avant la fin de chacune des séances placées des
  activités qu'elle suit, en paires explicites (une séance absente ne rompt pas l'ordre des
  autres ; un prédécesseur commencé ou fixe n'est pas ordonné) ;
- trajets faisables (trouvés par MOTIS) ;
- séquence physiquement possible (`validate_journeys`, sur le plan final) : jamais deux
  trajets en même temps ; chaque trajet part de là où est l'utilisateur (activité ou arrivée
  précédente du jour) et l'engagement suivant est à sa destination ; un trajet ne recouvre un
  engagement dont le retard est toléré que dans la limite de sa tolérance, jamais sa partie
  suivie, et ne recouvre jamais un autre engagement. Deux
  engagements fixes simultanés à des endroits différents sont un conflit de sources (signalé
  pour arbitrage), pas une erreur de trajet : où est l'utilisateur pendant eux et jusqu'à leur
  fin est inconnu. La position est aussi inconnue quand la base l'est, à un engagement rejoint
  depuis un lieu inconnu et à partir d'un trajet impossible, même sans durée (aucun temps
  entre deux engagements : il est signalé, le plan est partiel) ; un départ depuis le lieu
  même de l'engagement n'a pas de trajet. Un plan n'est jamais refusé pour ces cas ;
- longueur des séances : une activité d'un bloc toute sa durée ; découpée, entre les bornes de
  son activité (par défaut jusqu'à 120 min pour l'étude et les tâches, sans séance minimale :
  seule la grille borne la plus courte ; issue #47), sur la grille
  (`session_preferences.granularity_minutes`, 15 min) ; jamais plus de travail que le reste
  arrondi à la grille (`Preferences.to_plan`, appliqué aussi par le validateur) : quand une
  séance minimale est demandée pour l'activité, un reste plus court qu'elle n'est pas placé et
  ne donne aucune alerte (ni travail non planifié, ni échéance non couverte, ni alerte de
  rythme).

**Préférences souples** (coûts du solveur, jamais plus fortes que placer le travail) : les
conditions souples (§5 ; lumière du jour, jour conseillé et heure souhaitée compris) ;
stabilité ; répartition régulière jusqu'à l'échéance ; règles de séance de toute activité
découpée, située comprise (une activité, jamais une matière devinée par les titres) : pas deux
séances de la même activité à moins de 60 min, pause de 15 min après chaque séance, séances de
la durée maximale (une demande située est coupée en séances maximales) ; une séance plus
courte que la moitié de cette durée est évitée, jamais interdite : un reste court est partagé
avec la séance qui le précède (2 h 10 : 75 + 60, pas 120 + 15 ; `model.split` pour une
demande située, `BRIEF_SESSION_COST` pour les autres ; issue #47).

**Poids unique** : aucune priorité réglable. Laisser une minute non planifiée coûte
`UNPLANNED_PER_MINUTE` (5 000) pour tout ce que Tempo place, quelle que soit la catégorie
(étude, tâche, entraînement, sortie) ; aucune catégorie n'est planifiée avant une autre (un
seul modèle). Un seul départage (décision de l'utilisateur du 03/12) : une minute non placée
du travail daté (étude ou tâche avec échéance ; pas la fin de fenêtre d'un entraînement ou
d'une sortie) coûte `UNPLANNED_DUE_PER_MINUTE` (5 001). À créneau égal, le travail avec échéance passe avant le
travail sans échéance, quel que soit l'ordre des données ; ce n'est pas une priorité
réglable et les préférences ne changent pas. Le placement total reste dominant : deux plans
qui laissent des totaux différents diffèrent d'au moins un pas de placement (15 min d'étude,
ou le PGCD avec les durées des activités), et le départage ne compte qu'un point par minute
avec échéance échangée. Tant que les minutes avec échéance du calcul restent sous 5 000 fois
ce pas (toujours sur un horizon de 14 jours avec des durées multiples de 5 min), jamais une
minute de plus n'est laissée non placée (`solver._Builder._dominance`).

**Coefficients** (`const.py`, équilibre vérifié par `tests/test_scheduler.py`) :

| Coût | Valeur | Rôle |
|---|---|---|
| Condition voulue souple non tenue | poids (15 000 par défaut) + 10 par minute d'écart à la plage la plus proche, entre jours aussi | `PREFERRED_WEIGHT`, `CONDITION_PER_MINUTE` |
| Lumière du jour, entraînement dehors | 30 000 + 10 par minute d'écart (condition voulue du jour) | `DAYLIGHT_WEIGHT` ; plus forte que l'heure souhaitée |
| Condition évitée souple touchée | poids + 10 par minute de chevauchement | « plutôt pas » |
| Stabilité | 4 000 / (jours d'avance + 1) + décalage | demain 2 000, dans une semaine ~500 |
| Au-delà de la part quotidienne régulière | 1 par minute | répartition jusqu'à l'échéance ; plus faible que la longueur des séances : une séance de la durée préférée n'est pas coupée en plus courtes pour égaliser les jours, tant qu'elle fait moins de 200 min (issue #47) |
| Même activité rapprochée / pause manquée / séance plus courte que le maximum | 400 / 150 / 100 | par séance d'une activité découpée (`SAME_ACTIVITY_COST`) |
| Séance plus courte que la moitié du maximum | 200 de plus | `BRIEF_SESSION_COST` : plus qu'une séance courte, donc un reste court est partagé plutôt que laissé seul |

La somme des préférences et de la stabilité reste inférieure au coût de laisser une minute
de plus non planifiée, quels que soient les poids des conditions : le poids du placement est
multiplié par le plus petit facteur qui la domine (`solver._Builder._dominance` ; un poids
énorme peut dépasser les entiers de 64 bits de CP-SAT, aucune borne ajoutée). Une séance à début énuméré lit le coût de chaque condition à chaque début candidat
(`solver.condition_cost`, la seule implémentation) ; une séance d'une famille, de début et de
durée variables, en suit la forme linéaire (voulue : une plage candidate parmi celles du jour, la
dernière avant et la première après, avec l'avance et le retard à y rentrer ; évitée : le
chevauchement exact de chaque plage du jour, par un minimum), vérifiée égale à
`condition_cost` par un test paramétré. Le démarrage glouton place d'abord les familles là où
aucune de leurs conditions souples ne coûte (séances coupées par `split`), et ses indications couvrent les variables de ces formes
linéaires (`_Builder.hinters`) : le départ est une solution complète.

La part quotidienne régulière vaut le travail restant divisé par les jours utiles avant
l'échéance, au moins une séance de la durée maximale (120 min par défaut).

**Valeurs par défaut configurables** (`const.py`, `SETTING_DEFAULTS`, modifiables en
conversation, la valeur en base prime) : horizon 14 jours, marge d'arrivée 10 min (examens
compris), tolérance 10 min (seulement si le retard est toléré : jamais pour un examen ni, par
défaut, une compétition ; au choix du trajet publié), notification du trajet ouverte 60 min
avant le départ (`departure_notice_minutes`),
trajet maximal 180 min ; valeurs générales des séances (`session_preferences`) : grille
15 min, pause 15 min, écart de 60 min entre deux séances d'une même activité
(`min_gap_same_activity_minutes`) ; les bornes des séances sont sur chaque activité (jusqu'à
120 min, la plus longue préférée, sans séance minimale par défaut, pour l'étude et les tâches
fractionnables).

**Horizon** : plan détaillé glissant de 14 jours par défaut (réglage `horizon_days`). Une
activité découpée dont l'échéance est plus lointaine planifie maintenant la plus grande de deux
parts : sa part proportionnelle à son temps autorisé de l'horizon, et ce que la capacité connue après l'horizon ne pourra pas absorber, jamais moins
d'une séance qui n'est pas brève (la moitié de la séance préférée, ou la séance minimale
demandée si elle est plus longue : `model.enough` ; un travail plus court qu'une séance
minimale demandée n'est pas planifié). Les échéances
sont prises dans l'ordre (la plus proche d'abord, avec le travail des précédentes) et la
capacité tient compte du temps que les conditions strictes de l'activité permettent (la nuit
comprise ; les conditions souples n'en retirent rien), des cours et des événements fixes
connus jusqu'à l'échéance (iCal sur 60 jours). Si le travail cumulé dépasse la capacité avant une échéance,
un avertissement est notifié.

**Stabilité** : déplacer un élément publié coûte d'autant plus qu'il est proche (nombre
d'éléments déplacés, amplitude du décalage, temps restant), le jour même compris : un simple
coût, jamais un épinglage.
Mode `global` uniquement sur demande explicite (stabilité ignorée, en cours protégé, heure
donnée tenue par sa condition). Les séances précédentes des familles encore admissibles alimentent les
indications de démarrage de CP-SAT avec les créneaux gloutons. Chaque séance ne peut tenir lieu
que d'une seule séance antérieure dans le coût de stabilité.

**Publication** (`planning/service.py`, `replan`, dans la transaction du calcul) : le plan
calculé devient les lignes de `plan_item`, chacune gardant son identifiant.
- Séances (une seule publication, `_publish_sessions`) : les séances en cours
  restent telles quelles, les séances passées aussi sauf celles des activités que ce calcul
  place (une activité de travail a déjà ses séances passées manquées). Les autres séances
  prévues sont appariées activité par activité aux nouvelles : par début le plus proche, puis
  durée la plus proche (puis ancien début, nouveau début), une à une, sans limite de distance
  (un changement de jour est un déplacement). Une séance appariée est déplacée (début changé)
  ou redimensionnée ; les autres sont retirées ou ajoutées. Le même appariement vaut en mode
  `global`.
- Trajets : par ancre (`TravelBlock.anchor`, posée par le moteur), réécrits à chaque calcul
  (l'observation du worker repart de zéro), ajoutés ou retirés.
- Une tentative rejetée n'est pas publiée ; son résumé garde ses trajets non `routed`
  (`journeys_with_problems`, lus par `explain_plan`).

Le diff (`summary.diff`) se lit par activité : séances ajoutées, retirées, déplacées (de, à ;
décalage total), redimensionnées et gardées (une séance terminée n'est plus comptée retirée) ;
trajets changés
(horaires, statut, lieux, tronçons, quais, avertissements ; jamais l'état temps réel ni
l'observation du worker). Une heure fixée par `update_event` est déjà dans le plan : le résultat
de l'opération rapporte ce déplacement, le calcul suivant seulement ce qu'il induit.

**Opérations automatiques** : synchronisation iCal (immédiate), réoptimisation (le jour même
compris : tout ce qui n'est ni fixe, ni commencé est replacé librement, une heure donnée
tenue par sa condition),
nouvel essai après une panne MOTIS, rappels, contrôle de départ.

**Opérations soumises à accord** (`proposal`) : changement du coach sur une séance protégée,
planifier au-delà d'une échéance (nouvelle échéance
simulée par `update_event` (`deadline`) puis `plan_now` `dry_run`, appliquée sur accord). Une activité tenue à une heure donnée ne bouge qu'une fois sa
condition retirée ou remplacée par l'utilisateur.

**Diagnostics** : le moteur émet des points typés (`Issue` : code, sujet, texte) ; le résumé
garde leur texte. Une notification de point à vérifier a pour clé son code et son sujet (le
titre de l'activité, la liaison, la tâche), une alerte de charge (`pace:`) sa tâche et son
échéance, jamais la formulation : un même point garde sa notification quand ses chiffres
changent, et un point qui n'est plus soulevé est résolu (un seul cycle de vie pour les
points, questions et alertes de charge).

**Situations et statuts** (`summary.status`) : `complete` (tout est placé, tous les trajets
trouvés par MOTIS, aucune question en attente) ; `partial` (travail ou activité non placé,
trajet impossible, question ouverte : détail dans le résumé) ; `no_solution` (solveur sans
réponse dans son temps : inconclusif, l'ancien plan reste) ; `invalid` (violation : rien n'est
publié). Échéance impossible : la partie réalisable est planifiée, `deadline_misses` et
`deadline_capacity` (minutes nécessaires et libres) l'expliquent ; Lia propose une nouvelle
échéance et la simule (`update_event` puis `plan_now` `dry_run`). Une échéance déjà passée
avec du travail restant (étude ou tâche, hors occurrence d'un objectif récurrent dont la
période est finie) est signalée (`deadline_passed`).

**Pannes et informations manquantes** : lieu iCal inconnu ⇒ question, temps bloqué autour du
cours (au plus le trajet maximal), reste du plan publié ;
panne MOTIS (sonde au début du calcul, ou première recherche sans réponse : connexion, délai,
HTTP 5xx) ⇒ aucun nouveau plan : rien du calcul interrompu n'est gardé (séances manquées
comprises, retrouvées au calcul suivant), le plan publié reste inchangé (aucune version
enregistrée, demande de recalcul non acquittée) ; une coupure courte (redémarrage de MOTIS)
reste silencieuse : seule une panne encore là au moins `REPLAN_RETRY_AFTER` après l'essai
précédent, lui aussi en échec (`job_run`, `replan_state.attempt_at` ; un essai plus tôt, sur une
nouvelle demande, ne compte pas), est notifiée (`routing_outage`, « Trajets indisponibles : Tempo ne peut pas calculer
les trajets pour le moment. Ton planning actuel est gardé et sera mis à jour dès que
possible. », une par jour, résolue au prochain plan publié ; demande de l'utilisateur du
11/12) et le worker réessaie après
`REPLAN_RETRY_AFTER` (15 min) ; en conversation, `plan_now` répond que le routage est
indisponible et que l'ancien planning est gardé ; solveur sans réponse ou violation ⇒ l'ancien
plan reste actif. Une panne technique ne détruit jamais le dernier plan valide.

**Planificateur à trajets intégrés** (`planning/planner.py`, `plan`, étape 6 de la refonte E,
seul planificateur depuis l'étape 6e) :
- Tables de trajets : pour chaque paire de lieux et date lue, le profil (`PlanningInput.profiles`,
  sauf paire d'un trajet publié compromis, tant qu'il reste publié : `service.compromised_pairs`,
  §10), sinon une recherche directe de la journée (temps
  réel, accès compris) ; depuis la position GPS, une recherche jusqu'à l'horizon du contrôle de
  départ. Chaque table est lue ou cherchée une fois ; une fenêtre à cheval sur minuit lit les
  tables des deux jours. Le choix y est celui du routage (départ au plus tard arrivant à temps
  et partant après l'événement quitté, arrivée au plus tôt pour un retour, conditions de
  trajet : une table par portée, celle de tous les trajets partagée, une à part pour les
  trajets d'une activité qui a les siennes). Un engagement fixe que les conditions strictes
  rendent inaccessible reste un trajet impossible (son temps gardé, plan valide) : l'alerte
  `impossible_connection` (ou `no_return`) nomme les conditions strictes que manque le trajet
  trouvé sans elles, calculé seulement dans ce cas.
- Une seule implémentation d'un trajet (`_Legs`, contrat `engine.Legs`) lit ces tables :
  la chaîne fixe (`route_outings` sur les engagements, toujours à l'heure) et les
  trajets de chaque activité à chaque début, par les règles de la chaîne (`leaving`,
  `_start`, `_since`). Le trajet d'arrivée d'une activité passe
  par `_Network._into` : aucun pour un aller propre, depuis son lieu de départ s'il en a un,
  sinon depuis la base déclarée avant elle, une fois l'utilisateur arrivé à cette base dans
  les deux cas (`engine._since`, la règle de la chaîne ; une activité au lieu même de cette
  base commence au plus tôt à cette arrivée) ; après un nœud fixe, la chaîne repart de celui
  qui finit le dernier (engagements simultanés) et le trajet suivant attend la fin de la partie
  comme dans la chaîne (`_Network._back` : arrivée du retour, ou changement qui met en
  vigueur la base atteinte avant lui, `engine._late`) ; le premier trajet du plan se décide
  comme la première partie de la chaîne (`engine._start`) ;
  après une activité dont l'utilisateur rentre par ses propres moyens, l'activité suivante est
  rejointe depuis la base (`_Network.resume`, que `_Network.link` partage, parti après sa
  fin), et
  cette activité n'a ni retour ni arrêt (`Chain` neutre).
- Un seul modèle (`scheduler/solver.py`, `PlanningProblem.travel`, toujours présent : un plan
  sans activité située a un circuit réduit à la position de départ) : circuit ouvert des nœuds
  situés fixes, chaque activité située insérée dans un intervalle ou absente, chaque arc pris
  de sa seule façon (`Passage`, à l'heure). La fin d'un lieu prévu où l'utilisateur se trouve
  alors dans la chaîne fixe (`Outings.starts` de `_Circuit.outings`) est un nœud fixe où la
  chaîne repart (`_Node.stay`), si son retour est routé : aucun trajet
  n'y mène (la chaîne s'arrête avant, comme en fin d'horizon), et une activité insérée juste
  avant doit y laisser l'utilisateur avant cette fin (`engine._at_end`), sinon elle n'est pas
  insérée là ; sans activité insérée après lui, son intervalle porte le retour du lieu
  prévu (reconnu par son ancre `stay-out:`) ; une activité insérée part du lieu prévu après
  sa fin, le même jour, à la place de ce retour (`engine._leaves_from`). La publication arrête la
  chaîne aux mêmes nœuds (`route_outings(starts=...)`) et planifie avec les changements de base
  de la chaîne fixe, sans en reporter aucun (`engine.joined`, une fois). Deux activités
  d'un même intervalle se suivent comme `leaving` les enchaîne : directement, ou par un arrêt
  selon la règle du retour (§7, `engine._back_to` : base atteinte avec 1 h 30 avant le départ
  vers la seconde, retour à la base quand elle change pendant la première ou qu'un lieu prévu
  couvre la nuit, vers un lieu prévu qui commence après elle, rien quand la base change dans
  la nuit), puis depuis la base de la seconde. Les trajets d'une activité insérée évitent les engagements,
  les séances en cours et les périodes incertaines ; ceux entre deux nœuds fixes ne
  contournent que ce que le modèle place.
- Tolérance (refonte U, R3) : hors du modèle, qui vise toujours le début moins la marge. À la
  publication seulement, sur un arc vers ou depuis un engagement dont le retard est toléré, la
  règle 6:1 de `travel.class_trip` (une minute de tolérance contre six minutes de trajet et
  d'attente) choisit parmi les trajets qui restent dans le temps gardé par le modèle et celui
  de l'engagement, sans croiser l'étude ni les activités placées (§7). Conséquence acceptée :
  le modèle ne libère jamais de temps avec la tolérance (une activité ou une séance qui ne
  tient qu'en arrivant en retard n'est pas placée).
- Placer domine : 5 000 par minute non placée pour tout ce que Tempo place ; ce poids est
  multiplié par le plus petit facteur qui rend
  toute différence de placement (un multiple de 5 000) plus chère que la somme bornée de toutes
  les préférences et de la stabilité. Plus de plafond de séances par activité et par jour.
- Budget : `solver_seconds` compte depuis le début du calcul (tables, chaîne, modèle) ; une
  seule résolution.
- Trajets publiés : ceux que le modèle a réservés (`PlanResult.passages`, chaque `Passage`
  porte ses `TravelBlock`), jamais recalculés ; `route_outings` ne fait que les ancrer et en
  tirer problèmes et questions. Le validateur indépendant décide en dernier : un plan qu'il
  refuse est `invalid`, rien n'est publié et le plan publié reste (notification
  `plan_rejected`, mécanisme commun à toute violation ; plus de seconde résolution ni de
  retrait des activités en faute depuis l'étape R5).
- Panne MOTIS (sonde `check` du service de routage au début du calcul, ou recherche sans
  réponse, publication comprise) : `RoutingUnavailableError`, le calcul s'arrête sans
  résultat ; aucun trajet n'est lu d'un profil à la place de MOTIS. Une seule classification,
  pour tous les appels MOTIS (`MotisClient._call`) : connexion, délai et HTTP 5xx sont une
  panne ; HTTP 4xx et réponse mal formée refusent la seule requête (`RoutingRefusedError` ; pour
  une recherche de trajets, `PlanPage.refused`, porté par `Answer.refused`) : trajet impossible,
  cause ajoutée au texte de `impossible_connection` ou `no_return` (seulement un refus des jours
  des tables lues pour ce trajet). Une page refusée n'est jamais enregistrée dans les profils ;
  une sonde refusée (santé, jauges de l'horaire) est une panne.

**Performance** : un calcul dispose de 30 s dans le worker (`WORKER_SOLVER_SECONDS`) et de
20 s dans la conversation (`CONVERSATION_SOLVER_SECONDS`, `plan_now` et simulation), comptées
depuis son début, pour une seule résolution (démarrage glouton, arrêt sur borne prouvée).
Ces valeurs initiales seront ajustées sur mesure.

### Diagnostic des résultats

Les statuts d'un calcul et leur publication sont dans [D10](docs/model/behaviour.md#d10--replanning).

Exemple vérifié par test : « 50 h de chimie avant demain » ⇒ statut `partial`, minutes non
planifiées par activité, échéance signalée comme manquée, jamais comme réussie. `explain_plan`
donne pour chaque échéance manquée la cause chiffrée
(`deadline_capacity` : minutes nécessaires et minutes autorisées libres avant l'échéance, après
engagements, trajets et entraînements). Le calcul de capacité représente l'union des fenêtres
libres et s'arrête aux limites de l'activité et de l'horizon. L'effort (`effort`) distingue les
minutes réservées, avant et après l'échéance, et les minutes restant à faire ou à placer. Une
séance en cours tardive reste réservée et laisse l'échéance non couverte.
La capacité optimiste ignore les activités flexibles. Elle donne un manque minimal chiffré
dans l'horizon courant. Les noyaux CP-SAT nécessiteraient de rendre obligatoires des contraintes
que le modèle optimise aujourd'hui avec le reliquat. Le diagnostic garde la distinction entre
capacité prouvée et résultat partiel, avec un seul modèle. [Assumptions CP-SAT](https://github.com/google/or-tools/blob/v9.15/ortools/sat/docs/troubleshooting.md).
Lia propose ensuite une nouvelle échéance à l'utilisateur et la simule (`update_event` puis
`plan_now` `dry_run` : aperçu, rien de publié) ; élargir une disponibilité se simule de même
(les heures à ouvrir sont un choix de l'utilisateur). Rien n'est appliqué sans accord.

## 9. Validation, propositions et concurrence

### D14 — États d'une proposition

Diagramme d'états : [D14](docs/model/behaviour.md#d14--proposal).

- **Un seul mécanisme d'accord** : la proposition (`coach_plan_change`, `plan_changes`)
  enregistre l'empreinte de son entrée (`input_revision`). À l'accord,
  une empreinte différente rend la proposition obsolète. Le prochain aperçu d'un lot
  conversationnel doit être demandé à Lia. L'empreinte d'un aperçu (`store.proposal_revision`)
  est la version active et la demande de recalcul en attente, hors temps réel (issue #2) : une
  version que le worker publie pour une demande dont les seuls motifs sont `transport` ou
  `departure` (`const.REALTIME_CAUSES`) est remontée jusqu'au plan qu'elle remplace
  (`summary.previous`, `store.real_time_plans`), une demande en attente de ces seuls motifs est
  ignorée. Un autre motif (`ics`, `place`, `operation`…) rend toujours l'aperçu obsolète,
  sans motif distinct pour le lieu atteint par le téléphone (décision de l'utilisateur du
  19/12). L'empreinte d'un aperçu est lue au début des changements du tour, après ses
  décisions, sous le verrou du planificateur (`requests._prepare`, `Turn.revision`) : une
  demande écrite pendant son calcul (le contrôle de départ attend la ligne que tiennent les
  étapes, puis l'écrit dès leur annulation) n'y entre pas, et l'accord la trouve changée. Le
  plan publié à l'accord porte les trajets de l'aperçu : les motifs temps réel survenus depuis
  l'aperçu (`store.real_time_since`, lus avant le rejeu) sont redemandés après la
  publication, et le worker recalcule comme d'habitude. La demande de recalcul en attente au
  début de l'aperçu, à laquelle son plan répond (`details.answers`), n'est pas redemandée,
  qu'elle attende encore à l'accord ou que le worker y ait répondu entre-temps (chaque plan
  publié garde la demande à laquelle il répond, `summary.request`). Un aperçu périmé par une
  séance commencée ou finie, ou un trajet parti (`proposals.decide`, `out_of_date`), suit le
  même chemin qu'une empreinte différente.
  L'accord retient la ligne de la demande de recalcul dès son début, sous le verrou du
  planificateur (`store.hold_replan_request`) : le plan publié répond à la demande lue à ce
  moment-là ; une demande écrite pendant l'accord par le contrôle de départ (`place`,
  `departure`, sans verrou du planificateur) attend la fin de l'accord, puis reste demandée.
- Conflits entre engagements de toutes catégories (cours, compétitions, rendez-vous fixes,
  activités et séances commencées), détectés en un seul
  endroit (`planning/engine.find_conflicts`) et repris dans le résumé de chaque version, même
  rejetée : chacun produit une notification de conflit (`fixed_conflict`, `race_conflict` avec
  une compétition) ; rien ne bouge, l'utilisateur arbitre. Une activité déjà commencée n'est
  jamais déplacée. Une heure donnée n'est pas un engagement : un engagement fixe qui la
  recouvre laisse l'activité sans créneau (signalé), jamais ailleurs.
  Changement iCal (même le jour même) : le cours officiel est enregistré immédiatement et la
  réoptimisation replace ce qu'il déplace, sauf ce qui est commencé ou tenu à une heure
  donnée. Les rappels relatifs suivent
  le planning publié, jamais une proposition.
- Accord et refus se font en conversation, en langage naturel (§4). Objectif : éviter les
  modifications involontaires, sans sécurité excessive pour un usage personnel. Garanties :
  aucune opération du catalogue ne décide une proposition ; `decide_proposal` n'existe que dans
  un tour ouvert par un message de l'utilisateur (`start_turn` de Lia) et seulement sur une
  demande en attente avant ce message (une proposition d'une source créée entre deux tours
  est décidable), jamais sur une demande préparée ou révisée pendant le tour, ni après un
  changement préparé dans le tour ; une panne du modèle annule tout le tour ;
  révision, échéance et rejeu sont vérifiés par `proposals.decide` sous le verrou du
  planificateur ; la réponse affiche le fait réel. Limites : la décision repose sur
  l'interprétation du modèle (erreur possible) ; un contenu importé lu pendant le tour pourrait
  l'influencer ; un « oui » est attribué à l'utilisateur parce qu'il arrive comme message de
  `start_turn`, que seul le jeton de Lia ouvre (Claude décide par `confirm_changes`, §2).
- Les questions du planificateur et des sources passent par
  `db.store.notify` (dédupliquées par clé). Les notifications
  `question` persistantes (redémarrages compris) avec leur échéance (`due_at`) et leur
  résolution (`resolved_at`, distincte de l'affichage : Home Assistant acquitte à la remise
  sans répondre).
  - Sujet d'une question (`notification.subject`, #36) : son type et l'élément concerné,
    tenu à jour comme son texte quand elle est reposée. Lieu iCal inconnu :
    `{"type": "location", "feed": <flux>, "text": <lieu indiqué>}` ; « tu vas au cours ? »
    (§10) : `{"type": "attendance", "activity": <cours>}`, plus `"trip": <trajet>` quand la
    notification de ce trajet la pose ; durée d'un élément d'une source à
    confirmer (`domain.ops.ask_to_confirm`) : `{"type": "duration", "activity": <élément>}`.
    Examen incertain (`planning.service.build_input`) : `{"type": "exam", "activities":
    [<cours>, …]}`, le premier cours de chaque série enregistrée de ce titre, y compris celles
    que le calcul ne lit pas (au-delà de l'horizon, déjà répondues), la réponse valant pour
    toutes les séries du titre (décision de l'utilisateur du 19/12) ; conflit (`fixed_conflict`,
    `race_conflict`) : `{"type": "conflict", "item": <élément nommé en premier dans son texte>,
    "held": <séance en cours gardée telle quelle>}`. Le calcul les garde avec ses questions
    et conflits, y compris dans le plan d'un aperçu (`details.publication`) ; un aperçu
    enregistré avant la 0.24 les publie sans sujet.
    Les questions du planificateur lui-même (origine inconnue, lieux prévus qui se
    chevauchent), les autres notifications et les questions posées avant la 0.24 n'en ont pas.
  - Questions du planificateur et des sources (lieu iCal inconnu, lieux prévus qui se
    chevauchent, examen incertain : une seule question par titre, texte stable) : confiées une
    fois à Lia (§2, §10), closes quand le dernier plan ne les soulève plus, rouvertes si elles
    reviennent (de nouveau dans la boîte de Lia).
  - Un message ne reçoit plus la question la plus urgente (#8, option a) : seul le fil
    `lia-tempo-<id>` d'une question la reçoit, comme donnée. Une clarification
    active est présentée dans la réponse de son fil et conservée dans sa proposition (§4).
  - Une information manquante ne bloque que l'élément et la période concernés (§8).
- Invariant de verrouillage de `replan_state` (une ligne : demande de recalcul et dernière
  tentative) : une transaction qui l'écrit prend d'abord le verrou du planificateur
  (`REPLAN_LOCK`, comme toute opération du catalogue et tout job qui change les entrées du
  planning), ou ne l'attend jamais ensuite (contrôle de départ). Le worker écrit sa tentative
  dans une courte transaction séparée pendant que sa transaction de recalcul tient le verrou :
  un écrivain qui garderait la ligne en attendant le verrou l'interbloquerait.

## 10. Worker, rappels et notifications

### D15 — Cycle autonome

Ordre des jobs du worker : [D15](docs/model/behaviour.md#d15--worker-cycle) ; contrôle de départ : diagramme d'états [D22](docs/model/behaviour.md#d22--departure-check) ; notification : [D23](docs/model/behaviour.md#d23--notification).

- **Questions et problèmes par Lia** (décisions de l'utilisateur du 21/12, #36) : toute
  notification qui demande quelque chose à l'utilisateur (question, conflit, problème du
  planning, point à vérifier) et toute proposition d'une source en attente vont d'abord à Lia
  (`store.for_lia` ; seules les informations de `INFORMATION_KINDS` restent à l'intégration :
  départs, rappels, cours modifiés, nouvelles d'un trajet, panne du calcul des trajets,
  élément du coach gardé). L'intégration ne les affiche, n'envoie ni n'acquitte ; elle émet
  `lia_inbox` à chaque rafraîchissement tant que `get_summary` compte des éléments à confier
  (`inbox`), et l'intégration de Lia lui demande de les examiner (§2). La notification qui reste
  pour l'utilisateur est écrite par Tempo et envoyée par Lia seule (sauf la question qu'une
  notification de trajet pose, ci-dessous) : sujet `questions`, tag
  `lia-tempo-<id>`, urgence `important` pour une présence au cours encore à répondre, `info`
  sinon ; les choix de l'élément en boutons (examen : « Examen », « Cours normal » ; présence :
  « J'y vais », « Je n'y vais pas » ; proposition d'une source : « Accepter », « Refuser »),
  puis « Répondre ». Les autres éléments n'ont que « Répondre ». Une réponse appliquée (de Lia
  ou d'un appui, tant que son opération le permet, question close comprise) garde les autres
  choix pour la corriger : « J'y vais » reprend une absence déclarée. Une proposition d'une
  source se décide une fois, par la réponse prouvée de Lia comme par un appui, sans correction
  possible (décision de l'utilisateur du 21/12, qui vaut accord pour l'élément protégé). Un choix
  s'applique en entier ou pas du tout ; la revue de Lia est journalisée (`question_reviewed` :
  choix, preuves, appliqué ou non), un appui aussi (`question_answered`). Lia en panne : les
  éléments attendent dans la boîte. Une demande préparée avec Claude reste poussée par l'intégration ; une demande
  préparée avec Lia se confirme dans sa conversation.
- **Livraison au téléphone des informations** (#46, demande de l'utilisateur du 21/12) : aux
  téléphones de l'app Home Assistant choisis dans l'option de l'intégration (appareils
  `mobile_app`), chacun par son service `notify.mobile_app_<nom>` (le nom d'enregistrement du
  téléphone), au format de l'app : `title`, `message`, `data` avec `tag`, `group` (`tempo`) et
  `push.interruption-level` (`notify_bridge.interruption_level`) : `time-sensitive` pour un
  trajet compromis ou un départ avancé (alerte `departure` de statut `leave_earlier`, `at_risk`,
  `late` ou `impossible`, lu dans `departure_status` de `list_notifications`), `active` pour un
  départ, un rappel, un cours modifié ou une nouvelle d'un trajet, `passive` pour le reste
  (demande de Claude, panne du calcul des trajets) et pour une mise à jour du trajet qui n'est
  pas plus urgente (`silent` de `list_notifications`, issue #6). Aucune règle propre à la maison dans Tempo (nuit, plafond
  d'urgence) : un téléphone qui relaie vers d'autres (un intermédiaire enregistré comme
  téléphone de l'app) applique les siennes. La demande de position d'un trajet va au seul
  téléphone du tracker.

- Rappels utilisateur (`reminder`) : à heure fixe (éventuellement RRULE) ou N minutes avant une
  activité ou un cours ; l'échéance est recalculée depuis la cible à chaque contrôle (un
  déplacement déplace le rappel, une annulation l'annule). Identité = rappel + instant dû :
  pas de doublon après redémarrage ; un rappel manqué pendant une panne part au redémarrage
  (jusqu'à 6 h, marqué « en retard » au-delà de 5 min).
- Seuils de présence et de notification, regroupés dans `const.py` : une position du
  téléphone est fiable si elle a moins de 10 min et une précision de 200 m au plus, seuls
  contrôles de sa fiabilité ; la même fraîcheur de 10 min fait d'un instant proche le
  « maintenant » répondu avec la position réelle (localisation, départ immédiat) ; à 150 m de
  la destination, l'utilisateur est déjà arrivé ; à 300 m d'un lieu, son point d'accès au
  transport sert ; le prochain départ est contrôlé en direct à partir de 2 h avant ; un départ
  conseillé à moins de 5 min est annoncé « partez maintenant » ; un retard en temps réel est
  signalé à partir de 2 min ; un
  changement iCal est notifié pour un cours des 7 prochains jours ; un rappel manqué part
  jusqu'à 6 h plus tard et il est dit « en retard » au-delà de 5 min.
- Rétention quotidienne (`RETENTION_HOUR`) des seules données techniques : notifications lues
  90 j, propositions décidées 180 j, plans remplacés et séances de l'étude et des tâches terminées 30 j,
  tours de conversation et brouillons expirés 7 j, clés d'idempotence 2 j. Les activités sont
  l'historique et restent (§5).
- Notification du trajet (décisions de l'utilisateur du 22/12, issue #6 : plus de rappels à
  60 et 15 min) : sur le prochain trajet aller publié (jamais un retour à la base ; le premier
  par heure de départ, clé de notification : `departure:<début officiel de l'engagement en
  heure locale>:live`, la même quelle que soit la fin du bloc de trajet, tolérance de cours et
  replanifications comprises), sans alerte, elle s'ouvre `departure_notice_minutes` (60 par
  défaut, `update_settings`) avant le départ conseillé (une alerte l'ouvre dès qu'elle est
  levée), recalculé avec la position réelle (ou le lieu
  de départ, voir « Bus prévu manqué ») et le temps réel ; sans position fiable, sans
  routage ou quand le routage refuse la requête (HTTP 4xx, réponse mal formée, aucun recalcul
  demandé pour ce seul motif), elle suit le départ du planning publié et le dit
  (« horaire prévu, sans suivi en direct ») ; quand le rafraîchissement du trajet (§7) a
  avancé son départ, elle suit ce départ réel (« Pars à 7h35 · Bus 7 de 7h41 »,
  décision de l'utilisateur du 19/12, issue #18 ; un retard laisse le départ publié) ; cette
  situation n'a pas d'alerte à elle (demande de l'utilisateur du 10/12 : moins de
  notifications), sauf si le trajet publié est impossible (« Aucun trajet trouvé », jamais
  le silence) ; sa raison reste dans l'état du contrôle (`departure_check.reason`, affiché
  par Home Assistant).
- Texte de la notification du trajet (demande de l'utilisateur du 10/12 : court, sans
  jargon) : le titre est l'engagement et son heure officielle de début, le même pour tout le
  trajet (« S-INFO-103 à 8h15 ») ; le message dit quoi faire et quand (« Pars à 7h02 », « Pars
  maintenant », « Pars plus tôt, à 6h55 », « Pars à 7h02, ce sera juste », « Retard de 12 min :
  pars à 7h40 », « Aucun trajet trouvé à temps »), puis le premier véhicule du trajet et son
  heure, et l'arrivée quand elle compte (« Pars à 7h02 · Bus E110 de 7h14 »). En retard, le
  trajet donné est le prochain qui y mène (arrivée au plus tôt, `check_departure`), le retard
  compté depuis le début officiel. Les avis de l'exploitant, retards de ligne et raisons
  restent dans l'état du contrôle et la description du trajet, jamais dans la notification.
- Bus prévu manqué seulement une fois parti (issue #4, décisions de l'utilisateur du 15/12) : quand
  aucun trajet depuis la position ne garde la marge (juste, en retard ou impossible), le contrôle
  demande à MOTIS, en temps réel, les trajets depuis l'arrêt de montée du premier véhicule du trajet
  prévu à partir de la minute où la position a été prise (`departure.planned_ride`), de porte à
  porte comme le contrôle depuis le téléphone (`find_trips` avec les points d'accès enregistrés,
  0.21.1). Si ce véhicule y part encore, que son trajet arrive avant le début moins la marge et que
  le téléphone est au départ du trajet ou à une distance de l'arrêt qui ne dépasse pas celle du
  départ (plus la précision de la position) : « Pars maintenant » avec ce véhicule à son heure
  réelle (`leave_now`), ni retard, ni question, ni recalcul. « Au départ » est la règle de la
  question « Tu n'es pas parti », de la garde du recalcul et du planning qui part de la position du
  téléphone ailleurs (`first_origin`) : à moins de `ARRIVED_RADIUS_M` du lieu de départ, ou de la
  précision de la position si elle est plus grande (`location.is_at` ; issue #5 : un téléphone au
  lieu de départ, mais derrière son point par rapport à l'arrêt, recevait le retard et la question
  avant le départ du bus prévu). Au départ du trajet et pas plus près de l'arrêt de montée que le
  lieu, le contrôle en direct part du lieu, comme le planning : le contrôle depuis la position et
  le bus prévu reçoivent la position aux coordonnées du lieu (`departure.checked_position` ;
  décision de l'utilisateur du 19/12, issue #6 : un téléphone au lieu de départ, derrière son
  point par rapport à l'arrêt, comptait une minute de marche de plus jusqu'au même bus et
  recevait « Pars plus tôt » au lieu de « Pars maintenant ») ; sans arrêt de montée connu
  (trajet entièrement à pied, profils de trajet calculés avant), le lieu aussi tant que le
  téléphone est au départ du trajet (même décision) ; plus près de
  l'arrêt ou ailleurs, la position du téléphone. Une position prise avant son départ ne prouve donc
  jamais qu'il est manqué. Un bus prévu qui n'arrive plus à temps lui-même est dit en retard tout de
  suite, comme avant, mais sans la question « tu vas au cours ? » ni recalcul tant qu'il n'est pas
  parti (issue #5). Vu une première fois dans un véhicule du trajet prévu parti, rien de nouveau
  n'est dit avant le second endroit (à bord). La position d'un arrêt de montée vient de MOTIS
  (`Leg.origin_point`, étapes en véhicule seulement : le début d'une marche peut être la position du
  téléphone, qui ne sort pas de Tempo). Un lieu de départ supprimé depuis le plan compte comme une
  origine `gps` : le contrôle part de la position du téléphone, cherche le véhicule où est
  l'utilisateur, ne pose pas la question « Tu n'es pas parti » et ne demande pas de recalcul
  lui-même (`trip_tracking._origin`, revue de l'issue #6). Limites : sans arrêt de montée connu (trajet
  entièrement à pied, profils de trajet calculés avant la 0.21.0), le contrôle part bien du lieu au
  départ du trajet (issue #6) et seule la garde du bus prévu (issue #4) reste celle d'avant, faute
  d'arrêt où le chercher (`departure.planned_ride`) ; depuis une origine `gps` (ou un lieu de départ
  supprimé) ou MOTIS indisponible, le contrôle reste celui d'avant ; sans nouvelle position après le
  départ du bus (Home Assistant la demande toutes les 2 min), le retard attend la suivante ou la
  péremption de la position ; un recalcul venu d'ailleurs (iCal, conversation, nouveau lieu atteint)
  ne garde pas le bus prévu ; le temps de marche jusqu'à l'arrêt n'est pas compté : tant que le bus
  prévu n'a pas quitté l'arrêt, « Pars maintenant » le vise, même s'il n'est plus atteignable à pied
  (au départ du trajet, jusqu'à `ARRIVED_RADIUS_M` du lieu ou la précision, même du côté opposé à
  l'arrêt), et le retard ne vient qu'après son départ (décision du 15/12). Une séance que le
  planificateur peut déplacer reçoit aussi « Pars maintenant » tant que le bus prévu reste possible
  (plus de recalcul pour elle avant). L'avis gardé n'a pas d'heure de départ (`leave_at` vide) :
  Home Assistant montre le départ planifié et la notification reste sur « Pars maintenant ».
  Journées rejouées :
  `tests/integration/test_days.py` (issue #3).
- Trajets publiés rafraîchis (`refresh_travel`, §7 ; décisions de l'utilisateur du 19/12 et
  du 22/12, issue #18) : un trajet est « compromis » (« Trajet compromis. Tempo vérifie les
  alternatives. », notifié une fois, et un recalcul demandé) quand un de ses véhicules est
  supprimé, ou, sauf pour le trajet que suit le contrôle de départ, quand une correspondance
  est cassée ou qu'il arrive en retard au-delà de la marge d'arrivée (son arrivée plus la
  marge dépasse la fin de son bloc). MOTIS ne dit rien d'une correspondance devenue
  impossible : sa reconstruction (`refresh-itinerary`, v2.11.4) garde chaque véhicule à son
  heure réelle et fait partir la marche à l'arrivée de l'étape d'avant ; une étape qui part
  avant la fin de la précédente est donc une correspondance cassée (`BrokenChangeError`,
  `motis._refreshed`). Seul un aller a une marge d'arrivée : le bloc d'un retour finit à son
  arrivée (`planner.back`). Un retour est compromis par une suppression ou une correspondance
  cassée, jamais par son retard (décisions de l'utilisateur du 19/12 après la revue et du
  22/12). Le trajet suivi est celui que choisit le contrôle de départ (le premier
  aller qui part dans les `DEPARTURE_LOOKAHEAD`, `trip_tracking._followed`, une seule sélection pour
  les deux) : le rafraîchissement met à jour ses heures et son quai (« nouveau quai »), mais
  son retard et sa correspondance ratée restent au seul contrôle de départ (règle du 15/12 :
  rien avant le départ du bus prévu), sans deuxième notification ; une correspondance cassée
  laisse ce trajet sans mise à jour (« Mise à jour en temps réel indisponible »), sauf si un
  véhicule est aussi supprimé (alors compromis). Les autres trajets (retours,
  allers que le contrôle ne suit pas encore : départs dans plus de 2 h, ou un second aller
  dans les 2 h, suivi seulement après le premier) suivent toute la règle. Une avance du
  premier véhicule n'est jamais « compromis ». Un même trajet n'est dit compromis qu'une
  fois : la mémoire (`observed.compromised`, l'itinéraire MOTIS trouvé compromis) reste sur
  sa ligne tant qu'il reste publié (même ancre, mêmes lieux de départ et d'arrivée,
  `service._write_journey`), à travers les republications et les rafraîchissements suivants,
  en échec compris ; republié vers d'autres lieux, c'est un autre trajet, sans mémoire. Sa
  paire est alors cherchée directement en temps réel à chaque calcul
  (`service.compromised_pairs`, §8) : le trajet statique compromis n'est ni republié, ni
  redit, ni recalculé à chaque recalcul venu d'ailleurs. Le trajet trouvé à sa place (un autre
  itinéraire), compromis à son tour, est un autre écart : dit, et un recalcul demandé. Tests :
  `test_worker.py` (`test_the_followed_journey_is_compromised_only_by_a_cancellation`,
  `test_another_journey_is_compromised_by_lateness_or_a_cancellation`,
  `test_a_second_outbound_journey_within_two_hours_follows_the_whole_rule`,
  `test_a_late_way_back_is_not_compromised`,
  `test_a_broken_change_compromises_the_journey_like_a_cancellation`,
  `test_the_followed_journey_leaves_its_broken_change_to_the_departure_check`,
  `test_a_first_ride_ahead_is_never_compromised`,
  `test_a_compromised_journey_is_told_once_while_it_stays_published`,
  `test_a_cancellation_is_told_once_across_a_failed_refresh`,
  `test_the_compromise_memory_stays_while_the_journey_joins_the_same_places`).
- Activité que le planificateur peut déplacer (séance flexible : étude,
  entraînement, tâche, sauf tenue à une heure donnée ; décision de l'utilisateur du 10/12) : ni « juste », ni retard, ni
  « aucun trajet » ; le recalcul la déplace et la notification de son nouvel horaire suit. Son
  trajet garde une seule identité, l'activité (`departure:<activité>:live`, un engagement fixe : son
  début officiel) : une seule notification, mise à jour ; déplacée (autre `due_at`, le début
  de l'engagement), elle est remise de nouveau avec le nouvel horaire (`store.notify_trip`).
- Question « tu vas au cours ? » (demande de l'utilisateur du 11/12), posée une fois par
  cours (clé `attendance:<cours>`, type `attendance`, échéance `due_at` au début du cours, qui
  fixe son rang dans la revue de Lia, #36), à chaque contrôle de départ, sans LLM :
  le téléphone, dont le dernier lieu atteint (`phone_place`, atteint le jour même) est le lieu
  du prochain cours du jour pas encore fini (présence déclarée comprise, absent : rien ; un
  cours commencé compte : partir avant sa fin), en est à plus de
  `LEFT_PLACE_RADIUS_M` (2 km, valeur choisie sans consigne : « je quitte Mons ») : « Tu as
  quitté <lieu>. Tu vas encore au cours ? » ; ou le contrôle du trajet d'un cours est en
  retard ou impossible et le téléphone est encore au départ du trajet (`location.is_at`, la
  règle « au départ » du bus prévu ; le cours au début où
  l'utilisateur le rejoint, arrivée déclarée comprise ; jamais tant que le bus prévu part
  encore, même en retard, issue #5) : « Tu n'es pas parti.
  Tu vas au cours ? ». Titre : le cours et son heure (« Analyse à 14h00 »). Elle passe par
  Lia (ci-dessus) : « J'y vais » ne change rien (décision de l'utilisateur du 19/12, issue #7),
  « Je n'y vais pas » déclare l'absence (`set_class_attendance`), appliqués sans le modèle ;
  « Répondre » parle à Lia dans le fil de la question (un départ déjà commencé : le trajet en
  cours, §7, en aperçu à confirmer). Elle n'est posée qu'une fois : un contrôle suivant ne la
  réécrit pas, et une réponse ne la clôt pas.
  « Tu n'es pas parti. Tu vas au cours ? » est posée par la notification du trajet (décision de
  l'utilisateur du 22/12, issue #6, partie B ; `trip_tracking._carried`) : jamais confiée à Lia
  (acquittée dès sa création), son texte suit celui du trajet sur une nouvelle ligne et ses
  choix sont des boutons de Lia (`lia.buttons`, Lia 0.7.0) qui répondent dans le fil
  `lia-tempo-<id>` de la question, appliqués de même sans le modèle ; pas de « Répondre ».
  Tant que la notification du trajet est ouverte, c'est elle qui dit le résultat d'un appui, à
  la place de son texte, sans son, jusqu'au contrôle suivant (`store.answer_on_trip`), sans
  autre notification : appliquée, la question est close et l'autre choix reste en bouton pour
  la corriger ; non appliquée, elle reste ouverte avec ses deux boutons. Notification du trajet
  déjà close : la réponse est la notification de Lia, comme pour toute question. Une question
  restée sans réponse quand la notification du trajet se ferme (à bord, cours commencé) n'est
  ni confiée à Lia ni reposée. Sans Lia, ou si `lia.buttons` échoue, la notification du trajet
  part sans boutons. « Tu as quitté <lieu> » reste une question confiée à Lia.
- Notification en direct (demande du 10/12) : sur le téléphone, Home Assistant envoie les
  notifications d'un trajet comme une seule notification en direct (`live_update` de
  l'application compagnon : Live Activity sur iOS 17.2+, Live Update sur Android ; Home
  Assistant 2026.7+), mise à jour sur place par chaque nouvelle et close
  (`clear_notification`) une fois l'engagement commencé (`due_at` servi par
  `list_notifications`) ; l'étiquette envoyée au téléphone ne garde que lettres, chiffres, `-`
  et `_` (64 au plus, `phone_tag`). Les notifications en direct à clore sont enregistrées par
  Home Assistant (`Store`) : closes aussi après un redémarrage.
- Dans le transport (demandes du 10/12 et du 11/12) : pendant le contrôle de départ d'un trajet
  et une fois le téléphone parti de son lieu de départ (jamais sinon ; « parti » est la règle
  « au départ » de la question et de la garde du recalcul, `location.is_at` : au-delà de
  `ARRIVED_RADIUS_M` ou de la précision de la position, et non plus de 300 m, décision de
  l'utilisateur du 19/12, issue #10), MOTIS dit quels
  véhicules roulent alors sur les lignes qui passent près d'une position fraîche du téléphone
  (`map/trips`, la recherche de sa carte des véhicules, horaires et temps réel ;
  `MotisClient.vehicles`) et où chacun peut être à l'heure de la position : la portion du tracé
  réel de sa ligne entre ses deux arrêts que ses horaires donnent, à `VEHICLE_SLACK` près (un
  bus sans temps réel roule en avance ou en retard). Le véhicule à moins de
  `ON_BOARD_RADIUS_M` (ou de la précision de la position si elle est plus grande) : celui
  déjà vu d'abord, puis celui du trajet prévu (même `trip_id`) parti de son premier arrêt,
  sinon le seul (plusieurs : inconnu). L'utilisateur est à bord quand il est vu dans le même
  véhicule en deux endroits (`vehicle_sighting` : le premier, gardé par le worker, jamais
  montré) : jamais pour un bus qui passe devant chez lui ou qu'il attend à l'arrêt. Ces deux
  positions sont prises dans le véhicule lui-même (décision de l'utilisateur du 19/12) : une
  position prise avant que le véhicule quitte l'arrêt où est le téléphone ne compte pas
  (décision du 20/12, issue #10, option b ; `trip_tracking._inside`) : avant son départ de l'arrêt d'où
  il vient (`Vehicle.departure`, temps réel compris), ou à `location.is_at` de l'arrêt vers
  lequel il roule. Une fois à bord de ce véhicule, toute position avec lui compte. Parmi les
  portions d'un même véhicule que donne la marge, celle où il roule à l'heure de la position
  est prise. Déjà à bord, le véhicule suivant du trajet prévu est pris dès qu'il est parti. À chaque position à
  bord, la suite du trajet est calculée par MOTIS depuis le prochain arrêt du véhicule, à son
  heure d'arrivée (temps réel compris), avec les conditions du trajet (aucune trouvée : le
  contrôle de départ continue). À bord : pas de contrôle de départ (état `on_board`). Avant une
  correspondance, la notification dit le véhicule suivant (« Dans le Bus E110 · puis Tram 4 de
  7h40 ») ; si ce n'est plus celui prévu, « (correspondance ratée) » et l'arrivée, et après le
  début de l'engagement « Retard de X min : » (chaque véhicule suivant, puis le retard, met à
  jour la notification du trajet, remise de nouveau : avec le son pour une correspondance
  ratée puis le retard, sans son sinon ; dans un autre véhicule que prévu, rien n'est dit raté) ; à bord, sans
  position fraîche, le suivi reste tel quel ; dans le dernier véhicule, la notification en direct est
  close (`departure_end`) et le contrôle du trajet s'arrête (`_ended` : rien sur la marche
  jusqu'à l'engagement). Ailleurs (bus raté, encore à l'arrêt), le contrôle de départ donne le
  prochain véhicule. Tant qu'un contrôle de
  départ existe, à partir de 30 min avant le départ (le plus tôt du conseil, `leave_at`, et du
  départ prévu, `departure`), Home Assistant demande la position au téléphone toutes les
  2 min (`request_location_update`, commande hors du quota de notifications de l'application
  compagnon) : l'iPhone ne l'envoie pas souvent de lui-même ; plus à bord (demande du 11/12),
  où les positions que le téléphone envoie de lui-même continuent de mettre la suite à jour.
  Les demandes continuent après le départ prévu, même quand le conseil passe à un bus plus
  tard ou n'en donne pas, tant que le trajet est suivi (jusqu'à la fin de son bloc, le début
  de l'engagement, la montée à bord ou un trajet retiré, « Je n'y vais pas » par exemple) : un
  bus vraiment manqué est dit (décision de l'utilisateur du 22/12, issue #4). Au plus une
  demande toutes les 2 min, de 30 min avant le départ (le début du bloc quand aucun trajet
  n'est calculé) au début de l'engagement. Un recalcul qui donne un nouveau départ plus de
  30 min plus tard les suspend jusqu'à 30 min avant lui.
- Un point « correspondance impossible » vers le prochain engagement atteint par un trajet
  (celui que le contrôle de départ suit), à moins de `DEPARTURE_LOOKAHEAD`, n'est pas notifié
  (demande du 10/12) : le contrôle donne le prochain véhicule qui y mène. Plus tôt, ou vers un
  engagement suivant (entre deux activités), il l'est comme avant.
- Notifications créées par une fonction backend, une par clé (`store.notify` ; celle d'un
  trajet par `store.notify_trip`, réécrite sous un nouvel identifiant à chaque texte) : un
  point qui revient garde un texte à jour sans être renvoyé ; résolu puis revenu, il est
  rouvert et renvoyé.
  Questions, points du plan, alertes de charge et échéances non tenues (une par activité) se
  ferment quand le calcul ne les pose plus (clé : identité du point, jamais son texte, §8) ;
  une séance manquée n'est pas notifiée (demande du 10/12 : la notification du trajet de la
  séance replanifiée le dit).
  Un changement iCal proche cite chaque cours avec ses anciennes et nouvelles valeurs (une
  panne de routage : une notification par jour, close au prochain plan publié). Home Assistant crée la notification persistante,
  attend le résultat du service mobile configuré et acquitte ensuite. Un échec est retenté
  au prochain relevé. La proposition se décide dans la conversation où elle a été faite
  (celle de Claude avec Claude, `requested_by: claude`, sa notification le dit). Avec
  l'option « page ouverte par une notification à confirmer » (décision de l'utilisateur du
  08/12), un appui sur la notification d'une proposition ouvre cette page, le tableau de bord de
  la carte de Lia avec la conversation ; pas pour une demande de Claude. La page reçoit
  `?conversation=<fil>` : le fil où la demande se décide (`conversation_id`, lu dans
  `list_proposals` par les clients REST seuls, Home Assistant compris, jamais un modèle), que la carte de Lia ouvre (une conversation de Lia est
  ce fil, décision de l'utilisateur du 08/12 : on confirme seulement là où la demande a été faite).
- Une seule notification par trajet (demandes de l'utilisateur du 04/12 et du 22/12, issue
  #6 ; `store.notify_trip`) : une ligne, clé `departure:<trajet>:live`, sous l'étiquette du
  trajet, `departure:<trajet>`, que `list_notifications` sert (`tag` ; l'identifiant pour
  toute autre notification) et que Home Assistant utilise comme identifiant de la
  notification persistante et `tag` du téléphone. Chaque contrôle y écrit ce qu'il y a à dire
  (heure de départ, alerte, trajet à bord) ; un texte inchangé n'est pas renvoyé, un texte
  nouveau est remis de nouveau, sous un nouvel identifiant (l'acquittement d'une version déjà
  remplacée ne marque jamais la suivante remise ; il répond « notification introuvable »).
  Elle sonne à son ouverture et quand elle devient plus urgente : départ avancé d'une minute
  ou plus, gravité plus haute (heure de départ ou à bord ; « ce sera juste », « pars
  maintenant » ou correspondance ratée à bord ; retard ; aucun trajet) ou question nouvelle
  (« Tu vas au cours ? », §10 ci-dessus, servie par `list_notifications` : `question`, avec son
  fil, son texte et ses choix). Toute autre mise à
  jour est remise sans son (`silent`, niveau `passive`) ; une version encore à remettre garde
  son son. Rien à dire : elle est close, et rouverte ensuite avec le son. Un engagement
  déplacé (autre `due_at`) la rouvre.
- Profils de trajet (`travel_profiles`, §7), quand MOTIS est configuré : dernier job de chaque
  tour, après la replanification, les rappels, le contrôle de départ et les rétentions. La
  construction ne retarde donc jamais ces jobs, et la replanification lit au tour suivant les
  profils terminés. Le job lit la version servie, supprime les lignes d'une autre version et
  ce qui ne correspond plus, puis complète ce qui manque, dates les plus proches d'abord. Il
  ne lance plus de recherche après un tour du worker (`TICK_SECONDS`) : le tour suivant
  commence au plus une recherche et une pause plus tard, et la construction s'y poursuit.
  Chaque profil est validé seul et MOTIS est interrogé hors transaction. Un lieu supprimé
  pendant le tour (clé étrangère violée, seule erreur d'intégrité interceptée) fait seulement
  abandonner sa paire pour le tour. Une recherche sans réponse (panne) écarte sa
  paire pour le tour, les autres continuent ; une requête refusée (HTTP 4xx, réponse mal
  formée) est gardée dans le profil comme réponse vide avec sa cause. Le job est alors en erreur
  (`RoutingUnavailableError`, sans nom de lieu) et le tour suivant attend
  `REPLAN_RETRY_AFTER`, compté depuis l'heure du tour, comme une replanification automatique.
  Une panne ne supprime rien.
- Aucun job ne dépend d'un LLM : Tempo n'a aucun client de modèle (issue #32).
- Le worker et les écrivains des entrées du planning prennent le verrou consultatif avant
  les verrous de lignes. Le worker enregistre la tentative et la révision dans une courte
  transaction (`replan_state`). La publication du plan, l'acquittement et l'historique de succès partagent
  ensuite une transaction. Une interruption conserve la demande. Le délai de retry s'applique
  à la même révision. Les cycles sans calcul préservent `job_run`. Procrastinate fournit file persistante, exécutions
  périodiques, verrous, retries et récupération des jobs interrompus via une tâche de reprise.
  Les jobs Tempo recalculent principalement depuis l'état métier PostgreSQL. Une migration
  ajouterait un schéma de file et sa supervision pour cette charge. [Procrastinate](https://procrastinate.readthedocs.io/en/stable/).

## 11. Déploiement et exigences non fonctionnelles

### D16 — Déploiement cible

Diagramme de déploiement : [D16](docs/model/architecture.md#d16--deployment).

- Réseaux : `backend` et `routing` internes ; `egress` pour le worker (iCal), le relais, la
  mise à jour des données et coachbox (IMAP, LLM ; il y joint l'API,
  `http://api:8000`). `api` publie un seul port sur le
  nœud (`TEMPO_API_PORT`, défaut 18000, mode `host`) : Home Assistant, en réseau `host`,
  l'appelle à `http://<IP du serveur>:18000` ; ce port n'est pas ouvert sur Internet. Un tunnel
  Cloudflare facultatif publie uniquement `/calendar/` vers ce port ; toutes ses requêtes ont
  la même adresse cliente. PostgreSQL et le relais ne sont jamais publiés.
- Sécurité : un jeton d'API aléatoire et un jeton distinct pour les flux `/calendar/<jeton>/…`
  (mauvais jeton : 404 ; deux jetons identiques sont refusés au démarrage), tous deux générés
  par `secrets.token_urlsafe` (`portainer/assistant/make_swarm_secrets.py` de mtx26/infrastructure,
  `deploy/make_dev_secrets.py` en développement)
  et comparés à temps constant (`hmac.compare_digest`) ; la protection contre les essais repose
  sur le réseau : port de l'API non exposé à Internet, tunnel Cloudflare limité à `/calendar/` ;
  `/health` seul public sans jeton,
  OpenAPI désactivé côté HTTP ; secrets Docker (`/run/secrets`) ; images non root, système de
  fichiers en lecture seule, dépendances épinglées ; image officielle `postgres:16.16-alpine3.24` (version exacte testée) pour
  la base et la sauvegarde, un seul rôle PostgreSQL propriétaire du schéma ; journalisation
  standard (`logging.basicConfig`, `httpx2` limité aux avertissements car certaines URL sont
  secrètes, pas de journal d'accès : un chemin `/calendar/` porte son jeton), sans jeton ni
  données personnelles. L'URL iCal de l'université, saisie dans HA, n'est pas un secret
  Docker : elle est stockée en clair en base (choix de l'utilisateur), donc dans les
  sauvegardes. Elle transite de HA au backend en HTTP clair sur le réseau local (`PUT /v1/ics`
  sur le port publié de l'API, sans TLS : pile de production de mtx26/infrastructure).
  Le jeton d'API est commun (§2, « Services connectés ») : son détenteur, coachbox compris,
  peut aussi remplacer la source des cours.
- Fiabilité : migrations Alembic sérialisées par verrou consultatif ; transactions et points de
  sauvegarde ; versions de planning ; sauvegarde quotidienne + exercice de restauration ;
  health checks (API, relais, worker par battement, MOTIS) ; retries bornés ; calculs en UTC,
  règles en heure locale (sûr aux changements d'heure). Mise à jour des données de routage
  chaque nuit (02:30 UTC) sur le nœud qui porte MOTIS (volume local partagé, contrainte de
  placement `node.role == manager`). Elle a lieu après la replanification de 03:00 locale :
  les profils de trajet du nouveau graphe servent aux recalculs suivants (§12).
- Performance : horizon glissant (14 jours par défaut, cibles lointaines conservées en part
  proportionnelle), séries matérialisées sur 60 jours, calcul limité à 30 s (worker) ou 20 s
  (conversation). Le worker
  synchronise l'iCal toutes les 30 min (`ICS_INTERVAL_MINUTES`), une URL nouvelle dès le tour
  suivant (tick de 30 s), et contrôle le
  départ toutes les 2 min (`DEPARTURE_INTERVAL_MINUTES`), réglables par l'environnement.
- Observabilité : `/health` reste le contrôle de vie pour Docker et Uptime Kuma.
  `/v1/diagnostics` authentifié combine les statistiques PostgreSQL, l'historique `job_run`,
  le dernier succès des jobs, le dernier signal du worker et les états de MOTIS et du relais.
  Sa liste `problems` les nomme en clair : base indisponible, worker arrêté, MOTIS
  indisponible, relais indisponible, flux temps réel non servi (périmé, invalide ou absent ;
  un flux dégradé reste servi) et job en échec. L'intégration HA en fait le capteur
  « Problèmes de service » ; les tableaux de bord HA l'affichent en tuile d'alerte, visible
  seulement en cas de problème ou de capteur indisponible (backend en panne), sans
  notification (choix de l'utilisateur, issue #20).
  La projection autorise des champs et types précis, avec un code d'erreur public. Les journaux donnent les durées et les statuts de
  l'API et de MOTIS sans les paramètres des requêtes. Docker et Glances restent les sources pour les ressources
  de l'hôte. Une collecte OpenTelemetry exigerait une destination de télémétrie adaptée.
- coachbox (dépôt séparé, image `ghcr.io/mtx26/coachbox:${COACHBOX_VERSION}`) tourne dans la
  pile de production (mtx26/infrastructure, `portainer/assistant/`), une réplique, durci comme les
  autres services (racine en lecture seule, /tmp en mémoire) : variables `COACHBOX_IMAP_HOST`,
  `COACHBOX_IMAP_USER`, `COACHBOX_SENDER`,
  `COACHBOX_AUTHSERV_ID`, `COACHBOX_SINCE` (obligatoire : les e-mails envoyés avant cette
  date-heure ne sont jamais lus), `COACHBOX_TEMPO_URL` (`http://api:8000`),
  `COACHBOX_VERTEX_PROJECT_ID` (celui de Tempo) ; secrets `coachbox_imap_password` (l'ancien
  `tempo_training_imap_password`), `tempo_coachbox_token` monté comme `coachbox_tempo_token` et
  `tempo_gcp_credentials` monté comme `coachbox_gcp_credentials` (clé partagée) ; son état
  dans le volume nommé `coachbox-state` (`/state`). Tempo se déploie avant coachbox, qui
  reçoit l'heure de ce déploiement dans `COACHBOX_SINCE` : les e-mails déjà importés par Tempo
  ne sont pas relus (`COACHBOX_SINCE` : `docs/tempo/settings.md` de mtx26/infrastructure).
- Lia (dépôt mtx26/Lia, image `ghcr.io/mtx26/lia`, 0.3.x) tourne dans la même pile de
  production : elle parle à l'API Claude d'Anthropic (secret `lia_anthropic_api_key` de sa pile)
  et à Tempo par `/mcp` (`http://api:8000/mcp`, jeton `tempo_lia_token`) ; Home Assistant
  l'appelle sur son port publié. Tempo n'appelle aucun modèle (issue #32) ; coachbox fait lire
  les e-mails du coach par Claude, avec la clé d'API de Lia montée sous le nom
  `coachbox_anthropic_api_key` (coachbox#6).
- Pas de dépendance à Claude Code en production.

## 12. État réel et recette

Légende : **Vérifié** = test automatisé sur PostgreSQL réel (et MOTIS réel quand indiqué) ;
**Partiel** = implémenté, une partie de la vérification manque ; **Non** = non fait.

| Besoin | État | Preuve / écart |
|---|---|---|
| B01 Conversation | Partiel | Depuis la 0.22.0, le corpus de conversation passe par la boucle de Lia elle-même (`tests/integration/lia_pilot.py`, modèle simulé, PostgreSQL réel : `test_assistant.py`, `test_assistant_characterization.py`, `test_turn_protocol.py`), avec Lia 0.3.1 (Claude), dépendance de développement épinglée sur son tag `lia-v0.3.1` (`[tool.uv.sources]` de `backend/pyproject.toml`), la version du service `lia` dans la pile de production (`portainer/assistant/stack.yml` de mtx26/infrastructure), en local comme en CI ; l'API Claude y est simulée comme dans les tests de Lia (SDK `anthropic` sur un transport `httpx2` scripté). Le scénario de Solre-sur-Sambre vérifie la reprise du travail, l'annulation de l'entraînement, la conservation du souper et l'absence de trajet associé au travail. Les tests couvrent les précisions successives, l'isolation par fil et utilisateur, l'expiration, le refus, l'atomicité et les reprises. Le modèle réel de Lia (Claude) n'est pas vérifié ici. Le contrat avec le client Home Assistant est couvert par `test_ha_contract.py`. |
| B02 Événements | Vérifié | Fixe, flexible, journée entière occupée/informative, plusieurs jours, série + exception + « suivantes » + série entière, heure donnée (`test_operations.py`). |
| B03 Tâches | Vérifié | Activités de la catégorie `task` (étape D2) : sans durée puis estimée, planifiée, progression partielle idempotente ; fractionnement toujours demandé, indépendant du lieu ; tâche située fractionnable en plusieurs séances (règles de séance comprises) avec trajets ; tâche terminée : toutes les séances restantes annulées, jamais signalées manquées (`test_decisions.py`, `test_domain_rules.py`, `test_engine.py`). |
| B04 Université | Partiel | Import, modifications, annulations, sync suspecte, DST testés sur fixtures ; éléments ignorés (journée entière, repères, invalides) notifiés. **Flux réel de l'université validé localement** le 25/11/2026 (alors par le secret `tempo_ics_url`, remplacé depuis par l'URL saisie dans HA, `/v1/ics`) : téléchargement sécurisé, 36 cours importés dans une base jetable, seconde synchronisation sans changement ; ses congés codés en durée nulle ont révélé un défaut corrigé (`test_ics.py`). Pas en service continu au 25/11 (worker non déployé). Worker déployé et actif en production depuis le 06/12 (0.9.0, URL lue alors dans le secret `tempo_ics_url`) ; la 0.10.0, qui prend l'URL saisie dans HA, est publiée le 07/12 mais pas encore déployée. |
| B05 Études | Vérifié | Séances jusqu'à 120 min par défaut (120 préférées, sans séance minimale : issue #47), pas de plafond quotidien ni de nombre par matière, pas deux séances de la même activité rapprochées, pause de 15 min, dépassement limité à l'arrondi de la grille, reste plus court qu'une séance minimale demandée ni placé ni signalé, répartition régulière jusqu'à l'échéance, tâche sans échéance sans échéance artificielle, aucune séance après une échéance (`test_scheduler.py`, `test_validate.py`). |
| B06 Sport | Partiel | Entraînements (flexibles) et compétitions (fixes) créés en conversation (`create_event` avec `kind`) ou par un service de l'API (source et identifiant externe : création, mise à jour sans doublon, suppression, élément protégé ⇒ proposition et accord en conversation, ordre et jour conseillé, durée inconnue ou compétition sans départ ⇒ à confirmer, corps exact envoyé par coachbox, relecture de ses seuls éléments avec leur début planifié, issue #42 ; `test_services.py`, `test_review_gaps.py`). Les e-mails du coach sont lus par coachbox (dépôt séparé, testé avec des réponses Gemini simulées, une API et un serveur IMAP simulés ; étape M2). Déployé en production le 06/12 avec la 0.9.0 (pile `tempo`, une réplique, 1/1). **coachbox réel contre Tempo : vu en production** : en décembre, coachbox 0.5.0 a lu 4 e-mails réels du coach et envoyé 6 séances à Tempo (relevé en lecture seule du 21/12, mtx26/coachbox#4). |
| B07 Règles | Vérifié | Une seule sorte de règle d'horaire, la condition (voulue ou évitée, stricte ou avec un poids, pour tout, une catégorie ou une activité, plages de jours, de période et d'heures ; la nuit en est une) ; datée = ses jours seulement, puis plus listée ; ordre du coach en conditions ; lumière du jour des entraînements dehors (`test_conditions.py`, `test_decisions.py`, `test_scheduler.py`). |
| B08 Lieux | Vérifié | GPS frais/périmé/imprécis, lieu prévu sans altérer le GPS, origine inconnue ⇒ question ; base qui change dans la journée (`test_engine.py`) ; lieu utilisé jamais supprimé, alias conservés ; bâtiments de l'UMONS chargés par le schéma `0037` (comparaison `pg_dump` à la chaîne fusionnée, 08/12 ; `test_persistence.py` : schéma et migrations) ; zones de Home Assistant liées aux lieux, rayon de zone pour le lieu atteint (`test_zones.py`, `test_transport_location.py`, et `homeassistant/tests/test_zones.py`). |
| B09 Transport | Vérifié | MOTIS v2.11.4 à Bruxelles et sur le graphe national. `test_motis_live.py` couvre départ, arrivée, plage et absence de candidat. `test_motis_belgium_live.py` couvre le routage avec un identifiant issu du géocodeur. `test_itinerary.py` et `test_access.py` couvrent la recherche en une ou deux requêtes, les bornes, les critères, les trajets directs, la disponibilité des accès aux deux extrémités et le départ depuis l'arrêt d'un point d'accès, que `test_motis_live.py` vérifie aussi sur MOTIS réel. |
| B10 Planning mixte | Vérifié | Un seul modèle CP-SAT pour l'étude et toutes les activités (un seul poids par minute non placée, aucune catégorie prioritaire) ; présence unique (règle du retour du §7, décision de l'utilisateur du 07/12 : après chaque lieu, retour là où il doit être s'il peut y rester au moins 1 h 30 avant son départ suivant, `const.HOME_STAY`, sinon directement plus loin ; sans lieu ensuite ce soir-là, retour à la base ; une seule décision, `engine._back_to` ; étude là où est l'utilisateur, entraînement à la résidence à la base en vigueur) ; aller, retour et lieu de départ de chaque activité, cours compris (`test_travel_fields.py`) ; changement de résidence à l'heure donnée pour ce jour (`set_residence_switch`), sinon après le dernier cours, à 12 h sans cours ; retard toléré par engagement (examen, examen incertain et compétition : non), tolérance au seul choix du trajet publié ; trajets réels corrigés (C8) ; validateur indépendant sur le plan final (`test_engine.py`, `test_decisions.py`). |
| B11 Stabilité | Vérifié | Re-planification identique sans changement ; un engagement nouveau ne déplace que l'élément touché ; coût de déplacement décroissant avec la distance, le jour même compris ; élément du jour replacé sans accord, commencé ou tenu à une heure donnée gardé (`test_scheduler.py`, `test_decisions.py`). |
| B12 Conflits | Vérifié | Manque de temps, reliquat, échéance manquée avec capacité chiffrée (nouvelle échéance simulée par Lia) ; question bloquant seulement l'élément concerné ; panne MOTIS : plan publié inchangé, panne notifiée, nouvel essai après 15 min (`test_worker.py`) ; conflits entre toutes catégories notifiés (`test_planning_service.py`, `test_review_gaps.py`). |
| B13 Validation | Vérifié | Proposition périmée rejetée ; replanifications concurrentes sérialisées (3 fils). Une décision se prend en premier (#44, décision du 21/12) : après une lecture du tour ou après la première réponse du modèle (`lia/answer`), elle est refusée et la demande attend toujours (`test_a_decision_comes_before_anything_the_model_reads`) ; tout outil de Claude autre que `propose_changes` après son aperçu le périme (`test_a_read_after_claude_s_preview_makes_it_lapse`). Sans `lia/answer`, Lia ne peut plus décider ; Lia l'envoie depuis sa 0.3.2 (en production le 21/12, Lia#1). Écarts : ce que le modèle lit avant de décider échappe à la garde, c'est-à-dire les données de la demande en attente données avec le message (titre d'une proposition du coach) et, chez Claude, ce qu'il lit avant son aperçu ou par un autre service de la passerelle MCP de la maison ; tous les fils de Claude n'en font qu'un, donc une lecture dans une autre conversation Claude périme aussi l'aperçu. |
| B14 Notifications | Partiel | Rappel relatif qui suit sa cible, sans doublon, annulé avec la cible, clos après elle ; une notification en direct par trajet, ouverte avant le départ, avec le son seulement à l'ouverture et quand elle devient plus urgente (#6, partie A), y compris sans GPS (départ du plan, dit dans la notification) ; « Tu n'es pas parti. Tu vas au cours ? » posée par elle, boutons de Lia (#6, partie B) ; textes courts, prochain véhicule en cas de retard ; une seule source de notifications (HA ne les duplique plus). Questions et problèmes par Lia (#36, 0.25.0) : boîte, revue sans l'utilisateur, choix prouvé appliqué, question relayée, élément changé pendant sa revue, appui sans le modèle, par le vrai serveur MCP sur PostgreSQL (`test_lia_inbox.py`) ; l'intégration ne les envoie plus et émet `lia_inbox` (`homeassistant/tests/test_notify_bridge.py`). Livraison aux téléphones de l'app choisis, au format de l'app, niveau d'interruption par sorte, demande de position au seul téléphone du tracker (#46, 0.26.0, `test_notify_bridge.py`). **Non vérifié** : avec la vraie boucle de Lia et son modèle, et sur le téléphone (ni la livraison au format de l'app sur un vrai téléphone). |
| B15 Autonomie | Vérifié | Jobs testés individuellement, sans LLM ; endurance : la vraie fonction `tick` du worker sur 7 jours simulés (1 008 cycles de 10 min, PostgreSQL réel) avec un cours déplacé par l'iCal, une panne de routage de 4 h et du travail déclaré chaque soir : tous les jobs sains à la fin, rappels émis une seule fois par échéance, replanification au moins nocturne, aucune séance sur un cours, croissance bornée, cycle p95 0,03 s / max 0,4 s (`test_soak.py`). Pas encore mesuré en temps réel sur le serveur. |
| B16 Explication | Vérifié | `explain_plan`, `get_sources_status`, `get_history`. |
| B17 Fiabilité | Partiel | PostgreSQL 16 réel, migrations montantes/descendantes, authentification ; pile Docker complète (postgres, migrate, api, worker, relais temps réel, MOTIS national) démarrée et utilisée : jobs du worker sains, replanification et recherche d'itinéraire réelles ; sauvegarde et `restore_drill.sh` exécutés contre le PostgreSQL de la pile (6 tables identiques, schéma à jour) ; mise à jour des données de routage (`gtfs_update`) exécutée contre le portail réel. Pile Swarm `assistant` de production (ex-`tempo`, renommée le 21/12) dans le dépôt `mtx26/infrastructure` (`portainer/assistant/`), suivie par Git via Portainer : un commit poussé sur `main` de ce dépôt la redéploie, chaque image y est fixée sur une version publiée ; images GHCR `tempo-backend` et `tempo-routing` construites et testées par la CI sur `main`, puis promues `X.Y.Z` sans reconstruction par l'étiquette `vX.Y.Z`, qui crée la release (docs/releasing.md) ; image officielle `postgres:16.16-alpine3.24` épinglée ; aucun fichier du dépôt monté (décisions 12-13 ci-dessous). Déploiement : la production porte la 0.22.1 (schéma 0041 ; `tempo-backend` et `tempo-routing` 0.22.1 dans la pile, lue le 20/12) jusqu'au déploiement de la 0.23.0 ; worker actif, coachbox, Lia seule couche de conversation (§11) ; intégration installée par HACS depuis le dépôt Tempo. Schéma (0.16.0) : les 37 migrations fusionnées en une révision 0037 (`0037_schema.sql`, écrit par `pg_dump`) ; une base vide obtient le même schéma et les mêmes lignes que les 37 migrations (comparaison `pg_dump`), une base en 0037 n'exécute rien, une sauvegarde de production restaurée puis montée à 0037 par la 0.15.0 a le même schéma (seule la forme textuelle des contraintes `IN` diffère, réécrite par `pg_restore`) ; la descente sous 0037 n'existe plus (restauration d'une sauvegarde). **Non fait** : exercice de restauration sur le serveur (à faire par l'utilisateur). |

Recette sur la pile complète du 24/11/2026, rejouée le 26/11 en 0.8.2
(`scripts/live_scenario.py`, PostgreSQL et MOTIS national réels, worker actif ; ancien
scénario : il compte 14 contrôles depuis l'étape R2 de la refonte U, sans les alternatives
simulées, et n'a pas été rejoué depuis) : 15/15 — rendez-vous en créneau libre sans aucun déplacement, rendez-vous sur un
bloc ⇒ un seul bloc déplacé, trajets réels sans étude pendant le trajet, bloc verrouillé en
conflit ⇒ proposition approuvée en conversation, échéance stricte impossible ⇒ plan partiel,
capacité chiffrée et alternatives simulées, réorganisation globale simulée sans publication,
trajet direct entre deux activités, localisation future.

Le 28/11/2026, le départ porte-à-porte a été vérifié dans les deux sens de recherche sur
MOTIS v2.11.4. Les tests du planning vérifient l'occupation du trajet et la capacité d'étude
avant un retour fixe ou flexible. Le contrat avec le client Home Assistant vérifie l'heure
de début du retour publiée par PostgreSQL et l'heure du prochain départ.

Dernière exécution complète (07/12/2026) : 1 174 réussis, 25 ignorés (MOTIS réel, passerelle
Belgian Mobility, redémarrage du conteneur PostgreSQL d'audit), contrat HA compris,
PostgreSQL 16 réel, sans MOTIS réel.

Exécution complète du 26/11/2026 (version 0.8.2 : 573 tests, couverture 94 %), sans aucun test ignoré : backend
PostgreSQL 16 réel, vrai client HA, MOTIS national (et les tests « MOTIS réel » sur ce graphe),
GreenMail IMAP, passerelle Belgian Mobility réelle ; Ruff et mypy strict propres (chiffres
dans la note de version). Pile Docker complète : `scripts/live_scenario.py` 15/15 ; vrai Home
Assistant 2026.11.2 jetable (`scripts/ha_e2e.py`) 14/14. **Vrai Gemini** (base jetable, données
fictives) : (1) au premier message, la question la plus urgente (lieu d'un cours) est posée ;
la réponse est appliquée, le plan recalculé, la question suivante (examen incertain) suit dans
la même réponse, puis est close après la réponse ; (2) « rendez-vous chez le dentiste jeudi
prochain » ⇒ question (heure, durée) enregistrée ; dans une **nouvelle** conversation sans
historique, « à 14 heures, une heure, pas de trajet » crée le rendez-vous le jeudi à 14:00 et
la clarification est close. Intégration HA 0.7.0 inchangée, compatible (test de contrat).
0.8.2 : tolérance de cours souple (pénalité par minute consommée), base temporaire sans
retour entre deux cours (cas du 4/12 reproduit puis corrigé : un aller le matin, un retour le
soir), question « base ou obligation », contrôle de la séquence des trajets par le validateur
et cohérence calendrier publié / plan validé testée sur PostgreSQL ; scénario Docker et vrai
Home Assistant relancés (15/15, 14/14). Le vrai Gemini n'a pas été relancé (aucun changement
de la conversation).

### Améliorations du 27/11/2026

Le correctif conversationnel local reproduit l'incident du 27 novembre avec PostgreSQL et
Gemini simulé. L'aperçu maintient le souper à 18 h et signale le chevauchement d'un événement
occupé sur toute la journée avec le souper fixe. Le calcul conserve les heures saisies et la
confirmation applique le lot correspondant. Le choix de l'intention et du brouillon à
reprendre reste une interprétation de Gemini. Le backend garantit la conservation et
l'exécution des opérations qu'il a reçues sous forme structurée.

La régression sur la révision d'un aperçu couvre le passage d'une journée entière à
08 h–17 h dans le même fil. Le test vérifie le village en texte libre, la résolution d'un
lieu issu d'une étape antérieure, le rejet d'une référence inconnue et l'obsolescence de
l'ancien code après la révision.

La suite backend du correctif conversationnel totalise 643 tests réussis et 3 tests
ignorés qui nécessitent la clé Belgian Mobility. Les vérifications incluent le contrat
Home Assistant, PostgreSQL, MOTIS et GreenMail locaux.

La recette locale de la version 0.8.3 totalisait 610 tests réussis, 3 ignorés et 94 % de
couverture. PostgreSQL 16,
MOTIS Bruxelles et national, GreenMail et le contrat avec le client Home Assistant ont été
utilisés. Les trois tests ignorés requièrent la clé du portail Belgian Mobility. Ruff,
mypy strict et la validation de la configuration Compose et Swarm sont passés.

Le point de comparaison est le code indexé au début de la mission. Les lignes physiques
suivent les répertoires des composants et incluent commentaires et lignes vides. Les écritures
de simulation, les diagnostics et les extensions des réponses utilisent les services existants.

| Composant | Avant | Après | Ajouts | Retraits |
|---|---:|---:|---:|---:|
| Transport et calendrier iCal | 2 729 | 2 883 | 254 | 100 |
| Planification et CP-SAT | 4 096 | 4 194 | 188 | 90 |
| Worker | 894 | 899 | 13 | 8 |
| Assistant et API conversationnelle | 3 474 | 3 559 | 158 | 73 |
| Infrastructure et composants partagés | 5 352 | 5 484 | 152 | 20 |
| Tests | 11 161 | 11 328 | 190 | 23 |

Les piles Compose et Swarm ajoutent chacune une variable d'accès au relais. Le benchmark retire
deux lignes et en ajoute une. Même modèle CP-SAT, même pipeline GTFS et mêmes tables du worker.
La contrainte native `NoOverlap` mutualise les trous des disponibilités entre tâches. La
transformation d'une étape d'itinéraire est partagée entre recherche et planification.

Mesures locales avec le budget CP-SAT de 2 s par cas (`benchmarks.scheduler_bench`). Les deux
premiers résultats avant et après couvrent toute la charge et passent le validateur. Le grand cas
dépasse ce budget à chaque essai. Les temps incluent la construction du modèle.

| Jeu synthétique | Avant | Après | Résultat |
|---|---:|---:|---|
| 2 semaines, 4 matières | 1,01 s | 0,83 s | Optimal |
| 4 semaines, 6 matières | 2,30 s | 2,29 s | Faisable |
| 8 semaines, 8 matières | 2,05 s | 2,11 s | Inconclusif |

Avec `EXPLAIN (ANALYZE, BUFFERS)`, 5 000 cours fictifs et un horizon de 14 jours,
le planning a supprimé l'une des deux lectures des cours (0,51 ms et 87 blocs PostgreSQL
en cache pour la lecture retirée, 0,45 ms pour la lecture des cours suivis). La lecture de
l'historique prenait 0,26 ms sur 3 000 tours synthétiques. Aucun index ajouté sur cette base.
Sur 40 requêtes `TestClient` à `/health`, p50/p95 à 2,05/3,06 ms avant et 2,21/3,32 ms avec la
journalisation. Sur 20 requêtes de routage identiques, p50/p95 de 67,85/88,75 ms à Bruxelles et de
95,25/218,36 ms sur le graphe national. Au repos en local, la mémoire utilisée était d'environ
68 Mio PostgreSQL, 243 Mio MOTIS Bruxelles et 646 Mio MOTIS national. Ces échantillons ne
mesurent pas la charge du serveur cible.

Le géocodeur MOTIS v2.11.4 a été vérifié localement en important l'extrait public OSM de
Bruxelles dans un graphe isolé. Les recherches ont renvoyé une adresse pour la Grand-Place,
plusieurs sites universitaires et plusieurs lieux nommés Bruxelles-Midi. Les anciens graphes
de routage utilisés pour les tests avaient été importés avec le géocodage désactivé.

### Corrections de l'audit du 27/11/2026

Recette locale : 637 tests backend réussis, trois ignorés faute de clé Belgian Mobility
et 94 % de couverture. PostgreSQL 16, les graphes MOTIS Bruxelles et national, GreenMail
et le contrat du client Home Assistant ont servi aux tests. Ruff, mypy strict, la montée
et la descente Alembic, la construction de l'image routage, Compose et Swarm sont validés.

Le backend vérifie l'accord et l'atomicité des lots sur PostgreSQL. Les scénarios couvrent
la concurrence, l'expiration, une révision nouvelle, la coupure avant commit et un refus en
cours de lot. Les tests du worker tuent un processus pendant le calcul et entre la préparation
de la version et l'écriture de l'historique. Le test de redémarrage vérifie la reprise avec
le pool de connexions du worker. Les tests Home Assistant sous WSL couvrent le retry du
client et le rendu du calendrier avec une prévision périmée. La suite Home Assistant compte
70 tests réussis.

Le [test du superviseur](routing/tests/supervisor.sh) utilise le binaire MOTIS v2.11.4 et
un graphe Bruxelles de référence. Il rejette un candidat dont le fichier `tt.bin` est
illisible, vérifie le maintien du graphe actif, puis vérifie l'activation d'un candidat
valide. Un second essai local a exécuté l'ensemble du chemin, du lot GTFS synthétique et de
l'extrait OSM de Bruxelles jusqu'à l'import, au trajet de référence et au port de service.

Le benchmark `--compare-hints` utilise trois répétitions par variante, avec un budget de 2 s
par calcul CP-SAT. Les 24 résultats ont placé tout le travail et ont passé le validateur.
L'objectif est minimisé. Les indications sont conservées avec la stabilité un-à-un.

| Scénario | Objectif médian avec indications | Sans indications |
|---|---:|---:|
| Ancien planning | 5 626 | 6 293 |
| Nouvelle indisponibilité | 7 540 | 7 720 |
| Fenêtres disjointes | 16 043 | 19 057 |
| Activité flexible | 12 760 | 8 620 |

Le validateur MobilityData est un outil de recette local Apache 2.0, disponible en CLI Java
ou en conteneur. Il couvre davantage de règles de conformité que le contrôle en ligne du
pipeline. Le pipeline conserve le contrôle ciblé et la vérification réelle du graphe. Le
validateur complet peut être exécuté sur une archive autorisée avec la CLI du projet.
[Documentation MobilityData](https://github.com/MobilityData/gtfs-validator#using-the-command-line).

La qualification individuelle est testée avec des instantanés GTFS-RT capturés et des
horodatages contrôlés. La capture De Lijn comprend cinq prévisions datées de 24 à 237 s
par rapport à l'en-tête. Les huit entités de la capture TEC ont un timestamp absent ou
nul. Le filtre à 90 s distingue ces cas, qui requièrent une nouvelle mesure en recette
(faite le 16/12 : filtre du relais porté à 3 min, issue #20).
MOTIS v2.11.4 ne donne pas l'horodatage de la prévision par étape.
Les sorties Tempo conservent la provenance et indiquent une fraîcheur individuelle inconnue
jusqu'à la péremption de l'instantané. Restent à vérifier avec les services sources, les
horodatages actuellement publiés par opérateur, les trois tests Belgian Mobility et le
nouveau dialogue de confirmation avec le vrai Gemini. Les chiffres d'usage de production
dépendent des journaux du serveur cible.

### Recette de la délégation à MOTIS v2.11.4

La suite backend passe sur PostgreSQL 16, MOTIS Bruxelles et national, GreenMail et le
client Home Assistant. Elle compte 657 tests réussis et les trois tests Belgian Mobility
ignorés faute de clé. Elle couvre la montée et la descente Alembic, le redémarrage
PostgreSQL et les 1 008 cycles du worker. Home Assistant passe ses 70 tests sous WSL.

Sur le graphe belge importé avec OpenStreetMap, RAPTOR couvre la plage native demandée.
L'algorithme par défaut PONG peut s'arrêter au premier horizon vide avec un curseur immobile,
notamment sur Bastogne–Gand avec zéro correspondance. Sur Bruxelles-Central–ULB,
le meilleur départ et la meilleure arrivée restent identiques avec `useRoutedTransfers`.
Sur Bastogne–Gand, avec un plafond de six heures, l'option ajoute une correspondance
au trajet le plus rapide et retarde de 31 minutes l'alternative à une correspondance.
La recette ne démontre pas de gain de faisabilité et l'option reste à sa valeur par défaut.
[Implémentation PONG épinglée par MOTIS](https://github.com/motis-project/nigiri/blob/18bf63c29457e78761428c1383bc5abbe78235ae/src/routing/raptor/pong.cc#L232-L266).

Pour Bruxelles-Central–ULB, `detailedLegs=false` ramène la réponse de 426 à 221 ko.
Les 19 itinéraires gardent les mêmes modes, lignes, horaires, quais et correspondances.

| Scénario local | Appels avant → après | Durée totale avant → après | Réponses avant → après | Passages CP-SAT |
|---|---:|---:|---:|---:|
| Semaine dense | 97 → 21 | 17,61 s → 8,46 s | 16,18 Mo → 15,26 Mo | 3 → 1 |
| Liaisons serrées | 31 → 6 | 6,76 s → 1,35 s | 3,31 Mo → 2,21 Mo | 3 → 2 |

La semaine dense couvre cours, examen, activité épinglée, six activités flexibles avec
trajets et deux échéances d'étude. Les cinq créneaux publiés avant restent à la même heure.
Le sixième retrouve son heure prévue dans la comparaison ci-dessus. Lors d'un autre passage,
il est resté en attente d'accord avec 22 appels et deux passages CP-SAT.
Dans le scénario serré, une activité reste sans créneau et l'autre reçoit une proposition.
Les deux étaient auparavant sans créneau. Les passages mesurés n'ont produit aucune
violation ni fausse impossibilité.

Le rejeu GTFS-RT local confirme le retard, le passage du quai 1 au quai 2, la suppression
d'un trajet annulé et le service de substitution. Les 812 entités de l'instantané TEC
public n'avaient pas de timestamp individuel. La politique du relais pour ces entités
reste en vigueur en attendant la vérification sur le flux authentifié Belgian Mobility.

La revue finale a retrouvé les 27 itinéraires d'une page suivante en transmettant le
curseur et les contraintes. Sur les deux scénarios de planification, CP-SAT a reproduit
les créneaux et décisions avant et après la revue avec un seul worker.
Les deux versions ont envoyé respectivement 21 et 6 requêtes, sans doublon HTTP.

### Revue et simplification du 29/11/2026

Le point de départ est le code indexé : relais temps réel, actualisation des itinéraires,
préférences de transport et chaînage des trajets. Sur PostgreSQL réel, sa suite comptait
631 tests réussis et 7 échecs. Avec MOTIS et le client Home Assistant, deux échecs de plus
apparaissaient. Les tests iCal attendaient l'ancienne description, sans exploitant ni quai
prévu. Le chaînage n'honorait une présence déclarée qu'en fin de chaîne (décisions C12 et
4/12). Les tests de bout en bout attendaient un retour implicite. L'arrêt brutal du worker
dépassait son délai sous charge et réussit isolément.

La règle de présence a été arbitrée avec l'utilisateur. Au sein d'une journée, les trajets
s'enchaînent. Entre deux journées, le dernier lieu reste l'origine jusqu'au prochain
changement de base déclaré. Ce changement part de la base active, sans retour inventé.
`last_change` donne ce dernier changement : le planning et `get_location` n'utilisent plus
la fenêtre de 24 h héritée de `ICS_PAST`. Les tests C12, 4/12, examen, replanification
plusieurs jours après, contrat Home Assistant et MOTIS de bout en bout la vérifient.
`search_journey(origin="planned")` échouait toujours (« extrémité invalide ») et fonctionne.
`get_position` ne renvoie plus les coordonnées que l'assistant retirait après coup.
`get_location` qualifie sa réponse : réelle, prévisionnelle, résidence ou inconnue.

Le dernier lieu atteint ignorait toutes les activités : leur type (`training`, `race`,
`personal`, `task`) ne valait jamais `activity`, et une activité déclarée faite sortait
du planning. Il retient désormais tout cours ou activité suivi en personne, avec la règle
de lieu du moteur (ni à distance ni sur la journée). Les activités faites ou faites en
partie y comptent ; les activités manquées ou annulées, jamais. Un test couvre la
replanification du lendemain dans ces six cas.

`ActivityRow.start_at` remplace quatre copies de la règle de début d'activité.
`search_journey` réutilise `journey_payload`. `refresh_travel` sépare sélection, observation
et écriture. Le relais qualifie les entités une seule fois pour le service et `/health`.
L'`itinerary_id` inutilisé des itinéraires de secours, une condition GPS redondante, des
imports locaux et l'élargissement inutilisé de `base_at` sont retirés.

| Mesure (14 fichiers sources touchés) | Avant | Après |
|---|---:|---:|
| Lignes logiques (sans docstrings, commentaires ni lignes vides) | 9 379 | 9 332 |
| Lignes physiques | 10 974 | 11 000 |
| Complexité cyclomatique moyenne (radon) | 6,30 | 6,08 |
| `refresh_travel` | F (44) | C (12) |
| `_validate` | E (33) | D (23) |
| `_passenger_leg` | C (19) | B (8) |
| `route_outings` (règle complète de chaînage) | D (22) | C (20) |

Recette finale : 674 tests backend réussis et 93 % de couverture, avec PostgreSQL 16, MOTIS
Bruxelles et national reconstruits, le client Home Assistant réel et GreenMail. Le test de
redémarrage PostgreSQL réussit sur un conteneur dédié `tempo-audit-pg` ; seuls les 3 tests
du portail Belgian Mobility (quota réel) restent ignorés.
L'intégration Home Assistant passe ses 71 tests sous WSL. Ruff et mypy strict sont propres.

`gtfs_update` refusait l'archive De Lijn officielle : 2,05 Go décompressés (dont
`stop_times.txt` 1,66 Go, taux 11:1) pour un plafond `MAX_DOWNLOAD` de 2 Go. La mise à jour
nocturne aurait gardé l'ancien instantané jusqu'à son expiration. Le plafond est supprimé
(voir §7) ; le graphe national est reconstruit et ses 10 tests passent, géocodeur compris
(son 404 venait d'un graphe importé sans géocodage). Sous Windows, le renommage final de
`gtfs_update` peut échouer pendant l'analyse antivirus des fichiers téléchargés ; la
production tourne sous Linux.

Audit des constantes : de 233 à 220 constantes de module, sans déplacement. Trois fenêtres de
60 jours (`SERIES_HORIZON`, `ICS_FUTURE`, `MAX_ACTIVITY_AHEAD`) deviennent
`CALENDAR_FUTURE`. `TASK_SESSION_HORIZON` recopiait l'horizon par défaut : les séances de
tâche lisent le réglage `horizon_days`. `HORIZON_DAYS`, `CLASS_TOLERANCE_MINUTES` et
`DEPARTURE_REMINDER_MINUTES` n'existaient que pour `SETTING_DEFAULTS`, qui garde leur valeur.
`MAX_JOURNEY_SETTING` doublait une clé déjà écrite en clair. httpx2 fournit nativement
`has_redirect_location` et `max_redirects`, qui remplacent `REDIRECTS` et `MAX_REDIRECTS`
(20 sauts au lieu de 5, chacun toujours contrôlé). `SECONDS_PER_DAY` cède la place à
`timedelta`, et `MAX_DOWNLOAD` est retiré (ci-dessus). Côté solveur,
`NO_DEADLINE_PER_MINUTE` se déduit de `UNPLANNED_PER_MINUTE` (un quart) et le moment de
la journée coûte 1 000 par période d'écart (`TIME_OF_DAY_FAR_COST` disparaît ; pour une
préférence du matin, le soir passe de 3 000 à 2 000, ordre conservé). La limite de 10 s du
solveur, écrite trois fois, n'a plus qu'une source, et le pas de 15 min réutilise
`GRID_MINUTES`. Les autres constantes sont conservées : bornes de sécurité (iCal, courriels,
documents, extractions IA, authentification, occurrences d'une récurrence), cadences du
worker et du relais, rétentions, réglages par défaut et coefficients dont l'ordre est
testé. `workers=8` borne les fils CP-SAT quel que soit le nombre de cœurs de l'hôte.

L'arrêt brutal du worker atteint sa phase de calcul en environ 2 s, pour un budget de 20 s.
Son échec isolé n'a pas été reproduit et le journal PostgreSQL ne montre ni connexion refusée
ni blocage. Le test distingue désormais une sortie prématurée d'un démarrage lent, sans délai
supplémentaire.

### Lia : autonomie et fiabilité (29/11/2026)

Causes trouvées et corrections, chacune couverte par un test de non-régression :

- Études : la capacité venait seulement des plages hebdomadaires, sans quoi rien n'était
  planifié et Lia demandait les disponibilités. Les heures d'activité servent par défaut ;
  `study_capacity` chiffre le temps libre. Le titre obligatoire forçait une question sur la
  matière. Un objectif récurrent réutilise l'échéance et la répartition existantes
  (migration 0012, colonne `period`).
- Activités annulées : `update_event` refusait toute activité non active. `restore` la
  réactive avec son contenu, même si son jour est passé, avec les autres changements.
- Temps : l'heure était donnée sans décalage UTC ; elle l'est désormais, et un horaire
  déjà passé est refusé à la création, à la modification et à la confirmation.
- Trajets absents : le moteur consigne pourquoi un engagement n'a pas de trajet (même lieu
  que la présence précédente, départ ou lieu inconnu) et `get_schedule` le donne
  (`no_journey`), avec les causes propres aux données (à distance, journée entière, sans
  lieu, absence déclarée).
- Lieux : la résolution exigeait le texte entier ; elle accepte une liste de salles d'un
  même lieu.
- Entraînements : `_week` supposait le même mois aux deux bornes ; un plan illisible était
  perdu. La semaine se déduit de la date de fin et un plan ambigu attend sa réponse.
- Aperçus et réponses : des compteurs à zéro, des noms d'outils et les problèmes déjà
  présents étaient affichés. Le backend rédige les changements concrets (anciens et
  nouveaux horaires) et les seuls problèmes nouveaux ; la réponse dit ce qui a été fait.
- Notifications : une échéance non tenue créait une notification par jour sans jamais se
  fermer ; `notify` ne rouvrait pas un point revenu ; un changement iCal n'était qu'un
  compte. Voir §10.

Le prompt gagne une seule règle générale (consultation, simulation, changement ; cause avant
correction) et perd l'appel obligatoire à `get_context` pour l'heure.

Limites restantes : les points du plan (`plan_issue`) gardent des messages techniques en
anglais ; réduire l'effort d'une
tâche dont des séances du jour sont épinglées fait rejeter le calcul (« more than
requested ») tant que ces séances ne sont pas libérées ; un trajet terminé vers une activité
ensuite manquée compte encore comme lieu atteint jusqu'au calcul suivant.

### Finalisation de Lia (29/11/2026)

- Itinéraires : `_endpoint` n'acceptait que des références internes, si bien que Lia
  enregistrait un lieu pour chercher un bus. Toute adresse ou tout nom se cherche désormais
  comme par `find_address`, sans écriture.
- Contexte : chaque aperçu, interruption ou échec ajoutait une demande en attente, toutes
  réinjectées à chaque tour, et la question ouverte terminait chaque réponse. Une seule
  demande attend par fil, et la question n'est posée qu'une fois par conversation.
- Objectifs récurrents : une seule demande par tâche couvrait la période courante. Chaque
  période de l'horizon devient un travail dû (`<tâche>@<début>`) ; la part proportionnelle
  existante traite celles qui débordent.
- Dates : une année absente reprend la règle des e-mails et le calendrier la vérifie.
- Doublons : les coordonnées identiques ou le même arrêt MOTIS ; la proximité est écartée
  car un point d'accès est par nature un lieu proche.
- Complexité : les règles d'entrée passent dans des validateurs Pydantic ; les alias et la
  modification d'une série ont leur fonction ; un appel redondant à `edit_occurrence`
  disparaît.

### Refonte E, étape 3 : routage (30/11/2026)

- Une recherche envoie une ou deux requêtes `POST /api/v6/plan`, sans pagination (§7). La
  pagination, ses indicateurs (`explored`, `pages`, `exploration_incomplete`,
  `exploration_interrupted`), `ROUTING_MAX_PAGES` et `MOTIS_INITIAL_WINDOW` sont retirés. Une
  requête en échec est une panne, y compris la requête de toute la plage et quand un accès
  temporaire découpe la recherche.
- Sources MOTIS v2.11.4 et nigiri épinglé (18bf63c) :
  - Avec `numItineraries=0`, l'intervalle initial est exactement la fenêtre. Il est parcouru
    en entier avant tout contrôle du délai.
  - Sans `maxItineraries`, rien n'est retiré, et `plan_max_results` (256) ne borne que
    `numItineraries`.
  - Avec `numItineraries=N`, nigiri cherche d'abord N + 1 heures, puis prolonge jusqu'à N
    trajets. Il s'arrête cependant si ces premières heures sont vides (`search.h`).
  - Aucun paramètre de l'API ne borne ni ne force cette prolongation : le `max_interval_` de
    nigiri n'est pas exposé.
- Versions écartées en cours d'étape :
  - Toute la plage pour tous les objectifs : meilleur trajet identique partout, mais 5,2 à
    28,8 s pour Liège–Gand sur 24 h avec un objectif aligné, contre 0,7 à 4,2 s.
  - Prolongation native seule : aucun trajet pour Bastogne–Liège sur 24 h avant 7 h (8 pour
    l'ancien code) ni après 22 h 30 sur 10 h (départ de 5 h 19 pour l'ancien code).
- Version retenue, comparée sur MOTIS réel à l'ancien code (5ef700a) : 6 formes de requête,
  fenêtres de 3, 6 et 24 h.
  - National, 4 paires et 72 cas : meilleur trajet identique dans 72 cas. Les quatre premiers
    trajets sont identiques dans les 67 cas où l'ancien code en avait quatre. Aucun trajet de
    l'ancien code n'est perdu. 74 requêtes contre 106, dont deux requêtes dans 2 cas
    (Bastogne–Liège la nuit).
  - Bruxelles, 3 paires et 54 cas : meilleur trajet et quatre premiers trajets identiques
    dans les 54 cas. Aucun trajet perdu, 54 requêtes de part et d'autre.
  - Cas de nuit Bastogne–Liège : le départ de 5 h 19 est retrouvé en deux requêtes, 0,2 s au
    total.
  - Latence nationale sur 24 h avec un objectif aligné : au plus 3,6 s, contre 5,9 s. Pour
    Liège–Gand, 0,7 à 3,5 s sur trois passages, contre 0,7 à 4,2 s.
  - Latence nationale sur 3 et 6 h avec un objectif aligné : au plus 1,3 s, contre 7,4 s.
  - À Bruxelles, une recherche alignée prend au plus 1,9 s, contre 0,5 s. La mesure est
    bruitée : une même requête de durée minimale sur 24 h a pris de 4,7 à 33,3 s pendant
    l'étape.
  - Le délai du client est de 30 s en service. Au-delà, la recherche est signalée comme une
    panne de routage, jamais tronquée.
- GET et POST avec un corps vide donnent des réponses identiques (hors `debugOutput`) dans
  60 cas sur 60 : 3 paires à Bruxelles et 3 sur le graphe national, deux sens, cinq jeux de
  paramètres, fenêtres de 1 à 24 h. Le client utilise donc POST pour tout calcul
  d'itinéraire.
- Accès personnels de 10 min vers une gare :
  - Etterbeek, à Bruxelles, avec l'identifiant de l'arrêt en `fromPlace` (ancien code) :
    MOTIS partait aussi d'un arrêt voisin équivalent, le tram « Etterbeek Gare », sans
    aucune marche.
  - Etterbeek avec `fromOffsets` ou `toOffsets` de durée nulle : le transport part des seuls
    quais SNCB dès la fin de l'accès, ou y arrive.
  - Etterbeek avec les coordonnées seules : chaque trajet comporte une marche de 1 à 4 min
    jusqu'au quai.
  - Ottignies, sur le graphe national : la marche de 1 à 5 min disparaît avec les offsets.
    Pour un même premier train, le départ de la porte se fait 1 à 5 min plus tard (10 trains
    communs sur 11).
  - Un identifiant inconnu (« unknown feed id », « Could not find timetable location »)
    donne HTTP 404 en GET comme en POST. Il reste signalé « arrêt MOTIS introuvable ».
  - `test_motis_live.py` vérifie ce comportement. Le test échoue sur l'ancien code.
- Effets visibles :
  - Un trajet du planning garde le meilleur et les trois alternatives suivantes
    (`JOURNEY_ALTERNATIVES`). iCal et Home Assistant en listent au plus trois comme
    « Itinéraire de secours ». Avant, la première page bornait ce nombre pour les objectifs
    alignés, et les cours avec tolérance publiaient toute la fenêtre.
  - La conversation ne mentionne plus l'exploration.
  - La conversation refuse une plage de plus de 5 759 min au lieu de la tronquer (§7).
  - Le nombre de trajets demandés en natif suit `max_alternatives`.

Bloquants nécessitant l'utilisateur : quota Vertex AI suffisant pour la conversation, installation de
l'intégration dans le vrai Home Assistant (le `device_tracker` s'y choisit), adresse de
l'expéditeur du coach + accès IMAP, clé
Belgian Mobility Standard, création et visibilité des dépôts GitHub, licence de l'intégration,
autorisation de déploiement Swarm.

### Correctifs du 30/11/2026

- Panne réseau de Gemini : google-genai 3.6.1 appelle le modèle par `httpx2`. En mode
  Vertex AI, google-auth rafraîchit d'abord le jeton du compte de service, dans la même
  requête : une coupure à ce moment lève `google.auth.exceptions.TransportError`, et non une
  erreur `httpx2`. Les deux sont interceptées comme une panne réseau (`assistant/agent.py`,
  `ai/llm.py`) ; un refus du jeton (`RefreshError`) reprend le chemin d'un refus d'accès
  (« accès Vertex AI refusé (compte de service) »). La conversation annonce la panne sans
  rien modifier, même après un changement dans le tour (`test_assistant.py`, par
  `/v1/conversation`) ; l'interprète des e-mails renvoie `None`. Un vrai client Vertex AI dont
  le point de jeton est un port local fermé lève `TransportError` (`test_llm.py`) ; avec un
  jeton encore valide, l'appel du modèle vers un port fermé lève `httpx2.ConnectError`
  (vérifié hors suite). La dépendance `httpx` est retirée.
- Séries : `indoor` fait partie du modèle d'une série. Les occurrences matérialisées plus
  tard et celles reconstruites par une modification de toute la série le conservent
  (`test_operations.py`). Une série enregistrée avant ce correctif n'a pas ce champ dans son
  modèle : ses nouvelles occurrences le reçoivent après une modification de la série qui le
  fixe.
- Limiteur d'échecs : le flux `/calendar/` a son propre limiteur. Des essais sur le flux, qui
  partagent une adresse derrière le tunnel Cloudflare, ne bloquent plus l'API, ni l'inverse
  (`test_calendar_feed.py`).
- `decide_proposal` n'est plus accessible par `/v1/operations` (404 comme une opération
  inconnue, `test_assistant.py`), ce qui laissait le défaut D5 sans chemin hors tests ; l'étape
  7b a remplacé ce mécanisme (décision en langage naturel) et corrigé D5.

### Refonte E, étape 1 : registre des opérations et couches (30/11/2026)

- Chaque opération déclare son libellé et, pour une création simple, `direct` (prédicat sur
  les arguments pour `create_event`) ; les tables parallèles de l'agent sont retirées. Textes
  d'aperçu et de compte rendu, audit et règle de confirmation inchangés
  (`test_assistant_characterization.py`, `test_catalog_characterization.py`).
- `expand_all_series` est dans `domain/ops.py` : le worker n'importe plus `assistant`. Les
  contrats `layers` (ordre du §3) et `forbidden` (§2) sont tenus (`lint-imports`).
- Corrigés : `set_lock` accepte `activity:<id>` renvoyé par `get_schedule` ; une série
  déplacée, ou modifiée à partir d'une occurrence, garde ses bornes (UNTIL inchangé, COUNT
  réduit aux occurrences restantes). Une occurrence annulée seule avant le déplacement
  réapparaît dans la nouvelle série (comportement antérieur, non traité).

### Refonte E, étape 2 : données datées typées (30/11/2026)

- Lieux prévus, accès temporaires et présences aux cours sont dans `planned_location`,
  `temporary_access` (clés étrangères `RESTRICT` vers `place`) et `class_attendance` (clé
  étrangère vers `fixed_event`, supprimée avec le cours). La découpe d'une période se fait sur
  les lignes. Les opérations rendent les mêmes champs, instants en heure locale ; les accès
  temporaires sont listés par début puis lieu (avant : ordre d'écriture). Une présence partielle
  est rendue par une seule fonction, en heure locale, par `set_class_attendance` et
  `get_schedule` (avant : une borne non donnée gardait le décalage renvoyé par la base).
- Corrigés : D2, un lieu point de départ ou point d'accès d'un accès temporaire en cours ou à
  venir n'est plus supprimé (« accès temporaires » dans les usages) ; D6, le refus d'un
  déplacement du jour se lit dans les propositions `move_*` refusées ce jour local, dans le
  fuseau configuré (plus de réglage `declined_today` ni de fuseau figé à Bruxelles).
- `replan_state` (une ligne : révision de la demande en attente, heure de la demande, dernière
  tentative et sa révision) remplace `replan_requested` et `last_replan_attempt`, avec les
  mêmes règles : délai de reprise pour la même révision, acquittement dans la transaction de
  publication, écriture concurrente préservée. La révision reste un jeton renouvelé à chaque
  demande (UUID, pas un compteur) : la révision des propositions `plan_changes` en attente et
  les réglages rendus par la descente restent identiques.
- Migration `0013` : montée et descente vérifiées sur la base représentative
  (`test_migration_data.py` : contenu identique au JSON, aller-retour identique ligne à ligne)
  et par `python -m tempo.db upgrade`, `downgrade 0012`, `upgrade` sur une base dédiée. Non
  repris : les entrées dont le lieu ou le cours n'existe plus, déjà ignorées par les lecteurs
  (testé, comme la reprise d'une demande antérieure aux révisions). Une entrée hors des
  contraintes des nouvelles tables fait échouer la migration, volontairement : les opérations
  les refusaient déjà. La migration n'importe pas le code applicatif ; sa descente date les
  instants dans `TEMPO_TIMEZONE` (Europe/Brussels par défaut).
- Restent en JSON (`app_setting`) : alternance, heures de changement, réponses « examen »,
  préférences temporaires, contrôle de départ, idempotence.

### Refonte E, étape 5 : plan publié unique (30/11/2026)

- `plan_item` remplace `study_block`, `activity.planned_start_at` et les trajets du résumé :
  séances d'étude, placements des activités flexibles et trajets, chacun avec un identifiant
  stable (§5, §8). `schedule_version` reste le journal des calculs ; son résumé garde ses
  autres clés, sans `travel` ni `flexible_slots`.
- Changements observables (approuvés) : UID iCal et Home Assistant inchangés d'un recalcul à
  l'autre pour les séances, activités et trajets ; séances passées affichées avec leur état
  (faites comprises) ; une séance appariée de façon ambiguë est comptée « déplacée » au lieu
  d'un ajout et d'un retrait. Les instants des trajets sont rendus comme les autres éléments
  (fuseau de la base) au lieu du format du moteur ; ils restent égaux en instant.
- Écart accepté : un déplacement fait par `update_event` (heure demandée) ou par l'accord sur
  une proposition est déjà dans le plan ; le résultat de l'opération le rapporte et le calcul
  suivant ne cite plus que les effets qu'il induit (`plan_now.changes`), car le diff compare ce
  que le calcul déplace (`test_a_change_reports_its_concrete_effects_and_only_new_problems`).
- Séances faites : affichées et comptées dans `today_study_minutes` (cible E) ; `next_event` ne
  désigne jamais une séance faite (avant, elle n'était pas un élément du planning).
- Diff : `removed_blocks` ne compte plus les séances terminées (elles restent dans le plan) ;
  `journeys_changed` compare les mêmes champs qu'avant (statut, lieux, horaires, tronçons,
  avertissements), ligne par ligne. Une tentative rejetée garde ses trajets non `routed`
  (`explain_plan.last_rejected_attempt.journeys_with_problems`, même contenu qu'avant).
- Worker : le prochain départ est le premier trajet aller par heure de départ (avant : l'ordre
  du moteur) ; `refresh_travel` renvoie le nombre d'observations enregistrées (avant : le nombre
  d'interrogations). Les clés des notifications de départ et de rappel portent la fin du
  trajet en heure locale (avant : le décalage produit par le moteur, parfois UTC) ; une
  notification de départ ou de rappel ouverte à la montée avec une fin en UTC peut être
  renvoyée une fois.
- Rétention : une séance passée vit `VERSION_RETENTION` (30 j) après sa fin, la durée de vie de
  sa version ; le travail enregistré reste, sans la séance.
- `plan_item.version_id` d'une séance d'étude n'est lu que par la descente de 0014
  (`study_block.schedule_version_id`) ; il pourra être retiré quand cette descente ne sera
  plus requise. Pour un placement il sert au diff, pour un trajet à l'observation du worker.
- Points du plan typés (`Issue`) ; clé de notification `issue:<code>:<sujet>` et
  `pace:<tâche@échéance>` ; défaut D3 corrigé (une alerte de charge n'est plus rouverte ni
  renvoyée à chaque recalcul). Les questions gardent leur clé de texte stable.
- Migration `0014` : séances avec leur identifiant (références du travail, clés
  d'idempotence et notifications `missed:` intactes), séances passées des versions remplacées
  reprises quand elles étaient en vigueur à leur début ou déclarées, trajets de la version
  active avec ancre dérivée (l'identifiant d'un trajet change une fois, puis reste stable :
  vérifié au premier recalcul), clés des points et alertes ouverts réécrites (aucun renvoi).
  Une séance d'une version remplacée encore `planned` (hors du plan que l'ancien code montrait)
  est reprise `missed`, sans notification ; le dédoublonnage préfère la ligne de la version
  active. Non repris : copies mortes (lignes de versions remplacées avant leur début, doublons),
  trajets des versions remplacées et trajets routés des tentatives rejetées, `flexible_slots`,
  départ laissé sur une activité fixe ou sans durée. Écarts de descente : ces données, et
  l'état `missed` des séances reprises ainsi. Les propositions en attente restent valables
  (empreinte identique, vérifiée sur la base représentative) ; un déplacement de séance en
  attente se rétablit à l'accord avec son identifiant. Montée, lecture et descente vérifiées (`test_migration_data.py`, écarts listés
  dans `without_dead_copies`) et par `python -m tempo.db upgrade`, `downgrade 0013`, `upgrade`
  sur une base dédiée chargée avec la fixture.
- Ancres : une ancre répétée ne vient que d'engagements simultanés autour d'un changement de
  base, que le validateur refuse (rien n'est publié) ; l'index unique signalerait toute autre
  répétition. (Depuis le correctif de chaîne, les ancres sont uniques par construction : voir
  §12, « reprise après la seconde revue ».)
- Le planificateur actuel garde son fonctionnement ; seules la publication, la lecture du plan
  et l'identité des trajets changent. `key_of` (rattachement d'une séance à la période d'un
  objectif récurrent) reste : la période se déduit de la tâche et du début de la séance.

### Refonte E, étape 4 : profils de trajet (30/11/2026)

- Table `travel_profile` (migration `0015`, nouvelle table seulement), job `travel_profiles`
  et lecture `planning.profiles.profile` (§7, §8, §10). Étape additive : le planificateur
  actuel ne lit pas encore les profils.
- Code partagé : `find_trips` est découpé en `search` (requêtes MOTIS, une par régime d'accès)
  et en choix. Le choix est `Answer.acceptable` puis le classement, appliqués aussi aux profils
  lus. `test_itinerary`, `test_access`, `test_travel`, `test_engine` et les tests de régression
  du transport sont inchangés et passent. Un microbanc de `find_trips` donne le même temps
  avant et après le découpage : 323 et 331 µs.
- Corrections après revue indépendante :
  - Une seule version stockée, celle que MOTIS sert. L'ancienne est supprimée au premier tour
    qui connaît la nouvelle. Une panne ne supprime rien et les profils restent lisibles
    (§7).
  - Un lieu supprimé pendant un tour fait abandonner ses profils, sans erreur ni nom de lieu
    dans `job_run` ou le journal.
  - Le job passe en fin de tour : le contrôle de départ et les rappels ne l'attendent plus
    (§10).
  - L'attente après un échec se compte depuis l'heure du tour.
  - Format stocké réduit (§7).
- Vérifié :
  - `test_travel_profile.py`, sans base. Un profil d'une journée choisit exactement ce que
    choisit une recherche directe du même horaire simulé : 51 requêtes, trois objectifs, une
    ou deux bornes, préférences souples et strictes, accès par défaut et accès temporaire en
    milieu de journée. La réserve suit l'ordre du routage. Le trajet à pied est placé par la
    requête de lecture. Un trajet relu se publie comme le trajet d'origine.
  - `test_travel_profiles.py`, PostgreSQL réel. Construction : une recherche par paire et
    par date utile, puis rien au tour suivant. Invalidation, un cas par test : coordonnées,
    arrêt MOTIS, accès d'un lieu, accès temporaire d'une date, trajet maximal, nouvelle date,
    lieu supprimé. Lecture avec préférences. Nouvel horaire servi : l'ancien est supprimé
    d'entrée, les paires encore absentes ne sont pas lues. Version illisible : rien n'est
    supprimé et le profil reste lisible. Recherche en échec : les profils déjà construits
    restent, le job est en erreur sans nom de lieu, et l'attente suit l'heure du tour. Lieu
    supprimé par une autre transaction pendant le tour. Tour réel du worker avec un client
    MOTIS simulé : profils en dernier, après replanification, rappels, contrôle de départ
    et rétentions.
  - Migration : `test_migration_data.py` (entrée 0015, profils construits et lus sur la base
    représentative migrée, aller-retour identique), `python -m tempo.db upgrade`,
    `downgrade 0013`, `upgrade`.
  - MOTIS réel Bruxelles (`test_motis_live.py`). Le profil d'un jour relu depuis son JSON
    donne, pour 5 bornes et deux objectifs, le même départ, la même arrivée et le même nombre
    de correspondances qu'une recherche directe. L'itinéraire direct, avec son identifiant,
    figure parmi les trajets du profil.
    Hors suite, avec le format initial, 35 bornes de 06:00 à 23:00 et deux objectifs le 02/12 :
    meilleur trajet identique dans 269 cas sur 280 à Bruxelles (4 paires) et 207 sur 210 sur
    le graphe national (3 paires, dont Louvain–ULB). Les 14 autres sont des égalités du
    classement : même départ, même arrivée, mêmes correspondances, autres lignes. Aucun cas
    ne diffère par l'heure ou les correspondances. Les identifiants d'itinéraire sont
    identiques avec et sans temps réel.
- Construction mesurée sur MOTIS national avec le format initial (graphe du 27/11, jusqu'au
  27/01/2027), PostgreSQL local, 10 lieux publics du banc de conception. La semaine fictive
  comprend deux résidences en alternance hebdomadaire, des cours à l'ULB et à la VUB, trois
  entraînements flexibles, deux activités fixes et un séjour d'un week-end.

  | Horizon | Profils (requêtes) | Construction (tours, sans pause) | Avec les pauses du worker | Requête p50 / p95 / max | Stockage (format initial) |
  |---|---:|---:|---:|---:|---:|
  | 14 jours (défaut) | 76 | 326 s en 10 tours | ≈ 10 min | 3,5 / 8,7 / 10,0 s | 24,2 Mio (312 Kio par profil, 269 itinéraires) |
  | 42 jours (maximum d'alors) | 212 | 779 s en 24 tours | ≈ 25 min | 2,6 / 9,8 / 24,9 s | 44,4 Mio (206 Kio par profil, 164 itinéraires) |

  L'horizon va désormais jusqu'à 60 jours (`CALENDAR_FUTURE`, étape G). À 60 jours, la
  construction n'est pas mesurée : estimation par extrapolation linéaire des deux mesures,
  non vérifiée, environ 300 profils, 18 min de construction sans pause et 35 min avec les
  pauses du worker.

  Un tour a duré de 30 à 42 s : le budget d'un tour, plus la dernière recherche commencée.
  Après le 21/12, sans STIB, un profil compte moins d'itinéraires. `/metrics` répond en 69 à
  104 ms. Le format initial faisait 0,8 à 1,2 Mio de JSON par profil, compressé 4 fois par
  PostgreSQL (pglz).
- Format réduit et lecture d'un recalcul entier, mesurés sans MOTIS et sans le graphe national
  (mémoire disponible). Les profils sont générés depuis les réponses MOTIS d'une journée
  enregistrées par le banc de conception : départs, arrivées et correspondances réels de 90
  paires et trois types de jour. Les étapes sont synthétisées avec la forme mesurée sur des
  réponses réelles : 4,7 étapes par itinéraire, arrêts intermédiaires, identifiants
  d'itinéraire de 660 caractères. Le scénario compte 76 puis 212 profils de 292 itinéraires.
  - Format : 0,82 Mio de JSON par profil, contre 1,39 Mio au format initial (−41 %). Une fois
    compressé, 310 Kio, contre 388 Kio (−20 %). Les identifiants synthétiques sont aléatoires
    et ne se compressent pas : ils pèsent environ 190 Kio par profil. Sur trois profils réels
    de MOTIS Bruxelles (02/12/2026, lieux publics) : JSON 3,05 Mio contre 4,86 Mio (−37 %),
    stocké 0,81 Mio contre 1,15 Mio (−30 %), et les 1 121 itinéraires relus se publient à
    l'identique ; `test_motis_live.py` passe sur ce graphe (intégration de l'étape 4).
  - Lecture de tous les profils en une requête, puis reconstruction des trajets :

    | Profils | Requête et JSON | Trajets | Mémoire gardée | Pic du processus |
    |---:|---:|---:|---:|---:|
    | 76 | 1,9 à 2,7 s | 1,3 à 3,2 s | 212 Mio | 307 Mio |
    | 212 | 5,1 à 11,1 s | 5,4 à 9,7 s | 573 Mio | 692 Mio |

    Les écarts viennent de la charge de la machine, l'étape 5 tournant en parallèle. Tout
    reconstruire coûte environ 2,7 Mio et 25 à 45 ms par profil. L'étape 6 doit le mesurer
    avant de choisir de tout charger en une fois.
- Écarts et limites :
  - La mise à jour des données de routage tourne à 02:30 UTC, soit 03:30 l'hiver et 04:30
    l'été : après la replanification nocturne de 03:00 locale. La replanification lit les
    profils au tour qui suit leur construction. La chaîne nocturne « mise à jour, puis
    profils, puis replanification » demande d'avancer la mise à jour
    (`portainer/tempo/stack.yml`, désormais dans mtx26/infrastructure). Décision non prise.
  - Le flux STIB s'arrête au 20/12/2026 (dernier jour servi : 21/12). Au-delà, les profils
    n'ont aucun trajet STIB. Rien n'est compensé.
  - Un nouvel import le même jour, avec seulement un nouvel OpenStreetMap, garde la version
    (§7).
  - Après un nouvel import, les paires pas encore reconstruites sont routées en direct.

### Refonte E, étape 6a : banc de rejeu du planificateur (30/11/2026)

- `backend/benchmarks/replay_bench.py` mesure le planificateur par son point d'entrée de
  production, `planning.service.replan`. Il écrit l'état que lit `build_input` dans une base
  jetable du serveur PostgreSQL de test (`TEMPO_TEST_DATABASE_URL`). Le routage rejoue des
  réponses MOTIS v2.11.4 enregistrées entre 10 lieux publics, un jour par type (semaine,
  samedi, dimanche) décalé à la date demandée. Ces réponses restent hors dépôt
  (`TEMPO_BENCH_REPLAY_DIR`), faute de licences GTFS vérifiées. Aucun code applicatif n'est
  modifié. Le temps d'un calcul, le banc remplace `engine.solve` et `service.run_planning`
  pour compter les résolutions, fixer le budget CP-SAT (`--budgets`) et le nombre de workers
  (`--workers`).
- Le routage de rejeu répond comme une recherche MOTIS sur toute la fenêtre : `first` est
  ignoré et le trajet à pied est rendu sans date. Il compte chaque requête par motif :
  - position GPS ;
  - paire et date sans profil ;
  - trajet publié compromis (`observed.compromised`, `service.compromised_pairs`, la même
    lecture que le calcul) ;
  - paire et date couvertes par les profils que le worker aurait construits avant le
    changement de l'utilisateur (`profiles.wanted`, même `context_hash`).
- `ReplayProfiles` fournit ces profils au format de l'étape 4 :
  - recherche d'une journée par la fonction de production (`itinerary.search`) ;
  - stockage en JSON (`answer_payload`) ;
  - lecture comme `profiles.profile` : `None` si la paire est absente ou si son contexte a
    changé.

  Le moteur actuel ne les lit pas ; ils serviront à l'étape 6c. `tests/test_replay_bench.py`
  vérifie, sur un enregistrement synthétique, la construction et la lecture, la réserve
  identique à une recherche directe, le décalage par type de jour, le comptage par motif et
  la panne.
- Instances : les 10 graines du banc de conception, avec les mêmes tirages, puis une famille
  par situation :

  | Famille | Graines | Situation |
  |---|---|---|
  | `graines` | 10 | instances du prototype, tolérance de cours 0 |
  | `tolerance` | 10 | tolérance 10 (réglage par défaut) : plan A |
  | `perturbation` | 10 | après A publié : cours de 2 h ajouté sur la première activité située placée à partir du lendemain et nouvelle sortie de 90 min (scénario de la hiérarchie) |
  | `lieux` | 2 | week-end chez un ami (place Flagey), soirée près du Cinquantenaire |
  | `acces` | 2 | accès temporaire de l'ULB par le Bois de la Cambre (8 min), déclaré après les profils |
  | `transferts-stricts`, `transferts-souples` | 2 | au plus une correspondance, préférence stricte ou souple |
  | `epingles` | 2 | après A publié : cours ajouté aujourd'hui sur le premier élément épinglé |
  | `lieu-inconnu` | 2 | premier cours du mardi dans une salle inconnue |
  | `gps` | 2 | position fraîche à 80 m de la place Flagey, 90 min avant le premier cours |
  | `panne` | 2 | après A publié : MOTIS indisponible |

  Les familles de fonctionnalités tournent sur les graines 0 et 5 (`--feature-seeds`), soit
  3 et 8 activités situées par semaine, pour borner la durée de la passe.
- Passe complète du moteur actuel (`run_planning`) : budgets de 30 et 20 s par résolution,
  8 workers, 2 exécutions, 184 calculs en 9 162 s sur un poste partagé avec un autre agent.
  Les moyennes de non-placés portent sur les calculs qui ont produit un plan, publiés ou
  invalides. Les requêtes sont des moyennes par calcul (aucune n'est « compromise »).

  | Budget | Familles | Calculs | Publiés | Invalides | Sans solution | Tout placé | Activités non placées | Min non planifiées | Résolutions | Requêtes GPS / manquantes / couvertes | Temps p50 / p95 |
  |---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
  | 30 s | `graines` | 20 | 16 | 4 | 0 | 0 | 8,0 | 108 | 2,9 | 0 / 8,8 / 50,3 | 63,4 / 64,6 s |
  | 30 s | `tolerance` | 20 | 15 | 4 | 1 | 0 | 6,6 | 131 | 3,0 | 0 / 9,8 / 49,2 | 63,4 / 64,6 s |
  | 30 s | `perturbation` | 20 | 8 | 6 | 6 | 0 | 6,0 | 271 | 2,6 | 0 / 11,5 / 41,0 | 62,9 / 64,2 s |
  | 30 s | fonctionnalités (8) | 32 | 21 | 8 | 3 | 1 | 7,4 | 397 | 2,8 | 0,2 / 11,6 / 46,4 | 63,3 / 65,2 s |
  | 30 s | toutes | 92 | 60 | 22 | 10 | 1 | 7,1 | 243 | 2,8 | 0,1 / 10,6 / 46,7 | 63,4 / 65,0 s |
  | 20 s | `graines` | 20 | 13 | 4 | 3 | 0 | 8,2 | 275 | 2,8 | 0 / 7,8 / 45,4 | 42,5 / 43,2 s |
  | 20 s | `tolerance` | 20 | 9 | 9 | 2 | 0 | 6,7 | 545 | 2,9 | 0 / 8,8 / 44,5 | 42,7 / 43,0 s |
  | 20 s | `perturbation` | 20 | 4 | 5 | 11 | 0 | 7,8 | 408 | 2,5 | 0 / 10,3 / 35,0 | 37,1 / 43,0 s |
  | 20 s | fonctionnalités (8) | 32 | 19 | 3 | 10 | 0 | 5,4 | 584 | 2,5 | 0,2 / 10,8 / 39,7 | 41,7 / 43,5 s |
  | 20 s | toutes | 92 | 45 | 21 | 26 | 0 | 6,8 | 470 | 2,7 | 0,1 / 9,6 / 40,9 | 42,5 / 43,4 s |

  - Un seul calcul sur 184 place tout (`gps`, graine 0, 30 s) et aucun n'est `complete`.
  - Les 36 calculs sans solution ont tous une première résolution `FEASIBLE`. C'est une
    résolution de correction, à mi-budget, qui échoue : `run_planning` abandonne alors tout
    le calcul (engine.py:896-916), y compris le premier plan.
  - Les 43 invalides sont des trajets qui se chevauchent ou qui chevauchent une séance
    d'étude.
  - Le temps total vaut le budget plus deux corrections à mi-budget : environ 2 fois le
    budget plus 3 à 5 s.
  - 79 couples instance-budget sur 92 diffèrent d'une exécution à l'autre, en statut ou en
    nombre de non-placés : CP-SAT à 8 workers n'est pas déterministe.
  - Les familles se comportent comme prévu :
    - `epingles` produit des propositions `same_day` ;
    - `perturbation` produit des propositions `itinerary` ;
    - `panne` reprend les itinéraires publiés (13 `stale` et 3 `unknown` quand le plan A est
      publié) ;
    - `acces` laisse 14 paires et dates sans profil ;
    - `gps` part de la position.
- Constat pour l'étape 6c : sans aucun changement, environ 10 requêtes par calcul portent sur
  une paire sans profil. Le moteur fait partir la journée du dernier lieu de la veille
  (`route_outings`, pas de retour inventé), alors que `profiles.useful_places` ne retient
  pas ce lieu pour le jour suivant. C'est le cas, par exemple, de `vub → ulb` le 08/12 :
  vérifié pour les 6 requêtes manquantes de la graine 0. Le critère « 0 requête pour les
  paires couvertes » n'est pas touché, mais ces paires seront routées en direct si les
  profils ne les couvrent pas.
- Écarts avec le prototype (`results.jsonl`, moteur du 29/11, 10 s, tolérance 0, pagination) :
  - `graines` compte 29 plans publiés sur 40, contre 12 sur 20 non invalides ;
  - 8,0 à 8,2 activités non placées, contre 7,1 ;
  - 59 à 53 requêtes par calcul, contre 65 ;
  - 3 résolutions dans les deux cas.

  Les écarts tiennent au budget, au routage sans pagination de l'étape 3, à l'entrée lue
  en base et à la variabilité de CP-SAT. Les causes ne sont pas isolées.
- Limites :
  - rejeu par type de jour, sans temps réel ;
  - une seule étape par trajet : les préférences de ligne ou d'arrêt ne sont pas testables ;
  - `first` est ignoré ;
  - un accès part des coordonnées de son point, pas de ses quais ;
  - la date d'une paire est celle de l'heure de la requête ;
  - aucune famille ne produit de trajet compromis ;
  - la validité est celle du validateur indépendant appelé par `run_planning` : le banc ne
    revalide pas le plan publié ;
  - un plan A et ses suites partagent une transaction, avec un point de sauvegarde par
    suite ;
  - les familles de fonctionnalités ne tournent que sur 2 graines ;
  - la référence de 120 s (`--reference`) n'a été lancée que sur la graine 0. Elle y
    place tout : plan A en 233 s et 3 résolutions, perturbation en 20 s et 1 résolution.
    Aucun calcul à 30 ou 20 s n'y arrive sur cette graine.

### Refonte E, étapes 6b et 6c : planificateur à trajets intégrés, en fantôme (30/11/2026)

- **6b, le modèle** (`scheduler/solver.py`, `scheduler/model.py`). `PlanningProblem.travel`
  (`TravelNetwork`) met les trajets dans l'unique modèle CP-SAT : circuit ouvert
  (`add_circuit`) des nœuds situés fixes, nœud de fin d'horizon sans trajet, chaque activité
  située insérée dans un intervalle ou absente, chaque arc pris d'une manière (`Passage`) lue
  au début de l'activité (`add_element`). Deux non-chevauchements : les trajets d'une activité
  insérée évitent toute constante, ceux entre deux nœuds fixes seulement l'étude et les
  activités. Tolérance de cours au coût `TOLERANCE_PER_MINUTE` × `NO_DEADLINE_PER_MINUTE`
  (7 500 par minute). Poids de placement multipliés par une échelle globale qui domine toute
  préférence et la stabilité (PGCD des poids, revue de 6c). Sans réseau, le modèle est identique, indications
  comprises : 43 modèles des tests comparés à ceux de a83fcdd ; `test_scheduler` et
  `test_validate` inchangés. Invariants : `tests/test_scheduler_travel.py`.
- **6c, le planificateur** (`planning/planner.py`, `plan`), décrit au §8. Il tourne à côté de
  `run_planning`, que `replan` appelle toujours. Partagés plutôt que copiés :
  - règles de la chaîne de présence (`engine.leaving`, `engine.first_origin`) ;
  - préparation (`_settle`, `_requests`, `_flexible`) et conclusion (`_conclude`) de
    `run_planning`, refactorisé sans changement de comportement ;
  - chaîne de la publication (`engine.route_outings`) avec ses trajets lus dans les tables
    (`planner._Legs`, contrat `engine.Legs`).
- Autres ajouts : statut `unconfirmed`, profils lus par `build_input`
  (`PlanningInput.profiles`, paire d'un trajet compromis exclue), sonde
  `MotisClient.available` (devenue `check`, corrections ci-dessous). Profils : une paire d'un jour peut partir d'un lieu de la veille (§7).
- Choix techniques mesurés :
  - préréglage CP-SAT réduit avec réseau : sans sondage (4 s sur 5 avant la première solution
    d'une semaine de 4 jours), un seul tour (17 s ramenées à 7 s sur deux semaines et
    18 activités, première solution 10 s plus tôt, meilleur plan) ;
  - chaque arc n'encode que les débuts où il est possible ;
  - liens entre activités limités à un même intervalle ;
  - lecture d'une fenêtre à cheval sur minuit dans les deux tables.
- Tests : `test_engine`, `test_planner_characterization` et, par `replan`,
  `test_plan_characterization`, `test_planner_replan_characterization`, `test_decisions` tournent
  sur les deux moteurs (`planners`, fixture `planner`). Les cibles `step6` échouent avec le moteur
  actuel et passent avec le nouveau.
- Écarts approuvés, écrits par moteur dans les tests :
  - tolérance publiée seulement si le modèle l'a utilisée (départ 7:05 pour un cours seul, 14:00
    au retour), remplacé par la décision D1 (corrections ci-dessous) ;
  - panne : sans profil, trajet `unknown` au lieu de `stale` ; avec profil, `unconfirmed`.
- Nouveaux tests : `tests/test_planner.py` (tables identiques à `TravelProfile`, aucune requête
  avec profils, panne, tolérance D1, réparation). Le double `FakeRouting` répond à toute une
  journée quand on la lui demande, et à la sonde.
- Banc de rejeu (`--engine new`, une exécution, 8 workers) sur `home` (Ryzen 3 5400U), comparé
  à l'exécution 0 de la référence de l'étape 6a (moteur actuel, poste de développement). Données
  hors dépôt (`new-full.jsonl`, `full-run0.jsonl`). Le budget couvre tout le calcul du nouveau
  moteur, une résolution pour l'actuel.

  | Budget | Moteur | Calculs | Publiés | Invalides | Sans solution | Tout placé | Activités non placées | Min non planifiées | Résolutions | Requêtes GPS / manquantes / couvertes | Temps p50 / p95 / max |
  |---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
  | 30 s | actuel | 46 | 30 | 12 | 4 | 1 | 7,4 | 106 | 2,9 | 0 / 11,1 / 47,8 | 63,5 / 64,8 / 65,5 s |
  | 30 s | nouveau | 46 | 46 | 0 | 0 | 42 | 0,0 | 15 | 1,0 | 0,1 / 9,8 / 0,1 | 30,4 / 30,9 / 31,0 s |
  | 20 s | actuel | 46 | 24 | 12 | 10 | 0 | 7,3 | 509 | 2,7 | 0,1 / 9,7 / 42,2 | 42,6 / 43,3 / 44,6 s |
  | 20 s | nouveau | 46 | 46 | 0 | 0 | 32 | 0,3 | 19 | 1,0 | 0,1 / 9,7 / 0,1 | 20,6 / 20,9 / 21,3 s |

  - Tolérance 10 (`tolerance` contre `graines`, tolérance 0) : tout placé 8 sur 10 contre 10 à
    30 s, 7 contre 8 à 20 s ; 36 à 39 minutes de tolérance utilisées par calcul en moyenne (au
    plus 99), chacune au coût de 7 500.
  - Les 0,1 requête « couverte » viennent de `acces` : la recherche directe d'une journée sans
    profil (accès temporaire) a un régime qui commence à minuit, que le banc date du lendemain,
    couvert.
  - Requêtes « manquantes » : jours après un lieu atteint plus tôt que la veille, paires d'un
    changement fait après les profils (`perturbation`, `acces`). Sur la graine 0, les paires
    partant d'un lieu de la veille font passer les profils de 120 à 166 et ces requêtes de 24
    à 2.
  - Profils lus : 276 par calcul en moyenne, sur 342 utiles.
  - Une seule exécution : la variabilité entre exécutions n'est pas mesurée. Les machines
    diffèrent.
- Limites et suites :
  - `replan` n'appelle pas encore `plan` (6d) ; budgets 30/20 s et retrait de
    `MAX_CORRECTIONS`, `MAX_BLOCKS_PER_TASK_DAY` et de l'ancien moteur en 6d et 6e ;
  - la sonde n'est appelée que par `plan` ;
  - texte `unconfirmed` absent de l'iCal et de Home Assistant (6d) ;
  - lecture des profils : 276 par calcul sur le banc ; en production chacune coûte une requête
    et un décodage (25 à 45 ms mesurés à l'étape 4) ; lecture groupée depuis (corrections de
    6c) ; décodage paresseux essayé puis retiré (« décodage des profils » ci-dessous) ;
  - bloc épinglé déplacé géré comme avant (D10 non corrigé).

### Refonte E, corrections de l'étape 6c (30/11/2026)

Revue générale et contre-analyse CP-SAT de 6c, décisions D1 et D2 de l'utilisateur.

- **Une seule implémentation des trajets (T1).** `_Legs` (`planning/planner.py`) lit les tables
  et produit les `TravelBlock` de la chaîne fixe, des arcs du circuit et du plan publié ;
  chaque `Passage` porte ses blocs (`Passage.blocks`). La publication reprend les blocs que le
  modèle a réservés (clé : retour ou non, ancre, ce qu'il sert, origine, destination) ;
  `route_outings` reçoit cette lecture (`legs=`) et ne route plus rien. Supprimés : la
  matérialisation par `travel.py` (`_materialize`), `Tables.find`, `Tables.mixed`,
  `Tables.direct`, `TripFinder` et la réparation structurelle (`_faulty` par écart
  modèle/publication). `travel.class_trip` est extrait de `travel._trip` et partagé.
- **Tolérance (D1).** La règle 6:1 de `travel.class_trip` choisit le trajet publié d'un arc de
  cours parmi ceux qui partent au plus tôt au départ du modèle (aller) ou arrivent au plus tard
  à son arrivée (retour), sans croiser l'étude ni les activités. Attentes communes aux deux
  moteurs rétablies (départ 9:28, retour 11:55, `test_plan_characterization`). Écart accepté
  par l'utilisateur (01/12) : le footing après le 11:52 (`test_a_class_may_be_left_early…`)
  suit le 13:30 avec le nouveau moteur, le modèle ne dépensant la tolérance que pour placer
  quelque chose (pas de règle « au plus tôt ») ; c'est l'attente de référence, celle de
  l'ancien moteur reste jusqu'à 6e.
- **Liens entre segments (T2)** : sortes de lien de `leaving` dans le modèle (direct, retour à
  la base, lieu prévu, rupture), retours et reprises partagés par activité. Sonde P1 : test
  commun (`test_two_activities_of_one_gap_follow_each_other_through_a_planned_location`).
- **Lieu inconnu (T3)** : l'activité suivante est placée sans trajet d'arrivée. Sonde P3 :
  test commun.
- **Dominance (T4)** : `bound` cumule le maximum de chaque coût de préférence et de stabilité ;
  l'échelle rend tout placement et une minute de tolérance plus chers que cette somme
  (assertion). Sondes P4, P5a, P5b : tests de `test_planner.py`. Sans réseau, le modèle est
  inchangé (mêmes termes, même ordre).
- **Réparation (T5)** : seconde résolution dans le budget restant, créneaux nommés par le
  validateur exclus ; test qui la provoque (`test_a_violation_gets_one_more_resolution…`).
- **Panne (T6, M5)** : la sonde devient `check()` (lève l'erreur et sa raison) ; en échec,
  aucune recherche ; un trajet cherché avec succès dans le calcul reste `routed`.
- **D2** : séance en attente = nœud fixe à son créneau, trajets au vrai statut, évitée par tout
  sauf son alternative (`TravelNetwork.owner`) ; nouveau moteur seulement, l'ancien publie
  toujours la séance sans trajet (correction risquée dans `run_planning`).
- **Mineurs** : M3 (fautives par identifiants), M4 (plus d'état `_current`, plus de mutation de
  `requests`), M6 (`enumerate`). Nuit d'un lien jugée sur le jour de fin de la première
  activité. `_moves` juge depuis les nœuds fixes voisins et, depuis la revue, les activités prévues
  voisines.
- **Profils (T7)** : `profiles.reader`, une requête par calcul (texte JSON, décodé à la
  lecture) ; sur `home`, 300 profils (14,2 Mo) : 276 lectures en 0,46 s une par une contre
  0,34 s groupées (requête 0,06 s), base locale sans latence réseau. `wanted` ajoute les lieux
  du dernier jour antérieur qui en avait hors résidences.
- **Mesures CP-SAT (T7)**, `home`, une passe, nouveau moteur, données hors dépôt
  (`preset-*.jsonl`, `new-acc.jsonl`). Une suite de tests d'un autre arbre tournait en même
  temps (charge 9 à 11) : temps et résultats non comparables à 6c ; dans ces conditions le
  commit 110181f lui-même ne trouve aucune solution sur `graines` s5 à 20 s.
  - Préréglages, 16 calculs à 20 s (`graines`, `tolerance`, `perturbation`, `fenetres-larges`,
    graines 5 à 8) : livré 9 publiés et 7 sans solution ; `cp_model_presolve=False` 6 et 7 (3
    invalides, défaut D1 corrigé depuis) ; indication complétée 9 et 7, p95 29,5 s. Le
    préréglage livré est gardé.
  - Passe d'acceptation (112 calculs) : à 30 s, 41 publiés sur 56 (hors `fenetres-larges` : 41
    sur 46, 4 sans solution, 1 invalide : trajet Flagey -> Stade sur une séance d'étude,
    `perturbation` s8) ; à 20 s, 32 sur 56 (32 sur 46, 14 sans solution) ; `fenetres-larges` :
    aucun plan aux deux budgets ; une résolution ; p95 35,7 et 24,2 s ; 259 à 271 profils lus.
    **Critères d'acceptation non atteints.** Modèle de `graines` s5 : 7 363 variables avant
    présolution, construction 4,5 s, présolution d'environ 10 s.
- **Recherches directes sur un vrai MOTIS** : non mesurées (Docker arrêté, 2 Go libres sur le
  poste).
- **Suppressions possibles en 6e** (le nouveau moteur seul) : dans `travel.py`, `_outbound`,
  `_return_trip`, `plan_day_travel`, `_Rules`, `Previous`, `_trip`, `TravelPlan` (gardé comme
  contrat de `_Legs` tant que `route_outings` l'attend) ; dans `engine.py`, `run_planning`,
  `MAX_CORRECTIONS`, `_uncovered_travel`, `_travel_clashes`, `CachedRouting`,
  `previous_travel` ; `MAX_BLOCKS_PER_TASK_DAY`.

### Refonte E, étape 6c : coût du modèle (01/12/2026)

- **Causes mesurées** (`home` libre, un calcul profilé : cProfile, journal CP-SAT et taille du
  modèle, script hors dépôt). `graines` s5 à 20 s : le commit des corrections de 6c compte
  162 000 cellules `add_element` pour 88 000 valeurs distinctes (110181f : 182 000 cellules,
  55 000 valeurs) ; la présolution, qui développe chaque table en littéraux, prend les 11 s
  restantes sans commencer la recherche ; la construction Python prend environ 9 s sous profil,
  dont 60 % pour lire et décoder les profils (447 tables jour × paire). Les valeurs distinctes
  pèsent plus que les cellules : tables de départ des liens directs (29 000 cellules, 26 000
  valeurs), heures de début et de fin des trajets (une valeur presque par cellule).
  `fenetres-larges` s5 : 1,88 M cellules, construction de 52 s sous profil (399 000 appels
  `link`, une table par paire d'activités et par début), limite CP-SAT nulle.
- **Réductions** (`solver.py`, `planner.py`, sans règle ni changement de comportement) :
  débuts impossibles exclus par le domaine de la position locale (plus de table
  « possible ») ; départ d'un lien direct contraint sur le début de son premier trajet (plus
  de table de départ) ; un instant de trajet est le début de l'activité plus une table de
  décalages, qui prend peu de valeurs ; tables égales et positions locales partagées (le lien
  direct ne dépend que du lieu quitté et des intervalles où l'activité quittée finit) ;
  caractéristiques des liens calculées une fois par activité ; recherches `latest` et
  `earliest`, événements et liens directs mémorisés par calcul.
- **Effet** (profil, `graines` s5) : 109 000 cellules, 8 000 et 4 300 valeurs distinctes pour
  les débuts et fins de trajets, recherche lancée à 1,8 s, première solution à 2,6 s.
  `fenetres-larges` s5 : 655 000 cellules, construction de 40 s sous profil.
- **Passe d'acceptation** (`home` libre, une passe, `--engine new --runs 1`, 112 calculs,
  `perf-acc.jsonl` hors dépôt ; entre parenthèses, la passe du commit des corrections de 6c) :
  - 46 instances hors `fenetres-larges`, à 30 s : 45 publiées (46), 1 invalide (0),
    0 sans solution (0), 44 tout placé (32), p95 30,6 s (31,2) ; à 20 s : 46 publiées (31),
    0 invalide, 0 sans solution (15), 34 tout placé (27), p95 20,9 s (21,3) ; une résolution
    par calcul. Le commit 110181f plaçait tout dans 42 et 32 cas.
  - Invalide : `perturbation` s9 à 30 s, « journey VUB Etterbeek -> Stade Roi Baudouin
    overlaps study Analyse », sans seconde résolution (budget épuisé). Même défaut que
    `perturbation` s8 au commit des corrections (« Place Flagey -> Stade »), non corrigé ici :
    les réductions ne changent pas les solutions admises, seulement le chemin de la recherche.
  - `fenetres-larges` : 3 plans sur 10 à 30 s (graines k3 et k4), aucun à 20 s ; la seule
    construction du modèle dépasse 20 s pour 8 activités par semaine (jusqu'à 33 s) ; à 60 s
    (sonde, graines 2, 5, 9), seule la graine 2 (k5) a un plan, les graines k8 aucun.
    **Critère non atteint** pour cette famille sans règle nouvelle : la taille vient des
    débuts candidats (toute l'horizon, 24 h sur 24, grille de 15 min) multipliés par les
    paires d'activités liables ; la décision (budget, restriction des débuts ou des liens)
    revient à l'utilisateur.

### Refonte E, étape 6c : chaîne publiée autour d'une séance en attente (01/12/2026)

- **Défaut** (`perturbation` s9 à 30 s, s8 au commit des corrections de 6c, chaque fois avec
  une proposition `itinerary`) : un trajet publié vers la séance en attente croisait l'étude.
  Le modèle réservait les trajets d'un seul circuit, celui où l'alternative de la séance est
  insérée (en ignorant la séance, D2) ; la publication retire l'alternative, proposée, et
  relie directement ses voisins (`solver.py`, `_add_travel` : l'arc fixe de l'intervalle n'est
  pas pris quand l'alternative y est insérée ; `planner.py`, `publish` : trajets de la séance
  exclus des choix du modèle puis recalculés). Ce trajet de contournement n'était dans aucune
  contrainte. Sonde : cours 8-10 h et 18-20 h, séance prévue au club à 16 h 30 qui n'atteint
  plus le cours de 18 h, alternative à 11 h 30 ; le trajet campus -> club de 15 h à 16 h 30
  croisait l'étude de 14 h à 15 h 30. L'ancien moteur publie la séance sans trajet : valide.
- **Correction** (`solver.py`, `_bypass`) : chaque arc est construit par une fabrique
  (`makers`) ; avec une séance en attente, un second `add_circuit` sur les mêmes arcs, les
  alternatives absentes, donne la chaîne publiée. L'arc qui relie les voisins d'une
  alternative y est pris quand celle-ci est entre eux : ses manières sont construites une
  seconde fois, présentes seulement alors, et évitent ce que le plan publié garde (étude,
  activités, engagements, créneaux, la séance) sans l'alternative ni ses trajets. Les arrêts
  des liens d'une alternative sont séparés de ceux des autres liens (un retour à la base
  partagé aurait été compté dans les deux chaînes). `PlanResult.passages` suit la chaîne
  publiée ; `publish` reprend tous ses trajets, y compris ceux de la séance (plus de filtre).
  Sans séance en attente, le modèle est inchangé (mêmes variables, même ordre).
- **Test commun** : `test_engine.py::test_the_study_avoids_the_journeys_published_for_a_session_waiting_for_approval`
  (échoue sans la correction avec le nouveau moteur, passe avec l'ancien).
- Coût : le second circuit et les arcs de contournement n'existent qu'avec une séance en
  attente (rare) ; mesuré par la passe d'acceptation ci-dessous.

### Refonte E, étape 6c : décodage des profils, essayé puis retiré (01/12/2026)

- Un décodage paresseux des profils (heures d'abord, trajet complet quand il est choisi) a
  réduit le temps des tables de 4 à 10 % seulement sur le banc (`graines` s2/s5,
  `fenetres-larges` s2/s5, médiane de 3 exécutions ; écart entre exécutions jusqu'à 30 %) pour
  ~130 lignes et une seconde représentation des réponses : retiré à la revue de 6c. Le coût
  des tables vient du nombre de recherches `latest`/`earliest` (une par début candidat, lieu et
  intervalle), pas du décodage. Reste du banc : `tables_seconds` (tables, lecture, décodage et
  recherches compris) et `cpsat_seconds` par calcul.
- **Passe d'acceptation de référence** (`home` libre, une passe, `--engine new --runs 1`,
  112 calculs, `s6-acc3.jsonl` hors dépôt ; entre parenthèses, `perf-acc.jsonl`) :

  | Budget | Instances | Publiés | Invalides | Sans solution | Tout placé | Non placées / calcul | p50 / p95 / max |
  |---|---:|---:|---:|---:|---:|---:|---:|
  | 30 s | 46 habituelles | 46 (45) | 0 (1) | 0 (0) | 43 (44) | 0,15 | 30,5 / 30,9 / 31,3 s |
  | 20 s | 46 habituelles | 46 (46) | 0 (0) | 0 (0) | 38 (34) | 0,35 | 20,6 / 20,8 / 20,9 s |
  | 30 s | `fenetres-larges` | 3 (3) | 0 | 7 (7) | 3 | 0 | 31,0 / 31,3 / 31,3 s |
  | 20 s | `fenetres-larges` | 2 (0) | 0 | 8 (10) | 2 | 0 | 20,9 / 23,1 / 23,2 s |

### Refonte E, étape 6c : corrections de la revue (01/12/2026)

Le comportement de l'ancien moteur fait référence ; tests communs aux deux moteurs
(`test_engine`) sauf mention.

- **Minuit** : `Tables.latest`/`earliest` lisent les tables des jours de départ de la fenêtre
  (deux à cheval sur minuit), le meilleur trajet selon le classement de chaque table
  (`_best`) ; un retour à 00:10 après une soirée n'est plus `impossible`.
- **Départ anticipé** : vers un lieu prévu, le retour depuis un cours a deux variantes, comme
  l'aller (`_into`) : à l'heure, ou anticipé dans la tolérance avec `early` payé
  (`TravelNetwork.arrive` rend une liste de chemins).
- **Dominance (T4)** : l'échelle des poids de placement se fonde sur leur plus grand commun
  diviseur (`_place` le tient, 1 250 en pratique) : deux plans qui placent différemment, tolérance
  comprise, diffèrent d'au moins `scale × pgcd` > somme bornée des préférences et de la
  stabilité. Tests du solveur (`test_scheduler_travel`).
- **Créneau prévu** : `_moves` juge aussi le créneau depuis les activités prévues voisines du même
  intervalle (laisser le modèle juger seul fait échouer deux tests de proposition).
- **Blocs épinglés** : jugés contre la chaîne à l'heure (`_Circuit.official`) ; la tolérance de
  cours reste une décision du modèle.
- **Panne** : un trajet est `unconfirmed` si sa propre table vient d'un profil
  (`Tables.stored`), pas quand une table voisine manque (test du nouveau moteur).
- **Invariant T1** : tout trajet routé publié qui sert un événement a la clé d'un trajet réservé
  par le modèle ; tests des séances en attente (alternative reliée à une activité, deux
  alternatives consécutives) : nouveau moteur.
- **Écart ouvert, `travel_clash`** : l'ancien moteur ajoute `travel_clash` « aucun créneau
  compatible trouvé après les recherches effectuées » à une séance non placée à cause des
  trajets ; le nouveau ne la distingue pas d'un manque de créneau (`unplaced` seul, ou une
  proposition). Le rétablir demanderait une analyse de cause nouvelle : question ouverte. Le
  motif reste lu par la migration 0014 et affiché comme texte d'issue ; le nouveau moteur
  n'émet `travel_clash` que pour un routage indéterminé.

### Refonte E, étape 6c : simplifications de la revue (01/12/2026)

Mêmes solutions optimales ; sans réseau, seuls les domaines de stabilité se resserrent (écarter
aussi les débuts impossibles y change le créneau choisi entre ex aequo : un test d'opération
échoue).

- Solveur : un début où le chemin est impossible prend dans la table de tolérance une valeur
  qu'elle a déjà (une table constante n'a plus d'`element`) ; avec réseau, les débuts d'une
  activité qui chevauchent le temps occupé constant sont écartés (`_candidates`) ; distance de
  stabilité bornée à 25 h (un même jour local) au lieu de 48 h, ce qui réduit `bound` et
  l'échelle de dominance.
- Planificateur : l'événement d'une activité placée est construit par `engine.activity_event`
  (circuit, publication, ancien moteur) ; la publication n'est construite qu'une fois
  (`_conclude` la fait quand on ne la lui donne pas).
- `profiles.profile` retiré (les tests lisent par `reader`) ; banc : préréglages `no-presolve`
  et `full-hint` retirés (`Timed` ne fait que mesurer CP-SAT).
- Non faits : une liste unique des trajets fixes avec propriétaires (les quatre listes
  alimentent six contraintes `no_overlap` distinctes ; ordre du modèle à préserver, non
  vérifié) ; `Passage.spans` dérivé de `blocks` (lu à chaque début dans `_way`, perte non
  mesurée). Pistes « fenêtres larges » non demandées : tables monotones en booléens,
  intervalle redondant, symétries.

- **Mesure** (`home`, une passe, `--engine new --runs 1`, `s6-rev.jsonl` hors dépôt ; entre
  parenthèses `s6-acc3`) :

  | Budget | Instances | Publiés | Invalides | Sans solution | Tout placé | Non placées / calcul | p50 / p95 |
  |---|---:|---:|---:|---:|---:|---:|---:|
  | 30 s | 46 habituelles | 45 (46) | 1 (0) | 0 (0) | 45 (43) | 0 (0,15) | 30,4 / 30,7 s |
  | 20 s | 46 habituelles | 46 (46) | 0 (0) | 0 (0) | 41 (38) | 0,28 (0,35) | 20,5 / 20,7 s |
  | 30 s | `fenetres-larges` | 5 (3) | 0 | 5 (7) | 3 | 0,2 | 30,9 / 31,1 s |
  | 20 s | `fenetres-larges` | 2 (2) | 0 | 8 (8) | 2 | 0 | 20,7 / 21,2 s |

  L'échelle de dominance plus grande (PGCD, ×5,5 sur les sondes) ne dégrade pas CP-SAT. Un
  calcul invalide : `lieux` s5-k8 à 30 s, « journey Résidence A -> Bois de la Cambre leaves r1
  but the user is at cinq » (trajet partant de la base alors qu'un lieu prévu couvre ce moment)
  ; non reproduit en rejouant l'instance (solution différente, valide) ; la réparation n'agit
  pas sur une violation qui ne nomme aucune activité. Cause : section suivante.

### Refonte E, étape 6c : plan invalide du banc (01/12/2026)

- **Cause** : dans `_Network.arrive`, après un cours suivi d'un changement de base, le trajet
  vers l'activité depuis la nouvelle base n'était borné que par `stop[1]` (None pour un
  changement de base) : il pouvait partir avant l'arrivée du retour vers cette base. Les étapes
  d'un chemin sont constantes ; le solveur interdit leur chevauchement, pas leur ordre.
  Défaut antérieur à F1 ; l'ancien moteur n'est pas touché. Désormais, le trajet suivant part
  après `stop[1]` et après l'arrivée du retour (`_after`), dans `arrive` comme dans `leave`.
  Pour `leave`, aucun cas n'a été construit : le trajet fixe de changement de base, occupé,
  chevauche l'activité. Test commun aux deux moteurs : `test_the_way_from_a_new_base_leaves_once_there`.
- **Réparation** : une violation de trajet nomme désormais l'activité qu'il sert
  (« Origine -> Destination for activity:<id> »). La violation d'une présence porte le libellé
  « titre début » d'une séance. `_faulty` les reconnaît, donc la seconde résolution s'applique.
- **Revue** : `_moves` relie toujours un créneau prévu à toute activité prévue du même
  intervalle ; le restreindre aux seules voisines ajouterait une règle, donc rien n'a changé.
  `fixed_travel` (capacité avant échéance) relit la chaîne avec
  tolérance, comme avant F4. Seuls les blocs épinglés se jugent contre la chaîne à l'heure.
  `Tables.trips` réutilise `_tables`.
- **Défaut commun aux deux moteurs, non corrigé** : quand une activité suit de près la fin d'un
  lieu prévu, la chaîne part de la base en vigueur au début de l'activité (`_base(start)`). Son
  trajet peut alors partir de cette base avant la fin du lieu prévu ; le trajet de retour
  (`_base_changes`) est omis parce que l'intervalle de la chaîne couvre ce moment. Exemple : un
  lieu prévu de 18:00 à 20:00, une activité à 20:30 à une heure de la résidence. Le validateur
  refuse ce plan (« leaves home but the user is at friend »), qui n'est donc pas publié. Un cas
  voisin : une activité au lieu prévu qui commence à son début exact, alors que le trajet
  d'arrivée est omis. Sonde : `.analysis/refonte/s6/probes/s6d/boundary.py`. Corriger ce défaut
  revient à décider d'où part ce trajet (lieu prévu ou résidence) dans `route_outings`, que les
  deux moteurs partagent. La question reste ouverte.

### Refonte E, étape 6d : bascule de `replan` (01/12/2026)

- `planning.service.replan` appelle `planner.plan`. Pour revenir en arrière, il suffit de
  rétablir l'appel à `engine.run_planning`. L'ancien moteur reste pour les tests paramétrés
  jusqu'à 6e. Les tests qui passent par `replan` ne tournent plus qu'avec le nouveau moteur ;
  la fixture `planner` et les marqueurs `step6` de ces tests sont retirés. Ceux de
  `test_planner_characterization` restent, car ce fichier appelle encore les deux moteurs.
- Caractérisation : un plan publié par l'ancien moteur, puis recalculé par le nouveau, ne
  rouvre aucune notification et garde les identifiants des éléments inchangés
  (`test_switching_planner_reopens_nothing_and_keeps_identifiers`).
- Budgets : `SOLVER_SECONDS` (10 s) est remplacé par `WORKER_SOLVER_SECONDS` (30 s, valeur par
  défaut de `replan` et de `PlanningInput`) et `CONVERSATION_SOLVER_SECONDS` (20 s, `plan_now`
  et simulation). `solve` n'a plus de budget par défaut. `propose_alternatives` et le budget
  de 60 s d'un tour sont inchangés.
- `MAX_BLOCKS_PER_TASK_DAY` est retiré. Il ne bornait que le modèle sans réseau, celui de
  l'ancien moteur : aucun effet sur le nouveau. `MAX_CORRECTIONS` reste jusqu'à 6e.
- Textes passagers de `unconfirmed` (iCal, Home Assistant, assistant) : non faits, par décision
  de l'utilisateur. En cas de panne de MOTIS, l'ancien planning sera conservé jusqu'au retour du
  routage ; une étape suivante retirera `unconfirmed` et `stale`. L'intégration Home Assistant
  reste inchangée.
- Le banc patche désormais `service.plan`. `test_non_splittable_located_task_is_one_session`
  déclare l'activité juste avant son début réel : le nouveau moteur peut la placer à l'instant
  du calcul, sur le lieu de base.
- **Mesure** (`home`, une passe, `--engine new --runs 1`, `s6d.jsonl` hors dépôt ; entre
  parenthèses `s6-acc3`) :

  | Budget | Calculs | Publiés | Invalides | Sans solution | Tout placé | Min non planifiées (moy.) | p50 / p95 |
  |---|---:|---:|---:|---:|---:|---:|---:|
  | 30 s | 56 | 51 (49) | 0 (0) | 5 (7) | 48 (46) | 3 (0) | 30,5 / 31,0 s |
  | 20 s | 56 | 48 (48) | 0 (0) | 8 (8) | 39 (36) | 10 (24) | 20,5 / 21,0 s |

  Les écarts « sans solution » viennent tous de `fenetres-larges`. Un calcul ne fait toujours
  qu'une résolution. Le plan invalide `lieux` s5-k8 de `s6-rev` ne se reproduit pas.
- Écart consigné : le conteneur MOTIS local (`tempo-motis-brussels`) ne tourne pas, donc les
  tests MOTIS réels n'ont pas été lancés. L'étape ne touche pas au routage.
- Écarts acceptés (décision utilisateur) : `travel_clash` n'est pas rétabli ; la distance de
  stabilité reste ramenée à 25 h ; les fenêtres larges restent une limite, sans règle
  nouvelle.

### Récupération = activité ordinaire (01/12/2026)

- Demande de l'utilisateur : une récupération est une activité comme un entraînement, sans
  traitement particulier ; seul l'ordre des séances du coach (`sequence_group`) reste une
  contrainte. Retirés des deux moteurs (solveur et validateur communs) :
  `TrainingPreferences.rest_days`, `FlexibleActivity.rest_days`, `PlanningProblem.sport_days`,
  `_rest_ok` et les paires d'entraînements du solveur, le contrôle « recovery too short » avec
  `PlacedSession.training` et le paramètre `timezone` de `validate_schedule`, qui ne servaient
  qu'à lui. Retirés aussi : les champs `rest_days` de `create_event`, `update_event`, des
  préférences d'entraînement et du modèle d'une série ; la règle du prompt et la récupération
  de la liste des valeurs jamais inventées ; la promesse de la notification d'import du coach.
- Migration `0018` : colonne `activity.rest_days` et sa contrainte supprimées ; clé `rest_days`
  retirée du réglage `training_preferences`, des préférences temporaires, des modèles de séries
  et des exceptions d'occurrence (un modèle qui la garderait ferait échouer le déplacement de
  sa série : « champs inconnus »). Descente : colonne remise à 0 ; ni les valeurs ni les clés ne
  reviennent (l'ancien code les lit avec une valeur par défaut). Une demande conversationnelle
  encore en attente dont les arguments contiennent `rest_days` échoue proprement à sa
  confirmation (« arguments invalides ») ; les demandes expirent en 24 h, aucun nettoyage n'est
  fait.
- Vérifié : `test_migration_data.py` (entrée `0018`, déplacement d'une série migrée à la tête,
  aller-retour ; réglages hors fixture dans
  `test_0018_drops_rest_days_from_the_training_preferences`) ; l'ordre du coach reste testé
  (`test_coach_order`, `test_coach_order_survives_absent_middle_session`, import du coach).
  Pas de banc : le modèle ne fait que perdre des contraintes. Suite complète avec le contrat
  Home Assistant (`home`) : 1025 réussis, 28 ignorés, 2 échecs attendus (étape 6) ;
  `lint-imports` : 6 contrats respectés.

### Refonte E, étape 6e : suppression de l'ancien moteur (01/12/2026)

- Un seul planificateur : `planner.plan`. Retirés : `engine.run_planning` (boucle de
  corrections, retours provisoires, bloc remplaçant, re-routage), `_uncovered_travel`,
  `_travel_clashes`, `MAX_CORRECTIONS` ; dans `transport/travel.py`, `plan_day_travel`,
  `_outbound`, `_return_trip`, `_trip`, `_Rules`, `Previous` ; `itinerary.CachedRouting` ;
  `service._previous_travel` et `PlanningInput.previous_travel` ; `FlexibleActivity.travel_before`
  et `travel_after`, `PlacedActivity.reserved` (la réserve autour d'une activité ne servait
  qu'à l'ancien moteur) ; l'option `--engine` du banc de rejeu. `route_outings` ne reçoit plus
  le routage : les trajets viennent toujours de `planner._Legs` (`engine.Legs`), qui rend un
  `TravelPlan` (gardé : contrat entre la chaîne et `_Legs`). `travel.class_trip` (classement
  partagé), `TravelStatus` et ses textes de panne (`stale`, `unconfirmed`) restent : une étape
  suivante les traite. `engine.py` garde les entrées, le résultat et les règles partagées
  (chaîne, conclusion, capacités, validation) ; sa fusion avec `planner.py` (plus de
  2 300 lignes) n'apporterait aucune simplification.
- Le retour arrière vers l'ancien moteur prévu en 6d (« rétablir l'appel ») n'a plus d'objet.
- Budget à une seule source : `PlanningInput.solver_seconds` (par défaut
  `WORKER_SOLVER_SECONDS`) ; `replan` ne le remplace que si l'appelant en donne un.
- `Tables._tables` lit chaque jour de la fenêtre au lieu de la tronquer à deux : une fenêtre
  ne dépasse jamais 24 h (trajet maximal, retour avant un arrêt du même jour, six heures sans
  arrêt), donc deux jours au plus ; aucun effet observable.
- Tests : le paramétrage par moteur (`planners`, marqueur `step6`) est retiré, chaque
  assertion du nouveau moteur est gardée. Les tests de `plan_day_travel` (`test_travel`,
  `test_alerts`, `test_transport_regressions`, `test_motis_live`) passent par `_Legs` sur les
  tables (`tests.test_travel.day_travel`). Supprimés, leur comportement n'existant plus :
  itinéraire publié gardé pendant une panne (`stale`), cache `CachedRouting` (la lecture
  unique des tables est couverte par `test_planner`), retour par une alternative évitant
  l'étude hors tolérance de cours, et, à la demande de l'utilisateur (étape suivante),
  les tests d'épinglage et de propositions de déplacement du moteur. Le test de recalcul de 6d
  compare deux calculs du planificateur. Rétabli après la revue de B et C :
  `test_a_planned_slot_reached_from_the_planned_activity_before_it_is_kept` (F3), qui passe
  tel quel sur `planner.plan` et ne teste pas l'épinglage.
- Mesures `metrics` (`s6e-avant` d9bd54d, `s6e-apres`) : planning/ 4 386 → 4 087 SLOC,
  scheduler/ 1 889 → 1 872, transport/ 2 860 → 2 598 ; fonctions 790 → 778 ; complexité
  cognitive totale 4 260 → 4 136 ; contrats d'import 6/6.
- Écart consigné : le MOTIS local (`tempo-motis-brussels`, port 18080) ne répond pas ;
  `test_motis_live` n'a pas été lancé.
- Défaut aux bornes d'un lieu prévu (étape 6c), décision « une seule présence » : l'origine
  d'un début de chaîne est la base juste avant son premier événement (`engine._origin`, dans
  `route_outings` et dans le réseau du modèle). Une activité au lieu prévu qui commence à son
  début exact a désormais son trajet depuis la résidence
  (`test_an_activity_at_the_start_of_a_planned_location_is_reached_from_before`). Deux effets
  de la même règle, voulus (revue de B et C) : un engagement fixe au début exact d'un lieu
  prévu reçoit son trajet depuis la résidence (dîner chez l'ami à 20:00, lieu prévu à partir de
  20:00 : trajet résidence -> ami,
  `test_a_commitment_at_the_start_of_a_planned_location_is_reached_from_the_residence`) ; un
  changement de résidence fixé à l'heure exacte d'un cours part de l'ancienne résidence, où
  l'utilisateur se trouve juste avant
  (`test_a_residence_change_at_the_start_of_a_class_leaves_from_the_former_residence`). Le
  défaut voisin (une activité qui suit de près la fin d'un lieu prévu partait de la résidence
  après le retour, ou restait non placée) est corrigé à l'étape suivante (C2).

### Refonte E, étape C2 : trajet direct après la fin d'un lieu prévu (01/12/2026)

- Défaut laissé ouvert en 6e (sonde `s6d/boundary.py`) : une activité qui suivait de près la
  fin d'un lieu prévu partait de la résidence après le retour du lieu prévu, ou restait non
  placée quand ce détour ne tenait pas, le modèle comptant ce retour comme du temps occupé.
- Règle (décision « trajets automatiques et directs ») : l'utilisateur qui se trouve au lieu
  prévu à sa fin y reste jusque-là, et la chaîne repart de là. Si l'événement suivant est le
  même jour, sans autre changement de base entre-temps (`engine._left` à l'époque, aujourd'hui
  `engine._leaves_from`), son trajet part du lieu prévu après sa fin et remplace le retour ;
  sinon le retour se fait à la fin, comme avant. La règle vaut pour les engagements fixes comme pour
  les activités (une seule chaîne).
- Chaîne (`route_outings`) : un début de chaîne précédé d'une telle fin commence par elle (un
  événement d'une minute au lieu prévu, sans trajet vers lui). Ces fins sont relevées dans
  `Outings.starts`, avec celles dont `_base_changes` fait le retour. Le premier départ du plan
  (`first_origin`) se décide au début de la chaîne et non plus dans `route`.
- Modèle : chaque fin relevée par la chaîne fixe devient un nœud fixe du circuit (`_Node.stay`).
  Aucun trajet n'y mène : la chaîne s'arrête avant, `leave` comme en fin d'horizon. Quand rien
  n'est inséré, son intervalle porte le retour, qui n'est plus du temps occupé
  (`_Circuit.busy`). Une activité insérée après lui part du lieu prévu après sa fin le même
  jour, sinon après ce retour (`engine.resuming`, dans `_Network.arrive`). La publication
  s'arrête aux mêmes nœuds (`route_outings(starts=...)`) et réutilise les trajets du modèle.
- Effets observables :
  - un engagement fixe le jour où finit le lieu prévu est rejoint depuis ce lieu ;
    `test_a_planned_location_is_reached_before_it_starts_and_left_when_it_ends`
    (caractérisation, lieu prévu au club jusqu'à 07:00, cours à 10:00) attend désormais
    club -> campus à 09:20 au lieu de club -> résidence à 07:00 puis résidence -> campus ;
  - effet de bord : une activité placée pendant le lieu prévu, suivie d'une activité après sa
    fin le même jour, revient au lieu prévu puis en repart au lieu d'aller directement de
    l'une à l'autre (le nœud de fin sépare les deux intervalles du circuit) ;
  - une activité ne peut toujours pas chevaucher la fin d'un lieu prévu où l'utilisateur se
    trouve (avant : le retour, temps occupé ; maintenant : le nœud).
- Vérifié : `test_an_activity_after_a_planned_location_leaves_from_there_after_its_end`
  (sonde : lieu prévu 18:00-20:00, activité au club entre 20:00 et 22:00, 30 min depuis le lieu
  prévu, 60 depuis la résidence ; écrit avant le changement, échouait : activité non placée)
  donne l'activité à 20:45 et le trajet ami -> club parti à 20:05, sans retour.
  `test_an_activity_the_morning_after_a_planned_location_follows_its_return` couvre le
  lendemain (retour à 22:00, puis départ de la résidence) : le premier banc l'a révélé, une
  activité du lendemain matin n'était plus placée (`_out_of` sautait la seule variante du
  nœud, son événement suivi étant l'officiel lui-même).
- Banc (un passage, `s6c2b`, comparé à `s6e`) : à 30 s, 51 calculs publiés sur 56, aucun
  invalide, 5 sans solution (`fenetres-larges`), 49 tout placé, comme avant ; à 20 s, 48
  publiés, aucun invalide, 8 sans solution, 44 tout placé (42 avant). Écart consigné :
  `lieux` s5-k8 pose désormais une question « base ou obligation » sur le lieu prévu du jeudi
  soir (une séance au début de ce lieu prévu, ailleurs). Le modèle permettait déjà ce placement,
  et la question n'entre pas dans son coût ; C2 change la solution trouvée dans le temps
  imparti (quatre rejeux : coût parfois meilleur, parfois moins bon). Le premier passage (`s6c2`, avant le correctif ci-dessus) avait un calcul
  `INFEASIBLE` (`perturbation` s9-k8, 20 s), sur une instance sans lieu prévu où C2 ne change
  rien. Il n'a pas été reproduit en quatre passages : défaut latent du modèle, à part.
- Mesures `metrics` (`c2-avant` 8cef8da, `c2-apres`) : SLOC 19 057 → 19 122, fonctions
  779 → 783 ; complexité cognitive totale 4 136 → 4 168 (`route_outings` 58 → 71,
  `_gap_ways` 27 → 31, `_base_changes` 16 → 19) ; contrats d'import 6/6.

### Refonte E, étape C2 : corrections de la revue (02/12/2026)

- Défauts relevés par la revue (sondes, routage simulé) :
  - P8, P7 (régression de C2) : un cours jusqu'à la fin du lieu prévu, ou au-delà avec la
    tolérance, ramène à la résidence, mais le dîner du soir partait du lieu prévu : plan
    invalide avec seulement des engagements fixes. `_left` ne vérifiait pas où était
    l'utilisateur, comparait la fin suivie au lieu de la fin officielle et admettait l'égalité ;
  - P9 (régression) : un lieu prévu au retour impossible devenait un nœud du circuit, et plus
    aucune activité n'était insérée après lui jusqu'à l'engagement suivant (plusieurs jours) ;
  - P5, P6 (antérieur à C2) : un retour vers le lieu prévu qui l'atteignait à sa fin ou après
    rendait le plan invalide. Le changement de base était sauté et l'utilisateur supposé au
    lieu prévu.
- Règle (décision du 02/12) : la fin d'un lieu prévu n'est un point de départ que si
  l'utilisateur y est à cette fin (`engine._at_end`). La partie de chaîne précédente s'y
  termine strictement avant (dernier événement sur place à sa fin officielle, ou retour
  réalisable qui y arrive), ou s'est terminée avant son début. Rester au lieu prévu après sa
  fin jusqu'au départ vers l'événement suivant du même jour, même plusieurs heures, est voulu :
  c'est la règle « aucun retour implicite » de toute la chaîne. Sinon, la chaîne continue
  depuis le dernier événement, jamais en repassant par le lieu prévu après sa fin.
- Chaîne (`route_outings`) : chaque partie garde son dernier événement et son retour.
  `_at_end` en déduit où est l'utilisateur et depuis quand, seul calcul aussi pour une
  activité insérée (`_Network.leave`), puis décide du nœud de départ. Un retour vers la base
  de fin d'un événement qui arriverait une fois cette base changée va vers la base en vigueur
  à l'arrivée (`engine._late`) ; une base inconnue à l'arrivée garde le retour, comme avant.
  La règle vaut dans la chaîne comme dans le modèle (`_Network._back`). Elle a été fixée par
  la seconde revue ci-dessous : cette première correction ne faisait aucun retour et faisait
  partir le retour du lieu prévu de la base déclarée, comme tout changement de base hors
  chaîne. `_base_changes` ne relève
  une fin que si l'utilisateur y est (partie précédente : la dernière finie avant elle) et que
  son retour est réalisable (P9 : sinon, comportement d'avant C2, retour hors chaîne).
- Modèle : la chaîne à l'heure (fin officielle) décide des nœuds de fin ; depuis l'étape R3 de
  la refonte U, c'est la seule chaîne (la tolérance n'entre plus dans le modèle). Une activité
  insérée juste avant un tel nœud doit y
  laisser l'utilisateur avant cette fin, sinon elle n'est pas insérée là. Le nœud reste ainsi
  vrai pour l'activité du soir qui en part.
- Simplifications : `_left` et `resuming` sont remplacés par une seule question, « de quel
  lieu prévu part cette partie de chaîne ? » (`engine._leaves_from`, avec `_at_end`), posée par
  la chaîne et par le modèle (`_Network.arrive`). `planner._return` est retiré : le retour d'un
  lieu prévu est reconnu par son ancre `stay-out:{ref}`.
- Effets observables (sondes de la revue) :
  - P7, P8 et P9 rendent le plan d'avant C2 ;
  - P6 (réunion au campus finie à 17:30 ou 17:45, lieu prévu chez l'ami jusqu'à 18:00) : pas
    de retour chez l'ami ; retour du campus à la maison (règle de la seconde revue ; cette
    première correction faisait partir le retour du lieu prévu de la base déclarée à 18:00) ;
  - P5 (activité au club de 16:45 à 17:45, fenêtre exacte) : non placée. Son retour vers le
    lieu prévu arriverait après sa fin et devrait aller à la maison ; mais sans activité
    insérée, la fin du lieu prévu est un nœud fixe dont le retour reste du temps occupé pour
    le modèle, qui ne peut donc pas réorienter le retour de l'activité insérée (défaut ouvert,
    étape G avec P1) ;
  - P5 et P6 avec un retour à temps (fin à 17:15 ou 17:00) sont inchangés ;
  - hors périmètre, P1b (P1 serré) n'est plus invalide : ses deux activités ne sont pas
    placées, l'enchaînement direct club-club relevant du défaut P1.
- Balayage de 576 cas autour de la fin d'un lieu prévu (fins à 17:30, 18:00 et le lendemain
  07:00, engagement ou cours finissant avant ou à cette fin, dîner le soir, activités avant et
  après, tolérance 0 ou 15 min, deux routages simulés) : 52 plans invalides à cf4dc01, aucun
  après. Les mêmes 128 plans sont complets. Douze plans valides à cf4dc01 perdent une activité
  finissant avant la fin du lieu prévu (17:30) : ils y revenaient après sa fin (arrivée à
  17:45) puis en repartaient, ce que la règle exclut et que le validateur ne voyait pas. Les
  placer demanderait de réorienter le retour de l'activité, ce que le modèle ne peut pas faire
  tant que le retour du lieu prévu reste du temps occupé (cause de P5 ; défaut ouvert, étape G
  avec P1, qui irait directement au club).
- Tests (écrits avant, échouaient) :
  - `test_a_planned_location_is_left_after_its_end_only_when_the_user_is_there` (P8, P7) ;
  - `test_no_way_back_to_a_planned_location_that_has_ended_on_arrival` (P6, P5) ;
  - `test_a_planned_location_without_a_way_back_does_not_block_the_next_days` (P9).

  La sonde `s6d/boundary.py` (sans l'ancien moteur) et les tests de C2 donnent le même
  résultat qu'avant.
- Banc (un passage, `c2fix`, comparé à `s6c2b` et `s6e`) :
  - à 30 s : 50 calculs publiés sur 56, aucun invalide, 6 sans solution, 48 tout placé. Seul
    écart : `fenetres-larges` s1-k4, sans réponse dans le budget (5 sans solution, 49 tout
    placé avant). Cette famille n'a aucun lieu prévu et son modèle est inchangé ;
  - à 20 s : 48 publiés, aucun invalide, 8 sans solution, 47 tout placé (44 pour `s6c2b`, 42
    pour `s6e`) ;
  - `lieux` s5-k8 pose toujours sa question « base ou obligation ».

  Le passage a porté sur le premier état du correctif, sans repassage. Les retouches suivantes
  laissent identiques les sondes et les 576 cas du balayage : fusion dans `_leaves_from`,
  calcul unique dans `_at_end`, base inconnue à l'arrivée qui garde le retour.
- Mesures `metrics` (`c2fix-avant` à cf4dc01, `c2fix-apres` sur ce commit, arbres propres ; la
  mesure `c2-apres` de C2 portait sur un arbre modifié) :
  - SLOC 19 122 → 19 150 ;
  - fonctions 783 → 783 : `_left`, `resuming` et `_return` retirés, `_at_end`, `_leaves_from`
    et `_late` ajoutés ;
  - complexité cognitive totale 4 168 → 4 188 (`route_outings` 71 → 77, `_Network.leave`
    16 → 21, `_at_end` 9, `_leaves_from` 3 contre 5 pour `_left`) ;
  - complexité cyclomatique de `_base_changes` 18 → 22, une fonction de plus au-dessus de 20 ;
  - contrats d'import 6/6.
- Seconde revue (03/12/2026) : la revue de cette correction est refusée. Décision : option A.
  - Défauts relevés :
    - plantage `IndexError` de `route_outings` (`plan.blocks[-1]`) sur une partie de chaîne
      sans trajet dont le retour, impossible sans délai, n'est pas gardé. Exemple : réunion
      en cours, lieu prévu à la résidence dès sa fin, dîner le soir ;
    - avec une tolérance de cours plus longue que le trajet, un retour à temps depuis la fin
      suivie était publié au départ de la fin officielle et arrivait après la fin du lieu
      prévu : plan invalide ;
    - le retour non fait laissait partir le retour du lieu prévu de chez l'ami alors que
      l'utilisateur était au campus. L'activité du soir n'était pas placée.
  - Règle : le retour qui arriverait après le changement de base va vers la base en vigueur
    à l'arrivée (§7), dans la chaîne comme dans le modèle. L'arrivée est jugée comme un
    départ à la fin officielle, soit `max(fin, fin officielle + durée)`. La partie de chaîne
    couvre cette arrivée : `_base_changes` ne crée plus de retour du lieu prévu, même quand
    la base en vigueur est atteinte avant sa fin. Ce dernier cas (maison à 10 min du campus,
    ami à 30) manquait à la proposition du relecteur, qui gardait un trajet « Ami → Maison ».
  - Code :
    - `engine._late` rend l'arrivée jugée ;
    - `route_outings` refait la partie vers la base de cette arrivée et trouve le retour par
      `returning`, sans index ;
    - `_Network._back` refait le retour vers cette base, ou n'en fait aucun si c'est le lieu
      de l'événement.
  - Tests (chacun échouait avant) :
    - P6 (`test_no_way_back_to_a_planned_location_that_has_ended_on_arrival`) : trajet campus
      → maison, plus la variante maison à 10 min ;
    - `test_the_way_back_after_a_class_is_judged_from_its_official_end` ;
    - `test_an_activity_after_the_end_of_a_planned_location_is_reached_from_the_class` ;
    - `test_an_impossible_way_back_from_a_commitment_under_way_is_reported` (plantage).
  - Balayages. « Lieu absent » : trajet qui part, le même jour, d'un lieu où l'utilisateur
    n'est pas :
    - 756 cas du relecteur : à cf4dc01, 82 plans invalides, 30 avec un lieu absent et 353
      activités ; avant ce correctif, 4, 36 et 348 ; après, 0, 0 et 364, sans activité perdue ;
    - 378 cas, maison à 10 min du campus : à cf4dc01, 46 plans invalides et 17 avec un lieu
      absent ; avant ce correctif, 0 et 29 ; après, 0 et 0, sans activité perdue ;
    - 576 cas de l'auteur : 52 plans invalides à cf4dc01, aucun après. Les activités placées
      restent les mêmes qu'avant ce correctif ; les douze pertes valides de la première
      correction, relevées plus haut, sont inchangées.
  - Effet sur la tolérance : avec une tolérance de 15 à 20 min et un lieu prévu finissant juste
    après le cours (chez l'ami jusqu'à 18:10, cours jusqu'à 18:00, 20 min de trajet), le plan
    va désormais du campus à la maison à la fin du cours, au lieu de quitter le cours tôt pour
    repasser chez l'ami (sonde `stayend.py` de R3 : à cc8a123, campus → ami à 17:45 ou 17:40
    puis ami → maison à 18:10 ; à fe16ce6 et après R3, campus → maison à 18:00).
  - Reste ouvert : le cas du plantage reste invalide, comme à cf4dc01 (le test vérifie
    désormais ce statut). Le retour impossible sans délai n'est pas gardé dans le plan, et le
    trajet du dîner part de la maison alors que l'utilisateur est au campus.
- Reste ouvert (étape G), une ligne chacun :
  - P1 : une activité pendant le lieu prévu, suivie d'une autre après sa fin le même jour,
    repasse par le lieu prévu au lieu d'aller directement de l'une à l'autre ;
  - `lieux` s5-k8 : question « base ou obligation » sur le lieu prévu du jeudi soir ;
  - `perturbation` s9-k8 : un calcul `INFEASIBLE` isolé (20 s), non reproduit.

### Refonte E, étape D : verrou unique, plus d'épinglage (02/12/2026)

- Demande de l'utilisateur (01/12) : plus aucun épinglage automatique ; un seul mécanisme,
  le verrou posé ou retiré explicitement (`set_lock`, en conversation). Immobiles : événements
  fixes (iCal, compétitions, rendez-vous fixes), éléments commencés ou passés, éléments
  verrouillés. Tout le reste, y compris les séances et activités prévues aujourd'hui, est
  replacé librement par le modèle ; la stabilité reste un simple coût, le jour même compris.
- Supprimé : l'épinglage du jour (`Commitment.pinned`, `PlanningInput.pinned_blocks`,
  `engine._settle`, `_displaced`, `_pinned_blocks`, `PlanningOutcome.kept_blocks`), `allow_today`
  (`plan_now`, `replan`, `build_input`, consigne de Lia) ; les propositions automatiques de
  déplacement (`PendingMove`, `planner._moves`, `_waiting`, séance en attente D2 avec son nœud
  fixe et le second circuit `solver._Builder._bypass`, créneaux réservés
  `PlanningInput.reserved`, `service._publish_moves`, `_expire_moves`, `MOVE_KINDS`, refus « pas
  de nouveau placement ce jour-là », `move_activity` / `move_block` dans `proposals`,
  `pending_move` du calendrier) ; les propositions de déverrouillage (`unlock_block`,
  `unlock_activity`, `ConflictKind`, `Commitment.movable` / `underway`) ; le statut
  `pending_approval` et la liste `pending_approval` du résumé, de `get_summary` et de `plan_now`.
  Une activité que le validateur refuse encore après la seconde résolution sort du plan (non
  placée), sans proposition.
- Conflits : tout chevauchement entre éléments immobiles (fixes, verrouillés, commencés, séances
  verrouillées) devient une notification `fixed_conflict` (`race_conflict` avec une
  compétition), comme deux engagements fixes avant ; rien ne bouge, l'utilisateur déverrouille
  par `set_lock`. Une notification de conflit se ferme d'elle-même quand le calcul publié ne
  le relève plus (déverrouillage, cours déplacé : `resolve_absent`, comme les questions et les
  points du plan ; décision prise lors de la revue de D). Conflits sans type et clé en UTC
  (indépendante du fuseau de la session) : après la mise à jour, chaque conflit encore ouvert
  est notifié une fois de plus et apparaît une fois dans `new_conflicts`. Gardés hors
  épinglage : `coach_plan_change`, l'import d'e-mail interprété, les alternatives d'échéance.
  Un refus ne concerne que sa proposition.
- Migration 0019 : les propositions `move_*` / `unlock_*` encore en attente deviennent
  obsolètes (historique des décidées gardé) ; `allow_today` quitte les options de recalcul des
  demandes conversationnelles en attente. Aucune colonne propre à l'épinglage n'existait. La
  descente ne rend rien (`test_migration_data.py`).
- Home Assistant 0.7.2 : la ligne « Déplacement proposé » du calendrier est retirée. Le statut
  `pending_approval` reste connu du capteur d'état (une version active calculée avant la mise à
  jour le porte jusqu'au calcul suivant).
- Vérifié : `test_today_items_move_freely_unless_locked_or_started` (une activité du jour
  replacée sans accord, une verrouillée et une commencée gardées, deux conflits notifiés,
  aucune proposition) ; `test_a_session_displaced_today_is_placed_again_without_a_proposal` ;
  verrou gardé jusqu'au déverrouillage
  (`test_locked_training_under_a_new_class_is_kept_until_the_user_unlocks_it`).
  `scripts/live_scenario.py` (étape 4 : conflit d'un bloc verrouillé notifié, puis levé par
  déverrouillage) n'a pas été rejoué (pile Docker).
- Coût observé : les séances du jour étant libres, le modèle a plus de décisions. Dans
  `test_soak.py`, la meilleure solution est trouvée en 2 s environ, mais la preuve
  d'optimalité prend jusqu'à 11 s (référence : 3 s au plus). Quand le serveur est saturé par
  un autre calcul, un cycle du worker atteint 19 à 30 s (15,4 s seul). La borne du test
  (15 s, sous le budget de 30 s décidé pour le worker) suit désormais ce budget
  (`2 × WORKER_SOLVER_SECONDS`, une seconde résolution pouvant utiliser le reste). Performance
  de la preuve d'optimalité : à revoir avec l'étape G.
- Bilan : application −749 lignes nettes (+204/−953, migration comprise), tests −217,
  documentation +47. Mesures `metrics` (`D-avant` cf4dc01, `D-apres`) : SLOC 19 122 → 18 463,
  fonctions 783 → 769, CC max 87 → 61 (`build_input`), fonctions CC > 10 : 122 → 118,
  complexité cognitive totale 4 168 → 3 970 ; contrats d'import 6/6. Suite complète (home,
  contrat HA) : 947 réussis, 28 ignorés, `test_soak.py` en échec sous charge avant
  l'alignement de sa borne sur le budget (ci-dessus) ; intégration HA : 71 réussis.
- Banc (un passage, `s6D`, comparé à `s6c2b`) : à 30 s, 50 calculs publiés sur 56 (51 avant),
  aucun invalide, 6 sans solution (5 : `fenetres-larges` s2-k5 en plus), 49 tout placé comme
  avant ; à 20 s, 48 publiés, aucun invalide, 8 sans solution, 43 tout placé (44). Écarts par
  instance à 20 s, dans les deux sens : `perturbation` s3-k6, s9-k8 et `lieux` s5-k8 meilleurs ;
  `epingles` s5-k8 (60 min non planifiées) et `panne` s5-k8 (3 activités non placées, 390 min)
  moins bons. `epingles` s0-k3 place désormais les deux éléments déplacés au lieu de les
  proposer, en 17,8 s au lieu de 3,8 s (modèle plus libre). Un seul passage : la part du bruit
  d'un rejeu à l'autre n'est pas mesurée.

### Refonte E, étape 7a : colonnes des demandes (30/11/2026)

- Propriétaire, fil et échéance d'une demande conversationnelle passent de `proposal.details`
  aux colonnes `user_id`, `conversation_id` et `expires_at` (§5). Les écrivains
  (`save_draft`, `stage_plan_changes`, par `store.propose`) et les lecteurs (`list_proposals`,
  `pending_proposals`, `active_requests`, `proposals.decide`, rétentions du worker) les
  utilisent. Comportement inchangé : mêmes portées par utilisateur et par fil, mêmes
  échéances (seule une demande conversationnelle en a une), mêmes rétentions, mêmes
  réponses. `proposal_out` montre toujours l'échéance dans `details`, en UTC, sans
  propriétaire ni fil.
- La double clé `changes` (brouillon) / `plan_changes` (aperçu) reste : `proposal_revision`
  reconnaît un aperçu à sa clé `plan_changes`. Un brouillon qui la porterait recevrait une
  empreinte, et sa confirmation répondrait « obsolète » après un changement du planning au
  lieu de demander la précision. Sa fusion relève de l'étape 7c.
- Migration `0016` : chaque clé présente remplit sa colonne et quitte `details` ; la descente
  remet chaque colonne non NULL dans `details`, l'échéance en UTC ISO 8601 comme
  l'application l'écrivait.
- Vérifié :
  - `test_migration_data.py` : entrée `0016` (colonnes égales aux clés chargées, rien
    d'autre ne change) ; lectures à la tête (`list_proposals` de chaque propriétaire et
    fil, avant et après l'échéance, identique à la réponse de 0015) ; aperçu sans fil et
    brouillon sans fil, échéances à la microseconde : visibles et décidables par leur
    propriétaire depuis tout fil, aller-retour exact.
  - `test_assistant_characterization.py` : portée, échéance et rétention d'une demande par
    les points d'entrée, test écrit et passé avant la modification.
  - Sur un PostgreSQL dont le fuseau de session n'est pas UTC (`ssh home`, Europe/Brussels),
    trois tests de `test_migration_data.py` échouent déjà avant cette étape (descente de 0013 :
    borne de présence laissée au cours écrite à `+01:00`) ; ils passent avec `PGTZ=UTC`.

### Refonte E, étape 7b : confirmation en langage naturel (30/11/2026)

- Plus aucun code : ni préfixe d'identifiant, ni code secret (essayé puis abandonné le même
  jour, sans migration). L'expression `PROPOSAL_DECISION` et le chemin de décision de l'API,
  l'opération de catalogue `decide_proposal` et l'attribut `user_only` sont retirés.
  `decide_proposal` devient un outil de contrôle de la conversation (`assistant/pending.py` :
  `DecideIn`, `waiting_proposals`, `decide_request`), sur `proposals.decide` et
  `catalog.replay_plan_changes`. L'aperçu finit par « Êtes-vous d'accord ? », le brouillon par
  « Pour abandonner la demande, dites-le simplement. » ; la question du plan du coach ne cite
  plus d'identifiant.
- Garde (`agent._undecidable`) : la liste des demandes en attente avant le message de
  l'utilisateur (demandes non expirées du fil, propositions du planificateur et du coach) est
  prise au début du tour ; toute autre reçoit « Cette demande n'attend pas de décision. ».
- Décision et nouvelle demande dans un même message (`ToolLoopAssistant._reply`) : la
  décision s'applique aussitôt dans le point de sauvegarde du tour ; celui des changements
  préparés (`working`) n'est ouvert qu'au premier d'entre eux, et une décision demandée ensuite
  reçoit une erreur courte. Dans un pas à plusieurs appels, la décision passe d'abord. Un
  aperçu ou une interruption de la nouvelle demande n'annule donc pas la décision ; une panne
  de Gemini annule le tour, décision comprise. La réponse donne le fait de la décision, puis le
  résultat ou l'aperçu de la nouvelle demande.
- Changements visibles : une décision passe par Gemini (`used_llm` vrai, rien pendant une
  panne) ; la réponse est le fait (« Confirmé : … », « Refusé : … », « Demande
  abandonnée. », « Cette demande n'est plus valable… ») ; une demande expirée n'est plus
  présentée ni décidable en conversation ; `operations` contient `decide_proposal` ; l'audit
  `op:decide_proposal` disparaît (les audits `proposal_*` restent). D5 est corrigé : le test de
  caractérisation passe sans marqueur. Home Assistant 0.7.1 est inchangé (« Répondez à Tempo,
  par exemple « accepte la proposition » ou « refuse ». »).
- Vérifié (`ssh home`) : `test_assistant_characterization.py` (un modèle scripté qui affirme
  avoir confirmé ou décide une demande préparée pendant le tour ne décide rien ; au tour
  suivant « ouais vas-y » applique, « non merci » refuse ; « oui, et ajoute le dentiste
  demain » confirme puis crée directement ; « oui, et annule mon rendez-vous de jeudi »
  confirme puis présente l'aperçu de l'annulation, appliquée au message suivant ; une
  décision après un changement préparé dans le tour est refusée ; une panne de Gemini après la
  décision laisse tout intact ; `/v1/operations` ne décide rien),
  `test_assistant.py`, contrat Home Assistant avec l'intégration inchangée ; suite complète :
  894 réussis, 28 ignorés, 7 échecs attendus (D7 et étape 6).

### Refonte E, étape 7c : conversation indépendante de Gemini (01/12/2026)

- Paquet `tempo.application` (couche entre `api`/`worker` et `assistant`) : `requests.py` (le
  tour d'une demande : `open_turn`, `stage`, `decide`, `finish`, `ask`, `resume`, `abort`,
  `replay`), `conversation.py` (boucle `ToolLoopAssistant`, consignes, protocole `ChatModel`)
  et `gemini.py` (`GeminiChat`, seul adaptateur). Contrat d'import : la conversation et les
  demandes n'importent ni `tempo.ai`, ni `google`, ni l'adaptateur ; le worker n'importe pas
  `application`. `assistant/agent.py` et `assistant/pending.py` sont supprimés.
- Tours réels : une mutation demandée par le modèle s'exécute dans le point de sauvegarde du
  tour et le modèle lit son vrai résultat ; l'identifiant de chaque entité créée (activité, ses
  occurrences, tâche, rappel, exception de disponibilité) passe par `OpContext.new_id` et
  s'enregistre avec l'étape (`ids`) ; le rejeu après accord les redonne dans le même ordre. La
  prévisualisation réutilise le dernier `plan_now` du tour s'il suit la dernière étape. Un lot
  s'exécute donc deux fois entre la demande et l'accord (le tour, puis le rejeu), au lieu de
  trois. Supprimés : `preview_plan_changes`, `PreviewChange`, `PreviewIn`,
  `PREVIEWABLE_OPERATIONS` (égal aux mutations du catalogue : remplacé, dans
  `test_assistant.py`, par la liste auditée des changements transactionnels), les références
  `$ref` (`resolve_references`, `_save_references`), `stage_plan_changes`,
  `replay_plan_changes`. La règle de confirmation (`_requires_approval`) et la décision en
  langage naturel (7b) sont inchangées.
- D7 corrigé : l'erreur d'une étape est rendue au modèle sans interrompre le tour ; seul un
  échec corrigé dans le tour (la même opération réussit ensuite) est tu, sinon il est annoncé
  et le lot n'est pas appliqué, comme avant ; une lecture en erreur ne remplace plus la
  réponse du modèle. Les deux tests de caractérisation D7 passent sans marqueur.
- Données (migration `0017`) : les étapes d'un brouillon passent de `changes` à
  `plan_changes` ; une étape `plan_now` devient `plan` (options du recalcul, `{}` par défaut) ;
  chaque étape reçoit `ids: []` ; une demande en attente contenant une référence (`$ref`,
  `is_ref`) devient obsolète. Descente : clés remises, `plan` redevenu la dernière étape, `ids`
  retirés, demandes conversationnelles en attente obsolètes. `proposal_revision` reconnaît un
  aperçu à son type (un brouillon n'a pas d'empreinte, comme avant).
- Changements visibles : une erreur d'opération corrigée dans le tour n'annule plus le lot ;
  « et si » sur un ajout simple isolé : le modèle l'exécute puis le simule (`plan_now`
  `dry_run`), Tempo en présente l'aperçu avec le diff et « oui » au message suivant l'applique
  (un tour, comme avant) ; un `plan_now` avec options répété à l'identique n'interrompt plus ;
  les messages d'échec se terminent par un point (« … . Aucune modification appliquée. ») ;
  une décision en échec dit « Impossible : … » une seule fois. Migration : `dry_run` d'un
  ancien `plan_now` de brouillon est retiré ; un brouillon ne déclare pas de `plan_now` comme
  étape ; une reprise recalcule avec les options de sa demande.
- Vérifié (`ssh home`, contrat Home Assistant avec l'intégration inchangée) : les deux tests D7
  sans marqueur ; un client sans Gemini (tour ouvert à la main, puis boucle sur un modèle
  scripté sans fournisseur) prépare deux créations, exécutées exactement deux fois jusqu'à
  l'accord, recréées sous les identifiants montrés à l'aperçu ; `test_migration_data.py`
  (entrée `0017`, lectures à la tête, aller-retour, références et re-planification de
  `0017`) ; `lint-imports` (6 contrats). Suite complète : 898 réussis, 28 ignorés, 5 échecs
  attendus (étape 6).

### Refonte E, étape 7d : limites artificielles retirées (01/12/2026)

- Décision H : `MAX_PLAN_CHANGES` (cinq changements par demande, cinq corrections par
  reprise), les plafonds de 20 activités à conserver ou à libérer et `MAX_AGENT_STEPS` (16
  appels au modèle par tour) sont supprimés. Le budget de 60 s reste la seule borne d'un tour :
  il protège l'attente de Home Assistant (150 s). Une boucle sans fin s'arrête donc au budget
  (« Je manque de temps pour finir »), et le coût d'un tour aux appels rapides peut croître.
- D5 (semaine d'un plan du coach donnée dans la conversation) reste corrigé : le test de
  caractérisation passe sans marqueur.
- Vérifié (`ssh home`, contrat Home Assistant avec l'intégration inchangée) : une demande de
  six changements donne un seul aperçu ; une boucle sans réponse s'arrête au budget. Après
  les corrections de la revue (options du recalcul jamais rétrogradées, échec non corrigé
  annoncé et lot non appliqué, « et si » simulé puis confirmé par « oui », `plan_now` refusé
  comme étape déclarée) : suite complète, 902 réussis, 28 ignorés, 5 échecs attendus
  (étape 6).

### Refonte E, étape 9a : bornes de saisie, rétentions et seuils (01/12/2026)

- Décision H : une seule borne pour les périodes datées et la durée d'un événement,
  `CALENDAR_FUTURE` (60 jours), sans restriction : avant, journée entière sur 31 jours, lieu
  prévu et accès temporaire 60 jours, durée 14 jours à la création et 24 h à la modification.
  Les préférences temporaires gardent 90 jours (passer à 60 serait une restriction, à
  soumettre à l'utilisateur). La fenêtre flexible n'a plus de borne haute (14 jours en dur
  avant ; le planificateur ne regarde que son horizon). Les plafonds de l'alternance (4 résidences, période de 28 jours, 12 périodes
  affichées) sont retirés sans remplacement.
- Longueurs de texte dérivées des colonnes (`db.models.column_length`) dans le catalogue,
  l'import iCal (UID), l'import du coach, l'analyse de texte et les notifications ; notes
  bornées par `MAX_NOTES_CHARS` (10 000, la borne de l'import ; la conversation acceptait
  5 000) ; un corps d'e-mail est coupé à `MAX_INPUT_CHARS`, la borne de l'interpréteur.
- Décision F : les activités ne sont plus purgées (`ACTIVITY_RETENTION` supprimée) ; les
  purges techniques gardent leurs durées.
- Seuils de présence et de notification regroupés dans `const.py` (§10), valeurs inchangées ;
  le délai « en retard » d'un rappel (5 min) y rejoint les autres. Intervalle iCal du worker
  dans `const.py`. Défauts en ligne de `get_setting` retirés hors planification.
- Code mort : `ParseResult.understood`, compteurs `skipped_past` et `unchanged` de l'import du
  coach. Le reste du point (constantes MOTIS, défauts de fonctions du transport et du
  planificateur, `workers=8`) et les alternatives calculées attendent l'étape 6 (9b).
- Vérifié (`ssh home`) : caractérisation des bornes et de la purge des activités sur main
  (14 réussis) ; suite complète avec le contrat Home Assistant après la première version,
  911 réussis, 28 ignorés, 5 échecs attendus (étape 6) ; après le retour aux 90 jours des
  préférences temporaires et le retrait de la borne de la fenêtre flexible, Ruff, mypy et
  tests ciblés (bornes, opérations, catalogue, décisions, worker : 154 réussis, 1 ignoré).

### Décisions 12-13 : authentification et PostgreSQL (01/12/2026)

- Décision 12 : un jeton d'API aléatoire et un jeton distinct pour `/calendar/<jeton>.ics`
  (mauvais jeton : 404), comparés par `hmac.compare_digest` dans `api/app.py` et
  `api/calendar_feed.py`. Supprimés : la rotation (`api_token_previous`, secret
  `tempo_api_token_previous`), les contrôles de composition (32 caractères au moins, 16
  distincts, pas d'espace), les limiteurs d'échecs (`api/auth.py`,
  `AUTH_*`, réponses 429) et `proxy_headers=False`, qui ne servait qu'à l'adresse cliente des
  limiteurs. Les essais sont arrêtés par le réseau (port non exposé, tunnel limité à
  `/calendar/`) et les jetons viennent de `secrets.token_urlsafe(32)` ; un jeton faible saisi à
  la main n'est plus refusé au démarrage. Une seule vérification reste (demande de
  l'utilisateur) : jeton du calendrier différent du jeton d'API, car le lien du calendrier est
  partagé et ne doit jamais ouvrir l'API (`Settings`, refus au démarrage). Intégration Home Assistant 0.7.2 : erreur « trop de
  tentatives » retirée (un 429 deviendrait une erreur inattendue).
- Décision 13 : image officielle `postgres:16.16-alpine3.24` (l'empreinte qui servait de base à
  `tempo-postgres`) pour la base et la sauvegarde, un seul rôle, `tempo_owner`, propriétaire du
  schéma. Supprimés : `deploy/postgres.Dockerfile`, `deploy/db/init-roles.sh`,
  `python -m tempo.db grant-runtime`, le rôle `tempo_app` et ses deux secrets, l'audit en ajout
  seul par privilèges (aucune purge automatique de `audit_entry`, comme avant), l'image
  `tempo-postgres` de la CI. La boucle de `deploy/backup/backup.sh` est écrite dans la commande
  du service `backup` : l'image officielle ne contient pas le script et la pile n'en monte
  aucun (éditeur web de Portainer) ; même contrôle de l'archive, mêmes 14 jours, purge après
  une sauvegarde réussie seulement. `restore_drill.sh` reste dans le dépôt et passe par l'entrée
  standard de `docker exec`. `tempo.logs` garde `basicConfig` et le niveau d'avertissement de
  `httpx2` (URL iCal secrète) ; le second réglage du niveau racine, redondant, est retiré.
- Variante Alpine plutôt que `postgres:16` (Debian) : le répertoire de données de production a
  été initialisé avec la bibliothèque C musl ; la glibc de la variante Debian trierait le texte
  autrement et rendrait ses index incohérents.
- Production : rien n'est déployé. Passage décrit au README (Déploiement Swarm, point 11) :
  mise à jour de la pile seule, aucune migration, aucune donnée touchée.
- Vérifié (`ssh home`, contrat Home Assistant avec l'intégration 0.7.2) : décision 12 seule,
  895 réussis, 28 ignorés, 5 échecs attendus (étape 6) ; avec la décision 13, 893 réussis (les
  deux tests du rôle applicatif retirés), mêmes ignorés et échecs attendus ; Ruff, mypy strict
  et contrats d'import propres ; intégration : 70 réussis, Ruff et mypy strict propres. Pile
  rendue par `docker stack config`. La commande de sauvegarde rendue a tourné dans
  `postgres:16.16-alpine3.24` (empreinte épinglée) contre une base jetable : archive écrite et relue,
  dump de plus de 14 jours supprimé ; base absente : « BACKUP FAILED », archive précédente
  gardée ; `restore_drill.sh` par `docker exec -i ... sh -s` : 6 tables identiques. Non
  vérifié : le passage sur la production (non déployé).

### Refonte E, entrées et limites (01/12/2026)

- Décision 10 (limites conversationnelles) : `MAX_ITEMS` (20 éléments par e-mail importé),
  les plafonds de listes (50 alias, 5 rappels de départ, 200 fenêtres hebdomadaires,
  100 fenêtres de catégorie), le maximum de 100 de `list_notifications` et `get_history`,
  la période de 62 jours de `get_schedule` (l'intégration Home Assistant ne découpe plus sa
  lecture du calendrier en tranches de 62 jours : `MAX_SCHEDULE_RANGE` et
  `async_fetch_schedule` retirés, branche `refonte-entrees` de `tempo-homeassistant`), les longueurs
  arbitraires de texte (message de 4 000 caractères, historique coupé à 8 000, question d'un
  brouillon 500, recherche de titre et d'adresse 200, extrémités d'un trajet 100, clé
  d'idempotence de l'API 150) sont supprimés. La note d'un travail déclaré (500) et la raison
  d'une exception (300) suivent `MAX_NOTES_CHARS` ; la clé d'idempotence de `log_work` et
  l'utilisateur et le fil de la conversation dérivent de leurs colonnes.
- Décision 9 (en partie) : une nouvelle demande ne rend plus obsolètes les demandes en
  attente du fil (message « La demande précédente en attente est abandonnée. » supprimé) ;
  seule la révision d'un aperçu remplace l'aperçu révisé. Lia reçoit chaque demande avec son
  identifiant et désigne celle que l'utilisateur accepte ou refuse.

- Décision 11 (limites de saisie) : `MAX_SERIES_OCCURRENCES` (400 occurrences par
  expansion, troncature silencieuse) est supprimée, la fenêtre suffit ; les préférences
  temporaires n'ont plus de durée maximale (90 jours) ; un lieu prévu, un accès temporaire,
  un événement d'une journée entière et la durée d'un événement ne sont plus bornés par
  `CALENDAR_FUTURE`, ni une plage d'exceptions de disponibilité par 31 jours ; les 24 h de
  `confirm_activity`, `report_activity` et `log_work` (et la correction de −100 000 min) sont
  retirées : la fenêtre de l'activité, la séance et le journal (jamais sous zéro) bornent déjà
  ces valeurs. L'heuristique de 6 h du plan du coach est retirée : toute durée explicite
  compte, une heure de la journée écrite seule dans le thème (« 18h ») serait donc lue comme
  une durée, et deux candidates rendent la durée ambiguë (à confirmer).

- Décision 14 (données entrantes) : iCal, une seule règle (flux vide alors que des cours sont
  actifs ⇒ `suspect`, rien retiré) ; `ICS_SUSPECT_MIN_REMOVALS` et `ICS_SUSPECT_REMOVAL_RATIO`
  supprimées ; les vraies annulations s'appliquent même en fin de semestre (revue I1).
  Coach : une durée en heures porte l'apostrophe du coach (`1h15'`) ; « Footing 18h » est une
  heure, pas une durée (durée à confirmer). Valeur hors limites (entier ou date) ⇒ erreur
  « valeur hors limites » de l'opération au lieu d'une erreur 500. GPS : une position datée de
  plus de 10 min dans le passé OU le futur n'est pas fraîche ; la tolérance « maintenant » passe
  de 15 à 10 min (fusion des deux constantes).
  E-mails du coach : expéditeur exact et verdict du serveur de réception, toujours exigé
  (option cachée `training_require_authentication` supprimée) ; retirés car redondants : le
  plafond de 200 messages (la recherche porte sur 14 jours d'un seul expéditeur), celui de
  3 pièces jointes et leur filtre de taille (l'analyseur du `.docx` contrôle et signale),
  la double coupe du corps (le message fait au plus 1 Mo) et les coupes de l'identifiant, de
  l'objet et du nom de fichier (la base coupe à la longueur de ses colonnes). GPS : fraîcheur
  (10 min) et précision (200 m) seulement ; `LOCATION_NOW_TOLERANCE` (15 min) fusionnée dans
  `MAX_POSITION_AGE` ; retirés : le refus d'une position datée du futur, la revérification
  du fuseau et de la précision négative (déjà refusés à l'entrée), le motif `device_tracker.`
  de l'entité poussée (seul le traceur configuré est lu) et la précision maximale de 100 km.

- Historique (décision de l'utilisateur) : la liste « à confirmer » du résumé ne garde que
  les séances dont la fenêtre a fini il y a moins de 7 jours (`TO_CONFIRM_PAST`, ou à
  venir) ; `list_activities` sans date commence maintenant, sans plafond de 100 lignes (la
  coupe des résultats d'outils couvre la conversation) ; les activités restent en base et se
  consultent avec une date de début. `planning/views.py` est touché pour ce seul filtre.

- Vérifié (`ssh home`, PostgreSQL réel, contrat Home Assistant avec la branche
  `refonte-entrees` de l'intégration) : Ruff, mypy strict, `lint-imports` (6 contrats) ;
  suite complète 912 réussis, 28 ignorés (MOTIS, IMAP, passerelle, redémarrage), 5 échecs
  attendus (étape 6) ; intégration : Ruff, mypy strict, 71 tests. Nouveaux tests : demandes
  cumulées et décidées une à une, listes et périodes sans plafond, durées et minutes au-delà
  de 24 h, série de plus de 400 occurrences, durée du coach au-delà de 6 h, règle unique
  des suppressions iCal, fraîcheur unique du GPS, historique et liste « à confirmer ». Non
  vérifié : `test_imap_live.py` (GreenMail absent ; adapté à l'authentification obligatoire)
  et le vrai Gemini sur plusieurs demandes en attente.

### Refonte U, étape R1 : règles de séance générales (03/12/2026)

- Décision de l'utilisateur (03/12, cible de la refonte U) : les quatre règles d'étude restent,
  « de manière simple et générale », écrites une fois par demande découpée (une tâche), jamais
  par une matière devinée dans les titres. Durée préférée = durée maximale (le réglage
  `preferred_block_minutes` disparaît ; une séance plus courte coûte `SHORT_BLOCK_COST`) ;
  pause après chaque séance (inchangée) ; pas deux séances de la même tâche à moins de
  `min_gap_same_subject_minutes` (clé gardée, sens « même tâche » ; deux tâches de même titre
  s'enchaînent sans coût) ; jamais plus de travail que le reste arrondi à la grille de 15 min
  (`Preferences.to_plan`, solveur et validateur). Un reste plus court qu'une séance minimale
  n'est pas placé et ne donne aucune alerte : ni minutes non planifiées, ni échéance non
  couverte (`study_effort`), ni alerte de rythme (`_study_demands` l'écarte des échéances
  lointaines).
- Supprimé : `normalise` et `same_subject` (devinette de matière), `_add_class_zones` (pas
  d'étude d'une matière juste après son cours), le dépassement jusqu'à une séance minimale et
  `OVERSHOOT_PER_MINUTE`, `Preferences.preferred_block_minutes`. Gardés : `ClassSlot` et
  `PlanningProblem.classes` (préférences d'entraînement, retirées à l'étape R5) et l'arrêt sur
  borne prouvée (`objective_lower_bound` : une séance courte par demande dont le volume n'est
  pas un multiple de la durée maximale).
- Comportement préservé : une échéance lointaine planifie au moins une séance minimale dans
  l'horizon (plancher de la part porté de 15 min à `min_block_minutes`) ; avant, une part de
  15 min devenait une séance de 30 min par le dépassement retiré.
- Décision de l'utilisateur (revue de R1, 03/12), distincte : silence sur tout manque plus
  court qu'une séance, y compris un manque de capacité avant une échéance (« on s'en fout de
  ces cas, ne la place pas ») : ni placé, ni signalé.
- Retouche de la revue (M1) : la part d'une échéance lointaine prend tout le reste quand
  celui-ci serait plus court qu'une séance (une tâche lointaine de 40 min est planifiée en
  entier, et non 30 min plus 10 min jamais placées) : le planificateur ne crée pas lui-même un
  reliquat perdu (`test_planning_service.py`).
- Migration 0020 : `preferred_block_minutes` quitte `study_preferences` ; la descente le
  rétablit égal à `max_block_minutes` quand celui-ci est enregistré (`test_migration_data.py`).
  Une demande conversationnelle encore en attente qui contient `preferred_block_minutes`
  échoue proprement au rejeu (« préférences d'étude inconnues ») : cas accepté.
- Hors périmètre (étape D2, modèle à une seule demande) : les séances d'une tâche située
  fractionnable restent découpées d'avance (`domain.ops.session_lengths` : 90 min, la dernière
  d'au moins 30), sans pause ni écart entre elles, et un reste court y garde sa séance.
- Vérifié (`ssh home`, PostgreSQL réel, contrat Home Assistant) : Ruff, mypy strict, suite
  complète 944 réussis, 28 ignorés (MOTIS, IMAP, passerelle, redémarrage ; 939 réussis sur
  860ef76). Nouveaux tests : deux séances de la même tâche séparées par une autre tâche de
  même titre, sans aucun coût ; dépassement limité à l'arrondi (100 min ⇒ 105) ; reste court
  ni placé ni signalé (solveur, validateur, service avec échéance lointaine et alerte de
  rythme) ; migration 0020 montée et descente. Retirés : alternance par matière et étude après
  le cours de la matière.
- Bilan : application +141/−115 lignes (migration de 38 lignes comprise), tests +138/−38.
  Mesures `metrics` (`R1-avant` 860ef76, `R1-apres` f9d849b) : SLOC 18 323 → 18 320 (un
  fichier de migration en plus), fonctions 758, CC max 61 et fonctions CC > 10 (118)
  inchangés, complexité cognitive totale 3 937 → 3 934 ; `_warm_study` passe de 52 à 60 (le
  démarrage glouton laisse la place d'une dernière séance au lieu de dépasser) ; contrats
  d'import 6/6.
- Banc (un passage, `R1`, comparé à `c2fix2`) : à 30 s, 51 calculs publiés sur 56 (51),
  aucun invalide, 5 sans solution (5), 48 tout placé (49), 9 optimaux prouvés (5), 8 terminés
  plus d'une seconde avant le budget (5), temps moyen 29,1 s (29,2), médian 30,5 s (30,5),
  maximal 31,3 s (31,3) ; à 20 s, 48 publiés (47), aucun invalide, 8 sans solution (9),
  44 tout placé (39), 0 activité non placée (6), 1 050 min d'étude non planifiées (540), temps
  moyen 19,9 s (20,1). Les écarts de placement portent sur les instances s5-k8 arrêtées par le
  budget, dont deux passages de référence (`c2fix2-s5k8-avant`) varient déjà de 0 à 360 min
  non planifiées par instance : un seul passage ne sépare pas l'effet de R1 du bruit.

### Refonte U, étape R2 : une seule échéance, aucune priorité, poids unique (03/12/2026)

- Décisions de l'utilisateur (1 et 2, refonte U) : une seule sorte d'échéance, jamais dépassée
  sans son accord ; plus d'échéance « stricte » (`study_task.target_kind`, `TargetKind`,
  `hard_deadline` du catalogue, des tâches lues par Home Assistant et de la lecture des
  e-mails, `hard_deadline_misses`, « (stricte) » des notifications, clé `strict` de
  `deadline_capacity`). Aucune priorité réglable (`priority` des tâches, des activités, des
  modèles de séries et des opérations). Un seul poids par minute non placée,
  `UNPLANNED_PER_MINUTE` (5 000), pour tout ce que Tempo place, avec ou sans échéance
  (`NO_DEADLINE_PER_MINUTE` et l'indicateur `FlexibleActivity.deadline` supprimés) ; la
  dominance du placement reste garantie : `_dominance` vaut `bound // UNPLANNED_PER_MINUTE + 1`
  (plus de PGCD des poids).
- Simulations d'alternatives supprimées (décision annoncée) : `propose_alternatives`,
  `_simulate`, `POSTPONE_STEPS_DAYS`, `MAX_ALTERNATIVE_TASKS`. Lia propose une nouvelle échéance
  et la simule (`update_task` puis `plan_now` `dry_run` : aperçu, appliqué sur accord) ; le
  diagnostic `deadline_capacity` reste. `study_capacity` reste aussi : il ne servait pas aux
  alternatives (temps libre du résumé, lu par Lia dans `explain_plan`, §6). Consigne de Lia,
  notification d'échéance non couverte (« simuler une nouvelle échéance ») et règle produit
  d'AGENTS.md mises à jour ; `tempo-schedule` et `domain-analyst` suivent la même règle.
- Décisions techniques prises sans instruction explicite :
  - tolérance de cours dans le modèle : une minute coûte toujours `TOLERANCE_PER_MINUTE`
    minutes du travail le moins valorisé (décision D1), désormais le poids unique : 30 000 par
    minute (7 500 avant, soit 0,75 minute de travail en priorité normale). Elle n'est achetée
    que pour placer au moins six fois ses minutes ; elle sort du modèle à l'étape R3.
    `test_engine` : la séance du cas « lieu prévu quitté avec la tolérance » passe de 60 à
    45 min pour ne plus dépendre de ce prix (le cas vérifie le départ depuis la résidence) ;
  - une séance de tâche dont l'échéance est passée avec du travail restant est signalée pour
    toute échéance (`PlanningInput.expired_tasks`, point `deadline_passed`, échéance
    manquée), comme une demande d'étude ; avant, seulement pour une échéance stricte ;
  - le parseur déterministe des e-mails ne reconnaît plus « strict » après la date d'une
    tâche (une telle ligne n'est plus lue comme tâche ; les tâches n'y sont jamais créées) ;
  - Home Assistant décrit une tâche « avec échéance » ou « sans échéance » (version 0.8.0
    inchangée) ; le contrat vérifie la date d'échéance au lieu de `hard_deadline`.
- Migration 0021 : colonnes `study_task.target_kind` (et son type), `study_task.priority`,
  `activity.priority` et leurs contrôles supprimés, clé `priority` retirée des modèles de
  séries et des surcharges d'occurrence ; la descente rétablit les colonnes à leurs valeurs par
  défaut (`soft`, 2), les valeurs d'avant sont perdues (demandé). Une demande conversationnelle
  encore en attente qui contient `priority` ou `hard_deadline` échoue proprement au rejeu
  (« arguments invalides »). Montée, lecture et descente vérifiées sur la base représentative
  (`test_migration_data.py` : la fixture contient deux échéances strictes et des modèles avec
  priorité).
- Tests : retirés ceux des règles supprimées (priorité qui départage, échéance stricte
  signalée, alternatives simulées, bornes de `priority`) ; adaptés : tâche sans échéance sans
  échéance artificielle (C24), un seul modèle pour toutes les catégories (C25), équilibre des
  coûts avec un seul poids, dominance avec et sans réseau (séance de 10 min), échéance passée
  d'une séance de tâche, migration 0021. `scripts/live_scenario.py` perd son contrôle des
  alternatives (14 contrôles).
- Vérifié (`ssh home`, PostgreSQL réel, contrat Home Assistant) : Ruff, mypy strict, suite
  complète 935 réussis, 28 ignorés (MOTIS, IMAP, passerelle, redémarrage) ; intégration :
  Ruff, mypy strict, 69 tests.
- Bilan : application +127/−322 lignes (migration de 50 lignes comprise), bancs et scénario
  +13/−29, tests +122/−225, documentation +49/−54 (avant l'entrée chiffrée). Mesures
  `metrics` (`R2-avant` 7fae95c, `R2-apres` 9971510) : SLOC 18 320 → 18 128, fonctions
  758 → 757, CC max 61 → 59 (`build_input`), fonctions CC > 10 118 → 116, complexité
  cognitive totale 3 934 → 3 888, arêtes entre paquets 67 → 66, contrats d'import 6/6.
- Banc (un passage, `R2`, comparé à `R1`) : à 30 s, 51 calculs publiés sur 56 (51), aucun
  invalide, 5 sans solution (5), 48 tout placé (48), aucune activité non placée (0), 375 min
  d'étude non planifiées (300), 1 271 min de tolérance (1 271), 4 optimaux prouvés (9),
  4 terminés plus d'une seconde avant le budget (8), temps moyen 29,3 s (29,1), médian 30,5 s
  (30,5), maximal 31,3 s (31,3) ; à 20 s, 48 publiés (48), aucun invalide, 8 sans solution (8),
  44 tout placé (44), 465 min non planifiées (1 050), 1 203 min de tolérance (1 258),
  2 optimaux (3), temps moyen 20,0 s (19,9), médian 20,5 s (20,5), maximal 21,0 s (21,3). Les
  écarts de minutes portent sur des instances arrêtées par le budget (s5-k8, s7-k5, s8-k6,
  s9-k8), dans les deux sens. Les optimaux prouvés varient d'un passage à l'autre (8, 12 et 6
  au total pour `c2fix2`, `R1` et `R2`) ; un banc A/B des instances concernées (onze instances
  à 30 s, deux passages chacune, `R2-ab-R1` et `R2-ab-R2`) donne 7 et 5 optimaux, temps moyen
  27,0 s et 27,3 s, médian et maximal égaux (30,2 s et 30,3 s), placement et tolérance
  identiques (380 min). Le statut d'une instance change d'un passage à l'autre pour trois
  instances avec R1 (`acces` et `tolerance` s0-k3, `perturbation` s1-k4) et une seule avec
  R2 (`perturbation` s6-k3). Les optimaux prouvés baissent dans les trois comparaisons (9 → 4
  à 30 s, 3 → 2 à 20 s, 7 → 5 en A/B) et le temps moyen augmente de 0,2 à 0,3 s : écart faible
  et non concluant. Les instances ne sont pas identiques non plus : la tâche « Histoire » du
  banc, sans échéance, passe du poids 1 250 à 5 000. Au banc de R3 (même budget), les
  optimaux remontent (4 à 30 s, 4 à 20 s contre 4 et 2 pour R2) et le temps moyen varie de
  +0,2 s à 30 s et de −0,2 s à 20 s : la tendance ne se prolonge pas.
- Retouches de la revue (03/12) : l'agent `scheduler` et la description du skill
  `tempo-schedule` reprennent la règle d'AGENTS.md (une échéance n'est dépassée qu'avec
  l'accord de l'utilisateur ; plus de « cibles souples » ni d'alternance des matières) ;
  `test_migration_data.py` partage un seul utilitaire pour retirer une clé des modèles de
  séries et des surcharges (`without_series_key`) ; la recette sur la pile complète est datée.
  La conséquence du poids unique relevée par la revue (une tâche sans échéance pouvait prendre
  le seul créneau d'une tâche datée, selon l'ordre des données, et C24 avait perdu sa
  garantie) est réglée par la décision de l'utilisateur du 03/12 (entrée « à créneau égal »
  ci-dessous) ; le cas « lieu prévu quitté avec la tolérance » est revu à l'étape R3.

### Refonte U, étape R3 : tolérance hors du modèle, « retard toléré » (03/12/2026)

- Décision 7 de l'utilisateur et compléments du 03/12 : champ `activity.late_allowed`
  (« retard toléré »), oui par défaut, non par défaut pour une compétition (valeur par défaut
  du modèle de données, selon le genre, comme `scheduling`) ; donné ou changé par
  `create_event` et `update_event` (une occurrence, ou une série : clé `late_allowed` des
  modèles), montré par `list_activities` et `get_schedule`. Cours iCal (dans `fixed_event`
  jusqu'à l'étape D3) : dérivé comme l'examen l'était, mécanisme inchangé (mots-clés ⇒ non ;
  doute ⇒ question existante, non en attendant ; réponse `set_exam` ⇒ sa valeur ; présence
  partielle déclarée ⇒ non). Le planificateur ne lit qu'un critère, `Commitment.late_allowed`
  (le critère `CommitmentKind.CLASS` et `Commitment.exact_times` disparaissent ; le genre
  reste pour les libellés).
- Règles : aucun retard sur un engagement dont le retard n'est pas toléré ; tolérance de
  10 min (`class_tolerance_minutes`), retard à l'arrivée et départ anticipé, seulement pour un
  engagement à heure fixe, verrouillé ou en cours dont le retard est toléré, seulement si elle
  donne un meilleur trajet (règle 6:1 de `travel.class_trip`), et seulement au choix du trajet
  publié. Le modèle vise toujours le début moins la marge.
- Supprimé du modèle : la double chaîne (à l'heure et tolérée : `_Circuit.official`,
  `on_time`, `chain(tolerance=...)`), `_Node.attended` et `tolerant`, les voies multiples par
  arc (`_into`, `_out_of`, `_early`, `_options`, les choix de `_ways`, remplacé par `_arc`),
  `Passage.early` et `late`, `_tolerance` du solveur et le prix de la tolérance dans le modèle
  (30 000 par minute depuis R2). `TravelNetwork.fixed`, `arrive` et `leave` rendent une seule
  voie (`Passage`, None si impossible). `LocatedEvent` perd `official_start` et
  `official_end` (ses heures sont toujours officielles) et porte `tolerance`.
- Publication (`_Legs._publish`) : sur un arc vers ou depuis un engagement à retard toléré, le
  trajet réservé par le modèle peut être échangé, par la règle 6:1, contre un trajet qui part
  au plus tôt au départ du modèle (aller ; dès le début de la tolérance de l'événement quitté
  quand le modèle part à sa fin) ou arrive au plus tard à son arrivée (retour), sans croiser
  l'étude ni les activités placées. Nouveau : un arc fixe impossible à l'heure mais faisable
  avec la tolérance est publié avec le trajet toléré (avant, seuls les blocs routés étaient
  traités).
- Validateur : `Stop.tolerance` vaut la tolérance si le retard est toléré, 0 sinon. Règle
  réécrite : un trajet ne recouvre jamais la partie suivie d'un engagement (entre la tolérance
  après son début et avant sa fin), comme `validate_schedule`, dont les engagements occupent
  déjà cette partie. L'ancienne formule n'acceptait un départ anticipé que si le trajet
  finissait après la fin officielle : elle refusait un trajet court parti dans la tolérance et
  arrivé avant cette fin, ce que la règle 6:1 peut publier.
- `engine._late` réévalué (sonde `tolby.py` de la revue de C2) : la formule
  `max(fin, fin officielle + durée)` reste utile. Dans le modèle, le retour part toujours à la
  fin officielle ou après (le maximum vaut la fin) ; à la publication, un retour échangé qui
  part plus tôt avec la tolérance doit décider de la même base que le modèle
  (`test_a_way_back_left_early_goes_where_the_model_sent_it`, ajouté par la revue de R3 :
  `test_the_way_back_after_a_class_is_judged_from_its_official_end` ne dépend pas de la
  formule). Seule sa docstring change.
- Effets observables :
  - défaut antérieur corrigé à la source (sonde `tolby.py` : cours de 16 h à 18 h, lieu prévu
    chez l'ami dès 18:10, 20 min de trajet) : à fe16ce6, tolérance 30 min, plan invalide
    (« journey Campus -> Ami overlaps Analyse » : le modèle partait de la fin suivie, 17:30) et
    tolérance 15 min, départ à 17:45 ; après R3, plan complet et départ à 17:50 dans les deux
    cas (la règle 6:1 consomme le moins de tolérance possible). Les trois autres cas de la sonde
    sont inchangés (dont l'activité de 45 min entre 18:00 et 19:00, déjà non placée) ;
  - une activité ou une séance d'étude qui ne tient qu'en arrivant en retard à un cours ou en le
    quittant tôt n'est plus placée : le modèle ne libère plus de temps avec la tolérance
    (conséquence de la cible approuvée) ;
  - un rendez-vous fixe, une activité verrouillée ou en cours (dont un entraînement à la
    résidence) tolère désormais le retard par défaut ; avant, seuls les cours ;
  - le trajet publié d'un cours seul garde la règle 6:1 (le 9:28, 8 min en retard, plutôt que
    2 h 25 d'attente).
- Retouche de la revue de R2 traitée ici (point 4) :
  `test_a_planned_location_is_left_after_its_end_only_when_the_user_is_there`, troisième cas
  (lieu prévu jusqu'à 17:50, séance de 45 min) : il n'utilisait plus la tolérance ; il passe à
  tolérance 0 et couvre l'activité avant le dîner, partie de la résidence. Le deuxième cas garde
  la tolérance de 10 min : la chaîne est jugée à la fin officielle.
- Migration 0022 : colonne `activity.late_allowed` (défaut serveur vrai, faux pour
  `kind = 'race'`) ; un modèle de série sans la clé donne à ses occurrences la valeur par
  défaut de leur genre. Descente : la colonne disparaît, et la clé quitte les modèles de
  séries et les surcharges d'occurrence (l'ancien code refuse une clé inconnue). Montée,
  lecture et descente vérifiées sur la base représentative (`test_migration_data.py`, deux
  compétitions dans la fixture), plus la clé retirée à la descente.
- Tests : retirés ceux de la tolérance dans le modèle (`test_scheduler_travel.py` : tolérance
  utilisée seulement pour placer, dominance par la plus petite différence de placement, aucune
  préférence n'achète de tolérance ; `test_planner.py` : trajet réservé avec la tolérance pour
  placer deux activités) ; adaptés : la séance du matin non placée et le trajet publié 9:28,
  l'activité jamais placée en arrivant en retard, le cas « fragile » (train de 9:15, à
  l'heure) ; nouveaux : arc fixe faisable seulement avec la tolérance (les deux engagements à
  retard toléré : départ à la fin et 5 min de retard ; seul le cours : départ 5 min plus tôt ;
  aucun : correspondance impossible), lieu prévu atteint seulement avec la tolérance (15 et
  30 min, plan complet), trajet court dans la tolérance accepté par le validateur, retard
  toléré des cours (examen, doute, réponse dans les deux sens, présence partielle), des
  activités (compétition, rendez-vous, valeur donnée, `update_event` d'une occurrence et d'une
  série, vue et planificateur), migration 0022. Docstrings de P5 et de la tolérance corrigées ;
  le test du plantage vérifie aussi le statut du plan (invalide, défaut ouvert). Deux
  caractérisations suivent le modèle à l'heure : le temps bloqué d'un trajet impossible ou
  inconnu finit au début officiel du cours (10:00, au lieu du début suivi 10:10), et la
  panne bloque de 06:50 à 10:00 (07:00 à 10:10 avant).
- Banc : le champ `tolerance_minutes` compte désormais les minutes des trajets publiés qui
  recouvrent un engagement (la tolérance consommée à la publication).
- Décisions techniques prises sans instruction explicite :
  - `TOLERANCE_PER_MINUTE` est gardée dans `const.py` : elle porte la règle 6:1 de
    `class_trip` que la consigne garde ; elle sort seulement du modèle ;
  - la valeur par défaut du retard toléré vit dans le modèle de données (`ActivityRow`, selon
    le genre) ; le catalogue ne l'écrit que si l'utilisateur la donne ;
  - `Commitment.late_allowed` vaut faux par défaut (côté sûr) ;
  - règle du validateur réécrite (ci-dessus) ;
  - l'entraînement à la résidence passe par la même `_presence` que les autres engagements.
- Vérifié (`ssh home`, PostgreSQL réel, contrat Home Assistant) : Ruff, mypy strict, suite
  complète 935 réussis, 28 ignorés (MOTIS, IMAP, passerelle, redémarrage) ; sondes `tolby.py`
  et `stayend.py` rejouées à fe16ce6, cc8a123 et R3.
- Bilan : application +314/−405 lignes (migration de 37 lignes comprise ; planificateur
  +135/−224, solveur +29/−80, modèle +20/−33), tests +272/−196, banc +15/−5. Mesures
  `metrics` (`R3-avant` fe16ce6, `R3-apres` f6dff3e, arbres propres) : SLOC 18 130 → 18 020,
  fonctions 757 → 754, complexité cognitive totale 3 891 → 3 826, CC max 59 → 60
  (`build_input`, le retard toléré des cours), fonctions CC > 20 38 → 39 (`_Legs._publish`
  15 → 21 : il porte seul la tolérance ; `_Legs.__call__` 23 → 20, `validate_journeys`
  30 → 25, `_gap_ways` 6 → 3 ; `_into`, `_out_of`, `_early`, `passage`, `_options`,
  `_ways` et `_tolerance` retirés) ; contrats d'import 6/6.
- Banc (un passage, `R3`, comparé à `R2`) : à 30 s, 50 calculs publiés sur 56 (51), aucun
  invalide, 6 sans solution (5), 48 tout placé (48), une activité non placée (0), 150 min
  d'étude non planifiées (375), 4 optimaux prouvés (4), 4 terminés plus d'une seconde avant
  le budget (4), temps moyen 29,5 s (29,3), médian 30,5 s (30,5), maximal 38,5 s (31,3) ; à
  20 s, 48 publiés (48), aucun invalide, 8 sans solution (8), 45 tout placé (44), une activité
  non placée (0), 420 min non planifiées (465), 4 optimaux (2), temps moyen 19,8 s (20,0),
  médian 20,5 s (20,5), maximal 21,1 s (21,0). Tolérance consommée à la publication :
  1 081 et 1 035 min (nouvelle mesure, sans rapport avec les minutes du modèle de R2). Ce
  passage a tourné en même temps que le harnais d'un autre agent (étude de l'étape D, quatre
  cœurs, jusqu'à 10:45 environ) : les tables de trajets de `fenetres-larges` ont doublé
  (s3-k6 7,8 → 18,3 s, s2-k5 5,4 → 11,2 s) alors que leur code n'a pas changé et qu'elles
  sont moins lues, laissant à CP-SAT 0 s (s3-k6 : 38,5 s au total, la construction du
  modèle n'étant pas bornée) ou 9,7 s (s2-k5 : sans solution au lieu de 180 min non
  planifiées). Banc A/B propre ensuite (fe16ce6 contre R3, deux passages, `R3-ab-*`) :
  à 30 s sur `fenetres-larges`, `tolerance`, `perturbation` (graines 2, 3, 9) et `lieux`
  s5-k8, mêmes statuts (4 sans solution de part et d'autre), temps égaux instance par
  instance (maximal 31,1 s et 31,2 s ; tables 3,9 s et 4,0 s en moyenne), seule différence
  `perturbation` s2-k5, prouvé optimal à 22,6 s dans un passage de fe16ce6 et pas dans l'autre ;
  330 min non planifiées contre 405, aucune activité non placée des deux côtés : l'activité de
  `lieux` s5-k8 laissée au banc complet est placée deux fois sur deux. À 20 s, `perturbation`
  s9-k8 laisse une activité dans un passage sur deux avec fe16ce6 et 525 min dans un passage
  sur deux avec R3 : variation d'un calcul arrêté par le budget, pas un effet de R3.

### Refonte U : à créneau égal, le travail avec échéance passe avant (03/12/2026)

- Revue de R2 : avec un seul poids, une tâche sans échéance pouvait prendre le seul créneau
  d'une tâche qui en a une, le choix dépendant de l'ordre des données (sonde
  `nodeadline_probe.py` : deux tâches de 90 min, un créneau de 9:00 à 10:30). La garantie de
  l'ancien test C24 (« real deadlines are never compromised ») avait disparu avec R2.
- Décision de l'utilisateur (03/12) : « À créneau égal, le travail avec échéance passe avant le
  travail sans échéance. Un simple départage automatique, un poids à peine plus élevé pour le
  travail non placé avec échéance, sans réintroduire de priorité réglable. »
- Code : `UNPLANNED_DUE_PER_MINUTE` (5 001, `const.py`) pour une minute non placée d'une
  demande d'étude avec échéance ou d'une séance de tâche datée (`FlexibleActivity.due`, tiré
  de `ActivityRequest.deadline`) ; aucun réglage, aucun champ du catalogue. `_place` reçoit
  le genre et le plus de minutes qu'il peut laisser ; `_dominance` ne suppose plus que toutes
  les pénalités de placement sont des multiples de 5 000 : la différence minimale entre deux
  plans qui laissent des totaux différents vaut 5 000 fois le pas de placement (PGCD de la
  grille et des durées des activités) moins les minutes avec échéance du calcul (bornées par
  l'horizon). `bound` (préférences et stabilité) est inchangé : le départage fait partie du
  placement, multiplié avec lui.
- Garantie : tant que cette différence reste positive (minutes avec échéance sous 5 000 fois
  le pas, soit 25 000 min avec des durées multiples de 5 min, plus que les 20 160 min d'un
  horizon de 14 jours), le départage ne fait jamais laisser une minute de plus non placée ;
  au-delà, un pas de placement pourrait être échangé contre plus de travail avec échéance.
- Tests, chacun dans les deux ordres des données :
  `test_work_with_a_deadline_takes_the_only_slot_first` (C24 retrouve sa garantie), la même règle pour deux séances de tâche et dans le
  planificateur avec trajets (poids de placement multiplié). Sans le correctif, le choix est
  arbitraire : la tâche sans échéance prend le créneau quand la tâche datée vient en premier
  (cinq essais sur cinq dans la copie de travail, trois sur cinq dans celle du banc), et les
  trois tests échouent.
- Banc (un passage, `R3b` = R3 et ce départage, comparé à `R3`) : à 30 s, 51 calculs publiés
  sur 56 (50), aucun invalide, 5 sans solution (6), 120 min d'étude non planifiées (150),
  3 activités non placées (1), 10 optimaux prouvés (4), temps moyen 28,9 s (29,5), maximal
  31,2 s (38,5) ; à 20 s, 48 publiés (48), aucun invalide, 8 sans solution (8), aucune
  activité non placée (1), 60 min non planifiées (420), 4 optimaux (4), temps moyen 20,0 s
  (19,8), maximal 21,0 s (21,1). Les trois activités laissées le sont toutes dans
  `fenetres-larges` s2-k5 (le plus grand modèle, arrêté par le budget ; 0 min d'étude laissée
  contre 180 pour R2) ; un banc A/B de cette instance et de s7-k5 (deux passages, `R3b-ab-*`)
  les place toutes avec le départage (180 et 180 min, puis 150 et 90 min laissées) et en laisse
  une dans un passage sans lui (150 et 180, puis 150 et 150 min) : variation d'un calcul
  arrêté par le budget. Le harnais de l'étude D tournait aussi pendant le passage complet.

### Refonte U, étape R4 : panne MOTIS = ancien planning gardé (03/12/2026)

- Décision 8 (approuvée) : MOTIS indisponible (sonde `check` au début du calcul, ou première
  recherche en échec, publication comprise) ⇒ aucun nouveau plan. `planner.plan` laisse passer
  `RoutingUnavailableError` ; `replan` ne calcule ni ne publie rien (aucune version
  enregistrée). Le worker (`replan_job`) émet la notification `routing_outage` existante, au
  texte adapté (« ancien planning gardé jusqu'au retour du calcul d'itinéraire », une par
  jour), enregistre l'erreur du job et laisse la demande non acquittée : nouvel essai après
  `REPLAN_RETRY_AFTER` (15 min), mécanisme existant ; le plan publié ensuite clôt la
  notification (`_publish_issues`). En conversation, `plan_now` (simulation comprise) répond
  « routage indisponible (…) : ancien planning gardé… » ; `search_journey` répondait déjà
  `error` (inchangé). Les profils de trajet ne remplacent plus jamais MOTIS en panne.
- Supprimé : les statuts de trajet `stale`, `unconfirmed` et `unknown` (`TravelStatus` =
  `routed` | `impossible`, propriété `feasible` retirée) ; le temps bloqué par prudence pour un
  trajet indéterminé (le lieu inconnu garde le sien, `Outings.uncertain`) ; dans le
  planificateur, `Tables.failure`, `down`, `unavailable` et `stored`, `_Day.stored`,
  `_Network.undetermined` et le paramètre `activity` qui ne servait qu'à lui ; les points
  `routing_unavailable` (par trajet) et `travel_clash` ; la notification groupée de
  `_publish_issues` ; `unconfirmed_journeys` et `journeys_to_refresh` du résumé (et de
  `get_summary`, `plan_now`) ; la raison « journeys to confirm » du worker ; le paramètre
  `stale` de `journey_payload` et `leg_payload` ; les textes « Itinéraire précédent conservé,
  non revalidé » et « Trajet non calculé » (backend et `calendar.py` de l'intégration HA) ;
  l'attribut `unconfirmed_journeys` du capteur d'état du plan (HA) ; la famille `panne` du
  banc de rejeu et son routage en panne ; l'aide de test `cache_profiles`. Un plan reste
  `partial` quand un trajet est impossible (même règle, sans le compteur).
- Migration 0023 : trajets publiés `stale` et `unconfirmed` → `routed` (ils portent leur
  itinéraire), `unknown` → `impossible`. Écart avec la consigne, qui disait `routed` pour
  tous : un trajet `unknown` n'a pas d'itinéraire, un `routed` sans itinéraire serait compté
  comme lieu atteint (`last_planned_place`) et décrit « aucun trajet possible ». Le plan publié
  suivant réécrit tous les trajets. Aucune contrainte n'énumérait les statuts de trajet
  (`ck_plan_item_state` vérifie seulement qu'un placement n'en a pas) : aucune n'est ajoutée.
  Descente : rien à faire, l'ancien code lit `routed` et `impossible` ; les anciens statuts ne
  reviennent pas (listé dans `test_migration_data.py`).
- Tests : `test_worker.py::test_a_motis_outage_keeps_the_published_plan_and_tries_again`
  (plan et version inchangés, notification, demande gardée, attente puis nouvel essai,
  notification close) ; `test_planner.py::test_an_outage_stops_the_calculation` (sonde en
  échec, profils présents, sans recherche ; recherche en échec) ; migration (le trajet `stale`
  de la fixture lu `routed`, test 0023 pour `unconfirmed` et `unknown`). Retirés : douze tests
  du calcul en panne (planificateur, trajets, caractérisations, C6). Suite backend : 929
  réussis, 28 ignorés (941 avant) ; intégration HA : 69.
- Pas de banc (étape sans effet sur le modèle, décision du 03/12). Sonde ciblée aux points
  d'entrée (`probe_outage.py`, base jetable) : plan de 7 lignes (3 trajets, 3 séances d'étude,
  1 placement) ; panne par la sonde (sans puis avec 18 profils construits), puis par la
  première recherche, au worker et par `plan_now` (et sa simulation) : `plan_item` et
  `schedule_version` identiques, demande gardée, une notification, nouvel essai refusé avant
  15 min ; MOTIS revenu, nouveau plan publié et notification close.
- Conséquence acceptée : pendant une panne, aucun premier plan ni aucune modification n'est
  publiée (le plan publié reste tel quel, même si les entrées ont changé) ; le contrôle de
  départ et la construction des profils sont inchangés.
- Bilan : application +159/−240 (migration 0023 comprise), tests +156/−294, banc +7/−26.
  Mesures `metrics` (`R4-avant` 4cd79c3 ; `R4-apres` sur l'arbre de a85e952, même code
  applicatif, mesuré sur un commit intermédiaire réécrit ensuite ; arbres propres) : SLOC
  18 030 → 17 933, fonctions 754 → 752, CC moyenne 5,79 → 5,76, fonctions au-delà de 20 :
  39 → 38, complexité cognitive totale 3 828 → 3 798 ; contrats d'import inchangés (6 tenus).
  Après les retouches de R3 (9e6b1a5), mesurées par le relecteur par rapport à `R4-avant` :
  SLOC 18 030 → 17 933, fonctions 754 → 751, complexité cognitive 3 828 → 3 804, 6 contrats
  tenus.

### Refonte U, étape R3 : retouches de la revue (03/12/2026)

- Catalogue lu par Gemini : `class_tolerance_minutes`, `update_settings` et « retard toléré »
  décrivent la tolérance des engagements à heure fixe, verrouillés ou commencés dont le retard
  est toléré (cours hors examen, rendez-vous, activités verrouillées), plus « des cours ». La
  consigne de Lia n'en parlait pas.
- Publication d'un trajet toléré (`_Legs.__call__`, `_publish`) : la recherche part de l'arrivée
  à l'heure moins le trajet maximal, jamais de l'arrivée tolérée ; avec un trajet de 172 à
  175 min (au plus 180), le départ réservé par le modèle (06:55) restait hors de la recherche
  et la publication prenait celui de 07:00, en retard de 5 min
  (`test_a_long_journey_keeps_the_departure_the_model_reserved`). L'appelant construit la
  recherche (`travel.class_trip`) et passe à `_publish` deux bornes, partir au plus tôt et
  arriver au plus tard, et la fin d'un bloc pour un trajet : un seul filtre dans les deux sens
  (plus de dictionnaire `query`, de `left`, `lower` ni de branche sur `returning`). La sortie
  anticipée (bornes vides) ne vaut que pour un arc impossible à l'heure.
- `engine._late` : sa formule est désormais couverte
  (`test_a_way_back_left_early_goes_where_the_model_sent_it` : lieu prévu chez l'ami jusqu'à
  18:25, trains à 17:52 et 19:00, tolérance de 10 min ; sans la formule, le plan publie
  campus → ami puis ami → maison à 19:00 au lieu de campus → maison à 17:52, comme le modèle).
- `Commitment.late_allowed` n'a plus de valeur par défaut : chaque constructeur la donne, tests
  compris (rendez-vous et cours : oui ; examens et compétitions : non), comme en production.
- §7 : la tolérance vaut aussi pour les éléments commencés (déjà le cas dans le code).
- Hors périmètre (étape G) : la sonde `stayin.py` de la revue donne un plan invalide, déjà
  présent avant R3 (lieu prévu chez l'ami jusqu'au lendemain 7:00, un seul train le matin : le
  retour du lieu prévu et le trajet vers le cours prennent tous deux le train de 9:00).

### Refonte U, étape R5 : règles hors de la liste fermée retirées (03/12/2026)

- Préférences sportives automatiques supprimées (liste fermée de la refonte U) : jour sans
  cours (`CLASS_DAY_COST`), entre deux cours (`BETWEEN_CLASSES_COST`), moment de la journée
  (`TIME_OF_DAY_COST`, `TIMES_OF_DAY`), avec `TrainingPreferences`,
  `TRAINING_PREFERENCE_KEYS`, `ClassSlot`, `PlanningProblem.training`, `classes` et
  `training_at`, `PlanningInput.training_preferences`, le réglage `training_preferences`
  (`update_settings`, `get_rules`, consigne de Lia) et les préférences temporaires
  d'entraînement (`TemporaryPreference` ne porte plus que des heures d'activité). Le noir reste
  évité pour un entraînement extérieur, désormais sans réglage (l'option `daylight` disparaît
  avec le réglage) ; le jour conseillé du coach, l'heure préférée et les heures d'activité
  restent tels quels (étape D1).
- Question « base ou obligation » supprimée (`engine._presence_questions`, ses deux questions :
  lieu prévu court qui chevauche un engagement ailleurs, présence que les trajets ne peuvent pas
  honorer) : un lieu prévu est une base ; une obligation se déclare par une activité à heure
  fixe. Un trajet impossible reste signalé comme avant (plan partiel).
- Entraînement « à la résidence » : il a lieu à la base en vigueur, lieu prévu compris ; plus
  d'interdiction pendant un séjour hors des résidences (`Outings.away` devient
  `Outings.unknown_base`, sans les séjours). Il reste exclu quand la base est inconnue (période
  incertaine, jour de changement sans heure connue : règle « lieu inconnu » gardée), et le
  validateur le vérifie (`validate_schedule(unknown_base=...)`).
- Seconde résolution supprimée (`planner._faulty`, `_excluded`, la boucle de réparation,
  paramètres `removed` et `route` de `engine._conclude`) : un plan refusé par le validateur est
  `invalid` et le plan publié reste (notification `plan_rejected`, mécanisme existant). Une
  seule résolution par calcul. Les simulations d'alternatives n'existaient déjà plus dans le
  code (seul `deadline_capacity` reste ; Lia simule par `plan_now` `dry_run`).
- Migration 0024 : le réglage `training_preferences` est supprimé, ainsi que les préférences
  temporaires dont la clé est `training_preferences` ; les préférences temporaires de transport
  et d'heures d'activité restent, dans leur ordre. Descente : rien ne revient (demandé).
- Tests : retirés ceux des préférences retirées (solveur : jours sans cours, soir, ordre des
  périodes, entre deux cours ; moteur : entre deux cours ; seconde résolution et violation d'un
  trajet nommant l'activité) ; adaptés : l'entraînement pendant un lieu prévu chez l'ami y est
  placé sans trajet, le lieu prévu qui chevauche un cours est une base sans question, une
  violation rend le plan `invalid` en une résolution, l'activité non placée à la résidence est
  celle d'un jour de changement sans heure, le noir est évité sans réglage au point d'entrée du
  service ; migration (contrôle 0024 et test dédié). Suite backend : 926 réussis, 28 ignorés
  (931 avant) ; intégration HA non touchée (son test de contrat passe dans la suite backend).
- Banc réduit (30 s, graines 0-2, 27 calculs) contre les mêmes instances de R3 et R3b : 0
  invalide, 0 sans solution (R3 : 1), toutes les activités placées (R3 : 1 non placée, R3b : 3).
  Temps moyen du planificateur 21,0 s contre 28,7 s : 10 instances prouvent l'optimum en 4 à
  12 s au lieu d'atteindre la limite (moins de coûts à départager). Écarts : `fenetres-larges`
  s2-k5, instance difficile qui atteint la limite dans les trois passages, laisse 180 min d'étude
  non planifiées mais place toutes les activités (R3 : aucun plan ; R3b : 3 activités non
  placées) ; `perturbation` s0-k3 a pris 13,6 s contre 8,9 s, pendant quelques secondes de
  contrôles locaux simultanés ; relancée seule : 3,2 s (optimum prouvé).
- Bilan : application +129/−310 (migration 0024 comprise), tests +93/−153. Mesures `metrics`
  (`R5-avant` 9e6b1a5 ; `R5-apres` sur le code applicatif de ce commit, mesuré avant l'ajout de
  ces chiffres) : SLOC 17 933 → 17 769, fonctions 751 → 748, CC moyenne 5,76 → 5,71, CC
  maximale 60 → 57 (`build_input`), fonctions au-delà de 20 : 39 → 37, complexité cognitive
  totale 3 804 → 3 745 ; contrats d'import inchangés (6 tenus).

### Refonte U, étape R4 : retouches de la revue (03/12/2026)

- Décision de l'agent principal : une erreur propre à UNE requête n'est pas une panne. Une
  seule classification, dans `MotisClient.plan` : connexion, délai et HTTP 5xx restent une
  panne (`RoutingUnavailableError`, ancien planning gardé), comme la sonde en échec ; HTTP 4xx
  (dont 400 « hors de la fenêtre horaire chargée » et 404 « arrêt introuvable ») et réponse
  mal formée (corps illisible, curseur natif invalide, étape annulée dans un plan temps réel)
  donnent une page vide avec sa cause (`PlanPage.refused`), portée par `Answer.refused`
  (profils de trajet compris, clé `refused` du JSON, absente des anciens profils) et
  `TripResult.refused`. Le trajet est alors impossible par le chemin existant : la cause est
  ajoutée au texte de `impossible_connection` ou `no_return` (`Tables.issue`, identité du point
  inchangée), le plan est publié, jamais invalide. `search_journey` répond `no_candidate` avec
  la cause, l'avis de départ la donne comme raison. Avant, une seule de ces erreurs, sur
  n'importe quel trajet de l'horizon, figeait tout le planning alors que la sonde répondait.
- La notification de panne du worker donne sa cause (« … indisponible (cause) : ancien
  planning gardé… »), comme `plan_now`.
- m1 : `replan_job` calcule dans un point de sauvegarde annulé si le calcul s'arrête (panne,
  planification non configurée), comme `plan_now` : une séance passée pendant une panne n'est
  plus marquée `missed` avec un message « son temps est replanifié » faux, ni perdue du
  compteur ; le plan suivant la trouve, la notifie et la compte.
- m2 : `travel.class_trip` reçoit les deux bornes et rend None quand elles sont vides (plus de
  paramètre `occupied_window`, déduit des bornes) : `_Legs.__call__` l'appelle une fois dans
  chaque sens sans condition (complexité cognitive 53 → 47) ; fenêtre passée à `_publish`,
  filtre `avoid` et alternatives inchangés. La sonde (`planner._probe`) est intégrée à `plan`.
- m3 : mesures de R4 précisées (arbre de a85e952) et mesures après les retouches de R3.
- Tests : planificateur avec le vrai client MOTIS sur un transport simulé (HTTP 400 : trajet
  impossible avec sa cause, plan `partial` publié ; HTTP 503 : panne) ; client MOTIS (4xx,
  réponse mal formée, curseur invalide, étape annulée : page refusée avec sa cause ; 5xx et
  délai : panne) ; worker (séance passée pendant une panne gardée `planned` sans notification,
  puis `missed`, notifiée une fois et comptée par le plan suivant ; cause dans la notification).
  Suite backend : 929 réussis, 28 ignorés (926 après R5).

### Refonte U, étape R5 : retouches de la revue (03/12/2026)

Décisions de l'agent principal sur les réserves de la revue de R5 (aucun défaut majeur) :
- M1 : une étape annulée dans une réponse temps réel écarte seulement les itinéraires qui la
  contiennent (`motis._page`) ; les autres trajets de la page restent (avant : toute la page
  était refusée).
- M2 : une requête refusée pendant le contrôle de départ donne `unknown_routing`
  (« itinéraire indisponible ») avec sa cause, comme une panne : le rappel du départ prévu
  reste et aucun recalcul n'est demandé pour ce seul motif (avant : `impossible`, qui coupait
  le rappel et pouvait demander un recalcul).
- M3 : `Tables.issue` ne cite que le refus survenu les jours des tables lues pour ce trajet
  (fenêtre de départ de l'aller, ou du retour), jamais celui d'un autre jour de la paire.
- M4 : une recherche refusée n'est plus enregistrée dans les profils (`travel_profile_job`) :
  un 4xx passager (429, 408 d'un mandataire) ne rend plus une paire impossible jusqu'à
  l'horaire suivant ; le calcul cherche ce jour directement (trajet impossible avec sa cause
  si le refus persiste) et le tour suivant construit le profil.
- M5 : une seule classification pour tous les appels MOTIS, dans `MotisClient._call`
  (`RoutingRefusedError` pour un 4xx ou une réponse illisible, `RoutingUnavailableError` pour
  connexion, délai, 5xx). Un 4xx du géocodage n'est plus annoncé « routage indisponible » :
  `find_address` répond `refused` avec la cause ; un rafraîchissement refusé laisse le trajet
  `unavailable` comme une panne ; la sonde de santé et les jauges de l'horaire refusées
  restent une panne.
- M6 : tests au point d'entrée `plan()` pour un 404 sur un arrêt MOTIS, une réponse mal formée
  (trajet impossible avec sa cause, plan publié) et une connexion refusée (panne) ; test du
  contrôle de départ refusé (unitaire et worker : rappel gardé, aucun recalcul), des profils
  (page refusée non enregistrée, construite au tour suivant), du géocodage et du
  rafraîchissement refusés, du refus limité aux jours lus. Coquille du §7 corrigée.

### Refonte U, étape D1 : conditions d'horaire (03/12/2026)

- Un seul mécanisme, la condition (table `slot`, §5), remplace les fenêtres d'étude
  (`availability_window`), les fenêtres de catégorie (`category_window`), les exceptions datées
  (`availability_exception`), le réglage `activity_hours` et ses valeurs temporaires
  (`TemporaryPreference`, `hours_on`, `OUTSIDE_HOURS_COST`), le noir calculé par le
  planificateur (`engine._daylight`, `PlanningProblem.sun`, `DARK_COST`), le jour conseillé
  (`activity.preferred_day`, `COACH_DAY_COST`), l'heure préférée (`activity.preferred_start_at`,
  `PREFERRED_START_*`) et l'ordre du coach (`activity.sequence_group`/`sequence_index`). Plus de
  `outside_hours` dans le résumé du plan.
- Sémantique (consigne D1) : évitée stricte, voulue stricte, voulue souple (poids + 10 par
  minute d'écart à la plage la plus proche, entre jours aussi), évitée souple (poids + 10 par
  minute de chevauchement) ; plages d'une condition = OU, conditions distinctes comptent
  chacune ; une condition entièrement datée ne concerne que les séances de ses jours. Jamais
  sur les heures fixes, éléments verrouillés ou commencés, ni sur les trajets.
- Chargeur (`service.load_rules`, `Rules`) : chaque condition est développée sur les jours de
  l'horizon et 7 jours autour (`domain.models.Range.on`, heure murale sûre au changement
  d'heure) ; seules celles des activités encore à placer sont lues. Les strictes deviennent
  `availability` de l'étude et `allowed` de chaque activité ; les souples des
  `SoftCondition` ; les plages `{after}` des paires d'ordre explicites
  (`FlexibleActivity.after`, `PlacedSession.after`).
- Solveur : une seule fonction de coût (`solver.condition_cost`) lue par début candidat d'une
  activité, sa forme linéaire sur une séance d'étude (`_Builder._condition` ; voulue : une
  plage candidate parmi celles du jour, la dernière avant et la première après ; évitée :
  chevauchement exact par un minimum) ; ordre en paires (`_add_order`) ; glouton d'étude
  d'abord là où aucune condition souple ne coûte (`_cheap`), ses indications complétées pour
  les variables des conditions (`hinters`). Le facteur de domination du
  placement (`_dominance`) s'applique désormais avec ou sans réseau de trajets (avant : avec
  réseau seulement ; le planificateur en a toujours un) : un poids de condition, modifiable,
  ne fait jamais rien laisser non placé.
- Validateur : l'ordre se vérifie sur les paires explicites ; disponibilité et plages
  autorisées inchangées (elles viennent des conditions strictes).
- Lumière du jour : `domain.ops.daylight` écrit les conditions `daylight` d'un entraînement
  flexible actif dehors (une par jour local de sa fenêtre, lever → coucher à son lieu, sinon la
  première résidence, poids 30 000), appelée à la création et quand fenêtre, lieu, `indoor`,
  catégorie, mode ou statut changent : catalogue (`create_event`, `update_event`,
  `cancel_event`, `report_activity`, `confirm_activity`), séries (`expand_series`,
  `update_series`, `cancel_series`, `end_series_before`), import du coach, import d'e-mail,
  application d'une proposition du coach. Jamais à chaque calcul : une condition `daylight`
  modifiée à la main (elle garde sa source) tient jusqu'au recalcul suivant de cet
  entraînement.
- Coach : `apply_weekly_plan` écrit pour chaque séance non protégée une condition voulue souple
  sur son jour de semaine et une condition évitée stricte `{after}` vers toutes les séances
  précédentes de la semaine (source `coach`, remplaçant ses conditions coach) ; l'import
  d'e-mail écrit le jour et, avec une heure, une seconde condition sur ces heures ; une
  proposition `coach_plan_change` approuvée écrit le jour (`preferred_day` reste dans ses
  valeurs, anciennes propositions comprises). `proposals.decide` reçoit le fuseau de la
  conversation (les propositions n'enregistrent plus `timezone`).
- Catalogue : `set_condition` (crée, ou remplace par id en gardant la source) et
  `delete_condition` remplacent `set_weekly_availability`, `set_category_windows`,
  `add_availability_exception`, `delete_availability_exception` ; `get_rules` liste les
  conditions en vigueur ou à venir (celles des activités à faire, et les autres sauf celles
  dont toutes les plages datées sont passées) ; `update_settings` perd `activity_hours`
  (période : transport seulement) ; `create_event` perd `preferred_start` (une activité
  flexible verrouillée prend son heure dans `start`) ; `update_event` perd `preferred_start`,
  et `start` sur une activité flexible la place à cette heure et en fait son heure souhaitée
  (condition voulue de l'activité, source `user`, qui remplace ses précédentes heures
  souhaitées : comportement de l'ancien `preferred_start_at` ; remplacé aux retouches de la
  revue : elle est placée et verrouillée, sans condition écrite). Le repli mort
  `preferred_start_at` de l'heure de verrouillage (`service.build_input`) est retiré : une
  activité verrouillée est toujours placée. Consigne de Lia mise à jour.
- Home Assistant : `to_confirm` (résumé, capteur « entraînements à confirmer ») n'a plus de
  `preferred_day` (le plus simple : retiré ; le jour conseillé est une condition).
- Migration 0025 (montée et descente détaillées dans son en-tête et le README) : fenêtres →
  conditions voulues souples (approuvé : elles étaient strictes), indisponibilités → évitées
  strictes (même id, `reason` en note), temps en plus → plages datées des conditions qu'il
  élargit, `activity_hours` → nuit évitée stricte réduite là où une fenêtre ou un temps en plus
  la dépassait, préférences temporaires d'heures → plages datées de la nuit, jour conseillé,
  heure préférée, ordre et lumière du jour des entraînements dehors (calcul `astral` dans la
  migration, fuseau `TEMPO_TIMEZONE`). Pertes documentées à la descente : lumière du jour,
  nuit réduite ou temporaire, raison d'un temps en plus, rang d'une séance de tâche.
- Conséquences acceptées (consigne) : capacité d'étude, `deadline_capacity` et alertes de rythme
  calculées sur le temps que les conditions strictes autorisent (la nuit exclue), plus large
  que les anciennes fenêtres ; les fenêtres devenues préférences changent les plans ; une
  activité qui ne tient que la nuit n'est plus placée (avant : coût de 40 000) ; pas de portée
  « une activité » sur une tâche d'étude avant D2 ; un poids énorme peut dépasser les entiers
  de 64 bits de CP-SAT (aucune borne ajoutée).
- Tests (un par forme, au point d'entrée habituel, `test_conditions.py`) : évitée stricte pour
  tout, une catégorie, une activité, datée, la nuit, sans effet sur une heure fixe, un verrou ou
  un trajet ; voulue souple sur des jours, des heures, une période, une catégorie, une activité,
  plusieurs plages, deux conditions, datée (ses jours seulement), poids modifié, écart entre
  jours ; évitée souple ; ordre qui survit à une séance absente et ignore un prédécesseur
  verrouillé ; lumière du jour (création, fenêtre, lieu, intérieur, modification à la main
  gardée jusqu'au recalcul). Test paramétré : le coût linéaire d'une séance d'étude égale
  `condition_cost` (300 cas aléatoires, voulue/évitée, datée ou non). Migration montée/descente
  sur la fixture (fenêtres, catégories, exceptions avec raison, temps en plus, heures
  d'activité personnalisées, préférence temporaire, jour conseillé, heure préférée, deux
  semaines du coach de trois séances dont une à confirmer, entraînements dehors). Adaptés :
  ceux des fenêtres, exceptions, heures d'activité, `preferred_*`, séquences et des scénarios
  « semaines chargées » (journées occupées 06:00-22:00, le temps désormais autorisé). Suite
  backend : 975 réussis, 28 ignorés (940 après les retouches de R5).
- Banc réduit (30 s, graines 0-2, 27 calculs) contre les mêmes instances de R5 : 0 sans
  solution, 0 activité non placée, temps moyen du planificateur 20,2 s contre 21,0 s,
  optimum prouvé 14 fois contre 12. Écarts : `lieux` s5-k8 invalide une fois (défaut antérieur
  de la chaîne des trajets, rendu visible par des placements plus complets : rejoué 8 fois
  avec D1, 7 complets et 1 invalide ; 10 fois avec R5, 4 complets et 6 partiels ; corrigé au
  commit suivant, section suivante) ; minutes d'étude non planifiées 435 contre 180 :
  `epingles` s5 210 (bruit : 0 dans les six rejeux de D1, 0 dans les trois de R5) et
  `fenetres-larges` s0 60 (constant sans indications complètes : 30, 90 et 60 en trois
  rejeux ; 0, 0 et 0 avec les indications des variables des conditions ajoutées ensuite,
  comme R5), `fenetres-larges` s2 165 contre 180.
- Bilan et mesures `metrics` (`D1-avant` 0319ec1 ; `D1-apres` sur le code de ce commit, mesuré
  avant l'ajout de ces chiffres) : SLOC 17 835 → 18 490, dont 547 pour la migration 0025 (hors
  migrations +108 : catalogue −67, modèles −31, moteur et service −31 ; plages `Range` +85,
  conditions et lumière du jour dans `domain.ops` +68, forme linéaire et indications du
  solveur +77) ; fonctions 753 → 783 ; CC moyenne 5,70 → 5,77, CC maximale 57 → 52
  (`build_input`), fonctions au-delà de 20 : 37 → 39 (`_warm_study` 39 → 41) ; complexité
  cognitive totale 3 747 → 3 958 ; contrats d'import inchangés (6 tenus). Quatre opérations,
  trois tables, quatre colonnes, un réglage, cinq constantes de coût, `ACTIVITY_HOURS` et le
  calcul du soleil au planificateur en moins ; une table, deux opérations et trois constantes en plus.

### Refonte U, étape D1 : chaîne coupée par un lieu prévu qui commence avec l'événement suivant (03/12/2026)

- Défaut antérieur révélé par le banc de D1 (`lieux` s5-k8, plan refusé par le validateur) :
  une sortie chez l'ami le soir, un lieu prévu chez l'ami à partir du lendemain 10:00 et un
  entraînement ailleurs à 10:00. `leaving` voyait un changement de base dans la nuit (celui du
  lieu prévu, à 10:00 pile) et coupait la chaîne (aucun retour, le trajet suivant part de la
  base déclarée) ; mais le trajet vers l'entraînement part avant 10:00 et `_origin` prend la
  base juste avant l'événement : la résidence, où l'utilisateur n'était pas. Correctif :
  `leaving` ne compte que les changements strictement avant l'événement suivant, comme
  `_origin` (un événement au tout début d'un lieu prévu s'atteint depuis là où l'on est) ; la
  chaîne continue alors directement depuis chez l'ami. Le modèle et la publication lisent la
  même règle (`engine.leaving`).
- Test : `test_engine.py` (`leaving` sur ce cas, et un changement avant l'événement qui coupe
  toujours la chaîne). Suite backend : 976 réussis, 28 ignorés.
- Banc réduit (même configuration, code D1 avec ses indications complètes et ce correctif,
  contre les mêmes instances de R5) : 0 invalide, 0 sans solution, 0 activité non placée ;
  minutes d'étude non planifiées 75 contre 180 (`fenetres-larges` s0 30 contre 0, s2 45
  contre 180) ; optimum prouvé 12 fois comme R5 ; temps moyen du planificateur 22,4 s contre
  21,0 s. Écart de temps mesuré en rejouant deux fois six petites instances (`graines` s0 et
  s2, `tolerance` s0 et s2, `lieux` s0, `acces` s0) : 13,7 s avec R5, 10,6 s avec D1 sans les
  indications des variables des conditions, 15,8 s avec elles (preuve de l'optimum plus lente
  sur `acces` s0 et `graines` s2) ; ces indications placent en revanche tout le travail de
  `fenetres-larges` s0 (0, 0 et 0 minute non planifiée en trois rejeux, contre 30, 90 et 60
  sans elles). Compromis gardé : placer le travail prime ; retirer `_Builder.hinters` (une
  trentaine de lignes) rendrait ce temps au prix de ces placements.

### Refonte U, étape D1 : retouches de la revue (03/12/2026)

- La lumière du jour ne dépend plus de la durée : une série dont on change la durée ne réécrit
  plus les conditions `daylight` modifiées à la main (`DAYLIGHT_FIELDS` sans
  `duration_minutes`). Plus de garde « jour polaire » (`astral` sous nos latitudes) ni
  d'arrondi du lever à la minute supérieure (la grille de 15 min suffit), dans
  `domain.ops.daylight` comme dans la migration 0025.
- Migration 0025 (integ non déployée, modifiée) : les temps en plus et les heures d'activité
  temporaires des jours passés (avant la date courante, fuseau `TEMPO_TIMEZONE`) sont ignorés
  à la montée comme l'ancien code les ignorait ; la nuit n'est plus découpée en périodes par
  des données passées et un temps en plus passé ne revient pas à la descente.
- `update_event start` sur une activité flexible (décision de l'utilisateur du 03/12 : « quand
  on fixe, dans tous les cas les conditions ne sont pas appliquées, même si elles sont là ») :
  la place à cette heure et la verrouille (le chemin de `create_event` verrouillé), sans
  écrire, remplacer ni supprimer de condition ; verrouillée, elle échappe aux conditions
  (règle existante) et les retrouve à son déverrouillage. Règle du §2, description de l'outil
  et consigne de Lia mises à jour ; plus aucun appel de `set_conditions` depuis le catalogue.
  `set_condition` rappelle qu'un remplacement réinitialise les champs non redonnés.
- Solveur : les conditions souples sont converties une fois (celles de l'étude à la
  construction, celles d'une activité une fois pour ses débuts candidats) au lieu d'un cache
  par `id()` ; `_Builder._condition` est scindée en `_wanted` et `_avoided` (forme commune
  `_Form`) ; le coût d'un début de repli d'une activité sans candidat vaut 0 (elle est
  absente). Glouton d'étude : sous deux conditions voulues disjointes (« plutôt mardi »,
  « plutôt jeudi »), aucun temps n'est gratuit et il ne posait aucune séance (test rouge) ;
  il se replie alors sur le temps d'étude (`_cheap() or study_free`).
- `ai.apply` : plus de paramètre `suggested_day` (toujours vrai) ni de garde morte après
  l'insertion.
- Limite connue : un entraînement dehors créé sans lieu ni résidence n'a pas de condition de
  lumière, et rien ne la pose quand la résidence est déclarée (jusqu'à la prochaine écriture
  de cet entraînement).
- Tests : `{after}` vers une activité supprimée (ignorée, plan valide), heure demandée qui
  verrouille sans toucher aux conditions (souhait et condition de trajet gardés, plan valide ;
  `test_lock_and_unlock_activity` adapté), glouton sous deux conditions voulues disjointes ; attentes de
  0025 relatives à la date courante. Suite backend : 1047 réussis, 28 ignorés.
- Banc réduit de contrôle (30 s, graines 0-2, 27 calculs, contre T1) : 0 invalide, 0 sans
  solution, 0 activité non placée ; minutes d'étude non planifiées 120 contre 75
  (`fenetres-larges` s2 120 contre 45, `lieux` s5-k8 0 contre 30) ; temps moyen du
  planificateur 23,3 s contre 22,0 s, optimum prouvé 12 fois contre 13. Le repli du glouton
  ne joue pas sur ce banc (une seule condition voulue d'étude : `_cheap` n'est pas vide) ; le
  modèle construit diffère peu (lever du soleil non arrondi, début de repli sans coût d'une
  activité sans candidat) ; `fenetres-larges` s2 rejoué trois fois donne 45, 90 et 0 min
  non planifiées avec T1, 0, 0 et 0 avec les retouches, dont un rejeu qui laisse une activité
  non placée (solution non prouvée à 30 s) : variabilité de cette famille, la plus grande.

### Refonte U, étape T1 : conditions de trajet (03/12/2026)

- Les préférences de transport (réglage `transport_preferences`, permanentes, et leurs valeurs
  temporaires `temporary_preferences`) deviennent des conditions de la table unique (`slot`,
  `trips` vrai, §5) : tous les trajets ou ceux d'une activité, voulues ou évitées, strictes ou
  souples avec un poids, `criteria` pour ce qu'est le trajet, `ranges` pour quand elles
  s'appliquent. Retirés : `TransportPreference(s)`, `for_route`,
  `PREFERRED_TRANSPORT_TIME_TOLERANCE_MINUTES`, le réglage (et sa valeur dans
  `SETTING_DEFAULTS`), `store.transport_preferences`, tout le mécanisme des préférences
  temporaires (`TEMPORARY_SETTING`, `store.temporary_preferences`, `TEMPORARY_KEYS`,
  `period_start`/`period_end` d'`update_settings` : la dernière clé temporaire était le
  transport), `PlanningInput.transport_preferences` et le paramètre `preferences` de la chaîne
  (`route_outings`, `_Legs`). Ajoutés : `itinerary.Criteria`, `TripCondition`,
  `TripConditions` (portée, score), `store.trip_conditions` (lecture, plages lues au départ du
  trajet par `Range.on`), `PlanningInput.trips`.
- Hors du modèle CP-SAT, comme avant : une stricte manquée retire le trajet de la table
  (`_Day`), le niveau d'un trajet est la somme des poids des souples manquées (avant : leur
  nombre) et départage avant ses heures ; ce poids n'est jamais échangé contre une condition
  d'horaire (décision de l'agent principal). Un seul score par route et portée
  (`Tables.scorer`), lu par les tables du modèle et par la publication (`class_trip` le reçoit
  au lieu de recalculer `for_route`). Les tables sont gardées par paire et date (`profile`) et
  leurs choix par portée (`_Day` : celle de tous les trajets partagée, une par activité qui a
  ses propres conditions ; `_Network.link` ne partage plus le trajet d'une activité qui en a).
- Défaut corrigé (test rouge d'abord) : `_Day.latest` ignorait le départ au plus tôt ; une
  souple pouvait choisir un trajet partant avant la fin de l'événement quitté et rendre le
  trajet impossible alors qu'un autre convenait. La borne basse est désormais
  `max(échéance − trajet maximal, départ au plus tôt)`.
- Engagement inaccessible à cause d'une stricte : trajet impossible comme avant (temps gardé,
  plan valide, `partial`) ; l'alerte `impossible_connection` (et `no_return`) ajoute « exclu
  par la condition de trajet stricte « … » (id) » d'après le trajet trouvé sans les strictes,
  calculé seulement dans ce chemin d'échec.
- Conversation : `set_condition` accepte `trips` et `criteria` (plages sans heures ni `after`,
  éventuellement vides ; lieux vérifiés), `delete_condition` et `get_rules` les traitent comme
  les autres (`get_rules` ne liste plus `transport_preferences` ni `temporary_preferences`),
  libellé de l'aperçu « Condition ». `search_journey` applique les conditions de tous les
  trajets et celles de l'activité d'où il part ou où il arrive (`_Endpoint.place_id`, `ref`).
  Consigne de Lia : une préférence de transport se dit comme toute condition ; pour la
  remplacer pendant une période, découper les plages de la permanente et créer la condition
  datée.
- Avis de départ (`check_departure`, `preference`) : conditions de tous les trajets et de
  l'événement atteint (ancre `to:`), depuis la position (pas un lieu : une condition limitée à
  un lieu de départ ne s'y applique pas). Avant : aucune préférence n'y était appliquée
  (étendu par les retouches de la revue, ci-dessous).
- Migration 0026 (montée et descente détaillées dans son en-tête et le README) : chaque
  préférence devient une condition voulue (stricte, sinon poids 15 000), son nom en note, une
  heure t la fenêtre [t − 15, t + 15] (deux autour de minuit), un lieu par nom son identifiant
  (un nom porté par plusieurs lieux : une condition par lieu) ; une préférence sans lieu de ce
  nom, jamais appliquée, est abandonnée et consignée (journal) ; une temporaire est datée, et
  celle qui remplaçait ou désactivait une préférence du même nom découpe ses plages
  (`{to: début}`, `{from: fin}`, instants locaux : sans recouvrement).
- Tests : la table du comportement d'avant (`LEGACY_SCORES` : stricte qui filtre, souple qui
  classe, temporaire qui remplace par nom, `None` qui désactive, ±15 min autour de minuit,
  portée par lieu), mesurée sur l'ancien code, est reproduite après la migration 0026 par les
  nouvelles conditions ; chaque critère voulu/évité × strict/souple ; portée (tous les
  trajets, aller et retour d'une activité, lieux) ; quand (jours, période) par
  `search_journey` ; `not_before` ; score unique (modèle = publication) ; cours inaccessible
  nommant la condition ; avis de départ (unitaire et worker) ; migration montée/descente sur
  données (permanentes, temporaire qui remplace, temporaire `None`, lieu introuvable, condition
  perdue à la descente). Adaptés : `test_itinerary`, `test_travel_profile`, `test_travel`,
  `test_planner_replan_characterization` (deux cas évités ajoutés), `test_operations`,
  `test_travel_profiles`, `test_input_bounds`, deux caractérisations du catalogue (champs
  `trips`/`criteria`, libellé), le banc de rejeu (`transfers` écrit une condition). Défaut
  trouvé en relisant : `domain.ops.set_conditions` (lumière du jour, coach) remplaçait aussi
  les conditions de trajet de l'activité ; il ne touche plus que ses conditions d'horaire
  (test ; filtre retiré par la revue, ces deux sources n'écrivant jamais de condition de
  trajet). Suite backend : 1045 réussis, 28 ignorés.
- Banc réduit (30 s, graines 0-2, 27 calculs) contre D1b : 0 invalide, 0 sans solution, 0
  activité non placée ; minutes d'étude non planifiées 75 contre 75 (`lieux` s5-k8 30 contre
  0, `fenetres-larges` s0 0 contre 30) ; temps moyen du planificateur 22,0 s contre 22,3 s,
  des tables 2,21 s contre 2,17 s ; optimum prouvé 13 fois contre 12. `transferts-souples`
  s0 (la seule famille à condition souple) 26,9 s contre 6,3 s au même optimum : bruit de
  CP-SAT, trois rejeux donnent 9,7, 6,1 et 28,8 s (et `transferts-stricts` s0 3,8, 22,8 et
  4,1 s).
- Bilan et mesures `metrics` (`T1-avant` d724ce8 ; `T1-apres` b9c02a0, mesuré avant l'ajout de
  ces chiffres) : SLOC 18 490 → 18 851, dont 219 pour la migration 0026 (hors migration +142 :
  planificateur +75, itinéraire +59, `store` +8, worker +8, avis de départ +3, catalogue −6,
  `const` −3, moteur −3) ; fonctions 783 → 801 ; CC moyenne 5,77 → 5,79, CC maximale 52
  inchangée ; fonctions au-delà de 20 : 39 → 40 (`downgrade` de 0026 28 et `set_condition`
  21 en plus, `update_settings` 21 → 7) ; complexité cognitive totale 3 958 → 4 102 (dont
  l'`upgrade` de 0026, 53) ; contrats d'import inchangés (6 tenus). Un réglage, sa valeur
  temporaire, une constante, deux classes et un mécanisme de préférences temporaires en
  moins ; trois classes (`Criteria`, `TripCondition`, `TripConditions`) et une fonction de
  lecture en plus.

### Refonte U, étape T1 : retouches de la revue (03/12/2026)

- Consigne de Lia : pour remplacer une condition pendant une période, ses plages se découpent
  sans recouvrement (un `to` en date est le dernier jour inclus : `{to: veille du début}`,
  `{from: lendemain de la fin}` ; avec des instants locaux, ceux de la datée). La migration
  0026 découpe déjà en instants locaux, sans recouvrement.
- Migration 0026 (integ non déployée, modifiée) : une préférence temporaire entièrement
  passée est ignorée, comme 0025 ignore le passé (décision de l'agent principal). Cas limite
  perdu, documenté dans son en-tête : une temporaire de même nom limitée à un lieu (ou à un
  lieu introuvable) découpe désormais la permanente sur toutes les routes.
- Avis de départ (décision de l'agent principal) : il applique au trajet prévu les mêmes
  conditions que le modèle, celles des événements qu'il dessert (trajet direct entre deux
  activités : les deux) et celles de son lieu de départ prévu, quelle que soit la position du
  téléphone (pas de calcul de distance). Le trajet publié garde ce qu'il dessert (`serves`
  dans `plan_item.journey`). Un trajet direct entre deux activités respecte les conditions des
  deux (comportement gardé).
- `domain.ops.set_conditions` n'a plus de filtre `trips` (seules les sources `coach` et
  `daylight` l'appellent). `TripConditions.own` calcule une fois les activités qui ont des
  conditions de trajet propres ; ce que dessert un aller se construit à un seul endroit
  (`planner._toward`) ; `Criteria.describe` simplifiée.
- Tests : 0025 synthétique daté par rapport au jour courant (temps en plus et heures
  temporaires à venir, ignorés s'ils sont passés ; montée et descente) ; 0026 daté par
  rapport au jour courant, temporaire expirée ignorée ; `_Network.link` avec les conditions
  propres de l'activité quittée ; alerte `no_return` qui nomme la condition ; avis de départ
  avec les conditions de l'activité atteinte, de l'activité quittée et du lieu de départ ;
  `not_before` dans l'oracle des tables.

### Refonte U, étape D2 : une seule sorte de donnée, l'activité (03/12/2026)

Décision de l'utilisateur du 03/12 (« une seule sorte de donnée ») : `study_task` est fusionnée
dans `activity` ; une activité peut avoir plusieurs séances ; le planificateur ne connaît
qu'une forme de demande.
- Données (migration 0027, montée et descente détaillées dans son en-tête et le README) :
  `activity` reçoit la catégorie `study` (avec `task`), `session_min`/`session_max` (découpage ;
  NULL : un seul bloc), `latest_end_at` facultatif (NULL : sans échéance) ; `locked` et
  `task_id` partent (le verrou est sur la séance). `plan_item` : `session` (plusieurs par
  activité, verrou et états) et `travel` ; `task_id` part. `work_log.task_id` devient
  `activity_id` ; plus de cache `completed_minutes` (reste = durée − somme du journal). Le
  réglage `study_preferences` devient `session_preferences` (grille, pause, écart de la même
  activité, clé `min_gap_same_activity_minutes`) ; les bornes des séances sont sur l'activité.
  Table `study_task` supprimée.
- Domaine : `logged`, `remaining`, `record_work`, `close` (terminée ou annulée : séances
  restantes annulées), `complete_block`, `delete_activity` (la seule suppression : elle retire
  les plages `{after}` qui visent l'activité et une condition restée sans plage, report de la
  revue D1 ; utilisée par l'import du coach) ; objectif récurrent = série (`per` du gabarit :
  chaque occurrence dure sa période, `period_start` pour sa création). Retirés :
  `needs_session`, `session_lengths`, `sync_task_session`, `refresh_task_sessions`,
  `current_period`, `later_periods`, `renew_period`, `close_task`, `remaining_minutes`, le
  filtre `trips` de `set_conditions` (retouches T1).
- Planificateur : une forme `scheduler.model.Demand` (minutes, bornes, début, échéance,
  intervalles permis, conditions souples, prédécesseurs, séances publiées, située ou non) ;
  `Session` remplace `PlannedBlock` et `PlacedActivity` ; `Piece` et `pieces` donnent les
  séances à débuts énumérés (un bloc, ou les séances `split` d'une demande découpée située),
  dans le même ordre pour le solveur et le circuit (`_Network`) ; `split(minutes, min, max)`
  est la seule règle de découpage (le glouton s'en sert aussi). Les règles de séance (pause,
  écart, séance longue, reste < min non placé, dépassement = arrondi) valent pour toute
  activité découpée, située comprise (`_Builder._session_rules`). Le départage par l'échéance
  vaut pour toute demande datée. Les trous entre intervalles permis sont partagés par les
  demandes aux mêmes trous. `PlanningInput` perd `availability`, `demands`, `previous_blocks`,
  `study_conditions`, `fixed_blocks` (→ `kept`) et `expired_tasks` (une échéance passée est
  une demande ordinaire à fenêtre passée : non placée, échéance manquée ; l'issue
  `deadline_passed` disparaît). Retirés : `StudyDemand`, `FlexibleActivity`, `PlannedBlock`,
  `PlacedActivity`, `study_effort` (→ `effort`), `validate_schedule` (une seule validation,
  `validate_plan`), `engine._task_sessions`, `_study_windows`, `_flexible` (→ `_demand`),
  `service._Due`, `_StudyDemands`, `_study_demands` (→ `_spread`, la part d'échéance lointaine
  de toute activité découpée), `key_of`, `blocks_of`, les périodes, `_publish_placements`
  (fusionnée dans `_publish_sessions`, appariement activité par activité, la publication
  passe par la relation de l'activité), `_placements`, `task_label`, `SAME_SUBJECT_*`
  (→ `SAME_ACTIVITY_*`).
- Référence d'une séance dans la chaîne : `activity:<id>`, puis `activity:<id>/<n>` pour les
  séances suivantes d'une activité découpée située (ancres `to:` des trajets) ; le calendrier
  montre une séance d'activité découpée par `block:<séance>` (sa raison `no_journey` n'est
  pas reprise, limite).
- Catalogue : une seule famille d'opérations d'activité ; `create_task`, `update_task`,
  `list_tasks` retirés. `create_event` crée aussi l'étude et les tâches (durée totale,
  `deadline`, `splittable` et bornes, `per`, titre « Étude » par défaut pour l'étude) ;
  `update_event` change l'estimation, l'échéance, le découpage et déclare le travail terminé
  (`completed`) ; `cancel_event` clôt l'activité ; `report_activity` déclare la séance
  commencée de l'étude ou d'une tâche (sinon l'activité) ; `log_work` porte sur une activité
  de travail ; `set_lock` sur une séance, ou l'activité d'un seul bloc ; `list_activities`
  donne séances, travail fait et restant, et sans date tout le travail ouvert. Consigne de Lia
  mise à jour. HA : la liste du travail restant lit `list_activities` (étude et tâches),
  fixture `preferred_block_minutes` retirée (report H de la revue R1).
- Décisions prises seul (option la plus simple compatible avec la cible) :
  - catégories de travail (`WORK_CATEGORIES`, étude et tâches) : journal de travail, séances
    passées non déclarées manquées (étendu aux tâches situées ou non fractionnables, avant
    replacées sans le dire), travail non planifié et échéances manquées signalés ; les autres
    catégories restent des événements (séance passée replacée tant que la fenêtre le permet,
    activité d'un bloc non placée signalée `unplaced`) ;
  - l'occurrence d'un objectif récurrent dont la période est finie n'est plus planifiée ni
    signalée (comme avant) ; la migration crée une occurrence pour chaque période passée ou à
    venir qui a du travail ou des séances ;
  - calendrier : toute séance non annulée est montrée avec son état (une activité faite ou
    manquée n'est plus masquée) ; `schedule_items` perd son paramètre `done` ;
  - diff : par activité (`added_sessions`, `removed_sessions`, `moved_sessions`,
    `resized_sessions`, `kept_sessions`) ; la description nomme l'activité ;
  - bornes des séances vérifiées à l'écriture (15 à 240 min) ; le solveur les arrondit à la
    grille vers l'intérieur ;
  - une séance gardée d'une activité découpée sans trajet reste une séance gardée (zones de
    pause et d'écart), les autres sont des engagements de la chaîne (comme avant) ;
  - l'étude et les tâches sont les seules à porter la durée totale comme estimation ; une
    durée donnée à une tâche « à confirmer » la rend planifiable.
- Tests : caractérisations existantes gardées et adaptées (répartition régulière, part
  d'échéance lointaine sans reliquat plus court qu'une séance, reste plus court ni placé ni
  signalé, tâche située découpée, objectif hebdomadaire désormais en occurrences, journal de
  travail et corrections, verrou de séance, départage) ; ajoutés : activité découpée située
  qui suit les règles de séance (`test_engine`), suppression d'une activité qui retire les
  `{after}` (`test_domain_rules`), échéance passée = échéance manquée, migration 0027
  synthétique montée et descente (tâches avec et sans échéance, découpable ou non, archivée,
  objectif récurrent avec travail de deux semaines, tâche située aux séances placées dont une
  verrouillée, trajet ancré, rappel et condition sur une activité-séance, séances d'étude,
  journal), aller-retour de la fixture 0012 (vérification 0027, lectures de tête,
  `back_one_activity`). Suite backend : 1058 réussis, 28 ignorés (contrat HA compris, correction ci-dessous comprise) ;
  intégration HA : 69 réussis.
- Mesures `metrics` (`D2-avant` 0ec92f2, `D2-apres` 1c19c8e, retouches de T1 comprises) : SLOC
  18 839 → 19 319, dont 606 pour la migration 0027 (hors migrations 16 260 → 16 134, −126 :
  service −109, domaine −90, validateur −51, moteur −50, vues −2, modèle de base −2 ;
  catalogue +92, solveur +35, modèle du planificateur +27, planificateur +9) ; fonctions 803 →
  819 ; CC moyenne 5,78 → 5,82, maximale 52 inchangée (`build_input`) ; au-delà de 20 : 40 → 41
  (montée 35 et descente 40 de 0027 en plus ; `_study_demands`, `validate_schedule`,
  `_apply_event_changes` en moins) ; complexité cognitive 4 077 → 4 184 (+107, dont 99 pour
  0027) ; contrats d'import inchangés (6 tenus). L'estimation de la conception (−500 lignes)
  n'est pas atteinte : la création du travail dans `create_event` (échéance, découpage,
  objectif récurrent), les règles de séance des séances situées et le partage des trous
  ajoutent ce que retirent le service et le domaine.
- Correction après le premier passage complet : une demande découpée sans aucun intervalle
  permis (conditions strictes qui ne laissent rien, `allowed=()`) était traitée comme sans
  restriction (`allowed or fenêtre`) ; elle n'est plus placée, comme la disponibilité d'étude
  vide d'avant D2 (`_Builder._allowed`, `_capacity`, `_deadline_capacity`, test
  `test_no_study_where_the_strict_conditions_leave_no_time`).
- Banc complet (1c19c8e, budgets 30 et 20 s, 1 passage, `~/tempo-bench/out/D2.*`) : 2 698 s
  contre 3 105 s pour R3 (qui avait en plus la famille `panne`, retirée en R4) ; 0 invalide ;
  sans solution 6 → 0 (30 s) et 8 → 3 (20 s), toutes dans `fenetres-larges` ; tout placé
  48/56 → 49/54 (30 s) et 45/56 → 48/54 (20 s) ; temps CP-SAT moyen des 108 instances
  communes 24,6 → 21,7 s, maximum 38,5 → 32,1 s. Minutes non planifiées moyennes à 30 s :
  3 → 15, toutes dans `fenetres-larges`, où D2 publie 10 plans sur 10 contre 4 pour R3 (dont
  la moyenne ne compte que ses plans publiés) ; ailleurs, `lieux` s5 (R3 : une activité non
  placée à 30 s, 60 min à 20 s) et `perturbation` s9 à 20 s (R3 : 330 min) sont entièrement
  placés. Contre les bancs réduits R5, D1b et T1 (27 instances communes, 30 s) : temps
  CP-SAT moyen 20,8 / 22,1 / 21,8 → 22,0 s, les instances arrêtées par la borne variant dans
  les deux sens (`acces` s0 7,5 → 16,8 s, `transferts-souples` s0 26,7 → 14,2 s) ;
  `fenetres-larges` s0 90 min et s2 165 min (T1 : 0 et 45). Rejeux 3 × 3 de cette famille
  (graines 0 à 2, `D2base-fl` à ac47cc2, `D2-fl` après la correction ci-dessus) : 48 min en
  moyenne des deux côtés, tout placé 5/9 avant et 6/9 après (s0 90/0/0 contre 0/90/0, s2
  120/105/120 contre 165/0/180) : variation connue de la famille (solution réalisable à 30 s),
  pas un écart de D2.

### Refonte U, étape D2 : retouches de la revue (03/12/2026)

Revue indépendante de D2 (acceptée avec réserves), retouches faites après D3 :
- Objectif récurrent (majeur) : une occurrence dont la période est finie est close au
  recalcul (`close_periods`, à côté de `mark_missed_blocks` : en partie faite ou manquée selon
  son travail, la règle de la migration 0027) ; `list_activities` sans date et le reste du
  résumé ne comptent que la période en cours (`ActivityRow.current`) : la liste HA du travail
  restant ne montre plus chaque occurrence, un lieu n'est plus retenu par les périodes
  passées. Migration 0027 : un objectif dont la date cible était dépassée reçoit l'occurrence
  de la période en cours ; à la descente, la tâche reprend l'occurrence de son identifiant
  (un objectif créé après la montée : l'occurrence en cours), jamais la plus lointaine.
- Identité des séances (majeur) : chaque séance est `block:<séance>` au calendrier (plus de
  doublon `activity:<id>` pour une activité d'un seul bloc avec une séance manquée et une
  nouvelle) ; la publication garde la raison « sans trajet » sous cet identifiant (y compris
  pour les séances découpées situées) ; `ActivityRow.start_at` = première séance planifiée.
- `update_event` : `completed` applique d'abord les autres changements ; découpage et bornes
  des séances appliqués aussi en portée série, refusés explicitement hors étude et tâches
  (avec `deadline` et `completed`) ; `cancel_event` en portée série ou suivantes clôt chaque
  occurrence par `close` (séances planifiées annulées).
- Une seule implémentation du travail fait et du reste (`domain.ops.logged` pour plusieurs
  activités en une requête, `remaining`), utilisée par le domaine, le catalogue, le résumé et
  le planificateur ; `today_study_minutes` compte l'étude et les tâches comme
  `remaining_study_minutes`. `ActivityRequest.allowed` et `Demand.allowed` obligatoires (les
  branches « None = toute la fenêtre » retirées). La création d'une série (RRULE ou objectif)
  passe par un seul chemin du catalogue (`_series`).
- Départage par l'échéance (décision de l'agent principal) : seulement pour le travail daté
  (`Demand.work`), pas pour la fin de fenêtre d'un entraînement ou d'une sortie.
- Mineurs : tests d'API sur `session_preferences`, `scripts/live_scenario.py` lit
  `activity_id`, §13 cite `list_activities` ; HA : le calendrier affiche l'état de tout élément
  qui en a un (libellés « Tâche » et « fait en partie »).
- Tests ajoutés (`test_review_d2`) : liste, reste du résumé et suppression du lieu d'un
  objectif, séances d'une activité d'un seul bloc (manquée et nouvelle), mise à jour avec
  `completed` et découpage, annulation d'une série, départage du travail daté ; migration
  0027 : objectif à date cible dépassée et objectif créé après la montée. Suite backend :
  1072 réussis, 28 ignorés ; HA : 70 réussis.
- Banc réduit après les retouches (502cdf3, mêmes paramètres, `~/tempo-bench/out/D3fix.*`) :
  27 publiés, 0 invalide, 0 sans solution, tout placé 26/27, minutes non planifiées moyennes
  4,4 (D2rev : 7,2), temps CP-SAT moyen 17,7 s (18,9 s), 634 s au total ; objectifs
  différents de D2rev sur 16 des 27 instances (bruit de la recherche parallèle, comme
  ci-dessous).

### Refonte U, étape D3 : les cours iCal sont des activités (03/12/2026)

Décision de l'utilisateur du 03/12 (« une seule sorte de donnée ») : un cours iCal est une
activité ; les tables `fixed_event`, `calendar_source` et `recurrence_exception` disparaissent.
Comportement observable inchangé (calendrier, alertes, tolérance, présence, trajets, HA).
- Données (migration 0028, montée et descente détaillées dans son en-tête et le README) : un
  cours est l'activité fixe `personal` de même identifiant, source `ical`, `source_ref`
  `<flux>|<UID>|<RECURRENCE-ID>` (colonne élargie à 700), titre = SUMMARY, lieu en texte
  (nouvelle colonne `activity.location`, résolue par les alias à la lecture), annulé
  (`cancelled`) quand il disparaît du flux, rétabli (`active`) quand il revient ; son
  « retard toléré » (`late_allowed`, désormais NULL possible) porte la réponse « examen » :
  non pour un examen, NULL en cas de doute (question posée une fois par titre, aucun retard
  toléré en attendant), oui sinon ; `set_exam` l'écrit sur toutes les occurrences du même
  flux et UID (`user_modified`), reprise par une occurrence ajoutée ensuite ; le réglage
  `exam_answers` disparaît. `class_attendance.activity_id` (clé étrangère vers l'activité,
  cascade) ; `sync_run.source` = nom du flux ; rappels (`target_type` `event` retiré), ancres
  et itinéraires des trajets, résumés de calcul, propositions (dont les arguments `event_id`
  de `set_exam` et `set_class_attendance`, devenus `activity_id`) et clés de notification
  (celles qui portent l'empreinte de la référence aussi) passent de `event:<id>` à
  `activity:<id>`. Une exception d'occurrence de série est l'état de la ligne de
  l'occurrence (`cancelled`, ses champs, `user_modified`) ; une exception d'une occurrence non
  matérialisée crée sa ligne.
- Code : la synchronisation (`sync/ics_repository.py`, `occurrence_row`, `occurrence_ref`,
  `series_ref`) garde sa sémantique (ajout, modification, déplacement apparié, disparition
  gardée, rétablissement, compteurs) sur `activity` ; la planification n'a plus qu'un chemin
  pour les engagements fixes (`build_input`, `store.attended` pour l'anticipation des
  échéances lointaines et l'heure de changement de résidence ; `ActivityRow.attended` applique
  la présence déclarée) ; `views.schedule_items` montre un cours par l'élément commun (type
  `class`, `activity:<id>`, lieu tel qu'écrit, `place_id` résolu, présence) ; le catalogue
  refuse toute opération de modification sur un cours (`_activity`), `set_class_attendance`
  et `set_exam` prennent `activity_id`, `create_reminder` et `search_journey` visent
  `activity:<id>` ; `list_activities` ne liste pas les cours (ils sont dans `get_schedule`).
  Retirés : `CalendarSource`, `FixedEventRow`, `RecurrenceExceptionRow`, `EventStatus`,
  `AttendedClass`, `store.classes`, `store.attended_classes`, `get_or_create_source`,
  `domain.ops.edit_occurrence`, `catalog._overrides` (→ `_template_changes`), `EXAM_SETTING`,
  `exam_status` (→ `class_late_allowed`), la cible de rappel `event`, l'extrémité `event:`
  de `search_journey`.
- Décisions prises seul (option la plus simple compatible avec la cible) :
  - un cours TENTATIVE est un cours comme un autre (`active`) ; un changement de STATUS seul
    (TENTATIVE ↔ CONFIRMED) n'est plus signalé comme une modification (il ne changeait rien
    au planning) ;
  - identifiant d'un cours partout `activity:<id>` (UID du calendrier HA compris : chaque
    cours change une fois d'UID à la mise à jour) ; l'historique de conversation et le
    journal d'audit gardent leurs anciens textes ;
  - un titre de plus de 300 caractères est tronqué (colonne du titre) ; une durée de cours
    en minutes entières, arrondie au-dessus (les heures exactes restent dans la fenêtre) ;
  - la réponse « examen » vaut pour le même flux et le même UID (l'ancien réglage était par
    UID) ;
  - `update_series` ne reconstruit plus une occurrence `user_modified` : outre une occurrence
    modifiée seule (ancienne exception), cela couvre une occurrence déverrouillée ou confirmée
    à la main ;
  - une condition peut viser un cours (`set_condition activity_id`) : une condition d'horaire
    ne s'y applique jamais (heure fixe) ; une condition de trajet s'applique à ses trajets ;
  - la valeur par défaut de `late_allowed` d'un cours vient de son titre
    (`db.models._default_late_allowed`), seule façon d'écrire NULL par l'ORM.
- Tests : caractérisation écrite avant le changement et passée sur l'ancien code
  (`test_class_characterization` : synchronisation — ajout, inchangé, déplacé en place,
  retiré, rétabli avec son identité, annulé dans le flux —, présence déclarée et heure de
  changement de résidence, question « examen » une fois et réponse valable pour la série,
  occurrence ajoutée ensuite comprise, rappel qui suit son cours, trajet vers un cours,
  libellés « le cours » / « l'examen » des conflits, exceptions de série gardées à
  l'expansion) ; les tests existants lisent les cours comme activités (`add_class`,
  `class_rows` de `tests/integration/conftest.py`) ; migration 0028 : aller-retour de la
  fixture 0012 (vérification `classes_migrated`, lectures de tête par `activity:<id>`,
  `back_classes`) et test synthétique (UID de 501 caractères avec RECURRENCE-ID, cours disparu,
  présence, réponse « examen », titre douteux, rappel, trajet, notification et demande en
  attente sur un cours, exception annulée, déplacée et non matérialisée). Suite backend :
  1066 réussis, 28 ignorés (contrat HA compris) ; intégration HA inchangée par D3.
- Mesures `metrics` (`D3-avant` ace9486, `D3-apres` e0d7903) : SLOC 19 325 → 19 650, dont 455
  pour la migration 0028 (hors migration −130 : domaine −49, modèle de base −25, magasin −24,
  vues −14, service −14, worker −10, catalogue −6, modèles du domaine −6, analyseur iCal −3,
  const −1 ; synchronisation +22) ; fonctions 819 → 835 ; CC moyenne 5,82 → 5,75, maximale
  52 → 49 (`build_input`) ; au-delà de 20 : 41 → 40 ; complexité cognitive 4 185 → 4 248
  (migration comprise) ; contrats d'import inchangés (6 tenus).
- Banc réduit (e0d7903 figé dans un worktree, budget 30 s, graines 0 à 2, 1 passage,
  `~/tempo-bench/out/D3.*`) contre le banc de revue de D2 (`D2rev`, mêmes paramètres) :
  27 calculs publiés, 0 invalide, 0 sans solution ; tout placé 26/27 contre 25/27 ; minutes
  non planifiées moyennes 3,3 contre 7,2 ; temps CP-SAT moyen 19,5 s contre 18,9 s ; durée
  totale 685 s contre 668 s. Les objectifs diffèrent sur 17 des 27 instances, autant qu'entre
  deux bancs de D2 (`D2` et `D2rev`, instances communes : 16 sur 27) : la recherche parallèle
  bornée de CP-SAT, pas un écart de modèle.

### Refonte U, étape D3 : retouches de la revue (03/12/2026)

Revue indépendante de D3 (acceptée avec réserves) :
- Présence à un cours (régression) : passer d'une présence partielle à « absent » plantait
  (contrainte `ck_class_attendance_shape`) : remplacer la déclaration d'un cours met à jour la
  même ligne, dont `set_class_attendance` écrit maintenant aussi les heures (vides pour une
  absence).
- Décision de l'agent principal (question non bloquante posée à l'utilisateur) : une
  occurrence de série touchée par l'utilisateur (`user_modified`), même seulement verrouillée
  puis déverrouillée, ne suit plus les modifications de toute sa série.
- Calendrier HA : la ligne « État » n'apparaît que pour un état autre que planifié (fait,
  manqué, fait en partie, à confirmer), pour tout élément, cours compris.
- `occurrence_ref` et `series_ref` sont dans `db.models`, à côté de `ICAL` (le catalogue ne
  dépend plus de la synchronisation).
- Synchronisation iCal simplifiée : une seule vue d'une occurrence (`_view`), lue avant et
  après l'application de son événement (`_apply` rend les champs changés, noms du journal
  d'audit inchangés) ; les occurrences stockées que nomme l'import sont lues en une requête
  (au lieu de deux par occurrence) ; le détail passé au worker pour l'avis de changement
  utilise les mêmes noms de champs.
- Tests ajoutés (`test_class_characterization`) : présence partielle, absente, partielle,
  complète (une seule déclaration par cours, chaque fois dans sa transaction ; celles des
  cours terminés purgées), occurrence verrouillée puis déverrouillée hors d'une modification
  de série. Le premier échoue sur 832346d.

### Refonte U, étape T2 : aller, retour et départ sur l'activité (03/12/2026)

Changement approuvé par l'utilisateur (03/12, remplace ses demandes antérieures sur les
trajets) : un trajet appartient toujours à son activité. Sur l'activité, cours compris :
aller oui/non, retour oui/non, départ depuis un autre lieu (facultatif) ; ces trois champs
remplacent `remote`.
- Données (migration 0029, détail dans son en-tête et le README) : `activity.travel_to`,
  `activity.travel_back` (vrais par défaut) et `activity.depart_place_id` (lieu, NULL,
  `ON DELETE SET NULL`) ; `remote` disparaît. Une activité `remote` n'a plus ni aller ni
  retour : équivalence inexacte, décidée (l'utilisateur est désormais sur place pendant
  l'activité puis à sa base, là où `remote` la laissait hors de la chaîne : le cours du
  lendemain part alors de la résidence et non plus du dernier lieu atteint). Gabarits de série
  et propositions (arguments et résultats des étapes) réécrits de même ; la descente rétablit
  `remote` = ni aller ni retour, le lieu de départ est perdu.
- Planification (§7, §8) : `LocatedEvent` porte les trois champs (depuis `Commitment` et
  `ActivityRequest`, remplis par `build_input`). Retour non : `engine.leaving` rend
  `(None, fin, "")` (le trajet suivant part de la base après la fin, rien n'est réservé pour
  rentrer), `_at_end` juge l'utilisateur à sa base, `views.last_planned_place` aussi ; dans le
  modèle, la `Chain` de l'activité est neutre (ni retour ni arrêt) et l'arc direct vers
  l'activité suivante part de la base (`_Network.link`, partagé par toutes les activités
  quittées ainsi). Aller non et départ ailleurs : la chaîne est coupée avant l'activité
  (`route_outings`), sans trajet entrant (début inconnu, sans question) ou avec un trajet
  depuis le lieu de départ, une fois finis les événements précédents et leur retour ; la
  position GPS fraîche prime pour le premier trajet du plan (`first_origin`, paramètre
  `departure`). Le modèle applique la même règle par une seule méthode (`_Network._into`,
  utilisée par `arrive`, `leave`, `link` et `resume`). La fin d'un lieu prévu suivie le même
  jour d'une telle activité n'a pas de retour (la chaîne et le modèle s'accordent). Les
  conditions de trajet (T1) s'appliquent aux trajets qui restent ; l'avis de départ vérifie le
  trajet publié (aucun pour un aller propre, celui du lieu de départ sinon).
- Validateur (`validate_journeys`) : un arrêt à aller propre n'exige aucune continuité avant
  lui ; après un arrêt à retour propre, l'utilisateur est à sa base (`Stop.base`) ; le trajet
  depuis un lieu de départ part « de la base » (`Leg.from_base`).
- Catalogue et conversation : `create_event` (activités, travail, séries) accepte
  `travel_to`, `travel_back` et `depart_from` (id ou nom d'un lieu) ; `update_event` aussi
  (`depart_from` vide : aucun) ; la question imposée sur `remote` disparaît ; `activity_out`
  et `get_schedule` ne montrent ces champs que s'ils diffèrent du défaut (`views.travel_out`) ;
  la raison « aller par ses propres moyens : pas de trajet » remplace « à distance » (après
  « journée entière » et « sans lieu », plus précises) ; le
  résumé d'une création dit « Aucun trajet ajouté » (ni aller ni retour), « Pas de trajet
  aller/retour ajouté » ou le lieu de départ ; consigne de Lia réécrite. `get_context` ne
  contient aucune activité : inchangé. Intégration HA : aucun usage de `remote`, inchangée.
- Retirés : `ActivityRow.remote`, la clé `remote` des gabarits (`TEMPLATE_FIELDS`), le champ
  `remote` de `create_event` et `update_event`, la question imposée, les lectures de `remote`
  (service, vues, profils, catalogue, `search_journey`, résumé des étapes, consigne).
- Décisions prises seul (option la plus simple compatible avec la cible) :
  - les trajets d'un cours restent modifiables (`update_event` sur un cours n'accepte que ces
    trois champs) : sur l'occurrence, les suivantes ou toute la série (même flux et UID) ; une
    occurrence ajoutée plus tard par la synchronisation reprend ceux de la dernière occurrence
    de sa série (une modification d'une seule occurrence, si c'est la dernière, est donc
    reprise) ; `user_modified` n'est pas touché (la détection d'examen par le titre continue) ;
  - « après la fin de l'événement précédent » = une fois finis tous les événements qui
    commencent avant et le retour de la partie de chaîne précédente ;
  - champs montrés seulement quand ils diffèrent du défaut ;
  - le lieu de départ est un lieu connu (id ou nom/alias) ; inconnu : erreur.
- Tests : caractérisation de `remote` écrite et passée sur 832346d (aucun trajet ni présence :
  le cours du lendemain sans trajet, raison « à distance »), devenue
  `test_neither_there_nor_back_is_on_site_then_at_the_base` ; `test_travel_fields` (chaque
  cas en fixe et en flexible, c'est-à-dire chaîne fixe et modèle CP-SAT) : défaut, retour non,
  aller non, les deux, départ ailleurs (origine, heure après l'événement précédent, GPS frais
  prioritaire), lieu prévu quitté par ses propres moyens, deux activités flexibles liées
  directement (retour non, départ ailleurs, aller non), cours (retour non sur une
  occurrence), condition de trajet sur le trajet qui reste, avis de départ ; tests adaptés :
  `remote` remplacé par ni aller ni retour, le dernier lieu atteint après une telle activité
  est la résidence (`test_decisions`), la raison d'un appel sans lieu est « sans lieu », la
  question imposée laisse place aux trajets par défaut (`test_domain_rules`) ;
  `test_class_characterization` : trajets d'un cours seul ou de sa série, refus des autres
  champs, reprise par une occurrence ajoutée ; `test_validate` : arrivée et retour propres ;
  migration 0029 : contrôle de la fixture 0012 (aller-retour inchangé) et test synthétique
  (activité `remote`, gabarit, proposition en attente, lieu de départ perdu à la descente).
  Suite backend (98eaf15) : 1098 réussis, 28 ignorés (contrat HA compris) ; intégration HA
  inchangée par T2.
- Mesures `metrics` (`T2-base` fdcc139, `T2-apres` 98eaf15) : SLOC 19 657 → 19 905 (+248, dont
  86 pour la migration 0029), fonctions 834 → 843, CC moyenne 5,77 → 5,80, maximale 50 → 49,
  au-delà de 20 : 40 → 42, complexité cognitive 4 250 → 4 337 (`route_outings` 74 → 88 : la
  coupure de chaîne avant une activité à aller propre ou partie d'ailleurs) ; contrats d'import
  inchangés (6 tenus), aucune arête de paquet en plus.
- Banc réduit (98eaf15 figé dans un worktree, budget 30 s, graines 0 à 2, 1 passage) contre
  D3fix (mêmes paramètres) : premier passage (`~/tempo-bench/out/T2.*`) 26 publiés sur 27, un
  plan invalide (`lieux` s5-k8 : « journey Place Flagey -> Parc du Cinquantenaire ... leaves
  flagey but the user is at r2 ») jamais reproduit ensuite (4 rejeux de l'instance sur T2 et 4
  sur D3fix : tous complets) ; second passage (`T2b`) : 27 publiés, 0 invalide, 0 sans
  solution, tout placé 26/27 comme D3fix, minutes non planifiées moyennes 4,4 (D3fix 4,4),
  temps CP-SAT moyen 20,0 s (D3fix 17,7 s ; premier passage 19,0 s), 696 s au total (634 s).
  Pour les données du banc (aucun champ de trajet hors défaut), le modèle et la chaîne sont
  ceux de D3 (mêmes chemins de code) : écarts d'objectif sur 16 instances sur 27, comme entre
  deux passages identiques ; le plan invalide isolé relève d'une solution rare de la recherche
  parallèle, non expliquée ici (rapporté à la revue).

### Refonte U : lieu traduit par les alias avant l'écriture (03/12/2026)

Demande de l'utilisateur (03/12) : « MOTIS ne connaît pas les alias, donc la traduction se fait
avant d'entrer dans la table, pour avoir des données du même type dans toute la table » ;
« quand on ajoute une activité avec un alias, ou un cours : s'il connaît l'alias, ça met le
lieu, sinon il demande ».
- Une seule traduction texte → lieu, `PlaceDirectory.resolve` (identifiant, puis nom ou alias,
  puis liste de salles d'un même lieu), appliquée avant toute écriture par la synchronisation
  iCal et par le catalogue (`_place` : `place_id` de `create_event` et `update_event`, séries
  comprises, `depart_from`, lieu prévu, résidences, points d'accès permanents et temporaires,
  point d'accès d'une recherche, lieu de référence de `find_address`, extrémité de
  `search_journey` avant la recherche d'adresse) : les tables ne contiennent que des lieux
  (coordonnées utilisables par MOTIS). Les alias restent (`place_alias`, `upsert_place`).
- Lieu inconnu : en conversation, une erreur fait demander à l'utilisateur où c'est, chercher
  l'adresse (`find_address`) et faire confirmer le résultat, enregistrer le lieu avec ce texte
  en alias (`upsert_place`), puis recommencer (aucun géocodage sans confirmation) ; à la
  synchronisation iCal, le cours n'a pas de lieu (temps bloqué, pas de trajet) et la question
  est posée une fois par texte (clé `location:<flux>:<empreinte>`, échéance au premier cours ;
  `store.resolve_absent` ne la résout que pour sa synchronisation, `prefix`) ; la
  synchronisation suivante, au plus 30 min après l'ajout de l'alias, place les cours (la
  comparaison porte sur le `place_id` traduit : le cours compte comme modifié) et résout la
  question.
- Retirés : la colonne `activity.location` (D3), `Commitment.location_text`,
  `engine._unknown_places` et l'alerte `unknown_location`, la résolution du texte à la lecture
  (service, vues, profils, catalogue), la branche « lieu inconnu » de `route_outings` et des
  arcs du modèle (`_Network.arrive`, `leave`) : le planificateur et le routage ne voient que
  des lieux. La consigne « mettre le lieu dans le titre ou les notes » disparaît.
- Migration 0028 modifiée (integ non déployé) : à la montée, un cours prend le lieu que
  traduisent les noms et alias existants ; à la descente, `fixed_event.location` reçoit le nom
  de son lieu (NULL sans lieu) : le texte d'origine est perdu (consigné au README).
- Décisions prises seul : un cours sans lieu ne coupe plus la chaîne et n'ouvre plus de période
  incertaine (il n'est pas situé, comme un cours sans LOCATION) ; la question n'est plus une
  question du plan : un plan sans autre attente peut être complet pendant qu'elle est ouverte ;
  la raison « sans lieu : pas de trajet » vaut aussi pour un cours ; la notification d'un
  changement de cours donne le nom du lieu (plus le texte) ; le nom d'un lieu partagé par
  deux lieux reste ambigu (pas de traduction).
- Tests : `test_class_characterization` (lieu traduit, cours sans lieu, question une fois par
  texte, plan valide sans trajet, alias ajouté puis lieu rempli à la synchronisation
  suivante, question résolue), `test_operations` (alias connu à la création, inconnu : erreur
  qui fait demander, puis `upsert_place` avec l'alias : même création réussie, `depart_from`
  par nom, lieu prévu inconnu), `test_residences` (C5 par la synchronisation),
  `test_planning_service` (question une fois sur deux synchronisations et deux calculs),
  `test_decisions` (salles traduites à la synchronisation suivante), migration 0028 (fixture
  0012 et test synthétique : lieu par alias à la montée, nom du lieu à la descente) ; les
  tests unitaires du lieu inconnu du planificateur sont retirés avec lui.
  Suite backend : 1096 réussis, 28 ignorés (contrat HA compris). Pas de banc : le solveur ne
  change pas (le banc garde sa famille `lieu-inconnu`, désormais un cours sans lieu).

### Refonte U : catégorie `class` pour les cours (04/12/2026)

Décision de l'utilisateur (03/12) : une vraie catégorie « cours ».
- `activity.kind` accepte `class` (contrainte élargie) ; un cours iCal est `kind = 'class'`,
  la source `ical` n'en est plus que la provenance, lue par la seule synchronisation
  (`source_ref`). Migration 0028 modifiée (integ non déployé) : les cours y sont écrits
  `class`, la contrainte élargie à la montée et rétablie à la descente.
- Lisent désormais la catégorie : les libellés « le cours » / « l'examen »
  (`service._kind`), la question d'examen, l'heure de changement de résidence après le
  dernier cours (`store.residence_alternation`), le « retard toléré » par défaut
  (`models._default_late_allowed`), le type `class` des éléments du planning (sans cas
  particulier : le type est la catégorie), le refus de modifier un cours (`_activity`),
  ses opérations propres (`set_class_attendance`, `set_exam`, trajets d'un cours par
  `update_event`) et `list_activities` (sans cours).
- `class` n'est pas une catégorie de travail (`WORK_CATEGORIES` inchangé) ni une portée de
  condition (`slot.category` inchangé : une condition d'horaire n'a pas d'effet sur une heure
  fixe) ; le catalogue ne crée pas de cours (`create_event` n'accepte pas `class`).
  Intégration HA : le libellé « Cours » du type `class` existait déjà, inchangée.
- Tests : `test_class_characterization` (catégorie `class` des cours synchronisés, cours
  absents de `list_activities`, `create_event` refuse `class`), migration 0028 (fixture 0012
  et test synthétique : catégorie `class`). Suite backend : 1096 réussis, 28 ignorés (contrat
  HA compris). Pas de banc : le solveur ne change pas.

### Refonte U, étape T2 : retouches de la revue (04/12/2026)

Revue indépendante de T2, du lieu traduit avant l'écriture et de la catégorie `class`
(acceptée avec réserves ; le défaut de chaîne du planificateur est traité à part) :
- Le lieu de départ d'une activité est un usage de son lieu : `delete_place` le refuse comme
  pour `place_id` (il l'effaçait par `SET NULL`).
- L'avis « Horaire universitaire modifié » ne part que si les heures d'un cours changent (ou
  s'il est ajouté ou supprimé) : la synchronisation qui suit l'ajout d'un alias place les
  cours et résout la question sans l'annoncer comme un changement d'horaire (les instants
  sont comparés, pas leur texte). Un cours qui change seulement de lieu ou de titre n'est
  plus annoncé (le planning est recalculé).
- Les lieux de départ et d'arrivée d'une condition de trajet passent par la même traduction
  `_place` que les autres champs de lieu (identifiant, nom ou alias ; inconnu : erreur qui
  fait demander).
- Le compte rendu d'une création donne le nom du lieu de départ (« au départ de Chez Léa »),
  plus son identifiant.
- Une seule requête des occurrences d'une série de cours (`ActivityRow.in_series` : même
  flux, même UID), pour `update_event` d'un cours, `set_exam` et la synchronisation ; celle-ci
  lit en une requête la dernière occurrence de chaque série des occurrences ajoutées (au lieu
  de la série entière par occurrence). `update_event` lit la ligne une fois.
- Décisions de l'agent principal (questions non bloquantes posées à l'utilisateur) : un cours
  dont l'alias est inconnu ne coupe pas la chaîne (plan et question) ; une nouvelle
  occurrence iCal prend les champs de trajet de la dernière occurrence de sa série.
- Tests : `test_travel_fields` (lieu de départ en usage, compte rendu par le nom, lieux d'une
  condition de trajet traduits ou inconnus), `test_class_characterization` (alias ajouté :
  aucun avis d'horaire ; portée `series` d'un cours et propagation des trois champs de trajet
  aux occurrences ajoutées). Suite backend : 1097 réussis, 28 ignorés (contrat HA compris).

### Refonte U : lieu d'une salle par son code de bâtiment (04/12/2026)

Demande de l'utilisateur (04/12) : dans un lieu iCal comme « NiDeVinci.Vaughan », seule la
partie avant le premier point compte, la salle étant toujours dans le même bâtiment ; seuls les
lieux iCal sont coupés.
- La synchronisation réduit chaque salle de LOCATION (séparateurs `,` `;` retour à la ligne) à
  sa partie avant le premier point, sans doublon (`ics_repository.buildings`), avant la
  traduction habituelle `PlaceDirectory.resolve` : un bâtiment, ou plusieurs salles d'un même
  bâtiment, donnent le lieu de son alias ; deux bâtiments de lieux différents restent
  inconnus. La question d'un lieu inconnu porte sur ce texte réduit (« lieu indiqué :
  « NiDeVinci » ») : une question par bâtiment.
- Le catalogue traduit le texte tel quel (identifiant, nom, alias, liste de salles d'un même
  lieu), sans coupure ; `upsert_place` n'impose rien aux alias. Sa description et la consigne
  de Lia demandent, pour une salle de cours, le code de bâtiment en alias. Rien de propre à
  une université dans le code (pas de liste de bâtiments).
- Décisions de l'utilisateur (04/12, après deux versions intermédiaires) : pas de vérification
  des alias, pas de migration des alias existants. Un alias de salle complet déjà enregistré
  (« auditoire a.1 ») ne traduit donc plus les cours : la question est posée de nouveau pour
  le bâtiment. (Remplacé ensuite pour les alias : la migration 0033 supprime les alias de
  salle et donne le code de bâtiment de l'UMONS à leur lieu ; « Lot du 04/12, point 3 ».)
- Tests : `test_class_characterization` (une salle, deux salles d'un bâtiment, deux bâtiments
  ⇒ question, texte non coupé en conversation) ; alias des jeux d'essai passés au code de
  bâtiment (« auditoire a », textes de conversation « Auditoire A ») ; `test_decisions`,
  `test_residences` (question sur le bâtiment). Suite backend : 1098 réussis, 28 ignorés
  (contrat HA compris).

### Refonte U, étape H : interconnexion, éléments d'un service (04/12/2026)

Demande de l'utilisateur (01/12, formes adaptées au modèle unique) : tout élément créé par
l'API peut porter une source (« coach ») et un identifiant externe stable ; même source et même
identifiant : mise à jour, jamais de doublon, et suppression possible ; un entraînement se crée
avec sa durée, son ordre et son jour conseillé ; l'API reste documentée (OpenAPI) et stable.
- Règle produit (§2, §3, AGENTS.md) : la conversation reste l'interface métier de l'utilisateur ;
  les services autorisés par le jeton d'API écrivent les éléments de leur source par les mêmes
  opérations du catalogue (`/v1/operations`), avec les mêmes règles.
- `create_event` accepte `source` et `external_id` (ensemble) : l'activité devient l'élément
  `activity(source, source_ref)` de ce service (contrainte unique existante, 700 caractères).
  Renvoyé, il est mis à jour sur place (même identifiant) ; `outcome` dit ce qui s'est passé
  (`created`, `updated`, `unchanged`, `proposed`). `delete_event` (source, external_id)
  supprime l'élément par `domain.ops.delete_activity` (les conditions `{after}` qui le visent
  partent avec lui) ; inconnu ou déjà supprimé : `outcome: "absent"` (retouches de la revue).
- Un élément verrouillé, modifié par l'utilisateur, fait ou annulé n'est jamais écrasé : une
  version différente de la dernière reçue du service (`activity.received`, retouches de la
  revue) devient la proposition `coach_plan_change` (une par version), appliquée à l'accord
  par `upsert_from_source` (toutes ses colonnes, son jour et son heure conseillés, son ordre) ;
  supprimé par le service, il est gardé (`kept`) et l'utilisateur prévenu.
- Une activité flexible sans durée, ou une compétition sans départ (fixe, dans la fenêtre de
  son jour), arrive « à confirmer » (le champ incertain reste vide ; `confirm_activity`), et
  l'utilisateur en est prévenu (retouches de la revue). `suggested_day` (une date) : condition voulue souple du service sur ce
  jour de semaine ; `suggested_time` (HH:MM, avec le jour) : ces heures pour sa durée ;
  `after` : identifiants externes de ses éléments déjà envoyés, jamais avant leur fin
  (condition évitée stricte `{after: id}`). Conditions de source `coach`, remplacées à chaque
  envoi.
- Une seule écriture des éléments d'une source, `domain.ops.upsert_from_source` (avec
  `protected` et `suggested`) : l'API, le plan `.docx` du coach (`sync.coach_import`), les
  lignes d'un e-mail (`ai.apply`) et l'accord d'une proposition (`planning.proposals`) la
  partagent ; `coach_day`, `_protected`, `_json_value`, `coach_conditions`, l'insertion
  `ON CONFLICT DO NOTHING` des e-mails et la liste `COACH_FIELDS` disparaissent.
- OpenAPI : `GET /v1/openapi.json`, derrière le jeton (`/openapi.json` reste absent) : le
  schéma natif de FastAPI, chaque opération du catalogue y ayant son chemin
  `/v1/operations/<nom>` et son schéma d'entrée (`api.assistant.document_operations`).
- Décisions prises seul : nom de la suppression `delete_event` (famille des événements) ;
  `source` `ical` refusée (les cours ne viennent que de la synchronisation) ; un élément de
  service est une seule activité, jamais verrouillée par le service (ni `rrule`, ni `per`, ni
  `locked`) ; `after` inconnu : erreur (le service envoie dans l'ordre) ; la semaine d'un plan `.docx` commence au lundi même un jour plus tard (fenêtre stable : un
  plan renvoyé en cours de semaine ne compte plus les séances inchangées comme mises à jour) ;
  titre de proposition « « coach » a modifié « … » » ; heure conseillée en `HH:MM` (comme les
  plages des conditions) plutôt qu'au format `time`.
- Suites possibles, non faites (demande du 01/12) : un jeton nommé par service, révocable seul ;
  des webhooks sortants.
- Tests : `test_services` (par l'API HTTP : création, mise à jour sans doublon, inchangé,
  suppression avec ses conditions `{after}`, ordre et jour et heure conseillés par
  identifiants externes, durée inconnue ⇒ à confirmer, `ical` refusée, élément modifié par
  l'utilisateur ⇒ une proposition par version, accord, suppression gardée et signalée),
  `test_api` (OpenAPI servi derrière le jeton seulement, chaque opération avec son entrée),
  `test_coach_import` (caractérisation écrite avant le chemin commun : séances protégées
  jamais écrasées ni retirées, proposition et son contenu ; et, comportement nouveau de H et
  non caractérisation, un plan renvoyé plus tard dans la semaine ne met rien à jour, la
  fenêtre d'une séance partant du lundi) ; `delete_event` ajouté aux listes des opérations
  (`test_assistant`, `test_assistant_characterization`). Mesures (`H-base` → `H-apres`) :
  application +396/−176 lignes, 851 fonctions (+4), complexité cognitive totale 4 340 →
  4 375 ; `apply_weekly_plan` 27 → 20, `upsert_from_source` 17 (nouvelle), `create_event`
  24 → 26, `_event_times` 20 → 23. Suite backend : 1101 réussis, 28 ignorés (contrat HA
  compris). Pas de banc (le solveur ne change pas).

### Refonte U, étape H : retouches de la revue (04/12/2026)

Revue indépendante de H ; décisions de l'agent principal (questions non bloquantes posées à
l'utilisateur) :
- Seul un changement du service est proposé : `activity.received` garde la dernière version
  reçue d'un élément (ses colonnes, son jour et son heure conseillés, son ordre ; migration
  0030). Un élément protégé reçu de nouveau dans la même version ne donne rien (`unchanged`),
  dans une autre version une proposition ; un élément non protégé est mis à jour et sa version
  gardée. Avant, la version était comparée aux colonnes : une course confirmée par
  l'utilisateur, ou toute colonne qu'il avait changée, donnait une proposition à chaque renvoi
  inchangé, et l'accepter remettait la course « à confirmer » sans son heure.
- Migration 0030 : colonne `received` nullable, NULL partout (la version reçue avant n'est pas
  connue : les colonnes portent les changements de l'utilisateur, le jour et l'ordre sont des
  conditions). Au premier renvoi, un élément protégé sans version gardée est comparé à ses
  colonnes comme avant (une proposition si elles diffèrent, une seule fois), puis à la version
  gardée. Cette branche peut partir quand plus aucun élément antérieur à 0030 ne peut être
  renvoyé (les semaines de plan déjà passées). Une proposition antérieure, sans ordre, l'efface
  à l'accord ; le renvoi suivant du plan le réécrit.
- L'accord d'une proposition `coach_plan_change` lève la protection (plus modifié par
  l'utilisateur, déverrouillé, un élément annulé rétabli) puis écrit la version par
  `upsert_from_source`, ordre `{after}` compris : un seul chemin d'écriture.
- Un élément « à confirmer » reçu par l'API (créé ou mis à jour) est signalé par la même
  notification que le plan `.docx` (« Séances à confirmer », `domain.ops.ask_to_confirm`).
- Une compétition d'un service sans heure de départ est créée « à confirmer » dans la fenêtre
  donnée (le jour : `window_start` `<jour>T00:00`, `window_end` le lendemain), comme l'ancien
  import la créait, et signalée ; avec départ et durée (ou fin), elle est fixe tout de suite.
  Forme envoyée par coachbox (`coach.element`) ; un départ sans durée ni fin reste refusé (le
  service envoie la fenêtre). Hors services, rien ne change.
- Supprimer un élément inconnu ou déjà supprimé réussit sans effet (`outcome: "absent"`).
- La limite « un service n'écrit que les éléments de sa source » est vérifiée pour un service
  qui a son propre jeton (08/12, §2) ; avec le jeton commun, elle reste une convention de
  confiance jusqu'à son retrait.
- Synchronisation iCal : la dernière occurrence de chaque série est lue avec une condition par
  série (préfixes dédupliqués), plus une par occurrence ajoutée ; la réponse d'examen d'une
  occurrence ajoutée vient de l'occurrence enregistrée qui commence le plus tard (§6).
- Simplifications : `PROTECTED_STATUSES` en ligne ; `_effect` reçoit toujours la session.
  `body.external_id is None` reste dans `_put` : sans lui, mypy ne restreint pas le type de
  l'identifiant passé à `upsert_from_source` (`_check_source` garantit déjà la paire).
- Décisions sans changement : coupure au premier point de toute LOCATION iCal (demande de
  l'utilisateur ; une adresse « Av. … » serait coupée, accepté : les lieux iCal de l'UMONS sont
  des codes) ; champs de service visibles par Gemini ; concurrence de deux envois.
- Tests : `test_coach_import` (course confirmée renvoyée inchangée : aucune proposition, puis
  une seule pour une version changée renvoyée deux fois ; élément d'avant 0030 comparé une fois
  à ses colonnes) ; `test_services` (élément confirmé renvoyé inchangé, accord qui écrit
  l'ordre, accord sans jour conseillé, élément verrouillé, fait ou annulé gardé, tâche d'un
  service et notification « à confirmer », événement fixe et compétition dont le corps exact
  de coachbox, refus de `_check_source`, suppression d'un élément absent) ; migration 0030
  (`test_migration_data`). Mesures (`H-apres` → `H-fix`) : +38 lignes d'application, 854
  fonctions (+3), complexité cognitive totale 4 375 → 4 378 ; `_apply_coach_change` 11 → 7,
  `upsert_from_source` 17 → 17, `_event_times` 23 → 27, `create_event` 26 → 28. Suite
  backend : 1119 réussis, 28 ignorés (contrat HA compris).

### Correctif de chaîne : départ depuis la base et bascule de résidence (04/12/2026)

Deux défauts antérieurs donnaient des plans refusés par le validateur (banc `lieux` s5 invalide
par intermittence, selon la solution trouvée).
- **Départ depuis la base avant d'y être** : quand la base change (début d'un lieu prévu, bascule
  de résidence) peu avant l'événement suivant, la partie de chaîne qui part de la nouvelle base
  (`_origin`) n'avait pas d'heure minimale. Son trajet partait avant le changement ; l'étendue
  de la partie couvrait alors l'instant du changement et `_base_changes` omettait le trajet
  vers la nouvelle base (« journey Ami -> Club leaves friend but the user is at campus »). Même
  défaut après un cours en « retour non », pour le premier trajet du plan (publié complet à
  tort) et, dans le modèle, pour une activité (`_Network.arrive`, `leave`, `resume`).
- **Bascule de résidence à heure donnée** : le trajet de bascule part à cette heure et arrive
  plus tard ; le trajet suivant, parti de la nouvelle résidence dès l'heure de bascule, le
  chevauchait (« journeys overlap: Maman -> Papa / Papa -> Club »).
- Règle unique (`engine._since`) : un trajet qui part de la base déclarée attend que
  l'utilisateur y soit, quand le dernier changement de base est postérieur à maintenant et à
  l'heure où il est libre. Pour un lieu prévu qui commence, c'est l'instant du changement (le
  trajet de changement y arrive). Sinon (fin d'un lieu prévu, résidence suivante), c'est
  l'arrivée de ce trajet, calculée par la fonction qui le produit (`engine._move`, partagée avec
  `_base_changes`). La chaîne (`route_outings`, via `_start`) et le modèle (`_Network._into`,
  premier trajet par `_start`) l'appliquent. Un départ depuis un lieu propre (« départ
  depuis ») n'est pas concerné.
- Couverture d'un changement (`_base_changes`) : une partie le couvre si elle a commencé
  strictement avant et n'est pas finie. Son étendue commence à son premier trajet ou juste avant
  son premier événement, là où `_origin` place l'utilisateur. Un événement au début exact d'un
  changement reste donc un arrêt de la chaîne, comme avant. Une partie qui part de la nouvelle
  base ne couvre jamais son changement : le trajet de changement est fait.
- Chaque partie de la chaîne part une fois la précédente finie, son dernier trajet arrivé
  (`_start`). Avant, après un changement de base pendant un cours, le trajet suivant pouvait
  partir de la nouvelle base avant l'arrivée du retour du cours. Les trajets fixes se
  chevauchaient et le modèle n'avait pas de solution (`no_solution`). Le départ attend aussi la
  fin des événements commencés avant, comme pour un aller propre. Cela ne change rien hors
  engagements qui se chevauchent.
- Simplifications : `_start` calcule le début d'une partie en un seul endroit (branche par
  défaut et aller propre, un seul appel à `first_origin`) ; `_move` remplace les deux appels de
  `_base_changes` ; `_Network._into` part par défaut de la base (les quatre appels avec
  `_origin` retirés) ; le cas commun de `_Network.link` est `resume` (mis en cache par activité
  et début ; la clé artificielle de `_links` est retirée) ; `_Network._chain` ne répète plus
  `back and` ; `validate_journeys` remplace son 7-uplet par `_Step` (le lieu inconnu devient
  « départ de n'importe où, lieu inconnu ensuite »). Complexité cognitive (complexipy) :
  `route_outings` 83 → 57 (plus `_start` 7, `_since` 3, `_move` 3), `_base_changes` 19 → 15,
  `_Network.link` 14 → 9, `_Network._chain` 5 → 3, `validate_journeys` 21 → 20.
- Coût mesuré : `_since` est appelé environ 3 500 fois par calcul (`lieux`, `acces` s5),
  0,15 s au total dont 0,09 s pour `_move`, sur un budget de 30 s ; pas de cache par instant de
  changement.
- Banc réduit (graines 0, 1, 2, budget 30 s, un passage, même configuration que T2b) : 27
  calculs, 27 publiés, 0 invalide, 0 sans solution, 0 activité non placée ; temps p50/p95/max
  30,3/30,5/30,6 s comme T2b. Seul écart : `fenetres-larges` (aucun trajet, donc hors de ce
  correctif) 80 minutes non planifiées en moyenne contre 40 (s0 60, s2 180), variance connue
  du solveur sur cette famille. Rejeux ciblés de `lieux` s5 (budget 30 s) : 12 rejeux du
  correctif, 0 invalide, 11 complets, 1 partiel (150 minutes d'étude non planifiées) ; 6
  rejeux de d9930c8 dans les mêmes conditions, 1 invalide (ce défaut), 4 complets, 1 partiel
  (90 minutes). Temps p50 30,4 à 30,5 s dans les deux cas. La référence du correctif est
  d9930c8 : l'écart de la famille `lieu-inconnu` avec T2b (s5 complet, 25 requêtes, contre
  partiel, 21) vient de b8396ee (cours à salle inconnue désormais sans lieu), pas du correctif.
- Effet observable : quand l'utilisateur se trouve déjà à la nouvelle base par coïncidence
  (soirée chez l'ami la veille, lieu prévu chez l'ami dès 10:00, rendez-vous au club à
  10:15), le trajet attend lui aussi 10:00 : rendez-vous impossible, plan partiel, là où
  d9930c8 publiait un plan complet valide par hasard (son trajet partait avant le changement,
  depuis là où l'utilisateur était). Le modèle ne connaît pas cette coïncidence : rendez-vous
  à 10:45, le trajet de changement depuis la résidence apparaît avant comme après. Continuer
  la chaîne dans ce cas serait une règle nouvelle de `leaving` et des liens du solveur.
- Laissé alors (défaut antérieur, décision prise à la revue) : un engagement qui commence
  pendant le trajet de bascule lui-même (bascule à 10:00, trajet jusqu'à 10:30, rendez-vous à
  10:15, au club ou chez Papa) restait invalide (« journey Maman -> Papa overlaps RDV »), avant
  comme après ce correctif ; au premier trajet du plan, d9930c8 publiait un plan « complet »
  faux et 1f72b60 un plan invalide. Corrigé par les retouches (section suivante).
- Tests : `test_a_journey_from_a_new_planned_location_leaves_once_the_user_is_there` (cours la
  veille, retour non le matin, premier trajet du plan),
  `test_a_journey_from_a_new_residence_leaves_once_the_user_is_there` (rendez-vous à 10:45,
  10:59, 11:15 ; retour non le matin ; bascule pendant un cours),
  `test_an_activity_from_a_new_base_leaves_once_the_user_is_there` (modèle), rouges sur
  d9930c8 (invalides, ou `no_solution` pour la bascule pendant un cours) ; les tests de D1
  (`…starting_with_the_next_event_does_not_cut_the_chain`) et de 6c
  (`test_the_way_from_a_new_base_leaves_once_there`) inchangés.

### Correctif de chaîne : retouches de la revue, aucun plan invalide (04/12/2026)

Revue de 1f72b60 (fusionné dans integ, ae9093c) : une régression, deux décisions de l'agent
principal, des défauts antérieurs relevés par le fuzz différentiel du relecteur. Règle
absolue : un plan n'est jamais invalide ; un trajet impossible ou un conflit est signalé.
- **Régression** : un changement de base sans changement de lieu (lieu prévu à la
  résidence, deux lieux prévus de suite au même endroit, lieu prévu chez Papa qui finit
  pendant sa semaine) n'a pas de trajet, mais `_since` faisait attendre le trajet suivant
  jusqu'à lui (rendez-vous au club à 22:15 après un lieu prévu à la maison jusqu'à 22:00 :
  complet sur d9930c8, partiel sur 1f72b60 ; le modèle en héritait). `_since` passe ces
  changements (`_move` rend None : même lieu) et attend le précédent, borné par maintenant et
  la fin de la partie précédente. B1, M1 et un lieu prévu qui commence ailleurs inchangés.
- **Engagement pendant le trajet d'un changement** (décision) : la règle du §7 « un
  changement de base pendant un engagement est rejoint juste après celui-ci » s'étend à la
  durée du trajet de changement. Un trajet hors chaîne (`_base_changes`) qui ne peut pas
  arriver avant le début de la partie suivante, ou le trajet vers la nouvelle base après un
  engagement qui ne peut pas arriver avant le début du suivant, ne se fait pas : le
  changement est fait à la fin de cet engagement (`_defer`), l'utilisateur y va depuis
  l'ancienne base (ou l'engagement) et rejoint la nouvelle base juste après (`leaving`,
  inchangé). Une seule règle pour la chaîne et le modèle : la chaîne des engagements la
  détecte (`Outings.later`), `planner._circuit` recalcule avec les changements ainsi faits
  (`engine.joined` : fin de lieu prévu ou heure de bascule déplacées ; chaque report est plus
  tardif, la boucle s'arrête) et tout le calcul (modèle, publication, validateur) planifie
  avec ces données. `Alternation.index_at` accepte une heure de bascule reportée au lendemain
  (engagement fini après minuit). Premier trajet du plan compris : depuis la résidence, Papa
  rejoint après le rendez-vous (d9930c8 : « complet » faux ; 1f72b60 : invalide).
- **Départ depuis un autre lieu** (décision) : il attend aussi l'arrivée du trajet de
  changement (`_start`, `_Network._into` appliquent `_since` dans tous les cas ; sonde 4 :
  « journeys overlap: Maman -> Papa / Campus -> Club » corrigé, rendez-vous impossible
  signalé).
- **Un seul changement par instant** : « arriver ou partir à un changement » était calculé
  deux fois (`_base_changes` par sa liste, `_since` par l'ancre). `_move(data, instant, legs)`
  décide seul par `_change_anchor` (un lieu prévu qui commence prime : arriver à son début),
  `_base_changes` dédoublonne les instants (`_changes`, `_switches`) et `_leaves_from` ne
  repart pas de la fin d'un lieu prévu quand un autre commence au même instant. Deux lieux
  prévus de suite à deux endroits : un trajet de l'un à l'autre au lieu de deux (« stay-in »
  et « stay-out »), et l'événement suivant part du second.
- **Défauts antérieurs corrigés** (fuzz), sans règle métier nouvelle :
  - deux changements à moins d'un trajet (bascule 10:00 puis lieu prévu 10:30 ; fin de lieu
    prévu à 13:00 puis lieu prévu chez Papa à 13:45, trajet parti à 13:15) : faits ensemble,
    de l'ancienne base à la dernière (même règle, `_defer` vers le changement suivant) ;
  - trajet impossible sans durée (deux engagements bout à bout en deux lieux, ou départ après
    le début de l'événement) : écarté du validateur, la position restait celle d'avant. Le
    validateur reçoit les instants où la position devient inconnue (`validate_journeys`,
    paramètre `unknown`) : début d'une base inconnue, engagement rejoint d'un lieu inconnu,
    trajet impossible quelle que soit sa durée (son début, ou le début de l'événement qu'il
    n'atteint pas). `Leg.feasible` est retiré : seuls les trajets routés sont des `Leg` ;
  - jour de bascule sans heure connue avec un lieu prévu ce jour-là : la base inconnue de ce
    jour (déjà dans `unknown_base`) rend la position inconnue pour le validateur ;
  - lieux prévus qui se chevauchent : leur période commune est une base inconnue
    (`unknown_base`, §7 : « seule la période concernée est incertaine ») ;
  - « départ depuis » le lieu même de l'événement : pas de trajet, l'utilisateur y est par
    ses propres moyens (arrêt sans continuité exigée) ;
  - deux engagements simultanés (conflit, `find_conflicts`) : la chaîne les suit sans arrêt
    entre eux, un seul trajet vers la nouvelle base, ancres uniques (l'index unique de
    `plan_item.anchor` refuserait sinon la publication). Le test qui exigeait un plan invalide
    dans ce cas (`test_a_repeated_anchor_only_comes_with_a_plan_the_validator_refuses`) exige
    maintenant un plan publié aux ancres uniques et le conflit signalé
    (`test_commitments_at_once_around_a_change_of_base_keep_one_journey_per_anchor`). Le
    validateur traite la position comme inconnue pendant un conflit et à sa fin, et un arrêt
    en « retour non » laisse l'utilisateur sur place tant qu'un autre au même lieu continue ;
  - à la publication, la fin d'un lieu prévu servait de point de départ à chaque partie
    suivante (activité placée juste après, puis un dîner le soir parti du lieu prévu quitté) :
    chaque fin de lieu prévu sert une fois.
- Effet observable : deux engagements simultanés en deux lieux donnent un plan partiel (le
  trajet entre eux est impossible et signalé) là où la chaîne en tirait parfois un plan
  complet ; un entraînement « à la résidence » n'est plus placé pendant deux lieux prévus qui
  se chevauchent.
- Fuzz différentiel (`tests/test_chain_fuzz.py`, tirages du relecteur, budget 2 s, routage
  factice de 30 min) : ae9093c, 35 invalides et 1 sans solution sur 400 graines de chaîne
  fixe, 15 invalides et 2 sans solution sur 150 avec activités ; maintenant 0 invalide,
  0 sans solution, 0 ancre répétée (400 : 160 complets, 240 partiels ; 150 : 47 complets, 103
  partiels). Ce « 0 invalide » ne valait que pour ces tirages : le fuzz étendu de la revue
  suivante trouvait 98 plans invalides sur 4000 graines et des plans faux publiés complets
  (section suivante). Statuts changés hors invalides : 1 complet devenu partiel (graine 261, deux
  engagements simultanés en deux lieux), 2 partiels devenus complets. 22 s par variante ;
  trois passages de la variante avec activités, stables.
- Test instable `test_located_splittable_task_gets_several_sessions` : il exigeait au moins
  un trajet ancré à une séance de la tâche au campus. Avec un budget de 2 s, le solveur rend
  une solution complète et valide sans aucun trajet vers elles (séances après les cours du
  lundi, mardi 08:00 avec l'utilisateur resté au campus) : un optimum ex æquo parmi
  d'autres, rendu selon la charge. Le test vérifie la règle (ancres des trajets de la tâche
  propres à ses séances, plan complet donc validé), pas une solution.
- Banc réduit (graines 0, 1, 2, budget 30 s, un passage, machine libre) : 27 calculs, 27
  publiés, 0 invalide, 0 sans solution, 24 tout placés ; temps p50/p95/max 24,1/30,5/30,7 s
  (correctif : 30,3/30,5/30,6). Écarts du solveur, sans lien avec ces retouches (aucun report
  ni base inconnue sur ces instances, vérifié par une sonde) : `acces` s5 60 minutes non
  planifiées, `fenetres-larges` 90 en moyenne ; un passage du même code lancé en partie
  pendant la suite de tests donnait 27 publiés, 0 invalide, 25 tout placés, `acces` complet et
  `fenetres-larges` 80 comme le correctif. Rejeux `lieux` s5 (budget 30 s) : 12 rejeux,
  0 invalide, 10 complets, 2 partiels (150 et 120 minutes d'étude non planifiées) ; 6 rejeux
  de ae9093c dans les mêmes conditions, 6 complets ; 1f72b60 : 11 complets sur 12 ; d9930c8 :
  4 complets sur 6 et 1 invalide. Cette instance ne déclenche ni report ni base inconnue :
  variance du solveur à budget fixe.
- Bilan : application +252/−133 lignes (SLOC radon des quatre modules 2 033 → 2 103), tests
  +253 (dix tests du moteur rouges sur ae9093c, le fuzz, deux tests adaptés), documentation
  +120. Complexité cognitive (complexipy) : `route_outings` 57 → 55, `_base_changes` 15 → 18
  (porte tous les reports), `_since` 3 → 5, `_start` 7 → 6, `_move` 3 → 4, `_validate`
  9 → 10, `validate_journeys` 20 → 21, `_Network._into` 4 → 5, `Alternation.index_at` 3 → 4 ;
  `_unknown_bases` 7 (sortie de `route_outings`), `_switches` 6 (sortie de `_base_changes`),
  `joined` 3, `planner._circuit` 0 → 3, `_changes` 1, `_defer` 0 ; `_leaves_before` essayée
  puis intégrée. Totaux : moteur 198 → 219, planificateur 247 → 251, validateur 90 → 91,
  localisation 30 → 31. Le surcroît vient des règles nouvelles (reports, changements faits
  ensemble, base inconnue des lieux prévus simultanés) ; `Leg.feasible` et le second calcul
  « arriver ou partir » sont retirés.

### Refonte U, étape G : simplification finale (04/12/2026)

Réalisé : un seul modèle, restes de l'étape 9b, une partie de la complexité. Les défauts
reportés des revues (sonde `stayin.py`, borne d'arrêt, P1 et retour tardif d'une activité
insérée, retour impossible sans durée) et les défauts de fonction de `planner._Legs` (marge
et trajet maximal) passent à la reprise de la chaîne (`engine.py`, `planner.py`,
`validate.py` gelés pendant cette étape) : leurs tests et correctifs écrits ici sont mis de
côté pour elle.
- **Un seul modèle** (demande de l'utilisateur, 01/12) : `PlanningProblem.travel` est
  obligatoire. Les branches sans réseau du solveur (contraintes de trajet, débuts candidats,
  démarrage glouton, paramètres CP-SAT) sont retirées, avec `_Builder.hint` et les
  paramètres `hint` et `warm_start` de `solve`, sans appelant hors du banc. Les tests du
  solveur passent par un réseau factice sans activité située (`test_scheduler_travel.still`) :
  chaque règle garde son test, la domination du placement comprise. Le banc
  `benchmarks/scheduler_bench.py` est supprimé ; ses cas de replanification (engagement
  nouveau, fenêtres disjointes, activité ajoutée à un plan publié) deviennent
  `test_a_published_plan_replanned_after_a_change_stays_valid_and_complete`. Tests :
  `test_scheduler` 51 → 54, `test_scheduler_travel` 6, `test_validate` 20 ; suite complète
  1 133 → 1 136 réussis (28 ignorés). Couverture (lignes et branches, suite complète) :
  `scheduler/solver.py` 97 % → 99 % (980 → 962 instructions, 19 → 9 manquées), `scheduler/`
  et `planning/` 97 % → 98 % ; les autres fichiers inchangés (`model.py` 93 %,
  `validate.py` 96 %, `engine.py` 99 %, `planner.py` 98 %, `service.py` 99 %). Au terme de
  l'étape : `solver.py` 921 instructions, 6 manquées (99 %), `scheduler/` et `planning/`
  98 % ; suite complète 1 136 réussis, 28 ignorés.
- **Restes de 9b** :
  - `get_setting` sans défaut en ligne (`SETTING_DEFAULTS` seul) ;
  - constantes MOTIS dans `motis.py` (`DIRECT_SECONDS`, un seul délai d'attente : celui de
    la production, 30 s) ;
  - `check_departure` reçoit la marge (plus de défaut `BUFFER`) ;
  - les 5 min du prochain départ du résumé sont `LEAVE_NOW_WINDOW` ;
  - code mort : `TravelProfile.reserve` (tests seulement), `ServiceAlert.cause` ;
  - bornes de saisie (décision 11) : voir §4 ; RRULE bornée par sa colonne (la borne de 400
    laissait passer 350 caractères qu'un rappel, colonne de 300, refusait en base) ; le test
    qui exigeait le refus d'une tolérance de 45 min exige son acceptation (et le refus d'une
    valeur négative).
- **Complexité**, sans changement du modèle : les contraintes et l'objectif CP-SAT sont
  identiques avant et après (empreinte du texte du modèle sur les 78 modèles des tests du
  planificateur et 80 tirages du fuzz de chaîne), les indications de départ aussi sur ces
  cas. Hors de ces cas, la revue a trouvé une différence : une condition préférée hors de la
  fenêtre de la demande ne donnait aucune indication à ses séances avant G ; depuis que la
  fenêtre est appliquée au temps libre, le démarrage glouton les place dans la fenêtre, hors
  de la condition (même solution dans la sonde de la revue). Fonctions traitées (complexité
  cyclomatique, radon ; somme réelle : fonctions internes et fonctions extraites comprises) :
  - `solver._Builder._warm_study` 45 → 25, plus `_published_hints` 16 et `_families` 2
    (somme 43) : la fenêtre de la demande (début, échéance) est appliquée une fois à son temps
    libre dans `_add_demand` (14 → 12), quatre conditions du démarrage glouton en moins ;
    `Counter` pour les jours d'une demande ; `_families` partagé avec `_add_stability`
    (12 → 11) ;
  - `_travel_hints` 34 → 18, mais 36 → 37 en somme réelle (fonctions internes `spans` 2 et
    `fit` 17) ; `_way` 36 → 31, plus `_fixed_way` 3 (somme 34) ; `_candidates` 14 → 12 (cache
    sans second appel retiré) ; `solve` 30 → 27 et `build` 13 → 12 (branches sans réseau) ;
  - `service.build_input` 48 → 27, mais 52 en somme réelle (`_flexible` 23, `_commitment`
    2) ; `replan` 36 → 30, mais 38 en somme réelle (`_news` 5, `_notify_deadlines` 3).

  Les découpages de `build_input`, `replan` et `_travel_hints` déplaçaient la complexité sans
  la réduire : annulés à l'étape G2 (ci-dessous). Mesures `metrics` (`avant-G` à 6b14378,
  `apres-G` à 337167f, arbres propres) : fonctions au-dessus de 10 : 137 → 139 (122 après
  6e) : les découpages laissent deux fonctions de plus au-dessus du seuil ; complexité
  maximale 48 → 43, mais 43 est une migration (`0027_one_activity.downgrade`) : dans le code
  applicatif, fonctions internes comprises, 48 (`build_input`) → 47
  (`engine.route_outings`, 22 + 25 de fonctions internes, inchangée) ; complexité cognitive totale
  4 384 → 4 306 (`solver.py` 402 → 341, `service.py` 154 → 144) ; SLOC 20 256 → 20 211 ;
  code mort signalé 24 → 22 ; contrats d'import 6/6. Le reste des fonctions au-dessus de 10
  (catalogue, transport, migrations, chaîne gelée) n'est pas traité.
- Banc réduit (graines 0, 1, 2, budget 30 s, un passage, `G`) : 27 calculs, 27 publiés,
  0 invalide, 0 sans solution, 25 tout placés, 0 activité non placée, 9 minutes non
  planifiées en moyenne globale (`fenetres-larges` 80 : s0 60, s2 180) ; temps p50/p95/max
  26,5/30,6/31,5 s. T2b : 26 tout placés, 4 minutes (`fenetres-larges` 40),
  30,3/30,5/30,6 s ; dernier banc de la chaîne (CHAIN2b) : 24 tout placés, 12 minutes
  (`fenetres-larges` 90), 24,1/30,5/30,7 s. Le modèle étant identique, les écarts de
  `fenetres-larges` sont la variance connue du solveur. Le maximum (`epingles` s5-k8,
  31,5 s) : rejoué deux fois (`G-epingles`), 30,4 s et 0 minute non planifiée sur la machine
  libre (T2b 30,5 s), 32,8 s avec une activité non placée pendant une suite de tests
  lancée en parallèle (passage écarté).
- Décisions prises seul : `LEAVE_NOW_WINDOW` sert aussi au résumé (même valeur, même sens :
  un départ à moins de 5 min de maintenant est le départ courant) ; horizon au plus
  `CALENDAR_FUTURE` (60 jours, au lieu de 42) ; séances d'une minute à une journée (au lieu
  de 15 à 240 min) ; limites de marche de la recherche gardées (60, 60, 360 min : plafonds
  par défaut de la configuration de MOTIS v2.11.4, vérifiés à la revue, voir §4).

### Refonte U, étape M2 : e-mails du coach hors de Tempo (04/12/2026)

Demande de l'utilisateur (01/12) : Tempo ne lit plus les e-mails du coach ; le service
indépendant coachbox (dépôt séparé, étape M1) les lit et écrit les séances par l'API de
l'étape H. Tempo n'est qu'un de ses destinataires.
- Retirés : `sync/training_mail.py` (IMAP, verdict d'authentification, analyse du texte et des
  pièces jointes), `sync/coach_plan.py` (lecteur `.docx` à règles), `sync/coach_import.py`
  (plan de la semaine écrit par `upsert_from_source` : l'API garde ce chemin commun),
  `ai/text_parser.py` et `ai/apply.py` (lignes d'un e-mail), l'interprète LLM des e-mails de
  `ai/llm.py` (`GeminiInterpreter`, `Extraction`, `MAX_INPUT_CHARS`), le job `training_mail`
  du worker, `MAIL_LOOKBACK`, les réglages `TEMPO_TRAINING_IMAP_*`,
  `TEMPO_TRAINING_ALLOWED_SENDER`, `TEMPO_TRAINING_AUTHSERV_ID`, le secret
  `tempo_training_imap_password` et la dépendance `python-docx` (avec `lxml`). Le worker n'a
  plus de réglage LLM (`WorkerSettings` ne dérive plus de `LlmSettings`) : la pile ne lui
  donne plus ni `TEMPO_VERTEX_PROJECT_ID` ni `tempo_gcp_credentials`.
- Propositions : restent `coach_plan_change` (changement d'un service sur un élément
  protégé) et les demandes de la conversation. Partent `training_import` (contenu interprété
  d'un e-mail), `coach_plan` (plan dont la semaine était à préciser), l'argument `week_start`
  de `decide_proposal` et la question liée à une proposition (clé `proposal:<id>`, close à la
  décision ; `resolve_absent` ne l'exclut plus). `decide` n'a plus de table de traitements :
  hors conversation, accepter applique `coach_plan_change`.
- `domain.ops.upsert_from_source` ne compare plus aux colonnes un élément protégé reçu avant
  0030 (retouches de H : « cette branche peut partir quand plus aucun élément antérieur à 0030
  ne peut être renvoyé ») : seul l'import de Tempo renvoyait ces éléments ; un élément sans
  version gardée donne une proposition s'il est renvoyé.
- Contrat d'import « La conversation ne dépend pas de Gemini » : plus d'exception pour les
  imports indirects (elle ne servait qu'au chemin `planning` → `ai.apply` des e-mails) ; la
  conversation et ses demandes n'atteignent `ai` ni le SDK Google, même indirectement.
- Données (migration 0031, données seulement) : les propositions `coach_plan` et
  `training_import` encore en attente deviennent obsolètes (comme 0019) et leurs questions sont
  closes ; la ligne `training_mail` de `job_run` (listée par `get_sources_status`) et le
  réglage `training_mail_seen` sont supprimés ; la descente ne rétablit rien. Les éléments déjà
  importés gardent leur source (`coach_plan` : `<lundi>:<jour>`, `email` :
  `<empreinte>#<n>`, `email_llm`) : coachbox envoie `coach` avec `<Message-ID>#<n>`, aucun
  identifiant ne coïncide, une réécriture de la source n'éviterait donc aucun doublon et n'est
  pas faite. Transition (README, « Passage à coachbox ») : Tempo mis à jour d'abord, coachbox
  ensuite avec `COACHBOX_SINCE` à l'heure de ce déploiement (coachbox 472d8ec : un e-mail
  envoyé avant n'est jamais lu), donc sans doublon ; un e-mail arrivé dans la demi-heure avant
  le déploiement de Tempo est à vérifier dans la boîte (l'ancien worker la lisait toutes les
  30 minutes). Limite : une correction ou une annulation du coach envoyée après la bascule sur
  une séance importée par l'ancien Tempo (`coach_plan`, `email`) crée une séance `coach` en
  double ou n'annule rien : nettoyage à la main dans la conversation.
- Déploiement (`deploy/stack.yml`) : service `coachbox` (image
  `ghcr.io/mtx26/coachbox:${COACHBOX_VERSION}`, durci, une réplique, réseau `egress` où il
  joint `http://api:8000`, volume nommé `coachbox-state` sur `/state`) ; variables
  `COACHBOX_*` (dont `COACHBOX_SINCE`, obligatoire) ; secrets `coachbox_imap_password`
  (ancien `tempo_training_imap_password`), `tempo_api_token` monté comme `coachbox_tempo_token`, `tempo_gcp_credentials` comme
  `coachbox_gcp_credentials`. Scripts de secrets : `coachbox_imap_password` remplace l'ancien
  nom (le compte affiché ne compte que les huit secrets de la pile). Aucun déploiement.
- Textes : description de `get_sources_status` sans « coach e-mails » ; consigne de Lia :
  « propositions du coach » (sans « et des e-mails ») ; rôle `integrations` et skill
  `tempo-integrations` : services connectés au lieu de l'ingestion des e-mails.
- Décisions prises seul : aucune migration de la source des éléments déjà importés (aucun
  doublon évité, historique intact) ; suppression de la ligne `job_run` et du réglage des
  e-mails lus (sinon un job figé resterait listé) ; retrait de la branche « avant 0030 » et de
  l'exception du contrat d'import (mécanismes devenus sans usage) ; test « sans Gemini »
  gardé dans `test_without_gemini.py` (ancien `test_interpret_and_mail.py`) ; la panne réelle
  du jeton Vertex AI est vérifiée sur l'adaptateur de la conversation (`test_llm.py`) au lieu
  de l'interprète ; le changement protégé approuvé en conversation (`test_review_gaps`) part
  d'un élément envoyé par l'API au lieu d'un plan `.docx`.
- Tests retirés avec leur code : `test_coach_plan`, `test_text_parser`, `test_worker_mail`,
  `test_coach_import`, `test_imap_live`, la lecture des e-mails de `test_interpret_and_mail`,
  les interprètes de `test_llm`, la semaine d'un plan donnée en conversation
  (`test_assistant_characterization`), les consignes cachées dans un e-mail
  (`test_catalog_characterization`), le jour d'une ligne d'e-mail (`test_domain_rules`), la
  question liée à une proposition (`test_decisions`), les bornes d'un contenu importé
  (`test_input_bounds`) ; `docx_fixtures.py`. Ajouté : contrôle de 0031 dans
  `test_migration_data` (montée, lectures et descente).
- Bilan (commit de l'étape, sans ce compte rendu) : application +84/−1 454 lignes, tests
  +167/−1 222, configuration et déploiement +37/−61 (dont `uv.lock` −41), documentation
  +136/−97. Mesures `metrics` (`M-avant` à 921a7cc, `M-apres` au commit, arbres propres) :
  fichiers 95 → 91, SLOC 20 211 → 19 096, fonctions 867 → 816, complexité cognitive totale
  4 306 → 4 039 (au-dessus de 15 : 69 → 64), fonctions au-dessus de 10 : 139 → 131, modules
  64 → 59, arêtes entre paquets 70 → 59, imports internes 241 → 210, code mort signalé
  22 → 18 (les quatre de `training_mail.py`), contrats d'import 6/6 ; `proposals.decide`
  24 → 23 (cognitive 28 → 25), `upsert_from_source` 19 → 16, `decide_request` 11 → 9,
  `worker.tick` 9 → 7. Suite backend (Ruff, mypy, pytest sur PostgreSQL 16, contrat HA
  compris) : 1 057 réussis, 25 ignorés (avant : 1 136 et 28 ; partis : 79 tests des e-mails
  et les 3 tests IMAP réels ignorés). Pas de banc (le planificateur ne change pas). coachbox
  réel contre Tempo : non vérifié (aucun déploiement).

### Refonte U, étape M2 : retouches de la revue (04/12/2026)

- Bascule sans doublon : `COACHBOX_SINCE` (coachbox 472d8ec) est obligatoire dans la pile
  (`${COACHBOX_SINCE:?…}`) ; README, « Passage à coachbox » : la production, encore sur la
  pile de `main` (deux rôles, migration 0017), passe d'abord par l'étape 11 avec le
  `deploy/stack.yml` d'avant M2 (921a7cc), et ce déploiement de Tempo sans e-mails donne
  l'heure de `COACHBOX_SINCE`. Limite restante (§6, « Sport ») : une correction ou une
  annulation du coach envoyée après la bascule sur une séance importée par l'ancien Tempo
  crée une séance `coach` en double ou n'annule rien, nettoyée à la main dans la conversation.
- `tempo/text.py` (`plain`) supprimé : plus aucun importeur depuis M2 ; retiré des deux
  contrats `forbidden` de `backend/pyproject.toml`.
- §3 : `/v1/llm` n'est plus lu par le worker (il ne lit plus le modèle choisi).
- Décision prise seul : limite mémoire de coachbox à 512 Mio, comme les autres petits
  services de la pile (`rt-relay`, `backup`) ; non mesurée (aucun déploiement).

### Refonte U, étape G2 : retouches de la revue de G (04/12/2026)

Revue de G acceptée avec réserves. Règle appliquée : un découpage n'est gardé que s'il réduit
la somme réelle (fonction, fonctions internes et fonctions extraites, radon).
- **Découpages annulés**, simplifications réelles gardées :
  - `service.build_input` : `_flexible` réintégré (somme 52 → 48 : `build_input` 46,
    `_commitment` 2, une seule construction d'un engagement) ; `journeys` calculé une fois,
    l'assertion inutile sur la durée retirée (la requête la sélectionne et rien ne la lit) ;
  - `replan` : `_news` et `_notify_deadlines` réintégrés (38 → 36) ;
  - `_travel_hints` : `fit` réintégré dans une seule boucle (`itertools.product` des débuts
    et des écarts libres, `else` quand aucun ne convient) au lieu de la double boucle et de
    ses drapeaux (36 avant G, 37 après G, 32 maintenant, `spans` compris) ;
  - gardés : `_warm_study` (45 → 43 en somme réelle), `_way` et `_fixed_way` (36 → 34).
- **Vraies réductions**, sans changement de comportement (somme réelle avant → après) :
  - `rt_relay.FeedRelay._feed_status` 24 → 19 : l'âge d'une copie servie n'est plus
    retesté (jamais absent), ses compteurs lus par `getattr(summary, nom, None)` ;
  - `catalog._apply_time_changes` 32 → 26 : fenêtre donnée calculée une fois, changement de
    mode et heure demandée exclusifs (`elif`), comparaisons chaînées ;
  - `catalog.search_journey` 23 → 19, `_search` 24 → 19, `_endpoint` 21 → 21 : une extrémité
    se résout en un seul passage (`planned` devient `gps` ou un lieu connu, une adresse un
    lieu connu ou un point, sans appel récursif) et ce qui l'empêche est levé avec son statut
    (`_UnresolvedError`) au lieu d'un texte reclassé par son préfixe ; la vérification
    « au moins une borne » de `_search`, déjà faite par ses deux appelants, est retirée ;
  - `motis.MotisClient.plan` 21 → 17 : points d'accès par dictionnaire filtré, une seule
    expression pour la fenêtre native ou entière, limite du trajet direct en une comparaison ;
  - `departure.check_departure` 20 → 16 : la recherche à l'heure n'a lieu que si la marge
    laisse du temps, puis le refus et l'absence de trajet sont distingués une fois.
  Le reste des fonctions au-dessus de 10 du catalogue et du transport n'est pas touché : leur
  complexité vient de chaînes de priorité, de validations distinctes ou d'opérateurs
  booléens, ou elles servent la chaîne de trajets en reprise. Somme réelle des six fichiers
  touchés 1 636 → 1 597 (`catalog.py` 685 → 670, `solver.py` 469 → 464, `service.py`
  228 → 222, `rt_relay.py` 123 → 118, `motis.py` 111 → 107, `departure.py` 20 → 16) ;
  fonctions au-dessus de 10 hors migrations, fonctions internes comprises, 122 → 121.
- Vérification : sonde différentielle de l'ancien code contre le nouveau (3 840 états d'un
  flux, 13 836 requêtes MOTIS avec leurs paramètres et leur corps, 3 528 contrôles de départ
  couvrant tous les statuts : identiques) ; empreinte du texte des modèles CP-SAT,
  indications comprises et identifiants aléatoires renommés, sur les tests du solveur, du
  planificateur et de la planification (214 tests, 1 125 modèles) : le premier modèle de
  chaque test est identique ; 12 tests diffèrent sur un modèle suivant, qui dépend de la
  solution précédente, comme entre deux passages de la référence (variance du solveur).
- **Seul écart de comportement** (décision prise seul) : une recherche dont l'origine ne se
  résout pas (position absente, lieu prévu inconnu, lieu inconnu) et dont la destination est
  une erreur de saisie (activité inexistante, coordonnées hors limites) répond désormais
  `origin_unknown` (ou `place_unknown`) au lieu de l'erreur de la destination : la
  destination n'est plus résolue ; corrigée l'origine, l'erreur de la destination suit. Toute autre combinaison
  est inchangée.
- **Durée d'accès sans borne haute** (décision 11, revue de G) : migration 0032, les
  contraintes `access_minutes BETWEEN 1 AND 240` de `place` et `temporary_access` deviennent
  `access_minutes > 0` ; la descente ramène à 240 min une durée plus longue (décision prise
  seul : l'ancienne contrainte ne l'accepterait pas). Les entrées `upsert_place`,
  `set_temporary_access` et `search_journey` perdent leur borne de 240 (gardent `ge=1`) :
  `test_input_bounds` (300 min accepté, 0 refusé), `test_migration_data` (contrôle de 0032 et
  descente).
- **Bornes de marche de la recherche** (60, 60, 360 min) gardées : ce sont les plafonds de
  la configuration de MOTIS, qui les applique en silence (§4).
- Documentation : README (montée et descente de 0032), §4, §7 (`TravelProfile.reserve`
  retiré), horizon de 60 jours (temps de construction estimé, non mesuré), §12 « étape G »
  (sommes réelles, maximum = migration, indications de départ) ; commentaires de `SettingsChangeIn` (la limite de MOTIS porte sur
  `searchWindow`, pas sur l'horizon ; `maxTravelTime` n'a pas de limite chez MOTIS) et de
  `JourneyIn`.
- Contrôles : Ruff, mypy, contrats d'import 6/6, pytest sur PostgreSQL 16 avec le contrat
  Home Assistant : 1 058 réussis, 25 ignorés (après M2 : 1 057 et 25 ; en plus : la descente
  de 0032).
- Mesures `metrics` (`avant-G2` à 5d9f4c6, `apres-G2` à 1abe151, arbres propres ; l'écart
  comprend les retouches de M2, dont `text.py` retiré) : SLOC 19 096 → 19 070, fonctions
  816 → 814, modules 59 → 58, au-dessus de 10 : 131 → 130, au-dessus de 20 : 42 → 38 ;
  complexité maximale 43 → 46 : `build_input` (46, sa partie flexible réintégrée) dépasse la
  migration 0027 (43) ; complexité cognitive totale 4 039 → 4 028 (`catalog.py` 600 → 588,
  `rt_relay.py` 104 → 97, `motis.py` 70 → 64, `solver.py` 336 → 336, mais `service.py`
  144 → 155 et `departure.py` 20 → 21 : la complexité cognitive compte l'imbrication, que la
  réintégration augmente, `build_input` 24 + 10 + 1 → 44, `replan` 15 + 0 + 1 → 17) ;
  au-dessus de 15 : 64 → 65 (`replan`) ; code mort signalé 18 → 18 ; contrats d'import 6/6.
- Banc réduit (graines 0, 1, 2, budget 30 s, un passage, `G2`) : 27 calculs, 27 publiés,
  0 invalide, 0 sans solution, 23 tout placés, 0 activité non placée, 29 minutes non
  planifiées en moyenne globale (`acces` s5-k8 135, `epingles` s5-k8 390, `fenetres-larges`
  90 en moyenne) ; temps p50/p95/max 30,4/30,8/31,1 s (G : 25 tout placés, 9 min,
  26,5/30,6/31,5 s). Les modèles du banc sont ceux de la référence : empreinte des 27
  modèles (budget 1 s), 24 à 26 identiques selon les passages, comme entre deux passages de
  la référence (25), et chaque modèle de G2 se retrouve dans une passe de la référence (trois
  calculs, `epingles`, `gps` et `fenetres-larges`, changent d'un passage à l'autre quel que
  soit le code). Rejoués (`G2-ae`, deux passages), `acces` et `epingles` sont tout placés,
  0 minute non planifiée (20,7/30,5/30,5 et 30,4/30,8/30,9 s) : les écarts du banc sont la
  variance du solveur.
- Revue de G2 : `max_journey_minutes` borné à 7 200 min au lieu de 5 759 (`maxTravelTime`
  ne dépend pas de la fenêtre de recherche ; plafond `kMaxTravelTime` de nigiri, 5 jours,
  §4) ; statut des flux du relais par accès typés (plus de `getattr`) ;
  `test_block_report_with_impossible_minutes_is_refused` vise une séance de l'étude (la
  première séance trouvée pouvait être l'entraînement) ; la descente de 0032 recrée mot
  pour mot les contraintes de 0007 et 0013 ; README, étape 11 : les migrations de données
  enchaînées par l'étape 12.

### Lot du 04/12, point 1 : corrections de la revue (04/12/2026)

Demande de l'utilisateur (lot du 04/12, point 1), sur les reproductions de la revue du 04/12 :
- **Alertes de départ en français** (`transport/departure.py`) : les raisons écrites par
  Tempo (position du téléphone indisponible, trop ancienne ou imprécise ; événement déjà
  commencé ; aucun trajet ; arrivée en deçà de la marge ; arrivée après le début) ; la cause
  d'une panne ou d'un refus de MOTIS reste celle du client MOTIS (§10).
- **Erreurs lues par l'utilisateur** (« Impossible : … ») : celles qui demandaient à Lia
  d'interroger l'utilisateur disent ce qui manque (« durée non précisée », « titre non
  précisé », « découpage en séances non précisé », « son heure de départ est nécessaire »,
  durée pour rejoindre un point d'accès « non précisée ») ; la consigne de Lia couvre déjà la
  question à poser. Le statut d'une activité (`activité annulée : non modifiable`, `activité
  déjà terminée`…) et d'une proposition déjà décidée (`proposition déjà obsolète`) est en
  français. Un lot interrompu dit « Lot interrompu : <erreur> » sans le nom de l'outil, et
  « Lot interrompu à l'étape N » commence par une majuscule (reprise d'un brouillon, accord).
- **Aperçus** : `upsert_place` rend le nom du lieu et, quand ils sont donnés, ses alias tels
  qu'enregistrés (`aliases`, triés) ; l'aperçu les nomme. `update_event` rend `restored`
  (activité annulée restaurée) ; l'aperçu dit « Restauration de l'activité », « Trajet aller
  (ou retour) retiré / rétabli », le lieu de départ donné ou « sans point de départ imposé ».
- **Consigne de Lia** et description de `search_journey` : un trajet appartient toujours à
  son activité, jamais une activité à part (aucune activité « Trajet vers… ») ; la recherche
  n'invite plus à « ajouter un trajet au planning ».
- Tests (reproductions de la revue devenues tests) : `test_departure` (raisons, message du
  worker), `test_assistant_characterization` (erreur de durée, lot repris interrompu, aperçus
  d'un lieu et de ses alias, des trajets d'une modification, de la restauration),
  `test_assistant` (lot interrompu sans nom d'outil), `test_operations` (proposition déjà
  décidée), `test_planning_service` (sortie de nuit : le lendemain part du club, §7 ; étude
  sans heures déclarées et objectif hebdomadaire placés hors de la nuit) ; adaptés aux
  nouveaux messages : `test_catalog_characterization`, `test_decisions` (découpage non
  précisé), `test_residences` (le point d'accès inconnu est maintenant vraiment testé : la
  durée manquante masquait l'erreur du lieu).
- Restaient rédigés pour Lia, hors de la liste de la revue : le lieu inconnu, les détails de
  `search_journey`, « élargissez la fenêtre », les noms d'outils et de champs de certaines
  erreurs et « identifiant activity invalide » ; réécrits au point 1b (ci-dessous).
- Décisions prises seul : « non précisé » pour ce qui manque (lisible par l'utilisateur et par
  Lia) ; un lot interrompu ne nomme plus l'opération (ses libellés finissant par « de » ne se
  lisent pas seuls, l'erreur dit ce qui bloque) ; statut d'une proposition décidée : acceptée,
  refusée, obsolète ; « Trajet aller/retour rétabli » pour un trajet redemandé, même s'il
  n'avait pas été retiré ; les phrases des trajets passent dans `requests._journeys`
  (complexité cyclomatique de `_effect` 24 avant ; avec ces phrases, 34 en une seule fonction,
  22 et 13 séparées ; complexité cognitive 44 en une seule, 24 et 17 séparées).
- Mesures `metrics` (`avant-lot1` à 4603f81, `apres-lot1` sur l'arbre modifié) : SLOC
  19 071 → 19 108, fonctions 814 → 815, au-dessus de 10 : 130 → 131 (`_journeys`), complexité
  cognitive totale 4 032 → 4 041 (`_effect` 32 → 24, `_journeys` 17), contrats d'import 6/6.
- Contrôles : Ruff, mypy, pytest sur PostgreSQL 16 avec le contrat Home Assistant : 1 065
  réussis, 25 ignorés, 1 échec (`test_decisions`, assertion sur l'ancien message, adaptée puis
  fichier relancé : 32 réussis).

### Lot du 04/12, point 1b : messages lisibles par l'utilisateur (04/12/2026)

Défauts relevés au point 1 (lot du 04/12, point 1b) :
- **Objectif récurrent** (`per`) : une série, donc un aperçu (§2 « sans série ») ;
  `_simple_event` le traite comme une récurrence. Son aperçu dit la période (« Ajout de
  l'activité « Lecture » (480 min par semaine) ») ; le résultat de `create_event` porte `per`.
  L'échéance d'un travail est un jour comme les autres dates (« échéance le 12/12 »), plus une
  date ISO ; un objectif récurrent n'en affiche pas (il n'en a pas).
- **Heure hors de la fenêtre** (activité flexible, restauration comprise ; remplacé le 21/12 : la
  fenêtre s'élargit, voir « Après la 0.23.0 ») : l'erreur donne la
  fenêtre (« heure hors de la fenêtre de l'activité (le 07/12 de 14:00 à 20:00) ») au lieu de
  « élargissez la fenêtre ». La fenêtre s'écrit comme dans un aperçu (`views.span_words`,
  partagé avec `requests._effect`).
- **Erreurs sans nom d'outil ni de champ, sans consigne à Lia** (Lia lit les mêmes textes ; sa
  consigne dit quoi demander) : lieu inconnu (« Où est-ce ? Son adresse, une fois trouvée et
  confirmée, sera enregistrée avec « X » comme alias, puis la demande reprendra » ; la
  procédure reste dans la consigne de Lia, §4), détails de `search_journey` (« position du
  téléphone indisponible, trop ancienne ou imprécise : point de départ non précisé », « lieu de
  « X » non précisé », « heure de départ non précisée », « la position du téléphone ne sert
  qu'à un départ immédiat », « aucune adresse correspondante »), cours (« seuls la présence,
  l'examen et les trajets (aller, retour, lieu de départ) se modifient »), identifiant mal
  formé (« activité introuvable : x », « séance », « rappel », « condition »,
  « notification »), travail et compte rendu (« déclarez-le en minutes », « une autre activité
  se déclare faite, faite en partie ou manquée »), verrouillage (« verrouillez une de ses
  séances », état d'une séance en français : terminée, faite en partie, manquée, annulée,
  passée), champs d'une création (« heure fixe ou flexible non précisée », « fenêtre non
  précisée pour un événement flexible », « jour de l'événement journée entière non précisé »,
  « heure de verrouillage non précisée », « objectif récurrent, échéance et découpage en
  séances : pour l'étude et les tâches seulement »), présence partielle (« heure d'arrivée ou
  de départ non précisée »), planification sans résidence (« aucune résidence configurée »,
  plus d'anglais), étape d'une demande (« une consultation ou un recalcul n'en est pas une »),
  décision (« une demande en attente se décide avant tout autre changement », « cette demande
  n'attend pas de décision »).
- **Majuscule** : chaque phrase d'un aperçu (dont « Trajets recalculés ») et la raison d'une
  demande arrêtée (`_nothing`) ou d'une décision qui n'aboutit pas (`decide_request`)
  commencent par une majuscule (`requests._sentence`) ; une décision qui n'aboutit pas se dit
  seule (« Ce brouillon attend une précision… Aucune modification. »), sans « Impossible : ».
  « trajets recalculés » reste en minuscule dans « Planning mis à jour : … ».
- **Modification d'une série** (portée `series` ou `following`) : l'aperçu nomme l'activité,
  ce qu'ont en commun ses occurrences (durée, heure quand elles bougent), lesquelles
  (« toutes les occurrences à venir », « celle-ci et les suivantes ») et ce qui change
  (« durée, notes », « heure »), puis ses trajets ; `update_event` rend `series` (modèle
  partagé, `catalog._shared`), `scope`, `changed` et `per`. La création d'une récurrence (RRULE)
  est décrite par sa première occurrence (`first`), plus « Ajout de l'activité » seul.
- Restent techniques, hors de la conversation de l'utilisateur : les erreurs réservées aux
  services connectés (`source`, `external_id`, `suggested_day`, `after`), les erreurs de
  validation des arguments (« arguments invalides : champ : message » de Pydantic) et les
  détails de `get_location` (lus par Lia seule).
- Tests : `test_assistant_characterization` (objectif récurrent en aperçu, par période ;
  échéance en jour ; fenêtre d'une restauration ; aperçu d'une série ; erreurs sans outil ni
  champ ; majuscules), adaptés aux nouveaux textes : `test_catalog_characterization`
  (identifiants), `test_operations` (lieu inconnu, recherche depuis le téléphone, activité sans
  lieu), `test_domain_rules` (présence partielle), `test_assistant` (étape d'une demande, lot
  interrompu à l'accord), `test_planning_service` (sans résidence),
  `test_class_characterization` (cours), `test_review_d2` (découpage d'un entraînement).
- Décisions prises seul : « introuvable » pour un identifiant mal formé (même mot qu'un
  identifiant inconnu, la valeur reçue en plus) ; pas d'échéance affichée pour un objectif
  récurrent ; la création d'une récurrence nommée par sa première occurrence (même défaut
  d'aperçu muet) ; une décision qui n'aboutit pas sans « Impossible : » (sa raison et
  « Aucune modification. » forment la phrase) ; la phrase d'erreur du lieu inconnu.
- Mesures `metrics` (`avant-lot1b` à 5f8e2fe, `apres-lot1b` sur l'arbre modifié) : SLOC
  19 108 → 19 195, fonctions 815 → 819 (`_sentence`, `_occurrences`, `_shared`, `span_words`),
  au-dessus de 10 : 131 → 132 (`_propose` 10 → 11, la majuscule de chaque phrase), complexité
  cognitive totale 4 041 → 4 043 (`_effect` 24 → 21, cyclomatique 22 → 24), contrats d'import
  6/6.
- Contrôles : Ruff, mypy, pytest sur PostgreSQL 16 avec le contrat Home Assistant : 1 069
  réussis, 25 ignorés, 2 échecs (`test_class_characterization`, `test_review_d2` : assertions
  sur les anciens messages, adaptées puis relancées avec `test_assistant_characterization` et
  le test sans résidence : 40 réussis).

### Lot du 04/12, point 2 : une seule alerte de départ visible par trajet (04/12/2026)

Demande de l'utilisateur (lot du 04/12, point 2) : « pour un même trajet (rappels compris),
seule la dernière reste visible dans Home Assistant et sur le téléphone. La nouvelle est remise
normalement, avec le son. »
- Une identité par trajet : les clés des alertes et rappels de départ deviennent
  `departure:<fin du trajet en heure locale>:<statut ou seuil>` (les rappels étaient
  `reminder:…`) ; `store.notification_tag` en tire l'étiquette du trajet, `departure:<trajet>`
  (l'identifiant pour toute autre notification), que `list_notifications` sert (`tag`).
  L'intégration s'en sert, sans autre règle, comme identifiant de la notification persistante
  (`tempo_<tag>`) et `tag` du téléphone : la nouvelle remplace la précédente. L'application
  compagnon remplace une notification de même `tag` et, sans `alert_once` (Android), la
  présente de nouveau avec le son ; non vérifié sur un téléphone réel (aucun appareil de test).
- Une seule remise par contrôle (`store.notify_trip`, appelé par `departure_job`) : parmi
  l'alerte puis le rappel levés, la première qui n'est pas ouverte est remise et remplace les
  autres du trajet ; ces autres sont acquittées (une alerte remplacée avant d'être remise ne
  l'est jamais : Home Assistant lit les notifications non lues de la plus récente à la plus
  ancienne) et celles que le contrôle ne lève plus sont résolues, si bien qu'une alerte qui
  revient (« Partez plus tôt », puis « Arrivée juste », puis « Partez plus tôt ») est remise de
  nouveau malgré son acquittement (`notify` rouvre une clé résolue). Une alerte ou un rappel
  toujours levé garde son texte à jour sans être renvoyé, comme avant. L'autre levée en même
  temps (un rappel atteint pendant une alerte nouvelle) attend le contrôle suivant, deux
  minutes plus tard.
- Tests : `test_worker` (une alerte puis le rappel au contrôle suivant, rien de nouveau,
  une autre alerte, la première de nouveau ; une alerte remplacée avant sa remise ne l'est
  jamais ; étiquette du trajet) et adaptés : le rappel du départ prévu sans position et
  celui d'un itinéraire refusé arrivent au contrôle suivant l'alerte ; `test_ha_contract`
  (étiquette servie au client de l'intégration) ; intégration : `test_notify_bridge` (la
  nouvelle alerte d'un trajet remplace la précédente, notification persistante et téléphone,
  et elle est poussée), données simulées avec `tag`.
- Décisions prises seul : l'alerte passe avant le rappel quand les deux sont nouveaux au même
  contrôle (elle porte le statut ; le rappel suit deux minutes plus tard) ; l'étiquette est
  tirée de la clé (aucune colonne ni migration) ; les clés de rappel changent de préfixe (un
  rappel déjà remis avant la mise à jour peut l'être une fois de plus) ; un statut qui oscille
  entre deux alertes sonne à chaque changement (c'est une nouvelle alerte).
- Mesures `metrics` (`apres-lot1b`, arbre de 1a14e69, `apres-lot2` sur l'arbre modifié) :
  SLOC 19 195 → 19 221, fonctions 819 → 821 (`notify_trip`, `notification_tag`), au-dessus de
  10 : 132 → 133 (`notify_trip`, 12), complexité cognitive totale 4 043 → 4 056
  (`notify_trip` 11, `departure_job` 7 → 8), contrats d'import 6/6.
- Contrôles : Ruff, mypy ; pytest sur PostgreSQL 16, contrat Home Assistant compris, des
  tests du départ, des rappels et du contrat (`test_worker`, `test_review_gaps`,
  `test_ha_contract`, `test_travel_fields` : 19 réussis) ; intégration : Ruff, mypy strict,
  pytest (71 réussis). La suite complète attend la fin du banc de la reprise de la chaîne.

### Lot du 04/12, point 3 : bâtiments de l'UMONS en lieux (04/12/2026)

Demande de l'utilisateur (lot du 04/12, point 3) : « un lieu par bâtiment avec son code en
alias, sans doublon avec les lieux existants. Supprime les alias de salle (NiDeVinci.Vaughan) »
(décisions du 04/12 : « dans la migration ajoute tous les bâtiments », « supprime ceux comme
NiDeVinci.Vaughan dans la migration »).
- Migration de données 0033 (`0033_umons_buildings.py`), ses données en elle-même
  (`BUILDINGS`) : 26 bâtiments (identifiant `umons_…`, nom, coordonnées ; ni arrêt MOTIS ni
  point d'accès) et leurs 36 codes en alias, normalisés comme tout alias (espaces réduits,
  casse repliée). Source : liste des salles de l'Hyperplanning de l'UMONS et légende de ses
  plans, entrée du bâtiment dans OpenStreetMap, sinon son centroïde (relevé du 04/12/2026) ;
  `Pa`, `Pa19` et `Pa26` sont supposés (absents de la légende, rattachés aux autres locaux de
  la place du Parc), les sous-bâtiments `EpB01`…`EpB12` partagent le point du site Épargne.
  Aucune liste de bâtiments dans le code de l'application : seule la migration la porte.
- Sans doublon ni écrasement, à la montée : un code va au lieu qui le nomme déjà (son nom,
  un alias, ou le bâtiment d'un alias de salle : « nidevinci.vaughan » nomme « nidevinci »),
  le premier par identifiant ; un alias déjà enregistré reste à son lieu. Les autres codes
  d'un bâtiment vont à son lieu connu : celui de son identifiant (identifiant déjà pris :
  réutilisé, ni nom ni coordonnées changés), sinon un lieu qui nomme un de ses codes, sinon un
  lieu à ses coordonnées (même règle que `upsert_place`, qui refuse un second lieu au même
  endroit). Un bâtiment sans lieu connu est ajouté.
- Les alias de salle (tout alias qui contient un point) sont supprimés : le lieu qui portait
  une salle de l'UMONS porte désormais le code de son bâtiment, que la synchronisation iCal
  trouve (un cours « NiDeVinci.Vaughan » retrouve ce lieu). Un alias à point qui ne nomme pas
  un bâtiment de l'UMONS (« auditoire a.1 », ou une adresse abrégée « av. … ») perd son lien :
  la synchronisation ne le trouvait déjà plus depuis la coupure au premier point.
- Biopark (Gosselies) n'est pas ajouté : sans code propre (« Cha.BioPark.GrandTP » est
  « Cha »), aucun cours ne le trouverait ; ses cours vont au campus de Charleroi, à ~6,5 km
  (limite connue de la règle du premier point, décidée par l'utilisateur).
- Descente : un bâtiment ajouté et resté tel quel (nom, coordonnées, sans arrêt ni point
  d'accès, aucun alias que ses codes) est supprimé avec ses alias, sauf si son identifiant
  figure dans une autre ligne de la base (cours, série, condition, réglage, plan,
  historique…) : il reste alors. Les codes donnés à des lieux existants restent (valides avant,
  impossibles à distinguer d'un code donné par l'utilisateur) ; les alias de salle supprimés
  sont perdus.
- Tests (`test_migration_data`) : jeu représentatif 0012 → tête → 0012 (bâtiments ajoutés,
  lieux et alias chargés intacts, retirés à la descente) ; base vide (26 lieux et 36 alias,
  rien après la descente, puis un cours « NiDeVinci.Vaughan », « NiVésale.LaFontaine » et
  « Cha.BioPark.GrandTP » placés par la synchronisation) ; lieux existants : alias de salle
  « nidevinci.vaughan » et « nidevinci.russel » sur deux lieux, salle d'un autre bâtiment,
  identifiant pris, lieu aux coordonnées d'un bâtiment, nom égal à un code, code déjà alias,
  site à trois codes, alias à point hors UMONS ; synchronisation iCal après la montée ;
  descente qui garde un bâtiment lieu d'un cours, un autre nommé par une série (JSON
  seulement) et un renommé. La base partagée des tests d'intégration part de l'état de
  `reset` dès sa création (`conftest.engine`), sans les bâtiments : un test qui crée
  l'alias « NiDeVinci » (`test_decisions`) échouait s'il tournait avant le premier `reset`
  (rejeu isolé des fichiers sans `reset`) ; aucun test ne dépend plus de l'ordre pour ces
  données.
- Décisions prises seul : le nom d'un lieu compte comme un alias pour reconnaître un
  bâtiment déjà connu (la traduction le lit au même titre) ; un code nommé par deux lieux va
  au premier par identifiant (la clé d'alias est unique) ; la règle des mêmes coordonnées
  s'applique aux bâtiments ; « utilisé » à la descente = identifiant présent dans une autre
  ligne (recherche textuelle sur toutes les tables, profils de trajet et alias exceptés, qui
  partent avec le lieu) ; tiret demi-cadratin des noms relevés remplacé par un trait d'union
  (règle Ruff RUF001).
- Mesures `metrics` (`avant-lot3` sur l'arbre de 46405ae, `apres-lot3` sur l'arbre modifié) :
  un fichier (la migration : 184 SLOC, dont 100 de données), fonctions 821 → 824
  (`upgrade` CC 13, cognitive 16 ; `downgrade` 9 et 6 ; `_normalise`), au-dessus de 10 :
  133 → 134 (`upgrade`), complexité cognitive totale 4 056 → 4 078, contrats d'import 6/6 ;
  code de l'application inchangé.
- Contrôles : Ruff, mypy ; pytest sur PostgreSQL 16, contrat Home Assistant compris :
  1074 réussis, 25 ignorés (MOTIS réel, passerelle réelle, redémarrage du conteneur d'audit) ;
  rejeu isolé des 11 fichiers d'intégration sans `reset` : 226 réussis.

### Lot du 04/12 : retouches de la revue des points 1 à 3 (04/12/2026)

- Alerte et rappel nouveaux au même contrôle (décision de l'utilisateur du 04/12) : seule
  l'alerte est remise et reste visible ; le rappel est compté comme remis (acquitté, jamais
  livré, pas de second son). `store.notify_trip` enregistre tout ce que le contrôle lève, puis
  acquitte toutes les notifications ouvertes du trajet sauf la plus urgente des nouvelles
  (une seule boucle pour les anciennes et les autres nouvelles) ; l'attente du contrôle
  suivant disparaît. Une alerte qui revient sonne de nouveau (décision : inchangé).
- README de l'intégration : le backend qui sert `tag` se déploie avant l'intégration
  (`notify_bridge` le lit ; sans lui, plus aucune notification relayée). Aucun mécanisme de
  secours.
- Alias déjà pris (`upsert_place`) : l'erreur nomme le lieu qui le porte (son nom, plus son
  identifiant). Docstring de `PlaceAliasRow` à jour (code de bâtiment pour l'iCal, texte tel
  quel en conversation).
- Recherche de trajet sans résultat : le fait commence par une majuscule et finit par un
  point (`_sentence`). « lot interrompu » s'écrit en minuscule à la source et `_sentence`
  donne la majuscule partout : le détail d'une simulation impossible (« Simulation
  impossible. … ») y passe aussi, si bien que toute erreur y commence par une majuscule.
- `requests._journeys` : les clés à décrire d'abord (écarts au défaut pour une création,
  `changed` pour une modification), puis une seule boucle ; textes inchangés.
- Tests : `test_worker` (alerte et rappel nouveaux ensemble : l'alerte seule, le rappel
  jamais remis ensuite ; rappel de 15 min qui remplace l'alerte non remise), rappel sans
  position et itinéraire refusé revenus à un seul contrôle ; `test_api_planning` (nom du lieu
  de l'alias) ; `test_assistant_characterization` (recherche sans résultat). Simulation du
  relecteur : alerte et rappel ensemble, l'alerte seule puis rien ; oscillation inchangée.
- Mesures `metrics` (`apres-lot3` → `apres-retouches-lot`, arbre modifié) : SLOC 19 405 →
  19 406, fonctions 824 → 824, au-dessus de 10 : 134 → 133 (`notify_trip` 12 → 9),
  complexité cognitive totale 4 078 → 4 076 (`notify_trip` 11 → 8, `_journeys` 9 → 9),
  contrats d'import 6/6.
- Contrôles : Ruff, mypy ; pytest sur PostgreSQL 16, contrat Home Assistant compris :
  1 074 réussis, 25 ignorés (MOTIS réel, passerelle réelle, redémarrage du conteneur d'audit) ;
  intégration : Ruff, mypy strict, pytest (71 réussis).

### Correctif de chaîne : reprise après la revue refusée (04/12/2026)

Revue de 4e710b4 refusée. Le fuzz étendu du relecteur (lieux prévus imbriqués, adjacents ou
simultanés sur trois jours, heure donnée pour un changement ou pour tous, engagements de nuit,
position GPS, dernier arrêt, tolérance, trajets de 10 à 90 minutes par paire) trouvait 98 plans
invalides sur 4000 graines et, sur 1200 autres, 14 violations masquées par une position
inconnue, dont 6 dans des plans publiés complets. Chaque constat a son test, rouge sur 6b14378.
- **B1, régression : trajet de bascule perdu à la publication** (une activité qui commence à
  l'arrivée du changement, par exemple le sport à la maison en arrivant). Le report comptait
  l'arrivée comme « pendant le trajet » (`<=`) et la publication recalculait les reports sans
  les appliquer : le trajet de bascule disparaissait. Un report exige maintenant un début
  strictement avant l'arrivée, la publication n'en cherche plus aucun (`route_outings` les
  cherche seulement sur la chaîne fixe, `starts` absent) et le modèle ne place pas une activité
  au lieu même de la nouvelle base avant cette arrivée (`_Network._reach`).
  `test_an_activity_at_the_arrival_of_a_change_of_base_keeps_its_journey`.
- **B2, régression : « retour non » à l'intérieur d'un autre engagement au même lieu.** Rejoint
  par les moyens de l'utilisateur, le court coupait la chaîne et le retour du long disparaissait
  (dîner rejoint depuis la maison, utilisateur au club). Deux engagements simultanés restent
  dans la même partie quelle que soit la façon de rejoindre le second ; le trajet suivant part
  de celui qui finit le dernier (`_Legs.__call__`) ; le validateur place l'utilisateur à sa base
  à la fin d'un arrêt en « retour non », non plus dès son début, sauf si un autre arrêt au même
  lieu continue ou finit en même temps avec son retour planifié, ce que la chaîne suit aussi
  (`engine._last`). `test_a_commitment_inside_another_at_the_same_place_keeps_the_chain`.
- **B3 : lieux prévus simultanés, plans faux publiés complets.** Leur période commune rendait
  la position inconnue sans question : une position inconnue excusait des trajets faux. Ils
  donnent toujours une question (plan partiel), comme le disait le §7 ; la position devient
  inconnue à la fin de la période sans base, quand la base est de nouveau connue, et le
  validateur n'accepte une position inconnue que pour une raison que le plan signale : question,
  alerte (trajet impossible) ou conflit. `test_planned_locations_at_once_are_asked`.
- **B4 : jour de changement sans heure.** La position devenait inconnue au début du jour alors
  que la chaîne repartait ensuite de la base déclarée. `last_change` rend la fin du jour une
  fois passé (l'utilisateur à la résidence suivante), les périodes sans base sont exactes
  (`base_at` sans lieu ; un lieu prévu ce jour-là a sa base) et la position devient inconnue à
  leur fin. `test_the_day_after_a_change_day_without_time_starts_at_the_new_residence`.
- **B4 : « même lieu = pas de changement »** n'était appliqué que dans `_since`. Une seule
  notion, `engine._last_change` (changement après maintenant qui déplace la base), sert à
  `_since`, `_changed` (donc `leaving` et `first_origin`), `_leaves_from`, l'ancre d'un
  changement pendant un engagement, les trajets hors chaîne (`_changes`) et les segments du
  modèle. `test_a_planned_location_at_the_residence_does_not_break_the_chain` (cas D).
- **B4 : trajet vers un lieu prévu pendant un engagement en « retour non »** (cas E). Il part
  une fois finie la partie de chaîne d'avant (`_move`, paramètre `free`) ; trop tard, il est
  impossible et signalé, comme le retour direct vers ce lieu prévu quand l'engagement a un
  retour. `test_the_journey_of_a_change_of_base_leaves_once_the_user_is_free`.
- **M1 et décisions 1 et 2 : lieu prévu écarté en silence.** `joined` retirait un lieu prévu
  dont le début reporté atteignait la fin. Il rend une alerte `stay_unreachable` par lieu
  prévu (plan partiel : toute alerte rend le plan partiel, `_conclude`), qu'il s'agisse d'un
  report après un engagement ou d'une base intermédiaire plus courte que le trajet vers la
  suivante ; une base intermédiaire qui est une résidence n'a rien à signaler.
  `test_a_planned_location_that_cannot_be_reached_is_reported`.
- **Autres défauts trouvés par le fuzz étendu**, sans règle métier nouvelle :
  - deux changements à moins d'un trajet n'étaient faits ensemble que hors chaîne ; une
    activité insérée qui découvrait l'un d'eux à la publication rendait deux trajets
    simultanés (graine 133). La règle s'applique à tous les changements, chaîne en sortie ou
    non (`_made_later`) ;
  - le modèle repartait du dernier nœud commencé, la chaîne de celui qui finit le dernier
    (engagements simultanés, graine 507), et ignorait l'heure où la chaîne libère
    l'utilisateur quand le retour va vers la base en vigueur à l'arrivée (`_late`) :
    `_Network._back` rend cette heure (graine 1223) ;
  - la tolérance d'un engagement servait à arriver en retard dans un autre, simultané et sans
    tolérance (graine 2522) : la fenêtre de publication tient compte de tous les événements de
    la partie (`_left`, `_reached`) ;
  - une activité au début exact d'un changement fait à la fin d'un engagement (reporté après
    lui) partait de la base d'avant, sans trajet, alors que l'arrêt de l'engagement avait
    conduit l'utilisateur à la nouvelle base (graine 3575, solution du solveur sous charge) :
    `_origin` prend la base en vigueur quand l'utilisateur n'est libre qu'à cet instant.
    `test_an_activity_at_the_moment_a_change_is_made_is_reached_from_the_new_base` ;
  - une activité insérée avant deux lieux prévus de suite au même endroit laissait
    l'utilisateur ailleurs (retour vers le premier arrivé à sa fin, `_late`) alors que le
    modèle le jugeait au second à sa fin, « ailleurs avant son début » : le début d'un lieu
    prévu au même endroit que le précédent n'est pas un changement, `_at_end` compare au
    dernier changement réel (graine 7864, solution du solveur sous charge).
    `test_an_activity_never_leaves_the_user_away_from_planned_locations_in_a_row` ;
  - le retour impossible sans durée n'était pas gardé : le validateur ignorait que la position
    devenait inconnue (graines 1413, 2878 ; cas du plantage de C2, épinglé invalide depuis R3
    par `test_an_impossible_way_back_from_a_commitment_under_way_is_reported`, partiel
    désormais ; même correctif mis de côté par l'étape G).
- Conception. La suggestion du relecteur (instants des changements calculés une fois, sans
  boucle) a été examinée : reporter un changement modifie les bases que lisent `leaving`,
  `_start`, `_since` et `_late` pour toute la chaîne ; un calcul en une passe devrait refaire
  ces décisions. La chaîne fixe est donc encore routée jusqu'à ne plus rien reporter
  (`_circuit`), une fois par calcul et jamais à la publication ; chaque report est plus tardif
  (fin d'un engagement, changement suivant), la boucle s'arrête. Retenu de la suggestion : une
  seule notion de changement (`_last_change`, `_changes`), une seule énumération des bascules
  (`Alternation.changes`, à la place de `unknown_days` et de `_switches`), la recherche des
  reports séparée de l'émission des trajets (`_made_later`).
- Décisions prises seul : les lieux prévus simultanés donnent toujours une question (rares :
  `set_planned_location` découpe les lignes existantes) ; le cas E est un trajet impossible
  plutôt qu'un lieu prévu rejoint en retard, comme le même cas avec retour ; après un jour de
  changement sans heure, l'utilisateur est à la résidence suivante, ce que lisent aussi
  `planning.service` (lieu de départ initial) et `get_location` (dernier arrêt cherché depuis
  la fin de ce jour) ; le filtre « même lieu » reste dans le moteur, borné à maintenant, et
  `location.last_change` garde chaque changement déclaré pour ces deux lectures ; un
  entraînement « à la résidence » peut être placé pendant un lieu prévu d'un jour de
  changement sans heure (avant : tout le jour exclu sauf lieu prévu couvrant tout le jour).
- Fuzz (`tests/test_chain_fuzz.py` : 400 graines de chaîne fixe, 150 avec activités, 400
  étendues ; `benchmarks/chain_fuzz.py` pour plus). Contrôle ajouté : un plan dit complet est
  validé une seconde fois sans aucune position inconnue (`problems`), ce qui démasque toute
  excuse. 6b14378 (relevés du relecteur) : 98 invalides sur 4000 graines étendues, 14
  violations masquées sur 1200 autres dont 6 dans des plans complets. Maintenant, sur 8000
  graines étendues (0 à 7999, dont 4000 jamais utilisées pendant la mise au point) et les 550
  du test : 0 invalide, 0 violation masquée, 0 ancre répétée (étendues : 1947 complets, 6053
  partiels ; les graines sans solution sous la charge de quatre processus, rejouées seules, se
  résolvent toutes, les trois dernières sur machine libre).
  Statuts changés sur les 550 (149 complets et 251 partiels au lieu de 160 et 240 ; 44 et 106
  au lieu de 47 et 103) : 14 complets devenus partiels, 9 par la question des lieux prévus
  simultanés, 3 par deux engagements simultanés en deux lieux dont le second est rejoint par
  les moyens de l'utilisateur (trajet impossible signalé ; avant, plan complet malgré le
  conflit), 2 par un engagement ailleurs qui commence à l'instant même où le trajet de
  changement arrive (décision prise seul : rejoint depuis la nouvelle base, donc impossible,
  comme 15 ou 29 minutes après ; avant, compté « pendant » le trajet et rejoint depuis
  l'ancienne base). Durée de la variante étendue du test : 124 s, mesurée pendant les calculs
  d'autres arbres de travail.
- Bilan de la branche sur 6b14378, travail de G compris : application +369/−264 lignes (SLOC
  radon des quatre modules 2 103 → 2 147 : moteur 828 → 868, planificateur 963 → 957,
  validateur 192 → 202, localisation 120 → 120 ; solveur +8/−5 par G), tests +440/−28 (neuf
  tests du moteur rouges sur 6b14378, deux de G, le fuzz étendu), banc +64, documentation
  +200. Complexité cognitive (complexipy) : moteur 219 → 228, planificateur 251 → 252,
  validateur 91 → 91, localisation 31 → 31. `_base_changes` 18 → 11 (la recherche des reports
  passe dans `_made_later`, 14), `_since` 5 → 3, `_move` 4 → 3, `_circuit` 3 → 1,
  `route_outings` 55 → 54, `_Legs.back` 5 → 4 et `outbound` 8 → 7 (G) ; ajoutés
  `_last_change` 2, `_changes` 6 (1 avant, `_switches` 6 retiré), `_unknown_bases` 7 → 9,
  `_origin` 0 → 2, `_Network._back` 7 → 9, `_reach` 1 → 4, `last_change` 7 → 9 ; retirés
  `Alternation.unknown_days`, `_switches`, `planner._after`. Le surcroît vient des règles qui
  manquaient (alerte d'un lieu prévu perdu, question des lieux prévus simultanés, heure où la
  chaîne libère l'utilisateur dans le modèle, fenêtres de tolérance des engagements
  simultanés).
- Fuzz forcé (hors dépôt : chaque activité placée tour à tour à chaque début de sa fenêtre,
  toutes les 30 minutes, pour éprouver le modèle et la chaîne hors des choix du solveur) :
  23 503 placements sur les graines étendues 0 à 399 et 4000 à 4399, 0 problème.
- Banc réduit (graines 0, 1, 2, budget 30 s, un passage, état final, machine libre) : 27
  calculs, 27 publiés, 0 invalide, 0 sans solution, 26 tout placés (24 pour 4e710b4) ;
  statuts complet ou partiel identiques instance par instance à 4e710b4 ; temps p50/p95/max
  30,2/30,5/30,6 s ; `fenetres-larges` 50 minutes non planifiées en moyenne (90 pour 4e710b4,
  variance connue). Rejeux `lieux` s5 (budget 30 s, machine libre) : 6 rejeux, 6 complets,
  0 invalide (4e710b4 : 10 complets sur 12). Un premier passage du correctif, pendant les
  tests d'un autre arbre de travail, donnait 4 complets sur 6 (120 et 180 minutes d'étude non
  planifiées) : effet de la charge, sans invalide.
- Intégré de l'étape G (travail mis de côté sur ces fichiers, commits séparés) : borne d'arrêt
  du solveur plus serrée (`objective_lower_bound` : deux séances courtes quand le reste d'une
  famille est plus court qu'une séance, 0 < besoin mod max < min ; borne toujours valide,
  laisser du travail non planifié coûtant plus que toutes les préférences) ; test de la sonde
  `stayin.py` (retour du lieu prévu et trajet vers le cours jamais dans le même train) ;
  assertions du retour impossible sans durée.
- Reste ouvert (signalé par l'étape G, aucun plan invalide sur cette branche, sonde
  `p1p5.py`) : P1, une activité pendant un lieu prévu suivie d'une autre après sa fin le même
  jour, ou un engagement pendant le lieu prévu suivi d'une activité le soir, repasse par le
  lieu prévu (campus → ami → club) là où la chaîne d'engagements seuls va directement
  (campus → club) ; certaines paires ne sont pas placées. La décision dépend du prédécesseur et
  du successeur du nœud de fin de lieu prévu ; il faudrait des arcs qui le contournent et une
  contrainte entre arc entrant et arc sortant dans le modèle.

### Correctif de chaîne : reprise après la seconde revue (04/12/2026)

Revue de 3f649b6 refusée. Validés : B1, B2, B3, les cas D et E, le chemin `joined`, la borne
d'arrêt (vérifiée sur 246 256 cas) et l'absence de plan faux complet sur 5800 tirages. Le fuzz
de variantes du relecteur (quatre jours, alternance de 1, 2 ou 7 jours entre 2 ou 3
résidences, lieux prévus autour des bascules, fenêtres d'activité à la frontière d'un
changement, « aller », « retour » et « départ depuis » combinés, GPS frais) trouvait une
régression et des ancres répétées. Chaque constat a son test, rouge sur 3f649b6.
- **B-1 (régression) : activité rejointe par les moyens de l'utilisateur entre deux
  engagements d'une journée où la résidence change.** Sur la chaîne fixe, le changement de
  12:00 est couvert (on va d'un engagement à l'autre) ; à la publication, la séance coupe la
  chaîne, le changement n'est plus couvert et son trajet (12:00-12:30) chevauchait la séance de
  12:15. Correctif (option a du relecteur, sous la forme de la décision 1) : un changement dont
  la partie suivante doit partir avant l'arrivée de son trajet est joint après le premier
  événement de cette partie (`_joined_after`) ; sur la chaîne fixe il est reporté (`_defer`), à
  la publication il n'a pas de trajet, la chaîne continuant comme sur la chaîne fixe. B1 tient :
  un événement à la nouvelle base qui commence à l'arrivée s'y tient.
  `test_an_activity_reached_by_own_means_after_a_change_between_commitments`.
- **Décision 1 : le report dépend du départ du trajet vers l'engagement suivant**, plus de son
  heure de début (`_leaves` : départ au plus tard depuis la nouvelle base ou le lieu de départ ;
  son début s'il n'a pas de trajet). Un rendez-vous au club à 10:45 après une bascule de 10:00
  (arrivée chez Papa à 10:30, trajet de 30 min qui doit partir à 10:05) est rejoint depuis
  l'ancienne base, Papa juste après ; avant, trajet impossible. Les graines 308 et 1080 (550
  actuelles) redeviennent complètes. Trois tests adaptés (`…new_planned_location_leaves…`,
  `…new_residence_leaves…`, `…departure_place_waits…`) et le test de la sonde `stayin.py` (le
  cours, rejoint de chez l'ami par le train de 9:00, n'est plus impossible ; le retour se fait
  après lui, impossible faute de train). La règle d'une activité placée par le modèle est
  inchangée : elle part de la nouvelle base une fois l'utilisateur arrivé.
- **M-a : ancres répétées.** `switch:` prenait la date de l'instant : avec une alternance
  quotidienne, la fin d'un jour de changement sans heure (le lendemain 00:00) et la bascule du
  lendemain avaient la même ancre. L'ancre d'un changement de résidence est son jour de
  changement (`_switches`). `home:<jour>` se répétait quand la chaîne s'arrête avant la fin
  d'un lieu prévu au milieu de la journée (graine étendue 5399, selon la solution) : ce retour
  est ancré au lieu prévu (`back:<ref>`), le retour du soir garde `home:`. Le modèle garde
  `home:` pour ce retour : la publication ne trouve pas la réservation par sa clé et le recalcule
  (même fonction, même trajet). `test_the_anchors_of_residence_changes_are_their_change_days`,
  `test_a_way_back_to_a_planned_location_before_its_end_has_its_own_anchor`.
- **M-b et décision 2 : lieu prévu écarté en silence hors de `joined`.** Signalé maintenant
  (`Outings.unreachable`, alerte `stay_unreachable`, plan partiel) : tout entier pendant un
  événement ailleurs, ou commencé pendant une partie de la chaîne dont le retour y arriverait
  une fois fini (`_late`), sans événement de la partie à ce lieu pendant lui.
  `test_a_planned_location_the_user_never_reaches_is_reported`.
- **m-1 : heures de l'alerte.** `joined` ne crée plus l'alerte ; `planner.plan` la crée pour
  chaque lieu prévu perdu ou jamais rejoint à partir des lieux prévus déclarés
  (`engine.unreachable`), jamais des heures reportées.
- **m-2 : lieux prévus simultanés au même endroit** : aucune ambiguïté (`planned_place`), aucune
  question. `test_planned_locations_at_once_in_the_same_place_are_not_asked`.
- **m-3 : séance après l'horizon.** Une activité dont l'échéance dépasse l'horizon peut y être
  placée (comportement existant du solveur) ; ses changements de base ne l'étaient pas
  (`_changes` borné à l'horizon, `_since` non). Les changements, les périodes sans base et les
  bascules vont jusqu'à la fin du calcul (`_until` : horizon, fin des engagements, échéances) ;
  les trajets de changement jusqu'à la fin de la chaîne, les questions jusqu'au dernier
  événement (aucune question pour un jour lointain où rien ne se passe).
  `test_a_change_after_the_horizon_has_its_journey_for_a_session_there`.
- **Boucle sans fin (variantes 629, 2026, 2147, trouvée en relançant le fuzz par tranches avec
  un délai par graine).** Un changement de résidence reporté après minuit (fin d'un engagement
  de nuit) : `Alternation.index_at` ne reculait que d'un changement, et pour un instant du
  lendemain avant ce moment reporté `last_change` rendait un instant postérieur à celui demandé ;
  `_last_change` ne reculait plus. `index_at` recule d'un changement de plus quand celui de la
  veille n'est pas encore fait (un report ne dépasse jamais le changement suivant, `_defer`).
  Le report d'un changement pendant un engagement exige aussi un changement déclaré
  (`_declared` : début ou fin de lieu prévu, bascule à heure connue) : `joined` ne sait pas
  déplacer la fin d'un jour de changement sans heure.
  `test_a_change_made_after_midnight_is_never_after_the_instant_asked`.
- **Activité qui laisse l'utilisateur là où plus aucun changement ne l'amène (variante 2699).**
  `_at_end` jugeait l'utilisateur au lieu prévu à sa fin s'il était « ailleurs avant son
  début », le changement l'y amenant ; mais une partie de la chaîne qui finit après ce
  changement (retour allongé jusqu'à l'arrivée tardive, `_late`) le couvre, et aucun trajet
  de changement n'est émis. `_at_end` reçoit l'heure où la partie est finie (fin de son étendue,
  `_Network._back` dans le modèle) et exige qu'elle précède le changement.
  `test_an_activity_never_leaves_the_user_where_a_change_no_longer_takes_them`.
- Fuzz : les variantes du relecteur (`variants`, tirages identiques à son `fuzz3.py`) entrent
  dans le test (150 graines) et dans `benchmarks/chain_fuzz.py` (3000 par défaut), qui sort son
  avancement par tranches et arrête une graine au-delà d'un délai (le passage précédent, sans
  sortie, avait tourné des heures sur la boucle ci-dessus). Sur 8000 graines étendues, 3000
  variantes et les 550 du test : 0 invalide, 0 plan complet faux au contrôle strict, 0 ancre
  répétée, aucun délai dépassé (passage final, état committé : étendues 2017 complets, 5983
  partiels ; variantes 494 complets, 2506 partiels ; deux graines sans solution sous la charge,
  résolues rejouées seules).
  Fuzz forcé hors dépôt sur 200 variantes (chaque activité à chaque début de sa fenêtre, toutes
  les heures) : 2 842 placements, 0 problème. Statuts changés sur les 550 depuis 3f649b6 :
  5 complets devenus partiels (`stay_unreachable` : lieu prévu compris dans un engagement
  ailleurs, ou rejoint après un engagement une fois fini), 9 partiels devenus complets (8 par la
  décision 1, dont 308 et 1080 ; 1 par m-2).
- Banc réduit (graines 0, 1, 2, budget 30 s, un passage, machine libre) : 27 calculs, 27
  publiés, 0 invalide, 0 sans solution, 26 tout placés, statuts identiques instance par
  instance au passage de 3f649b6 ; temps p50/p95/max 30,3/30,6/30,6 s ; `fenetres-larges` 50
  minutes non planifiées en moyenne. Rejeux `lieux` s5 : 6 complets sur 6, 0 invalide.
- Bilan depuis 3f649b6 : application +227/−109 lignes (SLOC radon des quatre modules 2 147 →
  2 209 : moteur 868 → 925, planificateur 957 → 959, localisation 120 → 123), tests +440/−54
  (onze tests rouges sur 3f649b6, cinq adaptés à la décision 1, la famille `variants`), banc
  +57/−26, documentation +135. Complexité cognitive (complexipy) : moteur 228 → 242,
  planificateur 252 → 253, localisation 31 → 32, validateur 91. `route_outings` 54 → 58,
  `leaving` 10 → 12, `_made_later` 14 → 15, `_base_changes` 11 → 12, `index_at` 4 → 6,
  `_changes` 6 → 2 ; ajoutés `_switches` 3, `_leaves` 3, `_joined_after` 2, `_declared` 2,
  `_within` 2, `_overlaps` 1, `_until` et `unreachable` 0 ; `joined` 3 → 0. Le surcroît vient
  des règles demandées (décisions 1 et 2, ancres uniques, fin du calcul) et des deux défauts
  trouvés par le fuzz relancé.
- Conception : la suggestion de dériver `_last_change` de `_changes` a été examinée ; `_since`
  l'appelle environ 3 500 fois par calcul et `_changes` parcourt tous les lieux prévus et
  bascules, d'où le parcours en arrière de `last_change` gardé. Les deux lisent désormais les
  mêmes instants jusqu'à la fin du calcul, ce qui supprime l'écart de m-3. Le calcul des trajets
  de changement une fois dans `_made_later` puis avec `free` dans `_base_changes` est gardé
  (tables de trajets en cache). Le validateur garde sa propre règle de fin d'arrêt à fin égale
  (indépendant du moteur, il n'en importe rien).
- **Chevauchement de lieux prévus et jour de changement sans heure (troisième revue).** Dans
  `_unknown_bases`, la boucle des chevauchements réaffectait la borne que lit la question d'un
  jour de changement sans heure : un chevauchement de lieux prévus masquait la question d'un
  jour de changement plus tardif. La borne a son propre nom (`bound`).
  `test_planned_locations_at_once_do_not_hide_a_later_change_day`.
- **Départ après une partie finie trop tard (variante 3036, troisième revue).** Quand la partie
  précédente de la chaîne finit après le début de l'événement suivant (retour allongé jusqu'à
  l'arrivée tardive, `_late`), `_origin` prenait la base au début de l'événement : un lieu
  prévu prolongé par `joined` où l'utilisateur n'est jamais allé, d'où « déjà sur place » et un
  plan invalide. Il prend la base à la fin de la partie, l'arrêt de son retour (`leaving`,
  `_late`) ; le trajet reste impossible (départ après le début), signalé, plan partiel.
  `test_a_commitment_after_a_late_way_back_leaves_from_where_it_went`. Fuzz limité (variantes
  3000 à 3299, étendues 8000 à 8299) : 0 problème. Sur 600 tirages autour du cas (lieux prévus
  successifs, cours puis rendez-vous, durées de 10 à 90 min) : 4 invalides avant, 0 après ; les
  6 autres différences ne changent que l'origine d'un trajet impossible.

### Licence MIT et README en anglais (06/12/2026)

- Demande de l'utilisateur : licence MIT (Copyright (c) 2026 Matis Gillet) dans `LICENSE` à la
  racine des deux dépôts ; `license = "MIT"` (expression SPDX) dans `backend/pyproject.toml`,
  reprise par le paquet construit (`License-Expression: MIT`). Aucune dépendance ajoutée,
  `uv.lock` inchangé.
- Audit préalable : seuls les fichiers du skill Graphify (`.claude/skills/graphify/`, issus de
  `graphifyy` 0.9.119) sont du code tiers ; ils restent sous les licences du projet d'origine
  (Apache-2.0, parties antérieures sous MIT : `LICENSE`, `NOTICE` et `LICENSE-MIT` d'origine
  ajoutés dans le dossier, décision de l'utilisateur). Licences des données (OSM ODbL,
  Belgian Mobility CC BY 4.0) inchangées.
- Intégration : le workflow `Validate` n'ignore plus la vérification HACS de la licence
  (`topics` reste ignoré : le dépôt n'a pas encore de topics). Elle ne passe qu'une fois
  `LICENSE` poussé et détecté par GitHub.
- README des deux dépôts réécrits en anglais. Titres renommés (« Local MOTIS », « Local
  development », « Swarm deployment (Portainer) ») : commentaires de `deploy/stack.yml` et
  `deploy/compose.dev.yml` et skill `metrics` mis à jour. Les docstrings de
  `backend/scripts/ha_e2e.py` et des tests MOTIS réels citent encore les anciens titres (code
  non modifié).
- Le README du backend a été rédigé sur l'état de la branche `integ` et placé sur `main` à la
  demande de l'utilisateur : jusqu'à la fusion d'`integ`, il décrit des éléments absents de
  `main` (service coachbox, rôle PostgreSQL unique, migrations récentes, nouveau planificateur).
- Code de l'application inchangé.

### Fusion d'`integ` dans `main` (06/12/2026)

- `integ` (refonte U jusqu'aux retouches de G2, lot du 04/12 points 1 à 3, correctif de la
  chaîne de trajets) est fusionné dans `main`. Le README anglais de `main`, rédigé sur `integ` à
  `cc7376a`, décrit désormais la branche principale ; seul le paragraphe du fuzz de la chaîne
  (`benchmarks/chain_fuzz.py`), ajouté depuis, y est traduit.
- Conflits documentaires seulement : ligne B17 du tableau des critères (texte d'`integ`, fin de
  `main` sur HACS en dépôt public), sections de ce paragraphe (celles d'`integ`, puis « Licence
  MIT et README en anglais »), en-tête de `deploy/stack.yml` (titre anglais du README et service
  coachbox d'`integ`). Les docstrings des tests MOTIS réels citent toujours « MOTIS local »
  (écart noté ci-dessus).
- Le code fusionné est celui d'`integ` ; hors documentation et skills, seule la ligne
  `license = "MIT"` de `backend/pyproject.toml` diffère (`uv lock --check` sans changement).
  Suite complète d'`integ` à la fusion de la chaîne (Ruff, mypy, pytest sur PostgreSQL 16) :
  1095 réussis, 26 ignorés.

### Lieux, étape 1 : usages complets d'un lieu (06/12/2026)

- `place_uses` (`delete_place`) compte aussi le modèle d'une série non terminée qui vise le lieu
  (`place_id` ou `depart_place_id`) et a encore une occurrence à venir, au-delà de l'horizon
  matérialisé (`domain.ops.starts_from`, même règle RRULE que `recurrence_starts`), et toute
  condition de trajet dont les critères en partent ou y arrivent (`from_place`, `to_place`),
  quelle que soit sa période (réponse 6 de l'utilisateur). Sans cela, la suppression laissait
  des identifiants orphelins dans ces JSON.
- Une série terminée ou épuisée (COUNT ou UNTIL passés) ne protège pas son lieu ; ses
  occurrences encore en cours restent couvertes par le contrôle des activités. Test :
  `test_a_series_to_come_or_a_trip_condition_keeps_its_place`.

### Lieux, étape 2a : une seule table `place_access` (06/12/2026)

- Refactorisation sans changement de comportement observable. La migration 0034 retire les
  colonnes `place.access_place_id` et `place.access_minutes` et remplace `temporary_access`
  par `place_access` : une ligne sans dates est l'accès permanent du lieu (au plus une, index
  unique partiel `ix_place_access_permanent`), une ligne datée un accès temporaire (les deux
  dates ou aucune, contrainte en base). La montée conserve les identifiants des accès
  temporaires ; la descente rétablit colonnes et table sans perte.
- Réponses inchangées : `list_places`, `upsert_place`, `delete_place`, `place_uses`,
  `set_temporary_access`, `clear_temporary_access`, clés `temporary_access` de `get_context`
  et `get_rules`. Une durée seule modifie l'accès existant, sinon elle est refusée comme
  avant. Tests : caractérisation existante, nouveau
  `test_an_access_duration_alone_changes_the_access_point_and_goes_with_its_place`, contrôle
  de migration `access_points_merged` et aller-retour complet.
- `db.store.access_routing` lit les deux sortes en une requête, dans un ordre désormais
  défini : accès datés par début puis lieu, puis accès permanents par lieu. Le choix d'un
  accès reste celui de `transport.access` (accès daté prioritaire pendant sa période).
  `benchmarks/replay_bench.py` lit la nouvelle table.

### Lieux, étape 2c : l'accès ponctuel d'une recherche prioritaire (06/12/2026)

- Un point d'accès donné pour une seule recherche (`search_journey`, `access_place_id` et
  `access_minutes`, jamais enregistré) n'avait pas de période : `transport.access` le classait
  après un accès daté enregistré du même lieu, qui l'emportait. `Access.one_off` le place
  désormais avant tout accès enregistré, daté compris (réponse 8 de l'utilisateur). Test :
  `test_one_off_access_point_wins_over_a_dated_access`.

### Lieux, étape 5 : nettoyages (06/12/2026)

- Une seule normalisation des textes de lieu et des alias, `transport.places.normalise`
  (espaces réduits, casse repliée), utilisée par la traduction et par `upsert_place`. Les
  migrations 0028 et 0033 gardent leur copie figée.
- `upsert_place` reçoit `add_aliases` et `remove_aliases` au lieu de la liste complète
  `aliases` : seuls les alias donnés changent, les autres restent. Les alias sont retirés puis
  ajoutés ; retirer un alias que le lieu n'a pas ne change rien, ajouter un alias déjà à lui
  non plus ; un alias d'un autre lieu reste refusé avec le nom de son lieu. Le résultat, et donc
  l'aperçu, liste les alias du lieu après le changement. `list_places.aliases` (contrat
  Home Assistant) est inchangé. Les alias sont renvoyés dans l'ordre des textes (tri Python,
  comme `list_places`), pas dans celui de la collation de la base. Tests :
  `test_aliases_are_added_and_removed_without_restating_the_others` et
  `test_aliases_are_removed_before_they_are_added_and_a_conflict_changes_nothing`. Une demande
  en attente enregistrée avant ce changement avec l'ancien champ `aliases` est refusée à sa
  confirmation (champ inconnu, aucune écriture) : il suffit de la redemander.
- L'opération `get_position` est retirée : `get_location` donnait déjà la même réponse sous
  `gps` près de l'instant présent (même fonction, sans les coordonnées), et sa description le
  dit désormais à Lia. `scripts/ha_e2e.py` lit la position par `get_location`.

### Lieux, étape 2b : une seule opération d'accès (07/12/2026)

- `set_place_access` et `clear_place_access` remplacent `set_temporary_access`,
  `clear_temporary_access` et les champs `access_place_id` / `access_minutes` d'`upsert_place`
  (réponses 7 et 10 de l'utilisateur). Période facultative : sans dates, l'accès permanent ;
  avec `start` et `end`, un accès daté, découpé comme avant. Une seule date est refusée
  (« période incomplète »).
- Le point d'accès et la durée sont toujours obligatoires : la règle « une durée seule modifie
  l'accès permanent existant » disparaît. Une durée manquante garde son message lisible
  (« durée pour rejoindre le point d'accès non précisée ») ; un point d'accès manquant est
  refusé comme champ requis.
- Inchangés : la table `place_access`, le choix d'un accès (`transport.access`), `list_places`
  (`access_place_id`, `access_minutes` : l'accès permanent), les clés `temporary_access` de
  `get_context` et `get_rules` (contrat Home Assistant, que l'intégration ne lit pas), les
  usages d'un lieu dans `place_uses`. Une mise à jour d'`upsert_place` ne touche plus jamais
  l'accès d'un lieu.
- Les deux opérations rendent le lieu (`place_id`, `name`, pour l'aperçu « Point d'accès
  « … » » et l'historique), son accès permanent et tous les accès datés (`temporary_access`).
- Décisions prises seul : `clear_place_access` sans dates retire seulement l'accès permanent,
  comme l'ancien `access_place_id: ""` ; la fin avant le début reste refusée seulement à
  l'enregistrement (`clear_place_access` découpe comme avant) ; une demande en attente
  enregistrée avec les anciennes opérations ou les anciens champs d'`upsert_place` est
  refusée à sa confirmation (opération inconnue ou champ inconnu, aucune écriture) : il
  suffit de la redemander, comme à l'étape 5.
- Consigne de Lia : un point d'accès pour une période passe par `set_place_access` avec
  `start` et `end`. Tests : `test_access_point_needs_a_known_place_and_a_stated_duration`,
  `test_an_access_point_always_needs_its_place_and_goes_with_its_place` (remplace le test de
  la durée seule), `test_permanent_and_dated_access_points_are_independent` (caractérisation
  écrite sur l'ancien code, puis portée), tests du catalogue, des libellés et des bornes
  adaptés aux nouvelles opérations.

### Lieux, étape 3 : lieux de base `base_location` (07/12/2026)

- La migration 0035 remplace le réglage JSON `residence_alternation` par la table
  `base_location` (une ligne par lieu et par rythme : `place_id` en `RESTRICT`, `start_day`,
  `length_days`, `every_days`) : la résidence `i` de `n` devient la ligne (`first_day +
  i·period_days`, `period_days`, `n·period_days`), mêmes lieux et mêmes jours de changement,
  le rythme courant avant la date déclarée qu'elle soit passée ou à venir (réponse 2). Une
  alternance qui citait un lieu supprimé n'était pas lue : aucune ligne. `switch_at` devient le
  réglage `residence_switch_at`. Les heures données pour une date (`residence_switches`) sont
  abandonnées (réponses 4 et 11) : un jour de changement sans cours ni heure commune est de
  nouveau demandé. La descente rend l'alternance quand les lignes forment un tour égal et
  refuse sinon (rythmes inégaux, plusieurs lignes d'un lieu, heure commune sans ligne),
  plutôt que de perdre (réponse 9).
- `Alternation` (moteur, chaîne, profils) est construite depuis les lignes : lieu de chaque
  jour, jour de changement = lieu différent de la veille, changement en vigueur à un instant
  (`change_at`, qui remplace l'indice `index_at`), changements de la période, deux lieux un
  jour de changement. Le contrôle du pavage (`tiling_problem`) est arithmétique : deux lignes
  se chevauchent s'il existe un jour commun modulo le PGCD de leurs cycles, et la somme exacte
  des parts vaut un. Les ancres `switch:<jour>` sont les jours de changement, uniques.
- Opérations : `set_residence_alternation` garde l'entrée simple du cas courant (résidences,
  date, période), sans `switch_at` ; `set_base_locations` écrit des lignes pour un rythme
  quelconque ; `set_residence_switch_time` règle l'heure de tous les changements et remplace
  `set_residence_switch`. `clear_residence_alternation` retire les lignes et garde l'heure
  commune. `get_context` et `get_rules` donnent `base_locations` et `residence_switch_at` au
  lieu de `residence_alternation` (et `residence_change_times`) ; `get_context.residences`
  (Home Assistant) reste la liste des lieux, par `start_day` ; `get_context.planned_locations`
  et `list_places` sont inchangés. `get_residence_schedule` donne les lignes, l'heure commune
  et les périodes entre deux changements (forme de chaque période inchangée ; un seul lieu :
  une période sans bornes au lieu de périodes artificielles d'une semaine).
- Référence de la lumière du jour (entraînement dehors sans lieu) et de `find_address` sans
  `near_place_id` : le lieu de base du jour concerné (réponse 13), au lieu de la première
  résidence. `place_uses` signale « résidence (lieu de base) ».
- `AmbiguousLocationError` est gardée : `set_planned_location` découpe déjà les lieux prévus à
  l'écriture, mais le moteur reçoit aussi des lieux prévus qui se chevauchent (données
  antérieures, que 0035 ne traite pas, et entrées directes comme le fuzz « nested »).
- Tests : caractérisation écrite sur l'ancien code puis portée (rythme avant et après une date
  passée ou à venir, priorité du moment d'un jour sur l'heure commune, échéance de la question,
  ordre de `get_context.residences`, forme de `get_residence_schedule`) ; contrôle de migration
  `base_locations_migrated`, aller-retour complet, `test_0035_moves_the_alternation_and_refuses_a_lossy_downgrade` ;
  le fuzz de la chaîne tire aussi des rythmes inégaux, dont deux lignes de suite d'un même lieu
  (`uneven`, générateur à part : les autres tirages restent ceux des relecteurs).
- Décisions prises seul : l'heure commune est un réglage à part, réglé par sa propre opération
  (une seule écriture, et la réponse à la question n'oblige pas à redonner les lieux) ;
  redéclarer les lieux de base ou les retirer ne l'efface plus ; une résidence citée deux fois
  dans `set_residence_alternation` reste refusée ; supprimer tous les lieux de base reste
  permis (état « aucune résidence configurée ») ; les moments du dernier cours sont lus depuis
  le changement d'avant celui en vigueur.

### Lot du 06/12 : corrections (07/12/2026)

- Textes des points du plan : `impossible_connection`, `no_return`, `origin_unknown` et
  `no_answer` sont écrits en français, à l'heure locale (« Correspondance impossible : A → B,
  le 08/12 à 09:50 »). Le sujet, identité de la clé `issue:<code>:<sujet>`, reste le libellé
  du trajet en UTC : une notification ouverte garde sa clé et son texte est mis à jour sans
  nouvel envoi. Les expressions anglaises de la migration 0014 (historique) restent.
- Erreurs de `clarify_request` et `resume_request` rendues au modèle (décision de
  l'utilisateur, B2) : il les corrige dans le même tour, comme celles des autres outils (§4).
  Supprimés : l'arrêt du tour sur ces erreurs et le brouillon « Simulation impossible… Que
  faut-il corriger ? » d'une reprise en échec, qui reste en attente telle qu'elle était.
- Aperçu : il garde tout l'écart du recalcul (correction de l'utilisateur du 07/12 : « montre
  tout ce qui change », qui remplace la lecture « seulement les changements demandés » de la
  partie C, appliquée puis retirée le même jour) et la simulation (décision D1). Ses mots
  sont plus précis : `set_class_attendance` rend aussi la fin du cours et
  `set_planned_location` le nom et la période du lieu écrit (clés ajoutées ;
  `planned_locations` inchangée) : « Présence au cours « X » le 07/12 de 10:00 à 12:00 :
  absent », « Lieu prévu « Club » le 08/12 de 19:00 à 08:00 le 09/12 ». Une activité
  flexible non placée n'a plus d'heure tirée du début de sa fenêtre (« 00:00 »). L'alternance
  garde son libellé seul (décision de l'utilisateur : pas d'aperçu détaillé). Décision de
  l'utilisateur (D2) : le créneau libéré par une absence peut servir à d'autres activités, le
  recalcul local cherchant déjà à bouger le moins possible (coût de stabilité) : rien n'est
  figé.
- Règle du retour (B1, décisions de l'utilisateur du 06/12 et du 07/12, remplace la règle du
  29/11 « aucun retour n'est inventé entre deux journées » et C19 « jamais de retour seulement
  parce qu'il y a le temps ») : quand un lieu est fini (activité ou lieu prévu), retour au lieu
  où l'utilisateur doit être (lieu prévu en vigueur, sinon lieu de base) s'il peut y rester au
  moins 1 h 30 (`const.HOME_STAY`, valeur de l'utilisateur « pour limiter les trajets ») entre
  son arrivée et le départ vers le lieu suivant, marges comprises, sinon trajet direct ; sans
  lieu ensuite ce soir-là, retour toujours ; pour dormir ailleurs, un lieu prévu. Une seule
  règle :
  - le soir : `engine.home_tonight` (un lieu prévu couvre la fin, ou aucun ne commence plus
    tard ce soir-là), partagée par `leaving` et `planner._chain` (`Chain.covered` renommé
    `Chain.home_tonight`, même rôle dans le solveur). Un engagement fini à 00:00 appartient à
    la soirée d'avant (`engine.evening`, décision prise seul : sinon la sortie finie à minuit,
    cas cité par l'utilisateur, menait directement au cours du matin ; le solveur lit le jour
    de sa dernière minute, comme la chaîne) ;
  - dans la journée : une seule décision, `engine._back_to` (§7), utilisée par `leaving` pour
    la chaîne et le réseau du modèle (`arrive`, `leave`, `pause`), par `_leaves_from` (fin
    d'un lieu prévu), `_made_later` (changements faits plus tard, `_stay`) et le solveur
    (`TravelNetwork.returns` et `departs`, tables par début comme `_feature`, calculées
    seulement aux débuts où une autre activité peut suivre ou précéder le même jour : arrêt
    `home` si au moins `HOME_STAY`, lien direct sinon). Le départ compté est le départ suivant
    quel qu'il soit : trajet vers l'événement suivant, début d'un événement rejoint par ses
    propres moyens, où l'utilisateur est conduit ou parti d'un lieu de départ, trajet d'un
    changement de base (revue du 07/12, M1 : `back_home` ne jugeait que le trajet vers un
    événement suivant sans changement de base, et la chaîne restait au campus avant un
    événement rejoint par ses propres moyens, allait directement d'un lieu prévu au suivant
    ou sautait un changement de résidence ; `back_home`, `_home_arrival`, `_home_departure`
    et `TravelNetwork.home` retirés, remplacés par `_back_to`, `_arrival_at`, `_departure`,
    `_change_departure`). Le modèle ajoute au passage le trajet `stay-in:` d'un lieu prévu
    qui commence quand la chaîne fixe ne l'a pas déjà en temps occupé (`_Network._joined`).
    Le validateur vérifie seulement la continuité (inchangé). Coût (revue du 07/12, M3 : la
    version relue calculait deux trajets à chaque début de chaque activité, `homes`) : les
    tables de la règle ne sont lues qu'aux débuts où une autre activité peut suivre ou
    précéder le même jour ; les changements de base d'une entrée de calcul sont calculés une
    fois (`engine._per_input` sur `_changes` et `_switches`, l'entrée étant immuable) ;
    l'arrivée et le départ, en secondes, sont encodés comme début × 60 plus un décalage
    (`_table`, paramètre `scale` : 30 à 40 décalages au lieu de 500 à 670 valeurs sur
    fenetres-larges ; sans cela la présolve CP-SAT prenait 16 s du budget de 30 s et aucune
    solution n'était trouvée). Banc réduit (2 passages, budget 30 s, graines 0 à 2, 54
    calculs) contre la base f250362 : 0 invalide et 0 sans solution des deux côtés, tout
    placé 50 contre 50, minutes non planifiées 7 contre 10 en moyenne, temps p50/p95/max
    30,2/30,7/30,9 s contre 30,3/30,6/30,7 (graines 14,1 contre 30,3 s au p50) ; une activité
    non placée au second passage de tolerance et d'epingles sur s5-k8 (budget épuisé), placée
    en rejouant (3 passages sur 3 et 2 sur 2) ; requêtes de trajets absents des profils 17,6
    contre 15,8 par calcul (6 contre 0 sur fenetres-larges), attribuées sans vérification aux retours que la règle ajoute (retour à
    la base après un cours avant un départ par ses propres moyens, par exemple), absents des
    profils.
  - Ancres : `home:<événement quitté>` pour un retour avant un lieu suivant (événement ou lieu
    prévu, même pour la nuit), `home:<jour>` pour le retour du soir après lequel rien ne suit
    (`home_tonight`) : une par écart. Seul le premier événement après la fin d'un lieu prévu
    peut partir de ce lieu (`route_outings`) : à la publication, un événement plus tardif du
    même jour le reprenait quand le premier rentrait à la base (fuzz, tirages 99 et 236).
  Décisions prises seul (précisions de mise en œuvre, sans règle nouvelle) : la décision se
  prend sur les trajets à l'heure tels que le modèle les a (la publication ne les échange pas
  dans la tolérance pour décider : `on_time` de `_Legs`) ; quand l'utilisateur ne peut pas
  rester 1 h 30 à une résidence avant le changement suivant, il va directement à la base
  d'après (parcours des bases en vigueur) ; une base où il est déjà est gardée ; un lieu
  prévu en vigueur ou qui commence n'est jamais passé ; à la fin d'un lieu prévu, le
  changement fait plus tard demande 1 h 30 à la nouvelle base (`_stay`), un changement de
  résidence ou un lieu prévu qui commence seulement d'y être (comme avant) ; dans le modèle,
  une activité insérée pendant laquelle la base change rentre toujours à la nouvelle base
  (sans trajet direct vers la suivante) ; un engagement tenu à la base même compte son début
  comme départ et n'a pas de trajet. Effets : plus de « déjà sur place » d'un jour à l'autre
  ni entre deux engagements au même lieu éloignés d'assez de temps ; un retour sans transport
  est un `no_return` (plan partiel). Décision de l'utilisateur (07/12, M2, « change
  l'emplacement alors ») : une activité flexible dont le retour du soir est impossible est
  placée à un autre moment où il est possible, et reste non placée (plan partiel) s'il n'y en
  a aucun : comportement du solveur, fixé par
  `test_an_activity_goes_where_its_evening_return_is_possible` (les retours ne sont plus
  « hors calcul » : la sortie finie à 02:00 rentre à 02:30 avant le cours du matin, revue du
  04/12 remplacée). Tests de la revue M1 changés parce qu'ils fixaient les trous corrigés :
  `test_a_planned_location_one_is_taken_to_has_no_journey_there` (conduit chez l'ami à 18 h :
  retour campus -> maison d'abord),
  `test_a_planned_location_is_left_after_its_end_only_when_the_user_is_there` (dîner décalé à
  21 h pour garder un retour à la maison ; l'activité au club juste avant le dîner y va
  directement du campus) et
  `test_an_activity_reached_by_own_means_after_a_change_between_commitments` (horaires
  resserrés pour garder la chaîne directe que ce test protège). Le fuzz long de la revue
  (variants 10238) a trouvé un plan invalide de la première écriture : un lieu prévu qui
  commence avant que l'utilisateur puisse être à la base était « jamais passé » en le
  renvoyant à la base d'avant, d'où il ne l'atteignait plus ; la base d'avant suit la règle
  et c'est le lieu prévu qui commence qui n'est jamais passé
  (`test_a_planned_location_beginning_before_the_user_is_home_is_reached_directly`). Tests de l'ancienne règle
  adaptés (retours ajoutés, origines à la base), dont deux de caractérisation :
  `test_every_commitment_elsewhere_is_reached_directly_by_a_journey_ready_before_it` (heures
  rapprochées pour garder des trajets directs) et
  `test_a_planned_location_is_reached_before_it_starts_and_left_when_it_ends` (retour au
  domicile à 07:00 avant le cours de 10:00) ; `test_the_next_event_is_never_a_session_already_done`
  prend la première séance d'étude (la première séance pouvait être l'entraînement, selon le
  solveur). Consigne de Lia (« Trajets ») à jour.
  La présence lue dans le plan publié (`views.last_planned_place`, pour `get_location` et
  l'origine du premier trajet du plan) suit la même règle : après un lieu fini un jour
  précédent, l'utilisateur est à sa base. Profils de trajet : les paires depuis les lieux du
  dernier jour antérieur qui en utilisait (`profiles.wanted`, règle du 29/11) sont retirées
  (aucun jour n'en part plus ; tests des profils inchangés).
- Lieux prévus sans aller ou sans retour (G5, décision de l'utilisateur du 07/12) :
  `planned_location.travel_to` / `travel_back` (migration 0036, vrais par défaut : le
  comportement d'avant ; la descente retire les colonnes), champs de `set_planned_location`,
  de `DeclaredStay` et du chargement (`store.declared_stays`). Faux : « on m'y conduit »,
  l'utilisateur est au lieu dès son début d'où qu'il vienne, comme téléporté ; « je rentre
  avec ma mère », il est à sa base dès sa fin s'il y est. Une seule définition,
  `engine._taken(moment, at)` (le changement de base de cet instant n'a pas de trajet pour
  l'utilisateur à `at` : conduit d'où qu'il vienne, ramené seulement depuis le lieu prévu qui
  finit) : `_move` n'en crée pas (`stay-in:`, `stay-out:`, ni le trajet unique entre deux
  lieux prévus de suite si l'un des deux est sans trajet) ; `leaving` rend « nulle part
  jusqu'à la fin de l'événement » (`(None, fin, "")`, comme un retour par ses propres moyens)
  au lieu de rejoindre un tel lieu prévu ou une base changée pendant l'événement, et quand le
  lieu prévu où se tient l'événement finit sans trajet avant l'événement suivant (le trajet
  suivant part alors de la base) ; `_leaves_from` ne part jamais de la fin d'un lieu prévu
  quitté autrement ; le modèle (`_Network.pause`) prend ce même arrêt sans trajet. Le
  validateur reçoit ces changements (`validate_journeys(moved=...)`) hors des arrêts :
  conduit au lieu prévu dès son début, d'où qu'il vienne ; ramené à sa base à sa fin s'il y
  est ; un arrêt pendant lequel la base change sans trajet pour lui (`leaving`) le laisse à
  sa base à sa fin (`Stop.base`), un arrêt qui commence à cet instant le garde (une activité
  au même lieu juste après : il y reste, puis rentre par un trajet). Le fuzz long du 07/12
  (`variants` 150 à 749) a trouvé six cas, corrigés et couverts par
  `test_a_change_with_no_journey_follows_where_the_user_is` : 172, 174, 184, 268 et 449 (un
  retour sans trajet appliqué alors que l'utilisateur était ailleurs, un changement sans
  trajet pendant un engagement) ; 636 (le trajet du changement suivant partait avant un
  changement sans trajet : celui-ci est désormais fait plus tard comme les autres,
  `_made_later`, le lieu prévu jamais atteint étant signalé). Ce dernier correctif masquait
  le report d'un changement dont le trajet arrive après un changement suivant sans trajet
  (`variants` 737, modèle sans solution, et 838, trajets qui se chevauchent : au père jusqu'à
  16:30, à 90 min, conduit au club à 16:40) : un changement sans trajet compte désormais
  comme un départ à son instant, les deux changements se font ensemble
  (`test_a_journey_arriving_after_a_change_with_no_journey_is_made_with_it`). La règle du
  retour ne s'y applique pas : pas de départ de la base à comparer, l'utilisateur est pris là où il est
  (décision prise seul, comme pour un engagement rejoint par ses propres moyens).
  `set_planned_location` et la liste des lieux prévus ne montrent ces champs que faux (comme
  `views.travel_out` pour une activité) ; l'aperçu ajoute « sans trajet aller » / « retour par
  ses propres moyens ». Description de
  l'opération et consigne de Lia : début et fin tels que dits (jamais une journée entière par
  défaut), fin inconnue demandée, dormir ailleurs = un lieu prévu qui couvre la nuit, un
  trajet sans rien à faire sur place = un lieu prévu (aller oui, retour non), jamais une
  activité. Le réglage orphelin `home_place_id` (lu par rien depuis 0.6.4) est supprimé par
  la même migration (la descente ne le rétablit pas). Le fuzz `variants` tire aussi ces deux
  champs (flux à part : les autres tirages restent ceux des relecteurs). La limite notée ici
  (un événement au lieu prévu puis un autre après sa fin le même jour gardaient le trajet
  direct, sans juger la règle du retour à la fin du lieu prévu) est levée par la règle unique
  du retour (revue du 07/12,
  `test_after_an_event_at_a_planned_location_its_end_follows_the_rule_of_the_way_back`).
- Séances de 60 à 120 min par défaut pour toute activité fractionnée, étude ou tâche
  (décisions de l'utilisateur du 07/12, au lieu de 30 à 90 : « tout à 60-120 car il n'y a que
  les cours qui utilisent cela ») : une seule paire de valeurs par défaut,
  `const.MIN_SESSION_MINUTES` et `SESSION_MINUTES` (`catalog._bounds`). Migration de données
  0037 : une activité d'étude ou de tâche, ou le gabarit d'une série d'étude ou de tâche
  (source de ses occurrences suivantes, ajouté par décision prise seul), encore exactement à
  30/90 passe à 60/120, la descente fait l'inverse aux mêmes conditions ; les bornes énoncées
  restent.
- Recalcul et refus (A6, §3, §8, partie C) : la consigne de Lia ne fait plus appeler `plan_now`
  après des changements (le code recalcule en fin de tour, pour l'aperçu et à la
  confirmation) ; la description de `plan_now` le dit aussi. `replay` rend l'effet des étapes
  et les nouveaux problèmes (l'écart complet seulement pour une réorganisation `global`, déjà
  montré par l'aperçu sinon), que la confirmation annonce (plus de second recalcul ni de
  « Planning inchangé »). Un refus termine le tour (D3, garde `refused` dans `stage` et pour
  `clarify_request`/`resume_request`) : plus de « Planning mis à jour : trajets recalculés »
  ni de nouvel aperçu après un refus.
- Une seule demande en attente par fil, cumulative (décision de l'utilisateur D4, §9 et A7
  de l'analyse du 07/12) : une nouvelle demande s'ajoute à celle qui attend (§4) au lieu d'en
  créer une seconde ; l'aperçu montre l'ensemble, l'accord ou le refus porte sur tout. Même
  mécanisme que `resume_request` (étapes rejouées avec leurs identifiants, `_propose`,
  `_suspend`, `_save`, `_close`), généralisé à `finish`, `clarify_request` et à
  l'interruption ; supprimés : la règle « une nouvelle demande n'en remplace aucune », le
  choix entre plusieurs demandes du fil (consigne, données du message) et le marqueur
  `resumed` du tour. Cas limites décidés par l'agent : demande expirée ou d'un autre fil non
  concernée ; plusieurs demandes déjà en attente dans un fil avant cette version : la plus
  récente est celle du fil, les autres expirent seules (15 min pour un aperçu, 24 h pour un
  brouillon). Décisions de l'utilisateur du 07/12 en réponse à la revue de G6 et G2 :
  - plus aucune application directe en conversation : une création simple et isolée, un
    rappel, du travail déclaré, un compte rendu d'activité ou un accusé de notification
    passent aussi par un aperçu et rejoignent la demande qui attend dans le fil (ils ne la
    rendent plus obsolète à l'accord, R5) ; supprimés : le prédicat `_requires_approval`, la
    propriété `direct` du catalogue, l'état `simulated` du tour, le recalcul de fin de tour
    après un changement direct et le fait « Fait : … ». Seul un recalcul sans option demandé
    par l'utilisateur (`plan_now`) reste appliqué dans le tour. Les écritures des services
    (`/v1/operations`) et les recalculs du worker n'utilisaient pas ce prédicat : inchangés ;
  - brouillon en attente + nouvelle demande (M1, R2) : tout reste dans le brouillon, sous sa
    question (`_suspend`), au lieu d'un aperçu confirmable qui laissait la question sans
    réponse ; l'aperçu de l'ensemble vient avec la réponse (`resume_request`) ;
  - nouvelle demande qui ne peut pas s'ajouter à l'aperçu en attente (M2, R1) ou tour
    interrompu pendant qu'il attend (m1, R3) : l'aperçu reste tel quel et confirmable (plus de
    brouillon « Que faut-il compléter ? » à sa place) ; la réponse le dit, sans numéro d'étape
    du lot fusionné. Un tour interrompu pendant qu'un brouillon attend y ajoute ses
    changements, sous la question du brouillon (remplacé le 08/12 : il n'y ajoute rien) ;
  - refus + autre demande dans le même message (M3, R4) : la garde `refused` (G2) est gardée
    pour tout refus et la réponse l'annonce une fois (« Rien d'autre n'est préparé après un
    refus : redites votre autre demande. »), même quand les faits remplacent le texte du
    modèle (`_close` compris).

  Décision de l'agent : une précision (`clarify_request`) d'une nouvelle demande pendant
  qu'un brouillon attend pose les deux questions (celle du brouillon d'abord), pour que rien
  d'incomplet ne devienne confirmable. Non retenu (m2 de la revue) : empêcher un `plan_now`
  du modèle après un accord, règle nouvelle non demandée. Vérifié par les tests ciblés
  (`test_assistant.py`, `test_assistant_characterization.py`, `test_decisions.py`,
  `test_operations.py`, `test_review_gaps.py`, `test_without_gemini.py`,
  `test_api_planning.py`, contrat Home Assistant) ; non vérifié avec le vrai Gemini.
- URL iCal dans Home Assistant (point 5 de la file, réponse 14 de `u/brief-lieux.md`, option
  B). Route technique `/v1/ics` (`api/ics.py`), hors catalogue, sur le modèle de `/v1/llm` :
  `PUT` (`SecretStr`, https seulement, `null` efface ; corps validé dans la route avec des
  détails Pydantic sans `input`, le 422 de FastAPI citant sinon la valeur), `GET`
  (`configured` et l'entrée `ics_sync` de `job_statuses`). Réglage `ics_url` en clair dans
  `app_setting` (donc dans les sauvegardes), audit sans la valeur, jamais lu par le catalogue.
  Le worker lit l'URL en base à chaque tour (`tick` rend l'URL lue ; base indisponible : l'URL
  du tour précédent, la boucle continue et chaque job enregistre sa panne) et synchronise une
  URL différente de celle du tour précédent sans attendre l'intervalle : l'API ne peut pas lancer
  `ics_sync` elle-même (contrat d'import, `api` et `worker` indépendants). Retirés : le secret
  `tempo_ics_url` et `TEMPO_ICS_URL` (`WorkerSettings.ics_url`, avertissement de démarrage,
  pile, scripts de secrets, README), sans lecture du secret en repli. Intégration : champ URL
  jamais prérempli (même après une erreur ; vide = inchangé), case « effacer » quand une URL
  est enregistrée, dernière synchronisation dans la description des options, champs absents si
  le backend ne sert pas `/v1/ics`. Tests : `test_ics_settings.py` (écriture seule, lectures du
  catalogue et audit sans l'URL, 422 sans la valeur, synchronisation au tour suivant, journaux),
  contrat HA, `test_soak` (URL en base), flux d'options HA. Décisions prises seul : contrôle
  https à l'enregistrement (la règle de `fetch_ics`, signalée sur le champ), synchronisation au
  tour suivant du worker plutôt que dans l'API, cours importés gardés quand l'URL est effacée.
  Marche à suivre après la mise à jour : README, étape 13 du déploiement.
- 08/12 : URL iCal affichée en clair dans les options de HA (demande de l'utilisateur) :
  `GET /v1/ics` rend `url` (seule route qui la rend ; journaux, audit et catalogue toujours sans
  elle), champ prérempli avec l'URL enregistrée, champ vidé = URL effacée, case « effacer »
  retirée ; l'adresse publique de l'agenda suivait déjà cette règle. Tests :
  `test_ics_settings.py`, contrat HA, flux d'options HA.

### Point 4 : retouches de la contre-revue (07/12/2026)

Contre-revue de `bcf5b45` (refusée). Un commit par constat ; les tests changés le sont parce
qu'ils figeaient un trou ou l'ancienne règle, cités ici.

- Vérification ajoutée au fuzz (décision de l'agent principal, question 5 de la contre-revue :
  un lieu prévu atteint après son début rend toujours le plan partiel, avec une alerte) :
  `tests/test_chain_fuzz.late`, appliquée par `problems` (test et `benchmarks/chain_fuzz.py`)
  à tout plan dit complet : l'utilisateur est au lieu prévu (avec trajet aller, la base
  changeant vers lui, l'un des changements calculés) à son début. Depuis la revue du point 4
  (m1), elle juge sa position par le validateur des trajets lui-même (`validate_journeys`,
  le début du lieu prévu ajouté comme un arrêt d'un instant, avant ce qui part alors) : avant,
  elle ne retenait qu'un trajet routé en route à ce début et ratait un lieu prévu atteint sans
  aucun trajet (M-A ci-dessous) ou par un trajet parti après. Décision de l'utilisateur
  (07/12, « fuzz seulement ») : cette règle est vérifiée par le fuzz seul, pas par le
  validateur de production (qui rendrait invalide, donc non publié, un plan que la chaîne doit
  signaler). Un lieu prévu qui commence pendant un engagement ailleurs, à son début ou à sa
  fin reste rejoint après lui sans alerte (§7, inchangé). Exception explicite, décision de
  l'utilisateur (07/12, m2 de la revue du point 4 : « Non, plan complet sans alerte ») : une
  présence déclarée à la résidence atteinte en retard (maison de 15:00 à 18:00, arrivée à 15:20
  après un cours fini à 14:50) n'est pas signalée ; rester à la base n'est pas un changement
  (B4, `engine._changes`), le plan reste complet (`test_no_return_issue`, caractérisation).
- M1 et M2 (retards non signalés) : `leaving` ne fait plus qu'un appel à `_back_to` et en
  déduit destination, heure limite et ancre (`stay-in:` et son début pour un lieu prévu qui
  commence après l'événement, `engine.joins` ; sinon l'ancre du changement pendant
  l'événement, `home:<jour>`/`back:<lieu>` le soir, `home:<événement>`). Retirés : la
  branche « la base change pendant l'événement » qui partait vers un lieu prévu plus tardif
  sans heure limite (club prévu à 21:05 atteint à 21:30, dit complet), le retour du soir vers
  un lieu prévu du lendemain sans heure limite (ami dès 00:10 atteint à 00:30, dit complet),
  la recherche à part du lieu prévu suivant (avec sa propre règle `_fits`/
  `_change_departure`) et celle du retour sans trajet avant l'événement suivant (cas d'une base
  où l'utilisateur est déjà). Le modèle suit : l'arrêt `home` d'une activité insérée vers un
  lieu prévu qui commence a la même heure limite (`_Network.pause`), une activité du soir est
  donc placée pour que le lieu prévu de la nuit soit atteint à temps
  (`test_an_activity_is_placed_so_that_the_planned_location_after_it_is_reached`).
  `_leaves_from` juge la fin d'un lieu prévu par `_back_to` (un appel au lieu de son propre
  calcul du retour). Changements de comportement : un lieu prévu à la résidence où la base
  est déjà n'impose plus d'y être à son début (ce n'est pas un changement, §7 ; avant, la
  branche à part l'imposait). Tests :
  `test_a_planned_location_beginning_before_the_user_is_home_is_reached_directly` (partiel,
  `no_return`), `test_a_planned_location_beginning_after_the_evening_is_reached_by_its_start`,
  le test du modèle ci-dessus (rouges avant) ; changés : `test_no_return_issue`
  (caractérisation : ancre `home:class-9-10`, la présence à la maison n'étant pas un
  changement), `test_an_impossible_way_back_from_a_commitment_under_way_is_reported` (lieu
  prévu chez l'ami à 17:10 au lieu de la maison à 17:00, même garantie),
  `test_a_change_with_no_journey_follows_where_the_user_is` (premier cas : cours jusqu'à 13:00,
  pour tester encore « au campus quand le lieu prévu finit » ; le cas du cours jusqu'à 11:00,
  rétabli par la revue du point 4, M-A ci-dessous). Décision prise seul : `_Network._joined`
  ignore un lieu prévu qui ne change pas la base (sinon il cherchait un trajet de la maison à
  la maison et rendait l'arc impossible). `_Network._returns` garde `_back_to` sans événement
  suivant : le modèle juge lui-même la dernière base avant l'activité suivante (`departs`,
  `solver._rule`), commenté.
- M3 (régression : trajets qui se chevauchent, `variants` 40759, et fausse correspondance
  impossible) : pour un événement avec un lieu de départ, le départ compté par la règle du
  retour est le début du trajet depuis ce lieu (décision de l'agent principal : l'utilisateur
  doit y être à ce moment), plus le début de l'événement ; sans trajet (par ses propres
  moyens, ou lieu de départ au lieu même) il reste le début. `_departure` est le seul calcul
  de ce départ : `_leaves`, son double sans heure à l'heure ni cas impossible, est retiré
  (`_joined_after` et `_made_later` passent par `_early` ; un départ inconnu n'y compte pas
  comme un départ trop tôt, voir M4). Le solveur lit le même départ (`departs`). Tests :
  `test_the_departure_from_a_departure_place_is_its_journey` (rouge avant) ; changé :
  `test_the_journey_there_leaves_from_its_departure_place` (intégration), qui figeait le
  retour à la maison à 12:30 avant un départ de chez Léa à 13:20.
- M4 (chez l'ami jusqu'à 12:00, « je rentre avec ma mère », puis club à 12:10 à 30 min : plan
  dit complet sans trajet vers le club). Décision de l'agent principal : un changement sans
  trajet (`_taken`) ramène seulement à la base, à son instant ; le lieu suivant avec trajet
  aller a son trajet depuis la base et une arrivée en retard est signalée. `_made_later` ne
  fait plus jamais un changement sans trajet plus tard (il reste un départ à son instant pour
  le changement d'avant, `variants` 737 et 838), et le trajet d'un changement hors chaîne part
  une fois l'utilisateur à la base d'avant (`_since` dans `_base_changes`, la règle déjà
  écrite au §7 « ce trajet part une fois l'utilisateur à la nouvelle base »). Même chose pour
  un lieu prévu où l'utilisateur est conduit (« présent au lieu dès son début d'où qu'il
  vienne ») : le dernier cas de `test_a_change_with_no_journey_follows_where_the_user_is`
  (conduit au campus à 17:30, réunion chez l'ami à 18:00) devient partiel, la réunion atteinte
  trop tard depuis le campus, au lieu de faire les deux changements ensemble. Un départ
  inconnu (`_departure` None : base inconnue, ou trajet impossible tel que le modèle l'a
  retenu) ne compte plus comme un départ trop tôt (`_early`, correction de M3 : à la
  publication, le trajet impossible retenu par le modèle reportait sinon un changement que le
  calcul avait fait à l'heure, et son trajet disparaissait). Test changé :
  `test_a_change_with_no_journey_takes_the_user_back_to_the_base_only` (ancien
  `test_a_change_with_no_journey_is_made_later_like_the_others`).
- Fuzz long de la contre-revue, `variants` 40223 (« anchor repeated: switch:2026-12-11 »,
  déjà sur 88cc993, avant le point 4) : maintenant au milieu d'une sortie de nuit, le jour de
  changement d'avant (heure inconnue) manquait à `_switches`, qui partait de maintenant ; la
  fin de ce jour prenait l'ancre du jour suivant (`_change_anchor` retombe sur la date de
  l'instant), déjà celle du changement de résidence de ce jour. `_switches` part de la veille
  de maintenant (`_changes` ne garde toujours que les changements après maintenant).
  `test_the_change_day_before_now_keeps_its_own_anchor` (rouge avant).
- `variants` 41351 (invalide, « journey Campus -> Maman leaves campus but the user is at
  home », depuis les champs aller/retour des lieux prévus du point 4) : un lieu prévu « je
  rentre avec ma mère » commencé et fini pendant un cours au même lieu laissait la même base
  au début et à la fin du cours ; la chaîne et le validateur ne cherchaient le changement sans
  trajet que quand la base différait, d'où un retour depuis le campus alors que l'utilisateur
  était ramené à la maison. Un seul critère pour les deux : `engine._taken_back` (le dernier
  changement pendant l'événement ou à sa fin, sans trajet pour l'utilisateur là).
  `test_taken_back_from_a_planned_location_ending_with_an_event_there` (rouge avant).
- `variants` 40448, 40503 et 40846 (invalides, depuis les champs aller/retour des lieux
  prévus du point 4 : leurs tirages ont un lieu prévu sans aller ; les mêmes tirages sans ces
  champs passent sur 88cc993) : corrigés par la réécriture de `leaving` (M1/M2), sans autre
  changement. Les graines trouvées par le fuzz long (737, 838, 10238 et celles de la
  contre-revue) sont rejouées par `test_random_chains_are_never_invalid[long-fuzz]` (rouges
  sur `bcf5b45` : toutes sauf 737, 838 et 10238, déjà corrigées, et 355 et 449, régressions
  de cette contre-revue). m4 : une graine sans solution y est rejouée
  une fois les autres faites, comme le banc (sous `-n 8`, les premières graines d'un
  processus manquaient leur budget de 1 s).
- Fuzz long de la contre-revue (`variants` 42000-42299, `extended` 42000-42299, `variants`
  150-749 et les graines citées) : deux régressions de `f10928f`, corrigées chacune à sa
  source. `variants` 449 (invalide) : `_back_to` jugeait la fin d'un lieu prévu sans retour
  comme si l'utilisateur y était, alors que les bases d'avant étaient passées et qu'il était
  encore au lieu de l'événement : aucun trajet vers le lieu prévu suivant, ou retour au
  premier après sa fin avec un plan dit complet ; `_taken` reçoit ce lieu
  (`test_a_planned_location_left_with_no_way_back_takes_the_user_only_from_there`).
  `variants` 355 (ancre répétée) : une base inconnue (jour de changement sans heure) était
  passée vers le lieu prévu suivant, même le lendemain après-midi, l'utilisateur y allant la
  veille au soir ; ce passage, ajouté par `f10928f` sans test qui l'exige, est retiré : une
  base inconnue arrête la règle, comme dans `bcf5b45`
  (`test_an_unknown_base_overnight_is_never_passed_for_a_planned_location`).
  `variants` 42074 (dit complet, signalé aussi sur `bcf5b45`) : faux positif de la
  vérification du fuzz, qui lisait la base des données déclarées ; les dix minutes chez le
  père entre deux lieux prévus à la maison sont faites avec le début du second
  (`planner._circuit`), l'utilisateur reste à la maison et rentre d'une activité pendant
  celui-ci. La vérification lit les données avec lesquelles la chaîne est faite.
- Mineurs : m2, `_Network._returns` garde `_back_to` sans événement suivant, commenté (le
  modèle juge la dernière base lui-même) ; m6, docstring de `_Builder.moments` remise à sa
  place, `isinstance` répété retiré de la coupe d'une période (`catalog`).
- Simplifications sans changement de comportement (complexité cognitive, complexipy, avant →
  après la contre-revue) : `leaving` 36 → 26 (un seul appel à `_back_to`) ; `route_outings`
  71 → 41 (la partie routée devient `_route`, avec `_origin_unknown` et `_no_journey`) ;
  `_Builder._linked` 48 → 28 (la règle du retour du lien devient `_Builder._back_rule`, même
  modèle CP-SAT, variables créées dans le même ordre) ; `_leaves` retiré. `_leaves_from`
  (8 → 6) n'en est pas une : il juge la fin d'un lieu prévu par `_back_to` (M1/M2), donc avec
  son départ depuis le lieu de départ de l'événement suivant et ses trajets à l'heure
  (`on_time`, M3), un changement de comportement. Non réduits : `_stay`/`_joined_after` de `_made_later` (la règle ne s'applique qu'à
  la fin d'un lieu, `_stay` ; passer par `_back_to` changerait les reports d'un changement de
  résidence ou d'un lieu prévu qui commence, qui ne demandent que d'être à la base avant de
  repartir).
- Décisions de l'agent gardées (prises par l'auteur de `bcf5b45`, sans instruction de
  l'utilisateur, qui peut les changer) : une résidence où l'utilisateur ne peut pas rester
  1 h 30 avant le changement de base suivant est passée (il va directement à la base
  d'après) ; un lieu prévu en vigueur n'est jamais passé (après un cours fini à 11:00, retour
  chez l'ami jusqu'à la fin du lieu prévu à 12:00, même pour 30 min) ; un engagement tenu à la
  base même compte son début comme départ (pas de trajet).

### Point 4 : retouches de la revue (07/12/2026)

Revue de `eaef313`.

- M-A (chez l'ami de 9:00 à 12:00 « je rentre avec ma mère », club dès 12:00 avec trajet
  aller : plan dit complet sans aucun trajet vers le club, l'utilisateur téléporté). Le cas
  de M4 avec un écart nul : `_taken` est vrai à 12:00 (la fin sans retour) et `_move` ne
  rendait rien, le changement vers le club passant pour un changement sans trajet ; le
  validateur recevait la même téléportation (de chez l'ami au club). Décision de
  l'utilisateur (décision 2, la même que M4) : un retour sans trajet ramène seulement à la
  base, à son instant ; le lieu prévu suivant a son trajet depuis cette base, avec son début
  pour heure limite, et le retard est signalé (plan partiel). Une seule règle :
  `engine._taken_to` donne où un changement sans trajet conduit l'utilisateur (le lieu prévu
  où il est conduit, sinon la base comme si aucun lieu prévu ne commençait à cet instant) ;
  `_move` part de là, pas avant cet instant (aucun trajet quand c'est la nouvelle base, comme
  avant), et le validateur (`moved` de `_validate`) y place l'utilisateur. Même défaut quand
  un événement chez l'ami finit à 12:00 ou après (`_taken_back` : pas de retour) : le
  changement passait pour un arrêt de la partie de chaîne en cours (`_covered`), qui ne le
  rejoint pas ; il n'en est plus un, son trajet part une fois la partie finie. `_made_later`
  écarte un changement sans trajet par `_taken` (avant, par l'absence de trajet, ce qui
  revenait au même). Tests rouges avant :
  `test_a_change_with_no_journey_takes_the_user_back_to_the_base_only` (cas du club dès
  12:00) et, dans `test_a_change_with_no_journey_follows_where_the_user_is`, le cas rétabli du
  cours de 10:00 à 11:00 (retour chez l'ami, lieu prévu en vigueur jamais passé, ramené à la
  maison à 12:00, club atteint depuis la maison en retard, `impossible_connection` ; sur
  `bcf5b45`, campus → club directement ; sur `eaef313`, aucun trajet vers le club) et les cas
  d'une réunion chez l'ami jusqu'à 12:00 et 13:00 ; tous ses cas vérifient maintenant aussi
  les alertes et le statut.
- m1 : vérification `late` du fuzz par le validateur des trajets (entrée de la contre-revue
  ci-dessus), limitée aux lieux prévus qui commencent avant l'horizon (`_base_changes` ne
  planifie pas les changements d'après, `extended` 46122) ; elle trouve M-A sur `eaef313`.
  Fuzz long (`variants` et `extended` 46000-46299, graines rejouées) : un seul constat,
  `variants` 46112, non déterministe (budget du solveur sous charge), déjà sur `eaef313` et
  non corrigé (hors de M-A) : une activité au campus finie à 21:45, une séance sans lieu « départ
  depuis » l'ami à 22:30 et un lieu prévu chez l'ami dès 22:30 ; aucun trajet vers l'ami, plan
  dit complet (l'utilisateur reste au campus).
- m4 : l'entrée des simplifications de la contre-revue (`_leaves_from`) et la description du
  premier cas du test ci-dessus, corrigées.
- Audit du 07/12 : le seuil de 1 h 30 (`const.HOME_STAY`) est appliqué à quatre endroits,
  `engine._fits` et `engine._stay` dans la chaîne, `_Builder._rule` et `_Builder._back_rule`
  dans le solveur. Le solveur traduit en contraintes la décision de `engine._back_to` ;
  `_stay` en reste séparé par choix documenté (entrée de la contre-revue ci-dessus, « Non
  réduits »). Duplication assumée, gardée par le fuzz de chaîne (`tests/test_chain_fuzz.py`).
- 0.11.0 (07/12, non publiée) : intégration Home Assistant fusionnée dans ce dépôt avec son
  historique Git (`custom_components/tempo` et `hacs.json` à la racine, projet de tests dans
  `homeassistant/`, workflow `validate.yml` adapté) ; le contrat avec le vrai client
  (`tests/integration/test_ha_contract.py`) s'exécute désormais avec la base de test, donc en
  CI, sans variable ; une seule version backend et intégration. **Non vérifié** : installation
  par HACS depuis `mtx26/Tempo` (racine chargée de fichiers non HA, `render_readme` qui affiche
  le README du dépôt) et passage d'une installation venue de `tempo-homeassistant` en gardant
  l'entrée de configuration ; à essayer sur un Home Assistant de test avant la production, une fois la release v0.11.0 publiée (HACS installe depuis la dernière release ; les précédentes ne contiennent pas l'intégration).
- 08/12 : jetons par service et `/mcp` (§2) : lectures, puis demandes de Claude en attente
  (`propose_changes`, `confirm_changes`), testés avec le client officiel `mcp` sur HTTP réel
  (`tests/integration/test_mcp.py`) ; non essayé depuis Claude (pas encore exposé ni déployé).
  L'aperçu, de Lia comme de Claude, nomme les changements sensibles (carte du 08/12) :
  « Déverrouillage de », « échéance dépassée (prévue le …) » quand l'échéance d'un travail
  est repoussée ou retirée, et « Recalcul de tout le planning » en tête d'un recalcul global.
  Les demandes de Claude en attente restent visibles dans Home Assistant (`list_proposals`,
  compteur du résumé) avec `requested_by: claude` ; leur notification dit de les confirmer
  dans la conversation avec Claude (carte du 08/12). Claude ne peut pas garder une activité
  en place (`keep_activities`).
- 08/12 : outil de lecture `free_time` (§4), sur le planning publié tel que `get_schedule` le
  montre (`test_operations.py::test_free_time_is_the_empty_time_of_the_published_plan`).
- 08/12, étape 7.2.2a : la pile de production (`stack.yml`, `.env.example`,
  `make_swarm_secrets.py`, `push_secrets.sh`, `backup/restore_drill.sh`), à l'identique hors
  commentaires et valeur d'exemple, et son guide de déploiement, adapté, passent dans le dépôt public
  [mtx26/maison](https://github.com/mtx26/maison) (carte du 08/12). Sa CI lit la pile telle que Docker la
  comprend (`docker compose config`, `docker stack config`) et exécute chaque image publiée
  pour lire ses classes de réglages (`tests/contract/check_stack.py`) : mêmes vérifications que
  `test_deploy_settings.py`, coachbox compris ; ce test ne lit plus que `compose.dev.yml`. Le
  README de Tempo décrit le contrat de ses images. Production inchangée (même pile interprétée,
  seule la valeur d'exemple de `COACHBOX_SINCE` diffère).
- 08/12, étape E2 du plan A (Lia hors de Tempo, cartes du 08/12) : un tour peut être mené appel
  par appel par un client qui le garde (`requests.start_turn`, `turn_call`, `end_turn`,
  `interrupt_turn`, état `TurnState` en JSON). Chaque appel reconstruit le tour (changements,
  recalculs à publier, décisions et contrôles rejoués avec leurs identifiants ; lectures et
  simulations recopiées), exécute l'appel, puis annule tout. Seul l'appel qui termine le tour
  (texte final, interruption, `clarify_request`/`resume_request` réussis) est rejoué pour de
  vrai et gardé ; un contrôle en échec l'est aussi, puis annulé (il refait donc les recalculs
  du tour, calculés à nouveau à la fin : un échec du modèle, rare ; le simuler d'abord
  coûterait un recalcul de plus à chaque reprise réussie). Dans un appel simulé, un recalcul à publier n'est pas calculé (« un seul
  calcul », carte du 08/12 : il l'est à la fin du tour, donc une lecture du même message voit le
  planning d'avant) et une décision est appliquée sans son recalcul (le modèle lit sa réponse
  sans les « Attention : … », et sans les contrôles faits à l'application : une décision lue
  « Confirmé » peut finir interrompue, ce que dit la réponse finale). Un recalcul différé est
  journalisé comme accepté dans l'appel simulé ; son résultat à la fin ne l'est pas. Ce qu'une
  lecture écrirait est annulé. Le même nombre de recalculs qu'aujourd'hui, sauf après un
  contrôle en échec (`test_turn_protocol.py`). La boucle `ToolLoopAssistant` passe par un port
  (`LiveTurn` en service, `ProtocolTurn` pour ce chemin) : tout le corpus de conversation
  (`test_assistant.py`, `test_assistant_characterization.py`) tourne avec les deux ; trois
  attendus diffèrent sous `ProtocolTurn`, pour les deux choix ci-dessus. Mesure préalable
  (copie de test du 07/12, routage simulé) : un recalcul de conversation prend tout son budget,
  20 s (p50 20,3 s local, 20,2 s global).
- 08/12, étape E3 du plan A : `/mcp` sert Lia avec son jeton (`tempo_lia_token`, §2, serveur
  MCP de Lia), vérifié avec le client `mcp` officiel sur HTTP réel (`test_mcp_lia.py` : outils
  et consigne de Gemini, aperçu puis « oui », refus, précision puis reprise, interruption, tour
  sans fin, même clé). Lia elle-même (dépôt maison) n'existe pas encore (E4) ; la pile de
  production ne définit pas ce jeton : rien n'est servi à Lia en production.
- 08/12, étape E4 du plan A (en cours) : Lia existe dans `maison/lia` (boucle, adaptateur
  Gemini, client MCP de Tempo, API de Home Assistant au contrat de `/v1/conversation`,
  historique SQLite). Avec `TEMPO_TEST_LIA_REPO`, tout le corpus de conversation passe aussi par
  la boucle de Lia sur le tour gardé appel par appel (mêmes attendus que `ProtocolTurn`) ; Lia
  est aussi vérifiée contre un vrai Tempo sur HTTP (tests de maison). Non déployée.
- 08/12, incidents de Lia en production (0.16.0) : un tour interrompu ne laisse plus de
  brouillon (décision de l'utilisateur, remplace la règle du 07/12 « un tour interrompu
  pendant qu'un brouillon attend y ajoute ses changements ») ; `place_id` `""` retire le lieu
  à la création comme à la modification, pour toutes les portées d'une série (il violait la
  clé étrangère) ; consignes du lieu, de l'alternance, de la décision et de `delete_place`
  (§4, §7). Tests : `test_turn_protocol.py`, `test_assistant.py` (interruptions). Un banc des
  modèles Gemini sur ces cas guide le choix du modèle de Lia.
- 08/12, demandes de l'utilisateur (0.16.2) : un entraînement par jour — le calcul ne place
  jamais un entraînement flexible le jour d'un autre entraînement ; deux le même jour ne
  viennent que de sa décision (fixés ou verrouillés) (§8, contraintes dures). Tests :
  `test_engine.py` (trois cas), `test_validate.py`. Description des trajets réécrite pour être
  lisible et identique dans le flux iCal et Home Assistant (`describe_travel`, §3 `api/`) :
  l'intégration affiche le texte du backend seul ; `describe_legs` et le repli de
  l'intégration supprimés. Tests : `test_calendar_lines.py`, `test_access.py`,
  `homeassistant/tests/test_calendar.py`.
- 09/12, incident en production (0.16.3) : un trajet long (2 h 25) entrait dans le contrôle de
  départ alors que son cours était encore à plus de 2 h ; le recalcul demandé, la position
  éloignée de l'origine prévue, gardait cette origine (le planificateur n'utilise la position
  GPS qu'à 2 h du début, `first_origin`), puis le même statut n'en redemandait aucun. Le
  contrôle ne demande ce recalcul qu'une fois la position utilisable par le planificateur
  (`_uses_position`). Décision de l'utilisateur : atteindre un autre lieu connu recalcule le
  plan depuis ce lieu, quelle que soit l'heure (§7, `place_at`, `_follow_phone_place`). Tests :
  `test_worker.py` (deux cas).
- 10/12, demande de l'utilisateur (0.16.5) : le bus de 7h14 de Beaumont arrive à Mons Lycée
  (8h07, campus à 10 min à pied) avant la gare ; l'accès enregistré du campus (Gare de Mons,
  15 min) le faisait arriver à 8h32, au-delà de la tolérance du cours, d'où « Correspondance
  impossible ». Un accès enregistré est désormais un chemin parmi d'autres (§7, point d'accès) ;
  les profils des lieux avec accès sont reconstruits (`context_hash`). Coût : jusqu'à quatre
  recherches MOTIS par régime au lieu d'une. Tests : `test_access.py`, `test_itinerary.py`,
  `test_travel_profile.py`, `test_planner_characterization.py`, `test_residences.py`,
  `test_travel_profiles.py`. `test_api_planning.py::test_activities` place son entraînement en
  2036 (l'API compare à l'horloge réelle ; il échouait depuis le 10/12 et a bloqué la CI de
  la 0.16.4, jamais publiée).
- 10/12, demande de l'utilisateur (0.16.6) : notifications trop nombreuses, trop longues et
  incompréhensibles (captures du matin : « Retard prévu… avis associé par MOTIS
  (STOP_MOVED)… », deux « point à vérifier » pour le même cours, la même alerte remise deux
  fois). Textes courts des alertes et rappels de départ avec le véhicule et son heure, le
  prochain qui y mène en cas de retard (D15) ; une notification par engagement (clé sur son
  début officiel : la fin du bloc de trajet changeait avec la tolérance et les replanifications,
  d'où une nouvelle étiquette et un doublon) ; plus d'alerte propre à une position ou un routage
  inconnus (les rappels le disent) ; « correspondance impossible » à moins de 2 h laissée au
  contrôle de départ ; sur le téléphone, une notification en direct par trajet (Live
  Activity), mise à jour sur place et close au début du cours. Tests : `test_departure.py`,
  `homeassistant/tests/test_notify_bridge.py`, `test_worker.py` (dont
  `test_an_imminent_impossible_connection_is_left_to_the_departure_check`),
  `test_review_gaps.py`. Puis, décisions de l'utilisateur du même jour : une activité que le
  planning peut déplacer (entraînement, étude) n'a plus d'alerte de retard et garde une seule
  notification, renvoyée à son nouvel horaire ; plus de notification « Séance manquée » ; la
  notification en direct est close même après un redémarrage de Home Assistant. Test sur
  l'iPhone par une automatisation temporaire (retirée), rendu non confirmé à la publication.
- 10/12, demande de l'utilisateur (0.17.0) : savoir s'il est dans le bus. La position du
  téléphone comparée à la ligne des arrêts du trajet à l'heure où le véhicule roule (D15) : à
  bord, plus d'alerte ; dans le dernier véhicule, la notification en direct se ferme ; sinon le
  contrôle de départ donne le prochain véhicule. Position demandée au téléphone toutes les
  2 min autour du départ. Limites : la ligne droite entre deux arrêts approche le tracé réel
  (300 m de marge) ; à bord, un retard qui fait manquer la correspondance n'est pas signalé ;
  les trajets enregistrés avant la 0.17.0 n'ont pas les arrêts (le suivi commence avec les
  trajets suivants). Tests : `test_worker.py`
  (`test_on_board_follows_the_ride_and_ends_the_live_notification`), `test_departure.py`,
  `test_motis.py`, `homeassistant/tests/test_notify_bridge.py`.
- 11/12, demande de l'utilisateur (0.18.0) : dans un autre bus que prévu (le planning n'avait
  aucun trajet, correspondance jugée impossible), Tempo ne le voyait pas et disait « Retard,
  pars à 7h46 ». La comparaison maison à la ligne droite entre les arrêts (0.17.0, `Leg.stops`)
  est remplacée par la recherche des véhicules de MOTIS (`map/trips`, D15) : n'importe quel
  véhicule, tracé réel, temps réel ; vérifiée sur le trajet du 11/12 (position de 7h33 :
  le seul véhicule trouvé, le bus E110, 1 min en retard sur ses horaires d'où
  `VEHICLE_SLACK`, réponse enregistrée dans `tests/fixtures/motis_map_trips_e110.json`). Vu deux
  fois en deux endroits avec le même véhicule avant d'être à bord (revue indépendante : un bus
  qui passe ou qu'on attend ne doit pas clore le suivi) ; recherche seulement une fois parti du
  lieu de départ du trajet (demande du 11/12). Les trajets enregistrés en 0.17.0 gardent leurs
  arrêts (`stops`) dans `/v1/schedule` jusqu'au prochain plan. Approche voisine :
  PublicTransitSnapper (Université de Fribourg). Tests : `test_worker.py`
  (`test_on_board_follows_the_ride_and_ends_the_live_notification`,
  `test_on_board_another_vehicle_than_planned`), `test_motis.py`
  (`test_vehicles_near_a_point_at_a_time`).
- 11/12, demande de l'utilisateur (0.18.1) : à bord, une correspondance ratée n'était pas
  signalée. À chaque position à bord, la suite est recalculée par MOTIS depuis le prochain arrêt
  du véhicule à son heure d'arrivée (D15) : « (correspondance ratée) », l'arrivée et « Retard de
  X min » si l'engagement commence avant. À bord, Home Assistant ne demande plus la position :
  celles que le téléphone envoie de lui-même mettent la suite à jour (demande du 11/12). Tests :
  `test_worker.py` (`test_on_board_follows_the_ride_and_ends_the_live_notification`),
  `homeassistant/tests/test_notify_bridge.py`.
- 11/12, demande de l'utilisateur (0.20.1) : au déploiement de la 0.20.0, MOTIS redémarrait et
  une notification « Routage indisponible — Le calcul d'itinéraire est indisponible (MOTIS
  request failed: ConnectError)… » est partie : jargon, pour une coupure de quelques secondes.
  Une coupure courte est désormais silencieuse ; seule une panne encore là au nouvel essai,
  15 min plus tard, est dite en mots simples (§8). Les noms de ligne du TEC finissant par « / »
  (« 134/ », tel quel dans ses horaires GTFS) avaient été dits sans ; retiré en 0.20.2 à la
  demande de l'utilisateur : ils restent affichés comme le TEC les écrit. Le trajet
  « 16:49–18:00 » de l'agenda venait de l'aperçu de 11:30 (absence au cours de l'après-midi et
  départ chez papa), resté en attente faute d'accord : Tempo croyait l'utilisateur au cours
  jusqu'à 15:30 ; le calcul suivant, depuis la position, le retire. Tests : `test_worker.py`
  (`test_a_motis_outage_keeps_the_published_plan_and_tries_again`).
- 11/12, demande de l'utilisateur (0.18.2) : deux notifications « Trajet vers Chez papa » à
  15 min d'écart, empilées, en jargon (« avis associé par MOTIS (OTHER_EFFECT) — … »).
  L'utilisateur n'a jamais demandé ces notifications d'avis : un comportement ancien du suivi
  des trajets, jamais validé, que le nettoyage de la 0.16.6 n'avait pas couvert. Les
  nouvelles d'un trajet (`refresh_travel`) suivent la règle des alertes de départ (0.16.6) :
  avis et retards de ligne dans la description du trajet seulement ; changement de quai et
  trajet compromis notifiés, une notification par trajet sur le téléphone (étiquette par
  trajet) ; un avis s'écrit « Avis : <texte de l'exploitant> » (demande de l'utilisateur :
  une logique unifiée, réutilisée). Tests :
  `test_worker.py` (`test_refresh_platform_then_cancellation_preserves_plan_blocks`),
  `test_alerts.py`, `test_departure.py`.

- 11/12, demande de l'utilisateur (0.19.0) : « Je ne vais pas en cours cet après-midi, je
  vais à Grand-Reng, je suis sur le trajet » : Lia a noté l'absence, puis rien d'autre
  (l'alternance mettait déjà Chez papa ce jour-là) ; Tempo croyait l'utilisateur encore au
  bâtiment Rosa Parks (dernier lieu atteint) et prévoyait un trajet Rosa Parks → Chez papa à
  13:33. Rejoué sur une copie de la production avec le vrai MOTIS. L'utilisateur a choisi
  l'option B : le trajet en cours est planifié et suivi (§7, « je suis sur le trajet »),
  rejoué : 11:31 → 11:50 depuis l'arrêt suivant du bus 134. Consigne de Lia : une première
  règle générale demande de comprendre toute la situation et de traduire tout ce que le
  message implique (l'utilisateur la trouvait trop « dirigée »). Le report de
  « Développement dirigé par les modèles » au 19/12 dans le même aperçu n'est pas une règle :
  trois calculs du même aperçu (solveur `FEASIBLE` en 20 s) ont donné trois déplacements
  différents ; non corrigé ici. Tests : `test_worker.py`
  (`test_a_journey_under_way_is_planned_from_the_phone_and_the_bus`,
  `test_on_board_follows_the_ride_and_ends_the_live_notification`), `test_mcp_lia.py`.

- 11/12, demande de l'utilisateur (0.20.0) : quand Tempo voit l'utilisateur quitter le lieu
  d'un cours du jour encore à venir, ou ne pas partir pour un cours, une notification lui
  demande s'il y va, avec une réponse directe sur la notification qui agit comme un message à
  Lia (§10). Décisions prises sans consigne : seuil de 2 km (`LEFT_PLACE_RADIUS_M`) ; « pas
  parti » = contrôle en retard ou impossible avec le téléphone au départ du trajet ; une
  seule question par cours ; « Accepter » et « Refuser » aussi sur les autres changements à
  confirmer d'une conversation avec Lia (la confirmation de l'aperçu suit la règle générale :
  rien n'est appliqué sans l'accord). Les boutons visent l'application iOS (« Répondre » :
  `behavior: textInput` ; Android n'accepte un texte que pour l'action `REPLY`). Non vérifié
  sur un vrai téléphone. La réponse dite à Lia cite la question, donc le titre du cours venu
  de l'iCal de l'utilisateur, entre guillemets : un contenu importé que les consignes de Lia
  traitent comme une donnée ; risque accepté pour un flux personnel (usage local, pas de
  protection en plus). Une réponse que Lia ne donne pas (panne) est dite sur le téléphone.
  Tests : `test_worker.py` (`…asks_whether_the_user_goes`, `…joined_later_asks_too`,
  `test_a_place_reached_another_day_asks_nothing`,
  `test_late_away_from_the_origin_asks_nothing`,
  `test_leaving_after_the_last_class_of_the_day_asks_nothing`),
  `homeassistant/tests/test_notify_bridge.py`.

### Départ du matin : bus prévu manqué seulement une fois parti (issues #3, #4, #5, 15/12/2026)

- **Partiel.** `tests/integration/test_days.py` rejoue la matinée du 15/12 (géométrie
  synthétique) à la seconde près sur la 0.20.2 : retard et question dès le départ prévu, retard
  et recalcul pendant la marche vers l'arrêt. Avec la règle du §10 (« Bus prévu manqué
  seulement une fois parti ») : aucun retard, ni question, ni recalcul, puis « Dans le Bus ».
  Un bus vraiment manqué donne toujours le retard, le bus suivant et la question, après son
  départ ; un bus prévu trop en retard lui-même est dit en retard comme avant. Cause vérifiée
  par rejeu MOTIS : ses heures sont à la minute, et le contrôle écartait tout départ à pied
  antérieur à l'instant du contrôle, à la seconde près. Un bus prévu trop en retard lui-même :
  retard dit tout de suite, question seulement après son départ sans l'utilisateur. Non
  vérifié : un vrai matin (issue #4, statut « à vérifier » après déploiement). En 0.21.0,
  l'arrivée par le bus prévu était jugée par un trajet MOTIS direct jusqu'au lieu, sans ses
  points d'accès enregistrés ; corrigé en 0.21.1 (même recherche que le contrôle de départ).
- Constaté en production sur la 0.21.2 (issues #4 et #5) : un téléphone au lieu de départ, mais
  derrière son point par rapport à l'arrêt (au-delà de la précision de la position), était
  « ailleurs » pour `planned_ride` (plus loin de l'arrêt que le point du lieu) et « au départ »
  pour la question : retard et « Tu n'es pas parti » avant le départ du bus prévu. Cause : la
  condition « au départ du trajet » du §10 n'était pas codée dans `planned_ride`. Corrigé
  (version suivante) : une seule règle « au départ » (`location.is_at`) pour le bus prévu, la
  question, la garde du recalcul et le départ du planning depuis la position
  (`engine.first_origin`, `service._heading`) ; rejoué sur des données synthétiques par
  `test_days.py` (`test_the_bus_really_missed[behind-the-point]`, en échec avant) et
  `test_departure.py`. Non corrigé, décision de l'utilisateur attendue : après le départ
  théorique du bus prévu, Tempo a conclu au retard, recalculé (cause `departure`), puis annoncé
  « à bord » d'une autre ligne (règle du seul véhicule présent) ; le retard annoncé s'est révélé
  faux. Lecture retenue, **supposée** (temps réel non archivé) : le bus prévu, lui-même en
  retard, pris alors que MOTIS n'avait plus son temps réel (issue #20, corrigée en 0.21.3) ;
  autre lecture, non exclue sans l'horaire du jour : l'autre ligne réellement prise. À revoir un
  vrai matin avec le temps réel servi (0.21.3) ; ce correctif ne change rien à ce retard
  (téléphone alors loin du départ et plus loin de l'arrêt que lui) : issues #4 et #5 restent « à
  vérifier ».
- Découverte : en production, aucun trajet publié n'a d'`itinerary_id`, donc rien n'est
  rafraîchi en temps réel (issue #18) : tous passent par un point d'accès, dont l'assemblage
  perdait l'identifiant depuis le 29/11. Corrigé dans la 0.23.0 (retour de
  « Nouveau quai » et « Trajet compromis »). Décision de l'utilisateur du
  19/12 (§10, « Trajets publiés rafraîchis ») : une avance du premier véhicule n'est jamais
  « compromis » ; le trajet suivi par le contrôle de départ ne l'est que par une suppression
  (son retard reste au contrôle) ; un trajet n'est dit compromis qu'une fois tant qu'il reste
  publié, sa paire cherchée directement en temps réel, et le trajet trouvé à sa place,
  compromis à son tour, est dit de nouveau (mémoire : l'itinéraire compromis, revue du 19/12) ;
  sans position récente, le rappel suit le départ avancé par le rafraîchissement
  (`test_days.py`, `test_without_a_position_the_reminder_follows_the_refreshed_departure`,
  rejeu avec rafraîchissement). Une fois publiée, elle n'agit qu'après la reconstruction des
  profils de trajet par l'import MOTIS de nuit, sans forçage, et la publication suivante.
- Décidé par l'utilisateur le 22/12 (issue #18) : une correspondance cassée rend « compromis »
  un aller que le contrôle de départ ne suit pas et un retour, comme une suppression (même
  message, même recalcul). Vérifié dans le code de MOTIS v2.11.4 (`reconstruct_itinerary`) :
  une correspondance devenue impossible n'y est signalée que par des étapes qui se
  chevauchent ; Tempo la lit comme telle (`BrokenChangeError`), plus comme une réponse mal
  formée. Tests : `test_motis.py` et `test_worker.py` (§7). Non vérifié en usage réel : une
  vraie correspondance ratée.
- Décidé par l'utilisateur le 19/12 après la revue (issue #18) : un retour n'est « compromis »
  que par une suppression. Il n'a pas de marge d'arrivée (aucun engagement à atteindre, son
  bloc finit à son arrivée : `planner.back`), donc son retard ne le rend pas compromis. C'est
  la règle du code (`test_a_late_way_back_is_not_compromised`).
- Décidé par l'utilisateur le 22/12 (issue #6, partie A) : une seule notification par trajet,
  en direct (§10, « Une seule notification par trajet ») ; les rappels de 60 et 15 min sont
  retirés (`reminder_minutes` remplacé par `departure_notice_minutes`, 60 : ouverture de la
  notification avant le départ) ; elle sonne à l'ouverture et quand elle devient plus urgente,
  sans son sinon. Les anciennes lignes `departure:<trajet>:<statut ou seuil>` restent comme
  historique. Tests : `test_worker.py` (une notification par trajet, quand elle sonne, sa
  dernière version), `test_days.py` (journées rejouées), `test_notify_bridge.py` (`passive`).
  Partie B, même jour : « Tu n'es pas parti. Tu vas au cours ? » est posée par la
  notification du trajet, avec les boutons de Lia (§10, Lia 0.7.0). Choix technique sans
  consigne : la question n'est posée qu'une fois par cours, un contrôle suivant ne la réécrit
  plus (sinon une question répondue serait rouverte). Tests : `test_worker.py`, `test_days.py`,
  `test_lia_inbox.py` (appui), `test_notify_bridge.py` (boutons, sans Lia). Non vérifié sur un
  vrai téléphone (Lia#22).

### Recalculs du planning mesurés (issue #9, étape O5, 16/12/2026)

- Chaque calcul audite ses motifs et ce qu'il a coûté (§8, demande de recalcul) : de quoi
  compter les recalculs par cause et comparer leur qualité avant de les réduire (O1 : iCal
  lointain ; O2/O3 : limite déterministe). Aucun comportement visible ne change. Migration
  `0038` (`replan_state.reasons`), montée et descente vérifiées par les tests de persistance.
- Non encore mesuré en production (version suivante).
- O1 : un changement iCal entièrement au-delà de ce que le calcul lit ne demande plus de
  recalcul (§6, synchronisation). En production, 18 synchronisations sur 30 « avec changement »
  n'ajoutaient qu'un cours entré dans la fenêtre glissante, 28 des 64 recalculs `requested`.
  Le compte `added` de `sync_run` compte encore ces entrées dans la fenêtre. Effet de bord,
  accepté par l'utilisateur avec O1 le 19/12 : un aperçu de la conversation en attente
  (`plan_changes`, dont la révision suit la demande de recalcul) n'est plus rendu obsolète par
  un tel changement.

### Temps réel servi entre deux interrogations, pannes signalées dans HA (issue #20, 16/12/2026)

- Mesure du 16/12 (4 h) : MOTIS n'a pas pu charger les TripUpdates dans 37 % des cas pour le
  TEC, 28 % pour De Lijn et 5 % pour la SNCB. Le relais ne servait une copie que 90 s après sa
  production, or le portail la livre de 55 à 115 s après pour le TEC, et il interroge toutes
  les minutes ; une copie déjà trop vieille déclenchait de plus un recul de 5 min. MOTIS
  (`incremental_rt_update: false`) retirait alors tout le temps réel de l'opérateur : un bus
  en retard de 5 min était affiché à l'heure. C'est la « nouvelle mesure en recette » annoncée
  ci-dessus pour le filtre à 90 s.
- Option A retenue par l'utilisateur : `RT_FEED_MAX_AGE` = 3 min pour le relais (copie et
  entités), nouvel essai au tour suivant. Le quota ne change pas (une requête par
  intervalle). `TRIP_UPDATE_MAX_AGE` (90 s) reste la limite d'affichage d'un trajet vérifié
  par le worker.
- `/v1/diagnostics` donne `problems`, lu par le capteur HA « Problèmes de service ». Les
  pages Serveur et Maison de HA l'affichent en tuile d'alerte (problème ou capteur
  indisponible), sans notification : l'utilisateur ne veut qu'une alerte dans les pages
  concernées. Un déploiement l'allume environ 15 min : `travel_profiles` échoue pendant le
  redémarrage de MOTIS jusqu'à son nouvel essai. Un flux TEC livré après 90 s reste « dégradé » dans
  `/health` (seuil de retard inchangé) : servi, donc pas un problème.
- À vérifier en production : `parser_error` des TripUpdates dans les journaux MOTIS proche de
  zéro, retard d'un bus TEC visible en continu un vrai matin.

### Unification de l'architecture : Tempo 0.22.0 (19/12/2026)

- **Vérifié** (tests automatisés, PostgreSQL réel ; intégration HA contre un backend simulé) :
  un jeton par client, le jeton commun facultatif (#33) ; notifications par le seul script de
  notification de la maison, avec l'urgence de chaque type (infrastructure#9) ; Lia seule couche de conversation, boucle et
  adaptateur Gemini retirés, migration `0039` (#32) ; rappel confirmé avec Lia annoncé une fois
  par la porte de notification de la maison (Lia#1) ; flux « Planning Tempo » et « Trajets
  Tempo » séparés, sans cours importé, identifiants stables, flux vide valide, minuit et
  changement d'heure (#28) ; premier départ d'aujourd'hui et de demain, domicile du jour,
  changements de cours typés, un changement de lieu seul annoncé (#22) ; zones de HA comme lieux connus, présence dans une zone
  décidée par HA (`in_zones`), migration `0040` (#34) ; échéances Moodle écrites par moodlebox
  comme tâches de source `moodle`, terminées en place une fois rendues, migration `0041`
  (décision du 19/12) ; en 0.22.1, une échéance Moodle sans estimation n'est plus annoncée
  « Séances à confirmer » (#35).
- **À vérifier** (#25) : les agendas de HA cochés dans les options de l'intégration arrivent
  par `PUT /v1/calendars` (§6, « Agendas de Home Assistant ») : cours, engagements fixes,
  événements journée entière affichés ; le premier agenda de cours remplace l'URL iCal du
  worker en gardant l'identité des cours qu'il nomme. Vérifié par les tests du backend
  (`test_calendars.py`) et de l'intégration ; reste la bascule réelle et la relecture des
  agendas distants par HA toutes les 5 min (infrastructure#39). Les agendas d'échéances
  (`deadline_calendars`) sont retirés : une remise Moodle est une tâche, hors de Tempo
  (décision du 21/12). Un cours supprimé est publié « disparu » à
  vérifier (#22) : l'import ne distingue pas encore un cours annulé d'un cours retiré.
- En production : la pile de mtx26/infrastructure porte l'image `tempo-backend:0.22.1` (lue le
  20/12) ; le comportement réel de la 0.22.x n'est pas vérifié ici.

### Réponse « j'y vais » sans aperçu ni recalcul (issue #7, 19/12/2026)

- **Partiel.** En production, « J'y vais » a pris 65 s et demandé de confirmer « Notification lue.
  Trajets recalculés » : Lia avait acquitté la notification, déjà lue par Home Assistant, et
  tout aperçu recalculait le planning (20 s). Décisions de l'utilisateur du 19/12 :
  `acknowledge_notification` n'est plus un outil des assistants (`Operation.tool`, absent de
  `model_tools`, du serveur MCP de Lia et de `GET /v1/operations` ; appelé quand même, il est
  inconnu du modèle, refusé comme étape d'une demande) ; Home Assistant l'appelle toujours par
  `POST /v1/operations/acknowledge_notification` (`test_ha_contract.py`). Un lot sans étape
  `replan` ni recalcul demandé n'est recalculé ni à l'aperçu ni à la confirmation
  (`requests._replan`, `plan` nul enregistré ; une demande enregistrée avant restait
  recalculée, puis est refusée comme obsolète depuis l'issue #2, ci-dessous).
  La consigne dit que « J'y vais » seul, en réponse à « Tu vas au cours ? », ne change rien.
  Tests avec le modèle scripté (`test_assistant.py` : `test_going_to_class_is_a_simple_answer`,
  `test_not_going_to_class_is_previewed_with_its_re_plan`,
  `test_no_request_acknowledges_a_notification`,
  `test_a_change_that_leaves_the_plan_as_it_is_is_never_re_planned`,
  `test_a_re_plan_asked_with_a_reminder_is_previewed_and_confirmed`,
  `test_a_reminder_joined_with_a_change_of_the_plan_is_re_planned`,
  `test_a_request_of_claude_with_a_reminder_only_is_not_re_planned`,
  `test_a_request_saved_before_the_19_12_is_obsolete` depuis l'issue #2).
- Non vérifié : un parcours rejoué avec Gemini réel en moins de 10 s (critère de #7) ; la
  consigne propre de Lia (dépôt `mtx26/Lia`) peut encore citer l'accusé. Joindre la notification
  au contexte du tour (option G) vient après la 0.22.0.

### Question du planning laissée au jugement de Lia (issue #8, 19/12/2026)

- Remplacé le 21/12 par la boîte de Lia (#36, §10, « Questions et problèmes par Lia ») : la
  question ouverte n'est plus donnée avec chaque message
  (`test_an_open_question_is_not_given_with_the_message`).
- Non vérifié : Lia (dépôt `mtx26/Lia`) pose bien la question à part ; elle envoie encore `said`
  à `end_turn`, accepté et ignoré, à retirer des deux côtés ensemble.

### Contrôle de départ depuis le lieu, un seul rayon « parti du départ » (issues #6 et #10, 19/12/2026)

- Constaté en production (issue #6) : pour un téléphone au lieu de départ, derrière son point
  par rapport à l'arrêt, MOTIS comptait une minute de marche de plus jusqu'au même bus : « Pars
  plus tôt » d'une minute, puis plus de « Pars maintenant ». Décision
  de l'utilisateur du 19/12 : au départ du trajet (`location.is_at`) et pas plus près de l'arrêt
  de montée que le lieu, le contrôle en direct part du lieu, comme le planning (§10,
  `departure.checked_position`). **Vérifié** par rejeu sur des données synthétiques
  (`test_days.py` : `test_home_behind_the_point_of_the_place_is_checked_from_the_place` et
  `test_the_bus_really_missed[behind-the-point]`, téléphone derrière le point du lieu, qui
  recevait « Pars plus tôt » ; tous deux en échec avant) et `test_departure.py`. Sans arrêt de
  montée connu (trajet entièrement à pied, profils de trajet calculés avant), le contrôle part
  aussi du lieu tant que le téléphone est au départ du trajet (décision de l'utilisateur du
  19/12) : **vérifié** (`test_worker.py` :
  `test_a_journey_on_foot_is_checked_from_the_place_at_the_origin`, téléphone derrière le point
  du lieu, qui recevait « Pars plus tôt » d'une minute ; `test_departure.py` :
  `test_a_journey_without_a_boarding_stop_is_checked_from_the_place_at_the_origin` ; tous deux en
  échec avant). Lecture de la décision, qui visait le trajet entièrement à pied : elle s'applique
  aussi à un trajet en véhicule enregistré sans `origin_point` (profils calculés avant la 0.21.0,
  15/12), faute d'arrêt de montée à comparer ; impact négligeable, tous les plans ayant été
  recalculés depuis le 15/12. Non vérifié : un vrai matin. Les autres points de #6 (sons, montée à
  bord) attendent une décision.
- Issue #10, décision 2 de l'utilisateur (19/12) : un seul rayon « parti du départ », celui de
  `location.is_at` (`ARRIVED_RADIUS_M`, 150 m, ou la précision de la position si elle est plus
  grande), pour le recalcul, la question « Tu n'es pas parti » et la recherche du véhicule où
  est l'utilisateur, qui partait jusqu'ici de 300 m. **Vérifié** par rejeu (`test_days.py` :
  `test_the_vehicle_is_looked_for_once_the_phone_has_left_the_origin`, en échec avant).
  `ON_BOARD_RADIUS_M` (300 m) reste la distance entre le téléphone et le véhicule et entre les
  deux positions exigées pour « dans le bus » (décision du 11/12, inchangée).
  Son effet sur « Dans le bus » (une position à pied près de l'arrêt, quand le bus prévu
  arrive, comptait comme le premier endroit vu avec lui) est corrigé par l'option (b) de la
  décision suivante. La caractérisation
  `test_on_board_without_a_new_position_after_the_first_sighting` garde sa vue unique dans le
  bus : sa marche s'arrête désormais au départ du trajet (`leaving_home()[:2]`).
- Issue #10, décisions de l'utilisateur du 19/12 (« Dans le bus » exige deux positions prises
  dans le véhicule lui-même) et du 20/12 (option b : les positions prises avant le départ du bus
  de son arrêt ne comptent pas) : **livrées en 0.23.0** (`trip_tracking._inside`, règle au §10). Une
  position compte quand elle est prise après le départ du véhicule de l'arrêt d'où il vient
  (`Vehicle.departure`, heure de départ du segment `map/trips`, temps réel compris) et hors de
  l'arrêt vers lequel il roule (`location.is_at`) : l'arrêt de montée d'un véhicule hors du
  trajet prévu n'est pas connu, l'arrêt où est le téléphone en tient lieu (lecture de la
  décision, sans instruction explicite). Cette règle ne vaut qu'avant d'être à bord : une fois
  à bord de ce véhicule, toute position avec lui compte, près d'un arrêt comme ailleurs (revue
  du 21/12 : sinon, à bord d'un autre bus que prévu, une position près de l'arrêt suivant
  faisait dire « ce sera juste » et demander un recalcul). Avec la marge (`VEHICLE_SLACK`),
  MOTIS peut donner deux portions du même véhicule, vers l'arrêt qu'il vient de quitter et
  depuis lui : celle où il roule à l'heure de la position est prise (`trip_tracking._vehicle`).
  L'exclusion par la distance à l'arrêt de montée, écartée le 20/12, faisait dire « Retard »
  et recalculer pour une position dans le bus juste après son départ. **Vérifié** par rejeu et
  par le worker, en échec avant pour les deux premiers : `test_days.py` :
  `test_seen_near_the_stop_then_once_in_the_bus_is_not_on_board` (marche à 129 m de l'arrêt
  avant le départ du bus, puis une seule position à bord : rien n'est dit) ; `test_worker.py` :
  `test_waiting_at_the_stop_a_bus_runs_to_is_not_in_it` (un autre bus que prévu, attendu à son
  arrêt suivant, puis deux positions à bord) ; garde-fou : `test_days.py` :
  `test_in_the_bus_just_after_it_leaves_its_stop_counts` (position à bord 10 s après le départ,
  à moins de 150 m de l'arrêt) ; revue du 21/12, en échec avant : `test_worker.py` :
  `test_on_board_a_position_near_the_next_stop_keeps_it` (bus non prévu ; le bus prévu était
  déjà gardé par l'issue #4) et `test_the_ride_of_the_vehicle_at_the_time_of_the_position_is_taken`
  (deux portions, position à l'instant même du départ) ; lecture de `departure` :
  `test_motis.py` (`test_vehicles_near_a_point_at_a_time`). Limite : sans temps réel pour ce
  bus, son départ est celui de l'horaire ; en retard, une position à l'arrêt prise après
  l'heure prévue compte comme prise dans le bus (sonde de la revue). Non vérifié : un vrai
  matin, ni l'ordre réel des portions rendues par MOTIS.
- Revue de l'issue #6 : un lieu de départ supprimé entre le plan et le contrôle de départ
  faisait échouer tout le contrôle (`JobError` « place … disappeared », levée par la lecture
  du lieu dans `departure_job` et `_vehicle`) : plus d'avis ni de rappel jusqu'au recalcul.
  Désormais, comme pour une origine `gps`, le contrôle part de la position du téléphone
  (`trip_tracking._origin`, une seule lecture du lieu de départ pour le contrôle, la recherche du
  véhicule, la question « Tu n'es pas parti » et le recalcul demandé par le contrôle : ni
  question ni recalcul alors). La destination n'est pas concernée. **Vérifié**
  (`test_worker.py` : `test_a_deleted_origin_place_leaves_the_check_from_the_phone`, en échec
  avant).

### Trajet du matin depuis la résidence de la semaine (issue #21, 19/12/2026)

- **Partiel.** Constaté sur les plans publiés de la 0.21.3 (lecture seule) : le point
  « Correspondance impossible » apparaît au calcul qui suit l'ajout d'un événement au campus
  jusqu'en soirée et disparaît au premier calcul fait après la fin de cet événement.
  Mécanisme reproduit par un test synthétique : la nuit, `leaving` cherchait la base du
  retour (`_back_to`) sans borne ; la résidence de la semaine, faute de transport, était
  passée pour la résidence suivante, en vigueur deux jours plus tard ; `_late` y gardait
  l'utilisateur jusqu'à ce changement, et le cours du lendemain en partait avec un départ au
  plus tôt après son début : « Correspondance impossible » sans aucune recherche de trajet.
  L'arrivée du téléphone à la résidence n'y changeait rien (seule la première sortie du plan
  part du lieu atteint, et c'était l'événement en cours). Déduit, non vérifié : l'absence de
  bus vers la résidence de la semaine après l'événement, seule raison pour laquelle la
  recherche passait cette résidence (l'horaire de l'époque n'est plus servi par MOTIS).
  Correction : la nuit, la recherche s'arrête à l'événement suivant et la dernière base
  avant lui est gardée (§7) ; un retour sans transport est un `no_return`, le cours part de
  la résidence. Même cause avec un lieu prévu quelques jours plus tard, à la place d'un
  changement de résidence. Tests :
  `test_an_evening_without_a_bus_back_keeps_the_next_morning_at_the_residence` et
  `test_an_evening_without_a_bus_back_never_joins_a_later_planned_location_early`
  (`test_engine.py`, rouges avant).
- Revue de la correction. Quand un lieu prévu où la chaîne repart finit entre deux
  événements (publication, `route_outings` : `ending`), le retour est cherché sans
  l'événement suivant : la borne n'est pas contournée, car ce lieu prévu, en vigueur avant
  l'événement, n'est jamais passé quand l'utilisateur peut y être avant sa fin, et il n'est
  un point de départ de la chaîne que dans ce cas (`_at_end`). Déduit du code, confirmé par
  une sonde temporaire (borne à la fin du lieu prévu) sur `test_engine.py`,
  `test_planner.py`, `test_planner_characterization.py` et `test_chain_fuzz.py` : résultat
  identique. Aucun test ne le fige : le cas contraire (un lieu prévu de départ que le retour
  passerait) est exclu par `_at_end` et ne se construit pas.
- Revue indépendante : la pause du modèle entre deux activités insérées (`_Network._returns`,
  `pause`) cherchait encore la base du retour sans borne la nuit. Vérifié par un test : une
  activité au campus le mardi soir, voulue à 19:30 après le dernier bus vers la résidence de
  la semaine, une activité au club le mercredi matin, la résidence qui change le vendredi.
  Le modèle plaçait la première à 19:30 avec une pause vers la résidence suivante ; la
  chaîne, bornée, retournait à la résidence de la semaine sans transport : calcul invalide
  (« journey Campus -> Maman … is not feasible »), rien de publié. Avant la correction de l'issue #21, le même cas
  était publié, partiel, avec l'activité du matin « Correspondance impossible ». Correction,
  seconde piste de la revue (contrainte du solveur) : de nuit, le lien par la base
  (`home`) n'est gardé que si l'activité suivante commence après le changement de base que
  rejoint la pause (`solver._later`, période lue par `TravelNetwork.returns`). La recherche
  sans borne et la recherche bornée à l'activité suivante donnent alors la même base ; sinon
  le lien est refusé. Écart restant, plus restrictif et sans plan invalide : la chaîne
  garderait la dernière base avant l'activité suivante quand elle est atteignable mais que la
  recherche sans borne l'a passée faute de `HOME_STAY` avant un changement postérieur à
  cette activité ; le modèle refuse alors ce lien. Test :
  `test_an_evening_activity_is_placed_where_the_way_back_reaches_the_residence`
  (`test_engine.py`, rouge avant : plan invalide). Conséquence non demandée, à trancher par
  l'utilisateur (revue du 19/12) : dans ce cas, une activité du soir peut ne plus être placée
  alors que la chaîne aurait trouvé un plan valide. Décision de l'utilisateur du 21/12 : la
  restriction est gardée (jamais de plan invalide ; l'activité reste sans créneau et c'est dit).
- Revue de la 0.23.0 : le retour d'une activité (`TravelNetwork.returns`) est gardé par
  activité et début (`planner._Network`), lu par `solver._backs` et `solver._later`.
  Mise en cache sans changement de comportement et sans effet mesuré : le banc du 19/12
  (un passage par budget) mesure l'ensemble de la branche avant l'heure ponctuelle de changement de résidence (issue #8), pas cette mise en cache seule ;
  l'écart de temps est du bruit (budget 30 s, famille tolérance : 15,1 → 26,3 s ; budget
  20 s : 20,7 → 15,0 s) et les indicateurs de qualité sont identiques (tout publié, aucun
  plan invalide, tout placé).
- Corrigé le 22/12 (décision de l'utilisateur, issue #21) : la même recherche sans borne quand
  rien ne suit dans l'horizon (fin de chaîne, ou retour d'une activité dans le modèle,
  `planner._Network._returns`). La base en vigueur ce soir-là (la résidence, ou le lieu prévu
  en vigueur), sans transport pour l'atteindre, n'y est plus passée pour une base en vigueur
  seulement après minuit (`engine._back_to`) : son retour est signalé (`no_return`), et une
  activité flexible n'est placée que là où son retour existe, sinon elle reste sans créneau.
  Inchangés : un lieu prévu qui commence plus tard est rejoint directement (règles du 06/12 et
  du 07/12, ce soir, après minuit ou un autre jour), un changement de base avant minuit aussi,
  et quand un événement suit, la règle du 21/12. Tests :
  `test_an_evening_without_a_bus_back_followed_by_nothing_is_reported`,
  `test_an_evening_activity_followed_by_nothing_is_placed_where_the_way_back_runs`,
  `test_an_evening_at_a_planned_location_without_a_bus_back_is_reported` (rouges avant : base
  suivante des jours plus tôt) et
  `test_after_an_evening_without_a_bus_back_a_planned_location_is_still_joined` (vert avant).
  Deux versions ont été refusées ou corrigées en relecture : garder toute base sans transport
  cassait les lieux prévus qui commencent ; ne garder que la résidence laissait passer un lieu
  prévu en vigueur ce soir-là. Limites, non décidées : un lieu prévu qui commence un autre jour
  reste rejoint dès le soir quand la maison est injoignable et que rien ne suit ; un
  changement de résidence exactement à minuit, après un retour signalé, n'a pas de trajet de
  bascule (l'utilisateur n'a pas atteint la base de ce soir-là).
- Décision 1 de l'utilisateur (19/12) : le téléphone qui atteint un autre lieu connu pendant un
  événement en cours termine cet événement pour le planning, qui repart de ce lieu
  (`engine._phone_left`, même logique que la décision du 09/12 : `first_origin`). Le lieu atteint
  et son heure viennent de `phone_place` (`service.build_input`, seulement après le dernier
  changement de base déclaré) ; deux lieux à moins de `ACCESS_SNAP_RADIUS_M` l'un de l'autre
  comptent pour un (`location.same_place`, la règle du worker). Avant, l'événement restait
  en cours et son retour, cherché depuis son lieu, donnait un faux `no_return`. Tests :
  `test_the_phone_at_another_known_place_ends_the_event_under_way` (`test_engine.py`) et
  `test_the_phone_at_another_known_place_ends_the_class_under_way` (`test_worker.py`),
  rouges avant. Conséquences de la règle telle que décidée, non testées : un utilisateur en
  retard qui passe par un autre lieu connu après le début de l'événement le voit retiré du
  plan alors qu'il s'y rend ; un engagement long quitté pour une pause dans un lieu connu
  est fini pour le planning, qui peut placer d'autres activités sur sa fin.
- Décidé par l'utilisateur le 19/12 après la revue : la décision 1 vaut aussi pour une
  séance flexible en cours qui a un lieu (étude, entraînement), que `service.build_input`
  tient pour un engagement (`engine._phone_left`). Le téléphone qui atteint un autre lieu
  connu pendant cette séance la finit pour le calcul, qui repart de ce lieu : plus de retour
  depuis son lieu. Conséquences acceptées : sa ligne reste publiée telle quelle (séance en
  cours, `service._publish_sessions`) et son temps n'est plus réservé, donc une autre séance
  peut être placée sur sa fin (déduit du code, non testé). Test :
  `test_the_phone_at_another_known_place_ends_a_flexible_session_under_way`
  (`integration/test_planning_service.py`).
- Décision 2 de l'utilisateur (19/12) : quand aucun trajet n'est cherché parce que
  l'utilisateur est supposé ailleurs jusqu'après l'heure de départ (`planner._Legs`,
  `not_before`), le point dit « Pas libre avant le 09/12 à 09:55 : Ami → Campus, le 09/12 à
  09:50 » (lieu supposé, destination, heure limite de départ ; `Tables.point`, même forme
  que les autres points) au lieu de « Correspondance impossible ». Code et sujet inchangés
  (`impossible_connection`) : la notification garde son identité. Même texte entre deux
  engagements dans deux lieux quand le premier finit à l'heure limite de départ vers le second
  ou après (« Pas libre avant le 09/12 à 10:00 : Campus → Club, le 09/12 à 09:50 »). Une
  seule règle décide qu'aucun trajet n'est cherché (`planner._unsought`, la même qu'avant la
  décision) ; ce texte en est le cas après maintenant (`planner._held`). À la publication, la
  tolérance de départ anticipé d'un cours cherche encore un trajet ; s'il n'y en a pas, le
  point garde ce texte et l'heure de fin officielle. Test :
  `test_no_journey_sought_while_the_user_is_held_elsewhere_says_so` (`test_planner.py`),
  rouge avant. Revue : ce texte est réservé à un départ au plus tôt postérieur à maintenant ;
  libre dès maintenant (téléphone arrivé au lieu de départ, `first_origin`), l'utilisateur
  est seulement en retard et le point reste « Correspondance impossible »
  (`test_a_user_free_now_but_too_late_is_not_said_held_elsewhere`, rouge avant). Revue de la
  0.23.0 : dans ce cas non plus, aucun trajet n'est cherché (plus de requête de routage
  inutile ; même bloc et même texte qu'avant la décision ; même test, rouge avant).

### Changement de résidence à 12 h un jour sans cours (issue #8, 19/12/2026)

- Décision de l'utilisateur : un jour de changement sans cours, la résidence change à 12 h
  (`const.SWITCH_WITHOUT_CLASS`, règle et non réglage), sans question ; avec cours, après le
  dernier cours, comme avant. Corrigé à la source :
  `Alternation.switch_moment` n'est plus jamais inconnu. Retirés : la question « à quelle
  heure changez-vous de résidence ? » (`engine._unknown_bases`), la journée de base inconnue
  (`engine._switches`), les branches « moment inconnu » de `transport/location.py` et la
  consigne « demandez l'heure » de `get_location`. Une question déjà ouverte se résout au
  calcul suivant (`resolve_absent`). La base n'est plus inconnue que pour deux lieux prévus
  en même temps ; les tests qui figeaient l'ancien comportement suivent la règle de 12 h ou
  partent de ce cas (`UNKNOWN_FRIDAY` de `test_planner_characterization.py`). Tests :
  `test_a_change_day_without_class_changes_at_noon` (`test_engine.py` et
  `integration/test_residences.py`), rouges avant. Limite : les cours ne sont lus que
  jusqu'à `MAX_SCHEDULE_SPAN` (62 jours, `db.store.residence_alternation`) ; au-delà, un jour
  de changement avec cours est montré à 12 h par `get_residence_schedule` (avant : inconnu).
  Sans effet sur le plan, dont l'horizon est de 14 jours.
- Décision de l'utilisateur du 19/12 au soir (issue #8) : l'heure donnée pour **tous** les
  changements (`set_residence_switch_time`, réglage `residence_switch_at`) est retirée ; à sa
  place, une heure pour un seul jour de changement (`set_residence_switch`, réglage
  `residence_switches`, §7), qui passe avant la fin du dernier cours et avant 12 h. Ce
  mécanisme reprend celui d'avant la migration 0035 (même opération, même réglage, même refus
  d'un jour qui n'est pas un jour de changement, mêmes heures passées oubliées), lu sur les
  lignes de `base_location`. `get_context`, `get_rules` et `get_residence_schedule` donnent
  `residence_change_times` (jour → heure) au lieu de `residence_switch_at`.
  `Alternation.switch_at` disparaît : le moment d'un jour est dans `switches` (heure donnée,
  sinon fin du dernier cours), sinon 12 h. Le réglage retiré, écrit en production le 20/12 avant
  le déploiement de la 0.23.0, n'est plus lu ; la migration 0042 le supprime (décision de
  l'utilisateur du 21/12). Une demande en attente qui
  utilise l'opération retirée est refusée à sa confirmation (opération inconnue). Test :
  `test_a_time_stated_for_one_change_day_is_the_time_of_that_change_only`
  (`integration/test_residences.py`), rouge avant ; les tests qui donnaient une heure à tous
  les changements la donnent à chaque jour (`tests/test_engine.stated_for_each`).

### Aperçu publié tel quel (issue #2, 19/12/2026)

- **Vérifié** (`test_agreed_preview.py`, PostgreSQL réel, sans modèle, par `prepare` et
  `confirm` comme Claude ; mêmes fonctions que Lia) : décisions de l'utilisateur du 19/12.
  L'aperçu garde le plan calculé (`planning.service.calculate`, données simples, dans
  `details.publication`) ; l'accord rejoue les étapes puis publie ce plan par la publication
  unique (`service.publish`, que `replan` et `plan_now` utilisent aussi) sans aucun calcul ni
  appel à MOTIS (le planificateur remplacé par une erreur dans les tests). Le planning publié
  est, jour par jour, celui de l'aperçu, pour une création, une série, une séance verrouillée
  et un plan partiel (mêmes problèmes dits à l'aperçu et à l'accord). Accord refusé comme
  obsolète, sans rien appliquer, quand une séance de l'aperçu a commencé ou est finie,
  qu'il l'ait gardée ou déplacée ; la demande refaite est confirmée. Un retard observé, puis
  un trajet compromis (`transport`) ou un départ manqué (`departure`) et le plan que le
  worker publie pour lui, entre l'aperçu et l'accord, ne rendent pas l'aperçu obsolète ; le
  recalcul temps réel reste demandé après l'accord. Un autre motif (`ics`) le rend toujours
  obsolète. Un aperçu enregistré sans son plan (avant cette version) est refusé, puis refait.
  Les tests de conversation attendent désormais aucun calcul à l'accord
  (`test_turn_protocol.py`, `test_an_agreement_costs_no_re_plan` ; `test_assistant.py`).
  Vérifié aussi après revue : une demande temps réel (`transport` ou `departure` seul) encore
  en attente à l'accord le laisse accepter et reste demandée ; un plan publié par le worker
  pour des trajets plus lents, qui change séances et trajets avant l'accord, laisse place au
  plan de l'aperçu (toutes ses séances, ses trajets) et `transport` reste demandé ; une séance
  en cours à l'aperçu, encore en cours à l'accord, est gardée telle quelle ; un plan publié
  avant cette version (résumé sans `causes` ni `previous`) suivi d'un plan temps réel laisse
  l'aperçu valable.
- Ce qui a changé pour que le temps réel ne périme plus l'accord : l'empreinte d'un aperçu
  (`store.proposal_revision`) ignore les versions publiées par le worker pour des motifs
  `transport` ou `departure` seuls (`const.REALTIME_CAUSES`, remontées par
  `summary.previous`, nouvelle clé du résumé avec `causes`) et une demande en attente de ces
  seuls motifs ; à l'accord, ces motifs survenus depuis l'aperçu sont redemandés
  (`store.real_time_since`), puisque le plan publié porte les trajets de l'aperçu. Les
  séances sont publiées à l'heure du calcul (`planned_at`) : une séance en cours à l'aperçu
  reste gardée telle quelle à l'accord.
- Non vérifié : le parcours réel avec Lia et son modèle (accord quelques minutes après l'aperçu,
  bus réellement perturbé entre-temps) ; la charge de la ligne `proposal` avec les trajets du
  plan (quelques dizaines de ko par aperçu, non mesurée en production).
- Corrigé après revue : les étapes rejouées à l'accord s'exécutent à l'heure du calcul de
  l'aperçu (`requests.replay`, `planned_at`), puis le plan est publié à l'heure de l'accord.
  Rejouées à l'heure de l'accord, elles créaient d'autres occurrences sous les identifiants de
  l'aperçu : un objectif « 30 min par jour » prévu avant minuit et accepté après rattachait
  chaque séance publiée à l'occurrence du lendemain (hors de sa fenêtre), et une série dont la
  première fenêtre s'ouvrait entre l'aperçu et l'accord faisait échouer l'accord
  (`NoResultFound`, erreur interne). Tests :
  `test_a_goal_previewed_before_midnight_keeps_the_periods_of_its_preview`,
  `test_a_series_whose_first_window_opens_meanwhile_is_published_as_previewed` (vus en échec
  avant). Une étape faite « maintenant » (travail déclaré, séance terminée) est donc datée de
  l'aperçu, comme il l'a montré.
- Corrigé après revue : une demande de recalcul écrite pendant l'accord par le contrôle de
  départ (sans verrou du planificateur) se fondait dans la demande des étapes rejouées, et la
  publication l'acquittait alors que le plan publié, calculé pour l'aperçu, n'y répondait pas.
  L'accord retient désormais la ligne `replan_state` dès son début
  (`store.hold_replan_request`) ; le contrôle de départ attendait déjà cette ligne dès la
  première étape rejouée qui demande un recalcul. Test à deux connexions :
  `test_a_re_plan_asked_during_the_agreement_waits_for_it` (`place`, `departure`, vus en échec
  avant : la demande était écrite pendant l'accord).
- Corrigé après revue : l'empreinte d'un aperçu était lue après l'annulation des changements
  du tour (`_save`). Une demande du contrôle de départ écrite pendant le calcul de l'aperçu
  (elle attend la ligne `replan_state` que tiennent les étapes, puis s'écrit dès leur
  annulation), fondue dans une demande d'un autre motif en attente, y entrait, et l'accord
  l'acquittait sans que le plan publié y réponde. L'empreinte est désormais lue au début des
  changements du tour, après ses décisions, sous le verrou du planificateur
  (`requests._prepare`, `Turn.revision`, passée à `store.propose`) ; une décision prise après
  une reprise en échec du même message la fait relire. Test à deux connexions :
  `test_a_re_plan_asked_while_the_preview_is_computed_is_never_acknowledged_by_it` (vu en échec
  avant : accord confirmé, demande `departure` acquittée).
- Corrigé : une demande temps réel déjà en attente au début de l'aperçu, à laquelle son plan
  répondait, était redemandée après l'accord (un recalcul du worker de plus). L'aperçu garde
  la demande en attente à son début (`details.answers`, lue avec l'empreinte) et chaque plan
  publié celle à laquelle il répond (`summary.request`) ; `store.real_time_since` ne redemande
  ni cette demande si elle attend encore, ni les motifs d'un plan du worker qui y a répondu
  entre-temps. Une demande écrite après le début de l'aperçu, même pour le même motif, porte une
  autre révision et reste redemandée. Un aperçu ou un plan antérieur à cette version, sans ces
  clés, garde l'ancien comportement (redemandé). Test :
  `test_a_real_time_request_the_preview_answered_is_not_asked_again` (en attente, ou plan du
  worker publié entre-temps ; vus en échec avant).
- Corrigé après revue : une séance en cours à l'aperçu, finie avant l'accord, que le plan temps
  réel du worker publié entre-temps marquait `missed`, n'était plus vue (seul l'état `planned`
  comptait) : l'accord était accepté sans replanifier son travail jusqu'au recalcul suivant.
  L'aperçu garde les séances en cours et non déclarées à son calcul, lues une fois les
  changements du tour annulés (`details.sessions_under_way`) ; l'accord est refusé quand l'une
  d'elles est finie, `planned` ou `missed`. Une séance déclarée manquée avant l'aperçu, que son
  plan ne garde pas (son travail est replanifié), ne le périme pas : un critère d'état seul
  (`planned` ou `missed` à l'accord) l'aurait refusé. Tests :
  `test_an_agreement_once_a_session_under_way_at_the_preview_is_over_is_refused` (`worker`, vu
  en échec avant), `test_a_session_reported_missed_before_the_preview_never_makes_it_obsolete`
  (vu en échec avec le critère d'état seul).
- Limites connues : le `planned_at` d'un plan confirmé est l'heure de l'aperçu (fraîcheur
  affichée et recalcul nocturne ou périmé du worker comptés depuis le calcul) ; l'audit
  `replan` de l'accord porte les mesures du calcul de l'aperçu. Les clés `no_journey`
  réécrites en `block:<id>` par `_publish_sessions` sont écrasées ensuite par le résumé du plan
  (défaut antérieur, comportement conservé). Le départ d'un trajet est le début
  de son bloc ; pour un trajet impossible, c'est le début du temps qu'il réserve. Le trajet de
  retour compte comme les autres.
- Décision de l'utilisateur du 21/12 (« la déclaration compte ») : une demande qui déclare
  elle-même la séance en cours à l'aperçu (« j'ai fini », `report_activity` sur son activité),
  acceptée après la fin de cette séance, n'est plus refusée : son plan a été calculé avec la
  séance déclarée. Avant, le refus était vérifié avant le rejeu des étapes, et la demande se
  refaisait. Lecture de la décision, sans instruction explicite : tout compte rendu de
  l'activité par la demande compte (fait, partiel ou manqué), car le plan de l'aperçu en tient
  compte dans chaque cas. Revue du 21/12 : l'identifiant est lu comme l'opération le lit
  (`activity:<id>` compris : il faisait échouer l'accord en erreur 500), et une séance marquée
  manquée entre-temps par un recalcul du worker reste un aperçu périmé (« Demandez un nouvel
  aperçu », comme avant) : la déclaration ne s'applique plus qu'aux séances prévues.
  **Vérifié** (`test_agreed_preview.py` : `test_a_session_the_request_reports_never_makes_it_obsolete`
  fait, `activity:<id>` et partiel, `…_but_the_worker_marked_missed_makes_it_obsolete`,
  `test_a_request_reporting_another_activity_leaves_the_session_under_way_obsolete` ; préfixe et
  séance manquée en échec avant). L'issue « manqué » n'y est pas isolable : son travail est
  replacé dès la fin de la séance, l'aperçu est alors périmé par la règle du 19/12.
- Vu pendant les tests, non analysé (#2, reproductibilité du solveur) : une séance flexible
  au club dont la fenêtre fait exactement sa durée (lundi 14:45-15:45, trajet de 30 min) est
  placée dans 4 calculs sur 6 identiques et laissée sans créneau dans les 2 autres, avec le
  statut `OPTIMAL` chaque fois ; le test du trajet parti utilise donc un rendez-vous fixe.
- Décidé (décisions de l'utilisateur du 19/12, après les deux revues ; sondes PostgreSQL sur
  la correction de l'issue #2) :
  - Trajet de l'aperçu parti avant l'accord (sonde : aperçu à 14:00, trajet vers le club au
    départ de 14:05, accord à 14:14) : l'aperçu est périmé, accord refusé par le chemin et
    avec le message de l'aperçu obsolète. Un trajet déjà en cours à l'aperçu ne compte pas,
    comme une séance en cours à l'aperçu, ni celui sur lequel est l'utilisateur : parti de sa
    position ou de l'arrêt suivant du véhicule, son départ suit souvent le calcul
    (`engine.under_way`, que le worker utilise aussi). Tests :
    `test_an_agreement_once_a_journey_of_the_preview_left_is_refused` (vu en échec avant),
    `test_the_journey_the_user_is_on_never_makes_the_preview_obsolete` (vu en échec avec le
    seul critère d'heure).
  - Trajets de l'aperçu republiés : comportement gardé. L'accord publie les trajets de
    l'aperçu, puis le recalcul temps réel redemandé les remplace et peut déplacer des séances
    acceptées : le trajet ne fait pas partie de l'accord (§2 ; sonde : 8 des 9 trajets du worker
    repris de l'aperçu, 3 séances acceptées déplacées par le recalcul suivant ;
    `test_a_real_time_plan_that_moved_the_plan_meanwhile_gives_way_to_the_preview`).
  - Séance en cours à l'aperçu, finie avant l'accord sans être déclarée faite : l'aperçu est
    périmé, accord refusé par le même chemin. Avant, l'accord la laissait marquer `missed`
    (`mark_missed_blocks`) sans replanifier son travail (sonde : 180 min planifiées contre 300
    pour un recalcul au même instant). Test :
    `test_an_agreement_once_a_session_under_way_at_the_preview_is_over_is_refused` (vu en
    échec avant).
  - Portée du refus : validée. Toute séance planifiée, non verrouillée, encore à venir à
    l'aperçu et commencée depuis le périme, même une séance que la demande supprime ou
    déplace.
  - Motif `place` (téléphone arrivé à un autre lieu connu) : l'aperçu reste périmé, sans
    motif distinct (le motif sert aussi aux zones de Home Assistant, `api/zones.py`).

### Tempo 0.23.0 (20/12/2026)

- Contenu, chacun vérifié dans sa section : réponse « J'y vais » sans aperçu ni recalcul (#7) ;
  question du planning laissée au jugement de Lia et heure d'un seul jour de changement de
  résidence, 12 h un jour sans cours (#8) ; changement iCal au-delà de ce que le calcul lit sans
  recalcul (#9, étape O1) ; une seule règle « au départ » (`location.is_at`) pour le bus prévu, la
  question « Tu n'es pas parti » et la recherche du véhicule (#5, #10 décision 2) ; contrôle de
  départ depuis le lieu, trajet à pied ou sans arrêt de montée connu compris, et lieu de départ
  supprimé lu comme une origine `gps` (#6) ; trajets publiés par un point d'accès rafraîchis et
  « compromis » une seule fois, le trajet suivi par le contrôle de départ seulement par une
  suppression, un retour par une suppression ou une correspondance cassée (#18) ; trajet du
  matin depuis la résidence de la semaine et fin d'un engagement
  quitté par le téléphone (#21) ; aperçu publié tel quel à l'accord (#2) ; plan des agendas et lieux
  connus dans Home Assistant consigné (§13, #25, #39). Audit des tests du 21/12 : l'état de
  départ `already_there` (téléphone à moins de 150 m du lieu de l'engagement), déjà produit
  par la 0.22.1, devient un état du capteur Home Assistant (il s'y affichait « inconnu ») ;
  `test_ha_contract.py` vérifie que chaque état de départ et de planning du backend en est un.
  Lacunes de tests comblées, chacune vérifiée par une mutation du code qui la fait échouer :
  alerte « Aucun trajet trouvé à temps » d'un trajet sans départ, question ouverte qui rend le
  planning partiel, échéance au dernier jour de l'horizon, limites de fraîcheur (10 min), de
  précision (200 m) et du rayon d'arrivée (150 m), alerte et rappel nouveaux au même contrôle,
  garde du bus prévu avec une marge, départ publié gardé quand le bus est en retard sans
  position, le rappel nommant le bus à son heure observée (« Pars à 7h40 · Bus 7 de 8h01 »,
  gardé tel quel par décision de l'utilisateur du 21/12) ; `test_api_ha.py` n'échoue plus
  après le 15/01/2027 (horloge fixe).
- Exploitation : aucune migration (dernière révision `0041`) ; contrat d'image inchangé (mêmes
  variables et secrets lus, docs/container-images.md). La CI ne publie plus
  d'étiquette `latest` : une étiquette `vX.Y.Z` promeut les images déjà testées sur `main` et
  crée la release (docs/releasing.md). Le corpus de conversation tourne contre
  Lia 0.3.1, dépendance de test épinglée (dépôt mtx26/Lia) ; l'intégration est testée sur Home
  Assistant 2026.12.2 (Python 3.14), minimum `hacs.json` 2026.11.0.
- Validation du 21/12 : suite hors ligne 1 359 tests réussis, 26 ignorés (services réels
  absents), couverture 97,17 % ; après la revue, 1 367 réussis, 28 ignorés, couverture 97,23 %,
  et un échec de charge connu (`test_realistic_week_is_valid_and_consistent` : préparation de
  7,1 s pour un budget de 5 s, solveur sans temps, D2 et #9 ; réussi seul ensuite) ; intégration 95 tests sur HA 2026.12.2 et 2026.11.0. Passage
  réel contre un MOTIS jetable servant le graphe national de production (image 0.22.1, volume en
  lecture seule, sans temps réel, supprimé après) : 110 tests réussis, dont
  `test_the_vehicle_of_a_planned_ride_is_found_on_the_map` (train et bus : la course du plan est
  celle de `map/trips`, même `trip_id`, et `Vehicle.departure` est son départ) ; 3 échecs de
  `test_motis_live.py`, écrits pour la région de test de Bruxelles, identiques avec la 0.22.1.
- Non vérifié en production : rien de la 0.23.0 n'y est encore déployé (production en 0.22.1).

### Après la 0.23.0 (21/12/2026)

- Plan refusé comme invalide quand une activité finit à la base suivante avant qu'elle soit
  en vigueur (fuzz `variants`, graine 79, à 1 ou 2 workers ; un cas construit à la main
  l'est aussi à 8, la configuration de production) : la chaîne y retient l'utilisateur
  jusqu'au changement (`_back_to` : déjà là, il reste ; `_late`, §7), le modèle permettait
  le lien direct vers l'activité suivante avant ce changement s'il n'y avait pas
  `HOME_STAY` entre les deux ; la publication ne trouvait pas ce trajet. Le plan invalide
  n'était pas publié (l'ancien restait). **Corrigé après la 0.23.0** : le modèle lit le même
  cas (`solver._held`, dans `_rule` et l'arrivée de l'arrêt `home`) ; test
  `test_the_model_holds_the_user_at_a_base_reached_before_it_is_in_force`, graine 79
  partielle et valide à 1, 2 et 8 workers. Le cas où aucun début de l'activité suivante ne
  laisse `HOME_STAY` (moitié `_rule`) n'a pas de test qui lui soit propre : le seul cas
  construit avait le lien direct déjà exclu par une autre contrainte. Reste à part : la
  reprise depuis la base (`resume`) part de la fin de l'activité, plus tard que la chaîne
  quand le changement tombe pendant la partie suivante ; perte de qualité seulement.
- Tâche ou activité flexible d'un seul bloc à laquelle on donne une heure (audit des tests du
  21/12) : le code refusait `start` pour l'étude et les tâches et `create_event` ignorait `start`
  et `locked` pour elles, contre le §2 (« pour toute catégorie, tâches comprises »), depuis
  l'étape D2. **Corrigé après la 0.23.0** (décisions de l'utilisateur du 21/12) : une heure
  donnée à l'étude ou à une tâche d'un seul bloc la place et la verrouille, pour son reste dû ;
  sans durée, elle est refusée ; découpée, ou à la création d'un objectif récurrent, elle est
  refusée (une occurrence d'objectif d'un seul bloc se verrouille comme une autre activité).
  Règle simple pour toute catégorie, à la création comme à la modification (décision de
  l'utilisateur du 21/12 : des règles larges plutôt que des refus stricts) : l'heure donnée, même passée ou « maintenant »,
  place l'activité ; sa fenêtre s'élargit jusqu'à elle au lieu d'un refus (« heure hors de la
  fenêtre » avant, pour les événements aussi), la lumière du jour d'un entraînement dehors
  avec elle (§8) ; seule l'échéance du travail reste protégée, son refus la nomme comme
  l'utilisateur l'a donnée (« le 11/12 », `views.deadline_words`, partagé avec l'aperçu).
  Une seule implémentation (`catalog._lock_at`, création des événements comprise).
  **Vérifié** (`test_operations.py`, `test_conditions.py`, `test_agreed_preview.py`, en échec
  avant).
- Activités à conserver (`keep_activities`, audit des tests du 21/12, décisions de l'utilisateur
  du 21/12) :
  - une activité flexible gardée faisait toujours échouer l'aperçu (« le lot déplacerait ou
    modifierait une activité à conserver ») dès que son recalcul la replaçait, même au même
    endroit : l'heure lue en base (UTC) et l'heure posée par le plan (fuseau local) étaient
    comparées comme textes. **Corrigé** : `catalog.kept_activities` écrit l'heure dans le fuseau
    de l'utilisateur ;
  - un plan temps réel du worker qui déplace une activité gardée entre l'aperçu et l'accord
    interrompait l'accord (« une activité à conserver a changé depuis l'aperçu »), contre la
    règle du temps réel. **Corrigé** : l'aperçu est publié tel quel, l'activité là où il la
    montrait ; seul le contrôle après publication reste (un changement de l'utilisateur périme
    déjà l'aperçu par sa révision) ;
  - garder un cours était refusé (`CLASS_CHANGES`). **Corrigé** : accepté sans rien faire, le
    cours est laissé hors de ce que la demande conserve ; une reprise compare chaque activité
    gardée par son identifiant ;
  - une activité gardée ou libérée sous la forme que le plan liste (`activity:<id>`) faisait
    refuser toute reprise. **Corrigé** : les identifiants sont ramenés à leur forme nue
    (`requests._activity_ids`), à la demande, à la reprise et à la libération.
  **Vérifié** (`test_kept_activities.py`, en échec avant ; chaque ancien contrôle remis fait
  échouer son test).
- Réglage `residence_switch_at` (issue #8) : écrit en production le 20/12, avant le déploiement
  de la 0.23.0 qui ne le lit plus ; la migration 0042 le supprime (décision de l'utilisateur du
  21/12). **Vérifié** (`test_persistence.py`, en échec avant).
- `.github/workflows/claude.yml` (Claude Code à la demande, `@claude`) retiré par erreur avec
  Claude Code Review dans la 0.23.0 : rétabli à l'identique (consigne de l'utilisateur). L'action
  ne s'exécute que pour un compte qui a l'accès en écriture au dépôt.
- Étiquette `latest` des images (décision de l'utilisateur du 21/12) : laissée sur 0.22.1 par
  la 0.23.0, elle est déplacée sur 0.23.0 (images 0.22.1 gardées), puis l'étape `promote` de la
  CI la pose sur les images de chaque version, avec `X.Y.Z`. Aucune pile ne l'utilise.

### Plus de cadenas : une heure donnée est une condition (issue #43, 22/12/2026)

- Décisions de l'utilisateur du 21/12 (« des contraintes flexibles et fixes, c'est tout, pas
  de cadenas ») et du 22/12 (« datée stricte qui force ») : le verrou des séances
  (`plan_item.locked`, `set_lock`, `locked` de `create_event` et des vues) est retiré. Une
  heure donnée à une activité flexible d'un seul bloc écrit une condition stricte voulue datée
  de source `time` (`ops.given_time`, une seule implémentation pour `create_event`,
  `update_event` et les séries) et place l'activité ; `Rules.allowed` tient toute activité dans
  ses plages strictes voulues datées propres (sur une catégorie ou sur tout, une condition
  datée ne concerne toujours que les séances de ses jours). Une série flexible garde l'heure par
  `time_minutes` de son modèle (un objectif récurrent d'un seul bloc aussi depuis l'issue #41). Seules les séances en cours
  restent gardées telles quelles (`Session.held`). La migration 0045 convertit chaque verrou
  en condition `time` de son activité, marquée modifiée par l'utilisateur (montée et descente
  vérifiées).
- Ce que le verrou faisait et que la condition garde (relecture indépendante du 22/12) : une
  heure hors de la grille tenue à la minute (`solver._candidates`, `validate`) ; une heure
  passée qui ne tient plus (`load_rules`) : le travail manqué se replanifie ; une durée
  changée, tenue de la même heure (`catalog._time_kept`) ; l'alerte de départ d'une activité
  à son heure (`trip_tracking._movable`, l'heure donnée comparée au début de la séance) ; l'heure levée
  par l'accord d'une proposition d'un service et comptée dans sa révision
  (`_apply_coach_change`, `proposal_revision`) ; un élément d'un service dont l'utilisateur a
  donné l'heure, protégé (`user_modified`). Une heure se libère aussi par `update_event`
  `clear_time` (comme `clear_deadline`), la série entière avec la portée `series` ou
  `following` ; une occurrence libérée (`delete_condition`) ne suit plus l'heure de sa série.
  Une heure se donne seulement avec une durée connue (« durée non précisée » sinon, comme à la
  création du travail).
- Conséquences de la règle, non tranchées une à une avec l'utilisateur :
  - une condition stricte voulue datée d'une activité, écrite à la main, la force aussi dans
    ses plages ;
  - une heure donnée contraire à une autre condition stricte, ou recouverte par un engagement
    fixe, laisse l'activité sans créneau (signalé dans le plan) au lieu de l'emporter ; plus de
    notification de conflit pour elle ;
  - une activité tenue n'a pas la tolérance de retard des engagements à heure fixe ;
  - un entraînement tenu reste flexible pour la règle d'un entraînement par jour : deux
    entraînements tenus le même jour, ou un tenu le jour d'un entraînement fixe, en laissent
    un sans créneau ;
  - une heure donnée au-delà de l'horizon de calcul n'apparaît dans le calendrier qu'une fois
    l'horizon atteint, comme toute activité flexible ;
  - l'étude ou une tâche découpée refuse toujours une heure (« ses heures se donnent par une
    condition ») ; un objectif récurrent la refusait à sa création jusqu'à l'issue #41 ; une
    heure donnée à la
    série d'un objectif décalait sa période, jusqu'à l'issue #41 (voir « Travail flexible
    quelle que soit la portée ») ; un verrou existant sur une séance d'une activité découpée
    devient une condition de toute l'activité (aucun verrou en production le 22/12).
- **Vérifié** : `test_conditions.py`, `test_operations.py` (événement, étude, tâche, série,
  libération, durée), `test_scheduler.py` (hors grille), `test_worker.py` (alerte),
  `test_services.py` (accord), `test_plan_characterization.py`, `test_persistence.py`
  (migration), suite complète. Non vérifié en production.

### Calendrier « Entraînements » à part (issue #38, 22/12/2026)

Décisions de l'utilisateur du 19/12 (dans Home Assistant) et du 22/12 (même règle pour les
abonnements du téléphone) : les entraînements ont leur propre calendrier, comme les trajets, et
quittent « Planning ». Leur description ne contient que les consignes (`notes`), que la tablette
affiche telles quelles : ni type, ni lieu, ni état (« manqué » n'y est donc plus dit). Les
compétitions restent dans « Planning ». Clé de traduction HA, lue par la tablette :
`entrainements`. Tests : `test_calendar_feed.py`, `homeassistant/tests/test_calendar.py`.

### Changements de cours : salle et anciennes heures (issue #38, 22/12/2026)

Points 1 et 2 de #38, décisions de l'utilisateur du 22/12.

- La salle écrite par l'agenda (LOCATION) est gardée sur l'occurrence (`ActivityRow.room`, dans
  la colonne existante `received` : pas de migration). Elle sert à annoncer et à publier un
  changement de salle dans un même bâtiment, donc sans changement de lieu ; le planificateur et
  le routage ne lisent toujours que `place_id`. Cela revient sur « aucun texte n'est gardé »
  (refonte U, 03/12) pour ce seul usage.
- Une occurrence enregistrée avant cette version n'a pas de salle (`received` NULL) : la
  première synchronisation la lit sans y voir un changement. Un changement de salle arrivé
  entre-temps n'est donc pas vu à cette synchronisation.
- Tout changement d'un événement des 7 jours à venir est annoncé par une seule phrase qui
  donne ce qui diffère, ancienne valeur → nouvelle (titre, heures, lieu, salle). Les deux
  exceptions d'avant sont retirées : un titre qui change seul, et un lieu trouvé grâce à un
  alias. La synchronisation est la même pour tous les agendas : la règle vaut aussi pour les
  engagements des autres agendas, dont le texte du lieu est comparé de la même façon.
- Recalcul : inchangé dans sa règle (un changement annoncé, ou avant la limite de ce que le
  calcul lit). Un changement de salle, qui n'était pas un changement, en demande donc un,
  comme un titre seul annoncé, bien que le planificateur ne lise ni l'un ni l'autre.
- Limite connue : `class_changes` ne garde que le dernier changement par cours. Une salle qui
  change après un déplacement remplace celui-ci, et `previous_start` vaut alors la nouvelle
  heure.
- `class_changes` (`get_summary`, capteur « Changements de cours ») porte les heures d'avant le
  changement (`previous_start`, `previous_end`, lues dans l'audit de la synchronisation, qui
  garde désormais les anciennes heures mais toujours aucun texte) et la salle actuelle (`room`).
  Le champ `room` peut figurer dans `fields`.
- L'intégration transmet ces valeurs telles quelles : aucun changement de son code.
- Tests : `test_class_characterization.py`, `test_departures_summary.py`, `test_worker.py`.

### Séances sans minimum par défaut (issue #47, 22/12/2026)

Décision de l'utilisateur du 19/12 (« retire la règle que ça ne peut pas être inférieur à
60 min »), confirmée le 22/12 après mesure, avec deux précisions du même jour : pas de petites
séances d'appoint, et une séance de moins de la moitié de la séance préférée évitée sans être
interdite.

- Une activité découpée n'a plus de séance minimale par défaut (`MIN_SESSION_MINUTES` = 1 : la
  grille seule borne la plus courte). Une séance minimale donnée pour une activité
  (`session_min_minutes`) reste respectée, et un reste plus court qu'elle n'est toujours pas
  placé. Les activités existantes gardent leurs bornes : aucune migration.
- La répartition régulière pèse 1 par minute au lieu de 5 (`DISTRIBUTION_PER_MINUTE`) : deux
  séances courtes (100 chacune) coûtent plus qu'une séance entière de 120 min au-dessus de la
  part du jour, donc une séance entière n'est plus coupée pour égaliser les jours. Pour une
  séance préférée de 200 min ou plus, donnée à la main, la coupe peut encore l'emporter.
- Une séance plus courte que la moitié de la séance préférée coûte 200 de plus
  (`BRIEF_SESSION_COST`). Un reste court est donc partagé avec la séance qui le précède ; le
  travail court en entier, ou qui ne tient que dans de petits trous, reste planifié. Un seul
  seuil (`model.enough`) sert au solveur, au découpage d'une demande située (`model.split`,
  ce qui évite un trajet pour un quart d'heure) et à la part d'un travail à échéance lointaine
  (`service._spread` : jamais un quart d'heure maintenant et le reste plus tard).
- La préférence vaut pour toute activité découpée, y compris celles dont les bornes sont
  données à la main (30 à 90 : 210 min donnent 45 + 75 + 90, et non plus 30 + 90 + 90).
  Décision prise à la relecture, la règle approuvée ne prévoyant pas d'exception.
- Une journée faite de petits trous reçoit une séance par trou (`_add_family`) : avant, le
  nombre de séances d'un jour était compté en séances longues, ce que le minimum de 60 min
  masquait.
- `_spread` lit la grille du réglage (`session_preferences.granularity_minutes`) au lieu d'un
  15 écrit en dur.
- Mesure (sonde jetable, semaine de 4 jours, grille de 15 min, séances en minutes) :

  | Cas | Avant | Après |
  |---|---|---|
  | 10 h, journées libres | 5 × 120 | 5 × 120 |
  | 12 h, journées libres | 4 × 120 + 4 × 60 | 6 × 120 |
  | 10 h, trous d'une heure entre les cours | 10 × 60 | 10 × 60 |
  | 5 h, seulement des trous de 45 min | rien de placé | 6 × 45 + 30 |
  | 8 h, échéance dans 2 jours | 420 min placées | 450 min placées, dont 2 × 15 |
  | Tâche de 45 min | jamais placée, sans alerte | 1 × 45 |
  | 2 h 10 | 75 + 60 | 75 + 60 |
  | 4 h 10, dans un lieu ou non | 120 + 75 + 60 | 120 + 75 + 60 |

  Étapes intermédiaires écartées : sans minimum seul, 10 h donnaient 4 × 120 + 4 × 30 ; avec
  la répartition à 1 mais sans le coût des séances brèves, 2 h 10 donnaient 120 + 15, avec un
  trajet pour ce quart d'heure quand le travail est dans un lieu.
- Conséquences : la répartition entre les jours pèse moins face aux autres préférences
  (12 h donnent 240, 120, 240, 120 au lieu de 180 par jour). Tout reste est planifié : après
  1 h 50 travaillées sur 2 h, les 10 min restantes donnent une séance d'un quart d'heure, et
  un manque d'une minute avant une échéance est signalé (avant, moins d'une heure ne l'était
  pas). Le catalogue montre `session_minutes: [1, 120]` pour une activité sans minimum.
- Tests : `test_engine.py` (`test_work_shorter_than_an_hour…`,
  `test_long_work_keeps_whole_sessions…`, `test_a_short_rest_never_becomes_a_session_of_its_own`),
  `test_scheduler.py` (`test_a_short_rest_is_shared…`, `test_lower_bound`,
  `test_blocks_are_90_minutes_with_a_shared_remainder`,
  `test_work_that_only_fits_small_gaps…`), `test_review_d2.py`,
  `test_persistence.py`, `test_planning_service.py` (reste plus court qu'une séance minimale
  demandée).

### Travail flexible quelle que soit la portée (issue #41, 23/12/2026)

Constat de la revue du 21/12 : la portée « série » contournait deux règles d'une activité seule.

- `scheduling: fixed` est refusé pour l'étude et les tâches avant l'aiguillage entre une
  activité et sa série (`catalog.update_event`) : une seule règle pour les deux chemins. Avant,
  la portée « série » ou « celle-ci et les suivantes » rendait fixes les occurrences d'un
  objectif récurrent.
- Une heure donnée à toute la série d'un objectif récurrent suit la règle d'une occurrence
  (décisions de l'utilisateur du 23/12). Un objectif d'un seul bloc garde ses périodes et sa
  série ; chaque période à venir est tenue à ce jour et à cette heure (`time_minutes`, compté
  depuis le début de la période sur l'horloge locale, `ops._series_time`), y compris celles
  que le worker crée plus tard. Avant, la série était recréée avec des périodes décalées à
  cette heure, sans rien tenir.
- La période en cours n'est pas tenue : seules les suivantes le sont. Avec « celle-ci et les
  suivantes » depuis la période en cours, elle reste telle quelle (jamais annulée, son travail
  enregistré lui reste attaché) et la nouvelle série commence à la période suivante ; sans
  aucune période à venir dans sa série, la demande est refusée.
- Non livré : l'utilisateur a décidé le 23/12 que « celle-ci et les suivantes » change aussi
  la période en cours (titre, durée, lieu). Un premier code l'appliquait ; la relecture y a
  trouvé deux régressions, qui tiennent au modèle des séries : une série coupée n'est pas
  reliée à celle qui lui succède, donc une deuxième demande depuis la période en cours ne
  voit plus les périodes à venir, et un début de fenêtre donné annulait la période en cours.
  La décision est reportée à la refonte des séries.
- Une seule garantie, jugée sur le modèle de la série (`catalog._goal_held`) : l'heure tenue
  finit dans chaque période, la plus courte comprise (`ops.SHORTEST_PERIOD`). Elle est donc
  refusée après minuit pour un objectif par jour, après la fin de la semaine pour un objectif
  par semaine, et à partir du 29 pour un objectif par mois, que l'heure soit donnée ou que la
  durée soit allongée plus tard. Un objectif découpé en séances ne reçoit pas d'heure (« ses
  heures se donnent par une condition »), même rendu découpé après coup.
- `_series_time` ajoute le décalage sur l'horloge locale. Cela corrige aussi une série flexible
  ordinaire reconstruite à travers un changement d'heure, dont l'heure glissait d'une heure.
- `create_event` accepte une heure à la création d'un objectif récurrent : c'est un objectif
  dont la série reçoit ensuite cette heure, par le même chemin (`update_series`) et la même
  garantie (`_goal_held`). Pas de règle propre à la création : consigne de l'utilisateur du
  23/12 (un mécanisme général couvre les cas particuliers), qui remplace le refus « l'heure
  se donne à une de ses occurrences » du 21/12.
- Limite : le résultat de l'opération dit que l'heure change, sans porter l'heure tenue.
- Tests : `test_operations.py` (`test_the_work_of_a_goal_stays_flexible_whatever_the_scope`,
  `test_a_time_given_to_a_whole_goal_holds_each_week_at_that_time`,
  `test_a_time_given_from_one_period_of_a_goal_on`,
  `test_a_goal_by_day_or_month_is_held_within_every_period`,
  `test_a_goal_created_with_its_time_is_held_like_its_series`).

### Audit des règles du 23/12 : premiers défauts du catalogue (issue #58)

L'utilisateur a demandé le 23/12 de relire chaque règle du projet (utilité, simplifications,
améliorations) : 360 règles relevées, les propositions importantes contredites puis vérifiées
(inventaires hors dépôt, programme dans les issues #58 à #62). Premiers défauts corrigés :

- `restore` sur une activité qui n'est pas annulée ne fait plus échouer la demande : il n'y a
  rien à restaurer, le reste de la demande s'applique (avant : « activité active : non
  modifiable »).
- Déclarer plus de minutes que la séance n'en prévoyait enregistre ce que l'utilisateur dit
  (« 2 h 30 sur la séance de 2 h ») : la séance est faite et le travail compte en entier
  (avant : refusé).
- Tests : `test_decisions.py` (restauration), `test_domain_rules.py`
  (`test_more_work_than_the_session_planned_is_recorded_as_said`).

### À trancher par l'utilisateur (0.23.0)

Points ouverts à la 0.23.0, que le code ne tranche pas ; le comportement livré est celui décrit
dans la section renvoyée.

- Issue #2, trajet de l'aperçu calculé depuis la position du téléphone (origine `gps`, ancre
  ordinaire, `engine.first_origin`) : lu dans le code, non rejoué. Son départ peut suivre de
  peu le calcul ; parti avant l'accord, il périme l'aperçu comme tout trajet de son plan, car
  `engine.under_way` n'exclut que le trajet sur lequel est l'utilisateur (ancre `stay-in:`)
  (« Aperçu publié tel quel »).
- Issue #21, recherche du retour toujours sans borne quand rien ne suit dans l'horizon (fin de
  chaîne, ou dernière activité insérée) : une activité du soir sans transport vers la résidence
  de la semaine, suivie de rien, y est placée avec un retour vers la résidence suivante, comme
  avant #21 (même section, « Non corrigé »).
- Issues #4 et #5 : retard annoncé à tort après le départ théorique du bus prévu, puis « à
  bord » d'une autre ligne ; décision attendue, à revoir un vrai matin avec le temps réel servi
  (même section).
- Issue #6, autres points (sons, montée à bord) : en attente d'une décision (« Contrôle de
  départ depuis le lieu, un seul rayon « parti du départ » »).
- Lieu de départ supprimé entre le plan et le contrôle de départ, lu comme une origine `gps`
  (revue de l'issue #6) : choisi en revue, sans décision de l'utilisateur. Effets : le
  contrôle part de la position du téléphone, sans question « Tu n'es pas parti » ni recalcul
  demandé par le contrôle. Avant, tout le contrôle échouait (`JobError`) et ni avis ni rappel ne
  partait jusqu'au recalcul (même section).
- Règle de l'arrêt MOTIS d'un lieu déplacé : à trancher à l'étape 5 (zones lues) du plan des
  agendas et lieux connus dans Home Assistant (§13, décision du 19/12, issues #25 et #39).
- Issue #8, heures auxquelles une question du planning peut être notifiée et manière d'y
  répondre (décisions demandées dans l'issue, non prises) : une question est notifiée dès le
  calcul qui la soulève, à toute heure (une question est partie à 3 h avec le recalcul de nuit),
  et sa notification n'a pas de bouton de réponse (seule « Tu vas au cours ? » en a :
  `custom_components/tempo/notify_bridge.py`) (« Question du planning laissée au jugement de
  Lia »).

## 13. Décisions techniques conservées

- Un dépôt public sous licence MIT depuis 0.11.0 : backend, worker, base, routage,
  déploiement et intégration Home Assistant (`custom_components/tempo` et `hacs.json` à la
  racine, où HACS les cherche, projet de développement dans `homeassistant/`). L'intégration
  vient du dépôt `tempo-homeassistant`, fusionné avec son historique Git ; ce dépôt n'est
  archivé ou supprimé qu'après la bascule HACS de la production, sur accord explicite. Une
  seule version pour le backend et l'intégration (`homeassistant/tests/test_metadata.py`). Historique des fichiers déplacés dans `homeassistant/` : `git log --full-history -- tests/` (le renommage est dans le commit de fusion, que `--follow` ne traverse pas) ; HACS installe depuis la dernière release, la première qui contient l'intégration est v0.11.0. coachbox, service séparé qui écrit par l'API, a son propre dépôt public
  sous licence MIT, `mtx26/coachbox`. Les fichiers du skill Graphify restent sous leur licence d'origine
  (Apache-2.0, voir `.claude/skills/graphify/NOTICE`).
- Python 3.13 + `uv` (verrou `backend/uv.lock`), Ruff, mypy `--strict`, pytest ; `tzdata`
  explicite ; client HTTP `httpx2` ; aucun LLM dans Tempo : le modèle (Claude, API d'Anthropic,
  depuis Lia 0.3.0), son choix, son cache et sa mesure sont ceux de Lia (issue #32). Tempo garde un
  préfixe stable pour son cache implicite : consigne puis outils, ordre fixe, vérifié par test.
- iCal : `icalendar` + `recurring-ical-events`, avec pré-analyse de la source car la
  bibliothèque ajoute un RECURRENCE-ID aux événements non récurrents et inverse silencieusement
  DTSTART/DTEND incohérents.
- Tests d'intégration PostgreSQL locaux via `pgserver` (PostgreSQL 16) ; PostgreSQL ≥ 15 requis
  (`NULLS NOT DISTINCT`).
- Image de routage : binaire officiel MOTIS v2.11.4 épinglé par SHA-256 ; reconstruction des
  graphes dans un volume séparé avec bascule atomique et conservation de la version précédente.
- Les e-mails du coach sont lus hors de Tempo, par coachbox, qui écrit les séances par l'API
  comme tout service connecté ; un élément protégé par l'utilisateur donne une proposition
  (demande de l'utilisateur du 01/12 ; elle remplace la règle « un e-mail libre interprété par
  LLM n'est jamais appliqué sans approbation »).
- Une seule surface métier : le catalogue d'opérations (`/v1/operations`, et `/mcp` pour Lia et Claude),
  celle des services connectés aussi (éléments de leur source).
  L'intégration HA lit elle aussi par opérations (`get_summary`, `get_schedule`, `list_activities`,
  `list_proposals`, `list_notifications`, `get_context`, `list_places`), plus `/v1/diagnostics`
  pour l'état des services, et règle ses paramètres
  techniques par `update_settings`.

### Refonte vers l'architecture E (décision du 30/11/2026)

**Contexte.** L'audit du 29/11/2026 a mesuré quatre causes structurelles :
- la planification abandonne des activités faute d'intégrer les trajets au modèle : sur un
  rejeu d'itinéraires MOTIS réels, 0 plan valide sur 20 et 7,1 activités non placées en
  moyenne ;
- le plan publié repose sur trois supports aux identifiants instables ;
- Lia exécute ses mutations de façon spéculative et recopie les propriétés des opérations
  dans plusieurs registres parallèles ;
- la confirmation repose sur un code dérivé d'un identifiant exposé (retiré à l'étape 7b), et
  des données métier datées sont
  stockées en JSON.

**Options étudiées.** Statu quo corrigé, refonte évolutive par représentations, refonte
radicale, agent LLM générique de Home Assistant avec serveur MCP, et architecture E.
L'architecture E a été retenue après contre-analyse indépendante de chaque candidate. Les
mesures et prototypes de conception sont conservés hors dépôt.

**Choix.**
- **Couches et opérations.**
  - Pas de paquet `core` : les types de base restent dans `transport` (qui ne dépend que de
    `timeutil`, `const` et `logs`) et `domain/models` ; les déplacer relocaliserait sans
    simplifier. Les couches du §3 sont vérifiées par les contrats d'import.
  - Un registre unique décrit chaque opération (`Operation` : `label`, `mutates`, `replan` ;
    les champs d'exposition et de confirmation n'existent plus).
    L'entité touchée se lit dans le résultat typé de l'opération.
- **Plan publié unique** (`plan_item`).
  - Identifiants stables : une séance garde son identifiant par appariement à la
    publication, une activité garde le sien, un trajet est identifié par son ancre.
  - `schedule_version` reste le journal des calculs.
  - Les séances passées restent visibles.
- **Planification.**
  - Un seul modèle CP-SAT intègre les trajets : circuit ouvert des nœuds situés, sans retour
    implicite au domicile.
  - Les durées viennent de profils MOTIS exacts par paire de lieux et par date
    (`travel_profile`). Ces profils sont construits la nuit dans l'ordre de classement du
    routage, avec les préférences de transport.
  - L'origine GPS et les paires sans profil sont routées en direct.
  - Une seule réparation bornée, puis plan partiel ou proposition (réparation retirée à
    l'étape R5 de la refonte U : un plan refusé laisse le plan publié). Le validateur reste
    indépendant.
- **Objectif.**
  - Un objectif pondéré unique : la hiérarchie lexicographique a été mesurée moins bonne à
    budget égal.
  - Placement à 5 000 par minute pour tout ce que Tempo place (poids unique, refonte U R2),
    dominance des préférences vérifiée à la construction du modèle.
  - Plus de plafond quotidien implicite par tâche ; la tolérance n'entre plus dans le modèle
    (refonte U, R3) : elle ne sert qu'au choix du trajet publié.
  - Budgets initiaux : 30 s dans le worker, au plus 20 s en conversation, ajustés sur mesure.
    Les plans restent valides sans être identiques d'un calcul à l'autre.
- **Routage.**
  - Pagination supprimée. Une requête MOTIS par recherche et par régime d'accès. Une seconde
    requête de toute la plage n'est faite que si la prolongation native s'arrête sur une
    plage vide.
  - Les accès en voiture ou à pied passent par `fromOffsets`/`toOffsets`.
  - En panne MOTIS, le plan s'appuie sur l'horaire théorique en cache, avec des trajets non
    confirmés et un plan partiel.
- **Confirmation** (décision de l'utilisateur du 30/11/2026, qui remplace le code secret de
  6 chiffres retenu le même jour).
  - La confirmation obligatoire est conservée (§2). Un ensemble cohérent de changements se
    confirme en une fois.
  - L'utilisateur confirme ou refuse en langage naturel. Lia estime son accord et
    l'enregistre par un outil de contrôle de la conversation, hors catalogue, sur une demande
    déjà présentée, jamais dans le tour qui l'a préparée (§4, §9).
  - Motif : ergonomie (rien à recopier) et simplicité du code ; l'objectif est d'éviter les
    modifications involontaires, pas une sécurité excessive pour un usage personnel. Une liste
    fermée de réponses reconnues sans LLM a été écartée : l'utilisateur veut un vrai langage
    naturel, jugé par l'IA.
  - Expiration : PLAN_PROPOSAL_VALIDITY pour une demande de conversation, 24 h pour un
    brouillon. Les propositions du planificateur et du coach n'expirent pas.
- **IA.**
  - La logique métier de la conversation est indépendante du modèle, servie à Lia par MCP ;
    Tempo n'a plus d'adaptateur de modèle (issue #32).
  - L'adaptateur MCP, OAuth et le fournisseur d'identité sont différés.
- **Données datées typées.**
  - Lieux prévus, accès temporaires et présences aux cours sont stockés dans des tables
    typées, avec clés étrangères.
  - Le refus du jour est dérivé des propositions refusées.
- **Constantes.** Les limites artificielles sont supprimées plutôt que remplacées par de
  nouvelles limites fixes.

**Conséquences.**
- Migrations Alembic par étape, montée et descente vérifiées sur une base de test
  représentative, sans accès à la production.
- Les identifiants des trajets du calendrier changent une fois.
- Les propositions en attente lors de la bascule du plan sont reproposées.
- Les anciennes implémentations sont retirées dès que la nouvelle est validée.

### Gestion unifiée des lieux (décision du 04/12/2026, précisée les 06 et 07/12/2026)

**Contexte.** Les lieux étaient décrits par quatre mécanismes : la liste JSON du réglage
`residence_alternation` (résidences, période, heure commune et heures par date), les colonnes
d'accès de `place`, la table `temporary_access` et les lieux prévus. Les usages d'un lieu
n'étaient pas tous connus avant sa suppression (gabarits de séries, conditions de trajet), les
alias avaient deux normalisations et Lia devait renvoyer la liste complète des alias.

**Options étudiées.** Garder le stockage actuel ; ne changer que le stockage de l'alternance
(alternance à parts égales) ; modèle généralisé (une ligne par lieu et par rythme). Analyse de
faisabilité et inventaire des règles avant implémentation (04/12).

**Choix (demande et réponses de l'utilisateur, `u/brief-lieux.md`).**
- `base_location` : une ligne par lieu et par rythme (`start_day`, `length_days`,
  `every_days`), plusieurs lignes possibles pour un lieu, rythmes inégaux (un week-end sur
  deux). Le rythme vaut aussi avant `start_day`. Un pavage sans trou ni chevauchement est
  vérifié à l'écriture. Une seule heure de changement commune (`residence_switch_at`) ; sans
  elle, changement après le dernier cours du jour, sinon question dont la réponse devient
  l'heure commune. Le lieu de base du jour sert de référence (lumière du jour, recherche
  d'adresse). `set_residence_alternation` garde l'entrée simple du cas courant.
- `place_access` : une seule table des points d'accès ; sans dates = permanent, avec dates =
  prioritaire pendant la période ; un accès donné pour une seule recherche passe avant ;
  `set_place_access` / `clear_place_access`, point d'accès et durée toujours obligatoires.
- `place_uses` complet : séries ayant une occurrence à venir et conditions de trajet bloquent
  la suppression d'un lieu.
- Une seule normalisation des alias, `add_aliases` / `remove_aliases` ; `get_position` retiré
  (sa réponse est dans `get_location.gps`).
- Abandonné : le lien d'un lieu prévu à un événement (`planned_location.activity_id`).
- Gardé : `AmbiguousLocationError`, tant que des lieux prévus qui se chevauchent peuvent
  exister en base.

**Conséquences.** Migrations 0034 (`place_access`) et 0035 (`base_location`) ; la descente de
0035 refuse une perte (rythmes inégaux, plusieurs lignes d'un lieu, heure commune sans ligne) ;
les heures par date, abandonnées à la montée, ne reviennent pas.
`get_context.residences`, `planned_locations` et `list_places` gardent leur forme (contrat HA),
les clés `residence_alternation` et `residence_change_times` de `get_context` / `get_rules`
sont remplacées par `base_locations` et `residence_switch_at`. Une demande en attente qui
utilise une opération retirée est refusée à sa confirmation.

**Révisé le 19/12/2026 (décisions de l'utilisateur, issue #8 ; §7 et §12).** L'heure commune
et la question sont retirées : un jour de changement sans cours change à 12 h ; une heure
donnée pour un seul jour de changement (`set_residence_switch`, réglage `residence_switches`)
passe avant la fin du dernier cours et avant 12 h. `get_context`, `get_rules` et
`get_residence_schedule` donnent `residence_change_times` au lieu de `residence_switch_at`.

### Agendas et lieux connus dans Home Assistant (décision du 19/12/2026, issues #25 et #39)

**Contexte.** Demande de l'utilisateur du 19/12 : plus aucune entrée iCal, tous les agendas
viennent de Home Assistant ; HA est la seule source des lieux connus et Tempo y crée ou modifie
les zones quand un lieu change en conversation ; une seule source par donnée, sans doublon,
y compris entre les projets liés (Lia, coachbox, moodlebox, infrastructure). Constats vérifiés :
- le flux de l'université est lu deux fois, par le worker (`ics_url`) et par HA ;
- les lieux sont dans deux registres : seules les zones cochées sont liées, les autres lieux
  n'existent que dans Tempo ;
- deux règles existent pour un lieu déplacé (`upsert_place` efface l'arrêt MOTIS,
  `sync_zones` le garde) ;
- deux calculs existent pour la présence dans une zone (l'intégration et `in_zones` de HA) ;
- les échéances Moodle arrivent deux fois (tâches de moodlebox et agenda HA « Remises
  Moodle ») ;
- `calendar.get_events` ne rend ni uid ni recurrence_id ; l'entité (`async_get_events`) et
  `GET /api/calendars/<id>` les rendent ;
- `remote_calendar` 2026.12 écarte les événements annulés ;
- l'écriture d'une zone exige un administrateur (WS `zone/*`, `require_admin`) ;
- le flux de l'université vu par HA n'a ni RRULE ni RECURRENCE-ID, et tous les cours à venir de
  Tempo s'y retrouvent par UID et heure ;
- les tests de l'intégration tournaient sur HA 2026.2.3, la production sur 2026.12.2 ; réglé par
  l'étape 1 ci-dessous (0.23.0) : tests sur HA 2026.12.2 (Python 3.14).

**Options étudiées.**
- A, statu quo : ne répond pas à la demande.
- B′, l'intégration est le seul pont : elle lit les agendas et applique les zones demandées.
- C, le backend lit et écrit HA par son API avec un jeton administrateur.

L'architecte recommandait C. Les trois contre-analyses (relecteur, sécurité, spécialiste HA)
l'ont rejetée ou corrigée : jeton administrateur dans le conteneur `api`, exposé sur Internet et
à la porte MCP ; écriture HA puis commit PostgreSQL sans coordinateur (zone orpheline,
« Aucune modification » démenti) ; crochet aux trois sites de commit.

**Choix (réponses de l'utilisateur du 19/12).**
- **B′.** Aucun jeton HA dans Tempo.
  - Agendas : l'intégration lit les agendas cochés dans le processus de HA et les pousse au
    backend. Pour un agenda indisponible ou disparu, elle envoie « indisponible », jamais une
    liste vide. Le backend réutilise le rapprochement de `sync.ics_repository`.
  - Zones : un changement de lieu en conversation écrit une intention de zone dans la même
    transaction (boîte d'envoi avec acquittement, comme les notifications), rien à l'aperçu.
    L'intégration l'applique après `lia_reply` (quelques secondes) ou au tour suivant (60 s au
    plus). Le lieu reste « en cours » jusqu'à l'acquittement.
- **Agendas.** Première version : l'agenda de l'université seul, lu comme des cours. Un cours
  annulé est publié « disparu » ; le point 3 de #38 est abandonné.
- **Lieux en zones.** Seulement les lieux utiles. Les bâtiments proches sont regroupés en une
  zone par campus, avec les codes de bâtiment en alias. Les arrêts d'accès restent des points
  de trajet dans Tempo, sans zone.
- **Zones créées par Tempo.**
  - Elles sont actives : la présence reste décidée par HA (#34).
  - Une zone qui chevauche `zone.home` est refusée.
  - Une zone supprimée dans HA alors que son lieu sert encore (résidence, accès, activité) est
    recréée.
  - `zone.home` n'est jamais modifiée par Tempo.
- **Échéances Moodle.** Une seule source : les tâches écrites par moodlebox.
  - L'agenda « Remises Moodle » et le flux ICS de moodlebox sont retirés.
  - Le réglage `deadline_calendars` disparaît.
  - La tâche porte dans HA l'heure exacte de sa remise.
- **Moodle pour les assistants** (moodlebox#2). moodlebox est le seul service Moodle : il offre
  ses outils de lecture à Lia et à claude.ai, et le dépôt de devoir à claude.ai seulement.
  moodle-mcp est arrêté depuis le 19/12 (fuite du jeton).

**Conséquences.**
- Code supprimé : `sync/ics.py`, `fetch_ics` et `is_public_host`, `/v1/ics`, `ics_url`,
  `recurring-ical-events`, l'écran iCal et le choix des zones de l'intégration, `_in_zones`,
  `deadline_calendars`.
- Le worker perd sa sortie Internet.
- `icalendar` reste pour les flux publiés (`api/calendar_feed.py`).
- Les cours gardent leur identité : leurs clés passent de `université|UID|` à `<agenda>|UID|`
  par une commande unique, d'abord à blanc. Elle ne s'applique que si tous les cours à venir
  sont appariés.
- Ordre de déploiement : la pile d'infrastructure d'abord, puis l'image et l'intégration de
  même version. Une route n'est retirée qu'une version après le dernier appelant.

**Étapes réversibles.**
1. Tests de l'intégration sur HA 2026.12 (Python 3.14), minimum de `hacs.json` relevé.
   Changement séparé, préalable à tout le reste.
2. Agendas en mode fantôme : l'intégration pousse l'agenda choisi, le backend compare avec
   l'import iCal sans rien écrire. Critère : aucun écart inexpliqué sur les cours à venir.
3. Bascule des agendas.
   - Commande de renommage des clés (à blanc, puis réelle).
   - Choix de l'agenda dans les options de HA.
   - `ics_sync` arrêté.
   - Côté infrastructure, une automatisation relit les agendas distants toutes les 5 min (révisé
     le 21/12, voir plus bas).
   - Retour arrière : la commande inverse et la version précédente.
4. Retrait de l'import iCal et de la sortie Internet du worker, une version après la bascule
   vérifiée. Le §13 « iCal » est mis à jour à cette étape.
5. Zones lues : toutes les zones stockées et `in_zones` de HA. Une seule fonction lie une zone
   à son lieu. La règle de l'arrêt MOTIS d'un lieu déplacé est à trancher ici.
6. Zones écrites : boîte d'envoi, état « en cours », recréation d'une zone retirée encore
   utilisée, refus de `zone.home` et des chevauchements de la maison.
7. Export des lieux utiles : un compte à blanc, puis les zones de campus avec les bâtiments en
   alias.
8. Échéances Moodle : l'heure de remise dans la tâche HA, puis le retrait de l'agenda
   « Remises Moodle », du flux ICS de moodlebox et de `deadline_calendars`.

**Révisé le 21/12/2026 (réponses de l'utilisateur).**
- Pas de mode fantôme : l'étape 2 est retirée. La vérification qu'elle portait se fait une fois,
  à la bascule : l'agenda poussé par HA passe par le rapprochement de `sync.ics_repository` dans
  une transaction annulée, avant la commande de renommage à blanc ; la bascule ne se fait
  qu'avec aucun écart inexpliqué sur les cours à venir.
- L'agenda de l'université est choisi dans les options de l'intégration, à la place de
  `ics_url`.
- Relecture uniforme : tous les agendas distants de HA (iCloud et tous les flux Remote
  Calendar : université, remises Moodle, agendas lus par Tempo) sont relus toutes les 5 min
  (décision de l'utilisateur du 21/12, automatisation côté infrastructure : infrastructure#39) ;
  un cours déplacé arrive dans HA en 5 min au plus.

**Réalisé le 21/12/2026 (0.24.0, à vérifier en réel).**
- Deux listes dans les options : agendas de cours, autres agendas (occupés) ; un agenda n'est
  que dans une liste. Le cas réel d'un agenda iCloud non lu (« rien de prévu ») a élargi la
  première version à tout agenda.
- Bascule sans commande ni essai à blanc (`take_over`) : un agenda de cours reprend les cours
  du flux iCal qu'il nomme (même UID, même début : les identifiants d'occurrence de HA ne
  suivent pas ceux de l'import iCal), retire les autres sur la période lue et efface `ics_url`.
  La vérification « aucun écart inexpliqué » devient une règle : un agenda qui ne nomme aucun
  cours de l'horaire ne remplace rien (« horaire non reconnu ») ; s'y ajoutent l'avis des cours
  retirés de la semaine et la sauvegarde de la base avant le déploiement.
- Échéances Moodle (21/12, remplace le choix du 19/12) : une remise est une tâche, hors de
  Tempo ; moodlebox la montre dans HA (moodlebox#1) ; l'utilisateur demande à Lia du temps pour
  un devoir, et Lia crée la tâche dans Tempo. `deadline_calendars` est retiré dès la 0.24.0.
- Un événement journée entière d'un agenda est affiché, jamais du temps occupé.
- Restent pour la version suivante : le retrait de l'import iCal du worker, de `/v1/ics` et de
  la sortie Internet du worker (étape 4).

### Refonte par les règles générales (décision du 23/12/2026)

**Contexte.** L'utilisateur a fait relire chaque règle du projet le 23/12 (360 règles ; les
propositions importantes contredites puis vérifiées). Trois causes reviennent : la même règle
écrite dans plusieurs chemins (création, modification, occurrence, série ; backend et
intégration ; worker et planificateur), des demandes acceptées qui ne font rien, des restes de
fonctions retirées. Devant une liste de correctifs (issues #58 à #62), il a demandé « une refonte
profonde », des règles générales énoncées et analysées, et rappelé son principe : être le plus
général possible, couvrir les cas particuliers par un mécanisme général, sans règle trop précise.

**Options examinées.**
- Statu quo et correctifs chemin par chemin : les défauts du type de l'issue #41 reviennent.
- Une description normalisée d'activité, un contrôle et des tables (architecte) : écartée par la
  contre-analyse comme un rangement du chemin d'écriture, qui garde les règles particulières,
  ne touche ni au départ ni à la planification et unifie vers le refus.
- État dérivé plutôt que stocké (séries en couches, trajet suivi comme entité) : gain proche,
  trois migrations de données et le contrat Home Assistant changés ensemble ; gardée comme
  réserve d'idées, pas comme plan.
- **Retenue : une refonte par les règles.** La charte ci-dessous devient la référence ; chaque
  domaine est réécrit pour en découler, et ce qui la contredit est retiré.

**Charte : les règles générales de Tempo.**
1. Ce que tu as fixé ne bouge pas : événements fixes, agendas importés, compétitions, ce qui a
   commencé, une heure que tu as donnée.
2. Tu n'es jamais à deux endroits ; chaque trajet nécessaire est planifié.
3. Tes « jamais » sont des murs, tes « plutôt » des préférences ; un entraînement par jour.
4. Rien après une échéance sans ton accord.
5. Tout ce qui tient est placé. Quand tout ne tient pas, l'échéance la plus proche passe
   d'abord ; ce qui ne tient pas est dit.
6. Ensuite, dans cet ordre : tes souhaits ; ne pas bouger ce qui est publié ; la forme des
   séances (longues, jamais minuscules si c'est évitable, une pause entre deux) ; des journées
   équilibrées ; le moins de trajet ; au plus tôt.
7. Quatorze jours sont détaillés ; le lointain avance à son rythme.
8. Le plan est le meilleur trouvé dans le temps donné, le même pour la même demande ; il est
   recalculé quand quelque chose change ; sinon l'ancien reste, et c'est dit.
9. Ce que tu dis est fait ; ce que tu as touché reste comme tu l'as laissé ; une demande qui ne
   peut rien faire le dit.
10. Rien n'est supprimé, ignoré ni perdu en silence.
11. Chaque changement est dit une fois, avec l'urgence qui convient.
12. Tempo ne demande que ce qu'il ne peut pas savoir.
13. Tout changement passe par la conversation : un aperçu, puis ton accord.
14. Une source fait autorité sur ses seuls éléments et ne retire rien quand elle est en panne ;
    Tempo n'appelle aucun modèle ; ta position ne vient que de ton téléphone et ne sort pas.
15. La même règle vaut pour toutes les catégories et tous les chemins, sauf exception écrite ici.

**Décisions de l'utilisateur du 23/12 sur ce que « optimisé » veut dire** (règles 5 et 6) :
- semaine trop pleine : l'échéance la plus proche passe d'abord, quelle que soit la catégorie
  (avant : le plus de minutes placées, sans regarder quoi) ;
- avec de la marge : le travail est placé au plus tôt (avant : aucun ordre garanti) ;
- une journée : à travail égal, des journées équilibrées plutôt qu'une pleine puis une vide, par
  préférence et non par plafond (avant : rien ne mesurait la charge d'une journée) ;
- les trajets : à choix égal, le créneau qui demande le moins de trajet (avant : un trajet ne
  pesait pas dans le choix).
L'ordre de ces trois préférences entre elles (journées équilibrées, puis trajets, puis au plus
tôt) est proposé ici sans décision de l'utilisateur : à confirmer sur des plans mesurés.

**Conséquences connues.**
- « Au plus tôt » et « le moins de trajet » sont des coûts qui ne valent jamais zéro : l'arrêt du
  solveur à sa borne (`_StopAtBound`) ne joue plus tel quel. La forme retenue (terme dans
  l'objectif, seconde résolution, borne recalculée) se choisit par la mesure, avec le temps de
  calcul.
- « L'échéance la plus proche d'abord » demande un second étage au-dessus du poids unique d'une
  minute non placée (décision du 03/12, remplacée pour ce cas).
- « Le même plan pour la même demande » est la réponse attendue à l'issue #40 : « au plus tôt »
  départage les plans de même coût ; le déterminisme de la recherche reste à mesurer.
- La spécification est séparée de son journal (issue #11) : la charte ouvre le §2.

**Ce qui est gardé.** Un seul modèle de planification, trajets compris ; la condition comme seul
mécanisme des « jamais » et des « plutôt » ; l'aperçu publié tel quel ; OR-Tools, MOTIS,
PostgreSQL, Home Assistant.

**Étapes, chacune livrée et validée seule.**
1. Mesurer l'issue #40 (banc, sans changement) : rien de ce qui se prouve par « plans
   inchangés » ne commence avant.
2. Séparer la spécification de son journal et écrire la charte au §2 (issue #11).
3. Activités : un seul contrôle « avant, après » pour la création, la modification, une
   occurrence et un modèle de série, et une table des champs partagée ; les défauts de l'issue
   #58 passent par lui. Séries : une série coupée reste reliée à celle qui lui succède, ce qui
   rend possible « celle-ci et les suivantes » depuis la période en cours (issue #41).
4. Avis et rappels : un avis se ferme quand son sujet disparaît ; rien n'est perdu en silence
   (issue #59).
5. Planification : une formule de stabilité, les blocs bornés à l'horizon, tout manque dit, un
   plan arrêté par le temps dit (issue #60) ; puis les quatre décisions ci-dessus, mesurées au
   banc avant d'être livrées.
6. Retrait du flux iCal hérité (issue #62).
7. Départ : un trajet suivi a un seul état et une seule notification (issue #61), à juger sur
   de vrais matins avant toute réécriture.

Notes de conception hors dépôt : inventaires de l'audit, registre de ce qui doit être préservé
(22 invariants, 66 décisions datées), règles générales de la planification, options et
contre-analyse.
