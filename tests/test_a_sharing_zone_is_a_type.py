"""A sharing zone is a type (architecture section 60): its scope, the receivers and actions its grants
carry, its members and its conditions, in a context Mantle can read inside the create of any other
artifact."""
import json
from pathlib import Path

TYPES = Path(__file__).resolve().parents[1] / "src" / "crystal" / "types" / "application"


def test_a_zone_states_its_scope_receivers_members_actions_and_conditions_readably():
    zone = json.loads((TYPES / "vnd.agience.zone+json" / "type.json").read_text(encoding="utf-8"))
    assert zone["content_type"] == "application/vnd.agience.zone+json"
    assert zone["readable_context"] is True, "Mantle reads the rule inside every create"
    schema = zone["context_schema"]
    assert {"scope", "receivers", "members", "actions", "conditions"} <= set(schema)
    assert schema["receivers"]["type"] == "array" and "exclusion" in schema["receivers"]["description"]
