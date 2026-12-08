"""Technical iCal setting chosen in Home Assistant: the URL of the university timetable.

``GET /v1/ics``: the saved URL (shown in clear in Home Assistant's options, user's request of
08/12) and the last synchronisation (``job_statuses``). ``PUT /v1/ics``: save an https URL, or
erase it with ``null``; the worker synchronises a new URL at its next round. The URL often embeds
a personal token: stored in clear in ``app_setting`` (hence in the backups), it is returned only
here, to the API's clients, never read by the operation catalogue, and never written to the audit
(the change is audited without its value) or to the logs. Not a business operation: never
exposed to the LLM.
"""

from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, HTTPException, status
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError, field_validator
from sqlalchemy.orm import Session

from tempo.api.location import SessionDep
from tempo.const import ICS_URL_SETTING
from tempo.db.store import audit, get_setting, job_statuses, set_setting

router = APIRouter(prefix="/v1")


class IcsUrl(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    url: SecretStr | None

    @field_validator("url")
    @classmethod
    def https(cls, url: SecretStr | None) -> SecretStr | None:
        """The scheme the worker downloads (``fetch_ics``), refused here rather than at sync."""
        parts = None if url is None else urlsplit(url.get_secret_value())
        if parts is not None and (parts.scheme != "https" or not parts.hostname):
            raise ValueError("adresse https attendue")
        return url


def _state(session: Session) -> dict[str, Any]:
    sync = next((job for job in job_statuses(session) if job["name"] == "ics_sync"), None)
    url = get_setting(session, ICS_URL_SETTING)
    return {"configured": url is not None, "url": url, "sync": sync}


@router.get("/ics")
def ics_state(session: SessionDep) -> dict[str, Any]:
    return _state(session)


@router.put("/ics")
def save_ics_url(payload: Annotated[Any, Body()], session: SessionDep) -> dict[str, Any]:
    # Validated here: FastAPI's own 422 would quote the refused value (``input``).
    try:
        url = IcsUrl.model_validate(payload).url
    except ValidationError as exc:
        detail = exc.errors(include_url=False, include_context=False, include_input=False)
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail) from None
    set_setting(session, ICS_URL_SETTING, None if url is None else url.get_secret_value())
    audit(session, "home_assistant", "update", "setting", ICS_URL_SETTING)
    return _state(session)
