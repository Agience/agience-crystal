"""A person, each channel's record of them (a handle), and the same-as link that joins the two
are types (architecture §59): the person holds a name only, a handle its channel, value and
whether it is verified, and the link its relation, evidence and asserter, linking both records."""
import json
from pathlib import Path

TYPES = Path(__file__).resolve().parents[1] / "src" / "crystal" / "types" / "application"
PERSON = "application/vnd.agience.person+json"
HANDLE = "application/vnd.agience.handle+json"


def _type(name: str) -> dict:
    return json.loads((TYPES / name / "type.json").read_text(encoding="utf-8"))


def test_a_person_holds_a_name_and_nothing_that_reaches_them():
    person = _type("vnd.agience.person+json")
    assert person["content_type"] == PERSON
    assert list(person["fields"]) == ["name"]


def test_a_handle_is_a_channel_a_value_and_whether_it_is_verified():
    handle = _type("vnd.agience.handle+json")
    assert handle["content_type"] == HANDLE
    assert set(handle["fields"]) == {"channel", "value", "verified"}
    assert handle["fields"]["verified"]["type"] == "boolean"


def test_a_same_as_link_keeps_its_evidence_and_asserter_and_links_both_records():
    link = _type("vnd.agience.same-as+json")
    fields = link["fields"]
    assert fields["relation"]["values"] == ["same-as", "not-same"]
    assert all(fields[f]["required"] and fields[f]["immutable"] for f in ("relation", "evidence", "asserted_by"))
    assert set(link["edges"]) == {"of", "to"}
    assert {HANDLE, PERSON} <= set(link["edges"]["of"]) and {HANDLE, PERSON} <= set(link["edges"]["to"])
