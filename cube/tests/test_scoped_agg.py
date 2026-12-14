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

"""Model-level AGG must reference a generated measure, never a physical column."""

import copy

import pytest
import yaml
from _util import by_name

from ossie_cube import IssueType, convert_cube_to_ossie, convert_ossie_to_cube


def procurement(expression, *, local_name="accepted_units", model_name="fulfillment_pct"):
    return {
        "version": "0.3.0.dev0",
        "name": "procurement",
        "datasets": [{
            "name": "order_lines",
            "source": "procurement.order_lines",
            "primary_key": ["line_id"],
            "fields": [
                {"name": "line_id", "expression": {"sql": "line_id"}, "datatype": "String"},
                {"name": "accepted_qty", "expression": {"sql": "accepted_qty"}, "datatype": "Integer"},
                {"name": "ordered_qty", "expression": {"sql": "ordered_qty"}, "datatype": "Integer"},
            ],
            "metrics": [
                {"name": local_name, "expression": {"sql": "SUM(accepted_qty)"}},
                {"name": "ordered_units", "expression": {"sql": "SUM(ordered_qty)"}},
            ],
        }],
        "metrics": [{"name": model_name, "expression": {"sql": expression}}],
    }


def export(document):
    files, issues = convert_ossie_to_cube(
        yaml.safe_dump(document, sort_keys=False), base_cube="order_lines")
    cube = yaml.safe_load(files["model/cubes/order_lines.yml"])["cubes"][0]
    return files, by_name(cube["measures"]), issues


@pytest.mark.parametrize("expression, expected", [
    ("100.0 * AGG(order_lines.accepted_units) / NULLIF(AGG(order_lines.ordered_units), 0)",
     "100.0 * {accepted_units} / NULLIF({ordered_units}, 0)"),
    ("AGG(order_lines.accepted_units)", "{accepted_units}"),
    ("COALESCE(AGG(order_lines.accepted_units), 0)", "COALESCE({accepted_units}, 0)"),
    ("CASE WHEN 'AGG(order_lines.accepted_units)' LIKE 'AGG%' "
     "THEN AGG(order_lines.accepted_units) ELSE 7 END",
     "CASE WHEN 'AGG(order_lines.accepted_units)' LIKE 'AGG%' "
     "THEN {accepted_units} ELSE 7 END"),
])
def test_model_agg_binds_measures_and_preserves_literals(expression, expected):
    files, measures, issues = export(procurement(expression))
    assert not issues.of_type(IssueType.DROPPED_NO_CUBE_EQUIVALENT)
    assert measures["fulfillment_pct"]["type"] == "number"
    assert measures["fulfillment_pct"]["sql"] == expected
    returned, _ = convert_cube_to_ossie(files)
    restored = by_name(yaml.safe_load(returned)["metrics"])
    assert restored["fulfillment_pct"]["expression"] == {"sql": expression}


def test_agg_resolves_quoted_local_names_after_native_sanitization():
    _, measures, issues = export(procurement(
        'AGG("order_lines"."Accepted Units")', local_name="Accepted Units"))
    assert measures["fulfillment_pct"]["sql"] == "{accepted_units}"
    assert not issues.of_type(IssueType.DROPPED_NO_CUBE_EQUIVALENT)


def test_agg_uses_allocated_native_name_when_model_metric_occupies_local_name():
    document = procurement("AGG(order_lines.accepted_units)")
    document["metrics"].insert(0, {
        "name": "accepted_units", "expression": {"sql": "MAX(order_lines.accepted_qty)"},
    })
    _, measures, _ = export(document)
    assert measures["fulfillment_pct"]["sql"] == "{order_lines__accepted_units}"
    assert measures["order_lines__accepted_units"]["type"] == "sum"
    assert measures["accepted_units"]["type"] == "max"


