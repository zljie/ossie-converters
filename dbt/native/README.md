# Native procurement acceptance

This harness builds the procurement source with **dbt** and executes queries with
the official **MetricFlow query engine** and **dbt DuckDB adapter**. It is an
opt-in integration check, separate from the converter unit suite.

The source fixture is fixed to
[`zljie/OSI@a41a7f859104b7feb3921ba9ceab288c827eb287`](https://github.com/zljie/OSI/blob/a41a7f859104b7feb3921ba9ceab288c827eb287/examples/procurement_fulfillment.semantic_model.yaml).
The workflow fixes Core to `753db348f3f1c574433d031fc0b70d32e020066b`.
`requirements.txt` fixes the directly exercised native and test packages;
`requirements.lock` constrains the complete Python 3.12 dependency set. The
workflow also prints the actual installed versions.

## What executes

1. `dbt seed` loads six independent procurement records and two suppliers.
2. `dbt build` creates physical views, including the **unchanged authored SELECT**
   from the fixture and a daily time spine. The source is seeded first because
   its authored SQL names a physical table, rather than a dbt `ref`.
3. The converter exports a native semantic manifest. The official `mf query`
   CLI loads that manifest and executes all five original metrics grouped by
   supplier and month, saving a CSV.
4. `MetricFlowEngine.query` executes the remaining matrix through
   `dbt_metricflow.cli.dbt_connectors.adapter_backed_client.AdapterBackedSqlClient`
   and `dbt.adapters.duckdb.impl.DuckDBAdapter`. Each result stores its executed
   SQL and returned rows. There is no explain-only SQL execution substitute.

The harness intentionally writes the converter's native manifest to
`target/semantic_manifest.json` for the MetricFlow CLI. `dbt build` builds the
physical models; it does not recreate the semantic manifest from semantic YAML.

## Explicit deployment bindings

The checked-in formal fixture and all its field and metric expressions remain
unchanged. An in-memory deployment copy binds its SQL source to the dbt view
`procurement_test.order_lines_model`, declares `planned_receipt_date` as its
aggregation time dimension, and configures
`procurement_test.time_spine.date_day` at daily grain. The time spine covers
2026-10-01 through 2026-12-31. These are actual deployment inputs, not inferred
portable semantics. Both original bytes and deployed copies are saved.

An edited second view doubles `accepted_qty`; this verifies that changing the
native physical binding actually changes the executed query and invalidates
stale source metadata.

## Acceptance matrix

The harness performs **50 engine queries** plus **one `mf query` CLI invocation**:
46 acceptance queries and four explicit observations of an existing documented
loss boundary. It also checks 10 metadata invalidations with reverse conversion.

| Check | Independent expected result |
| --- | --- |
| November North Supply | counts 2 / 2, accepted 145, ordered 150, fulfillment 96.6666667% |
| November South Supply | counts 1 / 1, accepted 105, ordered 100, fulfillment 105% |
| October zero denominator | counts 1 / 1, accepted 0, ordered 0, fulfillment NULL |
| December boundary | accepted 15, ordered 10, fulfillment 150% |
| Strict 105% threshold | line B is true; line D is false |
| Unknown and NULL suppliers | both fact rows retained: counts 2 / 2, accepted 25, ordered 50, fulfillment 50% |
| String literal `ossie_ref_0` | related-condition metric returns 7 |
| String literal `accepted_units` | derived condition returns 145 |
| Native simple metric or physical binding doubled | accepted 290, ordered 150, fulfillment 193.3333333% |
| Native derived scale doubled | accepted 145, ordered 150, fulfillment 193.3333333% |

The normal, reversed-equivalent relationship, original metadata, and completely
removed metadata combinations are all exercised. After the six-row baseline,
three explicit edge rows are inserted. The full supplier/month result must then
contain all six expected groups, including the unknown/NULL group.

Origin guards cover edits to a native metric, derived expression, physical source
binding, origin payload, and removal of a required dependency marker. The reverse
converter must diagnose stale metadata and use the edited native definitions.
The actual engine query independently observes those native definitions.

## Existing related-condition boundary

Two **additional** metrics, absent from the formal fixture, exercise a related
supplier condition inside `CASE`. Their export must emit exactly
`FILTER_GROUP_SEMANTICS_LOSS`. Native MetricFlow filters run before aggregation:
for the literal guard, the native result contains one matching supplier group,
where the authored `SUM(CASE ...)` would retain four supplier groups, with NULL
values in the other three. The harness observes this difference in each of four
relationship/metadata combinations and records `lossless: false`. A passing
diagnostic check does **not** claim those extra metrics convert losslessly.

The formal procurement model's status conditions stay inside their measures;
its export must have **no conversion issues**, and its complete grouped population
must pass the numeric oracle.

## Reproduce

From the repository root, with Python 3.12 and `uv` available:

```bash
git submodule update --init ossie
git -C ossie fetch origin 753db348f3f1c574433d031fc0b70d32e020066b
git -C ossie checkout --detach 753db348f3f1c574433d031fc0b70d32e020066b
git clone https://github.com/zljie/OSI.git procurement-source
git -C procurement-source checkout --detach a41a7f859104b7feb3921ba9ceab288c827eb287
uv venv .native-venv --python 3.12
uv pip install --python .native-venv/bin/python -r dbt/native/requirements.txt -e ossie/python -e dbt
.native-venv/bin/python dbt/native/procurement_query.py \
  --source procurement-source/examples/procurement_fulfillment.semantic_model.yaml \
  --core ossie --output native-query-evidence
```

Use a separate checkout or worktree if retaining the existing submodule revision
matters. `.github/workflows/native-procurement-metricflow.yml` performs the same
steps for the dedicated fork CI branch and uploads `native-query-evidence` even
on failure. `results.json` records source hashes, git revisions, runtime versions,
deployment bindings, command exit codes, returned rows, and explicit limitations.
