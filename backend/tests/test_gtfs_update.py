"""Automatic routing-input refresh: conditional downloads, validation, atomic switch signal."""

import errno
import io
import json
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest

from tempo.transport.feeds import KEY_HEADER
from tempo.transport.gtfs_update import (
    InvalidGtfsError,
    Source,
    update_inputs,
    validate_gtfs,
)

NOW = datetime(2026, 11, 24, 2, tzinfo=UTC)


def gtfs(
    end: str = "20270131", extra: dict[str, str] | None = None, without: tuple[str, ...] = ()
) -> bytes:
    files = {
        "agency.txt": "agency_id,agency_name,agency_url,agency_timezone\nA,Agency,https://example.test,Europe/Brussels\n",
        "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\nS1,Stop,50,4\n",
        "routes.txt": "route_id,agency_id,route_type\nR1,A,3\n",
        "trips.txt": "route_id,service_id,trip_id\nR1,C1,T1\n",
        "stop_times.txt": (
            "trip_id,stop_id,stop_sequence,arrival_time,departure_time\nT1,S1,1,08:00:00,08:00:00\n"
        ),
        "calendar.txt": f"service_id,start_date,end_date\nC1,20261101,{end}\n",
        **(extra or {}),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name, content in files.items():
            if name in without:
                continue
            # Fixed timestamp: the archive bytes are the same whenever it is built.
            archive.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), content)
    return buffer.getvalue()


def test_validation_rules() -> None:
    assert validate_gtfs(gtfs(), NOW.date(), None) == date(2027, 1, 31)
    with pytest.raises(InvalidGtfsError, match="zip"):
        validate_gtfs(b"<html>", NOW.date(), None)
    with pytest.raises(InvalidGtfsError, match="less than a week"):
        validate_gtfs(gtfs(end="20261126"), NOW.date(), None)
    with pytest.raises(InvalidGtfsError, match="collapsed"):
        validate_gtfs(gtfs(), NOW.date(), 10_000_000)
    incomplete = io.BytesIO()
    with zipfile.ZipFile(incomplete, "w") as archive:
        archive.writestr("stops.txt", "stop_id\n")
    with pytest.raises(InvalidGtfsError, match="missing"):
        validate_gtfs(incomplete.getvalue(), NOW.date(), None)


def test_a_feed_of_dated_trips_without_calendar_txt_is_accepted() -> None:
    """Issue #17: from 18/01/2027 the STIB feed has dated trips and services, only
    ``calendar_dates.txt`` (no ``calendar.txt``) and a 14-day horizon; its stops end in « Z »
    and belong to a station."""
    dated = gtfs(
        without=("calendar.txt",),
        extra={
            "stops.txt": "stop_id,stop_name,stop_lat,stop_lon,location_type,parent_station\n"
            "P1,Station,50,4,1,\nS1Z,Stop,50,4,0,P1\n",
            "trips.txt": "route_id,service_id,trip_id\nR1,C1-20261124,T1-20261124\n",
            "stop_times.txt": "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
            "T1-20261124,S1Z,1,08:00:00,08:00:00\n",
            "calendar_dates.txt": "service_id,date,exception_type\n"
            + "".join(
                f"C1-20261124,{(NOW.date() + timedelta(days=d)):%Y%m%d},1\n" for d in range(15)
            ),
        },
    )
    assert validate_gtfs(dated, NOW.date(), None) == NOW.date() + timedelta(days=14)


class Portal:
    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, str]] = {
            "/stib": (gtfs(), '"v1"'),
            "/osm": (b"\x00\x00\x00\x0b\x0a\x09OSMHeader\x01", '"o1"'),
        }
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        body, etag = self.files[request.url.path]
        if request.headers.get("if-none-match") == etag:
            return httpx2.Response(304)
        return httpx2.Response(200, content=body, headers={"etag": etag})


