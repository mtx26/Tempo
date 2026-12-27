# Tempo — Architecture et spécification

Document de référence unique du produit : besoins, règles métier, architecture, modèle,
contrats, décisions techniques vérifiées, état réel et écarts. L'installation, la
configuration et l'exploitation sont dans le [README](README.md) et [`docs/`](docs/) ; les
règles de développement dans [AGENTS.md](AGENTS.md). Section 12 : ce qui est réellement fait,
vérifié, ou non.

## 1. Vision et besoins

Tempo est un gestionnaire personnel global auto-hébergé. **La conversation en langage naturel
(texte ou voix) est l'interface complète de gestion quotidienne ; la page « Tempo » de Home
Assistant et le formulaire de son calendrier servent aux changements faits à la main, sans
assistant** (décisions de l'utilisateur du 26/12, #77, règles au §2). Home Assistant fournit la
conversation, le GPS du téléphone, les notifications, cette page, ces calendriers et l'affichage
passif du travail restant. Aucun autre formulaire métier, menu, bouton de validation, site ou compte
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
| B04 | Université : cours et examens fixes synchronisés depuis les agendas de cours de Home Assistant, modifications et annulations sans doublon. |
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

### Règles générales

Charte décidée par l'utilisateur le 23/12/2026 (§13, « Refonte par les règles générales »). Elle
dit la cible : les règles détaillées des §2 à §11 doivent en découler, et ce qui la contredit
dans le code est un défaut à corriger. Ces défauts sont connus et ouverts (§12, « Limites et
écarts connus » ; état de la charte à la fin de cette partie).

1. Ce que tu as fixé ne bouge pas : événements fixes, agendas importés, compétitions, ce qui a
   commencé, une heure que tu as donnée.
2. Tu n'es jamais à deux endroits ; chaque trajet nécessaire est planifié.
3. Tes « jamais » sont des murs, tes « plutôt » des préférences ; un entraînement par jour.
4. Rien après une échéance sans ton accord.
5. Tout ce qui tient est placé. Quand tout ne tient pas, l'échéance la plus proche passe
   d'abord ; ce qui ne tient pas est dit.
6. Ensuite : tes souhaits ; ne pas bouger ce qui est publié ; la forme des séances (longues,
   jamais minuscules si c'est évitable, une pause entre deux) ; le moins de trajet ; des
   journées plus pleines au début, qui s'allègent peu à peu.
7. Quatorze jours sont détaillés ; le lointain avance à son rythme.
8. Le plan est le meilleur trouvé dans le temps donné, le même pour la même demande ; il est
   recalculé quand quelque chose change ; sinon l'ancien reste, et c'est dit.
9. Ce que tu dis est fait ; ce que tu as touché reste comme tu l'as laissé ; une demande qui ne
   peut rien faire le dit.
10. Rien n'est supprimé, ignoré ni perdu en silence.
11. Chaque changement est dit une fois, avec l'urgence qui convient.
12. Tempo ne demande que ce qu'il ne peut pas savoir.
13. En conversation, tout changement a un aperçu, puis ton accord. À la main (page « Tempo »,
    calendrier), ton geste est ton accord ; la page montre un aperçu quand autre chose bouge.
14. Une source fait autorité sur ses seuls éléments et ne retire rien quand elle est en panne ;
    Tempo n'appelle aucun modèle ; ta position ne vient que de ton téléphone et ne sort pas.
15. La même règle vaut pour toutes les catégories et tous les chemins, sauf exception écrite ici.

Décisions de l'utilisateur du 23/12 et du 27/12 (ordre choisi sur des plans mesurés, issue #60)
sur ce que « optimisé » veut dire (règles 5 et 6 ; mécanisme au §8, « Ordre des buts ») :
- semaine trop pleine : l'échéance la plus proche passe d'abord, quelle que soit la catégorie,
  même si moins de minutes sont placées au total ;
- à souhaits, stabilité et forme des séances égaux, le moins de trajet ;
- puis un mélange de journées équilibrées et de « au plus tôt » : les journées commencent plus
  pleines et s'allègent peu à peu, par préférence et non par plafond.

**État de la charte.** Le comportement livré est celui des règles détaillées et des §4 à §11.
Restent à faire, par les étapes du §13 :
- règle 8 : une même demande peut encore donner plusieurs plans de même coût (issue #40), et un
  plan arrêté par le temps n'est pas dit (issue #60) ;
- règle 11 : un trajet suivi peut être dit plus d'une fois (issue #61).

### Règles détaillées

- Les cours et examens universitaires (agendas de cours de Home Assistant, §6) sont fixes ;
  leur agenda reste l'autorité sur ses événements et ses changements (ajout, annulation,
  horaire) sont appliqués immédiatement, même le jour même, sans accord. Un cours est une
  activité fixe comme les autres (source `ical`), que seuls la synchronisation, la présence
  déclarée et la réponse « examen » modifient.
- Une seule sorte de donnée, l'activité (étude, tâche, entraînement, compétition, événement
  personnel) : l'étude, les tâches, les entraînements et les sorties sont flexibles (en un bloc
  ou en séances) ; les compétitions et les rendez-vous fixes ne bougent jamais.
- Une seule sorte d'échéance : rien n'est planifié après une échéance sans l'accord de
  l'utilisateur (le réalisable est planifié ; Lia propose une nouvelle échéance, la simule et ne
  l'applique qu'avec son accord). Une révision pour un examen du planning finit au début de
  cet examen : Lia le donne comme fin de la fenêtre du travail (`window_end`), sauf autre
  échéance dite par l'utilisateur ; Tempo ne relie pas l'étude à l'examen (décision de
  l'utilisateur du 23/12, issue #69).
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
  et l'accord une séance qu'il place ou qu'il pouvait déplacer a commencé (toute séance planifiée
  encore à venir à l'aperçu, même si la demande la supprime ou la déplace : portée validée le
  19/12, §4), une séance en cours à
  l'aperçu s'est terminée sans être déclarée faite (la déclaration peut venir de la demande
  elle-même, « j'ai fini », décision du 21/12), ou un trajet de son plan est parti (pas un
  trajet déjà en cours à l'aperçu). Un changement temps réel des trajets entre l'aperçu et l'accord
  (retard, autre bus, départ manqué, et le plan que le worker publie pour lui) ne le rend pas
  obsolète : les trajets ne font pas partie de l'accord (décisions de l'utilisateur du 19/12, issue
  #2). Le plan publié à l'accord porte alors les trajets de l'aperçu, même si le worker en a publié
  de plus récents entre-temps ; le recalcul temps réel demandé après le calcul de l'aperçu est
  redemandé après l'accord, et le worker remplace ces trajets à son passage suivant, en déplaçant au
  besoin des séances acceptées (comportement décidé le 19/12).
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
  l'étude et les tâches, le reste dû ; une heure ne se donne qu'avec une durée connue, sinon
  « durée non précisée »), tenue de la même heure quand sa durée change ; une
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
- **Calendrier de Home Assistant** (décision de l'utilisateur du 26/12, #77,
  `custom_components/tempo/calendar.py`) : « Planning » et « Entraînements » s'ajoutent, se
  modifient et se suppriment par le formulaire natif, traduit en opérations du catalogue
  (`create_event`, `update_event`, `cancel_event`), dont les règles et les refus s'appliquent.
  Un geste est un seul changement (une ligne de l'historique, §9), appliqué tout de suite, sans
  aperçu, puis le plan est recalculé. Un ajout
  est à heure fixe (événement personnel, ou entraînement) ; seuls les champs changés sont
  envoyés ; une occurrence d'une série se change ou se supprime seule, ou avec les suivantes. Supprimer une
  séance d'étude ou de tâche veut dire « pas à ce moment-là » : une condition évitée stricte de
  son activité couvre ce créneau et ses minutes sont placées ailleurs, le total ne change pas.
  Une séance fixée d'un travail (`part_of`) se déplace, s'allonge et se supprime seule.
  Refusés avec leur raison : une heure pour une séance que Tempo a placée d'un travail découpé,
  sa durée, la règle de répétition, le passage entre journée entière et heure,
  une séance de travail commencée, un élément clos, un lieu inconnu. « Trajets » ne se modifie
  pas. Le droit de modifier est celui de Home Assistant sur ces entités.
- **Page « Tempo » de Home Assistant** (décision de l'utilisateur du 26/12, #77,
  `custom_components/tempo/page.py`, `frontend/tempo-page.js`) : une page du menu latéral montre
  la semaine et ce qui n'a pas d'horaire, ajoute et modifie un rendez-vous, une étude, une tâche ou
  un entraînement, à une heure donnée ou au choix de Tempo, et montre et annule l'historique (§9).
  Mêmes opérations du catalogue, mêmes règles ; qui peut commander « Planning » peut s'en servir.
  - Un geste est calculé une fois, avec son plan (`POST /v1/changes`, `requests.submit`). Il est
    appliqué aussitôt avec ce plan, sauf si (`requests._asks`) : une séance ou une activité que le
    geste ne nomme pas bouge, apparaît ou disparaît (les trajets ne comptent pas) ; Tempo a choisi
    une heure ; le plan a un nouveau problème, ou ce que le geste change reste sans créneau.
    L'aperçu s'ouvre alors, à appliquer ou à corriger.
  - La page dit d'avance ce qui serait refusé (titre ou durée manquants, heure passée, échéance trop
    proche, élément qui ne se modifie pas, changement à annuler avant un autre). Un autre refus
    s'affiche dans le formulaire, qui reste rempli. Sans calcul d'itinéraire, la page le dit et
    n'enregistre rien.
  - Une occurrence d'une série s'y change seule. Une séance de travail y a trois gestes : « Pas à ce
    moment-là », modifier tout le travail, l'abandonner. Cours importés, compétitions et ce qui est
    fait ou manqué s'y lisent seulement.
  - Elle a son propre fil (`const.PAGE`) : elle ne touche jamais un aperçu de Lia ou de Claude ; un
    nouveau geste remplace son propre aperçu en attente, qui n'est pas listé avec les propositions.
