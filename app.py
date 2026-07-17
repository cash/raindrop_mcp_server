from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, asdict
from typing import Any, Optional

import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

load_dotenv()

RAINDROP_API_BASE = os.getenv("RAINDROP_API_BASE", "https://api.raindrop.io/rest/v1")
ACCESS_TOKEN = os.getenv("RAINDROP_ACCESS_TOKEN", "").strip()
CACHE_TTL_SECONDS = int(os.getenv("COLLECTION_CACHE_TTL_SECONDS", str(24 * 60 * 60)))
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

if not ACCESS_TOKEN:
    raise RuntimeError("RAINDROP_ACCESS_TOKEN is required")

mcp = FastMCP("Raindrop MCP")


@dataclass
class CollectionRecord:
    id: int
    path: str
    title: str
    parent_id: Optional[int]
    count: int = 0
    public: Optional[bool] = None
    view: Optional[str] = None
    sort: Optional[int] = None
    expanded: Optional[bool] = None
    created: Optional[str] = None
    last_update: Optional[str] = None
    access_level: Optional[int] = None
    draggable: Optional[bool] = None
    color: Optional[str] = None


class RaindropError(Exception):
    def __init__(self, code: str, message: str, details: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class CollectionCache:
    def __init__(self, ttl_seconds: int) -> None:
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._loaded_at = 0.0
        self._collections_by_id: dict[int, dict[str, Any]] = {}
        self._path_to_id: dict[str, int] = {}
        self._id_to_path: dict[int, str] = {}

    def is_stale(self) -> bool:
        return (time.time() - self._loaded_at) >= self.ttl_seconds or not self._collections_by_id

    def ensure(self) -> None:
        if self.is_stale():
            with self._lock:
                if self.is_stale():
                    self.refresh()

    def refresh(self) -> None:
        collections = _fetch_all_collections_from_api()
        by_id = {c["_id"]: c for c in collections}

        path_to_id: dict[str, int] = {}
        id_to_path: dict[int, str] = {}

        def build_path(collection_id: int, stack: set[int]) -> str:
            if collection_id in id_to_path:
                return id_to_path[collection_id]
            if collection_id in stack:
                raise RaindropError(
                    "collection_cycle",
                    f"Cycle detected while resolving collection path for id {collection_id}.",
                )

            stack.add(collection_id)
            node = by_id.get(collection_id)
            if not node:
                raise RaindropError(
                    "collection_not_found",
                    f"Collection id {collection_id} was not found while building cache.",
                )

            title = node.get("title", "")
            parent = node.get("parent", {}) or {}
            parent_id = parent.get("$id")
            if parent_id is None:
                path = title
            else:
                parent_path = build_path(int(parent_id), stack)
                path = f"{parent_path}/{title}"

            stack.remove(collection_id)
            id_to_path[collection_id] = path
            if path in path_to_id and path_to_id[path] != collection_id:
                raise RaindropError(
                    "duplicate_collection_path",
                    f"Duplicate collection path detected: {path}",
                    {"existing_id": path_to_id[path], "duplicate_id": collection_id},
                )
            path_to_id[path] = collection_id
            return path

        for cid in by_id:
            build_path(cid, set())

        self._collections_by_id = by_id
        self._path_to_id = path_to_id
        self._id_to_path = id_to_path
        self._loaded_at = time.time()

    def snapshot(self) -> dict[str, Any]:
        self.ensure()
        return {
            "loaded_at": self._loaded_at,
            "ttl_seconds": self.ttl_seconds,
            "count": len(self._collections_by_id),
        }

    def all_records(self) -> list[CollectionRecord]:
        self.ensure()
        records: list[CollectionRecord] = []
        for cid, raw in self._collections_by_id.items():
            parent = raw.get("parent") or {}
            access = raw.get("access") or {}
            records.append(
                CollectionRecord(
                    id=cid,
                    path=self._id_to_path[cid],
                    title=raw.get("title", ""),
                    parent_id=parent.get("$id"),
                    count=raw.get("count", 0),
                    public=raw.get("public"),
                    view=raw.get("view"),
                    sort=raw.get("sort"),
                    expanded=raw.get("expanded"),
                    created=raw.get("created"),
                    last_update=raw.get("lastUpdate"),
                    access_level=access.get("level"),
                    draggable=access.get("draggable"),
                    color=raw.get("color"),
                )
            )
        return sorted(records, key=lambda r: r.path.lower())

    def resolve_id(self, path: str) -> int:
        self.ensure()
        normalized = _normalize_path(path)
        if normalized not in self._path_to_id:
            raise RaindropError(
                "collection_not_found",
                f"Collection '{path}' was not found.",
                {"available_collections": sorted(self._path_to_id.keys())},
            )
        return self._path_to_id[normalized]

    def resolve_path(self, collection_id: int) -> str:
        self.ensure()
        if collection_id not in self._id_to_path:
            raise RaindropError(
                "collection_not_found",
                f"Collection id {collection_id} was not found.",
            )
        return self._id_to_path[collection_id]

    def invalidate(self) -> None:
        with self._lock:
            self._loaded_at = 0.0


cache = CollectionCache(CACHE_TTL_SECONDS)


class RaindropClient:
    def __init__(self, token: str) -> None:
        self.token = token
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )

    def request(self, method: str, path: str, *, params: Optional[dict[str, Any]] = None, json: Optional[dict[str, Any]] = None) -> Any:
        url = f"{RAINDROP_API_BASE}{path}"
        try:
            resp = self.session.request(method, url, params=params, json=json, timeout=30)
        except requests.RequestException as exc:
            raise RaindropError("network_error", f"Raindrop API request failed: {exc}") from exc

        if not resp.ok:
            message = _extract_error_message(resp)
            raise RaindropError(
                "raindrop_api_error",
                message,
                {"status_code": resp.status_code, "response_text": resp.text[:1000]},
            )

        if not resp.text.strip():
            return {"result": True}

        try:
            return resp.json()
        except ValueError as exc:
            raise RaindropError("invalid_json", "Raindrop API returned invalid JSON.") from exc


