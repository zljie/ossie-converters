# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

import copy
import json
import os
import re
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from ossie_databricks import _ossie
from ossie_databricks.expressions import DATABRICKS, OSSIE, parse, translate

FIXTURES = Path(__file__).parent / "fixtures"
_LICENSE = (Path(__file__).parent.parent / "pyproject.toml").read_text().split("\n\n")[0]


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def ossie_root() -> Path:
    return Path(_ossie._validator().__file__).resolve().parents[1]


class WideTableCase(NamedTuple):
    """A case of the wide table compliance suite (`compliance/wide_table/<name>.ost`)."""

    name: str
    # The lines of the comment that describes the case: its title, question, and rule.
    comment: list[str]
    # The data that the case connects to: `retail` or `stores`.
    data: str
    # The path of the model, relative to the suite.
    model_path: str
    model: dict[str, Any]
    query: dict[str, Any]
    # The code that the case raises, or None for a case that returns rows.
    error: str | None
    # The header and the rows of the expected result; a NULL is None.
    columns: list[str]
    rows: list[tuple[str | None, ...]]
    command: str
    json_names: list[str]


WIDE_TABLE = ossie_root() / "compliance" / "wide_table"
WIDE_TABLE_CASES = sorted(WIDE_TABLE.glob("*.ost"))


def wide_table_case(path: Path) -> WideTableCase:
    text = path.read_text(encoding="utf-8")
    model_path = re.search(r'modelFile\("[^"]*", "([^"]+)"\);', text).group(1)
    match = re.search(
        r'^(executeLower|executeJson)\("[^"]*", (\{.*?\})\);\n(.*?)\n\n',
        text,
        re.DOTALL | re.MULTILINE,
    )
    if match is None:
        raise ValueError(f"{path}: no supported OST query/result block")
    command, query, expected = match.groups()
    error = re.match(r"> error: (E_[A-Z_]+):", expected)
    table = [
        [cell.strip() or None for cell in line.strip("|").split("|")]
        for line in expected.splitlines()
        if line.startswith("|") and not line.startswith(("|_}", "|}"))
    ]
    json_names = []
    if error:
        columns, rows = [], []
    elif command == "executeJson":
        result = re.fullmatch(r"> \{_\|\n(.*?)\n\|_\} : string", expected, re.DOTALL)
        if result is None:
            raise ValueError(f"{path}: missing JSON result block")
        payload = json.loads(result.group(1))
        json_names = [column["name"] for column in payload["columns"]]
        columns = [column["sql_name"] for column in payload["columns"]]
        if len(set(json_names)) != len(json_names):
            raise ValueError(f"{path}: duplicate JSON result names")
        rows = []
        for row in payload["rows"]:
            if set(row) != set(json_names):
                raise ValueError(f"{path}: JSON row does not match result columns")
            rows.append(tuple(_result_cell(row[name]) for name in json_names))
    else:
        if not table:
            raise ValueError(f"{path}: missing SQL result table")
        columns, rows = table[0], [tuple(row) for row in table[1:]]
    comment = re.search(r"# -{70,}\n((?:#.*\n)+?)# -{70,}\n", text).group(1)
    return WideTableCase(
        name=path.stem,
        comment=[line.removeprefix("#").removeprefix(" ") for line in comment.splitlines()],
        data=re.search(r'connect\("([^"]+)"\);', text).group(1),
        model_path=model_path,
        model=yaml.safe_load((path.parent / model_path).read_text(encoding="utf-8")),
        query=json.loads(query),
        error=error and error.group(1),
        columns=columns,
        rows=rows,
        command=command,
        json_names=json_names,
    )


def _result_cell(value: Any) -> str | None:
    """Adapt a JSON scalar to the existing SQL-table comparison format."""
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (str, int, float)):
        return str(value)
    raise ValueError(f"Unsupported non-scalar result cell: {value!r}")


def assert_golden(name: str, value: Any) -> None:
    """Compare `value` with `fixtures/expected/<name>.yaml`; UPDATE_GOLDEN=1 rewrites it."""
    path = FIXTURES / "expected" / f"{name}.yaml"
    if os.environ.get("UPDATE_GOLDEN"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{_LICENSE}\n\n{_ossie.dump(value)}", encoding="utf-8")
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == value


def warnings_of(result) -> list[str]:
    return [str(warning) for warning in result.warnings]


def databricks_only(model: dict[str, Any], model_metrics: bool = True) -> dict[str, Any]:
    """The model with each expression written only as a DATABRICKS entry.

    Without `model_metrics`, a model-scoped metric keeps its expression: Databricks has no
    object for it, and the query compiler reads its OSSIE_SQL_2026 expression only.
    """
    model = copy.deepcopy(model)
    owners = list(model.get("metrics") or []) if model_metrics else []
    for dataset in model["datasets"]:
        owners += [*dataset.get("fields", []), *dataset.get("metrics", [])]
    for owner in owners:
        # The portability fixtures write some expressions as an OSSIE_SQL_2026 or an ANSI_SQL
        # entry, in the language of `sql`.
        expression = owner["expression"]
        text = expression.get("sql") or next(
            entry["expression"]
            for entry in expression["nonportable_dialects"]
            if entry["dialect"] in (OSSIE, "ANSI_SQL")
        )
        databricks = translate(parse(text, OSSIE), DATABRICKS)
        owner["expression"] = {
            "nonportable_dialects": [{"dialect": DATABRICKS, "expression": databricks}]
        }
    return model
