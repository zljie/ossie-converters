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

"""Guarded Ossie metric scope provenance in MetricFlow config.meta.

MetricFlow has a global metric namespace. This annotation preserves an authored
Ossie scope/expression only while the native metric family and semantic-model
bindings are unchanged. Native expressions are always exported independently;
this marker never supplies a metric that the native manifest cannot express.
"""

from collections import Counter
from copy import deepcopy
import hashlib
import json

from metricflow_semantic_interfaces.implementations.element_config import PydanticSemanticLayerElementConfig
from metricflow_semantic_interfaces.errors import ModelTransformError
from ossie import OssieMetric

from ossie_dbt.ratio_helpers import _signature

ORIGIN_KEY = "scoped_metric_origin"


def without_origin_meta(meta: dict) -> dict:
    """Remove only converter-owned provenance, retaining user annotations."""
    result = deepcopy(meta)
    namespace = result.get("ossie")
    if isinstance(namespace, dict) and ORIGIN_KEY in namespace:
        namespace.pop(ORIGIN_KEY)
        if not namespace:
            result.pop("ossie")
    return result


def _origin_signature(marker: dict, metrics, models) -> str:
    native = deepcopy(list(metrics))
    for metric in native:
        if metric.config is not None:
            metric.config.meta = without_origin_meta(metric.config.meta)
    bindings = [json.loads(model.json(exclude_none=True, exclude={"metadata"}))
                for model in sorted(models, key=lambda model: model.name)]
    payload = {"origin": {k: v for k, v in marker.items() if k != "signature"},
               "native": _signature(native), "bindings": bindings}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def mark_origin(owner, source: OssieMetric, dataset: str | None, family, models, dependencies=None) -> bool:
    """Record origin after all real native metrics have been produced."""
    config = deepcopy(owner.config) if owner.config is not None else PydanticSemanticLayerElementConfig()
    namespace = config.meta.setdefault("ossie", {})
    if not isinstance(namespace, dict) or ORIGIN_KEY in namespace:
        return False
    marker = {
        "version": 1,
        "dataset": dataset,
        "metric": source.model_dump(mode="json", exclude_none=True),
        "family": sorted(metric.name for metric in family),
        "models": sorted(model.name for model in models),
        "dependencies": dependencies or {},
    }
    marker["signature"] = _origin_signature(marker, family, models)
    namespace[ORIGIN_KEY] = marker
    owner.config = config
    return True


def unchanged_origins(manifest) -> tuple[dict, list[str]]:
    """Return validated origins and explicit diagnostic names for stale markers.

    The marker payload itself is part of the signature. A native edit, changed
    source binding, malformed/tampered payload, or missing dependency prevents
    restoration; normal import continues using the current native definition.
    """
    index = {metric.name: metric for metric in manifest.metrics}
    counts = Counter(metric.name for metric in manifest.metrics)
    models = {model.name: model for model in manifest.semantic_models}
    model_counts = Counter(model.name for model in manifest.semantic_models)
    origins, stale = {}, []
    for metric in manifest.metrics:
        namespace = metric.config.meta.get("ossie") if metric.config is not None else None
        if not isinstance(namespace, dict) or ORIGIN_KEY not in namespace:
            continue
        marker = namespace[ORIGIN_KEY]
        try:
            if not isinstance(marker, dict) or marker.get("version") != 1:
                raise ValueError("unknown origin format")
            source = OssieMetric.model_validate(marker["metric"])
            family, model_names = marker["family"], marker["models"]
            dataset, dependencies = marker["dataset"], marker["dependencies"]
            if (source.name != metric.name or not isinstance(family, list)
                    or not family or len(set(family)) != len(family)
                    or metric.name not in family or any(counts[name] != 1 for name in family)
                    or not isinstance(model_names, list) or not model_names
                    or len(set(model_names)) != len(model_names)
                    or any(model_counts[name] != 1 for name in model_names)
                    or (dataset is not None and dataset not in model_names)
                    or not isinstance(dependencies, dict)
                    or (dataset is not None and dependencies)
                    or (dataset is None and not dependencies)
                    or any(not isinstance(name, str) or target not in model_names
                           for name, target in dependencies.items())):
                raise ValueError("invalid origin bindings")
            expected = _origin_signature(marker, [index[name] for name in family],
                                         [models[name] for name in model_names])
            if marker.get("signature") != expected:
                raise ValueError("native definition or origin changed")
            origins[metric.name] = marker
        except (KeyError, TypeError, ValueError, ModelTransformError):
            stale.append(metric.name)
    # A model-scoped AGG expression is meaningful only when its referenced
    # dataset scopes are restored too. A removed marker must not leave a dangling AGG.
    changed = True
    while changed:
        changed = False
        for name, marker in list(origins.items()):
            if any(dependency not in origins or origins[dependency]["dataset"] != dataset
                   or dataset is None or origins[dependency]["dependencies"]
                   for dependency, dataset in marker["dependencies"].items()):
                origins.pop(name)
                stale.append(name)
                changed = True
    return origins, sorted(set(stale))