GATEWAY = "api-management-opendata-production.azure-api.net"
SOURCES = [
    Source("stib.gtfs.zip", "https://api-management-opendata-production.azure-api.net/stib", True),
    Source("osm.pbf", "https://geofabrik.example/osm", False, timedelta(days=7)),
]


def run(folder: Path, portal: Portal, now: datetime, key: str = "k") -> object:
    client = httpx2.Client(transport=httpx2.MockTransport(portal))
    return update_inputs(folder, client, key=key, clock=lambda: now, only=SOURCES)


def published(folder: Path) -> Path:
    return folder / "snapshots" / (folder / "READY").read_text()


def test_future_removal_does_not_extend_gtfs_coverage() -> None:
    data = gtfs(
        end="20261126",
        extra={"calendar_dates.txt": "service_id,date,exception_type\nC1,20270131,2\n"},
    )
    with pytest.raises(InvalidGtfsError, match="less than a week"):
        validate_gtfs(data, NOW.date(), None)


def test_invalid_gtfs_date_is_reported_as_validation_failure() -> None:
    with pytest.raises(InvalidGtfsError, match=r"invalid date in calendar\.txt"):
        validate_gtfs(gtfs(end="20270230"), NOW.date(), None)


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (
            {"stop_times.txt": "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"},
            "empty stop_times",
        ),
        ({"calendar.txt": "service_id,start_date,end_date\n"}, "service_id"),
        ({"../stops.txt": "unexpected"}, "unsafe zip member"),
        ({"trips.txt": "route_id,service_id\nR1,C1\n"}, "missing columns.*trip_id"),
        ({"trips.txt": "route_id,service_id,trip_id\nR1,C2,T1\n"}, "unknown service_id"),
        (
            {
                "stop_times.txt": (
                    "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
                    "T2,S1,1,08:00:00,08:00:00\n"
                )
            },
            "unknown trip_id",
        ),
        (
            {
                "stop_times.txt": (
                    "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
                    "T1,S2,1,08:00:00,08:00:00\n"
                )
            },
            "unknown stop_id",
        ),
    ],
)
def test_incomplete_or_unsafe_archive_is_rejected(extra: dict[str, str], reason: str) -> None:
    with pytest.raises(InvalidGtfsError, match=reason):
        validate_gtfs(gtfs(extra=extra), NOW.date(), None)


def test_first_run_downloads_validates_and_signals(tmp_path: Path) -> None:
    portal = Portal()
    report = run(tmp_path, portal, NOW, key="secret-key")
    assert report.changed == ["stib.gtfs.zip", "osm.pbf"]  # type: ignore[attr-defined]
    assert (tmp_path / "READY").read_text() == "20261124T020000Z"
    state = json.loads((published(tmp_path) / "update-state.json").read_text())
    assert state["stib.gtfs.zip"]["valid_until"] == "2027-01-31"
    stib, osm = portal.requests
    assert stib.headers[KEY_HEADER] == "secret-key"
    assert KEY_HEADER not in osm.headers  # the portal key never goes to Geofabrik


def test_unchanged_feeds_cost_no_download_and_no_rebuild(tmp_path: Path) -> None:
    portal = Portal()
    run(tmp_path, portal, NOW)
    ready = (tmp_path / "READY").read_text()
    report = run(tmp_path, portal, NOW + timedelta(days=1))
    assert report.unchanged == ["stib.gtfs.zip"] and report.skipped == ["osm.pbf"]  # type: ignore[attr-defined]
    assert portal.requests[-1].headers["if-none-match"] == '"v1"'
    assert (tmp_path / "READY").read_text() == ready
    weekly = run(tmp_path, portal, NOW + timedelta(days=8))
    assert "osm.pbf" in weekly.unchanged  # type: ignore[attr-defined]


