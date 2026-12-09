"""Each agent artifact made, changed or removed is posted to Origin's agent directory
route with its owner; other artifacts and other events post nothing."""
import asyncio
import json

from crystal.agent_directory import AgentDirectoryDriver, directory_change

AGENT = "application/vnd.agience.agent+json"


class _Driver(AgentDirectoryDriver):
    def __init__(self):
        super().__init__("ws://mantle/events", identity=None)
        self.posted = []

    async def post(self, body):
        self.posted.append(body)


def _run(driver, msg):
    asyncio.run(driver.handle(msg))
    return driver.posted


def test_an_agent_made_is_put_with_its_owner_and_title():
    msg = {"event": "artifact.created", "payload": {"artifact": {
        "id": "a-1", "root_id": "a-1", "content_type": AGENT, "created_by": "person-1",
        "context": json.dumps({"title": "Scout"})}}}
    assert _run(_Driver(), msg) == [{"change": "made", "ref": "a-1", "name": "Scout",
                                     "kind": "agent", "owner": "person-1"}]


def test_an_agent_changed_is_put_again_under_its_root():
    msg = {"event": "artifact.updated", "payload": {"artifact": {
        "id": "v-2", "root_id": "a-1", "content_type": AGENT, "created_by": "person-1",
        "context": {"title": "Scout II"}}}}
    assert _run(_Driver(), msg) == [{"change": "changed", "ref": "a-1", "name": "Scout II",
                                     "kind": "agent", "owner": "person-1"}]


def test_an_agent_removed_is_taken_out_from_the_flat_delete_payload():
    msg = {"event": "artifact.deleted", "payload": {
        "id": "a-1", "content_type": AGENT, "created_by": "person-1"}}
    assert _run(_Driver(), msg) == [{"change": "removed", "ref": "a-1", "name": "",
                                     "kind": "agent", "owner": "person-1"}]


def test_other_artifacts_and_events_post_nothing():
    driver = _Driver()
    _run(driver, {"event": "artifact.created", "payload": {"artifact": {
        "id": "n-1", "content_type": "text/markdown", "created_by": "person-1"}}})
    _run(driver, {"event": "artifact.invoke.started", "payload": {"artifact": {
        "id": "a-1", "content_type": AGENT}}})
    _run(driver, {"event": "artifact.created", "payload": {"content_type": AGENT}})
    assert driver.posted == []
    assert directory_change({}) is None


def test_a_failed_post_is_kept_from_the_feed():
    class _Down(_Driver):
        async def post(self, body):
            raise RuntimeError("origin down")

    asyncio.run(_Down().handle({"event": "artifact.deleted", "payload": {
        "id": "a-1", "content_type": AGENT, "created_by": "person-1"}}))
