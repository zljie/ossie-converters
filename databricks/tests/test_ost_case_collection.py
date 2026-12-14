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

"""Regression tests for the OST fixture reader, independent of a live workspace."""

from pathlib import Path

import pytest
from conftest import WIDE_TABLE_CASES, wide_table_case


@pytest.mark.parametrize("path", WIDE_TABLE_CASES, ids=lambda path: path.stem)
def test_fixture_collection(path: Path):
    case = wide_table_case(path)
    assert case.command in ("executeLower", "executeJson")
    assert case.name == path.stem
    if case.error is None:
        assert case.columns
        assert all(len(row) == len(case.columns) for row in case.rows)
    if case.command == "executeJson" and case.error is None:
        assert len(case.json_names) == len(case.columns)
        assert len(set(case.json_names)) == len(case.json_names)


def _write_case(tmp_path: Path, expected: str) -> Path:
    (tmp_path / "model.yaml").write_text("name: m\n", encoding="utf-8")
    path = tmp_path / "case.ost"
    path.write_text(
        'connect("retail");\n'
        'modelFile("m", "model.yaml");\n'
        "# " + "-" * 76 + "\n"
        "# Test fixture\n"
        "# " + "-" * 76 + "\n"
        'executeJson("m", {"metrics": ["orders.total", "returns.total"]});\n'
        + expected + "\n\n",
        encoding="utf-8",
    )
    return path


def test_json_result_keeps_duplicate_sql_names_and_declared_order(tmp_path: Path):
    path = _write_case(
        tmp_path,
        '> {_|\n{"columns": ['
        '{"name": "orders.total", "sql_name": "total"},'
        '{"name": "returns.total", "sql_name": "total"}],'
        '"rows": [{"returns.total": null, "orders.total": 145}]}\n|_} : string',
    )
    case = wide_table_case(path)
    assert case.command == "executeJson"
    assert case.json_names == ["orders.total", "returns.total"]
    assert case.columns == ["total", "total"]
    assert case.rows == [("145", None)]


@pytest.mark.parametrize("code", ["E_NAME_COLLISION", "E_CROSS_DATASET_FILTER"])
def test_json_error_keeps_its_binding_and_code(tmp_path: Path, code: str):
    case = wide_table_case(_write_case(tmp_path, f"> error: {code}: diagnostic"))
    assert case.command == "executeJson"
    assert case.error == code
    assert case.columns == case.rows == []


def test_malformed_json_result_fails_instead_of_disappearing(tmp_path: Path):
    with pytest.raises(ValueError, match="missing JSON result block"):
        wide_table_case(_write_case(tmp_path, "> not a JSON result"))
