#!/usr/bin/env python3
"""Execute procurement ontology round trips and the pinned official validators.

Run from the OWL environment with jsonschema and sqlglot available. Native
formats' unsupported constructs are recorded as losses, never restored from
hidden metadata. Standalone mapping documents are kept separate; the embedded
runtime probe is an explicit, documented compatibility representation.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import warnings

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--repo", type=Path, required=True)
parser.add_argument("--fixtures", type=Path, required=True)
parser.add_argument("--output-dir", type=Path, required=True)
args = parser.parse_args()
repo, fixtures, output = (path.resolve() for path in (args.repo, args.fixtures, args.output_dir))
output.mkdir(parents=True, exist_ok=True)
sys.path[:0] = [str(repo / package / "src") for package in ("ontology", "linkml", "owl", "rdfs")]
sys.path[:0] = [str(repo / "ossie/python/src"), str(repo / "ossie/validation")]

import ohi_linkml
import sqlglot
import yaml
from ossie.models import OssieOntologyModel, OssieSemanticModel, OssieMappingDocument, OssieOntologyMapping
from ossie_ontology.converter.ossie_to_spec.converter import OssieToSpecConverter
from ossie_ontology.converter.spec_to_ossie.converter import SpecToOssieConverter
from ossie_linkml import OssieToLinkmlConverter, LinkmlToOssieConverter
from ossie_owl import OssieToOwlConverter, OwlToOssieConverter
from ossie_rdfs import OssieToRdfsConverter, RdfsToOssieConverter

module_spec = importlib.util.spec_from_file_location("t5_official_validation", repo / "ossie/validation/validate.py")
validator = importlib.util.module_from_spec(module_spec)
sys.modules[module_spec.name] = validator
module_spec.loader.exec_module(validator)

filenames = {kind: f"procurement_fulfillment.{kind}.yaml" for kind in ("ontology", "semantic_model", "mapping")}
schemas = {kind: json.loads((repo / "ossie" / relative).read_text()) for kind, relative in {
    "ontology": "ontology/ontology.json", "semantic_model": "core-spec/ossie-schema.json", "mapping": "ontology/mapping.json"
}.items()}
classes = {"ontology": OssieOntologyModel, "semantic_model": OssieSemanticModel, "mapping": OssieMappingDocument}
documents = {kind: cls.from_ossie_yaml((fixtures / filenames[kind]).read_text()) for kind, cls in classes.items()}
ontology, semantic, mapping = (documents[kind] for kind in ("ontology", "semantic_model", "mapping"))


def plain(document):
    return json.loads(document.to_ossie_json())


def git(directory, *args):
    return subprocess.check_output(["git", *args], cwd=directory, text=True).strip()


def validate(directory, kind):
    path = directory / filenames[kind]
    # Use the full official document loader, schema, semantic, and reference checks.
    data = validator._load_document(path.read_text(), path)
    findings = validator.validate_document(data, schemas[kind], base=directory)
    errors = [str(item) for item in findings if not isinstance(item, validator.ValidationWarning)]
    return {"passed": not errors, "errors": errors, "findings": list(map(str, findings))}


def concept_summary(document):
    return {concept.name: concept.type.value for concept in document.concepts}


def relationships(document):
    return {f"{concept.name}.{relation.name}": {
        "roles": [role.concept for role in relation.roles or []],
        "multiplicity": relation.multiplicity.value if relation.multiplicity else None,
    } for concept in document.concepts for relation in concept.relationships or []}


def expanded_iri(value, document):
    if value is None:
        return None
    prefix, colon, suffix = value.partition(":")
    namespace = (document.prefixes or {}).get(prefix)
    return namespace + suffix if colon and namespace is not None else value


def relation_iris(document):
    return {f"{concept.name}.{relation.name}": expanded_iri(relation.iri, document)
            for concept in document.concepts for relation in concept.relationships or []}


def ontology_payload(document):
    value = plain(document)
    value["concepts"] = {concept["name"]: {**concept, "relationships": {
        relation["name"]: relation for relation in concept.get("relationships", [])
    }} for concept in value["concepts"]}
    return value


report = {
    "candidate_head": git(repo, "rev-parse", "HEAD"), "candidate_tree": git(repo, "rev-parse", "HEAD^{tree}"),
    "worktree_dirty": bool(git(repo, "status", "--porcelain")),
    "core_head": git(repo / "ossie", "rev-parse", "HEAD"),
    "fixture_head": git(fixtures, "rev-parse", "HEAD"),
    "fixture_sha256": {name: hashlib.sha256((fixtures / name).read_bytes()).hexdigest() for name in filenames.values()},
    "python": sys.version.split()[0], "sqlglot": sqlglot.__version__,
    "source_concept_names_and_types": concept_summary(ontology), "source_relationships": relationships(ontology),
    "canonical_bundle": {}, "runtime": {}, "native": {},
}

canonical = output / "canonical_bundle"
canonical.mkdir(exist_ok=True)
for kind, document in documents.items():
    (canonical / filenames[kind]).write_text(document.to_ossie_yaml())
for kind, document in documents.items():
    returned = classes[kind].from_ossie_yaml((canonical / filenames[kind]).read_text())
    report["canonical_bundle"][kind] = {"all_fields_equal": returned == document, "official_validation": validate(canonical, kind)}
report["canonical_bundle"]["mapping"]["compared_fields"] = {
    key: plain(mapping).get(key) == plain(classes["mapping"].from_ossie_yaml((canonical / filenames["mapping"]).read_text())).get(key)
    for key in ("version", "name", "description", "ontology_ref", "semantic_model_ref", "concept_mappings")
}

# Explicitly compose the supported legacy embedded representation, leaving the
# original standalone documents intact. This is not an automatic importer.
embedded = ontology.model_copy(update={"ontology_mappings": [OssieOntologyMapping(
    name=mapping.name, description=mapping.description, semantic_model=semantic, concept_mappings=mapping.concept_mappings,
)]})
for name, source in (("ontology", ontology), ("explicit_embedded_mapping", embedded)):
    try:
        returned = OssieToSpecConverter.convert(SpecToOssieConverter().convert(source))
        path = output / f"runtime_{name}"
        path.mkdir(exist_ok=True)
        (path / filenames["ontology"]).write_text(returned.to_ossie_yaml())
        checks = {
            "concept_names_and_types_equal": concept_summary(returned) == concept_summary(source),
            "roles_and_multiplicities_equal": relationships(returned) == relationships(source),
            "all_ontology_fields_equal_ignoring_declaration_order": ontology_payload(returned) == ontology_payload(source),
        }
        entry = {"checks": checks, "official_validation": validate(path, "ontology"), "passed": all(checks.values())}
        if name == "explicit_embedded_mapping":
            actual = returned.ontology_mappings[0]
            original = embedded.ontology_mappings[0]
            entry["mapping_fields_equal"] = {key: getattr(actual, key) == getattr(original, key)
                                               for key in ("name", "description", "semantic_model", "concept_mappings")}
            entry["field_datatypes"] = {f"{dataset.name}.{field.name}": field.datatype.value if field.datatype else None
                                         for dataset in actual.semantic_model.datasets for field in dataset.fields or []}
            entry["metric_expressions"] = {metric.name: metric.expression.sql for metric in actual.semantic_model.metrics or []}
            entry["metric_expressions"].update({f"{dataset.name}.{metric.name}": metric.expression.sql
                for dataset in actual.semantic_model.datasets for metric in dataset.metrics or []})
            entry["metric_inventory"] = [metric.name for metric in actual.semantic_model.metrics or []] + [
                f"{dataset.name}.{metric.name}" for dataset in actual.semantic_model.datasets for metric in dataset.metrics or []]
            entry["passed"] &= all(entry["mapping_fields_equal"].values())
        entry["passed"] &= entry["official_validation"]["passed"]
        report["runtime"][name] = entry
    except Exception as error:
        report["runtime"][name] = {"passed": False, "error": f"{type(error).__name__}: {error}"}

# Boundary-only comparison must retain full mappings before the native library
# reports that the destination language has nowhere to represent them.
boundary = OssieOntologyModel.from_ossie_yaml(embedded.to_ossie_yaml())
report["boundary_adapter"] = "upstream removed legacy vendor.linkml adapter; exact YAML serialization supplied to native API"
report["boundary_mapping_preservation"] = boundary == embedded and boundary.ontology_mappings == embedded.ontology_mappings

with ohi_linkml.load_ossie(embedded.to_ossie_yaml(), schema_id="https://example.org/procurement") as projected_schema:
    projected = OssieOntologyModel.from_ossie_yaml(projected_schema.ossie(pruning_mode="schema", format="yaml", ossie_version="v0_3_0_dev0_2"))
report["projected_relationships"] = relationships(projected)
projected_iris = relation_iris(projected)

for name, exporter, importer in (
    ("linkml", OssieToLinkmlConverter, LinkmlToOssieConverter),
    ("owl", OssieToOwlConverter, OwlToOssieConverter),
    ("rdfs", OssieToRdfsConverter, RdfsToOssieConverter),
):
    entry = {}
    try:
        with warnings.catch_warnings(record=True) as records:
            warnings.simplefilter("always")
            native = exporter.convert_spec(embedded, schema_id="https://example.org/procurement")
            if name == "linkml":
                with ohi_linkml.load_string(native) as schema:
                    returned = importer().convert_to_spec(schema, pruning_mode="schema")
            else:
                returned = importer().convert_to_spec(native, name="procurement")
        path = output / f"native_{name}"
        path.mkdir(exist_ok=True)
        (path / ("native.yaml" if name == "linkml" else "native.ttl")).write_text(native)
        (path / filenames["ontology"]).write_text(returned.to_ossie_yaml())
        messages = [str(item.message) for item in records]
        source_relations, returned_relations = relationships(ontology), relationships(returned)
        returned_iris = relation_iris(returned)
        relation_matches = {}
        for original in source_relations:
            iri = projected_iris.get(original)
            candidates = [key for key, value in returned_iris.items() if iri is not None and value == iri]
            if len(candidates) == 1:
                relation_matches[original] = candidates[0]
            elif original in returned_relations:
                relation_matches[original] = original
        multiplicity_changes = [{"source_relationship": original, "returned_relationship": actual,
                                 "source": source_relations[original]["multiplicity"],
                                 "returned": returned_relations[actual]["multiplicity"]}
                                for original, actual in relation_matches.items()
                                if source_relations[original]["multiplicity"] != returned_relations[actual]["multiplicity"]]
        role_changes = [{"source_relationship": original, "returned_relationship": actual,
                        "source": source_relations[original]["roles"], "returned": returned_relations[actual]["roles"]}
                       for original, actual in relation_matches.items()
                       if source_relations[original]["roles"] != returned_relations[actual]["roles"]]
        source_targets = {target for value in source_relations.values() for target in value["roles"]}
        returned_targets = {target for value in returned_relations.values() for target in value["roles"]}
        changes = {
            "concept_declarations_changed": concept_summary(ontology) != concept_summary(returned),
            "relationship_names_changed": set(source_relations) != set(returned_relations),
            "role_target_vocabulary_changed": source_targets != returned_targets,
            "role_references_changed": bool(role_changes),
            "multiplicity_changed": bool(multiplicity_changes),
        }
        coverage = {
            "mapping_loss_warned": any("ontology mapping" in text.lower() for text in messages),
            "derivation_loss_warned": any("derived_by" in text for text in messages),
            "concept_loss_warned": not changes["concept_declarations_changed"] or any("Concept declarations not preserved" in text for text in messages),
            "relationship_renames_warned": not changes["relationship_names_changed"] or any("Relationship names changed" in text for text in messages),
            "role_target_changes_warned": not changes["role_references_changed"] or any("Role concept references changed" in text for text in messages),
            "multiplicity_loss_warned": not changes["multiplicity_changed"] or any("Relationship multiplicities changed" in text for text in messages),
            "supplier_code_projection_loss_warned": any(
                "LinkML projection: Relationship multiplicities changed" in text
                and "Supplier.code: OneToOne -> ManyToOne" in text for text in messages
            ),
        }
        entry = {"returned_concept_names_and_types": concept_summary(returned), "returned_relationships": returned_relations,
                 "mapping_absent_after_native_roundtrip": not returned.ontology_mappings,
                 "matched_relationships": relation_matches, "role_changes": role_changes,
                 "multiplicity_changes": multiplicity_changes,
                 "actual_changes": changes, "warnings": messages, "loss_diagnostic_coverage": coverage,
                 "official_validation": validate(path, "ontology")}
        entry["passed_with_declared_losses"] = (
            all(coverage.values()) and entry["official_validation"]["passed"]
            and len(relation_matches) == len(source_relations)
            and any(change["source_relationship"] == "Supplier.code" for change in multiplicity_changes)
        )
    except Exception as error:
        entry = {"passed_with_declared_losses": False, "error": f"{type(error).__name__}: {error}"}
    report["native"][name] = entry

report["required_checks_passed"] = (
    all(item["all_fields_equal"] and item["official_validation"]["passed"] for item in report["canonical_bundle"].values())
    and all(item["passed"] for item in report["runtime"].values())
    and report["boundary_mapping_preservation"]
    and all(item["passed_with_declared_losses"] for item in report["native"].values())
)
(output / "result.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
print(json.dumps({key: report[key] for key in ("candidate_head", "candidate_tree", "worktree_dirty", "required_checks_passed", "runtime")}, ensure_ascii=False))
print(json.dumps({name: {key: value for key, value in entry.items() if key not in {"returned_relationships", "warnings"}}
                  for name, entry in report["native"].items()}, ensure_ascii=False))
raise SystemExit(0 if report["required_checks_passed"] else 2)
