# Tempo

Planificateur personnel auto-hébergé, géré **uniquement par la conversation** (texte ou voix)
dans Home Assistant. Le backend (API, worker, PostgreSQL, OR-Tools, MOTIS) tourne dans Docker
Swarm sur un serveur Debian ; l'intégration Home Assistant est dans le dépôt séparé
`tempo-homeassistant` (HACS).

- Produit, règles, architecture, état réel et écarts : [`ARCHITECTURE.md`](ARCHITECTURE.md).
- Règles de développement : [`CLAUDE.md`](CLAUDE.md).

**État** : fonctionnel et testé localement (PostgreSQL réel, MOTIS réel, client HA réel contre
le backend) ; **rien n'est publié ni déployé**. Voir `ARCHITECTURE.md` §12 pour ce qui n'a pas
encore pu être vérifié (LLM réel, Home Assistant réel, HACS, Swarm, sources réelles).

## Contenu du dépôt

| Chemin | Contenu |
|---|---|
| `backend/` | Paquet Python `tempo` (API FastAPI, worker, planificateur, transport, synchronisations), tests, `Dockerfile`. |
| `routing/` | Image MOTIS (`Dockerfile`), configurations `config/brussels.yml` (test) et `config/belgium.yml` (national), `scripts/supervisor.sh` (reconstruction atomique des graphes quand les données ou la configuration changent ; le graphe en service répond pendant l'import). Le géocodage local (`geocoding: true`) sert à la recherche d'adresse. |
| `deploy/` | `stack.yml` (Swarm), `compose.dev.yml` (pile locale), rôles PostgreSQL, sauvegarde et exercice de restauration. |
| `../tempo-homeassistant` | Intégration `custom_components/tempo` (dépôt séparé). |

## Utilisation

Dans Home Assistant, choisir l'agent de conversation **Tempo** dans Assist et parler
normalement. Exemples :

- « Prévois 15 heures de physique avant vendredi » (rien n'est planifié après l'échéance sans
  ton accord).
- « Dentiste jeudi à 14 h au centre-ville » ; « Cinéma samedi soir, 2 h 30, quand ça m'arrange ».
- « Solfège tous les mardis à 19 h jusqu'à fin janvier » ; « Annule celui de la semaine
  prochaine » ; « À partir de février, c'est à 20 h ».
- « J'ai fait 45 minutes de physique » ; « En fait c'était 30 » ; « Session terminée ».
- « Demain je dors chez papa » ; « Je ne suis pas disponible samedi matin » (toutes les
  activités) ; « Pas d'entraînement jeudi » (cette catégorie seulement) ; « Cette semaine,
  plutôt le soir pour le sport » (préférence temporaire, elle expire seule).
- « J'alterne entre chez maman et chez papa chaque vendredi : ce vendredi je vais chez
  papa après les cours » (changement après le dernier cours ; sans cours ce jour-là, Tempo
  demande l'heure) ; « Cette semaine je reste chez maman » (exception) ; « Où je dors la semaine
  prochaine ? ».
- « Ajoute le lieu Chez papa : rue de l'Exemple 12, 7000 Mons » (adresse cherchée dans le géocodeur
  local, à confirmer) ; « Depuis chez maman, on me dépose à l'arrêt de bus du village en
  10 minutes » (point d'accès aux transports) ; « Ne me propose pas de trajet de plus de 2 h 30 ».
- « Comment j'arrive au campus pour 8 h ? » ; « Rappelle-moi 30 min avant le médecin » ;
  « Préviens-moi 60 et 15 minutes avant chaque départ ».
- « Qu'est-ce qui a changé cette nuit ? » ; « Pourquoi la chimie n'est pas planifiée ? » ;
  « Accepte la proposition » ; « Réorganise toute ma semaine » ;
  « J'ai fini mon rapport » (séances restantes retirées) ; « Verrouille mon entraînement ».

Le planning réserve un trajet à partir de l'heure où il faut réellement partir. Pour un bus à
8 h 20 avec cinq minutes de marche jusqu'à l'arrêt, le trajet commence à 8 h 15. Le temps avant
ce départ reste disponible, y compris après un engagement en attendant le retour.

Home Assistant affiche passivement : calendrier `calendar.tempo`, travail restant
`todo.tempo_tasks`, capteurs (prochain événement, prochain départ, état du plan, propositions,
…) et notifications. Il n'y a ni bouton ni formulaire métier. Chaque élément du calendrier
garde son identifiant d'un recalcul à l'autre (séance d'une activité, trajet) ; les séances
passées restent affichées avec leur état (faite, partielle, manquée). Étude, tâches,
entraînements et sorties sont une seule sorte de donnée, l'activité, en un bloc ou en séances ;
la liste du travail restant montre l'étude et les tâches ouvertes.

La conversation passe par Gemini : s'il est indisponible, Tempo le dit et ne modifie rien.
Synchronisations, planification, trajets, rappels et contrôle de départ ne dépendent jamais du
LLM et restent automatiques. Tout ce qui n'est ni fixe, ni commencé, ni verrouillé peut être
replacé, aujourd'hui compris ; verrouillez un élément (« Verrouille mon entraînement ») pour
le garder en place, déverrouillez-le pour le libérer. Donner une heure à une activité
(« Mets la marche jeudi à 15 h ») la fixe à cette heure : elle est verrouillée et ses
conditions restent sans effet jusqu'à son déverrouillage. Un conflit avec un élément verrouillé est
notifié, rien ne bouge. Les propositions du coach (sa nouvelle version d'une séance que vous
avez protégée) sont visibles dans le capteur « Approbations en attente ».

Tempo relie le dernier lieu connu à l'engagement suivant, y compris le lendemain, tant que
votre résidence ou votre lieu prévu ne change pas ; après un changement, le trajet suivant
part de la nouvelle base, sans retour inventé. Pour prévoir un retour ou un séjour, indiquez
le lieu et la période. Pour une activité, cours compris, dites « je rentre par mes propres
moyens » (aucun retour réservé, vous êtes ensuite chez vous), « j'y vais par mes propres
moyens » ou « je pars de chez Léa » (le trajet part de là). Vous pouvez dire
« Privilégie toujours le bus E110 de 7 h 14 », « Jamais le bus 12 pour aller à
l'entraînement », « Cette semaine, plutôt le train », demander vos préférences ou en supprimer
une. Une préférence souple reste enregistrée si un autre départ est nécessaire ; une stricte
qui rend un cours inaccessible est signalée en la nommant.

Pour examiner une demande composée, demandez par exemple « Simule l'annulation de mon
rendez-vous de sport et le déplacement de ma séance de physique ». Tempo enregistre le lot
après la simulation et vous demande votre accord : répondez simplement (« oui, vas-y »,
« non merci ») dans les 15 minutes dans le même fil Assist. Rien n'est appliqué dans la
réponse qui prépare la demande. Plusieurs demandes peuvent attendre en même temps : une
nouvelle demande n'abandonne pas les précédentes, un refus ne concerne que la demande refusée,
et si votre réponse peut viser plusieurs demandes, Tempo demande laquelle.
Vous pouvez confirmer et demander autre chose dans la même phrase (« oui, et ajoute le dentiste
demain ») : la confirmation porte sur la demande en attente, la nouvelle demande suit les règles
habituelles. Si le
planning ou une de ses entrées a changé, demandez un nouvel aperçu. La décision passe par
Gemini : pendant une panne, rien n'est décidé.

Si Tempo demande une précision, répondez dans le même fil. Les opérations préparées et leurs
contraintes restent en brouillon pendant 24 heures après la dernière précision. L'aperçu
regroupe les étapes une fois les réponses obtenues. Pour abandonner le brouillon, dites-le
simplement. Une autre demande peut être traitée pendant ce temps.
Un événement qui bloque une journée entière passe par un aperçu. Vous pouvez préciser les
horaires dans le même fil après l'avoir reçu. Tempo
édite les étapes préparées et calcule un nouvel aperçu. Un lieu se donne par son nom ou un
alias ; si Tempo ne le connaît pas, il vous demande où c'est, vous fait confirmer l'adresse
trouvée et l'enregistre avec ce nom. Le lieu d'un cours est traduit de la même façon à la
synchronisation, chaque salle par son bâtiment, la partie avant le premier point
(« NiDeVinci.Vaughan » : l'alias « NiDeVinci ») : un bâtiment inconnu est demandé une fois, et
le cours est placé à la synchronisation suivante (au plus 30 minutes) après l'ajout de l'alias.
Home Assistant envoie une clé `Idempotency-Key` par tour et réutilise la même clé après une
coupure de la connexion. Les autres clients HTTP peuvent également fournir cette clé.
Mettez à jour le backend avant l'intégration Home Assistant pour que l'API accepte le champ
`user_id` envoyé par Assist.

### Services connectés (API)

Un service de confiance (le coach, par exemple) écrit ses propres éléments par l'API, avec le
jeton d'API (`Authorization: Bearer …`) et les mêmes opérations que la conversation :
`POST /v1/operations/create_event` avec `source` (le nom du service, par exemple `coach`, pas
`ical`) et `external_id` (son identifiant stable de l'élément). Renvoyé avec la même paire,
l'élément est mis à jour (le résultat dit `created`, `updated`, `unchanged` ou `proposed`) ;
`POST /v1/operations/delete_event` avec la même paire le supprime (élément inconnu ou déjà
supprimé : `outcome: "absent"`, sans erreur). Un élément que vous avez verrouillé, modifié,
terminé ou annulé n'est jamais écrasé : une nouvelle version du service devient une proposition
à approuver (la même version renvoyée ne propose rien), une suppression est seulement signalée.
Une activité flexible envoyée sans durée, ou une compétition sans heure de départ (fixe, avec
la fenêtre de son jour : `window_start` `<jour>T00:00`, `window_end` le lendemain `T00:00`),
attend votre confirmation et vous en êtes prévenu. `suggested_day` (une date) et `suggested_time`
(`HH:MM`) donnent le jour et l'heure conseillés (préférences, Tempo peut déplacer la séance),
`after` les identifiants externes des éléments déjà envoyés qu'il ne doit jamais précéder.
Le schéma OpenAPI de l'API, chaque opération avec ses champs, est servi derrière le jeton :
`GET /v1/openapi.json`. Un `Idempotency-Key` rend un envoi sûr à répéter. Le jeton d'API est
commun : qu'un service n'écrive que les éléments de sa source est une convention de confiance,
non vérifiée.

Les e-mails du coach ne sont plus lus par Tempo : le service indépendant **coachbox** (dépôt
séparé `coachbox`, image `ghcr.io/mtx26/coachbox`) lit la boîte e-mail, fait lire chaque
e-mail par Gemini et envoie les séances par cette API (source `coach`, identifiant externe
`<Message-ID>#<n>`). Sa configuration, ses secrets et son exploitation sont dans son README ;
la pile Swarm de Tempo le fait tourner (ci-dessous).

## Développement local

Prérequis : Python 3.13 et [`uv`](https://docs.astral.sh/uv/) ; Docker Desktop pour MOTIS et la
pile de développement (sous Windows, `docker.exe` est dans
`$LOCALAPPDATA/Programs/DockerDesktop/resources/bin`).

```bash
cd backend
uv sync
# PostgreSQL 16 jetable pour les tests (laisser tourner ; affiche TEMPO_TEST_DATABASE_URL)
uv run --no-project --python 3.12 --with pgserver python scripts/dev_postgres.py .pgdata
# Qualité (dans un autre terminal)
uv run ruff format --check . && uv run ruff check . && uv run mypy src tests
TEMPO_TEST_DATABASE_URL=... uv run pytest -q --cov=tempo
```

Variables de test facultatives (sinon les tests concernés sont **ignorés avec leur raison**,
jamais réussis en silence) : `TEMPO_TEST_MOTIS_URL` (MOTIS Bruxelles),
`TEMPO_TEST_MOTIS_BE_URL` (MOTIS national), `TEMPO_TEST_HA_REPO=../../tempo-homeassistant`
(contrat avec le vrai client HA), `TEMPO_TEST_BMC_KEY` (passerelle Belgian Mobility réelle, 3 requêtes).
Le test de redémarrage PostgreSQL utilise `TEMPO_TEST_POSTGRES_CONTAINER` avec un conteneur
Docker jetable nommé `tempo-audit-…`, publié sur un port local fixe. Il redémarre ce conteneur.

Si `dev_postgres.py` expire après un arrêt brutal, PostgreSQL démarre souvent quand même sur le
port affiché (voir `.pgdata/log`).

Intégration Home Assistant (Linux ou WSL uniquement) : voir le README de `tempo-homeassistant`
(`uv sync && uv run pytest && uv run mypy && uv run ruff check .`).

### Analyse statique et agents de développement

```bash
# Depuis la racine : complexité (radon, complexipy), duplication (jscpd via npx), code mort
# (vulture), dépendances (deptry), contrats d'import (import-linter), couplage, points chauds.
uv run --project backend --group analysis python .claude/skills/metrics/scripts/metrics.py --label avant-x
# Après modification ; --coverage ajoute pytest avec couverture des branches.
uv run --project backend --group analysis python .claude/skills/metrics/scripts/metrics.py --compare avant-x
```

Les résultats sont écrits dans `.analysis/<libellé>/` (ignoré par Git). Les contrats d'import
(`[tool.importlinter]` de `backend/pyproject.toml`) transcrivent ARCHITECTURE.md §3 :
`cd backend && uv run --group analysis lint-imports`.

Claude Code charge les agents spécialisés de `.claude/agents/`, les skills de
`.claude/skills/` (`/audit`, `/design-architecture`, `/refactor`, `/validate`, `/metrics`, etc.)
et les hooks de `.claude/settings.json` : Ruff après chaque édition Python du backend, Ruff et
mypy en fin de tour, actualisation du graphe Graphify en arrière-plan. Les règles communes à
Claude Code et Codex sont dans [AGENTS.md](AGENTS.md). Le plugin
[Superpowers](https://github.com/obra/superpowers), installé par utilisateur pour Claude Code et
Copilot, fournit les workflows de brainstorming, de planification, de TDD et de débogage : specs
et plans dans `docs/superpowers/`, fichiers de travail dans `.superpowers/` (ignoré par Git).

### MOTIS local

```bash
export PATH="$LOCALAPPDATA/Programs/DockerDesktop/resources/bin:$PATH"
export TEMPO_BMC_PARTNER_KEY="$(cat deploy/secrets/tempo_bmc_partner_key)"  # clé obligatoire
(cd backend && uv run python -m tempo.transport.gtfs_update ../routing/data/brussels brussels)  # ou belgium
docker build -t tempo-routing:v2.11.4 routing
W="$(cygpath -w "$PWD/routing")"
V="$(cat routing/data/brussels/READY)"
MSYS_NO_PATHCONV=1 docker run --rm --memory 6g \
  -v "$W\data\brussels\snapshots\$V:/input:ro" -v "$W\config\brussels.yml:/config/config.yml:ro" \
  -v tempo-routing-brussels:/data tempo-routing:v2.11.4 import -c /config/config.yml -d /data/brussels
MSYS_NO_PATHCONV=1 docker run -d --name tempo-motis-brussels --memory 4g \
  -p 127.0.0.1:18080:8080 -v tempo-routing-brussels:/data tempo-routing:v2.11.4 server -d /data/brussels
```

Les données expirent (le GTFS STIB du 23/11/2026 est valable jusqu'au 20/12/2026) : relancer
`gtfs_update` (le même outil que la mise à jour nocturne de production : ETag, validation,
remplacement atomique) puis l'import ; hors fenêtre, MOTIS répond 400 : les trajets concernés
sont impossibles, avec cette cause, et le plan est publié (une erreur propre à une requête, 4xx ou
réponse mal formée, n'est pas une panne ; seuls la sonde, une connexion ou un délai en échec et
une réponse 5xx arrêtent le calcul et gardent l'ancien planning). Pour le national, `config/belgium.yml` lit le temps réel via le relais
(`python -m tempo.transport.rt_relay`, port 8090, à ne jamais publier : il consomme le quota du
portail).

Le relais rejette les messages TripUpdates âgés de plus de 90 s et les alertes âgées de plus
de 10 min. Un en-tête récent permet de relayer les entités sans horodatage individuel
et les annulations. Les prévisions datées expirées sont filtrées. Le worker actualise
les itinéraires natifs proches et distingue les horaires et quais théoriques des
prévisions dans iCal et Home Assistant. Une recherche d'itinéraire interroge
MOTIS (`POST /api/v6/plan`) sur toute sa fenêtre, ou seulement pour les premiers trajets
quand l'objectif suit le sens de recherche. Une réponse native vide avant la borne entraîne
une seule requête de toute la fenêtre. Il n'y a jamais de pagination.
Les lieux et alias enregistrés sont recherchés avant le géocodeur local.
L'identifiant de l'arrêt confirmé sert directement au routage ; pour un point d'accès, le
transport part de ses quais ou y arrive. Un homonyme demande une clarification.

Le fuzz de la chaîne de trajets (`benchmarks/chain_fuzz.py`, ARCHITECTURE.md §12) rejoue les
tirages de `tests/test_chain_fuzz.py` sur plus de graines, en parallèle, sans base ni MOTIS :
`uv run python -m benchmarks.chain_fuzz` (4000 graines étendues, 3000 variantes et les 550 du
test ; `--extended N`, `--variants N`, `--processes N`, `--timeout S` par graine, `--slice N`
pour l'avancement, `--seeds variants:542,extended:156`). Il signale au fil de l'eau tout plan
invalide, toute ancre répétée, tout plan complet invalide sans position inconnue et toute
graine qui dépasse le délai ; une graine sans solution sous la charge est rejouée seule.

Le banc de rejeu du planificateur (`benchmarks/replay_bench.py`, ARCHITECTURE.md §12) se lance
depuis `backend/` et exécute `replan` comme en production. Il utilise une base jetable du
serveur PostgreSQL de test et des réponses MOTIS enregistrées, gardées hors dépôt :

```bash
export TEMPO_BENCH_REPLAY_DIR=<dossier des journeys-*.json> TEMPO_TEST_DATABASE_URL=<serveur de test>
uv run python -m benchmarks.replay_bench --seeds 0 --families tolerance,perturbation --runs 1  # essai
uv run python -m benchmarks.replay_bench                  # passe complète : 30 et 20 s, 2 exécutions
uv run python -m benchmarks.replay_bench --reference      # référence : 120 s par résolution
uv run python -m benchmarks.replay_bench --summarize <résultats.jsonl>
```

Les mesures sont écrites dans le dossier des données : JSONL par planification et synthèse
texte à côté. `--out` choisit le fichier JSONL, `--workers` règle CP-SAT. Le banc mesure
`planning.planner.plan` : il lit les profils de trajet rejoués, construits avant le chronomètre
comme la nuit, et son budget couvre tout le calcul ; chaque ligne note aussi le temps passé
dans ses tables de trajets et dans CP-SAT. La famille `fenetres-larges` donne à chaque activité
flexible tout l'horizon.

### Pile de développement

```bash
python deploy/make_dev_secrets.py              # secrets dans deploy/secrets/ (ignoré par Git)
docker compose -f deploy/compose.dev.yml up -d # postgres -> migrate -> api (127.0.0.1:18000), relais, MOTIS (127.0.0.1:18081)
```

### Recette Home Assistant réelle

Vrai Home Assistant jetable (jamais votre instance) relié à la pile de développement : flux de
configuration, entités, conversation Assist, GPS du téléphone, liste de tâches.

```bash
export PATH="$LOCALAPPDATA/Programs/DockerDesktop/resources/bin:$PATH"
docker build -t tempo-backend:dev backend
docker compose -f deploy/compose.dev.yml up -d postgres migrate api
CFG=/tmp/tempo-ha && mkdir -p $CFG/custom_components/tempo
cp -r ../tempo-homeassistant/custom_components/tempo/. $CFG/custom_components/tempo/
printf 'default_config:\n' > $CFG/configuration.yaml
MSYS_NO_PATHCONV=1 docker run -d --name tempo-ha-e2e --network tempo-dev_front \
  -p 127.0.0.1:18123:8123 -v "$(cygpath -w $CFG):/config" ghcr.io/home-assistant/home-assistant:2026.11.2
cd backend && uv run python scripts/ha_e2e.py ../deploy/secrets/tempo_api_token  # 15 contrôles
```

Scénario de recette sur la pile complète (`docker compose ... up -d`, MOTIS national) :
stabilité, déplacement minimal, trajets réels, conflit d'un bloc verrouillé notifié puis levé
par déverrouillage, plan partiel expliqué, trajet direct entre activités, localisation (14 contrôles ;
données de développement uniquement) :
`cd backend && uv run python scripts/live_scenario.py ../deploy/secrets/tempo_api_token`.

## Configuration

Toute la configuration passe par des secrets Docker (`/run/secrets/<nom>`) ou des variables
`TEMPO_*` ; aucun secret dans Git ni dans les journaux.

| Paramètre | Service | Rôle |
|---|---|---|
| `tempo_api_token` (secret) | api | Jeton de service saisi dans Home Assistant : `python -c "import secrets; print(secrets.token_urlsafe(32))"`. |
| `tempo_calendar_token` (secret) | api | Jeton du flux iCalendar en lecture seule `/calendar/<jeton>.ics` (agenda du téléphone) ; distinct de `tempo_api_token`. Sans lui, pas de flux. |
| `tempo_database_url` (secret) | migrate, api, worker | `postgresql+psycopg://<rôle>:<mdp>@postgres:5432/tempo`, un seul rôle propriétaire du schéma ; la pile Swarm y monte le secret `tempo_owner_database_url`. |
| `TEMPO_VERTEX_PROJECT_ID`, secret `tempo_gcp_credentials`, `TEMPO_LLM_MODEL` (`gemini-3.5-flash-lite` par défaut, remplaçable depuis Home Assistant : réglages de l'intégration), `TEMPO_VERTEX_REGION` (`global` par défaut) | api | LLM de l'assistant conversationnel : Gemini sur Google Cloud Vertex AI. Projet Google Cloud (API Vertex AI / Agent Platform activée) et clé JSON d'un compte de service ayant le rôle Vertex AI User ; le modèle doit être accessible au projet. Sans projet ou sans clé, la conversation annonce que Gemini est indisponible. La pile Swarm passe aussi le projet et la clé à coachbox. Chaque appel journalise une ligne `llm usage` (usage, modèle, latence, jetons d'entrée dont servis par le cache implicite, de sortie, de réflexion), jamais le contenu. |
| `TEMPO_MOTIS_URL` | api, worker | `http://routing:8080`. |
| `TEMPO_RT_RELAY_URL` | api | URL interne facultative du relais pour les diagnostics, `http://tempo-rt-relay:8090` dans les piles fournies. |
| `TEMPO_TIMEZONE` | api, worker | `Europe/Brussels` par défaut. |
| `tempo_ics_url` (secret) | worker | URL iCal de l'université (contient souvent un jeton personnel). |
| `COACHBOX_VERSION`, `COACHBOX_IMAP_HOST`, `COACHBOX_IMAP_USER`, `COACHBOX_SENDER`, `COACHBOX_AUTHSERV_ID`, `COACHBOX_SINCE`, secret `coachbox_imap_password` | coachbox | Service des e-mails du coach (README de coachbox) : version de son image, boîte IMAP lue en lecture seule, adresse exacte du coach, serveur de réception dont seul le verdict DMARC/DKIM est cru (premier mot de son en-tête `Authentication-Results`, ex. `mx.google.com`), date-heure ISO 8601 avec fuseau avant laquelle aucun e-mail envoyé n'est lu (obligatoire dans la pile : l'heure du déploiement de Tempo sans e-mails, « Passage à coachbox » ; une valeur vide empêche coachbox de démarrer), mot de passe d'application de la boîte. La pile lui donne aussi `COACHBOX_TEMPO_URL` (`http://api:8000`), `tempo_api_token` monté comme `coachbox_tempo_token`, `TEMPO_VERTEX_PROJECT_ID` et `tempo_gcp_credentials` monté comme `coachbox_gcp_credentials`. |
| `tempo_bmc_partner_key` (secret, **obligatoire**) | relais / mise à jour des données | Clé Belgian Mobility Standard (data.belgianmobility.io), envoyée uniquement à `api-management-opendata-production.azure-api.net` dans l'en-tête `bmc-partner-key` : horaires statiques et temps réel SNCB, TEC et De Lijn (trajets chaque minute, alertes toutes les 5 min, 43 % du quota de 12 000/jour). Sans clé, le relais refuse de démarrer et la mise à jour s'arrête avec un message explicite ; une clé refusée (401/403) est signalée comme telle. État et pause éventuelle après un 429 : `GET /health` du relais (`paused_until`, `requests_last_24h`, `last_error`). |

Côté Home Assistant (intégration) : URL interne du backend, jeton, `device_tracker` du
téléphone, service `notify` facultatif, modèle d'IA, adresse publique de l'agenda. Le reste
(lieux, résidences, conditions d'horaire, préférences, rappels) se dit à l'assistant ; les
coordonnées d'un lieu sont fournies par l'utilisateur, jamais devinées.

### Observabilité

- Uptime Kuma peut vérifier `GET /health`. `GET /v1/diagnostics`, protégé par le jeton API,
  rassemble les connexions, la taille et les attentes de verrous PostgreSQL, les derniers
  jobs et leur dernier succès, la replanification en attente et le dernier signal du worker.
  MOTIS et le relais exposent séparément leur joignabilité et leur état opérationnel.
  Le relais publie par flux les compteurs d'entités fraîches, périmées ou sans horodatage.
- Les journaux Docker indiquent la latence et le résultat de l'API, de MOTIS et de Gemini,
  ainsi que les imports GTFS, les basculements de graphe et les rapprochements GTFS-RT.
  Glances et Docker fournissent le CPU, la mémoire et l'espace libre. Tempo utilise le cache
  MOTIS limité à un calcul de planning pour éviter la réutilisation entre deux relevés.

## Déploiement Swarm (Portainer)

Déploiement manuel par l'utilisateur via Portainer sur le serveur Debian (Swarm). La pile
`deploy/stack.yml` est autonome : images GHCR, aucun fichier du dépôt à monter.

1. **Images** (CI `.github/workflows/ci.yml`) : tests à chaque push et pull request ; si ils
   passent, publication automatique sur GHCR de `ghcr.io/mtx26/tempo-backend` et
   `tempo-routing` (MOTIS v2.11.4 + `routing/config/belgium.yml`) : `latest` et `sha-<court>`
   à chaque push sur `main`, `X.Y.Z` pour une étiquette `vX.Y.Z` (version à figer dans
   `TEMPO_VERSION`). PostgreSQL et sa sauvegarde utilisent l'image officielle
   `postgres:16.16-alpine3.24`, version exacte testée, épinglée aussi par empreinte dans la pile. Images publiques : aucun registre
   à déclarer dans Portainer.
2. **Serveur** : MOTIS et la mise à jour des données tournent sur le nœud manager (volume
   local partagé) ; prévoir ~8 Go de RAM libres (MOTIS : 6 Go max).
3. **Accès de Home Assistant** : Home Assistant tourne en conteneur avec le réseau `host` ;
   `api` publie donc un seul port sur le nœud, `TEMPO_API_PORT` (défaut `18000`, mode `host`).
   L'intégration utilise `http://<IP du serveur>:18000` ; jeton obligatoire. Ne pas ouvrir
   ce port sur Internet (box/pare-feu) : aucune limite d'essais côté Tempo.
4. **Secrets** : `python deploy/make_swarm_secrets.py` écrit les 8 fichiers dans
   `deploy/secrets/swarm/` (ignoré par git ; mot de passe, URL de base et jetons générés une
   fois, clés validées recopiées), puis `sh deploy/push_secrets.sh <hôte ssh>` les crée sur le
   serveur par l'entrée standard de SSH (aucune valeur affichée ; secrets existants gardés) :
   `tempo_owner_db_password`, `tempo_owner_database_url`, `tempo_api_token`,
   `tempo_calendar_token`, `tempo_ics_url`, `tempo_bmc_partner_key`, `tempo_gcp_credentials`
   et `coachbox_imap_password` (mot de passe de la boîte lue par coachbox ; à mettre d'abord dans
   `deploy/secrets/` sous ce nom). Un seul rôle PostgreSQL, `tempo_owner`, propriétaire du
   schéma : `migrate`, `api` et `worker` reçoivent `tempo_owner_database_url` sous le nom
   `tempo_database_url`. Ce rôle est superutilisateur dans l'image officielle (choix assumé,
   décision 13 : usage personnel, base jamais publiée).
5. **Pile** : *Stacks > Add stack*, nom `tempo`, *Web editor* = contenu de `deploy/stack.yml`,
   *Environment variables* (valeurs dans `deploy/.env`, ignoré par git) : `TEMPO_VERSION`
   (`0.1.0`), `TEMPO_VERTEX_PROJECT_ID`, `COACHBOX_VERSION`, `COACHBOX_IMAP_HOST`,
   `COACHBOX_IMAP_USER`, `COACHBOX_SENDER`, `COACHBOX_AUTHSERV_ID`, `COACHBOX_SINCE` ; facultatif
   `TEMPO_REGISTRY` (défaut `ghcr.io/mtx26`), `TEMPO_API_PORT` (défaut `18000`). Une valeur manquante bloque
   le déploiement avec son nom. *Deploy the stack*.
6. **Premier démarrage** : `migrate` crée le schéma ;
   `routing-update` télécharge les GTFS et OSM (~1 Go), puis `routing` importe le graphe
   (~4 min ; santé « starting » jusque-là). Vérifier : `tempo_api` sain, `tempo_rt-relay`
   `/health` sans `last_error`.
7. **Home Assistant** : HACS, dépôt personnalisé `https://github.com/mtx26/tempo-homeassistant`
   (catégorie Intégration), télécharger « Tempo », redémarrer, ajouter l'intégration Tempo : URL `http://<IP du serveur>:18000`, jeton =
   `deploy/secrets/swarm/tempo_api_token`, « Vérifier le SSL » décoché (réseau interne),
   puis le `device_tracker` du téléphone.
8. **Mettre à jour** : sauvegarde, nouvelle étiquette `vX.Y.Z`, puis *Update the stack* avec
   `TEMPO_VERSION` (stop-first, retour arrière automatique en cas d'échec du démarrage).
   **Retour arrière vers une version au schéma plus ancien** : d'abord descendre le schéma avec
   l'image **récente** (seule à connaître ses migrations), puis remettre l'ancienne version :
   `docker run --rm --network <réseau backend> -e TEMPO_DATABASE_URL=<URL propriétaire>
   ghcr.io/mtx26/tempo-backend:<récente> python -m tempo.db downgrade <révision>` (0.6.x :
   `0007`). La descente garde les données que l'ancien schéma peut contenir (0008 : fenêtres
   d'étude rattachées à la première résidence, heure de changement remise à 12:00 si aucune
   n'était donnée ; perdus : indisponibilités propres à une autre catégorie que l'étude, séances
   `indoor` ; 0012 : lieux prévus, accès temporaires, présences aux cours, refus
   du jour et demande de recalcul réécrits dans leurs réglages JSON, instants dans le fuseau
   `TEMPO_TIMEZONE`, Europe/Brussels par défaut ; 0013 : plan publié réécrit dans
   `study_block`, `activity.planned_start_at` et les trajets de la version active, instants des
   trajets en UTC, `flexible_slots` recalculé par l'ancien code, seuls les trajets non routés
   d'une tentative rejetée ; 0015 : propriétaire, fil et échéance des demandes réécrits dans
   `proposal.details` ; 0017 : `activity.rest_days` rétablie à 0 ; 0018 : rien ne revient,
   les propositions automatiques rendues obsolètes le restent) ; sinon, restaurer la
   sauvegarde prise avant la mise à jour. La montée vers 0014 change une fois l'identifiant des
   trajets dans les agendas abonnés (`travel:<version>:<rang>` devient l'identifiant stable du
   trajet) ; les propositions en attente restent valables. La montée vers 0018 efface la
   récupération (`rest_days`) des activités, des préférences d'entraînement et des séries. La
   montée vers 0019 rend obsolètes les propositions de déplacement et de déverrouillage du
   planificateur encore en attente (historique gardé) et retire `allow_today` des demandes
   conversationnelles en attente ; après une descente sous 0019, l'ancien code ne repropose pas
   ces mêmes propositions (clé de déduplication unique). La montée vers 0020 retire
   `preferred_block_minutes` des préférences d'étude (la durée préférée d'une séance est sa
   durée maximale) ; la descente le rétablit égal à `max_block_minutes` quand celui-ci est
   enregistré ; une demande conversationnelle encore en attente qui le contient échoue
   proprement au rejeu (« préférences d'étude inconnues »). La montée vers 0021 supprime le type d'échéance (`target_kind` : une seule sorte
   d'échéance, jamais dépassée sans accord) et les priorités (`priority` des tâches, des
   activités et des modèles de séries) ; la descente les rétablit à leurs valeurs par défaut
   (`soft`, 2), les valeurs d'avant sont perdues. Une demande conversationnelle encore en
   attente qui contient `priority` ou `hard_deadline` échoue proprement au rejeu (« arguments
   invalides »). La montée vers 0024 supprime le réglage `training_preferences` (jours sans
   cours, moment de la journée, obscurité) et les préférences temporaires d'entraînement ; les
   préférences temporaires de transport et d'heures d'activité restent. La descente ne les
   rétablit pas (l'ancien code lit les valeurs par défaut). Une demande conversationnelle
   encore en attente qui contient `training_preferences` échoue proprement au rejeu
   (« arguments invalides »). La montée vers 0025 remplace les fenêtres d'étude et de
   catégorie (qui deviennent des préférences), les exceptions de disponibilité, le réglage
   `activity_hours` (la nuit, condition évitée stricte ; réduite là où une fenêtre ou un temps
   en plus la dépassait) et ses valeurs temporaires, le jour conseillé, l'heure préférée et
   l'ordre du coach par la table des conditions `slot` (ARCHITECTURE.md §5), et crée les
   conditions de lumière du jour des entraînements dehors (fuseau `TEMPO_TIMEZONE`,
   Europe/Brussels par défaut ; les temps en plus et heures temporaires des jours passés,
   déjà ignorés, ne sont pas repris). La descente rétablit fenêtres, exceptions (sans la
   raison d'un temps en plus), jours conseillés, heures préférées, ordre du coach et heures
   d'activité quand la nuit a gardé sa forme simple ; le reste (lumière du jour, nuit réduite
   ou temporaire, autres formes) est perdu. Une demande conversationnelle encore en attente
   qui contient une ancienne opération de disponibilité, `activity_hours` ou
   `preferred_start` échoue proprement au rejeu (« opération inconnue » ou « arguments
   invalides »). La montée vers 0026 fait des préférences de transport (permanentes et
   temporaires, réglages `transport_preferences` et `temporary_preferences`) des conditions
   de trajet de la même table (son nom en note, une heure d'embarquement devenant la fenêtre
   ±15 min, un lieu par son identifiant ; une préférence temporaire qui en remplaçait ou
   désactivait une autre découpe les plages de celle-ci ; une temporaire entièrement passée
   est ignorée) ; une préférence dont aucun lieu ne porte le nom, jamais appliquée, est
   abandonnée et consignée dans le journal. La descente
   rétablit les deux réglages pour les conditions qu'ils peuvent contenir ; les autres
   (évitées, d'une activité, jours de semaine, étape, heures de départ ou d'arrivée) sont
   perdues et consignées. Une demande conversationnelle encore en attente qui contient
   `transport_preferences` ou `period_start` échoue proprement au rejeu (« arguments
   invalides »). La montée vers 0027 fait de chaque tâche (`study_task`) l'activité du même
   identifiant (catégorie `study` ou `task`, son estimation comme durée, la fin locale du jour
   d'échéance, découpée en séances de 30 à 90 min si elle était fractionnable — les bornes des
   anciennes préférences d'étude si elles étaient changées —, `done` si archivée), d'un
   objectif récurrent une série dont chaque occurrence dure sa période (la période courante
   garde l'identifiant, les périodes passées ou à venir qui ont du travail ou des séances en
   ont une aussi) ; les séances d'étude et les placements deviennent des séances de leur
   activité (même identifiant), l'activité de séance d'une tâche située ou non fractionnable
   disparaît au profit d'une séance de la tâche (ancres et rappels réécrits) ; le journal de
   travail pointe vers l'activité ; le réglage `study_preferences` devient
   `session_preferences` (clé `min_gap_same_activity_minutes`). La descente reconstruit les
   tâches, les séances d'étude et les activités de séance (avec l'identifiant de leur séance) ;
   les occurrences des objectifs et les conditions des tâches sont perdues. Une demande
   conversationnelle en attente qui contient `create_task`, `update_task` ou `list_tasks`
   échoue proprement au rejeu (« opération inconnue »). La montée vers 0028 fait de chaque
   cours iCal (`fixed_event`) l'activité fixe du même identifiant (source `ical`, lieu traduit
   par les alias existants, sans garder le texte, annulée s'il avait disparu du flux, « retard toléré » tiré de la réponse
   `exam_answers` ou du titre) ; la présence déclarée, les synchronisations (nom du flux), les
   rappels, ancres de trajets, résumés de calcul, propositions et clés de notification
   suivent (`event:<id>` devient `activity:<id>`, l'argument `event_id` de `set_exam` et
   `set_class_attendance` devient `activity_id`) ; une exception d'occurrence de série devient
   l'état de la ligne de l'occurrence (créée si elle n'était pas matérialisée). Les tables
   `fixed_event`, `calendar_source`, `recurrence_exception` et le réglage `exam_answers`
   disparaissent. La descente les reconstruit (flux réidentifié par son nom, statut
   `confirmed`, instants `updated_at` et `deleted_at` de la descente, seule l'heure déplacée
   d'une occurrence dans ses `overrides`, comme lieu d'un cours le nom de son lieu : le texte
   d'origine est perdu). La montée vers 0029 remplace `activity.remote` par
   `travel_to`, `travel_back` (vrais par défaut) et `depart_place_id` : une activité `remote`
   n'a plus ni aller ni retour (équivalence inexacte, décidée : l'utilisateur est désormais sur
   place pendant l'activité puis à sa base, là où `remote` la laissait hors de la chaîne), y
   compris dans les gabarits de série et les propositions (arguments et résultats des étapes).
   La descente rétablit `remote` (ni aller ni retour) ; le lieu de départ est perdu.
   La montée vers 0031 (Tempo ne lit plus les e-mails) rend obsolètes les propositions d'un
   plan dont la semaine était à préciser et du contenu d'un e-mail interprété encore en attente
   (historique gardé), résout leurs questions et retire le job `training_mail` et les e-mails
   déjà lus (`training_mail_seen`) ; les séances déjà importées gardent leur source
   (`coach_plan`, `email`, `email_llm`) et un changement du coach en attente sur une séance
   protégée reste à décider. La descente ne rétablit rien (l'ancien worker relirait ses
   14 jours d'e-mails, sans doublon). La montée vers 0032 retire la borne haute de 240 min
   d'une durée d'accès (aucune donnée ne change) ; la descente ramène à 240 min une durée
   plus longue. La montée vers 0033 ajoute les 26 bâtiments de l'UMONS comme lieux, leur
   code de bâtiment en alias (« NiDeVinci »…) : un lieu qui nommait déjà un bâtiment (par son
   nom, un alias ou un alias de salle comme « nidevinci.vaughan »), en porte l'identifiant ou
   se trouve à ses coordonnées reçoit le code au lieu d'un doublon, rien n'est écrasé ; tous
   les alias de salle (avec un point) sont supprimés. La descente retire les bâtiments ajoutés
   restés tels quels et utilisés nulle part ; les codes donnés aux lieux existants restent,
   les alias de salle sont perdus (ARCHITECTURE.md §12, « Lot du 04/12, point 3 »).
9. **Agenda du téléphone** (facultatif) : publier uniquement le chemin `/calendar/` par un
   tunnel Cloudflare (*Zero Trust > Networks > Tunnels > Public Hostname* : chemin
   `^/calendar/`, service `http://localhost:18000`, sans application Cloudflare Access sur
   ce nom d'hôte car un agenda ne peut pas s'y authentifier), puis s'abonner sur l'iPhone à
   `https://<hôte>/calendar/<tempo_calendar_token>.ics` (*Réglages > Calendrier > Comptes >
   Ajouter un compte > Autre > Ajouter un calendrier avec abonnement*). L'URL est le secret :
   la régénérer = nouveau secret et nouvel abonnement.
10. **Changer de jeton d'API** : un seul jeton est accepté. Créer le nouveau secret, le monter
   comme `tempo_api_token` dans `api` et comme `coachbox_tempo_token` dans `coachbox` (*Update
   the stack*), puis le saisir dans Home Assistant (réauthentification) ; l'ancien cesse
   aussitôt de fonctionner.
11. **Passage d'une pile à deux rôles** (image `tempo-postgres`, rôle applicatif `tempo_app`) :
   faire une sauvegarde, puis *Update the stack* avec le nouveau `deploy/stack.yml` et la
   nouvelle `TEMPO_VERSION`. Rien d'autre n'est requis : le volume `pgdata` est repris tel quel
   par `postgres:16.16-alpine3.24` (base de l'ancienne image, même PostgreSQL 16 et même bibliothèque
   C, donc mêmes collations), le passage lui-même ne migre aucune donnée (enchaîné à
   l'étape 12 avec la nouvelle `TEMPO_VERSION`, `migrate` monte en revanche de 0017 à la
   dernière révision, 0033, migrations de données comprises : d'où la sauvegarde), et
   `migrate`, `api` et `worker` se connectent avec le rôle propriétaire par le secret existant
   `tempo_owner_database_url`. Après vérification (`tempo_api` sain, sauvegarde du jour
   « backup ok »), les secrets `tempo_app_db_password` et `tempo_database_url` ne servent plus
   (`docker secret rm tempo_app_db_password tempo_database_url`) ; le rôle `tempo_app` peut
   rester, inutilisé, ou être supprimé :
   `docker exec -i <conteneur postgres> psql -U tempo_owner -d tempo -c 'REASSIGN OWNED BY tempo_app TO tempo_owner' -c 'DROP OWNED BY tempo_app' -c 'DROP ROLE tempo_app'`
   (le rôle ne possède aucun objet : seules ses permissions disparaissent). Tant que ce nettoyage
   n'est pas fait, l'ancienne pile reste utilisable pour un retour arrière.
12. **Passage à coachbox** (Tempo ne lit plus les e-mails du coach) : Tempo d'abord, coachbox
   ensuite, pour que coachbox ne parle jamais à une API qui ignore les sources (un refus n'est
   renvoyé qu'au changement suivant de la séance). Faire une sauvegarde. La production tourne
   encore sur la pile de `main` (deux rôles, `grant-runtime` dans `migrate`, migration 0017) :
   enchaîner d'abord l'étape 11 avec le `deploy/stack.yml` d'avant M2 (commit `921a7cc` :
   `git show 921a7cc:deploy/stack.yml`) et la nouvelle `TEMPO_VERSION`, puis la suite de cette
   étape. Ce déploiement est celui de Tempo sans e-mails : `migrate` monte en 0031 (ou au-delà)
   et le worker ne lit plus la boîte (il ignore les anciennes variables `TEMPO_TRAINING_*` et
   le secret `tempo_training_imap_password`). Noter l'heure de ce déploiement, fuseau compris.
   Une fois `tempo_api` sain, créer le secret `coachbox_imap_password` (le même mot de passe :
   renommer `deploy/secrets/tempo_training_imap_password`, puis `make_swarm_secrets.py` et
   `push_secrets.sh`), puis *Update the stack* avec le nouveau `deploy/stack.yml` et les
   variables `COACHBOX_*` (les valeurs des anciennes `TEMPO_TRAINING_IMAP_HOST`,
   `TEMPO_TRAINING_IMAP_USER`, `TEMPO_TRAINING_ALLOWED_SENDER` et `TEMPO_TRAINING_AUTHSERV_ID`),
   dont `COACHBOX_SINCE` à l'heure notée (ISO 8601 avec fuseau, ex.
   `2026-12-04T10:00:00+01:00`), les quatre variables `TEMPO_TRAINING_*` retirées. coachbox ne
   lit jamais les e-mails envoyés avant cette heure, déjà importés par Tempo (sources
   `coach_plan`, `email`) : aucun doublon. Le réglage peut rester : au bout de 14 jours, il
   n'écarte plus rien. Le secret `tempo_training_imap_password` ne sert plus
   (`docker secret rm tempo_training_imap_password`). L'ancien Tempo lisait la boîte toutes
   les 30 minutes : un e-mail du coach arrivé dans la demi-heure avant le déploiement de
   Tempo peut n'avoir été lu par aucun des deux ; vérifier la boîte et, au besoin, en donner
   les séances dans la conversation. Les séances importées avant restent dans l'historique ;
   le coach ne les met plus à jour : une correction ou une annulation du coach envoyée après
   la bascule sur l'une d'elles (sources `coach_plan`, `email`) crée une séance `coach` en
   double ou n'annule rien ; la nettoyer à la main dans la conversation.

Exploitation :
- Santé du relais GTFS-RT : `GET /health` rapporte par flux son état, la validation
  du dernier message analysé, le dernier succès, l'âge des données, la latence et les
  erreurs consécutives. Les compteurs de trajets et d'alertes décrivent le dernier message
  accepté par le relais. Une copie périmée reste visible dans le diagnostic et n'est plus servie.
- Mise à jour routage : `READY` désigne un lot sous `snapshots/`. Le superviseur vérifie le
  démarrage du candidat sur un port de boucle locale, le jeu d'arrêts attendu et un trajet de
  référence. Le graphe précédent reste disponible dans le volume `routing-data` pour une
  restauration. Le journal `import-<version>.log` contient la cause d'un échec.
- Profils de trajet (job `travel_profiles` du worker, table `travel_profile`) : le worker lit la
  version du graphe servi sur `GET /metrics` de MOTIS. En fin de tour, après la
  replanification, les rappels et le contrôle de départ, il complète les profils de l'horizon
  qui manquent. Il y consacre au plus 30 s par tour (`TICK_SECONDS`), et la replanification
  suivante lit ce qui est prêt. Après un nouvel import, les profils de l'ancienne version sont
  supprimés au tour suivant et reconstruits pour la nouvelle ; une paire absente est routée en
  direct. Quand MOTIS ne répond pas, rien n'est supprimé : `job_run` indique
  `RoutingUnavailableError` et le tour suivant attend 15 min. La table est un cache : la vider
  (`TRUNCATE travel_profile`) fait tout reconstruire, et la descente de schéma sous 0015 la
  supprime.
- Santé : health checks `api` et `rt-relay` ; table `job_run` (exposée par `get_sources_status`
  et les capteurs HA).
- Sauvegarde quotidienne (14 jours) dans le volume `backups` ; la copier hors du nœud.
  Exercice mensuel, depuis une copie du dépôt sur le nœud de la tâche `backup` :
  `docker exec -i <conteneur backup> sh -s < deploy/backup/restore_drill.sh` (restaure le
  dernier dump dans une base temporaire, compare les comptes, la supprime).
- La rétention automatique conserve les notifications lues 90 j, les propositions décidées
  180 j, les plans remplacés et les séances de l'étude et des tâches terminées 30 j (le travail
  enregistré reste) et les conversations 7 j. Les activités ne sont jamais purgées
  (historique). Les brouillons de
  conversation sont purgés 7 j après expiration. Aucune purge automatique de `audit_entry`.
- Les purges de rétention et de conversation reprennent indépendamment après un échec.
  Le dernier succès est enregistré avec chaque purge dans `app_setting`.
- Une seule réplique pour `api`, `worker` et `rt-relay`.

## Licences des données

© contributeurs OpenStreetMap (ODbL) ; STIB, SNCB/NMBS, TEC, De Lijn — Open Data via Belgian
Mobility (CC BY 4.0, « Source : <opérateur> – Open Data – <date> »).