@pytest.mark.parametrize("expression, reason", [
    ("AGG(order_lines.accepted_qty)", "missing or unexportable"),
    ("AGG(order_lines.absent)", "missing or unexportable"),
    ("AGG(accepted_units)", "qualified dataset metric"),
    ("AGG(SUM(order_lines.accepted_qty))", "qualified dataset metric"),
    ("SUM(AGG(order_lines.accepted_units))", "must be scalar"),
    ("AGG(order_lines.accepted_units) + order_lines.accepted_qty", "must be scalar"),
    ("AGG(order_lines.accepted_units) OVER ()", "must be scalar"),
    ("AGG(order_lines.accepted_units) + (SELECT 1)", "must be scalar"),
])
def test_unsupported_agg_has_a_diagnostic_instead_of_broken_database_sql(expression, reason):
    _, measures, issues = export(procurement(expression))
    assert "fulfillment_pct" not in measures
    diagnostics = issues.of_type(IssueType.DROPPED_NO_CUBE_EQUIVALENT)
    assert len(diagnostics) == 1
    assert reason in str(diagnostics[0])


def test_cross_dataset_agg_is_explicitly_rejected():
    document = procurement("AGG(order_lines.accepted_units) + AGG(other.accepted_units)")
    other = copy.deepcopy(document["datasets"][0])
    other.update(name="other", source="procurement.other")
    document["datasets"].append(other)
    _, measures, issues = export(document)
    assert "fulfillment_pct" not in measures
    assert any("across datasets" in str(i) for i in issues)


def test_editing_native_agg_does_not_restore_old_parked_expression():
    files, _, _ = export(procurement("AGG(order_lines.accepted_units)"))
    path = "model/cubes/order_lines.yml"
    cube = yaml.safe_load(files[path])
    measures = by_name(cube["cubes"][0]["measures"])
    measures["fulfillment_pct"]["sql"] = "2 * {accepted_units}"
    files[path] = yaml.safe_dump(cube, sort_keys=False)
    returned, issues = convert_cube_to_ossie(files)
    current = by_name(yaml.safe_load(returned)["metrics"])["fulfillment_pct"]["expression"]
    assert current != {"sql": "AGG(order_lines.accepted_units)"}
    assert "2" in str(current)
    assert any("changed" in str(i).lower() for i in issues)


@pytest.mark.parametrize("direction", ["ManyToOne", "OneToMany"])
def test_agg_view_is_rooted_on_fact_rows_for_equivalent_relationship_directions(direction):
    document = procurement("AGG(order_lines.accepted_units)")
    suppliers = {
        "name": "suppliers", "source": "procurement.suppliers", "primary_key": ["code"],
        "fields": [{"name": "code", "expression": {"sql": "code"}, "datatype": "String"}],
    }
    document["datasets"].append(suppliers)
    document["datasets"][0]["fields"].append({
        "name": "supplier_code", "expression": {"sql": "supplier_code"}, "datatype": "String",
    })
    rel = {"name": "supplier", "from": "order_lines", "to": "suppliers",
           "from_columns": ["supplier_code"], "to_columns": ["code"], "cardinality": "ManyToOne"}
    if direction == "OneToMany":
        rel["from"], rel["to"] = rel["to"], rel["from"]
        rel["from_columns"], rel["to_columns"] = rel["to_columns"], rel["from_columns"]
        rel["cardinality"] = direction
    document["relationships"] = [rel]
    files, _ = convert_ossie_to_cube(yaml.safe_dump(document, sort_keys=False))
    cube = yaml.safe_load(files["model/cubes/order_lines.yml"])["cubes"][0]
    assert cube["joins"] == [{"name": "suppliers", "sql": "{CUBE}.supplier_code = {suppliers}.code",
                              "relationship": "many_to_one"}]
    view = yaml.safe_load(files["model/views/procurement.yml"])["views"][0]
    assert [c["join_path"] for c in view["cubes"]] == ["order_lines", "order_lines.suppliers"]
    returned, _ = convert_cube_to_ossie(files)
    again, _ = convert_ossie_to_cube(returned)
    assert yaml.safe_load(again["model/views/procurement.yml"]) == yaml.safe_load(files["model/views/procurement.yml"])
