"""Resolve only the reviewed conflict blocks from the fixed Dec 18 merge.

This is a verification candidate, not an accepted upstream patch. No blanket
ours/theirs checkout is allowed. Each file's three index-stage blob IDs and
number of conflict markers must match the reviewed evidence.
"""
import ast
from pathlib import Path
import re
import subprocess

spec = {
    "dbt/README.md": (["3abdd6a167bc834cc0221bee554333316a2cc6d5","aa762ffcae12fa4c621462cba4ed1a7fcf058329","afa7b010d83ec35ed78aea3f93c6157b35003641"], "TTT"),
    "dbt/src/ossie_dbt/cli.py": (["3fe1321a7b80277916a57f4db4640c8c7cb60354","71ac987051f11568a81053f5d87bec7cedf7fb14","3bf5af751dcc3c98ca9724db42513155d11e3b7d"], "O"),
    "dbt/src/ossie_dbt/converter_issues.py": (["0ba07e550186e14d5f255d8432a7e0e185af31bc","2b6d08c22e27ec8fdfb0d2bc2ae23b379d437253","917c1238c45812de8e72ca5b58f766971b81275a"], "O"),
    "dbt/src/ossie_dbt/filter_utils.py": (["0b47460f9b22501237f6417fc0635ea7ea52a1f9","79d086d6055f3fe9c77d3d8cc134a994105732b1","72525ee104a6e945595c8480be76e6a4154323c8"], "TTTT"),
    "dbt/src/ossie_dbt/msi_to_ossie.py": (["4a43008e46c6f76024dd3cd8ba065116879ed4e1","5ec8366709458a0913904742c0a944c4d893ca0b","46e68292b6cb5a5a194b2119c419e9c6c63e5bea"], "TT"),
    "dbt/src/ossie_dbt/ossie_to_msi.py": (["a0bb767370967ba8e55cff5828082b761ba4bd36","dc988bec64a730c1ac81d8cae02813e73759b4f3","5ae74aeae99898f2064b8df6349d1ce128a079a5"], "BBB TOTOOOTT".replace(" ", "")),
    "dbt/tests/test_msi_to_ossie.py": (["223259274aff9624009748362cfcd079386a9ea6","c601d6d99af5874fe4525fe1f6c4cb275021117c","a7dbd6724d2f89eda47799cae10ef487bb6e7627"], "TT"),
    "dbt/tests/test_ossie_to_msi.py": (["27b051eb40fdc2b224d100d9c58c0bf7916965f9","40534359a891dc1233d67e6fde2cf364423f9894","147759824ab9f0bc431750c5aff288e612ac6b4a"], "TBOOTT TOTTT".replace(" ", "")),
}
# O: keep our unique scoped metric, provenance, or literal-safe code.
# T: keep the accepted upstream semantics, including date-part, ambiguity,
# portable SQL selection, PostgreSQL ROUND, and related tests.
# B: retain both independent imports/constants/definitions.
spec["dbt/src/ossie_dbt/ossie_to_msi.py"] = (spec["dbt/src/ossie_dbt/ossie_to_msi.py"][0], ["B","B","B","T","O","T","O","O","O","T","T"])
spec["dbt/tests/test_ossie_to_msi.py"] = (spec["dbt/tests/test_ossie_to_msi.py"][0], ["T","B","O","O","T","T","T","O","T","T","T"])
stage = {}
for line in subprocess.check_output(["git","ls-files","-u"],text=True).splitlines():
    meta, path = line.split("\t",1)
    mode, sha, n = meta.split()
    stage.setdefault(path,{})[int(n)] = sha
assert set(stage) == set(spec), sorted(stage)
for path,(shas,choices) in spec.items():
    assert [stage[path][i] for i in (1,2,3)] == shas, (path,stage[path])
test_path="dbt/tests/test_ossie_to_msi.py"
upstream_test=subprocess.check_output(["git","show",":3:"+test_path], text=True)
pattern=re.compile(r"^<<<<<<< HEAD\n(.*?)^=======\n(.*?)^>>>>>>> [^\n]+\n",re.M|re.S)
for path,(_,choices) in spec.items():
    p=Path(path)
    source=p.read_text()
    matches=list(pattern.finditer(source))
    assert len(matches)==len(choices), (path,len(matches),len(choices))
    index=iter(choices)
    def choose(m):
        choice=next(index)
        ours,theirs=m.group(1),m.group(2)
        if choice=="O":return ours
        if choice=="T":return theirs
        return ours + ("\n\n" if path.endswith("/ossie_to_msi.py") and ours.startswith("class Unsupported") else "") + theirs
    result=pattern.sub(choose,source)
    assert "<<<<<<< HEAD" not in result and "\n>>>>>>>" not in result
    if path=="dbt/src/ossie_dbt/ossie_to_msi.py":
        # Upstream now always excludes non-SQL dialects in fields and metrics.
        # The old sql_only argument is no longer needed.
        result=result.replace(", sql_only=True)",")")
        assert "sql_only=True" not in result
    if path==test_path:
        # The five upstream tests whose conflicts overlap different local tests
        # are retained verbatim as separate methods, not mixed with our assertions.
        names={
            "test_the_top_level_sql_wins_over_a_vendor_dialect",
            "test_ansi_sql_still_takes_precedence_over_the_top_level_sql",
            "test_opaque_only_field_is_omitted",
            "test_non_sql_entries_cannot_supply_a_dimension",
            "test_the_first_entry_of_the_converter_dialect_wins_when_the_dialect_is_repeated",
        }
        tree=ast.parse(upstream_test)
        lines=upstream_test.splitlines(keepends=True)
        found={}
        for node in ast.walk(tree):
            if isinstance(node,ast.FunctionDef) and node.name in names:
                start=min([node.lineno]+[x.lineno for x in node.decorator_list])-1
                found[node.name]="".join(lines[start:node.end_lineno])
        assert set(found)==names,found.keys()
        result+="\n\nclass TestCurrentMainConflictRetainedCases:\n"
        result+="    \"\"\"Keep the accepted upstream assertions alongside our existing tests.\"\"\"\n\n"
        result+="\n\n".join(found[n].rstrip() for n in sorted(found))+"\n"
    if path.endswith(".py"):
        ast.parse(result,filename=path)
    p.write_text(result)
    print("RESOLVED_REVIEWED_HUNKS",path,len(choices))
    subprocess.run(["git","add",path],check=True)
assert not subprocess.check_output(["git","ls-files","-u"],text=True)
