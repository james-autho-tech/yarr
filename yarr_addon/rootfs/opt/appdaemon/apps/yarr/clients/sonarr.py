"""Thin network wrapper around Sonarr's REST API v3 — adapter-side,
not unit tested (see clients/tmdb.py's docstring for why). Mirrors
clients/radarr.py's shape, keyed on tvdbId instead of tmdbId since
that's what Sonarr's own Series resource uses natively."""

import json
import posixpath
import urllib.error
import urllib.request


class SonarrError(Exception):
    pass


def _poster_url(images):
    """Mirrors clients/radarr.py's _poster_url — Sonarr's own `images`
    array on a series already carries a publicly-reachable TMDB-hosted
    poster URL, used as-is for the Library tab's poster grid."""
    for img in images or []:
        if img.get("coverType") == "poster" and img.get("remoteUrl"):
            return img["remoteUrl"]
    return None


class SonarrClient:
    def __init__(self, url, api_key):
        self.url = (url or "").rstrip("/")
        self.api_key = api_key

    def _headers(self):
        return {"X-Api-Key": self.api_key, "Content-Type": "application/json"}

    def _request(self, method, path, body=None, timeout=15):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"{self.url}/api/v3{path}", method=method, data=data, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            # Sonarr's error responses carry the real reason (e.g. a
            # bad rootFolderPath, a missing languageProfileId) as a
            # JSON body — surfacing only the status code here made every
            # failure look identical and undebuggable from the log alone.
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001 — best-effort, never let this mask the real error
                pass
            raise SonarrError(f"{method} {path} failed: HTTP {exc.code} {detail}".rstrip()) from exc

    def get_library_tvdb_ids(self) -> set:
        _, body = self._request("GET", "/series")
        return {s["tvdbId"] for s in (body or []) if s.get("tvdbId")}

    def get_library_series(self) -> list:
        """Full-object library listing for the web UI's Library tab —
        mirrors radarr.get_library_movies(). Kept separate from
        get_library_tvdb_ids() so that existing (load-bearing) call
        path is never touched."""
        _, series_list = self._request("GET", "/series")
        return [{
            "id": s["id"], "tvdb_id": s.get("tvdbId"), "title": s.get("title", ""),
            "year": s.get("year"), "monitored": bool(s.get("monitored", False)),
            "poster_url": _poster_url(s.get("images")),
            "genres": s.get("genres", []), "overview": s.get("overview", ""),
            "size": (s.get("statistics") or {}).get("sizeOnDisk", 0),
            "added": s.get("added"),
            "quality_profile_id": s.get("qualityProfileId"),
            "seasons": [{
                "season_number": se.get("seasonNumber"),
                "monitored": bool(se.get("monitored", False)),
                "episode_file_count": (se.get("statistics") or {}).get("episodeFileCount", 0),
                "episode_count": (se.get("statistics") or {}).get("episodeCount", 0),
            } for se in (s.get("seasons") or []) if se.get("seasonNumber") is not None],
        } for s in (series_list or []) if s.get("tvdbId")]

    def get_excluded_tvdb_ids(self) -> set:
        """Sonarr's own import-list exclusion list — what "Delete + Add
        exclusion" writes. yArr treats it as a hard veto on auto-adds
        (see core/discovery.filter_candidates). Newer Sonarr versions
        deprecate the unpaged endpoint in favour of /paged, so falls
        back to that if the unpaged one is gone."""
        try:
            _, body = self._request("GET", "/importlistexclusion")
        except SonarrError:
            _, body = self._request("GET", "/importlistexclusion/paged?pageSize=100000")
        records = (body or {}).get("records") if isinstance(body, dict) else body
        return {r["tvdbId"] for r in (records or []) if r.get("tvdbId")}

    def get_queue(self) -> list:
        """Sonarr's own Activity/Queue listing — mirrors
        radarr.get_queue(); used to find stuck/dead downloads (see
        core/queue.py)."""
        _, body = self._request("GET", "/queue?pageSize=250")
        records = (body or {}).get("records") if isinstance(body, dict) else body
        return [{
            "id": r["id"], "title": r.get("title") or "",
            "added": r.get("added"),
            "status": r.get("status"),
            "tracked_download_status": r.get("trackedDownloadStatus"),
            "error_message": r.get("errorMessage") or
                             "; ".join(m.get("title", "") for m in r.get("statusMessages", [])),
            # Present-but-null means Sonarr never resolved which episode
            # this release even is — see core/queue.find_stuck_downloads.
            # Movies have no equivalent concept, so Radarr's get_queue()
            # deliberately doesn't carry this key at all.
            "episode_id": r.get("episodeId"),
        } for r in (records or [])]

    def remove_queue_item(self, queue_id: int, blocklist: bool = True) -> None:
        """Removes a queue entry, cancels it in the download client, and
        (with blocklist=True) tells Sonarr never to grab that release
        again and to search for a replacement immediately — the same
        single call as manually pressing Remove+Blocklist in the
        Activity/Queue UI."""
        self._request(
            "DELETE",
            f"/queue/{queue_id}?removeFromClient=true&blocklist={'true' if blocklist else 'false'}"
            "&skipRedownload=false")

    def get_calendar(self, start: str, end: str) -> list:
        """Sonarr's own Calendar data — one entry per episode airing in
        [start, end]. includeSeries=true embeds the series title so this
        doesn't need a second lookup per episode."""
        _, episodes = self._request(
            "GET", f"/calendar?start={start}&end={end}&unmonitored=false&includeSeries=true")
        return [{
            "date": e.get("airDateUtc"),
            "series_title": (e.get("series") or {}).get("title", ""),
            "episode_title": e.get("title", ""),
            "season_number": e.get("seasonNumber", 0),
            "episode_number": e.get("episodeNumber", 0),
            "has_file": bool(e.get("hasFile", False)),
        } for e in (episodes or []) if e.get("airDateUtc")]

    # -- Profile / library management (the Profiles tab and the Library
    # tab's detail panel). Profiles are always edited read-modify-write
    # on the full object Sonarr returns (see core/arr_profiles.py), so
    # fields yArr doesn't model — custom format scores, language — ride
    # along untouched instead of being reset by a partial PUT.

    def get_quality_profiles(self) -> list:
        _, body = self._request("GET", "/qualityprofile")
        return body or []

    def get_quality_profile(self, profile_id: int) -> dict:
        _, body = self._request("GET", f"/qualityprofile/{profile_id}")
        return body

    def create_quality_profile(self, profile: dict) -> dict:
        _, body = self._request("POST", "/qualityprofile", profile)
        return body

    def update_quality_profile(self, profile: dict) -> dict:
        _, body = self._request("PUT", f"/qualityprofile/{profile['id']}", profile)
        return body

    def delete_quality_profile(self, profile_id: int) -> None:
        """Sonarr itself refuses (HTTP 400) to delete a profile any
        movie still uses — that error is surfaced as-is rather than
        pre-checked here."""
        self._request("DELETE", f"/qualityprofile/{profile_id}")

    def get_custom_formats(self) -> list:
        _, body = self._request("GET", "/customformat")
        return body or []

    def create_custom_format(self, custom_format: dict) -> dict:
        _, body = self._request("POST", "/customformat", custom_format)
        return body

    def get_remote_path_mappings(self) -> list:
        _, body = self._request("GET", "/remotepathmapping")
        return [{"host": m.get("host"), "remote_path": m.get("remotePath"), "local_path": m.get("localPath")}
                for m in body or []]

    def get_root_folders(self) -> list:
        _, body = self._request("GET", "/rootfolder")
        return [{"path": r.get("path"), "free_space": r.get("freeSpace")}
                for r in (body or []) if r.get("path")]

    def resolve_quality_profile_id(self, name: str) -> int:
        _, body = self._request("GET", "/qualityprofile")
        for p in body or []:
            if p.get("name") == name:
                return p["id"]
        raise SonarrError(f"No Sonarr quality profile named {name!r}")

    def ensure_tag(self, label: str) -> int:
        _, body = self._request("GET", "/tag")
        for t in body or []:
            if t.get("label") == label:
                return t["id"]
        _, created = self._request("POST", "/tag", {"label": label})
        return created["id"]

    def add_series(self, candidate, *, root_folder, quality_profile_id,
                   tag_ids=None, language_profile_id=None, season_folder=True) -> int:
        body = {
            "tvdbId": candidate.tvdb_id,
            "title": candidate.title,
            "qualityProfileId": quality_profile_id,
            "rootFolderPath": root_folder,
            "seasonFolder": season_folder,
            "monitored": True,
            "tags": tag_ids or [],
            "addOptions": {"monitor": "all", "searchForMissingEpisodes": True},
        }
        # Sonarr v3 requires languageProfileId; v4 dropped the concept
        # entirely — only send it if apps.yaml sets one, so v4 users
        # don't get a rejected request over a field their version
        # doesn't recognise.
        if language_profile_id is not None:
            body["languageProfileId"] = language_profile_id
        _, created = self._request("POST", "/series", body)
        return created["id"]

    def set_series_quality_profile(self, series_ids: list, profile_id: int) -> None:
        self._request("PUT", "/series/editor", {"seriesIds": series_ids, "qualityProfileId": profile_id})

    def set_series_monitored(self, series_ids: list, monitored: bool) -> None:
        self._request("PUT", "/series/editor", {"seriesIds": series_ids, "monitored": monitored})

    def set_season_monitored(self, series_id: int, season_number: int, monitored: bool) -> None:
        """Sonarr has no per-season endpoint — season monitoring lives
        inside the series object, so this is a read-modify-write of the
        whole series (same reason as the quality profile edits)."""
        _, series = self._request("GET", f"/series/{series_id}")
        for season in series.get("seasons") or []:
            if season.get("seasonNumber") == season_number:
                season["monitored"] = monitored
                break
        else:
            raise SonarrError(f"Series {series_id} has no season {season_number}")
        self._request("PUT", f"/series/{series_id}", series)

    def search_series(self, series_id: int) -> None:
        self._request("POST", "/command", {"name": "SeriesSearch", "seriesId": series_id})

    def search_season(self, series_id: int, season_number: int) -> None:
        self._request("POST", "/command",
                      {"name": "SeasonSearch", "seriesId": series_id, "seasonNumber": season_number})

    def get_episode_files_with_media_info(self, series_ids: list) -> list:
        """-> [{id, series_id, season_number, file_name, dynamic_range}]
        for every episode file of the given series. /episodefile needs a
        seriesId (see get_all_episode_file_paths), hence one call each."""
        out = []
        for series_id in series_ids:
            _, files = self._request("GET", f"/episodefile?seriesId={series_id}")
            for f in files or []:
                out.append({
                    "id": f.get("id"), "series_id": series_id,
                    "season_number": f.get("seasonNumber"),
                    "file_name": posixpath.basename(f.get("relativePath") or f.get("path") or ""),
                    "dynamic_range": (f.get("mediaInfo") or {}).get("videoDynamicRangeType"),
                })
        return out

    def delete_episode_file_and_search(self, series_id: int, episode_file_id: int) -> None:
        """Deletes one episode file, then searches for just the episode(s)
        it held — a multi-episode file covers several."""
        _, episodes = self._request("GET", f"/episode?seriesId={series_id}")
        episode_ids = [e["id"] for e in episodes or [] if e.get("episodeFileId") == episode_file_id]
        self._request("DELETE", f"/episodefile/{episode_file_id}")
        if episode_ids:
            self._request("POST", "/command", {"name": "EpisodeSearch", "episodeIds": episode_ids})

    def search_missing(self) -> None:
        self._request("POST", "/command", {"name": "MissingEpisodeSearch"})

    def delete_series(self, series_id: int, delete_files: bool = True, add_exclusion: bool = True) -> None:
        """add_exclusion: see radarr.delete_movie."""
        self._request("DELETE", f"/series/{series_id}?deleteFiles={'true' if delete_files else 'false'}"
                                f"&addImportListExclusion={'true' if add_exclusion else 'false'}")

    def rescan_library(self) -> None:
        """Full-library refresh/rescan (no seriesId) — used after
        deleting a duplicate file directly off disk (bypassing Sonarr's
        own delete flow) so Sonarr notices the file is gone right away
        instead of waiting for its own periodic disk scan."""
        self._request("POST", "/command", {"name": "RefreshSeries"})

    def get_all_episode_file_paths(self) -> set:
        """Every episode file path Sonarr currently tracks — used to
        tell a duplicate scan's tracked copy apart from a stray
        leftover (bulk duplicate delete). Unlike Radarr's /movie
        (which embeds each movie's file inline), Sonarr's /episodefile
        rejects an unscoped GET ("seriesId or episodeFileIds must be
        provided" — confirmed via a real 400 on a live install), so
        this fetches the series list first and queries per series."""
        _, series_list = self._request("GET", "/series")
        paths = set()
        for s in series_list or []:
            series_id = s.get("id")
            if series_id is None:
                continue
            _, files = self._request("GET", f"/episodefile?seriesId={series_id}")
            paths.update(f["path"] for f in (files or []) if f.get("path"))
        return paths

    def find_series_id_by_file_path(self, path: str):
        """Looks up which series owns a given episode file path — used
        to rename the surviving copy after a duplicate delete, since
        Sonarr's RenameSeries command needs a seriesId, not a path.
        Episode files are their own resource in Sonarr (unlike Radarr,
        where movieFile is embedded on the movie itself), and
        /episodefile needs a seriesId to query at all — see
        get_all_episode_file_paths's docstring — so this checks each
        series' files in turn and stops at the first match. Matches on
        basename, not the full path: Sonarr sees this file through its
        own container's mount, yArr through Home Assistant's /media
        share — the prefixes routinely differ even for the identical
        physical file."""
        target = posixpath.basename(path)
        _, series_list = self._request("GET", "/series")
        for s in series_list or []:
            series_id = s.get("id")
            if series_id is None:
                continue
            _, files = self._request("GET", f"/episodefile?seriesId={series_id}")
            for f in files or []:
                if posixpath.basename(f.get("path", "")) == target:
                    return series_id
        return None

    def rename_series_files(self, series_id: int) -> None:
        self._request("POST", "/command", {"name": "RenameSeries", "seriesIds": [series_id]})
