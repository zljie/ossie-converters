"""Reconcile exactly the 2026-12-21 upstream merge, retaining both regression sets.
Fork-only CI driver; refuse any different conflict stages rather than guessing.
"""
import ast
import hashlib
from pathlib import Path
import re
import subprocess
import tempfile

EXPECTED = {
    "dbt/README.md": ("afa7b010d83ec35ed78aea3f93c6157b35003641", "a15450075a9d923f4857d1a502c2b396bbbac52f", "6c99a4166076b5dcd249f1fece8f8ef9dd0e6d71"),
    "dbt/src/ossie_dbt/cli.py": ("3bf5af751dcc3c98ca9724db42513155d11e3b7d", "e1efb32e1970b28d7f657244c6fc47232bde5beb", "eed630b852ebd192c7c0ebc538a9f4ad0ffbf999"),
    "dbt/src/ossie_dbt/filter_utils.py": ("72525ee104a6e945595c8480be76e6a4154323c8", "95dab2ec63b25c46562103fdc158edbd793261af", "025fc6e5a9ab8fbaa0ed0ce21ea3f2d65eedfa9d"),
    "dbt/src/ossie_dbt/msi_to_ossie.py": ("46e68292b6cb5a5a194b2119c419e9c6c63e5bea", "fef029e5a09aa462ca9a41774ea4cf2cb10c0465", "313b0f9f928cc592aa817bbeeb4bd1d0bfd69167"),
    "dbt/src/ossie_dbt/ossie_to_msi.py": ("5ae74aeae99898f2064b8df6349d1ce128a079a5", "7538837de7f59238e9258182eb01d27e1c147ddb", "cdc6f4bdb13714216d9d78c3d12bc76543e9420e"),
    "dbt/tests/test_ossie_to_msi.py": ("147759824ab9f0bc431750c5aff288e612ac6b4a", "d093e4ab2fcc9484a4e53517d8ca43d3e57e04d4", "ce55f56a1cd09e0cbbc82816b0022a55b5b9a833"),
}
def git(*args):
    return subprocess.check_output(["git", *args])
def replace_one(text, old, new):
    assert text.count(old) == 1, old
    return text.replace(old, new, 1)
def blob_sha(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
def merge(path, stages):
    with tempfile.TemporaryDirectory() as td:
        files=[]
        for i, data in enumerate(stages):
            f=Path(td)/str(i)
            f.write_bytes(data)
            files.append(str(f))
        p=subprocess.run(["git","merge-file","-p","-L","ours","-L","base","-L","theirs",files[1],files[0],files[2]],capture_output=True)
        assert 0 < p.returncode < 128, (path,p.returncode,p.stderr)
        s=p.stdout.decode()
        blocks=list(re.finditer(r"^<<<<<<< ours\n(.*?)^=======\n(.*?)^>>>>>>> theirs\n",s,re.M|re.S))
        assert len(blocks)==p.returncode,(path,len(blocks),p.returncode)
    def choose(i,a,b):
        if path.endswith("README.md") or path.endswith("filter_utils.py"):
            return b
        if path.endswith("/cli.py"):
            return replace_one(a, "OssieToMSIConverter().convert(document)", "OssieToMSIConverter(dialect=OssieDialect(args.dialect)).convert(document)")
        if path.endswith("/msi_to_ossie.py"):
            return replace_one(b,"config.meta.items()","without_origin_meta(config.meta).items()")
        if path.endswith("/test_ossie_to_msi.py"):
            if i==0:
                # The insertion points overlap but the tests are unrelated.
                return a + "\n\n" + b
            assert not a.strip()
            return b
        assert path.endswith("/ossie_to_msi.py")
        if i in (0,6):
            return a # scope provenance requires the semantic models as bindings
        if i in (1,2,3,4,5):
            return b # accepted upstream key uniqueness, shared entities, WHERE guard and date-unit AST
        if i==7:
            # Keep the deferred AGG path instead of reintroducing upstream's ordinary metric loop.
            return replace_one(a, "            converted.config = config\n",
                "            converted.config = self._merge_extended_metadata_into_config(config, metric.extended_metadata)\n"
                "            converted.label = self._msi_label(metric.display_name)\n")
        if i in (8,9):
            return a.replace("taken_names=", "portable_postgres=portable_postgres, taken_names=", 1)
        if i==10:
            return replace_one(b,"    def _expand_metric_fields(self, sql: str, dataset: OssieDataset, dialect: str) -> str:\n",a)
        raise AssertionError((path,i))
    parts=[]
    last=0
    for i,m in enumerate(blocks):
        parts.append(s[last:m.start()])
        parts.append(choose(i,m[1],m[2]))
        last=m.end()
    parts.append(s[last:])
    s="".join(parts)
    if path.endswith("/ossie_to_msi.py"):
        # Normal metrics still pass through the scoped append helper. Carry upstream
        # display metadata and explicit dialect selection into that shared code path.
        s=replace_one(s,"        # Reserve sub-metric names on a copy, so a dropped metric leaves no gap in the numbering.\n",
            "        config = self._merge_extended_metadata_into_config(config, metric.extended_metadata)\n"
            "        label = self._msi_label(metric.display_name)\n"
            "        # Reserve sub-metric names on a copy, so a dropped metric leaves no gap in the numbering.\n")
        s=replace_one(s,"                taken_names=reserved_names,\n                config=config,\n",
            "                portable_postgres=self._uses_portable_postgres(metric.expression),\n"
            "                taken_names=reserved_names,\n                config=config,\n                label=label,\n")
        # Dataset-scoped expansion re-extracts the aggregate's value and otherwise
        # discards the portable PostgreSQL scalar division adjustment.
        s=replace_one(s,"                    agg, col, percentile, use_discrete = expanded_agg\n",
            "                    agg, col, percentile, use_discrete = expanded_agg\n"
            "                    if portable_postgres:\n                        col = postgres_division_sql(col)\n")
    assert not re.search(r"^(<<<<<<<|=======|>>>>>>>)",s,re.M)
    if path.endswith(".py"):
        ast.parse(s,filename=path)
    print(path,"resolved blocks",len(blocks))
    return s

paths=git("diff","--name-only","--diff-filter=U").decode().splitlines()
assert set(paths)==set(EXPECTED),paths
for path in paths:
    stages=[git("show",f":{i}:{path}") for i in (1,2,3)]
    assert tuple(map(blob_sha,stages))==EXPECTED[path],path
    text=merge(path,stages)
    Path(path).write_text(text)
    git("add",path)
assert not git("diff","--name-only","--diff-filter=U")
git("diff","--cached","--check")
print("Resolved 20 reviewed blocks; no tests removed; actual native and unit gates remain mandatory.")
