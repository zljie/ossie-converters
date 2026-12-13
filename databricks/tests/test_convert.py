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

import os

import pytest
import yaml
from conftest import assert_golden, fixture, warnings_of

from ossie_databricks import convert_ossie_model_from_databricks, convert_ossie_model_to_databricks
from ossie_databricks.result import WarningCode


def test_to_databricks_is_a_no_op():
    for name in ("retail.ossie.yaml", "databricks_first.ossie.yaml", "sources.ossie.yaml"):
        result = convert_ossie_model_to_databricks(fixture(name))
        assert result.value == fixture(name)
        assert result.warnings == []
    model = yaml.safe_load(fixture("retail.ossie.yaml"))
    assert yaml.safe_load(convert_ossie_model_to_databricks(model).value) == model


def test_from_databricks_fills_portable_expressions():
    result = convert_ossie_model_from_databricks(fixture("databricks_first.ossie.yaml"))
    model = yaml.safe_load(result.value)
    assert_golden("from_databricks", {"model": model, "warnings": warnings_of(result)})


def _filled(model):
    return yaml.safe_load(convert_ossie_model_from_databricks(model).value)


def _owners(model):
    owners = list(model.get("metrics") or [])
    for dataset in model["datasets"]:
        owners += [*dataset.get("fields", []), *dataset.get("metrics", [])]
    return owners


def _forms(expression):
    """Each (dialect, text) of an expression, with `sql` read as OSSIE_SQL_2026."""
    forms = {
        (entry["dialect"], entry["expression"])
        for entry in expression.get("nonportable_dialects", [])
    }
    return forms | ({("OSSIE_SQL_2026", expression["sql"])} if "sql" in expression else set())


def test_from_databricks_loses_nothing():
    model = yaml.safe_load(fixture("databricks_first.ossie.yaml"))
    filled = _filled(model)
    for before, after in zip(_owners(model), _owners(filled), strict=True):
        assert _forms(before["expression"]) <= _forms(after["expression"])
        assert {k: v for k, v in after.items() if k != "expression"} == {
            k: v for k, v in before.items() if k != "expression"
        }


def test_only_the_databricks_entry_is_read():
    """`sql` is the translation of the `DATABRICKS` entry; each other entry stays as it is."""
    model = yaml.safe_load(fixture("databricks_first.ossie.yaml"))
    filled = _filled(model)
    orders, customers = filled["datasets"]
    segment = model["datasets"][1]["fields"][1]["expression"]
    assert customers["fields"][1]["expression"] == {"sql": "UPPER(c_mktsegment)", **segment}
    # The package does not read an ANSI_SQL entry, so this field gets no `sql`.
    status = {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "o_orderstatus"}]}
    assert orders["fields"][5]["expression"] == status


def test_sql_takes_precedence_over_an_ossie_dialect_entry():
    model = yaml.safe_load(fixture("sources.ossie.yaml"))
    expression = {
        "sql": "o_orderkey",
        "nonportable_dialects": [
            {"dialect": "OSSIE_SQL_2026", "expression": "CAST(o_orderkey AS BIGINT)"},
            {"dialect": "DATABRICKS", "expression": "o_orderkey"},
        ],
    }
    model["datasets"][0]["fields"][0]["expression"] = expression
    filled = _filled(model)
    assert filled["datasets"][0]["fields"][0]["expression"] == expression


def test_from_databricks_keeps_a_portable_model():
    result = convert_ossie_model_from_databricks(fixture("sources.ossie.yaml"))
    assert yaml.safe_load(result.value) == yaml.safe_load(fixture("sources.ossie.yaml"))
    assert result.warnings == []


@pytest.mark.parametrize(
    "dialects", [("DATABRICKS_SQL",), ("SNOWFLAKE",), ("CUSTOM_SQL", "SNOWFLAKE")]
)
def test_from_databricks_reports_entries_it_cannot_read(dialects):
    """A schema-valid dialect name must not silently leave the portable expression missing."""

    def expression(sql):
        return {
            "nonportable_dialects": [
                {"dialect": dialect, "expression": sql} for dialect in dialects
            ]
        }

    model = {
        "version": "0.3.0.dev0",
        "name": "missing_portable",
        "datasets": [
            {
                "name": "f",
                "source": "physical_fact",
                "fields": [{"name": "x", "expression": expression("x")}],
                "metrics": [{"name": "total", "expression": expression("SUM(x)")}],
            }
        ],
        "metrics": [{"name": "grand_total", "expression": expression("SUM(f.x)")}],
    }
    result = convert_ossie_model_from_databricks(model)
    assert yaml.safe_load(result.value) == model
    assert len(result.warnings) == 3
    assert {warning.path for warning in result.warnings} == {
        "datasets[f].fields[x]",
        "datasets[f].metrics[total]",
        "metrics[grand_total]",
    }
    for warning in result.warnings:
        assert warning.code == WarningCode.PORTABLE_EXPRESSION_MISSING
        assert all(dialect in warning.message for dialect in dialects)


@pytest.mark.parametrize("portable", [True, False])
def test_from_databricks_does_not_warn_for_unused_unknown_entry(portable):
    expression = {
        "nonportable_dialects": [{"dialect": "DATABRICKS_SQL", "expression": "unread_text"}],
    }
    if portable:
        expression["sql"] = "x"
    else:
        expression["nonportable_dialects"].append({"dialect": "DATABRICKS", "expression": "x"})
    model = {
        "version": "0.3.0.dev0",
        "name": "has_portable",
        "datasets": [
            {
                "name": "f",
                "source": "physical_fact",
                "fields": [{"name": "x", "expression": expression}],
            }
        ],
    }
    result = convert_ossie_model_from_databricks(model)
    assert result.warnings == []
    converted = yaml.safe_load(result.value)["datasets"][0]["fields"][0]["expression"]
    assert converted["sql"] == "x"
    assert converted["nonportable_dialects"] == expression["nonportable_dialects"]


@pytest.mark.parametrize("unknown_entry", [False, True])
@pytest.mark.parametrize("dialect", ["OSSIE_SQL_2026", "ANSI_SQL"])
def test_from_databricks_keeps_an_existing_portable_dialect_entry(unknown_entry, dialect):
    """A portable dialect entry supplies a form without being copied to `sql`."""
    entries = [{"dialect": dialect, "expression": "x"}]
    if unknown_entry:
        entries.insert(0, {"dialect": "DATABRICKS_SQL", "expression": "unread_text"})
    model = {
        "version": "0.3.0.dev0",
        "name": "has_portable_entry",
        "datasets": [
            {
                "name": "f",
                "source": "physical_fact",
                "fields": [
                    {"name": "x", "expression": {"nonportable_dialects": entries}},
                ],
            }
        ],
    }
    result = convert_ossie_model_from_databricks(model)
    assert yaml.safe_load(result.value) == model
    # The default submodule still uses the legacy semantics; the migration CI
    # explicitly runs this suite with OSSIE_EXPECT_LEGACY_PORTABLE_ENTRY=0.
    expect_legacy = os.environ.get("OSSIE_EXPECT_LEGACY_PORTABLE_ENTRY", "1") == "1"
    if dialect == "OSSIE_SQL_2026" and not expect_legacy:
        assert len(result.warnings) == 1
        assert result.warnings[0].code == WarningCode.PORTABLE_EXPRESSION_MISSING
        assert result.warnings[0].path == "datasets[f].fields[x]"
    else:
        assert result.warnings == []
