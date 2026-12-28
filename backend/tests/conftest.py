"""``--shard I/N``: one part of the tests, for the parallel jobs of the CI."""

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--shard", metavar="I/N", help="run only part I (1 to N) of the tests")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Every Nth test, so that the slow ones of a file are shared: the N parts together run
    each test exactly once."""
    if not (shard := config.getoption("--shard")):
        return
    part, parts = map(int, shard.split("/"))
    if not 1 <= part <= parts:
        raise pytest.UsageError(f"--shard {shard}: I goes from 1 to N")
    items[:] = items[part - 1 :: parts]
