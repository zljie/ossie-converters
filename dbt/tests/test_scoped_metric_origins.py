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

"""Native AGG composition and conservative dataset-scope restoration."""

import sqlite3

import pytest
import sqlglot

from ossie import OssieNonportableExtension
from ossie_dbt.converter_issues import ConverterIssueType
from ossie_dbt.metric_origins import ORIGIN_KEY, without_origin_meta
from ossie_dbt.msi_to_ossie import MSIToOssieConverter
from ossie_dbt.ossie_to_msi import OssieToMSIConverter
from metricflow_semantic_interfaces.implementations.semantic_manifest import PydanticSemanticManifest
from metricflow_semantic_interfaces.implementations.metric import PydanticMetricInput
from metricflow_semantic_interfaces.type_enums import AggregationType, MetricType
from metricflow_semantic_interfaces.validations.semantic_manifest_validator import SemanticManifestValidator
from tests.helpers import _ossie_dataset, _ossie_doc, _ossie_field, _ossie_metric


def _doc(expression="100.0 * AGG(orders.accepted_units) / NULLIF(AGG(orders.ordered_units), 0)"):
    return _ossie_doc(
        datasets=[_ossie_dataset("orders", source="schema.orders", fields=[
            _ossie_field("id"), _ossie_field("status"),
            _ossie_field("accepted", "accepted_qty"),
            _ossie_field("ordered", "ordered_qty"),
            _ossie_field("ordered_on", is_time=True),
        ], primary_key=["id"], metrics=[
            _ossie_metric("accepted_units", "SUM(CASE WHEN status = 'confirmed' THEN accepted END)"),
            _ossie_metric("ordered_units", "SUM(CASE WHEN status = 'confirmed' THEN ordered END)"),
        ])],
        metrics=[_ossie_metric("fulfillment_pct", expression)],
    )


def _native(doc=None):
    converted = OssieToMSIConverter().convert(doc or _doc())
    assert converted.issues == []
    return converted.output


def _text(metric):
    return metric.expression.sql or metric.expression.nonportable_dialects[0].expression


def _stale(result):
    return {issue.element_name for issue in result.issues
            if issue.issue_type is ConverterIssueType.METRIC_ORIGIN_NOT_RESTORED}


def test_agg_exports_real_native_derived_and_validates():
    native = _native()
    assert SemanticManifestValidator().validate_semantic_manifest(native).errors == ()
    by_name = {metric.name: metric for metric in native.metrics}
    derived = by_name["fulfillment_pct"]
    assert derived.type is MetricType.DERIVED
    assert [item.name for item in derived.type_params.metrics] == ["accepted_units", "ordered_units"]
    assert derived.type_params.expr == "100.0 * accepted_units / NULLIF(ordered_units, 0)"
    assert by_name["accepted_units"].type_params.expr == "CASE WHEN status = 'confirmed' THEN accepted_qty END"
    assert by_name["accepted_units"].type_params.metric_aggregation_params.semantic_model == "orders"


@pytest.mark.parametrize("rows,expected", [
    ([("confirmed", 90, 100), ("confirmed", 55, 50), ("cancelled", 99, 100)], (145, 150, 100 * 145 / 150)),
    ([("confirmed", 0, 0)], (0, 0, None)),
    ([("confirmed", 105, 100)], (105, 100, 105.0)),
])
def test_native_numbers_without_reverse_conversion_or_provenance(rows, expected):
    """Evaluate the emitted expressions directly, with an independent numerical oracle."""
    native = _native()
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE orders(status TEXT, accepted_qty REAL, ordered_qty REAL)")
        connection.executemany("INSERT INTO orders VALUES (?, ?, ?)", rows)
        simple = [metric for metric in native.metrics if metric.type is MetricType.SIMPLE]
        select = ", ".join(
            f"{metric.type_params.metric_aggregation_params.agg.value}({metric.type_params.expr}) AS {metric.name}"
            for metric in simple
        )
        derived = next(metric for metric in native.metrics if metric.type is MetricType.DERIVED)
        sql = f"SELECT accepted_units, ordered_units, {derived.type_params.expr} FROM (SELECT {select} FROM orders)"
        assert connection.execute(sql).fetchone() == expected


def test_unchanged_native_round_trip_restores_scopes_and_authored_expressions():
    original = _doc()
    native = _native(original)
    before = native.json()
    returned = MSIToOssieConverter().convert(native)
    assert returned.issues == []
    assert returned.output.datasets[0].metrics == original.datasets[0].metrics
    assert returned.output.metrics == original.metrics
    assert native.json() == before
    # Repeat conversion without accumulating converter provenance in Ossie payloads.
    again = MSIToOssieConverter().convert(_native(returned.output))
    assert again.issues == []
    assert again.output.datasets[0].metrics == original.datasets[0].metrics
    assert again.output.metrics == original.metrics


