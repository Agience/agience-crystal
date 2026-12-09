"""A type says in its `ui` block whether it is everyday (`everyday: true`): what a person makes most,
which the create list offers first. Markdown, Plain text and Collection are; an everyday type is one
a person can create."""
import json
from pathlib import Path

TYPES = Path(__file__).resolve().parents[1] / "src" / "crystal" / "types"


def _ui():
    for p in TYPES.rglob("type.json"):
        d = json.loads(p.read_text(encoding="utf-8"))
        yield d.get("content_type"), d.get("ui") or {}


def test_markdown_plain_text_and_collection_are_everyday():
    everyday = {ct for ct, ui in _ui() if ui.get("everyday")}
    assert {"text/markdown", "text/plain", "application/vnd.agience.collection+json"} <= everyday


def test_an_everyday_type_is_creatable():
    assert [ct for ct, ui in _ui() if ui.get("everyday") and not ui.get("creatable")] == []
