"""Config, reauth and options flows for Tempo."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import probatio
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_API_TOKEN, CONF_SCAN_INTERVAL, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    TempoApiClient,
    TempoAuthError,
    TempoConnectionError,
    TempoError,
    normalize_url,
)
from .const import (
    CONF_BUSY_CALENDARS,
    CONF_CALENDAR_BASE_URL,
    CONF_COURSE_CALENDARS,
    CONF_NOTIFY_SERVICE,
    CONF_PROPOSAL_PAGE,
    CONF_TRACKER_ENTITY_ID,
    CONF_ZONES,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOGGER,
    MIN_SCAN_INTERVAL,
    NOTIFY_DOMAINS,
)
from .coordinator import TempoConfigEntry

USER_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_URL): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
        probatio.Required(CONF_API_TOKEN): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
        probatio.Required(CONF_VERIFY_SSL, default=True): bool,
    }
)
REAUTH_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_API_TOKEN): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        )
    }
)
TRACKER_SELECTOR = EntitySelector(EntitySelectorConfig(domain="device_tracker"))


def _client(hass: HomeAssistant, url: str, token: str, verify_ssl: bool) -> TempoApiClient:
    return TempoApiClient(async_get_clientsession(hass, verify_ssl=verify_ssl), url, token)


async def _validate(client: TempoApiClient) -> tuple[dict[str, str], dict[str, Any]]:
    """Call /v1/status and map failures to form errors."""
    try:
        return {}, await client.status()
    except TempoAuthError:
        return {"base": "invalid_auth"}, {}
    except TempoConnectionError:
        return {"base": "cannot_connect"}, {}
    except TempoError:
        LOGGER.exception("Unexpected Tempo backend answer")
        return {"base": "unknown"}, {}


async def _push_tracker(client: TempoApiClient, entity_id: str) -> dict[str, str]:
    return await _patch_settings(client, {CONF_TRACKER_ENTITY_ID: entity_id})


async def _patch_settings(client: TempoApiClient, payload: dict[str, Any]) -> dict[str, str]:
    try:
        await client.update_settings(payload)
    except TempoAuthError:
        return {"base": "invalid_auth"}
    except TempoConnectionError:
        return {"base": "cannot_connect"}
    except TempoError:
        LOGGER.exception("Could not store Tempo settings")
        return {"base": "unknown"}
    return {}


def _notify_selector(hass: HomeAssistant) -> SelectSelector:
    """Scripts known to Home Assistant: the home's notification script (another name can still
    be typed)."""
    names = sorted(hass.states.async_entity_ids("script"))
    return SelectSelector(
        SelectSelectorConfig(options=names, custom_value=True, mode=SelectSelectorMode.DROPDOWN)
    )


CALENDAR_LISTS = (CONF_COURSE_CALENDARS, CONF_BUSY_CALENDARS)
"""The options that tick calendars: a calendar is in one of them at most."""


def _calendar_selector(hass: HomeAssistant, entry_id: str) -> EntitySelector:
    """Calendars of Home Assistant, Tempo's own left out (it publishes them)."""
    own = [
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
        if e.domain == "calendar"
    ]
    return EntitySelector(
        EntitySelectorConfig(domain="calendar", multiple=True, exclude_entities=own)
    )


ZONES_SELECTOR = EntitySelector(EntitySelectorConfig(domain="zone", multiple=True))
"""Zones that are Tempo's known places (pushed by ``zones.py``)."""


def _check_notify(hass: HomeAssistant, notify: str) -> dict[str, str]:
    domain, _, name = notify.partition(".")
    if notify and (
        not notify.startswith(NOTIFY_DOMAINS) or not hass.services.has_service(domain, name)
    ):
        return {CONF_NOTIFY_SERVICE: "invalid_notify_service"}
    return {}


class TempoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the Tempo config flow."""

    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self) -> None:
        """Initialize the flow."""
        self._data: dict[str, Any] = {}

    def _setup_client(self) -> TempoApiClient:
        return _client(
            self.hass,
            self._data[CONF_URL],
            self._data[CONF_API_TOKEN],
            self._data[CONF_VERIFY_SSL],
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: TempoConfigEntry) -> TempoOptionsFlow:
        """Return the options flow."""
        return TempoOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the backend URL and token."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                url = normalize_url(user_input[CONF_URL])
            except ValueError:
                errors[CONF_URL] = "invalid_url"
            else:
                await self.async_set_unique_id(url)
                self._abort_if_unique_id_configured()
                errors, _status = await _validate(
                    _client(self.hass, url, user_input[CONF_API_TOKEN], user_input[CONF_VERIFY_SSL])
                )
                if not errors:
                    self._data = {
                        CONF_URL: url,
                        CONF_API_TOKEN: user_input[CONF_API_TOKEN],
                        CONF_VERIFY_SSL: user_input[CONF_VERIFY_SSL],
                    }
                    return await self.async_step_tracker()
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_tracker(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the phone device_tracker used as the actual location."""
        errors: dict[str, str] = {}
        if user_input is not None:
            entity_id = user_input[CONF_TRACKER_ENTITY_ID]
            errors = await _push_tracker(self._setup_client(), entity_id)
            if not errors:
                self._data[CONF_TRACKER_ENTITY_ID] = entity_id
                return await self.async_step_settings()
        return self.async_show_form(
            step_id="tracker",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_TRACKER_ENTITY_ID): TRACKER_SELECTOR}
            ),
            errors=errors,
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """First technical setting: the notify service."""
        errors: dict[str, str] = {}
        if user_input is not None:
            notify = (user_input.get(CONF_NOTIFY_SERVICE) or "").strip()
            errors = _check_notify(self.hass, notify)
            if not errors:
                options = {CONF_NOTIFY_SERVICE: notify} if notify else {}
                return self.async_create_entry(title="Tempo", data=self._data, options=options)
        fields = {probatio.Optional(CONF_NOTIFY_SERVICE): _notify_selector(self.hass)}
        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(probatio.Schema(fields), user_input),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start reauthentication after the token was rejected."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new token."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            errors, _status = await _validate(
                _client(
                    self.hass,
                    entry.data[CONF_URL],
                    user_input[CONF_API_TOKEN],
                    entry.data.get(CONF_VERIFY_SSL, True),
                )
            )
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_API_TOKEN: user_input[CONF_API_TOKEN]}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            errors=errors,
            description_placeholders={"url": entry.data[CONF_URL]},
        )


async def _calendar_paths(client: TempoApiClient) -> dict[str, str] | None:
    """Paths of the read-only phone calendar feeds, « planning » and « trajets » (None: feeds
    not configured or unreachable)."""
    try:
        return (await client.status()).get("calendar_paths")
    except TempoError:
        return None


def _calendar_url(base: str, paths: dict[str, str] | None) -> str:
    """Subscription lines of the phone calendars shown in the options (never stored as
    entities: they are secret). The link opens the backend's ``.webcal`` redirection, which the
    iPhone offers to subscribe to (Home Assistant's markdown drops ``webcal:`` links); the https
    address is in a code span, to copy. Without the public address, no link."""
    if not paths:
        return "—"
    lines = []
    for name, path in sorted(paths.items()):
        url = f"{base or '<public address>'}{path}"
        webcal = f"{base}{path.removesuffix('.ics')}.webcal"
        link = f"[Ajouter au téléphone]({webcal}) — " if base else ""
        lines.append(f"- {name.capitalize()} : {link}`{url}`")
    return "\n".join(lines)


