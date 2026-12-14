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

"""The native-library boundary must not silently lose ontology declarations."""

from copy import deepcopy
import json

import pytest
from pydantic import ValidationError

from ossie.models import OssieOntologyModel
from ossie_ontology.parser import OssieParser
from ossie_ontology.vendor.linkml import from_linkml_json, rdf_roundtrip_loss_messages, to_linkml_json


def _people():
    return {
        "version": "0.3.0.dev0", "name": "People",
        "concepts": [
            {"name": "Name", "type": "ValueType", "extends": ["String"]},
            {"name": "Person", "type": "EntityType", "identify_by": ["name"],
             "relationships": [{"name": "name", "roles": [{"concept": "Name"}],
                                "verbalizes": ["{Person} is called {Name}"], "multiplicity": "OneToOne"}]},
        ],
        "annotations": {
            "ontology": [{"concept": "opaque"}], "concepts": [{"name": "opaque"}],
        },
    }


def test_boundary_preserves_types_roles_and_opaque_extensions():
    document = _people()
    original = deepcopy(document)
    legacy = json.loads(to_linkml_json(json.dumps(document)))
    assert "concepts" not in legacy
    assert legacy["ontology"][0] == {"concept": "Name", "type": "ValueType", "extends": ["String"]}
    assert legacy["ontology"][1]["relationships"] == document["concepts"][1]["relationships"]
    assert legacy["annotations"] == document["annotations"]
    assert from_linkml_json(json.dumps(legacy)) == OssieOntologyModel.model_validate(document)
    assert from_linkml_json(json.dumps(document)) == OssieOntologyModel.model_validate(document)
    assert document == original


@pytest.mark.parametrize("name", ["flights", "retail", "tpch", "AutoOntologyTPCH"])
def test_boundary_round_trip_retains_complete_document_and_mappings(specs_dir, name):
    spec = OssieParser.load_data(specs_dir / f"{name}.yaml")
    assert spec.ontology_mappings
    native_json = to_linkml_json(spec.to_ossie_json())
    returned = from_linkml_json(native_json)
    assert returned == spec
    assert returned.ontology_mappings == spec.ontology_mappings


def test_legacy_native_input_is_validated_then_passed_through_unchanged():
    legacy_json = to_linkml_json(json.dumps(_people()))
    assert to_linkml_json(legacy_json) == legacy_json


@pytest.mark.parametrize("mutate", [
    lambda doc: doc.update(ontology=[]),
    lambda doc: doc.pop("concepts"),
    lambda doc: doc.update(concepts=None),
    lambda doc: doc.update(concepts=["Name"]),
    lambda doc: doc["concepts"][0].update(concept="Different"),
    lambda doc: doc["concepts"][0].pop("name"),
    lambda doc: doc["concepts"][0].pop("type"),
    lambda doc: doc["concepts"][0].update(type="UnknownType"),
    lambda doc: doc["concepts"].append(deepcopy(doc["concepts"][0])),
    lambda doc: doc["concepts"][1]["relationships"][0].pop("verbalizes"),
    lambda doc: doc.pop("version"),
    lambda doc: doc.update(description=None),
])
@pytest.mark.parametrize("convert", [to_linkml_json, from_linkml_json])
def test_mixed_or_invalid_declarations_are_rejected(mutate, convert):
    document = _people()
    mutate(document)
    with pytest.raises(ValueError):
        convert(json.dumps(document))


def test_boundary_does_not_relax_the_public_current_schema():
    legacy = json.loads(to_linkml_json(json.dumps(_people())))
    with pytest.raises(ValidationError):
        OssieOntologyModel.model_validate(legacy)
    mixed = _people()
    mixed["ontology"] = legacy["ontology"]
    with pytest.raises(ValidationError):
        OssieOntologyModel.model_validate(mixed)


@pytest.mark.parametrize("convert", [to_linkml_json, from_linkml_json])
def test_duplicate_json_keys_are_not_silently_overwritten(convert):
    text = json.dumps(_people()).replace('"name": "People"', '"name": "First", "name": "People"')
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        convert(text)


def test_equivalent_qualified_iris_do_not_produce_loss_warnings():
    original = _people()
    original["prefixes"] = {"people": "https://example.org/people/"}
    for concept in original["concepts"]:
        concept["iri"] = f"people:{concept['name']}"
        for relation in concept.get("relationships", []):
            relation["iri"] = f"people:{concept['name']}.{relation['name']}"
    expanded = deepcopy(original)
    expanded.pop("prefixes")
    for concept in expanded["concepts"]:
        concept["iri"] = concept["iri"].replace("people:", "https://example.org/people/")
        for relation in concept.get("relationships", []):
            relation["iri"] = relation["iri"].replace("people:", "https://example.org/people/")
    before = OssieOntologyModel.model_validate(original)
    after = OssieOntologyModel.model_validate(expanded)
    assert rdf_roundtrip_loss_messages(before, after) == []
    assert rdf_roundtrip_loss_messages(after, before) == []


def test_distinct_names_sharing_an_iri_are_not_arbitrarily_matched():
    document = _people()
    person = document["concepts"][1]
    person["iri"] = "https://example.org/Person"
    first = person["relationships"][0]
    first["iri"] = "https://example.org/name"
    second = {**deepcopy(first), "name": "alias"}
    person["relationships"].append(second)
    before = OssieOntologyModel.model_validate(document)
    assert rdf_roundtrip_loss_messages(before, before) == []
