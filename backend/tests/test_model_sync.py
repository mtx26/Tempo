"""The software model (docs/model/) against the code, so that it cannot silently age.

- Every snake_case name, ``name(`` call and class name of a Mermaid diagram exists in the code.
- A ``%% sync: states <target>`` diagram has exactly the states of the code: the values of a
  Python enum (``tempo.module.Enum``) or of a CHECK ``column IN (...)`` (``table.column``),
  possibly for the rows of one kind only (``kind = 'other' OR column IN (...)``).
  Capitalised states are groupings and choice states are decisions: neither is a code value.
- The tables of the ``%% sync: tables`` diagrams have exactly the columns of ``Base.metadata``,
  and every table is in data.md.
"""

import ast
import importlib
import re
from enum import Enum
from pathlib import Path

import pytest
from sqlalchemy import CheckConstraint

from tempo.db.models import Base

ROOT = Path(__file__).resolve().parents[2]
MODEL = ROOT / "docs" / "model"
CODE = [ROOT / "backend" / "src" / "tempo", ROOT / "custom_components" / "tempo"]
SNAKE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
CAMEL = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+\b")


def blocks() -> list[tuple[str, str]]:
    """(file, block) for every Mermaid block of the model."""
    return [
        (path.name, block)
        for path in sorted(MODEL.glob("*.md"))
        for block in re.findall(r"```mermaid\n(.*?)```", path.read_text(), re.S)
    ]


def vocabulary() -> set[str]:
    """Every identifier, attribute, argument and word of a string constant of the code."""
    words = {table.name for table in Base.metadata.tables.values()}
    words |= {column.name for table in Base.metadata.tables.values() for column in table.c}
    for path in (file for folder in CODE for file in folder.rglob("*.py")):
        words.add(path.stem)
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Name):
                words.add(node.id)
            elif isinstance(node, ast.Attribute):
                words.add(node.attr)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                words.add(node.name)
            elif isinstance(node, ast.arg | ast.keyword) and node.arg:
                words.add(node.arg)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                words |= set(re.findall(r"\w+", node.value)) | set(SNAKE.findall(node.value))
    return words


def states(block: str) -> set[str]:
    """The code states of a state diagram: neither groupings nor choices."""
    names = set(re.findall(r"(\w+)\s*-->", block)) | set(re.findall(r"-->\s*(\w+)", block))
    choices = set(re.findall(r"state (\w+) <<choice>>", block))
    return {name for name in names - choices if name[0].islower()}


def code_states(target: str) -> set[str]:
    if target[0].islower() and target.count(".") == 1:  # table.column: its CHECK ... IN (...)
        table, column = target.split(".")
        for check in Base.metadata.tables[table].constraints:
            text = str(check.sqltext) if isinstance(check, CheckConstraint) else ""
            if match := re.fullmatch(rf"(?:kind = '\w+' OR )?{column} IN \((.*)\)", text):
                return set(re.findall(r"'(\w+)'", match[1]))
        raise AssertionError(f"no CHECK {column} IN (...) on table {table}")
    module, name = target.rsplit(".", 1)
    enum: type[Enum] = getattr(importlib.import_module(module), name)
    return {member.value for member in enum}


def test_names_exist_in_code() -> None:
    known = vocabulary()
    unknown = {
        f"{file}: `{word}`"
        for file, block in blocks()
        for word in SNAKE.findall(re.sub(r"%%.*", "", block))
        + re.findall(r"(\w+)\((?![(\[\"])", block)  # not a node shape: ((, ([ or ("
        + re.findall(r"^\s*class (\w+)", block, re.M)
        # Class names in CamelCase; a state diagram's capitalised states are groupings.
        + ([] if "stateDiagram" in block else CAMEL.findall(block))
        if word not in known
    }
    assert not unknown, "names of docs/model/ not found in the code:\n" + "\n".join(sorted(unknown))


@pytest.mark.parametrize(
    ("file", "block"), [b for b in blocks() if "%% sync: states" in b[1]], ids=lambda v: v[:20]
)
def test_states_match_code(file: str, block: str) -> None:
    target = re.search(r"%% sync: states (\S+)", block)[1]  # type: ignore[index]
    drawn, code = states(block), code_states(target)
    assert not code - drawn, f"states of {target} missing from docs/model/{file}: {code - drawn}"
    assert not drawn - code, f"states of docs/model/{file} not in {target}: {drawn - code}"


def test_tables_match_schema() -> None:
    drawn: dict[str, set[str]] = {}
    for _, block in (b for b in blocks() if "%% sync: tables" in b[1]):
        for table, body in re.findall(r"class (\w+) \{(.*?)\}", block, re.S):
            for line in body.strip().splitlines():
                drawn.setdefault(table, set()).update(
                    name.strip() for name in line.split(":")[0].split(",")
                )
    text = (MODEL / "data.md").read_text()
    for table in Base.metadata.tables.values():
        if table.name not in drawn:
            assert f"`{table.name}`" in text, f"table {table.name} missing from docs/model/data.md"
            continue
        columns = {column.name for column in table.c}
        extra, missing = drawn[table.name] - columns, columns - drawn[table.name]
        assert not extra, f"docs/model/data.md: {table.name} has no columns {extra}"
        assert not missing, f"columns of {table.name} missing from docs/model/data.md: {missing}"
