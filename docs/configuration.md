# Configuration

The server reads its settings from Docker secrets or `TEMPO_*` environment variables. A secret
`tempo_<setting>` mounted at `/run/secrets/tempo_<setting>` is read from its file. No secret is
stored in Git or written to the logs.

The zones chosen in Home Assistant are stored in the database; the course and busy calendars
are read by the integration and their events sent to Tempo: see the integration's
[options](home-assistant.md#options).
Everything else (places, residences, scheduling conditions, preferences, reminders) is said to
Lia: see [usage](usage.md).

## Server settings

### Client tokens

Each client has its own token, and every token differs from the others: the API refuses to
start when two tokens (the calendar token included) are equal. A client without its token is not
served. Generate each token with:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

| Secret | Service | Opens |
|---|---|---|
| `tempo_ha_token` | api | The REST API, for the Home Assistant integration (entered in the integration). |
| `tempo_coachbox_token` | api | coachbox's own items, source `coach` ([connected services](connected-services.md)). |
| `tempo_moodlebox_token` | api | moodlebox's own items, source `moodle` ([connected services](connected-services.md)). |
| `tempo_claude_token` | api | Only the MCP server `/mcp` (Streamable HTTP), for Claude: the read operations of the catalogue, and changes that wait as a preview until the user agrees with Claude. |
| `tempo_lia_token` | api | Only `/mcp`, for Lia: the conversation's turn (instructions, tools, the turn Lia keeps between calls). See [ARCHITECTURE.md §2](../ARCHITECTURE.md). |
| `tempo_api_token` (deprecated) | api | The whole API: the former token shared by every client. No client needs it; remove it once each client uses its own. |
| `tempo_calendar_token` | api | The secret path segment of the read-only iCalendar feeds `/calendar/<token>/planning.ics` and `/calendar/<token>/trajets.ics` (phone calendar). Without it, there is no feed. |

### Database, routing and time

| Setting | Service | Purpose |
|---|---|---|
| `tempo_database_url` (secret) | migrate, api, worker | `postgresql+psycopg://<role>:<password>@postgres:5432/tempo`, with a single role that owns the schema. A stack can mount a secret of another name under this one (`target: tempo_database_url`). |
| `TEMPO_MOTIS_URL` | api, worker | The MOTIS base URL, for example `http://routing:8080`. Without it, journey searches are unavailable and every trip is a routing outage. |
| `TEMPO_RT_RELAY_URL` | api | Optional internal URL of the relay, read only by the diagnostics: `http://tempo-rt-relay:8090` in the provided stacks. |
| `TEMPO_TIMEZONE` | api, worker | IANA time zone of the planning rules. Default `Europe/Brussels`. |
| `TEMPO_ICS_INTERVAL_MINUTES` | worker | Interval of the iCal synchronisation. Default 30. |
| `TEMPO_DEPARTURE_INTERVAL_MINUTES` | worker | Interval of the departure check. Default 2. |

### Belgian Mobility key and real-time relay

| Setting | Service | Purpose |
|---|---|---|
| `tempo_bmc_partner_key` (secret, **mandatory**), or `TEMPO_BMC_PARTNER_KEY` | relay, routing data update | Belgian Mobility Standard key (data.belgianmobility.io). It is sent only to `api-management-opendata-production.azure-api.net`, in the `bmc-partner-key` header. It provides the static timetables of SNCB, TEC, De Lijn and STIB and the real-time feeds of SNCB, TEC and De Lijn. Without it, the relay refuses to start and the update stops with an explicit message. A rejected key (401/403) is reported as such. |
| `TEMPO_RELAY_FEEDS` | relay | Comma-separated real-time feeds `<operator>/<trip-updates\|alerts>`, operators `nmbssncb`, `tec` and `delijn`. Default: all six. |
| `TEMPO_RELAY_TRIP_UPDATES_SECONDS` | relay | Polling interval of the trip updates. Default 60. |
| `TEMPO_RELAY_ALERTS_SECONDS` | relay | Polling interval of the alerts. Default 300. |
| `TEMPO_RELAY_STATE_FILE` | relay | JSON log of the requests of the last 24 h, on a persistent volume, so that a restart keeps the quota count. |

With the defaults, the relay uses 43 % of the portal quota of 12,000 requests a day. It refuses
to start when its feeds and intervals would exceed 80 % of the quota, or poll faster than the
publisher refreshes a feed (30 s). Its status, and any pause after an HTTP 429, is on its
`GET /health` ([monitoring](operations.md#monitoring)).

### Connected services

`COACHBOX_*` variables and coachbox's own secrets configure the coach e-mail service: see its
README.
