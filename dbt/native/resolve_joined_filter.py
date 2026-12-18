"""Reconcile #650 exported-field context with the scoped converter on exact reviewed blobs."""
import ast
from pathlib import Path
import re
import subprocess
path="dbt/src/ossie_dbt/ossie_to_msi.py"
stages=subprocess.check_output(["git","ls-files","-u"],text=True).splitlines()
expected=["5ae74aeae99898f2064b8df6349d1ce128a079a5","ea2f81400db389622b49547e924e7614f452f999","5f09e15588d166fcc191c41f56624edfcc0ccbc9"]
assert len(stages)==3
for i,line in enumerate(stages):
    meta,name=line.split("\t",1)
    mode,sha,stage=meta.split()
    assert name==path and sha==expected[i] and stage==str(i+1),line
p=Path(path)
s=p.read_text()
pat=re.compile(r"^<<<<<<< HEAD\n(.*?)^=======\n(.*?)^>>>>>>> [^\n]+\n",re.M|re.S)
matches=list(pat.finditer(s))
assert len(matches)==3
assert "_convert_metrics(document, semantic_models)" in matches[0][1]
assert "_ExportedFields" in matches[0][2]
assert "semantic_models: List[PydanticSemanticModel]" in matches[1][1]
assert "exported: _ExportedFields" in matches[1][2]
assert "mark_origin" in matches[2][1] and "mark_ratio_helpers" in matches[2][2]
replacements=[matches[0][2].replace("_convert_metrics(document, exported)","_convert_metrics(document, semantic_models, exported)"),matches[1][1].rstrip()+" , exported: _ExportedFields\n",matches[2][1]]
it=iter(replacements)
s=pat.sub(lambda _:next(it),s)
def replace_once(old,new):
    global s
    assert s.count(old)==1,(old,s.count(old))
    s=s.replace(old,new)
replace_once("semantic_models: List[PydanticSemanticModel] , exported: _ExportedFields","semantic_models: List[PydanticSemanticModel], exported: _ExportedFields")
replace_once("self._append_metric(\n","self._append_metric(\n                exported,\n")
replace_once("def _append_metric(\n        self,\n","def _append_metric(\n        self,\n        exported: _ExportedFields,\n")
replace_once("converted = self._convert_metric(\n                metric.name,","converted = self._convert_metric(\n                exported,\n                metric.name,")
tree=ast.parse(s)
for n in ast.walk(tree):
    if isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and n.func.attr in {"_append_metric","_convert_metric"}:
        assert n.args and isinstance(n.args[0],ast.Name) and n.args[0].id=="exported",ast.unparse(n)
p.write_text(s)
subprocess.run(["git","add",path],check=True)
assert not subprocess.check_output(["git","ls-files","-u"],text=True)
print("RESOLVED_JOINED_FILTER_HUNKS",len(matches))