@pytest.mark.parametrize("same_etag", [True, False])
def test_expired_unchanged_feed_is_reported(tmp_path: Path, same_etag: bool) -> None:
    portal = Portal()
    run(tmp_path, portal, NOW)
    ready = (tmp_path / "READY").read_text()
    if not same_etag:
        body, _ = portal.files["/stib"]
        portal.files["/stib"] = (body, '"other-etag"')
    report = run(tmp_path, portal, NOW + timedelta(days=65))
    assert "less than a week" in report.failed["stib.gtfs.zip"]  # type: ignore[attr-defined]
    assert (tmp_path / "READY").read_text() == ready


def test_invalid_update_keeps_the_previous_file(tmp_path: Path) -> None:
    portal = Portal()
    run(tmp_path, portal, NOW)
    good = (published(tmp_path) / "stib.gtfs.zip").read_bytes()
    portal.files["/stib"] = (gtfs(end="20261125"), '"v2"')
    report = run(tmp_path, portal, NOW + timedelta(days=1))
    assert "stib.gtfs.zip" in report.failed  # type: ignore[attr-defined]
    assert (published(tmp_path) / "stib.gtfs.zip").read_bytes() == good
    assert report.version is None  # type: ignore[attr-defined]


def test_new_valid_version_replaces_and_signals(tmp_path: Path) -> None:
    portal = Portal()
    run(tmp_path, portal, NOW)
    portal.files["/stib"] = (gtfs(end="20270228"), '"v3"')
    report = run(tmp_path, portal, NOW + timedelta(days=1))
    assert report.changed == ["stib.gtfs.zip"]  # type: ignore[attr-defined]
    assert (tmp_path / "READY").read_text() == "20261125T020000Z"
    assert not list(tmp_path.glob("*.part"))


