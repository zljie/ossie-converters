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

"""Run the procurement fixture through dbt build and actual MetricFlow queries.

This uses the official dbt AdapterBackedSqlClient, not an explain-only client.
The authored SELECT source is built unchanged as a dbt view. Only its physical
deployment binding and explicit DBT time configuration are added to the model.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
import csv
from datetime import date, datetime
from decimal import Decimal
import hashlib
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import traceback


def normalize(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (tuple, list)):
        return [normalize(item) for item in value]
    if isinstance(value, dict):
        return {key: normalize(item) for key, item in value.items()}
    return value


def without_meta(value):
    if isinstance(value, dict):
        return {key: without_meta(item) for key, item in value.items() if key != "meta"}
    if isinstance(value, list):
        return [without_meta(item) for item in value]
    return value


def git_revision(path):
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--core", type=Path)
    args = parser.parse_args()
    if args.core:
        sys.path.insert(0, str(args.core.resolve() / "python/src"))
    import yaml
    from ossie import OssieSemanticModel
    from ossie_dbt import OssieToMSIConverter, MSIToOssieConverter
    from ossie_dbt.metric_origins import ORIGIN_KEY, without_origin_meta
    from dbt_metricflow.cli.cli_configuration import CLIConfiguration
    from dbt_metricflow.cli.dbt_connectors.adapter_backed_client import AdapterBackedSqlClient
    from metricflow.engine.metricflow_engine import MetricFlowEngine, MetricFlowQueryRequest
    from metricflow_semantics.model.semantic_manifest_lookup import SemanticManifestLookup
    from metricflow_semantics.model.dbt_manifest_parser import parse_manifest_from_dbt_generated_manifest

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    project = output / "dbt_project"
    for folder in ("models", "seeds", "target"):
        (project / folder).mkdir(parents=True, exist_ok=True)
    source_path = args.source.resolve()
    original_bytes = source_path.read_bytes()
    original = yaml.safe_load(original_bytes)
    authored_query = original["datasets"][0]["source"]
    assert authored_query.lstrip().upper().startswith("SELECT ")
    repo = Path(__file__).resolve().parents[2]
    report = {
        "converter_revision": git_revision(repo),
        "converter_tree": subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip(),
        "core_revision": git_revision(args.core or repo / "ossie"),
        "fixture_revision": git_revision(source_path.parent),
        "fixture_sha256": hashlib.sha256(original_bytes).hexdigest(),
        "authored_source_sha256": hashlib.sha256(authored_query.encode()).hexdigest(),
        "versions": {name: version(name) for name in (
            "dbt-core", "dbt-duckdb", "dbt-metricflow", "metricflow", "duckdb", "sqlglot", "pydantic"
        )},
        "execution": "dbt build + official mf query CLI + MetricFlowEngine.query through AdapterBackedSqlClient/dbt-duckdb",
        "deployment_bindings": {
            "order_lines_source": "procurement_test.order_lines_model (dbt view containing the unchanged authored SELECT)",
            "aggregation_time_dimension": "planned_receipt_date",
            "time_spine": "procurement_test.time_spine.date_day; day; 2026-10-01 through 2026-12-31",
            "changed_metric_or_field_expressions": False,
        },
        "cases": [], "origin_guards": [], "commands": [], "conversion_issues": [],
        "known_semantic_losses": [],
    }

    def persist():
        (output / "results.json").write_text(json.dumps(normalize(report), indent=2) + "\n")

    def run_command(name, command):
        env = dict(os.environ, DBT_SEND_ANONYMOUS_USAGE_STATS="false", DBT_PARTIAL_PARSE="false",
                   DBT_PROFILES_DIR=str(project), DBT_PROJECT_DIR=str(project))
        proc = subprocess.run(command, cwd=project, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        (output / (name + ".log")).write_text(proc.stdout)
        report["commands"].append({"name": name, "argv": command, "exit_code": proc.returncode})
        print("NATIVE_COMMAND", name, proc.returncode, flush=True)
        if proc.returncode:
            print(proc.stdout, flush=True)
        assert proc.returncode == 0, name

    try:
        # Keep the original source text and metrics intact; only bind deployment.
        (output / "original_model.yaml").write_bytes(original_bytes)
        (project / "models/order_lines_model.sql").write_text(authored_query)
        (project / "models/order_lines_model_edited.sql").write_text(
            "SELECT * REPLACE (accepted_qty * 2 AS accepted_qty) FROM {{ ref('order_lines_model') }}\n"
        )
        (project / "models/time_spine.sql").write_text(
            "SELECT CAST(d AS DATE) AS date_day FROM generate_series("
            "DATE '2026-10-01', DATE '2026-12-31', INTERVAL 1 DAY) AS t(d)\n"
        )
        project_config = {
            "name": "procurement_native", "version": "1.0.0", "config-version": 2,
            "profile": "procurement_native", "model-paths": ["models"], "seed-paths": ["seeds"],
            "models": {"procurement_native": {"+schema": "test", "+materialized": "view"}},
            "seeds": {"procurement_native": {"order_lines": {"+column_types": {
                "line_id": "VARCHAR", "supplier_code": "VARCHAR", "status": "VARCHAR",
                "planned_receipt_date": "DATE", "item_code": "VARCHAR",
                "ordered_qty": "INTEGER", "accepted_qty": "INTEGER",
            }}}},
        }
        (project / "dbt_project.yml").write_text(yaml.safe_dump(project_config, sort_keys=False))
        (project / "profiles.yml").write_text(yaml.safe_dump({"procurement_native": {
            "target": "local", "outputs": {"local": {"type": "duckdb",
                "path": str(output / "warehouse.duckdb"), "schema": "procurement", "threads": 1}}
        }}, sort_keys=False))
        (project / "seeds/suppliers.csv").write_text(
            "supplier_id,supplier_code,supplier_name\nS01,V01,North Supply\nS02,V02,South Supply\n"
        )
        (project / "seeds/order_lines.csv").write_text(
            "line_id,supplier_code,status,planned_receipt_date,item_code,ordered_qty,accepted_qty\n"
            "A,V01,confirmed,2026-11-01,M01,100,90\nB,V01,confirmed,2026-11-30,M01,50,55\n"
            "C,V01,received,2026-11-15,M01,20,0\nD,V02,confirmed,2026-11-15,M01,100,105\n"
            "E,V01,confirmed,2026-12-01,M01,10,15\nF,V01,confirmed,2026-10-31,M01,0,0\n"
        )
        dbt = str(Path(sys.executable).parent / "dbt")
        mf = str(Path(sys.executable).parent / "mf")
        # The authored source names a physical table rather than a dbt ref, so
        # load that table first without rewriting the user's SQL to add lineage.
        run_command("dbt-seed", [dbt, "seed", "--profiles-dir", str(project), "--project-dir", str(project)])
        run_command("dbt-build", [dbt, "build", "--profiles-dir", str(project), "--project-dir", str(project)])
        assert (project / "models/order_lines_model.sql").read_text() == authored_query

        def deployment_model(direction, extra=False):
            model = deepcopy(original)
            dataset = model["datasets"][0]
            dataset["source"] = "procurement_test.order_lines_model"
            dataset.setdefault("nonportable_extensions", []).append({"vendor_name": "DBT", "data": {
                "defaults": {"agg_time_dimension": "planned_receipt_date"}
            }})
            model.setdefault("nonportable_extensions", []).append({"vendor_name": "DBT", "data": {"time_spines": [{
                "node_relation": {"schema_name": "procurement_test", "alias": "time_spine"},
                "primary_column": {"name": "date_day", "time_granularity": "day"},
            }]}})
            if direction == "OneToMany":
                relationship = model["relationships"][0]
                relationship["from"], relationship["to"] = relationship["to"], relationship["from"]
                relationship["from_columns"], relationship["to_columns"] = relationship["to_columns"], relationship["from_columns"]
                relationship["cardinality"] = direction
            if extra:
                model["metrics"].extend([
                    {"name": "derived_literal_guard", "expression": {"sql":
                        "CASE WHEN 'accepted_units' LIKE 'accepted%' THEN AGG(order_lines.accepted_units) ELSE 0 END"}},
                    {"name": "joined_literal_guard", "expression": {"sql":
                        "SUM(CASE WHEN suppliers.supplier_name = 'ossie_ref_0' THEN order_lines.accepted_qty END)"}},
                    {"name": "joined_time_guard", "expression": {"sql":
                        "SUM(CASE WHEN suppliers.supplier_name = 'North Supply' AND "
                        "order_lines.planned_receipt_date >= DATE '2026-11-01' AND "
                        "order_lines.planned_receipt_date < DATE '2026-12-01' THEN order_lines.accepted_qty END)"}},
                ])
            return model

        def export(direction, extra=False):
            model = deployment_model(direction, extra)
            result = OssieToMSIConverter().convert(OssieSemanticModel.model_validate(model))
            issues = {(issue.issue_type.value, issue.element_name) for issue in result.issues}
            expected_issues = ({("FILTER_GROUP_SEMANTICS_LOSS", "joined_literal_guard"),
                                ("FILTER_GROUP_SEMANTICS_LOSS", "joined_time_guard")} if extra else set())
            assert issues == expected_issues, result.issues
            report["conversion_issues"].append({"direction": direction, "extra": extra,
                "issues": [{"issue_type": issue.issue_type.value, "element_name": issue.element_name}
                           for issue in result.issues]})
            stem = direction + ("-extra" if extra else "")
            (output / (stem + "-deployment.yaml")).write_text(yaml.safe_dump(model, sort_keys=False))
            (output / (stem + "-native.json")).write_text(result.output.json(by_alias=True, exclude_none=True, indent=2))
            return result.output

        metric_names = ["eligible_lines", "distinct_eligible_lines", "accepted_units", "ordered_units", "fulfillment_pct"]
        base_manifest = export("ManyToOne")
        (project / "target/semantic_manifest.json").write_text(base_manifest.json(by_alias=True, exclude_none=True))
        run_command("mf-query-cli", [mf, "query", "--metrics", ",".join(metric_names), "--group-by",
            "supplier_code__supplier_name,metric_time__month", "--csv", str(output / "mf-query.csv")])
        with (output / "mf-query.csv").open() as stream:
            cli_rows = list(csv.DictReader(stream))
        assert len(cli_rows) == 4, cli_rows
        cli_north = next(row for row in cli_rows if row["supplier_code__supplier_name"] == "North Supply"
                         and row["metric_time__month"].startswith("2026-11"))
        assert float(cli_north["eligible_lines"]) == float(cli_north["distinct_eligible_lines"]) == 2
        assert float(cli_north["accepted_units"]) == 145 and float(cli_north["ordered_units"]) == 150
        assert math.isclose(float(cli_north["fulfillment_pct"]), 100 * 145 / 150)
        report["mf_cli_rows"] = cli_rows

        config = CLIConfiguration()
        config.setup(dbt_profiles_path=project, dbt_project_path=project, configure_file_logging=False)
        client = config.sql_client
        assert isinstance(client, AdapterBackedSqlClient), type(client)
        report["sql_client_class"] = type(client).__module__ + "." + type(client).__name__
        report["adapter_class"] = type(config.dbt_artifacts.adapter).__module__ + "." + type(config.dbt_artifacts.adapter).__name__

        def engine_for(manifest, strip=False):
            payload = json.loads(manifest.json(by_alias=True, exclude_none=True))
            if strip:
                payload = without_meta(payload)
            native = parse_manifest_from_dbt_generated_manifest(json.dumps(payload))
            return MetricFlowEngine(SemanticManifestLookup(native), client)

        def native_case(label, engine, metrics, groups, where, verify, kind="acceptance"):
            entry = {"case": label, "method": "MetricFlowEngine.query", "metrics": metrics,
                     "group_by": groups, "where": where, "kind": kind}
            try:
                result = engine.query(MetricFlowQueryRequest.create(
                    metric_names=metrics, group_by_names=groups, where_constraints=where or None))
                assert result.result_df is not None
                table = result.result_df
                records = [dict(zip(table.column_names, row)) for row in table.rows]
                entry["rows"] = normalize(records)
                sql_file = label.replace("/", "-") + ".sql"
                (output / sql_file).write_text(result.sql)
                entry["executed_sql_file"] = sql_file
                verify(records)
                entry["passed"] = True
            except Exception as error:
                entry["passed"] = False
                entry["error"] = repr(error)
                entry["traceback"] = traceback.format_exc()
            report["cases"].append(entry)
            print("METRICFLOW_NATIVE_CASE", json.dumps(entry, default=str), flush=True)
            persist()
            return entry

        def values(expected):
            def verify(rows):
                assert len(rows) == 1, rows
                for key, target in expected.items():
                    actual = rows[0][key]
                    assert (actual is None if target is None else actual is not None
                            and math.isclose(float(actual), target, rel_tol=1e-8, abs_tol=1e-8)), (key, actual, target)
            return verify

        month = "{{ TimeDimension('metric_time', 'day') }} >= '2026-11-01' AND {{ TimeDimension('metric_time', 'day') }} < '2026-12-01'"
        north = "{{ Dimension('supplier_code__supplier_name') }} = 'North Supply'"
        standard = dict(zip(metric_names, [2, 2, 145, 150, 100 * 145 / 150]))
        def monthly(rows, edges=False):
            expected = {("North Supply", "2026-10"): [1, 1, 0, 0, None],
                        ("North Supply", "2026-11"): [2, 2, 145, 150, 100 * 145 / 150],
                        ("South Supply", "2026-11"): [1, 1, 105, 100, 105],
                        ("North Supply", "2026-12"): [1, 1, 15, 10, 150]}
            if edges:
                expected.update({("ossie_ref_0", "2026-11"): [1, 1, 7, 8, 87.5],
                                 (None, "2026-11"): [2, 2, 25, 50, 50]})
            assert len(rows) == len(expected), rows
            for row in rows:
                key = (row["supplier_code__supplier_name"], str(row["metric_time__month"])[:7])
                values(dict(zip(metric_names, expected.pop(key))))([row])
            assert not expected

        def flags(rows):
            found = {row["line_id"]: row["line_id__needs_review"] for row in rows}
            assert found == {"B": True, "D": False}, rows

        for direction in ("ManyToOne", "OneToMany"):
            manifest = export(direction)
            for metadata in ("original", "removed"):
                engine = engine_for(manifest, strip=metadata == "removed")
                label = direction + "/" + metadata
                native_case(label + "/monthly", engine, metric_names, ["supplier_code__supplier_name", "metric_time__month"], [], monthly)
                native_case(label + "/north-november", engine, metric_names, [], [month + " AND " + north], values(standard))
                native_case(label + "/zero", engine, metric_names, [], ["{{ Entity('line_id') }} = 'F'"],
                            values(dict(zip(metric_names, [1, 1, 0, 0, None]))))
                native_case(label + "/threshold", engine, ["accepted_units"], ["line_id", "line_id__needs_review"],
                            ["{{ Entity('line_id') }} IN ('B', 'D')"], flags)

            for change in ("native_metric", "native_derived", "source_binding", "origin_payload", "dependency_removed"):
                edited = deepcopy(manifest)
                accepted = next(metric for metric in edited.metrics if metric.name == "accepted_units")
                derived = next(metric for metric in edited.metrics if metric.name == "fulfillment_pct")
                expected = dict(standard)
                expected_stale = {"fulfillment_pct"}
                if change == "native_metric":
                    accepted.type_params.expr = "2 * (" + accepted.type_params.expr + ")"
                    expected.update(accepted_units=290, fulfillment_pct=100 * 290 / 150)
                    expected_stale.add("accepted_units")
                elif change == "native_derived":
                    derived.type_params.expr = "200.0 * accepted_units / NULLIF(ordered_units, 0)"
                    expected["fulfillment_pct"] *= 2
                elif change == "source_binding":
                    semantic_model = next(model for model in edited.semantic_models if model.name == "order_lines")
                    semantic_model.node_relation = type(semantic_model.node_relation).from_string(
                        "procurement_test.order_lines_model_edited")
                    expected.update(accepted_units=290, fulfillment_pct=100 * 290 / 150)
                    expected_stale.add("accepted_units")
                elif change == "origin_payload":
                    accepted.config.meta["ossie"][ORIGIN_KEY]["metric"]["description"] = "modified origin"
                    expected_stale.add("accepted_units")
                else:
                    accepted.config.meta = without_origin_meta(accepted.config.meta)
                returned = MSIToOssieConverter().convert(edited)
                stale = {issue.element_name for issue in returned.issues if issue.issue_type.value == "METRIC_ORIGIN_NOT_RESTORED"}
                assert expected_stale <= stale, (change, returned.issues)
                roots = {metric.name: metric for metric in returned.output.metrics or []}
                assert "fulfillment_pct" in roots and "AGG(" not in (
                    roots["fulfillment_pct"].expression.sql or roots["fulfillment_pct"].expression.nonportable_dialects[0].expression
                ).upper()
                report["origin_guards"].append({"direction": direction, "change": change,
                    "stale": sorted(stale), "passed": True})
                native_case(direction + "/edited/" + change, engine_for(edited), metric_names, [], [month + " AND " + north], values(expected))

        # Separate synthetic mutation: keep the authored physical table and
        # formal fixture intact. A logical field and source column share a name.
        for direction in ("ManyToOne", "OneToMany"):
            mutated = deployment_model(direction)
            dataset = mutated["datasets"][0]
            field = next(f for f in dataset["fields"] if f["name"] == "accepted_qty")
            field["expression"] = {"sql": "accepted_qty / 10.0"}
            field["datatype"] = "Decimal"
            dataset["metrics"].extend([
                {"name": "collision_guard", "expression": {"sql": "SUM(accepted_qty)"}},
                {"name": "physical_guard", "expression": {"sql": "SUM(source.accepted_qty)"}},
            ])
            mutated["metrics"].append({"name": "collision_guard", "expression": {
                "sql": "SUM(order_lines.accepted_qty) OVER (ORDER BY order_lines.line_id)"}})
            converted = OssieToMSIConverter().convert(OssieSemanticModel.model_validate(mutated))
            actual_issues = {(i.issue_type.value, i.element_name) for i in converted.issues}
            assert actual_issues == {("UNSUPPORTED_METRIC_EXPRESSION", "collision_guard")}, actual_issues
            for metadata in ("original", "removed"):
                native_case(direction + "/" + metadata + "/qualified-name",
                            engine_for(converted.output, strip=metadata == "removed"),
                            ["collision_guard", "physical_guard"], [], [month + " AND " + north],
                            values({"collision_guard": 14.5, "physical_guard": 145}))

        # Explicit additional edge records, after the unchanged six-row baseline.
        client.execute("INSERT INTO procurement.suppliers VALUES ('S03','V03','ossie_ref_0')")
        client.execute("INSERT INTO procurement.order_lines VALUES "
                       "('G','V03','confirmed',DATE '2026-11-15','M01',8,7),"
                       "('H',NULL,'confirmed',DATE '2026-11-15','M01',20,10),"
                       "('I','V404','confirmed',DATE '2026-11-15','M01',30,15)")
        for direction in ("ManyToOne", "OneToMany"):
            manifest = export(direction, extra=True)
            for metadata in ("original", "removed"):
                engine = engine_for(manifest, strip=metadata == "removed")
                label = direction + "/" + metadata + "/edges"
                native_case(label + "/derived-literal", engine, ["derived_literal_guard"], [], [month + " AND " + north],
                            values({"derived_literal_guard": 145}))
                native_case(label + "/joined-literal", engine, ["joined_literal_guard"], [], [], values({"joined_literal_guard": 7}))
                native_case(label + "/joined-time", engine, ["joined_time_guard"], [], [], values({"joined_time_guard": 145}))
                native_case(label + "/null-and-unknown", engine, metric_names, ["supplier_code__supplier_name"],
                            [month + " AND {{ Dimension('supplier_code__supplier_name') }} IS NULL"],
                            values(dict(zip(metric_names, [2, 2, 25, 50, 50]))))
                native_case(label + "/complete-population", engine, metric_names,
                            ["supplier_code__supplier_name", "metric_time__month"], [],
                            lambda rows: monthly(rows, edges=True))

                # This additional, non-formal metric has an existing explicit
                # loss diagnostic. Verify the native loss; do not call it lossless.
                def grouped_filter_loss(rows):
                    values({"joined_literal_guard": 7})(rows)
                    assert rows[0]["supplier_code__supplier_name"] == "ossie_ref_0", rows

                boundary = native_case(label + "/documented-joined-filter-group-loss", engine,
                    ["joined_literal_guard"], ["supplier_code__supplier_name"], [], grouped_filter_loss,
                    kind="documented_boundary")
                report["known_semantic_losses"].append({
                    "case": boundary["case"], "metric": "joined_literal_guard",
                    "diagnostic": "FILTER_GROUP_SEMANTICS_LOSS", "part_of_formal_fixture": False,
                    "authored_case_groups": {"North Supply": None, "South Supply": None,
                                             "ossie_ref_0": 7, "<NULL>": None},
                    "native_filter_groups": boundary.get("rows"),
                    "lossless": False,
                })
        client.close()
        assert source_path.read_bytes() == original_bytes
        report["fixture_unchanged"] = True
        report["passed"] = all(case["passed"] for case in report["cases"])
        report["case_count"] = len(report["cases"])
        report["acceptance_query_count"] = sum(case["kind"] == "acceptance" for case in report["cases"])
        report["documented_boundary_query_count"] = sum(case["kind"] == "documented_boundary" for case in report["cases"])
        report["origin_guard_count"] = len(report["origin_guards"])
        persist()
        print("METRICFLOW_NATIVE_RESULT", json.dumps({key: report[key] for key in (
            "passed", "case_count", "acceptance_query_count", "documented_boundary_query_count",
            "origin_guard_count", "converter_revision", "core_revision", "sql_client_class", "adapter_class"
        )}), flush=True)
        return 0 if report["passed"] else 1
    except Exception:
        report["passed"] = False
        report["fatal_error"] = traceback.format_exc()
        persist()
        raise


if __name__ == "__main__":
    raise SystemExit(main())