class TempoOptionsFlow(OptionsFlowWithReload):
    """Technical options: phone tracker, polling interval, notify service, page opened by a
    notification to confirm, public calendar address, zones and calendars read by Tempo.
    Everything else (places, residences, rules, tasks, events) is managed by conversation with
    Lia (the home's assistant) or Claude.
    """

    def _client(self) -> TempoApiClient:
        entry = self.config_entry
        runtime = getattr(entry, "runtime_data", None)
        if runtime is not None:
            return runtime.client  # type: ignore[no-any-return]
        return _client(
            self.hass,
            entry.data[CONF_URL],
            entry.data[CONF_API_TOKEN],
            entry.data.get(CONF_VERIFY_SSL, True),
        )

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        entry = self.config_entry
        errors: dict[str, str] = {}
        client = self._client()
        current_tracker = entry.options.get(
            CONF_TRACKER_ENTITY_ID, entry.data.get(CONF_TRACKER_ENTITY_ID)
        )
        calendar_paths = await _calendar_paths(client)
        if user_input is not None:
            notify = (user_input.get(CONF_NOTIFY_SERVICE) or "").strip()
            errors = _check_notify(self.hass, notify)
            tracker = user_input[CONF_TRACKER_ENTITY_ID]
            page = (user_input.get(CONF_PROPOSAL_PAGE) or "").strip()
            if not errors and page and not page.startswith("/"):
                errors = {CONF_PROPOSAL_PAGE: "invalid_page"}
            calendars = {key: sorted(user_input.get(key) or []) for key in CALENDAR_LISTS}
            ticked = [entity_id for chosen in calendars.values() for entity_id in chosen]
            if not errors and len(ticked) != len(set(ticked)):
                errors = {"base": "calendar_in_two_lists"}
            if not errors and tracker != current_tracker:
                errors = await _push_tracker(client, tracker)
            if not errors:
                options: dict[str, Any] = {
                    CONF_TRACKER_ENTITY_ID: tracker,
                    CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                }
                if notify:
                    options[CONF_NOTIFY_SERVICE] = notify
                options.update({key: chosen for key, chosen in calendars.items() if chosen})
                if zones := sorted(user_input.get(CONF_ZONES) or []):
                    options[CONF_ZONES] = zones
                if page:
                    options[CONF_PROPOSAL_PAGE] = page
                base = (user_input.get(CONF_CALENDAR_BASE_URL) or "").strip().rstrip("/")
                if base:
                    options[CONF_CALENDAR_BASE_URL] = base
                return self.async_create_entry(data=options)

        calendar_selector = _calendar_selector(self.hass, entry.entry_id)
        fields: dict[probatio.Marker, Any] = {
            probatio.Required(CONF_TRACKER_ENTITY_ID): TRACKER_SELECTOR,
            probatio.Required(CONF_SCAN_INTERVAL): NumberSelector(
                NumberSelectorConfig(
                    min=MIN_SCAN_INTERVAL,
                    max=3600,
                    step=1,
                    unit_of_measurement="s",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            probatio.Optional(CONF_NOTIFY_SERVICE): _notify_selector(self.hass),
            probatio.Optional(CONF_PROPOSAL_PAGE): TextSelector(),
            probatio.Optional(CONF_CALENDAR_BASE_URL): TextSelector(
                TextSelectorConfig(type=TextSelectorType.URL)
            ),
            probatio.Optional(CONF_ZONES): ZONES_SELECTOR,
            probatio.Optional(CONF_COURSE_CALENDARS): calendar_selector,
            probatio.Optional(CONF_BUSY_CALENDARS): calendar_selector,
        }
        base = entry.options.get(CONF_CALENDAR_BASE_URL, "")
        suggested = {
            CONF_TRACKER_ENTITY_ID: current_tracker,
            CONF_SCAN_INTERVAL: entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            CONF_NOTIFY_SERVICE: entry.options.get(CONF_NOTIFY_SERVICE, ""),
            CONF_PROPOSAL_PAGE: entry.options.get(CONF_PROPOSAL_PAGE, ""),
            CONF_CALENDAR_BASE_URL: base,
            CONF_ZONES: entry.options.get(CONF_ZONES, []),
            **{key: entry.options.get(key, []) for key in CALENDAR_LISTS},
        }
        return self.async_show_form(
            step_id="init",
            description_placeholders={
                "calendar_url": _calendar_url(base, calendar_paths),
            },
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(fields), user_input or suggested
            ),
            errors=errors,
        )
