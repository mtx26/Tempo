"""The local development stack (``deploy/compose.dev.yml``) against the settings classes the
services really load: every ``TEMPO_*`` variable passed to ``api``, ``worker`` and
``migrate`` is a field of the settings of that service, and every secret mounted there is a
secret declared by the file and one that the service reads (pydantic-settings reads
``/run/secrets/<prefix><field>``). No YAML library is locked, so the few shapes these files use
(block mappings, inline ``[a, b]`` lists, ``- name`` and ``- {source: a, target: b}`` items) are
read by a small parser. The production stack lives in the maison repository, whose CI checks it
the same way against the published images (``tests/contract/check_stack.py`` there)."""

import re
from pathlib import Path

import pytest
from pydantic_settings import BaseSettings

from tempo.config import Settings
from tempo.db.__main__ import MigrationSettings
from tempo.worker.__main__ import WorkerSettings

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
FILES = ["compose.dev.yml"]
SETTINGS: dict[str, type[BaseSettings]] = {
    "api": Settings,
    "worker": WorkerSettings,
    "migrate": MigrationSettings,
}
PREFIX = "TEMPO_"
EXTRA_SECRET_FILES = {"api": {"tempo_gcp_credentials"}}
"""``Settings.vertex_credentials_file`` defaults to ``/run/secrets/tempo_gcp_credentials``: a
file the API reads without it being a field named after it."""

KEY = re.compile(r"^(\s*)(<<|[A-Za-z0-9_.-]+):\s*(.*?)\s*$")


def parse(text: str) -> tuple[dict[str, dict[str, list[tuple[str, str | None]]]], set[str]]:
    """Per service: its ``environment`` entries (name, value) and its ``secrets`` (source, target);
    and the names declared in the top-level ``secrets``."""
    services: dict[str, dict[str, list[tuple[str, str | None]]]] = {}
    declared: set[str] = set()
    top = service = sub = ""
    for raw in text.splitlines():
        line = raw.split(" #")[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        item = line.strip()
        if indent == 0:
            top, service, sub = item.rstrip(":"), "", ""
        elif top == "secrets" and indent == 2:
            declared.add(item.split(":")[0])
        elif top == "services" and indent == 2:
            service, sub = item.rstrip(":"), ""
            services[service] = {"environment": [], "secrets": []}
        elif top == "services" and indent == 4:
            match = KEY.match(line)
            assert match is not None, line
            sub = match.group(2)
            inline = match.group(3)
            if sub == "secrets" and inline.startswith("["):
                services[service]["secrets"] += [
                    (name.strip(), None) for name in inline.strip("[]").split(",") if name.strip()
                ]
        elif top == "services" and indent > 4 and sub == "environment":
            match = KEY.match(line)
            assert match is not None, line
            services[service]["environment"].append((match.group(2), match.group(3)))
        elif top == "services" and indent > 4 and sub == "secrets" and item.startswith("target:"):
            source, _ = services[service][
                "secrets"
            ].pop()  # block form: `- source: a` + `target: b`
            services[service]["secrets"].append((source, item.split(":", 1)[1].strip()))
        elif top == "services" and indent > 4 and sub == "secrets" and item.startswith("-"):
            body = item[1:].strip().strip("{}")
            fields = dict(part.split(":", 1) for part in body.split(",")) if ":" in body else {}
            fields = {k.strip(): v.strip() for k, v in fields.items()}
            if fields:
                services[service]["secrets"].append((fields["source"], fields.get("target")))
            else:
                services[service]["secrets"].append((body, None))
    return services, declared


def field_names(settings: type[BaseSettings]) -> set[str]:
    return set(settings.model_fields)


def test_the_parser_reads_the_shapes_of_the_files() -> None:
    services, declared = parse(
        "services:\n  api:\n    environment:\n      TEMPO_A: x\n    secrets:\n"
        "      - one\n      - {source: two, target: three}\n"
        "      - source: five\n        target: six\n  worker:\n    secrets: [four]\n"
        "secrets:\n  one: {external: true}\n"
    )
    assert services["api"] == {
        "environment": [("TEMPO_A", "x")],
        "secrets": [("one", None), ("two", "three"), ("five", "six")],
    }
    assert services["worker"]["secrets"] == [("four", None)]
    assert declared == {"one"}


@pytest.mark.parametrize("name", FILES)
def test_the_services_are_found(name: str) -> None:
    services, declared = parse((DEPLOY / name).read_text(encoding="utf-8"))
    assert set(SETTINGS) <= set(services)
    assert declared
    assert all(services[service]["secrets"] for service in SETTINGS)
    assert ("TEMPO_MOTIS_URL", "http://routing:8080") in services["api"]["environment"]


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("service", SETTINGS)
def test_every_tempo_variable_is_a_field_of_the_settings(name: str, service: str) -> None:
    services, _ = parse((DEPLOY / name).read_text(encoding="utf-8"))
    fields = field_names(SETTINGS[service])
    for variable, _value in services[service]["environment"]:
        if variable.startswith(PREFIX):
            assert variable[len(PREFIX) :].lower() in fields, (
                f"{name}: {service} passes {variable}, which {SETTINGS[service].__name__} "
                "does not read"
            )


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("service", SETTINGS)
def test_every_mounted_secret_is_declared_and_read(name: str, service: str) -> None:
    services, declared = parse((DEPLOY / name).read_text(encoding="utf-8"))
    fields = field_names(SETTINGS[service])
    readable = {f"{PREFIX.lower()}{field}" for field in fields} | EXTRA_SECRET_FILES.get(
        service, set()
    )
    for source, target in services[service]["secrets"]:
        assert source in declared, f"{name}: {service} mounts {source}, absent from `secrets`"
        assert (target or source) in readable, (
            f"{name}: {service} mounts /run/secrets/{target or source}, which "
            f"{SETTINGS[service].__name__} does not read"
        )


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("service", SETTINGS)
def test_the_required_fields_have_their_secret_or_variable(name: str, service: str) -> None:
    services, _ = parse((DEPLOY / name).read_text(encoding="utf-8"))
    supplied = {target or source for source, target in services[service]["secrets"]} | {
        variable.lower() for variable, _value in services[service]["environment"]
    }
    for field, info in SETTINGS[service].model_fields.items():
        if info.is_required():
            assert f"tempo_{field}" in supplied, f"{name}: {service} lacks {PREFIX}{field.upper()}"
