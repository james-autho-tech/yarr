"""Duplicate-media detection — pure, no filesystem I/O here (the actual
directory walk lives in yarr.py, which hands this module a plain list
of files to reason about, mirroring core/'s general adapter/pure split).

Detection signal: exact file size. For real-world video files above a
sane size floor (default 50MB, well past trailers/samples/subtitles),
two files sharing an identical byte count is an extremely strong
duplicate signal on its own — a full-content hash would be more
rigorous but means reading every byte of a whole media library, which
is far too slow to run regularly. Report-only by design: this never
deletes anything, only groups candidates for a human to review.
"""

import posixpath
from dataclasses import dataclass


@dataclass(frozen=True)
class MediaFile:
    path: str
    size: int


def find_duplicate_groups(files, min_size_bytes: int = 50_000_000) -> list:
    """Returns a list of groups (each a list of MediaFile, len >= 2)
    sharing an identical size at or above min_size_bytes. Order of
    groups and of files within a group follows first-seen order in
    `files`, for stable, deterministic output."""
    by_size = {}
    for f in files:
        if f.size < min_size_bytes:
            continue
        by_size.setdefault(f.size, []).append(f)
    return [group for group in by_size.values() if len(group) > 1]


def _size(f) -> int:
    return f["size"] if isinstance(f, dict) else f.size


def wasted_bytes(groups) -> int:
    """All but one copy per group. Same-film groups (see
    find_same_title_groups) mix sizes, so the largest copy counts as
    the one kept: a lower bound, never an overstatement."""
    return sum(sum(_size(f) for f in group) - max(_size(f) for f in group) for group in groups)


def find_same_title_groups(title_paths, files, size_groups=(), min_size_bytes: int = 50_000_000) -> list:
    """Different encodes of the same film: same size never catches
    them (a 20GB encode and a 51GB remux), but Jellyfin already knows
    they're one title (shared IMDb/TMDB id).

    title_paths: one list of file paths per film, as Jellyfin sees them
    (its own mount prefix, so matched on basename like files_to_delete).
    files: the scan's MediaFiles, as yArr sees them. A film whose files
    are already one same-size group is skipped, so nothing is listed
    twice."""
    by_basename = {}
    for f in files:
        if f.size >= min_size_bytes:
            by_basename.setdefault(posixpath.basename(f.path), []).append(f)
    covered = [{f.path for f in g} for g in size_groups]
    groups = []
    for paths in title_paths:
        group, seen = [], set()
        for p in paths:
            for f in by_basename.get(posixpath.basename(p), []):
                if f.path not in seen:
                    seen.add(f.path)
                    group.append(f)
        if len(group) > 1 and not any(seen <= c for c in covered):
            groups.append(group)
    return groups


def files_to_delete(group, tracked_basenames) -> list:
    """Given a duplicate group (list of {"path", "size"} dicts, as
    persisted in state) and the set of file BASENAMES Radarr/Sonarr
    actually track, returns the ones to delete — everything in the
    group except the single tracked copy. Deliberately returns an
    empty list (leave the group for manual review) unless EXACTLY one
    file in the group is tracked: guessing when zero or more than one
    match would risk deleting the wrong copy, or the only copy.

    Matches on basename, not the full path: Radarr/Sonarr and yArr
    routinely see the same physical file through different mount
    prefixes (e.g. Radarr's own Docker container mounts it at
    /data/media/..., while yArr sees it via Home Assistant's /media
    share) — comparing full paths would never match in that (normal,
    not edge-case) setup, silently leaving every group "ambiguous"
    forever. The filename itself is identical either way."""
    tracked_in_group = [f for f in group if posixpath.basename(f["path"]) in tracked_basenames]
    if len(tracked_in_group) != 1:
        return []
    tracked_path = tracked_in_group[0]["path"]
    return [f for f in group if f["path"] != tracked_path]
