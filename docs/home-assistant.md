# Set up the Home Assistant integration

The Tempo integration shows the plan in Home Assistant, relays Tempo's notifications to the
phone and sends the phone's position to the backend. What it displays and how it behaves is in
the [reference](home-assistant-reference.md).

## Requirements

- **Home Assistant 2026.11.0 or later** (minimum declared in [`hacs.json`](../hacs.json)). The
  configuration forms use `probatio`, Home Assistant's schema library.
- **A running Tempo backend** that Home Assistant reaches over the internal network, and the
  integration's own service token (`tempo_ha_token`). For a server, see the
  [container image contract](container-images.md); for development, the
  [development stack](local-stack.md#development-stack).
- **A phone `device_tracker`** with the attributes `latitude`, `longitude` and `gps_accuracy`.
  Without them, no position is sent.
- **Optionally, the home's notification script** (`script.xxx`) that delivers every
  notification of the home to the phone. A `notify.xxx` service is not accepted. The script:
  - takes the fields `title`, `message`, `sujet` (Tempo sends `tempo`), `urgence` (`info`,
    `important` or `urgent`, chosen by Tempo for each notification) and `data`;
  - passes `data` to the phone unchanged (tags, buttons, `live_update`);
  - may add its own delivery rules (quiet hours, interruption level, group), but must not drop
    or merge notifications: Tempo never sends the same one twice.

### Compatibility

| Home Assistant | Python | Result |
|---|---|---|
| 2026.12.2 | 3.14 | Full test suite passes in CI, with mypy strict and Ruff. |
| 2026.11.0 (minimum) | 3.14 | Full test suite passes (run locally with `pytest-homeassistant==2026.11.0`). |
| 2026.11.2 (local container) | — | Real acceptance run against the development stack (`backend/scripts/ha_e2e.py`). |

To upgrade, follow [Upgrading](operations.md#upgrading).

## Install

### HACS (custom repository)

1. In HACS, open the menu (⋮) and choose **Custom repositories**.
2. Add `https://github.com/mtx26/Tempo` with the category **Integration**.
3. Download **Tempo**, then restart Home Assistant.

HACS installs the integration from the latest GitHub release of the repository
([releasing](releasing.md)).

### Manual

1. Copy [`custom_components/tempo`](../custom_components/tempo) into the `custom_components/`
   folder of your Home Assistant configuration directory.
2. Restart Home Assistant.

## Configure

Go to **Settings → Devices & services → Add integration → Tempo**:

1. **Connection**: the backend's internal URL, the service token, and whether to verify the SSL
   certificate.
   - URL examples: `http://tempo-api:8000`, or `http://<server IP>:18000` when the production
     stack publishes the API port on the node (its `TEMPO_API_PORT`, default 18000).
   - Disable verification only for a self-signed certificate on a trusted network.
2. **Phone location**: the phone's `device_tracker`, used as your real position.
3. **Settings**: the home's notification script (optional), for departure alerts,
   notifications and the questions answered on the phone.

If the backend rejects the token, Home Assistant asks for a new one (reauthentication).

Places, residences, scheduling conditions, preferences, reminders, tasks and events are not
configured here: tell Lia or Claude (see [usage](usage.md)). A place's coordinates come from you
or from a Home Assistant zone; Tempo never guesses them.

## Options

Open the integration and choose **Configure** to change these at any time:

| Option | Effect |
|---|---|
| Phone tracker | The `device_tracker` used as your real position. |
| Polling interval | How often the integration reads the backend. Default 60 s, minimum 30 s, maximum 3600 s. |
| Notification script | The home's notification script (see [Requirements](#requirements)). |
| Page opened by a notification to confirm | The page a tap on a change-to-confirm notification opens: a path starting with `/`, for example `/lovelace/lia` (the dashboard of Lia's card). See [Notifications](home-assistant-reference.md#notifications). |
| Public calendar address | The `https` address of the host that publishes `/calendar/`, without a path. |
| Known places (zones) | The Home Assistant zones that are Tempo's known places (see the [reference](home-assistant-reference.md)). |
| Course calendars | Home Assistant calendars whose events are your classes, for example the university timetable added with Remote Calendar. |
| Other calendars (busy) | Home Assistant calendars whose events are fixed commitments that take time, for example an iCloud calendar. |

A calendar goes in one list only. Tempo's own calendars are not offered.

**Course and busy calendars.**

- The integration reads the ticked calendars inside Home Assistant, from the day before to 67
  days ahead, at most every 5 minutes, and sends their events to Tempo (`PUT /v1/calendars`)
  when they change, and at least once a day. It sends the title, times, place and identity of
  each event, never its description.
- An all-day event is shown in Tempo, never busy time.
- A calendar Home Assistant cannot read is sent as unavailable: Tempo keeps its events. Untick
  a calendar to remove its events from Tempo.
- The course calendars replace the university iCal URL that older versions used, once they
  contain one of the classes Tempo imported from it over the period read (same identity and
  start). Tempo keeps the classes they name, so they keep your answers and journeys. The other
  classes of the old timetable are removed, and the backend erases the URL. Course calendars
  that contain none of them replace nothing: Tempo tells you « horaire non reconnu ». With no
  class of the old timetable over the period read (holidays), they replace it at once.
- The place of a class is read from its buildings, the place of another commitment as
  written.
- An imported event changes or is cancelled in its calendar. In conversation, only its
  journeys change (for a class, also its attendance and whether it is an exam), and you can
  still say a commitment was done or missed.
- Home Assistant reads a remote calendar on its own schedule, so a change reaches Tempo
  after Home Assistant has read it.

**Phone calendar subscriptions.** When the backend publishes the phone calendar feeds, the
options form shows them (« Planning » and « Trajets »), built on the public calendar address.
Each one has an **Ajouter au téléphone** (add to phone) link: on an iPhone, one tap offers to subscribe (the link goes
through the backend's `/calendar/<token>/<feed>.webcal`, which answers with the feed's
`webcal://` address). The `https` address is shown beside it, to copy. Until the public calendar
address is set, only a placeholder address is shown. Keep these addresses secret.

## Privacy

- Keep the Tempo backend on the internal network. Never expose its API publicly. Only the
  read-only `/calendar/` path is meant to be published.
- The service token is stored in the Home Assistant configuration entry. Downloadable
  diagnostics redact it, together with coordinates.
- The phone position is sent only to the configured Tempo backend.
- The calendar subscription URLs contain a secret token. The options form shows them; no entity
  exposes them.
- The integration sends Tempo the title, times, place and identity of the events of the course
  and busy calendars, never their description.
- Until a course calendar replaces it, the backend keeps the university iCal URL of older
  versions in clear in its `app_setting` table, hence in database backups; it never logs it
  and audits its change without the value.