def test_serialized_native_retains_valid_scope():
    native = PydanticSemanticManifest.parse_raw(_native().json())
    result = MSIToOssieConverter().convert(native)
    assert result.issues == []
    assert result.output.datasets[0].metrics == _doc().datasets[0].metrics


def test_removing_all_provenance_uses_flat_native_definitions():
    native = _native()
    for metric in native.metrics:
        metric.config.meta = without_origin_meta(metric.config.meta)
    result = MSIToOssieConverter().convert(native)
    assert result.issues == []
    assert result.output.datasets[0].metrics is None
    assert {metric.name for metric in result.output.metrics} == {"accepted_units", "ordered_units", "fulfillment_pct"}
    assert all("AGG(" not in _text(metric).upper() for metric in result.output.metrics)


@pytest.mark.parametrize("change", ["expression", "aggregation", "source", "binding", "origin_payload", "version"])
def test_native_or_origin_edits_never_restore_old_expression(change):
    native = _native()
    accepted = next(metric for metric in native.metrics if metric.name == "accepted_units")
    if change == "expression":
        accepted.type_params.expr = "2 * accepted_qty"
    elif change == "aggregation":
        accepted.type_params.metric_aggregation_params.agg = AggregationType.MAX
    elif change == "source":
        native.semantic_models[0].node_relation.alias = "edited_orders"
    elif change == "binding":
        next(dimension for dimension in native.semantic_models[0].dimensions if dimension.name == "accepted").expr = "edited_qty"
    elif change == "origin_payload":
        accepted.config.meta["ossie"][ORIGIN_KEY]["metric"]["description"] = "tampered"
    elif change == "version":
        accepted.config.meta["ossie"][ORIGIN_KEY]["version"] = 99
    result = MSIToOssieConverter().convert(native)
    assert {"accepted_units", "fulfillment_pct"} <= _stale(result)
    roots = {metric.name: metric for metric in result.output.metrics}
    assert "accepted_units" in roots and "fulfillment_pct" in roots
    assert "AGG(" not in _text(roots["fulfillment_pct"]).upper()
    assert not any(metric.name == "accepted_units" for metric in result.output.datasets[0].metrics or [])
    if change == "aggregation":
        assert "MAX(" in _text(roots["accepted_units"])


def test_derived_edit_keeps_new_native_expression():
    native = _native()
    derived = next(metric for metric in native.metrics if metric.name == "fulfillment_pct")
    derived.type_params.expr = "200.0 * accepted_units / NULLIF(ordered_units, 0)"
    result = MSIToOssieConverter().convert(native)
    assert _stale(result) == {"fulfillment_pct"}
    assert "200.0" in _text(result.output.metrics[0])
    assert result.output.datasets[0].metrics == _doc().datasets[0].metrics


def test_removed_dependency_marker_prevents_dangling_agg():
    native = _native()
    accepted = next(metric for metric in native.metrics if metric.name == "accepted_units")
    accepted.config.meta = without_origin_meta(accepted.config.meta)
    result = MSIToOssieConverter().convert(native)
    assert _stale(result) == {"fulfillment_pct"}
    assert all("AGG(" not in _text(metric).upper() for metric in result.output.metrics)


def test_non_object_ossie_metadata_is_not_overwritten():
    doc = _doc()
    metric = doc.datasets[0].metrics[0].model_copy(update={"nonportable_extensions": [
        OssieNonportableExtension(vendor_name="DBT", data={"meta": {"ossie": "author value"}})
    ]})
    doc = doc.model_copy(update={"datasets": [doc.datasets[0].model_copy(update={
        "metrics": [metric, doc.datasets[0].metrics[1]]
    })]})
    forward = OssieToMSIConverter().convert(doc)
    assert _stale(forward) == {"accepted_units"}
    accepted = next(metric for metric in forward.output.metrics if metric.name == "accepted_units")
    assert accepted.config.meta == {"ossie": "author value"}
    backward = MSIToOssieConverter().convert(forward.output)
    assert _stale(backward) == {"fulfillment_pct"}


def test_user_metadata_survives_scope_restoration():
    doc = _doc()
    metric = doc.datasets[0].metrics[0].model_copy(update={"nonportable_extensions": [
        OssieNonportableExtension(vendor_name="DBT", data={"meta": {"team": "procurement", "ossie": {"note": "keep"}}})
    ]})
    doc = doc.model_copy(update={"datasets": [doc.datasets[0].model_copy(update={
        "metrics": [metric, doc.datasets[0].metrics[1]]
    })]})
    result = MSIToOssieConverter().convert(_native(doc))
    assert result.issues == []
    assert result.output.datasets[0].metrics[0] == metric