- **Services connectés** : la conversation, cette page et ce formulaire sont les seules interfaces de
  modification de l'utilisateur ; un service autorisé par le jeton d'API (le coach, par coachbox) écrit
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
- **Serveur MCP de Lia** (`/mcp` avec le jeton de Lia, `api/lia.py`) :
  Lia, l'unique agent de conversation (hors de Tempo), reçoit la consigne du service
  (`SERVICE`), les outils `model_tools` dans un ordre stable (`decide_proposal` marqué `lia/first`) et
  trois outils du tour marqués `lia/protocol`, jamais donnés au modèle : `start_turn` (message,
  fil, clé d'idempotence de Home Assistant), `end_turn` (réponse du modèle) et
  `interrupt_turn`. Le tour est gardé par Lia dans `_meta` `lia/turn` (état `TurnState`, instant
  du tour, clé) et rendu à chaque appel avec `lia/calls` ; chaque appel passe par `turn_call`
  dans sa propre transaction, sous le verrou consultatif du fil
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
  l'adaptateur Gemini, `/v1/llm` et l'historique `conversation_turn` sont retirés
  (issue #32 ; migration 0039). Lia est générique (choix du 08/12 : « Lia ne doit rien avoir de Tempo ») : Tempo est un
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
- **Serveur MCP de Claude** (`/mcp`, `api/mcp.py`, SDK officiel `mcp`). `/mcp`
  est monté si `tempo_claude_token` ou `tempo_lia_token` est défini ; chaque jeton ouvre son
  serveur (`McpClients` : 401 sans jeton connu, 403 pour le jeton d'un autre client). Streamable HTTP sans état, réponses JSON : chaque appel d'outil est une
  transaction, exécutée par `run_operation` comme `POST /v1/operations/{name}` (mêmes noms,
  descriptions, schémas et résultats ; erreur métier = résultat `isError` avec le message),
  acteur `claude`. Les opérations de lecture (`mutates=False`) sont servies telles quelles ;
  aucune opération de modification ne l'est (décisions de l'utilisateur du 08/12). Claude
  prépare une demande par `propose_changes` (étapes `{name, arguments}`, dont le schéma donne chaque
  opération de modification avec ses arguments, ceux du catalogue (`_propose_schema`, #74), et, s'il est demandé, un
  recalcul ; Claude ne transmet pas d'activités à conserver, carte du 08/12), exécutée comme un tour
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
  Home Assistant ; la pile de production ne le monte plus : seuls les jetons dédiés y sont
  acceptés.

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
| `api/` | FastAPI : `/health` (public), `/v1/status`, `/v1/operations` (liste et exécution), `/v1/openapi.json` (schéma OpenAPI derrière le jeton : le schéma natif de FastAPI, chaque opération du catalogue avec son entrée, `assistant.document_operations`), `/v1/changes` (changements faits à la main, §2 et §4), `/v1/location` (GPS réel poussé par HA : télémétrie, jamais une opération accessible au LLM), `/v1/zones` (`api/zones.py`, issue #34 : les zones choisies dans HA, poussées comme la position, jamais une opération ; §7), `/v1/calendars` (`api/calendars.py`, issue #25 : les agendas cochés dans HA, poussés comme les zones, jamais une opération ; §6), `/calendar/<jeton>/<flux>.webcal` (redirection vers le flux en `webcal:`, pour s'abonner d'un geste depuis les options de HA), et trois flux iCalendar **en lecture seule** (`api/calendar_feed.py`, issues #28 et #38) : `/calendar/<jeton>/planning.ics` (« Planning Tempo » : ce que Tempo crée, activités et séances, compétitions comprises, sans les trajets ni les entraînements ; un cours importé n'est jamais republié, filtré par sa provenance `source` `ical`, jamais par son titre ; Tempo s'en sert toujours pour planifier), `/calendar/<jeton>/entrainements.ics` (« Entraînements Tempo » : les entraînements, leurs consignes pour seule description) et `/calendar/<jeton>/trajets.ics` (« Trajets Tempo » : un événement par trajet, du départ à l'arrivée, titré par ses seules lignes, p. ex. « E110 → 18 », décrit par `transport.itinerary.describe_travel` comme dans Home Assistant (étapes, arrêts, quais, « À savoir : »), lié par `RELATED-TO` à l'activité qu'il sert (`schedule_items` `activity_ref`, l'ancre du trajet)) ; chaque élément est dans un seul flux (`feed_of`) ; de J−14 à J+60 ; heures en UTC (justes après minuit et au changement d'heure) ; identifiants stables d'un recalcul à l'autre (activité, séance et trajet gardent leur ligne) ; un jour sans trajet donne un flux valide vide ; pour l'abonnement d'un agenda de téléphone ; l'ancien `/calendar/<jeton>.ics` est retiré ; `/v1/status` donne `calendar_paths` à Home Assistant, qui affiche les URL d'abonnement dans ses options (jamais comme entité) ; jeton dédié `calendar_token` distinct du jeton d'API, comparé en temps constant (`hmac.compare_digest`), mauvais jeton ou flux inconnu = 404 ; absent si non configuré. Aucune modification possible par ce flux. |
| `const.py` | **Toutes** les constantes de politique et valeurs par défaut configurables (`SETTING_DEFAULTS`), par domaine : planification et coefficients, étude, transport et présence, synchronisation, worker, assistant. Les constantes purement locales (limites d'un format de fichier, chemins d'API, expressions régulières, consignes) restent dans leur module. |
| `domain/ops.py` | Règles partagées : journal de travail d'une activité (reste = durée − travail), clôture d'une activité, suppression unique d'une activité (`delete_activity`), séries RRULE (matérialisation sur l'horizon, appelée par le worker ; une série remplacée à partir d'une occurrence garde les bornes de sa règle ; objectif récurrent `per`) et exceptions, conditions d'une source (coach, heure donnée), écriture unique d'un élément d'une source (`upsert_from_source` : créé ou mis à jour sur place, la dernière version reçue gardée, `activity.received` ; protégé, `protected`, une version différente de celle reçue avant devient une proposition ; jour et heure conseillés, `suggested`, et ordre en conditions du coach), partagée par l'API (services) et l'accord d'une proposition ; élément à confirmer signalé par `ask_to_confirm`. |
| `db/` | Modèles et migrations ; `store.py` : services de persistance partagés par tous les paquets (réglages, demande de recalcul, audit, notifications par une seule fonction, propositions avec leur révision, version active, annuaire des lieux, lieux prévus, présences aux cours, accès temporaires). |
| `timeutil.py` | Primitives de temps uniques : conversion UTC (refus des dates sans fuseau), bornes de jour locales sûres aux changements d'heure, `Interval`. |
| `planning/` | Chargement des entrées, moteur (`engine.py`, dont la détection unique des conflits `find_conflicts` et les ancres des trajets), publication du plan dans `plan_item` avec identifiants stables et journal des calculs `schedule_version` (`service.py`), décisions sur propositions (`proposals.py`), vues, profils de trajet (`profiles.py` : lieux utilisés par jour, contexte, versions, lecture, §7). |
| `scheduler/` | **Un seul** modèle CP-SAT pour l'étude et toutes les activités flexibles (`solver.py`, types `model.py`), validateur indépendant (`validate.py`) appliqué au plan final. |
| `transport/` | `itinerary.py` : **service d'itinéraire unique** (bornes, objectif, critères, une ou deux requêtes MOTIS sans pagination, alternatives, cache par exécution) utilisé par la recherche, les trajets du planning et le contrôle de départ, et par la lecture des profils de trajet (même acceptation, même classement) ; `location.py` : modèle de présence unique (position réelle, lieux de base avec changement après le dernier cours et contrôle du pavage, lieux prévus, base à un instant) ; client MOTIS, trajets obligatoires (`travel.py`), contrôle de départ, relais GTFS-RT, flux belges, mise à jour des données de routage. |
| `sync/` | Agendas importés de Home Assistant (`ics.py` : leurs événements en occurrences fixes ; `ics_repository.py` : rapprochement et enregistrement). Les e-mails du coach ne passent plus par Tempo (coachbox, §6). |
| `worker/` | Boucle de jobs avec état dans `job_run` : séries, profils de trajet, replanification, rappels, contrôle de départ (`trip_tracking`), rétention. Chaque purge enregistre son propre dernier succès dans la transaction de suppression. Une base injoignable au moment de demander si un job est dû n'est pas un échec de ce job (#75). |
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
  après l'an 9999) fait échouer l'opération sans rien écrire, avec l'erreur « valeur hors
  limites » (`catalog.run_operation`).
  `CALENDAR_FUTURE` (60 jours) est la fenêtre connue du calendrier (séries, flux
  exporté ; l'intégration lit les agendas aussi loin, §6), pas une borne de saisie ; la fenêtre d'une activité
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
- `POST /v1/changes` (Home Assistant seul) reçoit les opérations d'un geste fait à la main
  (`changes`), les exécute ensemble ou pas du tout, et rend le changement appliqué (`change_id`,
  `text`) ou l'aperçu à décider (`proposal_id`, `text`, `problems`, `days`) que
  `POST /v1/changes/{proposal_id}` applique. `at_once` (le calendrier) applique sans aperçu ; le
  worker recalcule ensuite. Refus : 422 avec sa raison.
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
  nouveaux problèmes (« Attention : … »), dont toute activité que la demande crée, modifie ou
  rétablit et qui reste, en tout ou en partie, sans créneau, avec ses minutes, même si elle l'était
  déjà (issue #87 ; `service.publish`, `written`) ; la confirmation le redit ; puis tout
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
- Les erreurs et les aperçus sont écrits pour l'utilisateur, en français (demande de
  l'utilisateur du 04/12 ; Lia lit les mêmes textes, sa consigne dit quoi demander) : sans nom
  d'outil ni de champ, sans consigne à Lia ; ce qui manque se dit « non précisé » (« durée non
  précisée », « heure de départ non précisée ») ; un identifiant mal formé ou inconnu répond
  « <nom> introuvable : <valeur> » ; chaque phrase commence par une majuscule
  (`requests._sentence`) ; une décision qui n'aboutit pas se dit seule, suivie de « Aucune
  modification. », sans « Impossible : » (gardé pour une décision refusée avant d'être prise : demande qui
  n'attend pas de décision, ou décision qui ne vient pas en premier). Restent techniques : les erreurs réservées aux
  services connectés (`source`, `external_id`, `suggested_day`, `after`), la validation des
  arguments (« arguments invalides : champ : message ») et les détails de `get_location`. Les
  raisons des alertes de départ écrites par Tempo sont en français ; la cause d'une panne ou
  d'un refus de MOTIS reste celle du client MOTIS.
- Une question sur une partie d'une demande ne retient pas le reste (décision de
  l'utilisateur du 24/12, issue #71) : avec `preview_now`, `clarify_request` prévisualise tout
  de suite les changements complets que le modèle liste, et pose la question à côté de
  l'aperçu (« Autre point, à préciser : … ») ; sans lui, ou si un brouillon attend déjà
  dans le fil (ses changements dépendent de sa réponse), tout attend la réponse, comme
  ci-dessous. La question elle-même n'est pas gardée par Tempo dans ce cas : l'assistant la
  repose s'il le faut.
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
  (`PlaceDirectory.resolve`, comme la synchronisation des agendas) : la base ne contient que des
  lieux. Inconnu, l'opération répond par une erreur écrite pour l'utilisateur (« lieu
  inconnu : « X ». Où est-ce ? … ») ; la consigne de Lia donne la suite : demander où c'est,
  chercher l'adresse (`find_address`) et faire confirmer le résultat, enregistrer le lieu
  (`upsert_place`) avec ce texte en alias, puis recommencer. Les bâtiments de l'UMONS sont
  déjà des lieux connus, leur code en alias (« NiDeVinci », « Wa »…), chargés par le schéma
  `0037` (§6) ; ils se modifient ou se suppriment en conversation comme tout lieu.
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
  (`suggested_time` la conseille). Supprimer un élément inconnu ou déjà supprimé réussit sans
  effet (`outcome` : `absent`). Un `after` qui nomme un élément que le service n'a pas encore
  envoyé est refusé (« after : élément inconnu de <source> ») : le service envoie dans l'ordre.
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
  ou d'un autre fil. Aucune question ouverte du planning n'est donnée au modèle avec le
  message (`requests.prompt` : la demande en attente du fil et les demandes à décider), ni
  ajoutée à sa réponse : les questions passent par la boîte de Lia (§10 ; décision du 21/12,
  #36, qui remplace celle du 19/12, #8), et seul le fil `lia-tempo-<id>` d'une question la
  reçoit, comme donnée (§9) ; `end_turn` accepte encore `said`, ignoré, tant que Lia l'envoie.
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
  Dans un tour gardé par son client (Lia), l'appel simulé de la décision publie ce plan aussi,
  sans calcul : une lecture du même tour le montre (issue #70).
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
| Lecture | `get_context`, `get_schedule`, `free_time` (temps libre sur une période : les trous du planning publié ; cours suivis, activités fixes, séances placées, flexibles comprises, et trajets occupés ; la nuit est libre ; un cours où l'utilisateur est absent et un événement d'une journée informatif ne bloquent rien ; décisions du 04/12 et du 07/12), `get_summary` (dont, issue #22, `departures` : le premier trajet encore à venir d'aujourd'hui et de demain, jours locaux, `status` `planned` / `none` (aucun trajet, calcul en ordre) / `unavailable` (aucun itinéraire, ou dernier recalcul en échec, ou jamais calculé : jamais lu comme « pas de trajet »), départ conseillé, étapes (lignes, arrêts, quais), `computed_at`, `information_at` ; `home` : le lieu d'où part le premier trajet, sinon la base du jour ; `class_changes` : changements de cours encore à venir relevés par la synchronisation sur 2 jours (`CLASS_CHANGES_PAST`, lus dans son audit), le dernier par cours, typés `moved`, `changed`, `disappeared` (à vérifier : la source ne dit pas pourquoi ; une panne ou un flux suspect ne retire rien) ou `restored`, avec l'identifiant stable `activity:<id>`, les heures d'avant le changement (`previous_start`, `previous_end`) et la salle telle que l'agenda l'écrit (`room`), issue #38), `list_activities` (séances, travail fait et restant de l'étude et des tâches ; sans date : à venir et tout le travail ouvert ; filtre `source`, identifiant `external_id` et début planifié `planned_start` de chaque élément, issue #42), `list_places`, `get_location`, `get_rules` (ses conditions : celles des activités encore à faire, et les autres sauf celles dont toutes les plages sont datées et passées), `list_proposals`, `list_notifications`, `list_reminders`, `explain_plan`, `get_sources_status`, `get_history` (les changements, du plus récent au plus ancien, par pages : §9). `get_schedule`, `free_time` et `explain_plan` ajoutent `replan_pending` tant qu'un changement (d'un service, ou du tour en cours) attend son recalcul : le plan lu ne le compte pas encore (issue #68) |
| Activités (une seule famille) | `create_event` (étude ou tâche : durée totale, échéance `deadline`, fractionnable et bornes des séances, objectif récurrent `per`, ou séance d'un travail à une heure donnée `part_of` ; événement fixe/flexible, journée entière occupée/informative, plusieurs jours, RRULE, distanciel ; entraînement, compétition), `update_event` (portée occurrence / suivantes / série ; heure `start` d'une activité flexible d'un seul bloc, travail compris : placée et tenue à cette heure par une condition stricte ; étude et tâches : estimation, échéance, découpage, `completed` ; `restore` restaure une activité annulée, et sur une activité qui ne l'est pas il n'y a rien à restaurer : le reste de la demande s'applique, #58), `cancel_event`, `delete_event` (élément d'un service : `source`, `external_id` ; `create_event` les accepte aussi), `report_activity` (séance commencée de l'étude ou d'une tâche, sinon l'activité ; fait avant l'heure prévue : accepté), `log_work` (séance entière ou partielle, minutes, correction négative) |
| Lieux et règles | `upsert_place` (dont alias ajoutés ou retirés), `delete_place`, `update_settings`, `set_condition` (crée, ou remplace par id : un remplacement réécrit toute la condition, un champ non redonné reprend sa valeur par défaut, la source est gardée), `delete_condition`, `set_planned_location`, `clear_planned_location`, `set_residence_alternation` (tours égaux), `set_base_locations` (rythmes quelconques), `set_residence_switch` (heure d'un seul jour de changement), `clear_residence_alternation`, `get_residence_schedule`, `find_address`, `set_place_access`, `clear_place_access` (point d'accès permanent ou daté), `set_exam`, `set_class_attendance` (une occurrence de cours : absent, sans trajet et temps libéré ; partielle, arrivée plus tard ou départ plus tôt aux heures dites, dans le cours ; entière, retour à la normale ; le cours lui-même ne change jamais) |
| Rappels et validation | `create_reminder`, `cancel_reminder`, `acknowledge_notification` (Home Assistant seulement, à la remise : pas un outil des assistants, décision du 19/12 ; la décision sur une proposition passe par l'outil de contrôle `decide_proposal` de la conversation, hors catalogue) |
| Planning et transport | `plan_now` (local / global, simulation `dry_run`), `search_journey` |
| Historique | `undo_change` (annule un changement de `get_history`, quel qu'en soit l'auteur : §9) |

## 5. Modèle métier

### D04 — Classes conceptuelles

Diagrammes des données persistantes : [D04](docs/model/data.md#d04--activities-plan-and-requests) (activités, plan, demandes) et [D17](docs/model/data.md#d17--places-and-presence) (lieux et présence).

Correspondance avec PostgreSQL (`db/models.py`, migrations Alembic jusqu'à `0050`) :
`activity` (la seule sorte de donnée planifiée : catégories `study`, `task`, `training`,
`race`, `personal`, `class` ; `scheduling` fixe/flexible ; une compétition est toujours fixe
par contrainte de base ; un cours est une activité fixe de catégorie `class`, écrite par la
seule synchronisation des agendas de cours, de source `ical`),
`work_log`, `recurrence_series`, `plan_item` (le plan publié : séances des activités
flexibles et trajets, §8), `schedule_version` (journal des calculs : issue, diagnostics et
différences de chaque calcul), `place`, `place_alias`, `base_location` (lieux de base, les
résidences), `planned_location` (lieux prévus), `travel_profile` (trajets d'une journée entre deux lieux, sur l'horaire statique),
`place_access` (points d'accès aux transports, permanents ou temporaires), `class_attendance` (présence déclarée à une
occurrence de cours), `phone_position`, `slot` (les conditions d'horaire et de trajet),
`proposal`, `notification`, `reminder`, `audit_entry`, `job_run`,
`sync_run` (une synchronisation d'un agenda importé, nommé par son entité), `replan_state` (ligne unique :
demande de recalcul, ses motifs et dernière tentative du worker), `app_setting` (réglages, heures
données pour des jours de changement de lieu de base `residence_switches`, valeurs générales des
séances `session_preferences`).

Règles du modèle :
- **Conditions** (`slot`, une ligne par condition ; un seul mécanisme depuis le
  03/12/2026) : une condition est voulue ou évitée, stricte (`weight` NULL) ou souple avec un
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
  qui l'écrit (`user`, `coach` : jour conseillé et ordre de la semaine, `time` : l'heure
  donnée par l'utilisateur) ; chaque
  écrivain ne remplace que ses conditions, une
  condition modifiée à la main garde sa source.
- **Conditions de trajet** (`slot.trips`, depuis le 03/12/2026 ; les préférences de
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
- Lumière du jour : un entraînement flexible actif dehors (`indoor` faux) est voulu, chaque
  jour local de sa fenêtre, du lever au coucher du soleil à son lieu (sinon le lieu de base de
  ce jour ; `astral`), poids `DAYLIGHT_WEIGHT` (30 000). Elle est lue à chaque calcul
  (`planning.service._daylight`), jamais enregistrée : elle suit la fenêtre, le lieu et les
  résidences tels qu'ils sont (#66). Un entraînement sans échéance la reçoit aussi. Pour s'en
  passer : `indoor`.
- Une seule sorte de donnée (décision de l'utilisateur du 03/12) :
  l'activité. Catégorie (`study`, `task`, `training`, `race`, `personal`, `class` : un cours,
  ni travail ni portée d'une condition, son heure fixe), mode
  (fixe/flexible) sont indépendants. Une activité fixe occupe
  `earliest_start_at..latest_end_at` ; une flexible se place dans cette fenêtre, dont la fin est
  son échéance (`latest_end_at` NULL : sans échéance, elle utilise le temps disponible), en
  séances : un seul bloc de toute sa durée, ou découpée en séances de `session_min` à
  `session_max` minutes (étude et tâches fractionnables : par défaut de 30 à 120,
  `MIN_SESSION_MINUTES` = 30 : décision de l'utilisateur du 24/12, issue #47 ; un reste plus
  court n'est pas planifié, l'activité le montre comme restant ; une séance la plus longue
  demandée plus courte que la plus courte en vigueur abaisse celle-ci aussi) pour sa durée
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
  heure, sans déplacer les périodes ni toucher à la période en cours ; la demande est refusée,
  quand l'heure est donnée comme lors d'un changement ultérieur de durée ou de découpage, si
  cette heure ne finit plus dans chaque période (un objectif par mois : le 28 au plus tard) ou
  si l'objectif devient découpé (issue #41) ; « celle-ci et les
  suivantes » depuis la période en cours d'un objectif change aussi cette période, son heure
  tenue exceptée ; décisions de l'utilisateur du 21/12, du 22/12 et du 23/12) et les comptes rendus.
- Séance fixée d'un travail (demande de l'utilisateur du 27/12, issue #90) : une étude ou une
  tâche peut avoir des séances à un jour et une heure précis. Chacune est une activité d'un seul
  bloc tenue à son heure (`ops.given_time`), avec son titre, son lieu, ses trajets et ses notes,
  rattachée à son travail par `part_of`. `create_event` (`part_of`, `start`, durée) l'ajoute,
  `update_event` la déplace, `cancel_event` la retire ; `create_event` avec `fixed_sessions`
  regroupe en un travail des études ou tâches déjà tenues à une heure, qui gardent identifiant,
  heure prévue, lieu et notes (leur travail déjà noté passe au nouveau). Au lieu de son travail,
  une séance en reprend les trajets, sauf choix contraire. Ouverte, ses minutes sont ôtées de ce
  que Tempo place librement (`ops.set_minutes`) ; faite, elles s'enregistrent sur le travail ; manquée, faite en
  partie, retirée, ou passée sans avoir eu de créneau, ce qui n'est pas fait redevient du
  travail à placer ; en partie faite d'avance, elle garde son heure et raccourcit. L'échéance, le découpage et la fin sont ceux du travail entier : une séance
  après l'échéance est refusée, comme une échéance avancée avant une séance ; un travail terminé (son total atteint compris) ou annulé clôt ses
  séances (rouvrir ou restaurer le travail ne les rend pas, annuler le changement si). Un service
  qui supprime son travail ne supprime jamais les séances ajoutées par l'utilisateur : il est gardé. Des séances fixées au-delà du travail restant sont acceptées et dites dans l'aperçu ;
  le total ne change que si l'utilisateur le demande. `list_activities` montre un seul travail,
  ses séances fixées dedans (`fixed_sessions`).
- Étude et tâches (catégories de travail, `const.WORK_CATEGORIES`) : le reste dû = durée −
  somme du `work_log` de l'activité (aucun cache, une seule fonction `domain.ops.logged` et
  `remaining`) ; l'atteindre la termine (`done`) et une
  correction la rouvre. Jamais fixes : `scheduling: fixed` est refusé à la création comme à la
  modification, pour une occurrence, « celle-ci et les suivantes » ou toute la série (une heure
  donnée les tient à cette heure ; décision de l'utilisateur du 23/12, issue #41).
  Fractionnable ou non selon sa nature et la demande, jamais selon son
  lieu ; sans indication, l'étude se fait en plusieurs séances et une tâche en un bloc
  (décision de l'utilisateur du 23/12, issue #58 ; jamais demandé) : une longueur de séance
  demandée la découpe, une heure donnée en fait un bloc tenu à cette heure, et des séances
  demandées pour un travail dit d'un seul bloc sont refusées ; son échéance (`deadline`)
  l'emporte sur la fin de sa fenêtre, à la modification comme à la création ; avec un lieu, chaque séance a ses trajets. Déclarée terminée (`update_event
  completed`) ou abandonnée (`cancel_event`) : toutes ses séances restantes sont annulées (`cancelled`), jamais signalées manquées ; l'historique est
  conservé. Déclarer plus de minutes que la séance n'en prévoyait est enregistré tel quel : la
  séance est faite et le travail compte en entier (#58, `ops.complete_block`). Une séance passée
  non déclarée devient `missed` et son temps est replanifié ; une
  échéance passée avec du travail restant est signalée (`deadline_misses`). Un objectif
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
- Trajets d'une activité, cours compris (décision de l'utilisateur du 03/12 : un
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
- Rien n'est supprimé en silence : un lieu encore utilisé (lieu de base, activités dont il est
  le lieu ou le lieu de départ,
  séries ayant encore une occurrence à venir, conditions de trajet qui en partent ou y
  arrivent, lieux prévus et accès temporaires en cours ou à venir) ne peut pas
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
  modification de toute la série ne touche pas une occurrence modifiée seule. Une série
  déplacée garde sa règle et l'identité de ses occurrences : son modèle porte le décalage
  (`shift_minutes`, en heure locale, de l'heure de la règle à l'heure donnée). « Cette
  occurrence et les suivantes » coupe la série (`ops.split_series`) : la suite a la même règle
  et reprend les mêmes lignes, exceptions comprises. L'occurrence choisie change aussi quand elle
  a été modifiée seule ; commencée, elle garde son heure et prend le reste ;
  terminée, elle ne change pas. Une occurrence que le décalage mettrait dans le passé garde son
  heure. Les lignes annulées restent pour l'historique.

### D05 — Cycle de vie d'une activité

Diagrammes d'états : [D05](docs/model/behaviour.md#d05--activity) (activité) et [D21](docs/model/behaviour.md#d21--session-of-an-activity) (séance).

Statuts stockés : `active` (non placée sans séance), `to_confirm` (durée du coach ou estimation
d'une tâche inconnue), `done`, `partial`, `missed`, `cancelled` ; une séance porte les mêmes
états (`planned` au lieu d'`active`), `cancelled` quand son activité est close. Une contrainte
CHECK de chaque table n'admet que ces valeurs (migration 0044). `active` ou `to_confirm` suit
ce que l'activité a, après chaque écriture (`catalog._settle`) : elle attend tant qu'il lui
manque sa durée ou, pour la compétition d'un service arrivée sans départ, son heure (elle
garde la fenêtre de son jour), et elle est planifiée dès qu'`update_event` les donne (le
départ : dans son jour). Une seule règle de cohérence vaut pour la création, la modification,
cette confirmation et le modèle d'une série (`catalog._coherent`) : la fenêtre finit après
son début et, pour un événement, contient sa durée (une heure donnée l'élargit). Le mode se
demande au seul événement personnel : une compétition et une journée entière sont fixes, un
entraînement est flexible. Un événement terminé garde son horaire (un horaire passé est
refusé) ; son titre, ses notes et le reste se corrigent encore. Ce qui a été fait se déclare
après coup (décision de l'utilisateur du 23/12) : un événement ajouté alors qu'il est déjà
fini, avec son heure, a eu lieu à cette heure (fixe, quel que soit son mode) et est gardé
`done` ; sans son heure, elle est demandée ; une série ou l'élément d'un service déjà passés
restent refusés (ce n'est pas la parole de l'utilisateur) ; un
entraînement ou un événement fait avant l'heure prévue se déclare fait ou fait en partie, et
la séance prévue pour lui est retirée (pas commencé, il ne peut pas être manqué). Une fenêtre
ou une échéance est celle d'une occurrence : demandée à toute
une série ou à « celle-ci et les suivantes », c'est dit et rien ne change. Un travail
réalisé n'est jamais déduit du passage de l'heure : une séance passée non déclarée de l'étude
ou d'une tâche devient `missed`, son temps est replanifié, et l'utilisateur peut encore la
déclarer faite.

## 6. Entrées par domaine

### D06 — Synchronisation des sources

Diagramme d'activité : [D06](docs/model/behaviour.md#d06--synchronisation-of-the-imported-calendars).

- **Agendas de Home Assistant** (issue #25, `api.calendars`) : seule entrée des cours et des
  autres engagements importés. L'utilisateur coche ses agendas une fois dans les options de
  l'intégration, en « Agendas de cours » (des cours) ou « Autres agendas (occupés) » (des
  engagements fixes, catégorie `personal`). L'intégration les lit dans HA (`async_get_events`
  de l'entité : uid et recurrence_id, que `calendar.get_events` ne rend pas) de la veille à
  67 jours, au plus toutes les 5 min (un agenda CalDAV interroge son serveur à chaque
  lecture), et les pousse par `PUT /v1/calendars` quand leur contenu change, au moins une fois
  par jour. Chaque agenda est rapproché sous son entité (`sync.ics_repository.sync_feed`,
  « Rapprochement d'un agenda » ci-dessous) ; les sept derniers jours lus (`ICS_MARGIN`)
  servent seulement à apparier un événement déplacé. Un événement journée entière est affiché,
  jamais du temps occupé (catégorie `personal`, `all_day`) ; sans UID ou de durée nulle, il est
  signalé, jamais gardé. Un agenda que HA n'a pas pu lire arrive « indisponible » et garde ses
  événements ; un agenda vide alors qu'il en avait est `suspect` ; un agenda décoché perd ses
  événements sur la période lue. La catégorie suit la liste de l'agenda. Le lieu d'un cours se
  lit par ses bâtiments, celui d'un autre engagement tel qu'il est écrit ; un événement
  journée entière n'a ni trajet ni question de lieu ; « Changements de cours » ne publie que
  des cours. L'agenda fait autorité sur chacun de ses événements : en conversation, on ne les
  modifie ni ne les annule, la lecture suivante déferait le changement
  (`catalog.IMPORTED_CHANGES`) ; seuls leurs trajets changent, et un autre engagement se
  déclare fait ou manqué comme toute activité. Tempo ne lit lui-même aucun agenda : sans agenda
  coché, rien n'est importé. Une poussée ne touche que les événements des agendas de HA
  (`HA_FEED`) : un événement importé sous un autre nom de flux reste tel quel.
- **Rapprochement d'un agenda** (`sync/ics.py`, `sync/ics_repository.py`) : chaque occurrence
  est une activité fixe de source `ical`, de la catégorie de son agenda (`class` pour un agenda
  de cours ; même identifiant d'une synchronisation à l'autre) ; identité `source_ref` = flux
  (l'entité de l'agenda), UID, identifiant de récurrence donné par HA (`occurrence_ref` ;
  plusieurs événements de même identité sont tous gardés, chacun connu par son début) ; titre =
  celui de l'événement (300 caractères au plus), durée comptée en minutes entières, arrondie
  au-dessus (ses heures exactes restent dans sa fenêtre), lieu = celui de l'événement, traduit
  par les alias avant l'écriture (`place_id`, seul lu par le planificateur et le routage ; le
  texte écrit par l'agenda est gardé à côté, `ActivityRow.room` dans `received`, uniquement pour
  annoncer et publier un changement de salle : issue #38) ; chaque salle d'un cours n'y compte
  que par son bâtiment, la partie avant son premier point (« NiDeVinci.Vaughan,
  NiDeVinci.Russel » → « NiDeVinci », `ics_repository.buildings`), les alias des cours étant
  des codes de bâtiment. Les 26 bâtiments de l'UMONS sont des lieux dès le schéma `0037` (données dans la
  migration, rien dans le code : un lieu par bâtiment, ses codes en alias, sans doublon avec un
  lieu qui nommait déjà le bâtiment ; les alias de salle, avec un point, supprimés ; données
  relevées : §12) : un cours dans l'un d'eux trouve son lieu sans question ; « Cha.BioPark.* »
  est « Cha », le campus de Charleroi (le Biopark de Gosselies, à ~6,5 km, n'a pas de code
  propre). Un lieu écrit qu'aucun alias ne traduit laisse le cours sans lieu (temps bloqué, pas
  de trajet) et la synchronisation demande où il a lieu, une fois par texte (le premier cours
  qui le porte, échéance à son début, clé `location:<flux>:<empreinte>`) ; dès que l'utilisateur
  a enregistré le lieu avec cet alias, la synchronisation suivante (la poussée suivante de
  l'agenda par Home Assistant : quand son contenu change, au plus tard le jour suivant) place
  les cours et résout la question ; un alias changé met aussi à jour les cours à la
  synchronisation suivante. L'avis « … modifié » porte sur tout changement d'un événement des
  7 jours à venir (`NEAR_TERM_CHANGE`), cours ou engagement d'un autre agenda : ajouté ou
  supprimé, sinon tout ce qui diffère, ancienne valeur → nouvelle : titre, heures, lieu, salle
  (issue #38, décision de l'utilisateur du 20/12 confirmée le 22/12 : tout changement est
  annoncé, sans règle particulière ; `ics_repository._told`). Une synchronisation ne demande un
  recalcul que pour un changement que le calcul lit (`ics_repository._planned` : jamais un
  événement sur la journée entière, informatif, ni une salle seule ; un titre compte, il dit si
  le retard est toléré ; issue #60), annoncé, ou si l'ancienne ou la nouvelle heure d'un cours
  changé commence avant la limite de ce que le calcul lit (`planning.service.read_until` : la
  fin du jour de l'horizon, ou de la dernière échéance d'une activité flexible que le calcul
  lit, si elle est plus loin ; un cours déjà passé compte, il fixe le changement de résidence de
  son jour) ; un cours qui entre dans la fenêtre glissante, ou change bien plus tard, attend le
  recalcul périodique suivant (plan de plus de 6 h, `STALE_PLAN_AFTER` ; issue #9). Un événement disparu de son agenda ⇒ `cancelled` (historique
  gardé), réapparition ⇒ `active` ; une seule règle contre les suppressions massives : un agenda
  lu vide alors que des événements sont actifs ⇒ sync `suspect`, suppressions retenues (les
  vraies annulations, même nombreuses, s'appliquent) ; UID invalides jamais supprimés ; verrou
  consultatif par agenda ; heures inexistantes (passage à l'heure d'été) normalisées, ambiguës
  résolues sur la première occurrence, avec avertissement ; une série déplacée est appariée par
  UID et mise à jour en place. Une panne (agenda indisponible) ou une lecture vide n'est jamais
  une suppression générale.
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
  supprimé (gardé, signalé). Une récupération est une séance comme un entraînement, sans
  traitement particulier (ni jour de repos, ni durée minimale de récupération) : seul l'ordre
  des séances du coach reste une contrainte (demande de l'utilisateur du 01/12). Les séances
  importées par Tempo lui-même, avant que coachbox lise les e-mails (04/12/2026 ; sources
  `coach_plan`, `email`, `email_llm`), restent telles quelles : historique, le coach ne les met
  plus à jour. coachbox ne lit pas les e-mails envoyés avant la bascule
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
- **Disponibilités** : ce sont des conditions (§5, un seul mécanisme depuis le 03/12/2026,
  lues par `planning.service.load_rules`) : il n'y a plus de fenêtres hebdomadaires d'étude, de
  fenêtres de catégorie ni d'exceptions datées à part. Un temps bloqué est une condition évitée
  stricte, un temps supplémentaire ou préféré une condition voulue, pour tout ce qui est
  flexible, une catégorie ou une activité, permanente ou datée (l'utilisateur étudie là où il
  est : horaires seulement). Les engagements fixes restent prioritaires.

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
- position réelle seulement si fraîche et précise (`assess_position` : datée de moins de
  10 min avant ou après maintenant, `MAX_POSITION_AGE`, et précise à 200 m,
  `MAX_POSITION_ACCURACY_M` ; seul le tracker configuré est lu ; aussi pour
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
  l'engagement ou lieu de départ propre à l'activité, `first_origin`). Atteint pendant un
  événement en cours, un autre lieu connu termine cet événement pour le planning, qui repart
  de ce lieu ; cela vaut aussi pour une séance flexible située, et deux lieux à moins de
  `ACCESS_SNAP_RADIUS_M` comptent pour un (décisions de l'utilisateur du 19/12, issue #21,
  `engine._phone_left`). Ailleurs, la position
  ne modifie pas la présence prévue ;
- présence prévue : une chaîne chronologique relie les engagements situés ; un lieu prévu
  qui commence entre deux engagements crée une étape avec une heure d'arrivée. Règle du retour
  (décision de l'utilisateur du 07/12, qui remplace la règle du 29/11 « entre deux journées, le
  dernier lieu reste l'origine ; aucun retour n'est inventé », « jamais de retour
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
  est refusé (issue #21). L'utilisateur a gardé cette restriction le 21/12 (jamais de plan
  invalide) : une activité du soir peut rester sans créneau alors que la chaîne aurait trouvé
  un plan valide, et c'est signalé. Le validateur vérifie seulement la continuité des
  trajets. Après un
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
- aller, retour et départ d'une activité (§5), valables pour les cours : par défaut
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
  entre deux cours, matin : retirés le 03/12/2026, avec le réglage `training_preferences`).
  Une séance extérieure (`indoor` faux) suit la lumière du jour (§5), lue à chaque calcul :
  préférence forte, jamais interdiction (§8). Le jour conseillé et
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
les autres ni renvoyer les coordonnées ; un alias est un texte libre, sans forme imposée
(décision de l'utilisateur du 04/12 : pour une salle de cours, la consigne de Lia demande le
code de bâtiment, et rien de propre à une université n'est dans le code) ; un nouveau lieu aux mêmes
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
- MOTIS route en mode `REALTIME` et fournit les heures et quais actualisés. Un itinéraire
  qui contient un tronçon annulé est écarté de la réponse, les autres restent
  (`motis._page`). Les alertes associées par MOTIS sont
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
  - Le client attend chaque réponse de MOTIS 30 s (`motis.TIMEOUT_SECONDS`) ; au-delà, la
    recherche est une panne de routage, jamais une réponse tronquée.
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

**Retard toléré** (`activity.late_allowed`, « retard toléré » ; décision de l'utilisateur du
03/12) :
oui par défaut, non par défaut pour une compétition ; donné ou changé par `create_event` et
`update_event` (une occurrence, ou les modèles de séries), montré par `list_activities` et
`get_schedule`. Pour un cours iCal, il se déduit de l'examen (§6) ; une présence partielle
explicite (« j'arrive à 10 h ») remplace les heures et ne tolère pas de retard en plus. Règle
obligatoire : aucun retard sur un engagement dont le retard n'est pas toléré.

Tolérance (`class_tolerance_minutes`, 10 min par défaut, sans borne haute, réglée en conversation) :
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
lus par le planificateur, `planning/planner.py`) :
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
porte `reason` (qui l'a lancé : `requested`, `stale`, `assistant`… ; `nightly` dans les calculs d'avant la
0.39.1), `causes` (les
motifs de la demande lue, absents sans demande), `solver_status`, `objective`, `bound` (meilleure
borne prouvée), `prepared_seconds` (du début du calcul au solveur, trajets compris) et
`solver_seconds`, réponse du solveur absente comprise (issue #9). Un calcul sans plan dit sa cause
réelle (issue `no_answer`, l'avis de rejet et l'erreur d'un aperçu la reprennent) : le temps imparti
écoulé (`UNKNOWN`), sans conclusion, ou, pour tout autre statut, une erreur de Tempo, puisque
tout élément du modèle est facultatif (issue #60). L'unité est le calcul : un plan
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
  même de l'engagement n'a pas de trajet. Un plan n'est jamais refusé pour ces cas. Un trajet
  impossible de la chaîne fixe (vers un cours, ou son retour) est signalé tel quel et
  n'interdit aucune séance placée autour de lui : il est impossible avec ou sans elle
  (`planner._Network._impossible`, issue #63) ;
- longueur des séances : une activité d'un bloc toute sa durée ; découpée, entre les bornes de
  son activité (par défaut de 30 à 120 min pour l'étude et les tâches : plus de quart d'heure
  glissé entre deux engagements quand une échéance presse ; issue #47), sur la grille
  (`session_preferences.granularity_minutes`, 15 min) ; jamais plus de travail que le reste
  arrondi à la grille (`Preferences.to_plan`, appliqué aussi par le validateur) : quand une
  séance minimale est demandée pour l'activité, un reste plus court qu'elle n'est pas placé et
  ne donne aucune alerte (ni travail non planifié, ni échéance non couverte, ni alerte de
  rythme ; décision de l'utilisateur du 03/12 : « ne la place pas »). La règle 10 du §2 et
  l'étape 5 du §13 (« tout manque dit ») la remettent en cause : à trancher (§12).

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
seul modèle). Ce poids ne décide qu'à échéances égales : l'ordre des échéances le précède.

**Ordre des buts** (`solver.solve`, décisions de l'utilisateur du 23/12 et du 27/12). Un seul
modèle, des buts atteints l'un après l'autre dans le même temps imparti, chacun depuis la
solution du précédent :
1. le placement, les préférences et la stabilité (tableau ci-dessous), depuis le plan publié ;
2. seulement s'il manque du travail : ce qui manque va aux échéances les plus lointaines, puis
   au travail sans échéance (`solver._nearest_first`), et le but 1 est repris sans revenir
   dessus. L'ordre est strict : une minute d'une échéance passe avant tout le travail des
   suivantes. Si aucune échéance n'est mieux servie, le plan du but 1 reste. L'échéance est la fin
   de l'activité, quelle que soit la catégorie : la fin de fenêtre d'un entraînement ou d'une
   sortie compte comme celle d'une étude ;
3. les minutes de trajet, puis la pente douce (`_Builder.comfort`). Une heure de plus dans une
   journée coûte plus que la précédente et chaque minute attend ses jours : une heure de plus
   un même jour pèse autant que deux jours d'attente. La charge d'un jour compte tout ce qui y
   est fixe ou placé, périodes incertaines comprises.

Un plan publié est gardé : le but 3 ne déplace rien que la stabilité retient. Choix techniques,
sans décision de l'utilisateur :
- l'heure dans la journée compte aussi au but 3, pour 1/24 de jour ;
- au même rang, rien de nouveau ne commence, ni ne demande de partir, pendant la validité d'un
  aperçu (`PLAN_PROPOSAL_VALIDITY`) quand autre chose est possible : il serait périmé avant
  l'accord (`_Builder._hurried`) ;
- un but ne laisse la place au suivant qu'une fois prouvé le meilleur : l'ordre des buts prime.
  Exceptions : s'il manque du travail, il s'arrête à 80 % du temps restant (`GOAL_SHARE`), pour
  les échéances, sauf s'il n'a encore aucune solution ; les échéances et le but 3 s'arrêtent
  aussi après 5 s sans mieux (`GOAL_PATIENCE_SECONDS`). Sur un plan très chargé, le but 3 peut
  donc ne pas avoir de temps ;
- la recherche par échéance part d'un placement serré, sans les pauses, que le but 1 remet
  ensuite où il peut.

L'audit porte l'objectif du but 1 dans le plan obtenu et sa meilleure borne ; le statut n'est
optimal que si les échéances le sont aussi.

**Coefficients** (`const.py`, équilibre vérifié par `tests/test_scheduler.py`) :

| Coût | Valeur | Rôle |
|---|---|---|
| Condition voulue souple non tenue | poids (15 000 par défaut) + 10 par minute d'écart à la plage la plus proche, entre jours aussi | `PREFERRED_WEIGHT`, `CONDITION_PER_MINUTE` |
| Lumière du jour, entraînement dehors | 30 000 + 10 par minute d'écart (condition voulue du jour) | `DAYLIGHT_WEIGHT` ; plus forte que l'heure souhaitée |
| Condition évitée souple touchée | poids + 10 par minute de chevauchement | « plutôt pas » |
| Stabilité | poids 4 000 / (jours d'avance + 1), décalage poids / 240 par minute (au moins 1) ; deux formules, ci-dessous | `STABILITY_COST` : demain 2 000, dans une semaine ~500 |
| Au-delà de la part quotidienne régulière | 1 par minute | répartition jusqu'à l'échéance ; plus faible que la longueur des séances : une séance de la durée préférée n'est pas coupée en plus courtes pour égaliser les jours, tant qu'elle fait moins de 200 min (issue #47) |
| Même activité rapprochée / pause manquée / séance plus courte que le maximum | 400 / 150 / 100 | par séance d'une activité découpée (`SAME_ACTIVITY_COST`) |
| Séance plus courte que la moitié du maximum | 200 de plus | `BRIEF_SESSION_COST` : plus qu'une séance courte, donc un reste court est partagé plutôt que laissé seul |

Le coût d'un déplacement a deux formules, un écart constaté et non choisi (issue #40) :

- séance à début énuméré (`solver._slot_cost`) : déplacée, elle paie le poids **et** le décalage,
  même d'un jour à l'autre ;
- séance d'une famille (`solver._add_stability`) : déplacée dans son jour local, elle paie le
  moins cher **des deux** : le décalage (atteint le poids vers 4 h) ou le poids ; mise un autre
  jour, d'une autre durée ou retirée, le poids **seul**.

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
linéaires (`_Builder.hinters`) : le départ est une solution complète. Il reprend le plan
publié : les séances qui se suivent sans pause (la pause est une préférence) et plusieurs
activités avec trajets entre deux mêmes engagements fixes, chaînées dans l'ordre de leurs
débuts (retour à la base entre deux jours). Un plan recalculé sans changement est ainsi
retrouvé même quand le temps de calcul manque (issue #65 ; mesuré à 90 h de charge : 0, 0 et 2
séances déplacées sans changement, 15 et 7 après l'ajout d'un événement fixe, contre 21 à 34
dans tous les cas avant).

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
120 min, la plus longue préférée, 30 min au moins par défaut, pour l'étude et les tâches
fractionnables).

**Horizon** : plan détaillé glissant de 14 jours par défaut (réglage `horizon_days`). Un bloc
unique y tient en entier ou attend, sans échéance annoncée manquée quand sa fenêtre va plus loin :
rien n'est lu après l'horizon. Seule exception, une heure donnée par l'utilisateur après l'horizon
a sa séance à cette heure, pour le travail restant, sans contrôle des engagements ni des trajets
avant que l'horizon ne l'atteigne ; plus tard que l'échéance, c'est signalé (issue #60). Une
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

**Opérations automatiques** : synchronisation des agendas (à chaque poussée de Home Assistant), réoptimisation (le jour même
compris : tout ce qui n'est ni fixe, ni commencé est replacé librement, une heure donnée
tenue par sa condition),
nouvel essai après une panne MOTIS, rappels, contrôle de départ.

**Opérations soumises à accord** (`proposal`) : changement du coach sur une séance protégée,
planifier au-delà d'une échéance (nouvelle échéance
simulée par `update_event` (`deadline`) puis `plan_now` `dry_run`, appliquée sur accord). Une activité tenue à une heure donnée ne bouge qu'une fois sa
condition retirée ou remplacée par l'utilisateur.

**Diagnostics** : le moteur émet des points typés (`Issue` : code, sujet, texte) ; le résumé
garde leur texte, écrit en français, à l'heure locale (« Correspondance impossible : A → B, le
08/12 à 09:50 ») ; leur sujet, qui fait l'identité de la notification, reste le libellé du
trajet en UTC. Quand aucun trajet n'est cherché parce que l'utilisateur est retenu ailleurs
après maintenant, le point dit « Pas libre avant le JJ/MM à HH:MM : A → B, le JJ/MM à
HH:MM », même code et même sujet (`impossible_connection`) ; libre dès maintenant mais trop
tard, « Correspondance impossible » (décision de l'utilisateur du 19/12, issue #21). Une
notification de point à vérifier a pour clé son code et son sujet (le
titre de l'activité, la liaison, la tâche), une alerte de charge (`pace:`) sa tâche et son
échéance, jamais la formulation : un même point garde sa notification quand ses chiffres
changent, et un point qui n'est plus soulevé est résolu (un seul cycle de vie pour les
points, questions et alertes de charge).

**Situations et statuts** (`summary.status`) : `complete` (tout est placé, tous les trajets
trouvés par MOTIS, aucune question en attente) ; `partial` (travail ou activité non placé,
trajet impossible, question ouverte : détail dans le résumé) ; `no_solution` (solveur sans
plan : temps écoulé, inconclusif, ou erreur du modèle ; l'ancien plan reste) ; `invalid` (violation : rien n'est
publié). Échéance impossible : la partie réalisable est planifiée, `deadline_misses` et
`deadline_capacity` (minutes nécessaires et libres) l'expliquent ; Lia propose une nouvelle
échéance et la simule (`update_event` puis `plan_now` `dry_run`). Une échéance déjà passée
avec du travail restant (étude ou tâche, hors occurrence d'un objectif récurrent dont la
période est finie) est signalée (`deadline_misses`).

**Pannes et informations manquantes** : lieu iCal inconnu ⇒ question de la synchronisation
(§6) ; le cours, sans lieu, bloque son seul temps, sans trajet ni période incertaine autour de
lui (seule une origine inconnue en crée une, `engine._origin_unknown`), reste du plan publié ;
panne MOTIS (sonde au début du calcul, ou première recherche sans réponse : connexion, délai,
HTTP 5xx) ⇒ aucun nouveau plan : rien du calcul interrompu n'est gardé (séances manquées
comprises, retrouvées au calcul suivant), le plan publié reste inchangé (aucune version
enregistrée, demande de recalcul non acquittée) ; une coupure courte (redémarrage de MOTIS)
reste silencieuse : seule une panne encore là au moins `REPLAN_RETRY_AFTER` après l'essai
précédent, lui aussi en échec (`job_run`, `replan_state.attempt_at` ; un essai plus tôt, sur une
nouvelle demande, ne compte pas), est notifiée (`routing_outage`, « Trajets indisponibles : Tempo ne peut pas calculer
les trajets pour le moment. Ton planning actuel est gardé et sera mis à jour dès que
possible. », une par jour, résolue au prochain plan publié ; demande de l'utilisateur du
11/12 ; un plan publié ferme de même « Planification impossible à valider », « Tempo n'est
pas encore configuré » et « Séances à confirmer » d'un élément qui n'attend plus sa durée,
issue #59) et le worker réessaie après
`REPLAN_RETRY_AFTER` (15 min) ; en conversation, `plan_now` répond que le routage est
indisponible et que l'ancien planning est gardé ; solveur sans réponse ou violation ⇒ l'ancien
plan reste actif. Une panne technique ne détruit jamais le dernier plan valide.

**Planificateur à trajets intégrés** (`planning/planner.py`, `plan` ; seul planificateur depuis la refonte vers
l'architecture E, §13) :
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
- Tolérance (depuis le 03/12/2026) : hors du modèle, qui vise toujours le début moins la marge. À la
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
- Budget : `solver_seconds` compte depuis la construction du modèle ; la recherche des trajets,
  lente tant que le worker n'a pas leurs profils, ne lui prend rien (sinon les premiers calculs après un
  nouveau lieu s'arrêtent tous sans réponse, issue #60) ; il est partagé entre les buts (« Ordre
  des buts »).
- Trajets publiés : ceux que le modèle a réservés (`PlanResult.passages`, chaque `Passage`
  porte ses `TravelBlock`), jamais recalculés ; `route_outings` ne fait que les ancrer et en
  tirer problèmes et questions. Le validateur indépendant décide en dernier : un plan qu'il
  refuse est `invalid`, rien n'est publié et le plan publié reste (notification
  `plan_rejected`, mécanisme commun à toute violation ; plus de seconde résolution ni de
  retrait des activités en faute depuis le 03/12/2026).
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
depuis la construction du modèle, tous les buts compris (démarrage glouton, « Ordre des buts »).
Ces valeurs initiales seront ajustées sur mesure. CP-SAT tourne avec 8 fils (`solver.solve`,
`workers=8`), quel que soit le nombre de cœurs de l'hôte ; à 8 fils, la recherche n'est pas
déterministe (§12, issue #40).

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
Une séance non placée faute de trajet compatible n'est pas distinguée d'un manque de créneau :
elle est non placée (décision de l'utilisateur du 01/12, ancien motif `travel_clash` non
rétabli).
La capacité optimiste ignore les activités flexibles. Elle donne un manque minimal chiffré
dans l'horizon courant. Les noyaux CP-SAT nécessiteraient de rendre obligatoires des contraintes
que le modèle optimise aujourd'hui avec le reliquat. Le diagnostic garde la distinction entre
capacité prouvée et résultat partiel, avec un seul modèle. [Assumptions CP-SAT](https://github.com/google/or-tools/blob/v9.15/ortools/sat/docs/troubleshooting.md).
Lia propose ensuite une nouvelle échéance à l'utilisateur et la simule (`update_event` puis
`plan_now` `dry_run` : aperçu, rien de publié) ; élargir une disponibilité se simule de même
(les heures à ouvrir sont un choix de l'utilisateur). Rien n'est appliqué sans accord.

## 9. Validation, propositions et concurrence

### Historique et annulation

Décision de l'utilisateur du 26/12/2026 (issue #80) : l'historique se lit et s'annule, à la main
comme avec Lia, y compris pour un changement fait à la main.

- **Une ligne par décision** (`planning/history.py`) : les entrées d'audit d'un même changement
  partagent `audit_entry.change_id` ; une demande confirmée est une ligne, quel que soit le nombre
  de ses étapes. Sa phrase (`words`) est celle de son aperçu. Un élément renvoyé tel quel par un
  service, ou qui n'a donné qu'une proposition, n'a pas de ligne.
- **Ce qui est gardé** : l'état avant et après de chaque ligne écrite (`change_row`), par le
  déclencheur PostgreSQL `record_change` (migration `0049`), actif seulement pendant une opération
  annulable (`Operation.undoable`). Il voit aussi les requêtes SQL et les suppressions en cascade.
- **Annuler** remet ces lignes comme avant, puis le recalcul habituel a lieu : une séance
  déplaçable peut recevoir une autre heure. Une création est supprimée, une série avec toutes ses
  occurrences ; les occurrences ajoutées depuis par le worker suivent la série remise. Seules les
  colonnes que le changement a touchées sont remises.
- **Ordre inverse** : refusé si un changement plus récent, non annulé, a écrit le même élément, qui
  est nommé : la même activité avec ses conditions, sa présence, ses séances et son travail (un
  rappel, ou l'ordre après une activité, ne retient que ce qui l'ajoute ou la supprime) ; une occurrence d'une série est un élément à part, un changement de la série touche
  toutes ses occurrences ; deux lieux prévus dont les périodes se recouvrent.
  Ce que Tempo écrit seul (recalcul, retour d'un agenda) ne compte pas.
- **Annulables** : activités et séries, travail et comptes rendus, conditions, présence aux cours,
  statut d'examen, lieux prévus, rappels, changement du coach accepté. **Visibles seulement** :
  lieux et accès, résidences, réglages, synchronisations d'agenda, recalcul demandé, et ce qui
  précède la migration `0049`. Une demande mêlée annule ce qui peut l'être et dit ce qui reste.
- Une annulation n'ajoute pas de ligne et ne se rétablit pas ; la ligne annulée le dit, avec son
  auteur. En conversation, elle passe par l'aperçu comme tout changement.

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
  19/12). Un changement iCal qui ne demande pas de recalcul (au-delà de ce que le calcul lit,
  §6) ne rend donc pas un aperçu obsolète (effet accepté par l'utilisateur le 19/12, issue
  #9). L'empreinte d'un aperçu est lue au début des changements du tour, après ses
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
  une compétition) ; rien ne bouge, l'utilisateur arbitre. La notification d'un conflit se
  ferme d'elle-même quand le calcul publié ne le relève plus (cours déplacé, heure libérée),
  comme les questions et les points du plan (`store.resolve_absent`). Une activité déjà
  commencée n'est jamais déplacée. Une heure donnée n'est pas un engagement : un engagement
  fixe qui la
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
  possible (décision de l'utilisateur du 21/12, qui vaut accord pour l'élément protégé). Cet
  accord lève la protection de l'élément : il n'est plus « modifié par l'utilisateur », son
  heure donnée est retirée, un élément annulé revient, et la version du service est écrite comme
  toute autre (`proposals._apply_coach_change`, décision du 22/12, issue #43) ; un élément fait,
  fait en partie ou manqué garde son issue, rien n'est écrit. Un choix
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
  pas de doublon après redémarrage ; un rappel manqué pendant une panne part au redémarrage,
  quel que soit le retard, marqué « en retard, prévu le … » au-delà de 5 min ; chaque échéance
  manquée d'un rappel récurrent, et chaque séance prévue d'une activité, aussi (issue #59 :
  rien n'est abandonné en silence). Est manquée l'échéance d'une activité qui n'avait pas
  commencé au dernier passage réussi du worker ni à la création du rappel. Un rappel
  avant une activité close, passée ou déjà commencée est refusé, comme une heure passée.
- Seuils de présence et de notification, regroupés dans `const.py` : une position du
  téléphone est fiable si elle a moins de 10 min et une précision de 200 m au plus, seuls
  contrôles de sa fiabilité ; la même fraîcheur de 10 min fait d'un instant proche le
  « maintenant » répondu avec la position réelle (localisation, départ immédiat) ; à 150 m de
  la destination, l'utilisateur est déjà arrivé (état `already_there` du contrôle de départ) ;
  à 300 m d'un lieu, son point d'accès au transport sert ; le prochain départ est contrôlé en
  direct à partir de 2 h avant ; le contrôle
  d'un trajet plus long commence plus tôt et ne demande alors un recalcul qu'une fois la
  position utilisable par le planificateur (`DEPARTURE_LOOKAHEAD` avant l'engagement,
  `trip_tracking._uses_position`) ; un départ
  conseillé à moins de 5 min est annoncé « partez maintenant » ; un retard en temps réel est
  signalé à partir de 2 min ; un
  changement iCal est notifié pour un cours des 7 prochains jours ; un rappel est dit
  « en retard » au-delà de 5 min.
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
  22/12). L'avis « Trajet compromis » se ferme quand MOTIS a de nouveau le trajet en service,
  et les avis d'un itinéraire qui n'est plus publié se ferment à la publication ; la mémoire
  de l'itinéraire compromis reste (il n'est pas dit ni republié une seconde fois). Un trajet
  publié sans itinéraire (aucun ne roulait au calcul) pour lequel le contrôle de départ en
  trouve un demande un nouveau plan, une fois par état du trajet (essai du 24/12 avec le
  temps réel simulé du banc, `deploy/field-bench`). Le trajet suivi est celui que choisit le contrôle de départ (le premier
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
  encore, même en retard, issue #5 ; seulement une fois l'heure de départ prévue passée :
  avant elle, ou sans trajet prévu, « tu n'es pas parti » serait faux, une course annulée ou
  en retard mettant le trajet en retard alors qu'il est encore temps de partir, essai du
  24/12) : « Tu n'es pas parti.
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
  ni confiée à Lia ni reposée. La question se ferme dès que le téléphone est vu loin du départ
  (« tu n'es pas parti » ne tient plus), et la notification d'un trajet se ferme, avec sa
  question, dès que ce trajet n'est plus suivi : arrivé, terminé ou sorti du plan
  (`store.close_trips`, issues #59 et #61). Sans Lia, ou si `lia.buttons` échoue, la notification du trajet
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
  paire pour le tour, les autres continuent ; le job est alors en erreur
  (`RoutingUnavailableError`, sans nom de lieu) et le tour suivant attend
  `REPLAN_RETRY_AFTER`, compté depuis l'heure du tour, comme une replanification automatique.
  Une requête refusée (HTTP 4xx, réponse mal formée) n'est jamais enregistrée dans le profil
  (§8) : un refus passager rendrait la paire impossible jusqu'au prochain horaire ; le calcul
  la cherche directement.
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

- Réseaux : `backend` et `routing` internes ; `egress` pour ce qui sort ou se joint entre
  services : l'API, le relais, la mise à jour des données, coachbox (IMAP, Claude), Lia et la
  porte MCP de la maison, qui y joignent l'API (`http://api:8000`) ; le worker ne joint que
  la base et MOTIS, rien au-dehors. `api` publie un seul port sur le
  nœud (`TEMPO_API_PORT`, défaut 18000, mode `host`) : Home Assistant, en réseau `host`,
  l'appelle à `http://<IP du serveur>:18000` ; ce port n'est pas ouvert sur Internet. Un tunnel
  Cloudflare facultatif publie uniquement `/calendar/` vers ce port ; toutes ses requêtes ont
  la même adresse cliente. PostgreSQL et le relais ne sont jamais publiés.
- Sécurité : un jeton aléatoire par client de l'API (§2, « Services connectés ») et un jeton
  distinct pour les flux `/calendar/<jeton>/…`
  (mauvais jeton : 404 ; deux jetons identiques sont refusés au démarrage), tous générés
  par `secrets.token_urlsafe` (`portainer/assistant/make_swarm_secrets.py` de mtx26/infrastructure,
  `deploy/make_dev_secrets.py` en développement)
  et comparés à temps constant (`hmac.compare_digest`) ; la protection contre les essais repose
  sur le réseau : port de l'API non exposé à Internet, tunnel Cloudflare limité à `/calendar/` ;
  `/health` seul public sans jeton,
  OpenAPI désactivé côté HTTP ; secrets Docker (`/run/secrets`) ; images non root, système de
  fichiers en lecture seule, dépendances épinglées ; image officielle `postgres:16.16-alpine3.24` (version exacte testée) pour
  la base et la sauvegarde, un seul rôle PostgreSQL propriétaire du schéma ; journalisation
  standard (`logging.basicConfig`, `httpx2` limité aux avertissements : ses lignes de requête
  porteraient l'URL entière, dont les coordonnées d'une recherche MOTIS ; pas de journal
  d'accès : un chemin `/calendar/` porte son jeton), sans jeton ni données personnelles. Un
  contenu importé peut figurer dans une question : le titre d'un cours venu d'un agenda est
  dans « Tu vas au cours ? » et dans ce que Lia en lit ; c'est une donnée
  pour Lia (§2), risque accepté pour un flux personnel, sans protection en plus (11/12).
- Fiabilité : migrations Alembic sérialisées par verrou consultatif ; transactions et points de
  sauvegarde ; versions de planning ; sauvegarde quotidienne + exercice de restauration ;
  health checks (API, relais, worker par battement, MOTIS) ; retries bornés ; calculs en UTC,
  règles en heure locale (sûr aux changements d'heure). Mise à jour des données de routage
  chaque nuit (02:30 UTC) sur le nœud qui porte MOTIS (volume local partagé, contrainte de
  placement `node.role == manager`) ; les profils de trajet du nouveau graphe servent aux
  recalculs suivants.
- Performance : horizon glissant (14 jours par défaut, cibles lointaines conservées en part
  proportionnelle), séries matérialisées sur 60 jours, calcul limité à 30 s (worker) ou 20 s
  (conversation). Le worker fait un tour toutes les 30 s (`TICK_SECONDS`), matérialise les
  séries toutes les 30 min (`SERIES_INTERVAL_MINUTES`, sans réglage) et contrôle le départ
  toutes les 2 min (`DEPARTURE_INTERVAL_MINUTES`, réglable par l'environnement).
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
  date-heure ne sont jamais lus), `COACHBOX_TEMPO_URL` (`http://api:8000`) ; secrets
  `coachbox_imap_password`, `tempo_coachbox_token` monté comme `coachbox_tempo_token` et la clé
  d'API de Claude (ci-dessous) ; la liste complète est dans la pile ; son état
  dans le volume nommé `coachbox-state` (`/state`). Tempo se déploie avant coachbox, qui
  reçoit l'heure de ce déploiement dans `COACHBOX_SINCE` : les e-mails déjà importés par Tempo
  ne sont pas relus (`COACHBOX_SINCE` : `docs/tempo/settings.md` de mtx26/infrastructure).
- Lia (dépôt mtx26/Lia, image `ghcr.io/mtx26/lia`) tourne dans la même pile de
  production : elle parle à l'API Claude d'Anthropic (secret `lia_anthropic_api_key` de sa pile)
  et à Tempo par `/mcp` (`http://api:8000/mcp`, jeton `tempo_lia_token`) ; Home Assistant
  l'appelle sur son port publié. Tempo n'appelle aucun modèle (issue #32) ; coachbox fait lire
  les e-mails du coach par Claude, avec la clé d'API de Lia montée sous le nom
  `coachbox_anthropic_api_key` (coachbox#6).
- Pas de dépendance à Claude Code en production.

## 12. État réel et recette

État actuel de Tempo : ce qui fonctionne, ce qui n'est vérifié qu'en partie,
les limites et écarts connus, les points laissés à l'utilisateur. Les règles sont aux §1 à §11,
les décisions techniques au §13 ; cette section ne dit que leur état réel.

Légende : **Vérifié** = test automatisé sur PostgreSQL réel (et MOTIS réel quand indiqué) ;
**Partiel** = implémenté, une partie de la vérification manque ; **Non** = non fait. « À
vérifier » marque un fait repris d'un relevé antérieur, sans nouveau contrôle.

| Besoin | État | Preuve / écart |
|---|---|---|
| B01 Conversation | Partiel | Le corpus de conversation passe par la boucle de Lia (`tests/integration/lia_pilot.py`, modèle simulé par un transport `httpx2` scripté, PostgreSQL réel : `test_assistant.py`, `test_assistant_characterization.py`, `test_turn_protocol.py`) ; contrat Home Assistant par `test_ha_contract.py`. **Écart** : Lia y est épinglée sur `lia-v0.3.1` (`backend/pyproject.toml`, `[tool.uv.sources]`) alors que les boutons `lia.buttons` demandent Lia 0.7.0 (§10) et que la production sert une version plus récente encore (pile de mtx26/infrastructure) : le corpus ne teste pas la version en service. Le modèle réel de Lia n'est pas vérifié. |
| B02 Événements | Vérifié | Fixe, flexible, journée entière occupée ou informative, plusieurs jours, série, exception, « suivantes », série entière, heure donnée (condition stricte datée, #43) (`test_operations.py`, `test_conditions.py`). |
| B03 Tâches | Vérifié | Activités `task` : sans durée puis estimée, planifiée, progression idempotente, minutes déclarées au-delà de la séance enregistrées telles quelles (#58) ; fractionnement indépendant du lieu ; tâche située en plusieurs séances avec trajets ; tâche terminée : séances restantes annulées, jamais manquées (`test_decisions.py`, `test_domain_rules.py`, `test_engine.py`). |
| B04 Université | Partiel | Les cours viennent des agendas de cours de Home Assistant (§6) : import, modifications, annulations, synchronisation `suspect` (agenda lu vide alors que des cours sont actifs), changement d'heure, éléments ignorés notifiés (`test_calendar_events.py`, `test_calendars.py`, `test_class_characterization.py`, `test_worker.py`). **Non vérifié en vrai** : un changement de salle ou d'heure d'un vrai cours (#38). |
| B05 Études | Vérifié | Séances de 30 à 120 min par défaut (#47), sans plafond quotidien ni nombre par matière ; deux séances de la même activité à moins de 60 min évitées (préférence) ; pause de 15 min ; dépassement limité à l'arrondi de la grille ; reste plus court qu'une séance minimale demandée ni placé ni signalé ; répartition régulière jusqu'à l'échéance ; aucune séance après une échéance (`test_scheduler.py`, `test_validate.py`, `test_engine.py`). **Non vérifié en vrai** : découpage d'un vrai travail en séances de 30 min au moins (#47 ; `session_minutes: [30, 120]` par défaut). |
| B06 Sport | Partiel | Entraînements flexibles et compétitions fixes, en conversation (`create_event` avec `kind`) ou par un service de l'API (source et identifiant externe, élément protégé ⇒ proposition, ordre et jour conseillé, durée inconnue ⇒ à confirmer, relecture de ses seuls éléments ; #42 ; `test_services.py`, `test_review_gaps.py`, `test_coachbox_contract.py`). E-mails du coach lus par coachbox (dépôt séparé). coachbox réel contre Tempo vu en production en décembre (relevé du 21/12, mtx26/coachbox#4). |
| B07 Règles | Vérifié | Une seule sorte de règle d'horaire, la condition (voulue ou évitée, stricte ou pondérée, pour tout, une catégorie ou une activité, plages de jours, de période et d'heures ; la nuit en est une) ; datée : ses jours seulement ; ordre du coach en conditions ; lumière du jour des entraînements dehors (`test_conditions.py`, `test_decisions.py`, `test_scheduler.py`). |
| B08 Lieux | Vérifié | GPS frais, périmé, imprécis ; lieu prévu sans altérer le GPS ; origine inconnue ⇒ question ; base qui change dans la journée (`test_engine.py`) ; lieu utilisé jamais supprimé, alias conservés ; bâtiments publics chargés par le schéma `0037` (`test_persistence.py`) ; zones de Home Assistant liées aux lieux (`test_zones.py`, `test_transport_location.py`, `homeassistant/tests/test_zones.py`). |
| B09 Transport | Vérifié (région de test) | MOTIS v2.11.4 : `test_motis_live.py` (départ, arrivée, plage, absence de candidat, accès par offsets), `test_motis_belgium_live.py` (identifiant du géocodeur), `test_itinerary.py`, `test_access.py`. **Écart** : sur le graphe national de production, 3 tests de `test_motis_live.py` échouent, car écrits pour la région de test de Bruxelles (passage du 21/12). Ces tests demandent un MOTIS réel et sont ignorés sans lui. |
| B10 Planning mixte | Vérifié | Un seul modèle CP-SAT (un seul poids par minute non placée, l'échéance la plus proche d'abord) ; règle du retour (`const.HOME_STAY`, `engine._back_to`) ; base atteinte avant d'être en vigueur tenue jusqu'au changement, chaîne et modèle (`engine._late`, `solver._held`) ; aller, retour et lieu de départ de chaque activité, cours compris (`test_travel_fields.py`) ; changement de résidence à l'heure donnée pour ce jour, sinon après le dernier cours, à 12 h sans cours ; retard toléré par engagement, au seul choix du trajet publié ; validateur indépendant sur le plan final (`test_engine.py`, `test_decisions.py`, `test_chain_fuzz.py`). |
| B11 Stabilité | Vérifié | Recalcul identique sans changement ; un engagement nouveau ne déplace que l'élément touché ; coût de déplacement décroissant avec la distance, le jour même compris ; élément du jour replacé sans accord, commencé ou tenu à une heure donnée gardé (`test_scheduler.py`, `test_decisions.py::test_today_items_move_freely_unless_started_or_given_a_time`). **Limite** : une même entrée peut donner plusieurs plans de même coût (#40, ouverte). |
| B12 Conflits | Vérifié | Manque de temps, reliquat, échéance manquée avec capacité chiffrée (nouvelle échéance simulée par Lia) ; question bloquant seulement l'élément concerné ; panne MOTIS : plan publié inchangé, panne notifiée, nouvel essai après 15 min (`const.REPLAN_RETRY_AFTER`, `test_worker.py`) ; conflits de toutes catégories notifiés, et fermés quand le calcul ne les relève plus (`planning/service.py:1292`, `test_planning_service.py`, `test_review_gaps.py`). |
| B13 Validation | Vérifié | Proposition périmée rejetée ; replanifications concurrentes sérialisées. Une décision se prend en premier (#44) : refusée après une lecture du tour ou après la première réponse du modèle (`lia/answer`) (`test_mcp_lia.py::test_a_decision_comes_before_anything_the_model_reads`) ; tout outil de Claude autre que `propose_changes` après son aperçu le périme (`test_mcp.py::test_a_read_after_claude_s_preview_makes_it_lapse`). **Écarts** (§4) : ce que le modèle lit avant de décider échappe à la garde (données de la demande en attente données avec le message ; chez Claude, lectures avant l'aperçu ou par un autre service de la passerelle MCP de la maison) ; tous les fils de Claude n'en font qu'un, donc une lecture dans une autre conversation Claude périme aussi l'aperçu. |
| B14 Notifications | Partiel | Rappel relatif qui suit sa cible, sans doublon ; une notification en direct par trajet, ouverte `departure_notice_minutes` (60) avant le départ (#6) ; « Tu vas au cours ? » avec des boutons qui répondent à Lia ; questions et problèmes par Lia (#36 ; `test_lia_inbox.py`, `homeassistant/tests/test_notify_bridge.py`) ; livraison aux téléphones choisis, demande de position au seul téléphone du tracker (#46). **Non vérifié en vrai** : avec la vraie boucle de Lia et son modèle, sur un vrai téléphone, et sur un vrai trajet (notification en direct, départ, à bord, fin, bus manqué : #46, #10, #4, #6). |
| B15 Autonomie | Vérifié (hors ligne) | Jobs testés sans LLM ; endurance : la vraie fonction `tick` du worker sur 7 jours simulés par pas de 10 min, PostgreSQL réel, cours déplacé dans son agenda, panne de routage, travail déclaré chaque soir : jobs sains, rappels émis une fois par échéance, aucune séance sur un cours, croissance bornée, cycle le plus long sous `2 × WORKER_SOLVER_SECONDS` (`tests/integration/test_soak.py`). Durée réelle d'un cycle : à remesurer, jamais mesurée en temps réel sur le serveur (« Mesures de référence »). |
| B16 Explication | Vérifié | `explain_plan`, `get_sources_status`, `get_history` (catalogue ; `test_decisions.py`, `test_operations.py`, `test_catalog_characterization.py`). Annulation d'un changement : `test_history.py` ; **non vérifiée en vrai** avec Lia (#80). |
| B17 Fiabilité | Partiel | PostgreSQL 16 réel ; migrations : schéma fusionné `0037`, puis `0038` à `0050`, montée et descente au-dessus de `0037`, migrations concurrentes (`tests/integration/test_persistence.py`) ; jetons distincts (`config.py`) ; pile Swarm `assistant` dans mtx26/infrastructure (`portainer/assistant/`), suivie par Git via Portainer ; images `tempo-backend` et `tempo-routing` testées sur `main`, puis promues `X.Y.Z` par l'étiquette `vX.Y.Z` (docs/releasing.md) ; `postgres:16.16-alpine3.24` épinglée ; intégration installée par HACS depuis ce dépôt. Sauvegarde et `restore_drill.sh` : dans mtx26/infrastructure (`portainer/assistant/backup/`), exercés le 01/12 contre une base jetable. **Non fait** : exercice de restauration sur le serveur de production (à vérifier dans mtx26/infrastructure). |

### Limites et écarts connus

**Conversation et catalogue**

- **Calendrier modifiable (issue #77, à vérifier).** Testé par les commandes de l'entité et le
  contrat de l'API ; pas encore par le vrai formulaire, sur le téléphone. Un événement ajouté sur un jour
  passé est enregistré comme fait (§5) ; seule l'annulation de cet ajout l'enlève (§9). Allonger une séance flexible en
  cours est accepté sans effet visible sur le plan.
- **Page « Tempo » (issue #77, à vérifier).** Essayée dans un Home Assistant réel jetable, au format
  d'un téléphone et d'un ordinateur, trajets simulés ; pas encore sur le vrai téléphone ni avec le
  plan de production. La page ne propose pas la récurrence, les notes, la journée entière ni les
  trajets : le calendrier et Lia les font. Si la réponse se perd, la page dit que le résultat est
  inconnu et relit le planning. Au-delà de l'horizon du plan, un chevauchement n'ouvre pas
  d'aperçu : il est signalé comme conflit quand sa date entre dans l'horizon.
- **Aperçu publié tel quel (issue #2, ouverte).** Le `planned_at` d'un plan confirmé est
  l'heure de l'aperçu : la fraîcheur affichée et le recalcul périmé du worker se
  comptent depuis ce calcul (`planning/service.py:1172`, `:1263`). Défaut conservé :
  `_publish_sessions` réécrit les clés `no_journey` en `block:<id>`, puis le résumé du plan
  les écrase (`planning/service.py:1045-1048`, puis `:1290`). À vérifier : l'audit `replan` de
  l'accord porte les mesures du calcul de l'aperçu ; la taille de la ligne `proposal` avec
  les trajets du plan (quelques dizaines de ko) n'est pas mesurée en production. Non vérifié :
  le parcours réel avec Lia et son modèle (accord quelques minutes après l'aperçu, bus
  réellement perturbé entre-temps).
- **Contrat de Lia.** `end_turn` accepte encore `said`, ignoré (`api/lia.py:73-77`) : à retirer
  en même temps que dans Lia.
- **Objectif récurrent (issue #41, ouverte).** À vérifier : le résultat de l'opération dit que
  l'heure change, sans porter l'heure
  tenue.
- **Séries.** Le début d'une série déjà coupée ne change plus sa suite : la modifier demande de
  choisir une occurrence de la suite.
- **Services connectés** (à vérifier) : deux envois simultanés du même élément (même `source`
  et `external_id`) ne sont pas traités à part ; la contrainte unique
  `activity(source, source_ref)` en fait échouer un, la réponse exacte du second n'est pas
  vérifiée.
- **Refonte par les règles générales (§13).** Faites : la mesure de l'issue #40 (étape 1), la
  séparation de la spécification et de son journal (étape 2) et le retrait de l'ancien flux
  iCal du worker (étape 6, issue #62) ; de l'étape 3, les défauts et décisions de l'issue #58
  (une seule règle de cohérence, état « à confirmer » déduit). À faire : les séries reliées
  (fin de l'étape 3, issue #41) et les étapes 5 et 7 (issues #60 et #61).
- **Fait avant l'heure et « un entraînement par jour ».** Un entraînement flexible déclaré
  fait avant l'heure prévue perd sa séance (décision du 23/12) : sans heure connue, il n'est ni
  au calendrier ni compté dans l'entraînement du jour (`service._trained_today`) ; fixe, il
  reste au calendrier à son heure, son créneau est libéré et il ne compte qu'une fois cette
  heure passée. Un « manqué » dit après ce « fait » est accepté (le dernier compte rendu
  compte).
- **Compétition restaurée.** Une compétition d'un service annulée alors qu'elle attendait son
  départ revient active sur la fenêtre de son jour (défaut antérieur à la 0.38.0) : lui donner
  son départ.

**Calendriers et sources**

- **Zones et lieux (plan des agendas, §13).** L'intégration ne pousse que les zones choisies
  (`custom_components/tempo/config_flow.py:127`, étape 5) ; les zones écrites par Tempo et
  l'export des lieux utiles (étapes 6 et 7) ne sont pas faits.
- **Cours retiré.** Il est publié « disparu » : l'import ne distingue pas un cours annulé d'un
  cours retiré, la source ne le dit pas (§4, `class_changes`).
- **Changements de cours.** `class_changes` ne garde que le dernier changement par cours : une
  salle qui change après un déplacement remplace celui-ci, et `previous_start` vaut alors la
  nouvelle heure (`planning/views.py:547-563`).
- **LOCATION d'un cours coupée au premier point** (§6, `ics_repository.buildings`, cours
  seulement) : une adresse abrégée (« Av. … ») devient « Av » et le cours reste sans lieu,
  avec sa question (accepté par l'utilisateur le 04/12 : les lieux de l'agenda de l'université
  sont des codes).
- **Bâtiments de l'UMONS** (données du schéma `0037`, relevées le 04/12/2026) : coordonnées =
  entrée du bâtiment dans OpenStreetMap, sinon son centroïde ; les codes `Pa`, `Pa19` et
  `Pa26` sont supposés (absents de la légende des plans) et rattachés à `umons_parc_autres` ;
  les sous-bâtiments `EpB01` à `EpB12` partagent le point de leur site. Exactitude non
  vérifiée sur place.
- **Recalculs mesurés (issue #9, ouverte)** (à vérifier) : les mesures par motif
  (`replan_state.reasons`) n'étaient pas encore relevées en production au 16/12 ; le compte
  `added` de `sync_run` compte encore un cours qui entre dans la fenêtre glissante.

**Lieux, trajets et départ**

- **Un vrai matin reste à vérifier** (issues #4 et #6, ouvertes) : le bus prévu manqué
  seulement une fois parti ; la notification unique par trajet, avec le son seulement quand
  elle devient plus urgente ; la question « Tu vas au cours ? », ses boutons et un vrai appui
  (Lia#22).
- **Retard annoncé à tort (issue #4).** Après le départ théorique du bus prévu, Tempo a conclu
  au retard, recalculé, puis annoncé « à bord » d'une autre ligne. Lecture retenue, supposée :
  le bus prévu, lui-même en retard, a été pris alors que MOTIS n'avait plus son temps réel
  (issue #20) ; lecture non exclue : l'autre ligne a réellement été prise.
- **Montée à bord** (`worker/trip_tracking.py:814`, `_inside`). Sans temps réel, le départ d'un
  bus est celui de l'horaire : en retard, une position à l'arrêt prise après l'heure prévue
  compte comme prise dans le bus. Non vérifié : un vrai matin, ni l'ordre réel des portions
  que MOTIS rend.
- **Correspondance cassée (issue #18, ouverte).** Lue comme telle (`BrokenChangeError`,
  `transport/motis.py:496`) ; non vérifiée sur une vraie correspondance ratée.
- **Temps réel du relais (issue #20, fermée)** (à vérifier) : `parser_error` des TripUpdates
  proche de zéro dans les journaux de MOTIS, et retard d'un bus TEC visible en continu un vrai
  matin. Un déploiement allume « Problèmes de service » pendant environ 15 min :
  `travel_profiles` échoue pendant le redémarrage de MOTIS, jusqu'à son nouvel essai
  (`REPLAN_RETRY_AFTER`).
- **Téléphone à un autre lieu connu pendant un événement** (§7, `planning/engine.py:1436`),
  conséquences non testées : un utilisateur en retard qui passe par un autre lieu connu après
  le début voit l'événement retiré du plan ; un engagement long quitté pour une pause dans un
  lieu connu est fini pour le planning, qui peut placer autre chose sur sa fin ; une séance
  flexible quittée reste publiée telle quelle, mais son temps n'est plus réservé (déduit du
  code).
- **Changements de résidence.** Les cours qui en fixent l'heure sont lus sur
  `MAX_SCHEDULE_SPAN` (62 jours) : au-delà, `get_residence_schedule` montre à 12 h un jour de
  changement qui a cours, sans effet sur le plan (`const.py:306`, `db/store.py:698`).
- **Dernier lieu atteint** (à vérifier) : un trajet terminé vers une activité déclarée ensuite
  manquée ferait encore de sa destination le dernier lieu atteint jusqu'au calcul suivant.
- **Nouvelle base atteinte par coïncidence** (à vérifier, probablement réglé par le report d'un
  changement pendant son trajet, §7) : utilisateur déjà au lieu prévu la veille au soir, lieu
  prévu qui commence à 10:00, rendez-vous ailleurs à 10:15 : le 04/12, le trajet attendait
  10:00 et le rendez-vous était impossible (plan partiel).
- **Profils de trajet.** Construction mesurée sur un horizon de 14 jours seulement ; à
  60 jours, elle n'est pas mesurée (« Mesures de référence »).

**Planification**

- **Reproductibilité (issue #40, ouverte).** CP-SAT tourne avec 8 fils et une limite de temps
  (§8) : une même entrée peut donner des plans différents de même coût, et des objectifs
  différents quand l'optimum n'est pas prouvé dans le budget. Relevé : une séance dont la
  fenêtre fait exactement sa durée, placée dans 4 calculs identiques sur 6, statut `OPTIMAL`
  à chaque fois ; un aperçu recalculé trois fois (`FEASIBLE` en 20 s) a déplacé un cours de
  trois façons. Mesure du 23/12 (étape 1 de la refonte, §13 ; détail dans l'issue #40) : une
  étude de 10 h sur 4 jours donne 9 plans sur 12 calculs, tous `OPTIMAL` ; un seul fil est
  stable mais 2,5 fois plus lent ; le relevé d'origine ne s'est pas reproduit. Le même plan
  pour la même demande doit donc venir de l'objectif (règle 8 du §2).
- **Fenêtres larges.** Une activité flexible ouverte sur tout l'horizon peut laisser le calcul
  sans solution dans le budget (famille `fenetres-larges` du banc) ; limite acceptée par
  l'utilisateur le 01/12, sans règle nouvelle.
- **Fuzz de la chaîne.** `tests/test_chain_fuzz.py` rejoue 400 chaînes fixes, 150 avec
  activités, 400 étendues, 150 variantes et 12 graines du fuzz long ; un plan dit complet est
  revalidé sans aucune position inconnue, et un lieu prévu atteint après son début doit rendre
  le plan partiel (vérification du fuzz seul, §13). `benchmarks/chain_fuzz.py` tire davantage
  (4 000 étendues et 3 000 variantes par défaut). Constat ouvert, à vérifier : la graine
  `variants` 46112, non déterministe (budget du solveur sous charge), donnait un plan dit
  complet sans trajet vers un lieu prévu qui commence à l'heure d'une séance « départ depuis »
  ce lieu ; non corrigée, absente de `LONG_FUZZ`.
- **Défaut ouvert autour d'un lieu prévu** (épinglé par
  `tests/test_engine.py::test_no_way_back_to_a_planned_location_that_has_ended_on_arrival`) :
  une activité dont le retour atteindrait le lieu prévu une fois celui-ci fini n'est pas
  placée, le modèle ne pouvant pas la renvoyer à la résidence. Le passage par le lieu prévu en
  vigueur entre deux activités est, lui, la règle (§7 : un lieu prévu en vigueur n'est jamais
  passé) ; « certaines paires ne sont pas placées » : à vérifier.
- **Limites de la chaîne, non décidées (issue #21 ; supposé, non testé).** Quand la résidence
  est injoignable et que rien ne suit, un lieu prévu qui commence un autre jour est rejoint dès
  le soir. Un changement de
  résidence exactement à minuit, après un retour signalé, n'a pas de trajet de bascule. La
  reprise depuis la base (`resume`) part de la fin de l'activité, plus tard que la chaîne quand
  le changement tombe pendant la partie suivante : perte de qualité seulement. La moitié de
  `solver._held` (`scheduler/solver.py:184`) où aucun début de l'activité suivante ne laisse
  `HOME_STAY` n'a pas de test propre.
- **Seuil `HOME_STAY` appliqué à quatre endroits** (duplication assumée) : deux dans la chaîne
  (`planning/engine.py:788`, `_fits` ; `:1286`, `_stay`) et deux dans le solveur, qui traduit
  en contraintes la décision de `_back_to` (`scheduler/solver.py:1034`, `_rule` ; `:1235`,
  `_back_rule`). Le fuzz garde leur accord.
- **Heure donnée (#43), conséquences non tranchées une à une** (règle : `ops.given_time`) :
  une condition stricte voulue datée d'une activité, écrite à la main, la tient aussi dans ses
  plages ; une heure donnée qui contredit une autre condition stricte, ou qu'un engagement
  fixe recouvre, laisse l'activité sans créneau (signalé) au lieu de l'emporter, sans
  notification de conflit ; une activité tenue n'a pas la tolérance de retard des engagements
  à heure fixe.
- **Lumière du jour sans lieu ni base.** Un entraînement flexible dehors sans lieu, un jour où
  aucun lieu de base n'est déclaré, n'a pas de lumière du jour ce jour-là ; elle arrive au
  calcul qui suit la déclaration d'une base.

**Exploitation et tests**

- **Versions.** La version du code se lit dans `backend/pyproject.toml` et
  `custom_components/tempo/manifest.json`, celle en production dans mtx26/infrastructure
  (`portainer/assistant/stack.yml`) ; dernière migration : `0050_sessions_at_a_time`.
- **CI.** Chaque release pose `X.Y.Z` et `latest` sur les images de `main` déjà testées
  (`.github/workflows/ci.yml`) ; Claude Code à la demande est présent
  (`.github/workflows/claude.yml`) ; la validation HACS ignore encore `topics`
  (`.github/workflows/validate.yml`).
- **Intégration.** Testée sur Home Assistant 2026.12.2, Python 3.14
  (`homeassistant/pyproject.toml`) ; minimum de `hacs.json` : 2026.11.0.
- **Pile complète.** Le scénario de pile complète (`backend/scripts/live_scenario.py`) et le
  vrai Home Assistant jetable (`backend/scripts/ha_e2e.py`, `docs/local-stack.md`) n'ont pas
  été rejoués depuis le 26/11/2026 (0.8.2).
- **Superviseur du routage.** Son test (`routing/tests/supervisor.sh`) n'est lancé par aucun
  workflow : à la main seulement, dernier passage consigné le 27/11/2026.
- **Portail Belgian Mobility.** Les tests du portail réel (`test_portal_live.py`) sont ignorés
  sans clé ; dernier passage non consigné.
- **Tests fragiles** (à vérifier) : `test_realistic_week_is_valid_and_consistent` échouait sous
  charge (préparation de 7,1 s pour un budget de 5 s, 21/12) et réussissait seul.
- **Banc de rejeu** (`backend/benchmarks/replay_bench.py`), limites : rejeu par type de jour,
  sans temps réel ; `first` ignoré ; aucune famille ne produit de trajet compromis ; familles
  de fonctionnalités sur 2 graines ; à vérifier : une seule étape par trajet (préférences de
  ligne ou d'arrêt non testables), un accès part des coordonnées de son point.

### Mesures de référence

Les dernières mesures qui servent encore de référence ; les chiffres avant et après d'une étape
vont dans son compte rendu ou sa pull request, pas ici. Les bancs sont décrits dans
[docs/benchmarks.md](docs/benchmarks.md).

- **Graphe MOTIS national** (29/11/2026) : import, taille et mémoire au §7.
- **Construction des profils de trajet** (02/12/2026, MOTIS national, 10 lieux publics,
  horizon de 14 jours) : 76 profils en 326 s de recherche, environ 10 min avec les pauses du
  worker ; requête p50 / p95 / max : 3,5 / 8,7 / 10,0 s. À 60 jours : non mesuré.
- **Lecture des profils** (30/11 et 01/12/2026, ordre de grandeur, à vérifier depuis) : 2,7 Mio
  et 25 à 45 ms par profil reconstruit ; lecture groupée de 276 profils en 0,34 s (base locale).
- **Reproductibilité** (03/12/2026, banc réduit, 27 instances, 30 s) : objectifs différents sur
  16 à 17 instances entre deux passages identiques ; `fenetres-larges` atteint toujours la
  limite et laisse, selon le passage, de 0 à 180 min d'étude non planifiées. À re-mesurer
  (#40).
- **Fenêtres larges** (01/12/2026) : 3 plans sur 10 à 30 s, aucun à 20 s, la seule construction
  du modèle dépassant 20 s pour 8 activités par semaine ; au banc du 03/12, 6 et 8 calculs sans
  solution à 30 et 20 s sur 56, tous de cette famille. À re-mesurer.
- **Cycle du worker** (02/12/2026, endurance) : la preuve d'optimalité prend jusqu'à 11 s ; un
  cycle atteint 19 à 30 s quand le serveur est saturé par un autre calcul. À remesurer.
- **Séances d'au moins 30 min (#47)** : mesures de l'ancien réglage dans l'issue #47 ; le
  nouveau n'est pas mesuré au banc.

### À trancher par l'utilisateur

Points que le code ne tranche pas, ou qu'il tranche sans décision de l'utilisateur ; le
comportement livré est celui décrit.

1. **Retard annoncé à tort (#4).** Après le départ théorique du bus prévu, Tempo annonce un
   retard, puis « à bord » d'une autre ligne : à revoir un vrai matin, avec le temps réel servi.
2. **Lieu de départ supprimé entre le plan et le contrôle de départ.** Le contrôle part alors
   de la position du téléphone, sans question « Tu n'es pas parti » ni recalcul (§10) : choisi
   en revue, à confirmer.
3. **Arrêt MOTIS d'un lieu déplacé.** Effacé quand le lieu est déplacé en conversation
   (`assistant/catalog.py:2111-2114`), gardé quand sa zone bouge dans Home Assistant
   (`api/zones.py`) : une seule règle à choisir (étape 5 du plan des agendas, §13).
4. **Trajet de l'aperçu depuis le GPS (#2).** Parti avant l'accord, il périme l'aperçu : seul
   le trajet sur lequel est l'utilisateur est exclu (`planning/engine.py:867-871`). Voulu ?
5. **Heure donnée (#43).** Les quatre conséquences listées plus haut (« Planification »)
   sont-elles voulues ?
6. **Décisions prises sans consigne, encore en vigueur** : une résidence où l'utilisateur ne
   peut pas rester 1 h 30 avant le changement suivant est passée, et un lieu prévu en vigueur
   n'est jamais passé, même pour 30 min (§7) ; un engagement tenu à la base même compte son
   début comme départ (§7) ; dans un véhicule hors du trajet prévu, l'arrêt où est le téléphone
   tient lieu d'arrêt de montée (§10) ; la question de présence n'est posée qu'une fois par
   cours (§10) ; le seuil de 2 km de « Tu as quitté <lieu> » (§10). À confirmer ou à changer.
7. **Changement de résidence à minuit (#21).** Exactement à minuit, après un retour signalé,
   il n'a pas de trajet de bascule : faut-il le traiter ?
8. **Tolérance de retard.** Elle ne s'applique qu'à un engagement plus long que deux fois la
   tolérance (`planning/engine.py:322`, règle du code seul) : à confirmer.
9. **« Un plan n'est jamais invalide ».** Règle posée par une revue : une donnée impossible à
    honorer donne un plan partiel signalé, et `invalid` signale toujours un défaut de Tempo
    (le fuzz la vérifie). L'écrire au §8 comme règle du produit ?
10. **Question de lieu d'un cours et statut du plan.** Elle vient de la synchronisation, pas du
    planificateur : un plan sans autre attente peut-il être dit `complete` pendant qu'elle est
    ouverte ? (Comportement actuel à vérifier ; le §8 dit « aucune question en attente ».)
11. **Recherches.** L'origine est résolue avant la destination (une origine introuvable répond
    avant toute erreur de la destination), et un refus de MOTIS pendant `find_address` répond
    `refused` avec sa cause : décidés par l'agent, à écrire au §7 ?
12. **Reste plus court que la séance minimale demandée.** Ni placé ni signalé (décision du
    03/12) ; la charte du 23/12 dit que rien n'est perdu en silence (règle 10) : le dire, ou
    garder ce silence comme exception écrite.
13. **Webhooks sortants** pour les services connectés (suite évoquée le 01/12, jamais faite) :
    à garder comme écart, ou à abandonner ?

L'histoire des changements est dans Git, les notes de version et les issues : cette section est
réécrite à chaque changement de l'état réel, jamais complétée par des entrées datées.

## 13. Décisions techniques conservées

- Un dépôt public sous licence MIT depuis 0.11.0 : backend, worker, base, routage,
  déploiement et intégration Home Assistant (`custom_components/tempo` et `hacs.json` à la
  racine, où HACS les cherche, projet de développement dans `homeassistant/`). L'intégration
  vient de l'ancien dépôt `tempo-homeassistant`, fusionné avec son historique Git ; ce dépôt
  n'existe plus, la production installe l'intégration par HACS depuis celui-ci. Une
  seule version pour le backend et l'intégration (`homeassistant/tests/test_metadata.py`). Historique des fichiers déplacés dans `homeassistant/` : `git log --full-history -- tests/` (le renommage est dans le commit de fusion, que `--follow` ne traverse pas) ; HACS installe depuis la dernière release, la première qui contient l'intégration est v0.11.0. coachbox, service séparé qui écrit par l'API, a son propre dépôt public
  sous licence MIT, `mtx26/coachbox`. Les fichiers du skill Graphify restent sous leur licence d'origine
  (Apache-2.0, voir `.claude/skills/graphify/NOTICE`).
- Python 3.13 + `uv` (verrou `backend/uv.lock`), Ruff, mypy `--strict`, pytest ; `tzdata`
  explicite ; client HTTP `httpx2` ; aucun LLM dans Tempo : le modèle (Claude, API d'Anthropic,
  depuis Lia 0.3.0), son choix, son cache et sa mesure sont ceux de Lia (issue #32). Tempo garde un
  préfixe stable pour ce cache : outils puis consigne, identiques d'un appel à l'autre, vérifié
  par test (`tests/integration/test_assistant.py`).
- iCal : `icalendar` écrit les flux publiés (`api/calendar_feed.py`). Tempo ne lit aucun flux
  iCal : les agendas importés arrivent de Home Assistant, qui développe leurs récurrences
  (« Agendas et lieux connus dans Home Assistant », plus bas).
- Tests d'intégration PostgreSQL locaux via `pgserver` (PostgreSQL 16) ; PostgreSQL ≥ 15 requis
  (`NULLS NOT DISTINCT`).
- PostgreSQL de production : image officielle Alpine (`postgres:16.16-alpine3.24`), pas
  Debian : le répertoire de données de production a été initialisé avec la bibliothèque C musl ;
  la glibc de la variante Debian trierait le texte autrement et rendrait ses index incohérents
  (décision du 01/12/2026).
- Image de routage : binaire officiel MOTIS v2.11.4 épinglé par SHA-256 ; reconstruction des
  graphes dans un volume séparé avec bascule atomique et conservation de la version précédente.
- Routage : RAPTOR plutôt que PONG, l'algorithme par défaut, qui peut s'arrêter au premier
  horizon vide (mesuré le 27/11/2026 sur MOTIS v2.11.4) ; `useRoutedTransfers` reste à sa
  valeur par défaut, faute de gain de faisabilité mesuré.
- Solveur : les indications de démarrage des variables des conditions (`_Builder.hinters`,
  §8) sont gardées, bien qu'elles ralentissent la preuve de l'optimum sur de petites instances
  (15,8 s avec, 10,6 s sans, rejeux du 03/12/2026) : elles placent tout le travail de la
  famille `fenetres-larges` du banc, et placer le travail prime sur le temps de preuve.
- Chaîne des trajets : la règle « un lieu prévu atteint après son début rend le plan partiel »
  (§7) est vérifiée par le fuzz seul (`tests/test_chain_fuzz.py`), pas par le validateur de
  production, qui rendrait invalide, donc non publié, un plan que la chaîne doit seulement
  signaler (décision de l'utilisateur du 07/12).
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
- CI : Claude Code à la demande (`@claude`, `.github/workflows/claude.yml`) est conservé ;
  Claude Code Review n'est pas réactivé (consigne de l'utilisateur du 21/12).

### Refonte vers l'architecture E (décision du 30/11/2026)

**Contexte.** L'audit du 29/11/2026 a relevé quatre causes structurelles :
- la planification abandonnait des activités faute d'intégrer les trajets au modèle ;
- le plan publié reposait sur trois supports aux identifiants instables ;
- Lia exécutait ses mutations de façon spéculative et recopiait les propriétés des opérations
  dans plusieurs registres parallèles ;
- la confirmation reposait sur un code dérivé d'un identifiant exposé, et des données métier
  datées étaient stockées en JSON.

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
  - Un seul modèle, sans réparation : un plan que le validateur refuse n'est pas publié
    et le plan publié reste (§8). Le validateur reste indépendant.
- **Objectif.**
  - Un objectif pondéré pour le placement, les préférences et la stabilité. Depuis le 27/12, les
    échéances (quand il manque du travail) et le confort le suivent (§8, « Ordre des buts ») : un seul objectif pour
    tout n'améliorait rien une fois sur deux avec les cours, dans le même temps (issue #60).
  - Placement à 5 000 par minute pour tout ce que Tempo place (poids unique, §8), dominance
    des préférences vérifiée à la construction du modèle.
  - Plus de plafond quotidien implicite par tâche ; la tolérance n'entre pas dans le modèle :
    elle ne sert qu'au choix du trajet publié (§7).
  - Budgets initiaux : 30 s dans le worker, au plus 20 s en conversation, ajustés sur mesure.
    Les plans restent valides sans être identiques d'un calcul à l'autre.
- **Routage.**
  - Pagination supprimée. Une recherche par chemin (par l'accès enregistré ou direct, §7),
    une ou deux requêtes MOTIS chacune : la seconde, de toute la plage, n'est faite que si la
    prolongation native s'arrête sur une plage vide.
  - Les accès en voiture ou à pied passent par `fromOffsets`/`toOffsets`.
  - En panne MOTIS, aucun plan n'est calculé : le plan publié reste, et la panne n'est dite
    qu'à partir du second échec (§8).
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
  - Expiration : `PLAN_PROPOSAL_VALIDITY` (15 min) pour une demande de conversation, 24 h pour
    un brouillon. Les propositions d'une source (coach) n'expirent pas (§5).
- **IA.**
  - La logique métier de la conversation est indépendante du modèle, servie à Lia par MCP ;
    Tempo n'a plus d'adaptateur de modèle (issue #32).
  - Le serveur MCP existe pour Lia et Claude (`/mcp`, §2), ouvert par un jeton par client ;
    OAuth et le fournisseur d'identité restent différés.
- **Données datées typées.** Lieux prévus, accès temporaires et présences aux cours sont
  stockés dans des tables typées, avec clés étrangères.
- **Constantes.** Les limites artificielles sont supprimées plutôt que remplacées par de
  nouvelles limites fixes.

**Conséquences.**
- Migrations Alembic par étape, montée et descente vérifiées sur une base de test
  représentative, sans accès à la production.
- Les anciennes implémentations sont retirées dès que la nouvelle est validée.

### Gestion unifiée des lieux (décision du 04/12/2026, précisée les 06 et 07/12/2026)

**Contexte.** Les lieux étaient décrits par quatre mécanismes : la liste JSON du réglage
`residence_alternation` (résidences, période, heure commune et heures par date), les colonnes
d'accès de `place`, la table `temporary_access` et les lieux prévus. Les usages d'un lieu
n'étaient pas tous connus avant sa suppression (gabarits de séries, conditions de trajet), les
alias avaient deux normalisations et Lia devait renvoyer la liste complète des alias.

**Options étudiées.** Garder le stockage actuel ; ne changer que le stockage de l'alternance
(alternance à parts égales) ; modèle généralisé (une ligne par lieu et par rythme), retenu.

**Choix (demande et réponses de l'utilisateur ; heure du changement révisée le 19/12/2026,
issue #8).**
- `base_location` : une ligne par lieu et par rythme (`start_day`, `length_days`,
  `every_days`), plusieurs lignes possibles pour un lieu, rythmes inégaux (un week-end sur
  deux). Le rythme vaut aussi avant `start_day`. Un pavage sans trou ni chevauchement est
  vérifié à l'écriture. Un jour de changement, l'utilisateur change après le dernier cours du
  jour, à 12 h un jour sans cours ; une heure donnée pour un seul jour de changement
  (`set_residence_switch`, réglage `residence_switches`) passe avant (§7 ; ces décisions du
  19/12 remplacent l'heure commune `residence_switch_at` et sa question). Le lieu de base du
  jour sert de référence (lumière du jour, recherche d'adresse). `set_residence_alternation`
  garde l'entrée simple du cas courant.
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

**Conséquences.** `get_context.residences`, `planned_locations` et `list_places` gardent leur
forme (contrat HA) ; `get_context`, `get_rules` et `get_residence_schedule` donnent
`base_locations` et `residence_change_times`. Une demande en attente qui utilise une opération
retirée est refusée à sa confirmation.

### Agendas et lieux connus dans Home Assistant (décision du 19/12/2026, issues #25 et #39)

**Contexte.** Demande de l'utilisateur du 19/12 : plus aucune entrée iCal, tous les agendas
viennent de Home Assistant ; HA est la seule source des lieux connus et Tempo y crée ou modifie
les zones quand un lieu change en conversation ; une seule source par donnée, sans doublon,
y compris entre les projets liés (Lia, coachbox, moodlebox, infrastructure). Constats qui
fondent les étapes restantes :
- les lieux sont dans deux registres : seules les zones cochées sont liées, les autres lieux
  n'existent que dans Tempo ;
- deux règles existent pour un lieu déplacé (`upsert_place` efface l'arrêt MOTIS,
  `sync_zones` le garde) ;
- deux calculs existent pour la présence dans une zone (l'intégration et `in_zones` de HA) ;
- `calendar.get_events` ne rend ni uid ni recurrence_id ; l'entité (`async_get_events`) et
  `GET /api/calendars/<id>` les rendent ;
- `remote_calendar` 2026.12 écarte les événements annulés ;
- l'écriture d'une zone exige un administrateur (WS `zone/*`, `require_admin`).

**Options étudiées.** A, statu quo : ne répond pas à la demande. B′, l'intégration est le seul
pont : elle lit les agendas et applique les zones demandées (retenue). C, le backend lit et
écrit HA par son API avec un jeton administrateur : écartée par les contre-analyses (jeton
administrateur dans le conteneur `api`, exposé sur Internet et à la porte MCP ; écriture HA
puis commit PostgreSQL sans coordinateur).

**Choix (réponses de l'utilisateur des 19 et 21/12).**
- **B′.** Aucun jeton HA dans Tempo.
  - Agendas : l'intégration lit les agendas cochés dans le processus de HA et les pousse au
    backend. Pour un agenda indisponible ou disparu, elle envoie « indisponible », jamais une
    liste vide. Le backend réutilise le rapprochement de `sync.ics_repository`.
  - Zones : un changement de lieu en conversation écrit une intention de zone dans la même
    transaction (boîte d'envoi avec acquittement, comme les notifications), rien à l'aperçu.
    L'intégration l'applique après `lia_reply` (quelques secondes) ou au tour suivant (60 s au
    plus). Le lieu reste « en cours » jusqu'à l'acquittement.
- **Agendas.** Deux listes dans les options de l'intégration : agendas de cours, autres agendas
  (occupés) ; un agenda n'est que dans une liste (le cas réel d'un agenda non lu a élargi à
  tout agenda la première version, limitée à celui de l'université). Un cours annulé est
  publié « disparu » ; le point 3 de #38 est abandonné. Un événement journée entière d'un
  agenda est affiché, jamais du temps occupé.
- **Bascule.** Les agendas de cours ont remplacé le flux iCal du worker sans mode fantôme,
  commande ni essai à blanc ; ce flux, sa route `/v1/ics` et son réglage sont retirés (issue
  #62).
- **Relecture.** Tous les agendas distants de HA (iCloud et tous les flux Remote Calendar) sont
  relus toutes les 5 min par une automatisation côté infrastructure (décision de l'utilisateur
  du 21/12, infrastructure#39) : un cours déplacé arrive dans HA en 5 min au plus.
- **Lieux en zones.** Seulement les lieux utiles. Les bâtiments proches sont regroupés en une
  zone par campus, avec les codes de bâtiment en alias. Les arrêts d'accès restent des points
  de trajet dans Tempo, sans zone.
- **Zones créées par Tempo.**
  - Elles sont actives : la présence reste décidée par HA (#34).
  - Une zone qui chevauche `zone.home` est refusée.
  - Une zone supprimée dans HA alors que son lieu sert encore (résidence, accès, activité) est
    recréée.
  - `zone.home` n'est jamais modifiée par Tempo.
- **Échéances Moodle** (décision du 21/12, qui remplace celle du 19/12, « tâches écrites par
  moodlebox »). Une remise est une tâche, hors de Tempo ; moodlebox la montre dans HA
  (moodlebox#1) ; l'utilisateur demande à Lia du temps pour un devoir, et Lia crée la tâche
  dans Tempo (§2). Le réglage `deadline_calendars` est retiré depuis la 0.24.0.
- **Moodle pour les assistants** (moodlebox#2). moodlebox est le seul service Moodle : il offre
  ses outils de lecture à Lia et à claude.ai, et le dépôt de devoir à claude.ai seulement.
  moodle-mcp est arrêté depuis le 19/12 (fuite du jeton).

**Conséquences.**
- Le worker n'appelle plus rien au-dehors ; `icalendar` reste pour les flux publiés
  (`api/calendar_feed.py`). Code à supprimer à l'étape 5 : le choix des zones de l'intégration
  et son `_in_zones`.
- Ordre de déploiement : la pile d'infrastructure d'abord, puis l'image et l'intégration de
  même version. Une route n'est retirée qu'une version après le dernier appelant.

**Étapes.** Faites : les tests de l'intégration sur HA 2026.12 (Python 3.14) et le minimum de
`hacs.json` relevé (étape 1, 0.23.0) ; la bascule des agendas (étape 3, 0.24.0) ; le retrait
de l'import iCal, de `/v1/ics` et de l'appel sortant du worker (étape 4, issue #62) ; les
échéances Moodle hors de Tempo (étape 8). L'étape 2, le mode fantôme, a été retirée le 21/12.
Restent, sous leur numéro :

5. Zones lues : toutes les zones stockées et `in_zones` de HA. Une seule fonction lie une zone
   à son lieu. La règle de l'arrêt MOTIS d'un lieu déplacé est à trancher ici (§12).
6. Zones écrites : boîte d'envoi, état « en cours », recréation d'une zone retirée encore
   utilisée, refus de `zone.home` et des chevauchements de la maison.
7. Export des lieux utiles : un compte à blanc, puis les zones de campus avec les bâtiments en
   alias.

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
- **Retenue : une refonte par les règles.** La charte devient la référence ; chaque domaine est
  réécrit pour en découler, et ce qui la contredit est retiré.

**Charte et décisions sur « optimisé ».** Les quinze règles générales de Tempo et les quatre
décisions de l'utilisateur du 23/12 sur ce que « optimisé » veut dire (règles 5 et 6) sont
énoncées au §2, « Règles générales », et nulle part ailleurs ; leur ordre a été choisi par
l'utilisateur le 27/12 sur des plans mesurés (issue #60).

**Conséquences connues.**
- « Le même plan pour la même demande » reste ouvert (issue #40) : aucun ordre mesuré ne le donne
  sur deux semaines chargées.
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
   #58 passent par lui.
4. Avis et rappels : un avis se ferme quand son sujet disparaît ; rien n'est perdu en silence
   (issue #59).
5. Planification : une formule de stabilité, les blocs bornés à l'horizon, tout manque dit, un
   plan arrêté par le temps dit (issue #60). Les décisions du §2 sur « optimisé » : faites.
6. Retrait du flux iCal hérité (issue #62 ; c'est l'étape 4 du plan des agendas, plus haut).
7. Départ : un trajet suivi a un seul état et une seule notification (issue #61), à juger sur
   de vrais matins avant toute réécriture.

Notes de conception hors dépôt : inventaires de l'audit, registre de ce qui doit être préservé
(22 invariants, 66 décisions datées), règles générales de la planification, options et
contre-analyse.
