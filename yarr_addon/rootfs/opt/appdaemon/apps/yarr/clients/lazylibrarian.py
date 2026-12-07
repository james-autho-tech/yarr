"""Thin network wrapper around LazyLibrarian's API, for the Audiobooks
tab: list audiobooks, look a title up, and mark one Wanted (which makes
LazyLibrarian search the indexers and send it to SABnzbd). Adapter-side,
not unit tested (see clients/tmdb.py's docstring for why)."""

import json
import urllib.error
import urllib.parse
import urllib.request


class LazyLibrarianError(Exception):
    pass


# LazyLibrarian's AudioStatus values, mapped to what the tab shows.
STATUS_LABELS = {
    "Wanted": "wanted",
    "Snatched": "downloading",
    "Seeding": "downloading",
    "Open": "have",
    "Have": "have",
    "Processed": "have",
    "Failed": "failed",
}


class LazyLibrarianClient:
    def __init__(self, url, api_key):
        self.url = (url or "").rstrip("/")
        self.api_key = api_key

    def _api(self, cmd, timeout=30, background=False, **params):
        """background: a search LazyLibrarian may keep the connection open
        for until it finishes; it carries on server-side either way, so a
        timeout there is not an error."""
        query = urllib.parse.urlencode({"apikey": self.api_key, "cmd": cmd, **params})
        try:
            with urllib.request.urlopen(f"{self.url}/api?{query}", timeout=timeout) as resp:
                raw = resp.read()
        except TimeoutError as exc:
            if background:
                return None
            raise LazyLibrarianError(f"{cmd} failed: {exc}") from exc
        except urllib.error.URLError as exc:
            if background and isinstance(exc.reason, TimeoutError):
                return None
            raise LazyLibrarianError(f"{cmd} failed: {exc}") from exc
        try:
            body = json.loads(raw)
        except ValueError:
            return raw.decode("utf-8", "replace")
        if isinstance(body, dict) and body.get("Success") is False:
            message = (body.get("Error") or {}).get("Message") or "unknown error"
            raise LazyLibrarianError(f"{cmd} failed: {message}")
        return body

    def get_audiobooks(self) -> list:
        """Every book whose audiobook isn't Skipped/Ignored:
        [{book_id, title, author, status, raw_status, added}]."""
        rows = self._api("getAllBooks", timeout=60) or []
        out = []
        for b in rows if isinstance(rows, list) else []:
            raw = b.get("AudioStatus") or ""
            if raw in ("", "Skipped", "Ignored"):
                continue
            out.append({
                "book_id": b.get("BookID"),
                "title": b.get("BookName") or "",
                "author": b.get("AuthorName") or "",
                "status": STATUS_LABELS.get(raw, raw.lower()),
                "raw_status": raw,
                "added": b.get("BookAdded") or "",
                "image": b.get("BookImg") or "",
            })
        return out

    def find_book(self, name) -> list:
        """Title lookup on LazyLibrarian's book sources (slow: can take a
        minute). -> [{book_id, title, author, year, image, source}]"""
        rows = self._api("findBook", timeout=180, name=name) or []
        out = []
        for r in rows if isinstance(rows, list) else []:
            if not r.get("bookid"):
                continue
            out.append({
                "book_id": str(r.get("bookid")),
                "title": r.get("bookname") or "",
                "author": r.get("authorname") or "",
                "year": r.get("bookpub") or r.get("bookdate") or "",
                "image": r.get("bookimg") or "",
                "source": r.get("source") or "",
            })
        return out

    def want_audiobook(self, book_id) -> None:
        """Adds the book if LazyLibrarian doesn't have it yet, marks its
        audiobook Wanted and starts a search for it in the background."""
        self._api("addBook", timeout=180, id=book_id, wait=1)
        self._api("queueBook", id=book_id, type="AudioBook")
        self._api("searchBook", timeout=10, background=True, id=book_id, type="AudioBook")

    def search_wanted(self) -> None:
        """Background search for every Wanted audiobook."""
        self._api("forceBookSearch", timeout=10, background=True, type="AudioBook")
