"""The work-tracking pack (`types/WORK-TRACKING.md`) loads as builtin types, each kind and comment
subtype inherits its parent, and its docs list every type, every field it declares and its Jira
equivalent."""
import json
import pathlib
import re

from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
DOC = (TYPES / "WORK-TRACKING.md").read_text(encoding="utf-8")
PACK = sorted(TYPES.glob("application/vnd.agience.*/type.json"))
WI = "application/vnd.agience.work-item+json"
COMMENT = "application/vnd.agience.comment+json"
NAMES = ("work-item", "comment", "change", "workflow", "rule", "rule-run")


def _pack():
    out = {}
    for path in PACK:
        d = json.loads(path.read_text(encoding="utf-8"))
        name = d["content_type"][len("application/vnd.agience."):-len("+json")]
        if name in NAMES or name.split(".")[0] in ("work-item", "comment"):
            out[d["content_type"]] = d
    return out


def _section(ct):
    m = re.search(r"^## " + re.escape(ct) + r"\n(.*?)(?=^## |\Z)", DOC, re.S | re.M)
    assert m, f"{ct} has no section in WORK-TRACKING.md"
    return m.group(1)


def test_the_pack_loads_as_builtin_types_under_its_parents():
    pack = _pack()
    reg = TypeRegistry()
    reg.load_builtin(TYPES)
    kinds = [ct for ct in pack if ct.startswith(WI[:-5] + ".")]
    subtypes = [ct for ct in pack if ct.startswith(COMMENT[:-5] + ".")]
    assert len(kinds) == 5 and len(subtypes) == 11 and len(pack) == 22
    for ct in pack:
        assert reg.resolve(ct) is not None, ct
    for ct in kinds:
        assert pack[ct]["inherits"] == [WI]
        assert pack[ct]["fields"]["kind"]["values"] == [ct.split(".")[-1][:-5]]
    for ct in subtypes:
        assert pack[ct]["inherits"] == [COMMENT]


def test_the_docs_list_every_type_and_field_with_its_jira_equivalent():
    for ct, d in _pack().items():
        section = _section(ct)
        assert "Jira equivalent: " in section, ct
        for field in d.get("fields", {}):
            row = re.search(r"^\| " + re.escape(field) + r" \| [^|]+ \| ([^|]+) \|$", section, re.M)
            assert row, f"{ct}: {field} is not in its table"
            assert row.group(1).strip() != "-", f"{ct}: {field} names no Jira equivalent"
        for label in d.get("edges", {}):
            assert re.search(r"^\| " + re.escape(label) + r" \| ", section, re.M), f"{ct}: edge {label}"
    links = _pack()[WI]["links"]
    for label, names in links.items():
        assert f"| {label} | {names['outward']} | {names['inward']} |" in DOC
