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

"""Qualify joined filters against #648/#650 using a separate procurement mutation.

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
    parser.add_argument("--phase", choices=("baseline", "candidate"), required=True)
    args = parser.parse_args()
    if args.core:
        sys.path.insert(0, str(args.core.resolve() / "python/src"))
    import yaml
    from ossie import OssieSemanticModel
    from ossie_dbt import OssieToMSIConverter, MSIToOssieConverter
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
    repo = Path.cwd()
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
        "execution": "dbt build + MetricFlowEngine.query via AdapterBackedSqlClient/dbt-duckdb",
        "phase": args.phase,
        "scope": "isolated joined-filter mutation; formal original conversion inventory is separate",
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

        def deploy(direction="ManyToOne"):
            model = deepcopy(original)
            ds = model["datasets"][0]
            ds["source"] = "procurement_test.order_lines_model"
            ds.setdefault("nonportable_extensions", []).append({"vendor_name": "DBT", "data": {
                "defaults": {"agg_time_dimension": "planned_receipt_date"}}})
            model.setdefault("nonportable_extensions", []).append({"vendor_name": "DBT", "data": {
                "time_spines": [{"node_relation": {"schema_name": "procurement_test", "alias": "time_spine"},
                "primary_column": {"name": "date_day", "time_granularity": "day"}}]}})
            if direction == "OneToMany":
                reverse(model["relationships"][0])
            return model

        def reverse(rel):
            rel["from"], rel["to"] = rel["to"], rel["from"]
            rel["from_columns"], rel["to_columns"] = rel["to_columns"], rel["from_columns"]
            rel["cardinality"] = "OneToMany" if rel["cardinality"] == "ManyToOne" else "ManyToOne"

        def convert(model):
            return OssieToMSIConverter().convert(OssieSemanticModel.model_validate(model))

        # Do not conceal the formal fixture's limitations on the new upstream.
        formal = convert(deploy())
        report["formal_inventory"] = {
            "expected": ["eligible_lines", "distinct_eligible_lines", "accepted_units", "ordered_units", "fulfillment_pct"],
            "exported": [m.name for m in formal.output.metrics],
            "issues": [{"type": i.issue_type.value, "name": i.element_name} for i in formal.issues],
            "full_native_acceptance_claimed": False}
        persist()

        preliminary = convert(deploy())
        (project / "target/semantic_manifest.json").write_text(preliminary.output.json(by_alias=True, exclude_none=True))
        config = CLIConfiguration()
        config.setup(dbt_profiles_path=project, dbt_project_path=project, configure_file_logging=False)
        client = config.sql_client
        assert isinstance(client, AdapterBackedSqlClient)
        report["sql_client_class"] = type(client).__module__ + "." + type(client).__name__

        def make_model(direction, variant):
            model = deploy(direction)
            for ds in model["datasets"]:
                ds.pop("metrics", None)
            field = "supplier_name"
            if variant in ("case", "third_owner"):
                suppliers = model["datasets"][1]
                next(f for f in suppliers["fields"] if f["name"] == "supplier_code")["name"] = "SUPPLIER_CODE"
                next(f for f in suppliers["fields"] if f["name"] == "supplier_name")["name"] = "Supplier_Name"
                field = "Supplier_Name"
            model["metrics"] = [{"name": "joined_accepted", "expression": {"sql":
                f"SUM(CASE WHEN suppliers.{field} = 'North Supply' AND "
                "order_lines.status = 'confirmed' AND "
                "order_lines.planned_receipt_date >= DATE '2026-11-01' AND "
                "order_lines.planned_receipt_date < DATE '2026-12-01' THEN order_lines.accepted_qty END)"}}]
            if variant == "third_owner":
                model["datasets"].append({
                    "name": "supplier_shadow", "source": "procurement.suppliers",
                    "primary_key": ["SUPPLIER_CODE"], "fields": [
                        {"name": "SUPPLIER_CODE", "datatype": "String", "expression": {"sql": "supplier_code"}}]})
            if variant.startswith("two_paths"):
                model["datasets"][0]["fields"].append({"name": "alt_supplier_code", "datatype": "String",
                    "expression": {"sql": "CASE WHEN line_id = 'B' THEN 'V02' ELSE supplier_code END"}})
                model["datasets"][1]["fields"].append({"name": "alt_supplier_code", "datatype": "String",
                    "expression": {"sql": "supplier_code"}})
                model["datasets"][1]["unique_keys"].append(["alt_supplier_code"])
                second = {"name": "alternate_supplier", "from": "order_lines", "to": "suppliers",
                    "from_columns": ["alt_supplier_code"], "to_columns": ["alt_supplier_code"], "cardinality": "ManyToOne"}
                if variant.endswith("reverse") or variant.endswith("reverse_first"):
                    reverse(second)
                model["relationships"].append(second)
                if variant.endswith("_first"):
                    model["relationships"].reverse()
            return model

        def qualify(direction, variant):
            label = direction + "/" + variant
            model = make_model(direction, variant)
            converted = convert(model)
            names = [m.name for m in converted.output.metrics]
            issues = [{"type": i.issue_type.value, "name": i.element_name} for i in converted.issues]
            entry = {"case": label, "exported": names, "issues": issues, "queries": []}
            report["cases"].append(entry)
            metric = next((m for m in converted.output.metrics if m.name == "joined_accepted"), None)
            present = metric is not None
            entry["present"] = present
            expected_present = variant in ("simple", "case")
            if args.phase == "candidate":
                assert present == expected_present, entry
                code = "FILTER_GROUP_SEMANTICS_LOSS" if expected_present else "UNSUPPORTED_METRIC_EXPRESSION"
                assert any(i["type"] == code and i["name"] == "joined_accepted" for i in issues), entry
            elif direction == "OneToMany" and variant == "simple":
                assert not present, ("negative control not reproduced", entry)
                assert any(i["type"] == "UNSUPPORTED_METRIC_EXPRESSION" for i in issues), entry
            if present:
                for strip in (False, True):
                    payload = json.loads(converted.output.json(by_alias=True, exclude_none=True))
                    if strip:
                        payload = without_meta(payload)
                    native = parse_manifest_from_dbt_generated_manifest(json.dumps(payload))
                    engine = MetricFlowEngine(SemanticManifestLookup(native), client)
                    result = engine.query(MetricFlowQueryRequest.create(metric_names=["joined_accepted"]))
                    table = result.result_df
                    assert table is not None
                    records = [dict(zip(table.column_names, row)) for row in table.rows]
                    entry["queries"].append({"strip_meta": strip, "rows": normalize(records), "sql": result.sql})
                    if expected_present:
                        assert len(records) == 1 and math.isclose(float(records[0]["joined_accepted"]), 145), entry
            print("JOINED_FILTER_CASE", json.dumps(normalize(entry)), flush=True)
            persist()

        for direction in ("ManyToOne", "OneToMany"):
            for variant in ("simple", "case", "third_owner", "two_paths_forward", "two_paths_forward_first",
                            "two_paths_reverse", "two_paths_reverse_first"):
                qualify(direction, variant)
        client.close()
        assert source_path.read_bytes() == original_bytes
        report["fixture_unchanged"] = True
        report["passed"] = True
        report["case_count"] = len(report["cases"])
        report["native_query_count"] = sum(len(case["queries"]) for case in report["cases"])
        persist()
        print("JOINED_FILTER_RESULT", json.dumps({k: report[k] for k in (
            "phase", "passed", "case_count", "native_query_count", "converter_revision", "core_revision", "formal_inventory")}), flush=True)
        return 0
    except Exception:
        report["passed"] = False
        report["fatal_error"] = traceback.format_exc()
        persist()
        raise


if __name__ == "__main__":
    raise SystemExit(main())
