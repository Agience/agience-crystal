"""Crystal reads where its services live from `crystal.config` alone, and pushes only with a token.

`MANTLE_URI`, `ORIGIN_URI` and `CRYSTAL_URI` are read from the environment in `config.py` and
nowhere else, so one setting moves every caller. The operator push signs a service token before it
sends anything; with none it refuses, logged as an error, and sends nothing to Mantle.
"""
from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path

import crystal.push as push_mod

SRC = Path(push_mod.__file__).resolve().parent
NAMES = {"MANTLE_URI", "ORIGIN_URI", "CRYSTAL_URI"}


def _env_reads(tree: ast.AST):
    """Each name read through `os.getenv(...)` or `os.environ[...]` / `os.environ.get(...)`."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args:
            f = node.func
            getenv = f.attr == "getenv"
            environ_get = (f.attr == "get" and isinstance(f.value, ast.Attribute)
                           and f.value.attr == "environ")
            if (getenv or environ_get) and isinstance(node.args[0], ast.Constant):
                yield node.args[0].value
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute)
                and node.value.attr == "environ" and isinstance(node.slice, ast.Constant)):
            yield node.slice.value


def test_the_service_urls_are_read_from_the_environment_only_in_config():
    found = {}
    for path in SRC.rglob("*.py"):
        if path.name == "config.py" and path.parent == SRC:
            continue
        names = NAMES & set(_env_reads(ast.parse(path.read_text(encoding="utf-8"))))
        if names:
            found[str(path.relative_to(SRC))] = sorted(names)
    assert not found, found


def test_config_reads_each_of_them():
    tree = ast.parse((SRC / "config.py").read_text(encoding="utf-8"))
    assert NAMES <= set(_env_reads(tree))


def test_a_push_with_no_service_token_sends_nothing_and_is_not_retried(monkeypatch, caplog):
    sent = []
    for verb in ("get", "post", "patch"):
        monkeypatch.setattr(push_mod.requests, verb, lambda *a, **k: sent.append(a))

    def _no_token():
        raise RuntimeError("system principal unresolvable")

    monkeypatch.setattr(push_mod, "_service_token", _no_token)
    monkeypatch.setattr(push_mod, "platform_operators_id", lambda: "platform-operators")
    slept = []

    async def sleep(d):
        slept.append(d)

    class _Registry:
        """Reads the catalogue once per definition, as the real registry's upsert does first."""

        def __init__(self, client):
            self.client = client

        def register(self, op):
            self.client._get("/artifacts/visible")

    monkeypatch.setattr(push_mod, "OperatorRegistry", _Registry)
    monkeypatch.setattr(push_mod, "_split_valid", lambda ops: list(ops))
    caplog.set_level(logging.DEBUG, logger="operators.push")
    op = {"id": "op.t.a"}
    n, err = push_mod._attempt([op])
    assert (n, sent) == (push_mod.PUSH_REFUSED, [])
    assert "no service token" in err
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors and "push refused" in errors[0].getMessage()

    asyncio.run(push_mod.register_manifests([op], sleep=sleep))
    assert sent == [] and slept == [], "a refusal is not retried"