client = RaindropClient(ACCESS_TOKEN)


def _extract_error_message(resp: requests.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            return data.get("errorMessage") or data.get("message") or data.get("error") or f"HTTP {resp.status_code}"
    except Exception:
        pass
    return f"HTTP {resp.status_code}: {resp.text[:300]}"


def _normalize_path(path: str) -> str:
    return "/".join(part.strip() for part in path.strip().split("/") if part.strip())


def _simplify_collection(record: CollectionRecord) -> dict[str, Any]:
    return {k: v for k, v in asdict(record).items() if v is not None}


def _simplify_bookmark(raw: dict[str, Any]) -> dict[str, Any]:
    collection_obj = raw.get("collection") or {}
    collection_id = collection_obj.get("$id")
    collection_path = None
    if isinstance(collection_id, int):
        try:
            collection_path = cache.resolve_path(collection_id)
        except RaindropError:
            collection_path = None
    return {
        "id": raw.get("_id"),
        "title": raw.get("title"),
        "url": raw.get("link"),
        "collection": collection_path,
        "collection_id": collection_id,
        "tags": raw.get("tags", []) or [],
        "note": raw.get("note"),
        "excerpt": raw.get("excerpt"),
        "favorite": raw.get("important"),
        "type": raw.get("type"),
        "created": raw.get("created"),
        "updated": raw.get("lastUpdate"),
        "domain": raw.get("domain"),
    }


def _simplify_tag(raw: dict[str, Any]) -> dict[str, Any]:
    return {"name": raw.get("_id"), "count": raw.get("count", 0)}


def _structured_error(code: str, message: str, details: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"success": False, "error": {"code": code, "message": message}}
    if details:
        payload["error"]["details"] = details
    return payload


def _ok(**payload: Any) -> dict[str, Any]:
    payload["success"] = True
    return payload


def _safe_call(fn):
    try:
        return fn()
    except RaindropError as exc:
        return _structured_error(exc.code, exc.message, exc.details)


def _fetch_all_collections_from_api() -> list[dict[str, Any]]:
    root = client.request("GET", "/collections")
    children = client.request("GET", "/collections/childrens")

    items: list[dict[str, Any]] = []
    if isinstance(root, dict):
        items.extend(root.get("items", []) or [])
    elif isinstance(root, list):
        items.extend(root)

    if isinstance(children, dict):
        items.extend(children.get("items", []) or [])
    elif isinstance(children, list):
        items.extend(children)

    dedup: dict[int, dict[str, Any]] = {}
    for item in items:
        if isinstance(item, dict) and "_id" in item:
            dedup[int(item["_id"])] = item
    return list(dedup.values())


def _fetch_all_pages(collection_id: int, *, search: Optional[str] = None, nested: bool = True) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 0
    while True:
        params: dict[str, Any] = {"page": page, "perpage": 50, "nested": str(nested).lower()}
        if search:
            params["search"] = search
            params["sort"] = "score"
        data = client.request("GET", f"/raindrops/{collection_id}", params=params)
        page_items = []
        if isinstance(data, dict):
            page_items = data.get("items", []) or []
        elif isinstance(data, list):
            page_items = data
        if not page_items:
            break
        items.extend(page_items)
        if len(page_items) < 50:
            break
        page += 1
    return items


def _get_bookmark_by_id(bookmark_id: int) -> dict[str, Any]:
    data = client.request("GET", f"/raindrop/{bookmark_id}")
    if isinstance(data, dict) and data.get("item"):
        return data["item"]
    if isinstance(data, dict):
        return data
    raise RaindropError("bookmark_not_found", f"Bookmark id {bookmark_id} was not found.")


def _resolve_bookmark_id(bookmark_id: Optional[int] = None, url: Optional[str] = None) -> int:
    if bookmark_id is not None:
        return int(bookmark_id)
    if not url:
        raise RaindropError("validation_error", "Provide either bookmark_id or url.")

    matches = _fetch_all_pages(0, search=url, nested=True)
    exact = [item for item in matches if item.get("link") == url]
    if not exact:
        raise RaindropError("bookmark_not_found", f"No bookmark exists for '{url}'.")
    if len(exact) > 1:
        raise RaindropError(
            "bookmark_ambiguous",
            f"Multiple bookmarks share the URL '{url}'.",
            {"bookmark_ids": [item.get("_id") for item in exact]},
        )
    return int(exact[0]["_id"])


def _resolve_collection_id(path: Optional[str]) -> Optional[int]:
    if path is None:
        return None
    return cache.resolve_id(path)


def _ensure_collection_refresh_after_write() -> None:
    cache.invalidate()
    cache.ensure()


@mcp.tool()
def list_collections() -> dict[str, Any]:
    """Return all Raindrop collections using full paths."""
    def run() -> dict[str, Any]:
        collections = [_simplify_collection(c) for c in cache.all_records()]
        return _ok(items=collections, count=len(collections), cache=cache.snapshot())

    return _safe_call(run)


@mcp.tool()
def refresh_collections_cache() -> dict[str, Any]:
    """Force a refresh of the cached collection tree."""
    def run() -> dict[str, Any]:
        cache.invalidate()
        cache.ensure()
        return _ok(cache=cache.snapshot())

    return _safe_call(run)


@mcp.tool()
def create_collection(path: str, public: bool = False, view: str = "list", sort: Optional[int] = None, expanded: Optional[bool] = None) -> dict[str, Any]:
    """Create a collection at a full path, where the parent path must already exist."""
    def run() -> dict[str, Any]:
        normalized = _normalize_path(path)
        if not normalized:
            raise RaindropError("validation_error", "Collection path cannot be empty.")
        parts = normalized.split("/")
        title = parts[-1]
        parent_path = "/".join(parts[:-1]) if len(parts) > 1 else None
        body: dict[str, Any] = {"title": title, "public": public, "view": view}
        if sort is not None:
            body["sort"] = sort
        if expanded is not None:
            body["expanded"] = expanded
        if parent_path:
            body["parent"] = {"$id": cache.resolve_id(parent_path)}
        data = client.request("POST", "/collection", json=body)
        _ensure_collection_refresh_after_write()
        record = _collection_record_from_api(data)
        record.path = cache.resolve_path(record.id)
        return _ok(item=_simplify_collection(record))

    return _safe_call(run)


@mcp.tool()
def update_collection(path: str, new_path: Optional[str] = None, public: Optional[bool] = None, view: Optional[str] = None, sort: Optional[int] = None, expanded: Optional[bool] = None) -> dict[str, Any]:
    """Update a collection identified by full path. You can rename it or move it by supplying new_path."""
    def run() -> dict[str, Any]:
        collection_id = cache.resolve_id(path)
        body: dict[str, Any] = {}
        if new_path is not None:
            normalized_new = _normalize_path(new_path)
            if not normalized_new:
                raise RaindropError("validation_error", "new_path cannot be empty.")
            parts = normalized_new.split("/")
            new_title = parts[-1]
            new_parent_path = "/".join(parts[:-1]) if len(parts) > 1 else None
            body["title"] = new_title
            if new_parent_path:
                body["parent"] = {"$id": cache.resolve_id(new_parent_path)}
        if public is not None:
            body["public"] = public
        if view is not None:
            body["view"] = view
        if sort is not None:
            body["sort"] = sort
        if expanded is not None:
            body["expanded"] = expanded
        if not body:
            raise RaindropError("validation_error", "No fields supplied to update_collection.")
        data = client.request("PUT", f"/collection/{collection_id}", json=body)
        _ensure_collection_refresh_after_write()
        record = _collection_record_from_api(data)
        record.path = cache.resolve_path(record.id)
        return _ok(item=_simplify_collection(record))

    return _safe_call(run)


@mcp.tool()
def delete_collection(path: str) -> dict[str, Any]:
    """Delete a collection by full path. Raindrop moves its bookmarks to Trash."""
    def run() -> dict[str, Any]:
        collection_id = cache.resolve_id(path)
        data = client.request("DELETE", f"/collection/{collection_id}")
        _ensure_collection_refresh_after_write()
        return _ok(result=data)

    return _safe_call(run)


@mcp.tool()
def list_bookmarks(collection: str, include_subcollections: bool = True) -> dict[str, Any]:
    """Return all bookmarks in a collection as simplified metadata."""
    def run() -> dict[str, Any]:
        collection_id = cache.resolve_id(collection)
        items = _fetch_all_pages(collection_id, nested=include_subcollections)
        return _ok(items=[_simplify_bookmark(item) for item in items], count=len(items), collection=collection)

    return _safe_call(run)


@mcp.tool()
def search_bookmarks(query: str, collection: Optional[str] = None, include_subcollections: bool = True) -> dict[str, Any]:
    """Search bookmarks by Raindrop metadata fields."""
    def run() -> dict[str, Any]:
        collection_id = cache.resolve_id(collection) if collection else 0
        items = _fetch_all_pages(collection_id, search=query, nested=include_subcollections)
        return _ok(items=[_simplify_bookmark(item) for item in items], count=len(items), query=query, collection=collection)

    return _safe_call(run)


@mcp.tool()
def get_bookmark(bookmark_id: Optional[int] = None, url: Optional[str] = None) -> dict[str, Any]:
    """Return one bookmark by Raindrop ID or exact URL."""
    def run() -> dict[str, Any]:
        rid = _resolve_bookmark_id(bookmark_id=bookmark_id, url=url)
        item = _get_bookmark_by_id(rid)
        return _ok(item=_simplify_bookmark(item))

    return _safe_call(run)


@mcp.tool()
def create_bookmark(url: str, collection: str, title: Optional[str] = None, tags: Optional[list[str]] = None, note: Optional[str] = None, favorite: bool = False) -> dict[str, Any]:
    """Create a new bookmark in a collection."""
    def run() -> dict[str, Any]:
        collection_id = cache.resolve_id(collection)
        body: dict[str, Any] = {
            "link": url,
            "collection": {"$id": collection_id},
            "important": favorite,
        }
        if title is not None:
            body["title"] = title
        if tags is not None:
            body["tags"] = tags
        if note is not None:
            body["note"] = note
        data = client.request("POST", "/raindrop", json=body)
        item = data.get("item") if isinstance(data, dict) else data
        return _ok(item=_simplify_bookmark(item))

    return _safe_call(run)


@mcp.tool()
def update_bookmark(bookmark_id: Optional[int] = None, url: Optional[str] = None, title: Optional[str] = None, new_url: Optional[str] = None, tags: Optional[list[str]] = None, note: Optional[str] = None, favorite: Optional[bool] = None) -> dict[str, Any]:
    """Update bookmark metadata. For moving bookmarks, use move_bookmark."""
    def run() -> dict[str, Any]:
        rid = _resolve_bookmark_id(bookmark_id=bookmark_id, url=url)
        body: dict[str, Any] = {}
        if title is not None:
            body["title"] = title
        if new_url is not None:
            body["link"] = new_url
        if tags is not None:
            body["tags"] = tags
        if note is not None:
            body["note"] = note
        if favorite is not None:
            body["important"] = favorite
        if not body:
            raise RaindropError("validation_error", "No fields supplied to update_bookmark.")
        data = client.request("PUT", f"/raindrop/{rid}", json=body)
        item = data.get("item") if isinstance(data, dict) else data
        return _ok(item=_simplify_bookmark(item))

    return _safe_call(run)


@mcp.tool()
def move_bookmark(bookmark_id: Optional[int] = None, url: Optional[str] = None, destination_collection: str = "") -> dict[str, Any]:
    """Move a bookmark to another collection by full path."""
    def run() -> dict[str, Any]:
        if not destination_collection.strip():
            raise RaindropError("validation_error", "destination_collection is required.")
        rid = _resolve_bookmark_id(bookmark_id=bookmark_id, url=url)
        dest_id = cache.resolve_id(destination_collection)
        data = client.request("PUT", f"/raindrop/{rid}", json={"collection": {"$id": dest_id}})
        item = data.get("item") if isinstance(data, dict) else data
        return _ok(item=_simplify_bookmark(item))

    return _safe_call(run)


@mcp.tool()
def delete_bookmark(bookmark_id: Optional[int] = None, url: Optional[str] = None) -> dict[str, Any]:
    """Delete a bookmark by Raindrop ID or exact URL."""
    def run() -> dict[str, Any]:
        rid = _resolve_bookmark_id(bookmark_id=bookmark_id, url=url)
        data = client.request("DELETE", f"/raindrop/{rid}")
        return _ok(result=data)

    return _safe_call(run)


@mcp.tool()
def list_tags(collection: Optional[str] = None) -> dict[str, Any]:
    """Return tag vocabulary, optionally scoped to one collection path."""
    def run() -> dict[str, Any]:
        collection_id = cache.resolve_id(collection) if collection else None
        path = f"/tags/{collection_id}" if collection_id is not None else "/tags"
        data = client.request("GET", path)
        items = data.get("items", []) if isinstance(data, dict) else data
        return _ok(items=[_simplify_tag(item) for item in items], count=len(items), collection=collection)

    return _safe_call(run)


@mcp.tool()
def rename_tag(old_name: str, new_name: str, collection: Optional[str] = None) -> dict[str, Any]:
    """Rename a tag globally or within one collection."""
    def run() -> dict[str, Any]:
        collection_id = cache.resolve_id(collection) if collection else None
        path = f"/tags/{collection_id}" if collection_id is not None else "/tags"
        data = client.request("PUT", path, json={"tags": [old_name], "replace": new_name})
        return _ok(result=data)

    return _safe_call(run)


@mcp.tool()
def delete_tag(name: str, collection: Optional[str] = None) -> dict[str, Any]:
    """Delete a tag globally or within one collection."""
    def run() -> dict[str, Any]:
        collection_id = cache.resolve_id(collection) if collection else None
        path = f"/tags/{collection_id}" if collection_id is not None else "/tags"
        data = client.request("DELETE", path, json={"tags": [name]})
        return _ok(result=data)

    return _safe_call(run)


@mcp.tool()
def merge_tags(tags: list[str], new_name: str, collection: Optional[str] = None) -> dict[str, Any]:
    """Merge multiple tags into one tag name."""
    def run() -> dict[str, Any]:
        if len(tags) < 2:
            raise RaindropError("validation_error", "merge_tags requires at least two tags.")
        collection_id = cache.resolve_id(collection) if collection else None
        path = f"/tags/{collection_id}" if collection_id is not None else "/tags"
        data = client.request("PUT", path, json={"tags": tags, "replace": new_name})
        return _ok(result=data)

    return _safe_call(run)


@mcp.tool()
def add_tags(bookmark_id: Optional[int] = None, url: Optional[str] = None, tags: Optional[list[str]] = None) -> dict[str, Any]:
    """Add tags to a bookmark without removing existing tags."""
    def run() -> dict[str, Any]:
        if not tags:
            raise RaindropError("validation_error", "tags must be provided.")
        rid = _resolve_bookmark_id(bookmark_id=bookmark_id, url=url)
        current = _get_bookmark_by_id(rid)
        existing = list(dict.fromkeys((current.get("tags") or []) + tags))
        data = client.request("PUT", f"/raindrop/{rid}", json={"tags": existing})
        item = data.get("item") if isinstance(data, dict) else data
        return _ok(item=_simplify_bookmark(item))

    return _safe_call(run)


@mcp.tool()
def remove_tags(bookmark_id: Optional[int] = None, url: Optional[str] = None, tags: Optional[list[str]] = None) -> dict[str, Any]:
    """Remove tags from a bookmark."""
    def run() -> dict[str, Any]:
        if not tags:
            raise RaindropError("validation_error", "tags must be provided.")
        rid = _resolve_bookmark_id(bookmark_id=bookmark_id, url=url)
        current = _get_bookmark_by_id(rid)
        remaining = [t for t in (current.get("tags") or []) if t not in set(tags)]
        data = client.request("PUT", f"/raindrop/{rid}", json={"tags": remaining})
        item = data.get("item") if isinstance(data, dict) else data
        return _ok(item=_simplify_bookmark(item))

    return _safe_call(run)


@mcp.tool()
def collection_stats(collection: Optional[str] = None) -> dict[str, Any]:
    """Return Raindrop filter counts for a collection or for all collections."""
    def run() -> dict[str, Any]:
        collection_id = cache.resolve_id(collection) if collection else 0
        data = client.request("GET", f"/filters/{collection_id}")
        return _ok(result=data)

    return _safe_call(run)


def _collection_record_from_api(payload: dict[str, Any]) -> CollectionRecord:
    item = payload.get("item") if isinstance(payload, dict) else payload
    if not isinstance(item, dict):
        raise RaindropError("invalid_response", "Unexpected Raindrop collection response.")
    parent = item.get("parent") or {}
    access = item.get("access") or {}
    return CollectionRecord(
        id=int(item["_id"]),
        path="",  # filled by cache.refresh after write
        title=item.get("title", ""),
        parent_id=parent.get("$id"),
        count=item.get("count", 0),
        public=item.get("public"),
        view=item.get("view"),
        sort=item.get("sort"),
        expanded=item.get("expanded"),
        created=item.get("created"),
        last_update=item.get("lastUpdate"),
        access_level=access.get("level"),
        draggable=access.get("draggable"),
        color=item.get("color"),
    )


def main() -> None:
    cache.ensure()
    try:
        mcp.settings.host = HOST
        mcp.settings.port = PORT
        mcp.settings.log_level = LOG_LEVEL
    except Exception:
        pass
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
