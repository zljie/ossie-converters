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

"""Ossie document compatibility at the native LinkML boundary.

This shares the key adaptation introduced by the SHACL converter (#493/#495)
with the other native LinkML consumers and their reverse conversion. Releases
through neverblink-linkml 0.19.0 read and emit ``ontology`` / ``concept``;
apache/ossie#850 uses ``concepts`` / ``name``. Role and mapping ``concept``
references, concept kinds, and all other contents are left intact.

TODO: Remove the native-side adaptation after upgrading to a released version
containing NeverBlink-OSS/ohi#581 and selecting its current Ossie output shape.
This module adds no native dependency to apache-ossie-ontology.
"""

from __future__ import annotations

import json

from ossie.models import OssieOntologyModel


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _parse_json(document_json: str) -> object:
    return json.loads(document_json.removeprefix("\ufeff"), object_pairs_hook=_unique_object)


def _with_keys(document: object, root_key: str, name_key: str) -> dict:
    """Rename the two declaration keys, refusing ambiguous or malformed input."""
    if not isinstance(document, dict):
        raise ValueError("An Ossie ontology document must be an object")
    roots = [key for key in ("ontology", "concepts") if key in document]
    if len(roots) != 1:
        raise ValueError("Expected exactly one of 'ontology' or 'concepts'; mixed declarations are not supported")
    source_root = roots[0]
    source_name = "concept" if source_root == "ontology" else "name"
    other_name = "name" if source_name == "concept" else "concept"
    concepts = document[source_root]
    if not isinstance(concepts, list):
        raise ValueError(f"'{source_root}' must be a list of concept declarations")
    renamed = []
    seen = set()
    for index, concept in enumerate(concepts):
        if (not isinstance(concept, dict) or source_name not in concept or other_name in concept
                or not isinstance(concept[source_name], str) or not concept[source_name].strip()):
            raise ValueError(f"'{source_root}[{index}]' must declare only '{source_name}' as its name")
        if concept[source_name] in seen:
            raise ValueError(f"Duplicate concept name: {concept[source_name]!r}")
        seen.add(concept[source_name])
        renamed.append({name_key: concept[source_name],
                        **{key: value for key, value in concept.items() if key != source_name}})
    return {**{key: value for key, value in document.items() if key != source_root}, root_key: renamed}


def _spec_document(document: object) -> dict:
    # This boundary also works while the repository is still on the old pin.
    if "concepts" in OssieOntologyModel.model_fields:
        return _with_keys(document, "concepts", "name")
    return _with_keys(document, "ontology", "concept")


def to_linkml_json(document_json: str) -> str:
    """Validate an Ossie document and adapt it for the released native loader.

    Already-legacy documents pass through byte-for-byte after validation. This
    is an internal native boundary, not an alias in the public Ossie schema.
    """
    document = _parse_json(document_json)
    # Use the public document parser as well as its field schema: model_validate
    # alone does not check required document versions or explicit null values.
    OssieOntologyModel.from_ossie_json(json.dumps(_spec_document(document), allow_nan=False))
    legacy = _with_keys(document, "ontology", "concept")
    return document_json if "ontology" in document else json.dumps(legacy)


def from_linkml_json(document_json: str) -> OssieOntologyModel:
    """Read native output into the pinned Ossie DTO without relaxing its schema."""
    return OssieOntologyModel.from_ossie_json(
        json.dumps(_spec_document(_parse_json(document_json)), allow_nan=False)
    )


def rdf_roundtrip_loss_messages(before: OssieOntologyModel, after: OssieOntologyModel) -> list[str]:
    """Describe declaration losses observed in native projections or round trips.

    For the first LinkML projection, source declarations without IRIs retain
    their exact local names. For subsequent RDF conversion, ``before`` is that
    projection, which carries the generator's IRIs. Match by those stable IRIs
    rather than guessing which snake_case name is a source relationship.
    Qualified and full IRIs are compared after expanding the document prefixes.
    """
    def concepts(document):
        key = "concepts" if "concepts" in type(document).model_fields else "ontology"
        return getattr(document, key)

    def name(concept):
        key = "name" if "name" in type(concept).model_fields else "concept"
        return getattr(concept, key)

    def iri(value, document):
        if value is None:
            return None
        prefix, colon, suffix = value.partition(":")
        namespace = (document.prefixes or {}).get(prefix)
        return namespace + suffix if colon and namespace is not None else value

    def match(source, candidates, source_name, target_name):
        source_iri = iri(source.iri, before)
        matches = [target for target in candidates if source_iri is not None and iri(target.iri, after) == source_iri]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            named = [target for target in matches if target_name(target) == source_name]
            if len(named) == 1:
                return named[0]
        # A declaration without an IRI can still retain its exact local name.
        if source_iri is None:
            matches = [target for target in candidates if target_name(target) == source_name]
            if len(matches) == 1:
                return matches[0]
        return None

    losses: dict[str, list[str]] = {}

    def record(kind, detail):
        losses.setdefault(kind, []).append(detail)

    for source in concepts(before):
        source_name = name(source)
        target = match(source, concepts(after), source_name, name)
        if target is None:
            record("Concept declarations not preserved", f"{source_name} ({source.type.value})")
            continue
        target_name = name(target)
        if source_name != target_name or source.type != target.type:
            record("Concept declarations not preserved",
                   f"{source_name} ({source.type.value}) -> {target_name} ({target.type.value})")
        for relation in source.relationships or []:
            original = f"{source_name}.{relation.name}"
            returned = match(relation, target.relationships or [], relation.name, lambda value: value.name)
            if returned is None:
                record("Relationship declarations not preserved", original)
                continue
            resulting = f"{target_name}.{returned.name}"
            if original != resulting:
                record("Relationship names changed", f"{original} -> {resulting}")
            original_roles = [role.concept for role in relation.roles or []]
            returned_roles = [role.concept for role in returned.roles or []]
            if original_roles != returned_roles:
                record("Role concept references changed",
                       f"{original} {original_roles} -> {resulting} {returned_roles}")
            if relation.multiplicity != returned.multiplicity:
                original_multiplicity = relation.multiplicity.value if relation.multiplicity else "unspecified"
                returned_multiplicity = returned.multiplicity.value if returned.multiplicity else "unspecified"
                record("Relationship multiplicities changed",
                       f"{original}: {original_multiplicity} -> {returned_multiplicity}")
    messages = []
    for kind, details in losses.items():
        details = sorted(set(details))
        excerpt = "; ".join(details[:6])
        if len(details) > 6:
            excerpt += f"; and {len(details) - 6} more"
        messages.append(f"{kind} ({len(details)}): {excerpt}")
    return messages
