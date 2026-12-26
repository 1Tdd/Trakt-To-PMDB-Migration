"""In-memory PMDB for tests. It follows https://publicmetadb.com/api-docs and can fail on demand.

Use it in place of main.session. Time only passes when the code under test waits, see sleep().
"""
import copy
import itertools
import math

import requests

# Faults: what happens to one request.
LOST = "lost"              # The connection drops before PMDB applies the request.
UNANSWERED = "unanswered"  # PMDB applies the request, but the answer never arrives.


class Response:
    def __init__(self, status_code, data=None, headers=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._data = data

    def json(self):
        if self._data is None:
            raise ValueError("No JSON in this response")
        return copy.deepcopy(self._data)


class FakePmdb:
    def __init__(self, lists_per_hour=None):
        self.plays, self.lists, self.items, self.dropped, self.resume = [], [], {}, [], {}
        self.mappings = {}   # (media_type, Trakt ID) -> TMDB ID
        self.requests = []   # (method, path, body) of everything received
        self.waits = []      # seconds passed to sleep()
        self.now = 0
        self.lists_per_hour = lists_per_hour
        self._created_at = []
        self._ids = itertools.count(1)
        self.fault = lambda method, path, body: None  # Return LOST, UNANSWERED, a status, or None to answer normally.

    # -- the interface of requests.Session that main.py uses
    def get(self, url, **kwargs):
        return self._receive("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._receive("POST", url, kwargs)

    def put(self, url, **kwargs):
        return self._receive("PUT", url, kwargs)

    def delete(self, url, **kwargs):
        return self._receive("DELETE", url, kwargs)

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds

    # -- helpers for tests
    def sent(self, method, path=None):
        return [body for verb, where, body in self.requests if verb == method and path in (None, where)]

    def play_dates(self):
        return sorted((p["tmdb_id"], p.get("season"), p.get("episode"), p["watched_at"] or "unknown") for p in self.plays)

    def list_contents(self, name):
        """The items of every custom list with this name, in order."""
        return [[(i["media_type"], i["tmdb_id"]) for i in self.items[row["id"]]]
                for row in self.lists if row["type"] == "custom" and row["name"] == name]

    def add_list(self, name, items=(), kind="custom", public=True):
        row = {"id": f"lst_{next(self._ids)}", "name": name, "type": kind, "is_public": public}
        self.lists.append(row)
        self.items[row["id"]] = [{"media_type": media_type, "tmdb_id": tmdb_id} for media_type, tmdb_id in items]
        return row

    # -- the API
    def _receive(self, method, url, kwargs):
        path = url.split("/api/external", 1)[1]
        body = copy.deepcopy(kwargs.get("json"))
        self.requests.append((method, path, body))
        fault = self.fault(method, path, body)
        if fault == LOST:
            raise requests.ConnectionError("synthetic connection loss")
        if isinstance(fault, Response):
            return fault
        if isinstance(fault, int):
            return Response(fault, {"error": "synthetic"}, {"Retry-After": "7"} if fault == 429 else None)
        response = self._answer(method, path, body, kwargs.get("params") or {})
        if fault == UNANSWERED:
            raise requests.ReadTimeout("synthetic timeout")
        return response

    @staticmethod
    def _page(rows, params, default):
        size = min(500, int(params.get("perPage", default)))
        page = int(params.get("page", 1))
        return Response(200, {"items": rows[(page - 1) * size:page * size], "total": len(rows), "page": page,
                              "perPage": size, "totalPages": max(1, math.ceil(len(rows) / size))})

    def _answer(self, method, path, body, params):
        if path == "/watched" and method == "GET":
            return self._page(self.plays, params, 100)
        if path == "/watched" and method == "DELETE":
            # Every play that matches all given parameters, so of the whole show without season and episode.
            kept = [play for play in self.plays if any(play.get(name) != value for name, value in params.items())]
            deleted, self.plays = len(self.plays) - len(kept), kept
            return Response(200, {"success": True, "deleted": deleted})
        if path == "/watched":
            # "Each call creates a new play."
            self.plays.append({"id": f"play_{next(self._ids)}", "season": None, "episode": None, **body})
            return Response(200, {"success": True, "item": self.plays[-1]})
        if path == "/mappings/lookup":
            found = self.mappings.get((params["media_type"], params["id_value"]))
            return Response(200, {"results": [{"tmdb_id": found, "media_type": params["media_type"]}] if found else []})
        if path == "/lists" and method == "GET":
            return self._page(self.lists, params, 30)
        if path == "/lists":
            return self._create_list(body)
        if path.startswith("/lists/"):
            return self._list_items(method, path.split("/")[2], body, params)
        if path == "/dropped":
            if body["tmdb_id"] in self.dropped:
                return Response(200, {"already": True})
            self.dropped.append(body["tmdb_id"])
            return Response(200, {"success": True})
        if path == "/resume/batch":
            if len(body["items"]) > 50:
                return Response(400, {"error": "max 50"})
            for item in body["items"]:
                self.resume[item["media_type"], item["tmdb_id"], item.get("season"), item.get("episode")] = item["position_ms"]
            return Response(200, {"results": [{"action": "saved"} for _ in body["items"]],
                                  "summary": {"saved": len(body["items"]), "completed": 0, "ignored": 0, "errors": 0}})
        return Response(404, {"error": "unknown path"})

    def _create_list(self, body):
        if body["type"] == "watchlist":
            row = next((row for row in self.lists if row["type"] == "watchlist"), None)
            if row:
                return Response(200, {"success": True, "item": row, "already_existed": True})
        if self.lists_per_hour is not None:
            recent = [moment for moment in self._created_at if moment > self.now - 3600]
            if len(recent) >= self.lists_per_hour:
                wait = math.ceil(min(recent) + 3600 - self.now)
                return Response(429, {"error": "Rate limit exceeded"}, {"Retry-After": str(wait)})
        self._created_at.append(self.now)
        row = self.add_list(body["name"], kind=body["type"], public=body["is_public"])
        return Response(200, {"success": True, "item": row})

    def _list_items(self, method, list_id, body, params):
        items = self.items.get(list_id)
        if items is None:
            return Response(404, {"error": "no such list"})
        if method == "GET":
            return self._page(items, params, 30)
        if method == "PUT":
            # Sets the list to exactly these items: anything else in it is removed.
            if len(body["items"]) > 500:
                return Response(400, {"error": "max 500"})
            unique = {(item["media_type"], item["tmdb_id"]): item for item in reversed(body["items"])}
            self.items[list_id] = list(reversed(unique.values()))
            return Response(200, {"success": True, "total": len(unique)})
        item = {"media_type": body["media_type"], "tmdb_id": body["tmdb_id"]}
        if item not in items:
            items.append(item)
        self.dropped = [tmdb_id for tmdb_id in self.dropped if (item["media_type"], tmdb_id) != ("tv", item["tmdb_id"])]
        return Response(200, {"success": True, "item": item})
