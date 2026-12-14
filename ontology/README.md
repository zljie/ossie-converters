<!--
  Licensed to the Apache Software Foundation (ASF) under one
  or more contributor license agreements.  See the NOTICE file
  distributed with this work for additional information
  regarding copyright ownership.  The ASF licenses this file
  to you under the Apache License, Version 2.0 (the
  "License"); you may not use this file except in compliance
  with the License.  You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

  Unless required by applicable law or agreed to in writing,
  software distributed under the License is distributed on an
  "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
  KIND, either express or implied.  See the License for the
  specific language governing permissions and limitations
  under the License.
-->

# Ossie Ontology Converters

Converters between Ossie and Spec ontology formats.

The Palantir → Ossie converter ([`palantir/`](../palantir/README.md)), the
Ossie → RelationalAI converter ([`relationalai/`](../relationalai/README.md)),
the LinkML ↔ Ossie converters ([`linkml/`](../linkml/README.md)), the OWL ↔
Ossie converters ([`owl/`](../owl/README.md)), the Ossie → SHACL converter
([`shacl/`](../shacl/README.md)) and the RDFS ↔ Ossie converters
([`rdfs/`](../rdfs/README.md)) are built on this package but live in their own
directories.

| Converter               | Direction |
|-------------------------|-----------|
| `ossie_to_spec`         | Ossie model → Spec YAML |
| `spec_to_ossie`         | Spec YAML → Ossie model |

## Prerequisites

- [uv](https://docs.astral.sh/uv/) — Python package and dependency manager

Install uv if you don't have it:

```bash
brew install uv
```

## Setup

```bash
cd ontology
uv sync
```

## Generating / updating the lock file

`uv.lock` is produced by uv from `pyproject.toml`. Run this whenever you add or
change a dependency:

```bash
uv lock
uv sync
```

## Usage

The package is importable as `ossie_ontology` after installation:

```python
from ossie_ontology.converter.ossie_to_spec.converter import OssieToSpecConverter
from ossie_ontology.converter.spec_to_ossie.converter import SpecToOssieConverter
```

The Spec side is the shared `ossie.models.OssieOntologyModel` from the
`apache-ossie` package (resolved from the `ossie/` submodule). Read and write
it with its own `OssieOntologyModel.from_ossie_yaml(text)` and
`document.to_ossie_yaml()` (or the `_json` variants).

`ossie_ontology.spec`, which held the converter's own copy of these models, is
deprecated. It still re-exports the shared models under their old names
(`OssieSpec` is `OssieOntologyModel`, `ConceptComponent` is
`OssieConceptComponent`, and so on), and each name raises a
`DeprecationWarning` naming its `ossie.models` replacement. Only the names carry
over: `load_yaml` / `dump_yaml` are now `from_ossie_yaml` / `to_ossie_yaml`, and
the models follow `ossie.models` (frozen, absent lists are `None`). The module
will be removed once nothing in progress imports it.

`OssieParser` parses and validates `derived_by` and `requires` expressions into
an AST by default. To keep formulas as raw text instead, pass the plain
`FormulaFactory` and `MappingFormulaFactory` from `ossie_ontology.model`.
`SpecToOssieConverter` takes the same argument and defaults the same way.

## Native LinkML compatibility

The pinned Ossie schema uses `concepts` for the declaration list and `name`
for each declaration. Relationship roles and mapping references still use
`concept`. Public Ossie document parsing follows that schema and rejects old,
mixed, and malformed declarations.

The LinkML, OWL, RDFS, and SHACL converters share a native-library boundary in
`ossie_ontology.vendor.linkml`, extending the adapter introduced in #493/#495.
Released `neverblink-linkml` versions through 0.19.0 still read and emit the
old `ontology` / `concept` declaration shape. The boundary changes only those
two keys, validates the resulting document with the pinned Ossie parser, and
refuses ambiguous mixed shapes, duplicate names, or duplicate JSON keys.
Concept kinds, role references, annotations, and embedded mapping contents are
preserved by this adaptation; the native library's output is normalized back
to the current schema before runtime conversion.

This does not add capabilities to LinkML, OWL, RDFS, or SHACL. Their existing
warnings continue to report unrepresentable mappings, derivations, and other
constructs. An Ossie runtime round trip retains embedded mappings; a native
format that cannot represent them still loses them with its documented warning.
Standalone mapping documents remain a separate input and are not implicitly
embedded or reconstructed by these wrappers.

All four native exporters compare the source with its LinkML projection, so
losses in that first step are explicit too. For example, a non-key `OneToOne`
relationship can return as `ManyToOne`; each downstream exporter reports that
change even if it retains the projected multiplicity in its own output.

OWL and RDFS additionally check their actual native round trip. Declarations are
matched by expanded IRIs, and separate warnings report lost concept declarations,
relationship renaming, changed role concept references, and lost multiplicities.
For example, a named value type can become its primitive `String` or `Decimal`
range in RDF; it is not reported as preserved just because the native call succeeds.

In runtime mappings, an `Integer` source field can populate a `Decimal` concept
without loss, including a custom value type extending `Decimal`. A read mapping
does not require the source column to hold every value of the target concept.
The field's datatype and expression remain unchanged. Implicit narrowing from
Decimal to Integer, floating-point approximations, and text-to-number conversions
remain rejected.

## Running the tests

```bash
uv run pytest
```

Regenerate pytest snapshots after an intentional output change:

```bash
uv run pytest --snapshot-update
```
