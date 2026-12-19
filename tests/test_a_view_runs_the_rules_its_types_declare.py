"""A container's view is the rules its members' types declare, run by Crystal."""
import asyncio
import json
import pathlib

import pytest

from crystal import views
from crystal.dispatcher import Dispatcher
from crystal.topology import Topology
from crystal.type_registry import TypeRegistry

TYPES = pathlib.Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"
COLLECTION = "application/vnd.agience.collection+json"

#: A Markdown report's Status line, as every reader parses it.
STATUS_CASES = [
    ("FR-020 Fleet\nStatus: Open. Raised 2026-11-12.", False),
    ("Item 50 Runs\nPriority: P2\nStatus: verified 2026.11.24", False),
    ("Item 12 Old\nStatus: closed in 202611.12.2", True),
    ("Item 13 Old\nStatus:   Closed in 202611.12.2 (verified)", True),
    ("Item 14 Quote\nThe log said Status: closed\nStatus: open", False),
    ("Item 15 First wins\nStatus: closed in 202611.12.2\nStatus: open", True),
    ("FR-099 No status line", False),
    ("Item 16 Prefix only\nStatus: closedown planned", False),
]


@pytest.fixture(scope="module")
def registry():
    reg = TypeRegistry()
    assert reg.load_builtin(TYPES) > 0
    reg.register({"content_type": "application/vnd.agience.backlog-item+json",
                  "inherits": ["application/json"],
                  "view": {"apart": {"closed": {"label": "Closed",
                                                "when": {"field": "context.state",
                                                         "equals": "closed"}}}}},
                 server="lumen")
    return reg


def item(i, ct="text/plain", **kw):
    return {"id": f"a{i}", "context": json.dumps({"content_type": ct, "title": f"t{i}"}),
            "state": "committed", "created_time": f"2026-11-{10 + i:02d}", **kw}


@pytest.mark.parametrize("text,closed", STATUS_CASES)
def test_a_markdown_report_is_closed_by_its_first_status_line(registry, text, closed):
    rules = views.Rules(registry)
    md = {"content": text, "context": {"content_type": "text/markdown"}}
    got = {k for k, s in rules.apart("text/markdown").items() if views.holds(s.get("when"), md)}
    assert got == ({"closed"} if closed else set())


@pytest.mark.parametrize("ct,kind", [
    ("application/pdf", "pdf"),
    ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "document"),
    ("application/vnd.ms-excel", "document"),
    ("application/vnd.agience.backlog-item+json", "backlog-item"),
    ("text/markdown", "text"),
    ("image/png; q=1", "image"),
    ("", "unknown"),
])
def test_a_member_s_kind_is_named_by_the_first_rule_its_type_matches(registry, ct, kind):
    assert views.Rules(registry).kind(ct) == kind


def test_a_chosen_set_shows_exactly_the_members_it_sets_apart(registry):
    rules = views.Rules(registry)
    members = [
        item(1),
        item(2, state="archived"),
        item(3, "application/vnd.agience.backlog-item+json"),
        {**item(4, "application/vnd.agience.backlog-item+json"),
         "context": {"content_type": "application/vnd.agience.backlog-item+json",
                     "state": "closed"}},
        {**item(5, "text/markdown"), "content": "x\nStatus: closed in 1", "state": "archived"},
        {"id": "box"},
    ]
    ids = lambda r: [a["id"] for a in r["artifacts"]]  # noqa: E731
    plain = views.evaluate(rules, members, {}, container_id="box")
    assert ids(plain) == ["a3", "a1"]
    assert {c["key"]: c["count"] for c in plain["chips"]} == {"archived": 2, "closed": 2}
    assert ids(views.evaluate(rules, members, {"apart": ["archived"]})) == ["a2"]
    assert ids(views.evaluate(rules, members, {"apart": ["closed"]})) == ["a4"]
    assert ids(views.evaluate(rules, members, {"apart": ["closed", "archived"]})) == ["a5"]
    assert ids(views.evaluate(rules, members, {"hidden_kinds": ["backlog-item"]},
                              container_id="box")) == ["a1"]
    assert ids(views.evaluate(rules, members, {"kinds": ["backlog-item"]},
                              container_id="box")) == ["a3"]
    assert {k["key"]: k["count"] for k in plain["kinds"]} == {"text": 1, "backlog-item": 1}


