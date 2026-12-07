"""Thin network wrapper around Prowlarr's API, read-only: the indexers it
manages, whether each is healthy, and its search/grab counts, for the
Indexers section of the Profiles tab. Adapter-side, not unit tested (see
clients/tmdb.py's docstring for why)."""

import json
import urllib.error
import urllib.request


class ProwlarrError(Exception):
    pass


class ProwlarrClient:
    def __init__(self, url, api_key):
        self.url = (url or "").rstrip("/")
        self.api_key = api_key

    def _get(self, path, timeout=30):
        req = urllib.request.Request(f"{self.url}/api/v1{path}", headers={"X-Api-Key": self.api_key})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError) as exc:
            raise ProwlarrError(f"GET {path} failed: {exc}") from exc

    def get_indexers(self) -> list:
        """-> [{id, name, protocol, enabled, healthy, disabled_till,
        queries, grabs, failed_queries, failed_grabs, avg_response_ms}]"""
        indexers = self._get("/indexer") or []
        status = {s.get("indexerId"): s for s in (self._get("/indexerstatus") or [])}
        try:
            stats = {s.get("indexerId"): s for s in (self._get("/indexerstats").get("indexers") or [])}
        except (ProwlarrError, AttributeError):
            stats = {}
        out = []
        for i in indexers:
            st = status.get(i.get("id")) or {}
            sx = stats.get(i.get("id")) or {}
            out.append({
                "id": i.get("id"),
                "name": i.get("name") or "",
                "protocol": i.get("protocol") or "",
                "enabled": bool(i.get("enable")),
                "healthy": not st.get("disabledTill"),
                "disabled_till": st.get("disabledTill"),
                "queries": sx.get("numberOfQueries", 0),
                "grabs": sx.get("numberOfGrabs", 0),
                "failed_queries": sx.get("numberOfFailedQueries", 0),
                "failed_grabs": sx.get("numberOfFailedGrabs", 0),
                "avg_response_ms": sx.get("averageResponseTime", 0),
            })
        return out
