"""One-shot database jobs: ``python -m tempo.db upgrade`` and ``python -m tempo.db downgrade
<revision>`` (rollback to an older release, run with the NEWER image before switching back:
docs/container-images.md).

Reads only the database URL (env ``TEMPO_DATABASE_URL`` or Docker secret
``/run/secrets/tempo_database_url``), never the API token. Concurrent runs are serialised by an
advisory lock.
"""

import re
import sys

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from tempo.const import DOCKER_SECRETS_DIR
from tempo.db.migrations import downgrade_to, upgrade_to_head


class MigrationSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TEMPO_",
        extra="ignore",
        hide_input_in_errors=True,
        secrets_dir=DOCKER_SECRETS_DIR if DOCKER_SECRETS_DIR.is_dir() else None,
    )

    database_url: SecretStr


USAGE = "usage: python -m tempo.db upgrade | downgrade <revision>"
REVISION = re.compile(r"^\d{4}$")


def main(argv: list[str]) -> int:
    valid = argv == ["upgrade"] or (
        len(argv) == 2 and argv[0] == "downgrade" and REVISION.match(argv[1]) is not None
    )
    if not valid:
        print(USAGE, file=sys.stderr)
        return 2
    settings = MigrationSettings()
    url = settings.database_url.get_secret_value()
    if argv == ["upgrade"]:
        upgrade_to_head(url)
        print("database schema at head")
        return 0
    downgrade_to(url, argv[1])
    print(f"database schema at {argv[1]}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