def test_archived_is_always_offered_and_closed_only_when_some_member_is(registry):
    chips = views.evaluate(views.Rules(registry), [item(1)], {})["chips"]
    assert chips == [{"key": "archived", "label": "Archived", "count": 0}]


def test_a_chip_carries_the_label_its_member_s_type_declares(registry):
    closed = item(2, "application/vnd.agience.backlog-item+json")
    closed["context"] = json.dumps({**json.loads(closed["context"]), "state": "closed"})
    chips = views.evaluate(views.Rules(registry), [item(1, "application/vnd.agience.backlog-item+json"), closed], {})
    assert {c["key"]: c["label"] for c in chips["chips"]}["closed"] == "Closed"


def test_a_member_listed_twice_shows_once(registry):
    a = {**item(1), "root_id": "r1"}
    b = {**item(2), "root_id": "r1"}
    assert len(views.evaluate(views.Rules(registry), [a, b], {})["artifacts"]) == 1


@pytest.mark.parametrize("sort,want", [
    ("recent", ["a3", "a2", "a1"]),
    ("created", ["a3", "a2", "a1"]),
    ("title", ["a1", "a2", "a3"]),
    ("modified", ["a1", "a3", "a2"]),
    ("manual", ["a2", "a1", "a3"]),
])
def test_each_declared_sort_orders_the_shown_members(registry, sort, want):
    members = [item(2), {**item(1), "modified_time": "2026-12-01"}, item(3)]
    got = views.evaluate(views.Rules(registry), members, {"sort": sort})
    assert [a["id"] for a in got["artifacts"]] == want


class ChildMantle:
    def __init__(self, live, archived):
        self.pages = {"live": live, "archived": archived}

    async def my_access(self, resource_id, action, *, token=None):
        return True

    async def get_artifact(self, aid, *, token=None, hydrate=False):
        return {"id": aid, "content_type": COLLECTION}

    async def children(self, aid, *, state="live", token=None):
        return self.pages[state]


def test_a_collection_s_view_op_runs_the_view(registry):
    mantle = ChildMantle([item(1)], [item(2, state="archived")])
    got = asyncio.run(Dispatcher(mantle, registry, Topology()).dispatch(
        "box", "view", {"apart": ["archived"]}, token="tok"))
    assert [a["id"] for a in got["artifacts"]] == ["a2"]


BACKLOG = "application/vnd.agience.backlog-item+json"


def sealed(i, state):
    """A Backlog item as Crystal reads it on a narrowed delegation: its sealed state is missing."""
    return {"id": f"b{i}", "content_type": BACKLOG, "state": "committed",
            "context": json.dumps({"content_type": BACKLOG})}


def opened(i, state):
    """The same item as the person reads it: the context opened, state and all."""
    return {"id": f"b{i}", "content_type": BACKLOG, "state": "committed",
            "context": json.dumps({"content_type": BACKLOG, "state": state})}


def test_a_closed_item_the_browser_passes_shows_under_closed_and_not_in_the_open_list(registry):
    mantle = ChildMantle([sealed(1, "closed"), sealed(2, "open")], [])
    members = [opened(1, "closed"), opened(2, "open")]
    plain = asyncio.run(Dispatcher(mantle, registry, Topology()).dispatch(
        "box", "view", {"apart": [], "members": members}, token="tok"))
    assert [a["id"] for a in plain["artifacts"]] == ["b2"]
    assert {c["key"]: c["count"] for c in plain["chips"]}["closed"] == 1
    closed = asyncio.run(Dispatcher(mantle, registry, Topology()).dispatch(
        "box", "view", {"apart": ["closed"], "members": members}, token="tok"))
    assert [a["id"] for a in closed["artifacts"]] == ["b1"]


def test_a_view_with_no_members_passed_reads_the_children_itself(registry):
    mantle = ChildMantle([opened(1, "closed"), item(3)], [item(4, state="archived")])
    got = asyncio.run(Dispatcher(mantle, registry, Topology()).dispatch(
        "box", "view", {"apart": []}, token="tok"))
    assert [a["id"] for a in got["artifacts"]] == ["a3"]
    assert {c["key"]: c["count"] for c in got["chips"]} == {"archived": 1, "closed": 1}


