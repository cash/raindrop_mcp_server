from __future__ import annotations

import os
import sys
import types
from unittest.mock import Mock

import pytest
import requests

# Allow this unit-test module to import app.py even when the MCP SDK has not
# been installed in the current test runner. The stub preserves ordinary
# callability of functions decorated with @mcp.tool().
try:
    from mcp.server.fastmcp import FastMCP as _InstalledFastMCP  # noqa: F401
except ModuleNotFoundError:
    class _StubFastMCP:
        def __init__(self, *args, **kwargs):
            self.settings = types.SimpleNamespace()

        def tool(self, *args, **kwargs):
            def decorator(fn):
                return fn
            return decorator

        def run(self, *args, **kwargs):
            raise AssertionError("MCP server startup is not part of unit tests")

    mcp_module = types.ModuleType("mcp")
    server_module = types.ModuleType("mcp.server")
    fastmcp_module = types.ModuleType("mcp.server.fastmcp")
    fastmcp_module.FastMCP = _StubFastMCP
    sys.modules.setdefault("mcp", mcp_module)
    sys.modules.setdefault("mcp.server", server_module)
    sys.modules.setdefault("mcp.server.fastmcp", fastmcp_module)

# app.py validates this setting at import time.
os.environ.setdefault("RAINDROP_ACCESS_TOKEN", "unit-test-token")
os.environ.setdefault("COLLECTION_CACHE_TTL_SECONDS", "86400")

import app  # noqa: E402  (environment must be configured before import)


