"""`/types/visible`, `/marks` and `/types/name` answer an anonymous caller 401 before they read the
request: not a query error (422) for a missing `content_type`, and not an answer (200) for a body
with no type."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from crystal.main import app

CALLS = [("get", "/types/visible", {}), ("get", "/marks", {}),
         ("get", "/types/visible", {"params": {"content_type": "text/plain"}}),
         ("post", "/types/name", {"json": {}}), ("post", "/types/name", {})]


@pytest.mark.parametrize("method,path,kw", CALLS)
def test_an_anonymous_call_is_401(method, path, kw):
    r = getattr(TestClient(app), method)(path, **kw)
    assert r.status_code == 401, (path, r.status_code, r.text)