def test_server_errors_are_reported(tmp_path: Path) -> None:
    def down(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    client = httpx2.Client(transport=httpx2.MockTransport(down))
    report = update_inputs(tmp_path, client, key="k", clock=lambda: NOW, only=SOURCES)
    assert report.failed == {"stib.gtfs.zip": "HTTP 503", "osm.pbf": "HTTP 503"}
    assert not (tmp_path / "READY").exists()


def test_full_disk_is_reported_without_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = Path.open

    def full_disk(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.suffix == ".part":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", full_disk)
    report = run(tmp_path, Portal(), NOW)
    assert report.failed == {  # type: ignore[attr-defined]
        "stib.gtfs.zip": "download not written: No space left on device",
        "osm.pbf": "download not written: No space left on device",
    }
    assert not (tmp_path / "READY").exists()


def test_one_failed_operator_prevents_the_entire_publication(tmp_path: Path) -> None:
    portal = Portal()
    sources = [*SOURCES, Source("sncb.gtfs.zip", f"https://{GATEWAY}/sncb", True)]
    invalid = True

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/sncb" and invalid:
            return httpx2.Response(503)
        return portal(request)

    portal.files["/sncb"] = (gtfs(), '"sncb"')
    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    first = update_inputs(tmp_path, client, key="k", clock=lambda: NOW, only=sources)
    assert first.changed == [] and first.version is None
    assert not (tmp_path / "READY").exists()
    invalid = False
    update_inputs(tmp_path, client, key="k", clock=lambda: NOW, only=sources)
    previous = published(tmp_path)
    invalid = True
    portal.files["/stib"] = (gtfs(end="20270228"), '"new-stib"')
    report = update_inputs(
        tmp_path, client, key="k", clock=lambda: NOW + timedelta(days=1), only=sources
    )
    assert report.changed == [] and report.version is None
    assert published(tmp_path) == previous
    assert (previous / "stib.gtfs.zip").read_bytes() == gtfs()


def test_invalid_osm_payload_prevents_publication(tmp_path: Path) -> None:
    portal = Portal()
    portal.files["/osm"] = (b"<html>upstream error</html>", '"bad"')
    report = run(tmp_path, portal, NOW)
    assert report.failed == {"osm.pbf": "invalid OSM PBF header"}  # type: ignore[attr-defined]
    assert not (tmp_path / "READY").exists()


def test_key_is_never_forwarded_to_a_redirect_target_and_http_is_refused(tmp_path: Path) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if request.url.host == "api-management-opendata-production.azure-api.net":
            return httpx2.Response(302, headers={"location": "https://blob.thirdparty.example/f"})
        return httpx2.Response(200, content=gtfs(), headers={"etag": '"b"'})

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    report = update_inputs(tmp_path, client, key="secret-key", clock=lambda: NOW, only=SOURCES[:1])
    assert report.changed == ["stib.gtfs.zip"]
    assert seen[0].headers[KEY_HEADER] == "secret-key"
    assert KEY_HEADER not in seen[1].headers  # third-party host: key stripped

    def downgrade(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(301, headers={"location": "http://plain.example/f"})

    client = httpx2.Client(transport=httpx2.MockTransport(downgrade))
    report = update_inputs(tmp_path / "x", client, key="k", clock=lambda: NOW, only=SOURCES[:1])
    assert report.failed == {"stib.gtfs.zip": "refusing non-https URL"}


def test_repaired_feed_with_frequencies_is_rejected() -> None:
    """The TEC realtime repair (drop start_time) is only valid without frequencies.txt."""
    with_frequencies = gtfs(extra={"frequencies.txt": "trip_id,start_time\nT1,06:00:00\n"})
    assert validate_gtfs(with_frequencies, NOW.date(), None) == date(2027, 1, 31)
    with pytest.raises(InvalidGtfsError, match="frequencies"):
        validate_gtfs(with_frequencies, NOW.date(), None, forbid_frequencies=True)


def test_sources_per_region() -> None:
    from tempo.transport.gtfs_update import sources

    national = {s.name: s for s in sources()}
    assert set(national) == {
        "tec.gtfs.zip",
        "sncb.gtfs.zip",
        "delijn.gtfs.zip",
        "stib.gtfs.zip",
        "osm.pbf",
    }
    assert national["tec.gtfs.zip"].forbid_frequencies
    assert not national["stib.gtfs.zip"].forbid_frequencies
    for name, source in national.items():
        if name != "osm.pbf":
            assert source.url.startswith(
                "https://api-management-opendata-production.azure-api.net/api/gtfs/feed/"
            )
    brussels = {s.name for s in sources("brussels")}
    assert brussels == {"stib.gtfs.zip", "sncb.gtfs.zip", "osm.pbf"}
    with pytest.raises(ValueError, match="region"):
        sources("mars")


def test_entry_point_reports_json_and_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tempo.transport import gtfs_update

    seen: dict[str, object] = {}

    def fake(folder: Path, client: object, **kwargs: object) -> object:
        seen.update(folder=folder, **kwargs)
        return gtfs_update.UpdateReport([], [], [], {"stib.gtfs.zip": "timeout"}, None)

    monkeypatch.setattr(gtfs_update, "update_inputs", fake)
    monkeypatch.delenv("TEMPO_BMC_PARTNER_KEY", raising=False)
    assert gtfs_update.main([str(tmp_path), "brussels"]) == 2  # no key: clear error, no request
    assert "tempo_bmc_partner_key" in capsys.readouterr().err and not seen
    monkeypatch.setenv("TEMPO_BMC_PARTNER_KEY", "k")
    assert gtfs_update.main([str(tmp_path), "brussels"]) == 1  # nothing usable: job fails
    assert seen["region"] == "brussels" and seen["folder"] == tmp_path
    assert json.loads(capsys.readouterr().out)["failed"] == {"stib.gtfs.zip": "timeout"}
    assert gtfs_update.main([str(tmp_path), "mars"]) == 2


def test_rejected_key_is_reported_as_such(tmp_path: Path) -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401 if request.url.host == GATEWAY else 200, content=b"pbf")

    client = httpx2.Client(transport=httpx2.MockTransport(refuse))
    report = update_inputs(tmp_path, client, key="bad", clock=lambda: NOW, only=SOURCES[:1])
    assert report.failed == {"stib.gtfs.zip": "HTTP 401 (Belgian Mobility key rejected)"}