@pytest.fixture(autouse=True)
def isolate_global_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests independent from the module-level collection cache."""
    test_cache = app.CollectionCache(ttl_seconds=3600)
    monkeypatch.setattr(app, "cache", test_cache)


def test_normalize_path_strips_extra_spaces_and_slashes() -> None:
    assert app._normalize_path(" / Work // Research / Python / ") == "Work/Research/Python"


def test_collection_cache_builds_full_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    collections = [
        {"_id": 1, "title": "Work"},
        {"_id": 2, "title": "Research", "parent": {"$id": 1}},
        {"_id": 3, "title": "Python", "parent": {"$id": 2}},
    ]
    monkeypatch.setattr(app, "_fetch_all_collections_from_api", lambda: collections)

    cache = app.CollectionCache(ttl_seconds=3600)
    cache.refresh()

    assert cache.resolve_id("Work/Research/Python") == 3
    assert cache.resolve_id(" / Work / Research / Python / ") == 3
    assert cache.resolve_path(3) == "Work/Research/Python"
    assert [record.path for record in cache.all_records()] == [
        "Work",
        "Work/Research",
        "Work/Research/Python",
    ]


def test_collection_cache_rejects_duplicate_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    collections = [
        {"_id": 1, "title": "Work"},
        {"_id": 2, "title": "Work"},
    ]
    monkeypatch.setattr(app, "_fetch_all_collections_from_api", lambda: collections)

    cache = app.CollectionCache(ttl_seconds=3600)
    with pytest.raises(app.RaindropError) as exc_info:
        cache.refresh()

    assert exc_info.value.code == "duplicate_collection_path"


def test_collection_cache_detects_parent_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    collections = [
        {"_id": 1, "title": "One", "parent": {"$id": 2}},
        {"_id": 2, "title": "Two", "parent": {"$id": 1}},
    ]
    monkeypatch.setattr(app, "_fetch_all_collections_from_api", lambda: collections)

    cache = app.CollectionCache(ttl_seconds=3600)
    with pytest.raises(app.RaindropError) as exc_info:
        cache.refresh()

    assert exc_info.value.code == "collection_cycle"


def test_collection_cache_rejects_missing_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    collections = [
        {"_id": 2, "title": "Child", "parent": {"$id": 999}},
    ]
    monkeypatch.setattr(app, "_fetch_all_collections_from_api", lambda: collections)

    cache = app.CollectionCache(ttl_seconds=3600)
    with pytest.raises(app.RaindropError) as exc_info:
        cache.refresh()

    assert exc_info.value.code == "collection_not_found"


def test_collection_cache_invalidate_marks_cache_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        app,
        "_fetch_all_collections_from_api",
        lambda: [{"_id": 1, "title": "Work"}],
    )
    cache = app.CollectionCache(ttl_seconds=3600)
    cache.refresh()

    assert cache.is_stale() is False
    cache.invalidate()
    assert cache.is_stale() is True


def test_fetch_all_collections_combines_root_and_children(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_request(method: str, path: str, **kwargs):
        assert method == "GET"
        if path == "/collections":
            return {"items": [{"_id": 1, "title": "Root"}]}
        if path == "/collections/childrens":
            return {"items": [{"_id": 2, "title": "Child", "parent": {"$id": 1}}]}
        raise AssertionError(f"Unexpected path: {path}")

    monkeypatch.setattr(app.client, "request", fake_request)

    assert app._fetch_all_collections_from_api() == [
        {"_id": 1, "title": "Root"},
        {"_id": 2, "title": "Child", "parent": {"$id": 1}},
    ]


def test_fetch_all_pages_paginates_and_preserves_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []

    def fake_request(method: str, path: str, *, params=None, json=None):
        assert method == "GET"
        assert path == "/raindrops/123"
        calls.append(dict(params))
        if params["page"] == 0:
            return {"items": [{"_id": i} for i in range(50)]}
        if params["page"] == 1:
            return {"items": [{"_id": 50}]}
        raise AssertionError("Unexpected extra page")

    monkeypatch.setattr(app.client, "request", fake_request)

    result = app._fetch_all_pages(123, search="python", nested=False)

    assert len(result) == 51
    assert [call["page"] for call in calls] == [0, 1]
    assert calls[0]["perpage"] == 50
    assert calls[0]["search"] == "python"
    assert calls[0]["nested"] == "false"


def test_fetch_all_pages_stops_on_empty_first_page(monkeypatch: pytest.MonkeyPatch) -> None:
    request = Mock(return_value={"items": []})
    monkeypatch.setattr(app.client, "request", request)

    assert app._fetch_all_pages(7) == []
    request.assert_called_once()


def test_resolve_bookmark_id_prefers_explicit_id(monkeypatch: pytest.MonkeyPatch) -> None:
    search = Mock(side_effect=AssertionError("URL lookup should not occur"))
    monkeypatch.setattr(app, "_fetch_all_pages", search)

    assert app._resolve_bookmark_id(bookmark_id=42, url="https://example.com") == 42


def test_resolve_bookmark_id_requires_id_or_url() -> None:
    with pytest.raises(app.RaindropError) as exc_info:
        app._resolve_bookmark_id()

    assert exc_info.value.code == "validation_error"


def test_resolve_bookmark_id_by_exact_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        app,
        "_fetch_all_pages",
        lambda *args, **kwargs: [
            {"_id": 10, "link": "https://other.example"},
            {"_id": 11, "link": "https://example.com"},
        ],
    )

    assert app._resolve_bookmark_id(url="https://example.com") == 11


def test_resolve_bookmark_id_rejects_duplicate_exact_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        app,
        "_fetch_all_pages",
        lambda *args, **kwargs: [
            {"_id": 10, "link": "https://example.com"},
            {"_id": 11, "link": "https://example.com"},
        ],
    )

    with pytest.raises(app.RaindropError) as exc_info:
        app._resolve_bookmark_id(url="https://example.com")

    assert exc_info.value.code == "bookmark_ambiguous"
    assert exc_info.value.details["bookmark_ids"] == [10, 11]


def test_resolve_bookmark_id_reports_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "_fetch_all_pages", lambda *args, **kwargs: [])

    with pytest.raises(app.RaindropError) as exc_info:
        app._resolve_bookmark_id(url="https://missing.example")

    assert exc_info.value.code == "bookmark_not_found"


def test_simplify_bookmark_maps_expected_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app.cache, "resolve_path", lambda collection_id: "Work/Research")

    simplified = app._simplify_bookmark(
        {
            "_id": 55,
            "title": "Example",
            "link": "https://example.com",
            "collection": {"$id": 9},
            "tags": ["python", "mcp"],
            "important": True,
            "lastUpdate": "2026-07-16T12:00:00Z",
        }
    )

    assert simplified["id"] == 55
    assert simplified["url"] == "https://example.com"
    assert simplified["collection"] == "Work/Research"
    assert simplified["collection_id"] == 9
    assert simplified["tags"] == ["python", "mcp"]
    assert simplified["favorite"] is True
    assert simplified["updated"] == "2026-07-16T12:00:00Z"


def test_safe_call_returns_structured_error() -> None:
    def fail():
        raise app.RaindropError(
            "collection_not_found",
            "Missing collection",
            {"path": "Work/Test"},
        )

    assert app._safe_call(fail) == {
        "success": False,
        "error": {
            "code": "collection_not_found",
            "message": "Missing collection",
            "details": {"path": "Work/Test"},
        },
    }


def test_ok_sets_success_true() -> None:
    assert app._ok(item={"id": 1}) == {"item": {"id": 1}, "success": True}
    assert app._ok(success=False)["success"] is True


def test_raindrop_client_sets_authentication_headers() -> None:
    client = app.RaindropClient("secret-token")

    assert client.session.headers["Authorization"] == "Bearer secret-token"
    assert client.session.headers["Accept"] == "application/json"


def test_raindrop_client_converts_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = app.RaindropClient("token")
    monkeypatch.setattr(
        client.session,
        "request",
        Mock(side_effect=requests.ConnectionError("offline")),
    )

    with pytest.raises(app.RaindropError) as exc_info:
        client.request("GET", "/collections")

    assert exc_info.value.code == "network_error"


def test_raindrop_client_converts_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = app.RaindropClient("token")
    response = Mock()
    response.ok = False
    response.status_code = 429
    response.text = '{"errorMessage":"Rate limit exceeded"}'
    response.json.return_value = {"errorMessage": "Rate limit exceeded"}
    monkeypatch.setattr(client.session, "request", Mock(return_value=response))

    with pytest.raises(app.RaindropError) as exc_info:
        client.request("GET", "/collections")

    assert exc_info.value.code == "raindrop_api_error"
    assert exc_info.value.message == "Rate limit exceeded"
    assert exc_info.value.details["status_code"] == 429


def test_raindrop_client_handles_empty_success_response(monkeypatch: pytest.MonkeyPatch) -> None:
    client = app.RaindropClient("token")
    response = Mock(ok=True, text="   ")
    monkeypatch.setattr(client.session, "request", Mock(return_value=response))

    assert client.request("DELETE", "/raindrop/1") == {"result": True}


def test_raindrop_client_rejects_invalid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    client = app.RaindropClient("token")
    response = Mock(ok=True, text="not-json")
    response.json.side_effect = ValueError("bad JSON")
    monkeypatch.setattr(client.session, "request", Mock(return_value=response))

    with pytest.raises(app.RaindropError) as exc_info:
        client.request("GET", "/collections")

    assert exc_info.value.code == "invalid_json"


def test_collection_record_from_api_validates_shape() -> None:
    with pytest.raises(app.RaindropError) as exc_info:
        app._collection_record_from_api(["not", "a", "dict"])

    assert exc_info.value.code == "invalid_response"


def test_collection_record_from_api_maps_fields() -> None:
    record = app._collection_record_from_api(
        {
            "item": {
                "_id": 3,
                "title": "Research",
                "parent": {"$id": 1},
                "count": 12,
                "public": False,
                "access": {"level": 4, "draggable": True},
            }
        }
    )

    assert record.id == 3
    assert record.title == "Research"
    assert record.parent_id == 1
    assert record.count == 12
    assert record.access_level == 4
    assert record.draggable is True