def test_a_member_no_rule_names_is_shown_but_its_kind_is_not_offered(registry):
    got = views.evaluate(views.Rules(registry), [{**item(1), "context": {}}, item(2)], {})
    assert [a["id"] for a in got["artifacts"]] == ["a2", "a1"]
    assert got["kinds"] == [{"key": "text", "count": 1}]


def derived(i, owner=None, kind=None, **kw):
    ctx = {"content_type": "text/plain", "title": f"t{i}"}
    if owner:
        ctx["source_artifact_id"] = owner
    if kind:
        ctx["type"] = kind
    return {**item(i), "context": ctx, **kw}


def test_a_derived_member_stands_in_its_owner_s_section_and_is_counted_there(registry):
    members = [item(1), derived(2, "a1"), derived(3, "a2"), derived(4, kind="transcript"),
               derived(5, "gone"), derived(6, kind="palette-output"), derived(7, "a1", state="archived")]
    got = views.evaluate(views.Rules(registry), members, {"sort": "manual"})
    assert got["primary"] == ["a1"]
    assert got["sections"] == [
        {"id": "owner:a1", "title": "t1 Artifacts", "keys": ["a2", "a3"]},
        {"id": "transcripts", "title": "Transcripts", "keys": ["a4"]},
        {"id": "stream-sessions", "title": "Stream Sessions", "keys": ["a5"]},
        {"id": "palette-outputs", "title": "Transform Outputs", "keys": ["a6"]},
    ]
    assert got["owned"] == {"a1": 2}


def test_a_list_with_nothing_derived_has_no_sections(registry):
    got = views.evaluate(views.Rules(registry), [item(1), item(2)], {})
    assert got["sections"] == [] and got["owned"] == {} and got["primary"] == ["a2", "a1"]


def processing(i, **status):
    return {"id": f"p{i}", "state": "committed", "created_time": f"2026-11-{10 + i:02d}",
            "context": json.dumps({"content_type": "application/pdf", "title": f"p{i}",
                                   "processing": status})}


@pytest.mark.parametrize("status,locked", [
    ({"status": "pending_upload"}, True),
    ({"status": "pending_handler"}, True),
    ({"asset_status": "uploading"}, True),
    ({"content_status": "pending_handler"}, True),
    ({"status": "failed", "content_status": "pending_handler"}, False),
    ({"status": "ready"}, False),
    ({}, False),
])
def test_the_root_type_withholds_what_it_declares_while_content_arrives(registry, status, locked):
    got = views.evaluate(views.Rules(registry), [processing(1, **status)], {})
    assert got["locked"] == ({"p1": ["archive", "remove", "restore"]} if locked else {})


def test_a_type_adds_its_own_locks_to_what_it_inherits(registry):
    registry.register({"content_type": "application/vnd.agience.locking-test+json",
                       "inherits": ["application/json"],
                       "view": {"locks": [{"actions": ["share", "archive"],
                                           "when": {"field": "context.busy", "equals": True}}]}},
                      server="lumen")
    member = {"id": "q1", "state": "committed", "created_time": "2026-11-11",
              "context": json.dumps({"content_type": "application/vnd.agience.locking-test+json",
                                     "busy": True, "processing": {"status": "pending_upload"}})}
    got = views.evaluate(views.Rules(registry), [member], {})
    assert got["locked"] == {"q1": ["share", "archive", "remove", "restore"]}


def test_a_reminder_s_machinery_stands_apart_from_the_person_s_artifacts(registry):
    """A reminder's schedule, each firing's run and notice, and an enrolled device are the platform's,
    kept in the person's Inbox: the Inbox's view shows the artifact and sets them apart under a chip."""
    rules = views.Rules(registry)
    members = [item(1, "text/markdown"),
               item(2, "application/vnd.agience.schedule+json"),
               item(3, "application/vnd.agience.scheduled-run+json"),
               item(4, "application/vnd.agience.notice+json"),
               item(5, "application/vnd.agience.push-subscription+json")]
    ids = lambda r: sorted(a["id"] for a in r["artifacts"])  # noqa: E731
    assert ids(views.evaluate(rules, members, {})) == ["a1"]
    assert ids(views.evaluate(rules, members, {"apart": ["reminders"]})) == ["a2", "a3", "a4"]
    assert ids(views.evaluate(rules, members, {"apart": ["devices"]})) == ["a5"]