@pytest.mark.parametrize("expression", [
    "AGG(orders.missing)", "AGG(source.accepted_units)",
    "AGG(orders.accepted_units) + orders.accepted", "AGG(orders.accepted_units + orders.ordered_units)",
    "SUM(AGG(orders.accepted_units))", "MYSTERY(AGG(orders.accepted_units))",
    "AGG(orders.accepted_units) OVER ()",
])
def test_unsupported_agg_never_invents_native_semantics(expression):
    result = OssieToMSIConverter().convert(_doc(expression))
    assert {issue.issue_type for issue in result.issues} == {ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION}
    assert {metric.name for metric in result.output.metrics} == {"accepted_units", "ordered_units"}


def test_cross_dataset_agg_is_explicitly_unsupported():
    doc = _doc("AGG(orders.accepted_units) / AGG(returns.returned_units)")
    returns = _ossie_dataset("returns", fields=[_ossie_field("amount"), _ossie_field("ordered_on", is_time=True)],
                             metrics=[_ossie_metric("returned_units", "SUM(amount)")])
    doc = doc.model_copy(update={"datasets": [*doc.datasets, returns]})
    result = OssieToMSIConverter().convert(doc)
    assert {issue.issue_type for issue in result.issues} == {ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION}
    assert {metric.name for metric in result.output.metrics} == {"accepted_units", "ordered_units", "returned_units"}


def test_single_agg_and_repeated_references_use_one_native_input():
    for expression in ("AGG(orders.accepted_units)", "AGG(orders.accepted_units) + AGG(orders.accepted_units)"):
        native = _native(_doc(expression))
        derived = next(metric for metric in native.metrics if metric.type is MetricType.DERIVED)
        assert [item.name for item in derived.type_params.metrics] == ["accepted_units"]
        result = MSIToOssieConverter().convert(native)
        assert result.issues == []
        assert result.output.metrics == _doc(expression).metrics


def test_derived_literal_and_comment_matching_input_name_remain_unchanged():
    native = _native(_doc(
        "CASE WHEN 'accepted_units' LIKE 'accepted%' THEN AGG(orders.accepted_units) ELSE 0 END"
    ))
    for metric in native.metrics:
        metric.config.meta = without_origin_meta(metric.config.meta)
    derived = next(metric for metric in native.metrics if metric.type is MetricType.DERIVED)
    derived.type_params.expr += " /* accepted_units */"
    result = MSIToOssieConverter().convert(native)
    assert result.issues == []
    expression = _text(next(metric for metric in result.output.metrics if metric.name == "fulfillment_pct"))
    assert "'accepted_units' LIKE 'accepted%'" in expression
    assert "/* accepted_units */" in expression
    assert sqlglot.parse_one(expression) is not None


def test_quoted_derived_input_is_replaced_without_identifier_quotes():
    native = _native()
    derived = next(metric for metric in native.metrics if metric.type is MetricType.DERIVED)
    derived.type_params.expr = '"accepted_units" + 1'
    result = MSIToOssieConverter().convert(native)
    expression = _text(result.output.metrics[0])
    assert "SUM(" in expression
    assert '"SUM(' not in expression
    assert sqlglot.parse_one(expression) is not None


def test_derived_input_alias_does_not_replace_a_matching_function_name():
    native = _native()
    derived = next(metric for metric in native.metrics if metric.type is MetricType.DERIVED)
    derived.type_params.metrics = [PydanticMetricInput(name="accepted_units", alias="round", filter=None)]
    derived.type_params.expr = "round(round, 0)"
    result = MSIToOssieConverter().convert(native)
    expression = _text(result.output.metrics[0])
    assert expression.startswith("round(SUM(")
    assert isinstance(sqlglot.parse_one(expression), sqlglot.exp.Round)


def test_ambiguous_name_used_only_as_a_literal_is_not_an_expression_reference():
    native = _native()
    derived = next(metric for metric in native.metrics if metric.type is MetricType.DERIVED)
    derived.type_params.metrics = [
        PydanticMetricInput(name=name, alias="shared", filter=None)
        for name in ("accepted_units", "ordered_units")
    ]
    derived.type_params.expr = "CASE WHEN 'shared' = 'shared' THEN 7 ELSE 0 END"
    result = MSIToOssieConverter().convert(native)
    assert _text(result.output.metrics[0]) == derived.type_params.expr
    assert not any(issue.issue_type is ConverterIssueType.AMBIGUOUS_REFERENCE_METRIC_DROPPED
                   for issue in result.issues)


def test_unparseable_native_derived_reports_loss_without_replaying_origin():
    native = _native()
    derived = next(metric for metric in native.metrics if metric.type is MetricType.DERIVED)
    derived.type_params.expr = "CASE"
    result = MSIToOssieConverter().convert(native)
    assert result.output.metrics is None
    assert any(issue.issue_type is ConverterIssueType.UNSUPPORTED_METRIC_EXPRESSION
               and issue.element_name == "fulfillment_pct" for issue in result.issues)
