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

"""Report actual native ontology declaration losses without rewriting the document."""
from __future__ import annotations

from ossie.models import OssieOntologyModel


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
