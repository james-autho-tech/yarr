import os
import shutil
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import appdaemon.plugins.hass.hassapi as hass

from core.config import build_config, required_secrets_ok, ConfigError
from core import state as core_state
from core import discovery as core_discovery
from core import surprise as core_surprise
from core import webhook as core_webhook
from core import taste as core_taste
from core import dupes as core_dupes
from core import junk as core_junk
from core import library as core_library
from core import queue as core_queue
from core import calendar as core_calendar
from core import arr_profiles as core_arr_profiles
from core import dolby_vision as core_dv
from core import paths as core_paths

from clients.tmdb import TMDBClient, TMDBError
from clients.radarr import RadarrClient, RadarrError
from clients.sonarr import SonarrClient, SonarrError
from clients.jellyfin import JellyfinClient, JellyfinError
from clients.sabnzbd import SABnzbdClient, SABnzbdError
from clients.lazylibrarian import LazyLibrarianClient, LazyLibrarianError
from clients.prowlarr import ProwlarrClient, ProwlarrError

# config.yaml's version is the single source of truth (set by `run`
# via YARR_VERSION) instead of a separate hardcoded constant.
VERSION = os.environ.get("YARR_VERSION") or "dev"

CONFIG_DIR = "/config/apps/yarr"
STATE_PATH = os.path.join(CONFIG_DIR, "yarr_state.json")
SECRETS_PATH = os.path.join(CONFIG_DIR, "addon_secrets.json")


class Yarr(hass.Hass):

    # ------------------------------------------------------------------
    # INIT
    # ------------------------------------------------------------------

    def initialize(self):
        self.state_data = core_state.load(STATE_PATH)

        try:
            secrets = self._load_json(SECRETS_PATH) or {}
            self.cfg = build_config(self.args, secrets)
        except ConfigError as exc:
            self._log_event(f"apps.yaml is invalid: {exc}", level="error")
            self.cfg = build_config({}, {})

        self.missing_secrets = required_secrets_ok(self.cfg)
        if self.missing_secrets:
            self._log_event(f"Not fully configured — missing: {', '.join(self.missing_secrets)}. "
                             "Set these in the add-on's Configuration tab.", level="warn")

        self.tmdb = TMDBClient(self.cfg.tmdb_api_key)
        self.radarr = RadarrClient(self.cfg.radarr_url, self.cfg.radarr_api_key)
        self.jellyfin = JellyfinClient(self.cfg.jellyfin_url, self.cfg.jellyfin_api_key)
        self.sonarr = SonarrClient(self.cfg.sonarr_url, self.cfg.sonarr_api_key) if self.cfg.tv_enabled else None
        self.sabnzbd = (SABnzbdClient(self.cfg.sabnzbd_url, self.cfg.sabnzbd_api_key)
                         if self.cfg.sabnzbd_enabled else None)
        self.lazylibrarian = (LazyLibrarianClient(self.cfg.lazylibrarian_url, self.cfg.lazylibrarian_api_key)
                              if self.cfg.audiobooks_enabled else None)
        self.prowlarr = (ProwlarrClient(self.cfg.prowlarr_url, self.cfg.prowlarr_api_key)
                         if self.cfg.prowlarr_enabled else None)
        self._audiobook_results = []   # last Audiobooks-tab lookup, in memory only
        self._audiobook_query = None
        self._jellyfin_user_id = None
        self._ensure_boolean_states()
        self._ensure_value_states()
        self._listen_for_toggle_changes()
        self._listen_for_value_changes()

        # Plain custom HA events, not input_button entities — a real
        # install showed HA's Config REST API 404s on input_boolean/
        # input_button (modern HA moved simple helpers to a config-entry
        # flow that endpoint doesn't serve; only automation/scene/script
        # still support it), so the web UI drives all of this by firing
        # bare events via POST /api/events/<type> instead, which needs
        # no entity to exist at all.
        self.listen_event(self.on_surprise_now_pressed, "yarr_surprise_me_now")
        self.listen_event(self.on_accept_surprise, "yarr_accept_surprise")
        self.listen_event(self.on_deny_surprise, "yarr_deny_surprise")
        self.listen_event(self.on_delete_surprise_now, "yarr_delete_surprise_now")
        self.listen_event(self.on_unblock_movie, "yarr_unblock_movie")
        if self.cfg.tv_enabled:
            self.listen_event(self.on_surprise_tv_now_pressed, "yarr_surprise_tv_now")
            self.listen_event(self.on_accept_tv_surprise, "yarr_accept_tv_surprise")
            self.listen_event(self.on_deny_tv_surprise, "yarr_deny_tv_surprise")
            self.listen_event(self.on_delete_tv_surprise_now, "yarr_delete_tv_surprise_now")
            self.listen_event(self.on_unblock_show, "yarr_unblock_show")
        if self.cfg.media_scan_enabled:
            self.listen_event(self.on_scan_duplicates_now_pressed, "yarr_scan_duplicates_now")
            self.listen_event(self.on_delete_duplicate_file, "yarr_delete_duplicate_file")
            self.listen_event(self.on_bulk_delete_duplicates_pressed, "yarr_bulk_delete_duplicates")
            self.listen_event(self.on_delete_junk_entry, "yarr_delete_junk_entry")
            self.listen_event(self.on_bulk_delete_junk_pressed, "yarr_bulk_delete_junk")
            self.listen_event(self.on_delete_stranded, "yarr_delete_stranded")
            self.listen_event(self.on_bulk_delete_stranded, "yarr_bulk_delete_stranded")
            self.listen_event(self.on_check_space_pressed, "yarr_check_space_now")
        self.listen_event(self.on_jellyfin_webhook, "yarr_jellyfin_webhook")

        # Library tab: full-library browse/manage + request hub —
        # always registered (not gated on an opt-in feature toggle like
        # media_scan_enabled/sabnzbd_enabled above), since browsing and
        # searching are core functionality once shipped. Only
        # library-delete itself is gated (on cfg.allow_library_delete,
        # checked inside the handler, not here — see its docstring).
        self.listen_event(self.on_search_media, "yarr_search_media")
        self.listen_event(self.on_request_add_movie, "yarr_request_add_movie")
        self.listen_event(self.on_refresh_library_pressed, "yarr_refresh_library")
        self.listen_event(self.on_refresh_jellyfin_pressed, "yarr_refresh_jellyfin")
        self.listen_event(self.on_refresh_calendar_pressed, "yarr_refresh_calendar")
        self.listen_event(self.on_library_delete_movie, "yarr_library_delete_movie")
        if self.cfg.tv_enabled:
            self.listen_event(self.on_request_add_show, "yarr_request_add_show")
            self.listen_event(self.on_library_delete_show, "yarr_library_delete_show")

        # Profiles tab + Library detail panel: Radarr/Sonarr management.
        # Every handler re-validates the ids it's given against what
        # yArr itself last fetched (profiles, root folders, library
        # rows) before writing anything — same rule as request-add.
        self._paths_report = None  # on_check_paths
        self._stranded_unpacks = []  # see _walk_media_and_junk; rebuilt by every media scan
        self._arr_admin = {app: {"profiles": [], "root_folders": [], "dv": None, "dv_files": []}
                           for app in ("radarr", "sonarr")}
        for event, handler in (
                ("yarr_refresh_arr_admin", self.on_refresh_arr_admin),
                ("yarr_arr_profile_save", self.on_arr_profile_save),
                ("yarr_arr_profile_clone", self.on_arr_profile_clone),
                ("yarr_arr_profile_delete", self.on_arr_profile_delete),
                ("yarr_arr_set_default", self.on_arr_set_default),
                ("yarr_library_set_profile", self.on_library_set_profile),
                ("yarr_library_set_monitored", self.on_library_set_monitored),
                ("yarr_library_set_season_monitored", self.on_library_set_season_monitored),
                ("yarr_library_search", self.on_library_search),
                ("yarr_search_missing", self.on_search_missing),
                ("yarr_dv_block", self.on_dv_block),
                ("yarr_dv_replace", self.on_dv_replace),
                ("yarr_dv_replace_all", self.on_dv_replace_all),
                ("yarr_dv_cancel_queued", self.on_dv_cancel_queued),
                ("yarr_check_paths", self.on_check_paths),
                ("yarr_sabnzbd_set_complete_dir", self.on_sabnzbd_set_complete_dir)):
            self.listen_event(handler, event)
        if self.cfg.audiobooks_enabled:
            self.listen_event(self.on_audiobook_find, "yarr_audiobook_find")
            self.listen_event(self.on_audiobook_want, "yarr_audiobook_want")
            self.listen_event(self.on_audiobook_search_wanted, "yarr_audiobook_search_wanted")
        if self.cfg.sabnzbd_enabled:
            self.listen_event(self.on_sabnzbd_pause, "yarr_sabnzbd_pause")
            self.listen_event(self.on_sabnzbd_resume, "yarr_sabnzbd_resume")

        self.run_every(self.tick_discovery, "now", self.cfg.discovery_interval_hours * 3600)
        self.run_every(self.tick_surprise_check, "now", 3600)
        if self.cfg.tv_enabled:
            self.run_every(self.tick_tv_discovery, "now", self.cfg.tv_discovery_interval_hours * 3600)
            self.run_every(self.tick_tv_surprise_check, "now", 3600)
        self.run_every(self.tick_delete_guard, "now", 900)
        self.run_every(self.tick_reconcile_surprises, "now", 1800)
        self.run_every(self.tick_stuck_downloads, "now", 1800)
        if self.cfg.sabnzbd_enabled:
            self.run_every(self.tick_sabnzbd_status, "now", 60)
        if self.cfg.audiobooks_enabled:
            self.run_every(self.tick_audiobooks, "now", 600)
        if self.cfg.prowlarr_enabled:
            self.run_every(self.tick_prowlarr, "now", 900)
        if self.cfg.media_scan_enabled:
            self.run_every(self.tick_scan_duplicates, "now", self.cfg.media_scan_interval_hours * 3600)
            self.run_every(self.tick_check_space, "now", self.cfg.space_check_interval_hours * 3600)
        self.run_every(self.tick_refresh_library, "now", self.cfg.library_refresh_interval_hours * 3600)
        self.run_every(self.tick_refresh_calendar, "now", self.cfg.calendar_refresh_interval_hours * 3600)
        self.run_every(self.publish_status, "now", 60)

        self._log_event(f"yArr v{VERSION} started"
                         f"{' (TV enabled)' if self.cfg.tv_enabled else ''}"
                         f"{' (SABnzbd monitoring enabled)' if self.cfg.sabnzbd_enabled else ''}"
                         f"{' (media duplicate scan enabled)' if self.cfg.media_scan_enabled else ''}.")

    # ------------------------------------------------------------------
    # ENABLE GATE
    # ------------------------------------------------------------------

    def _enabled(self) -> bool:
        return self.get_state("input_boolean.yarr_enable") != "off"

    def _dry_run(self) -> bool:
        return self.get_state("input_boolean.yarr_dry_run") == "on"

    def _genre_auto_add_enabled(self) -> bool:
        return self.get_state("input_boolean.yarr_genre_auto_add_enabled") == "on"

    def _tv_genre_auto_add_enabled(self) -> bool:
        return self.get_state("input_boolean.yarr_tv_genre_auto_add_enabled") == "on"

    def _surprise_enabled(self) -> bool:
        return self.get_state("input_boolean.yarr_surprise_enabled") == "on"

    def _tv_surprise_enabled(self) -> bool:
        return self.get_state("input_boolean.yarr_tv_surprise_enabled") == "on"

    def _surprise_requires_approval(self) -> bool:
        return self.get_state("input_boolean.yarr_surprise_requires_approval") == "on"

    def _learn_genres_from_library(self) -> bool:
        return self.get_state("input_boolean.yarr_learn_genres_from_library") == "on"

    # entity_id -> (settings key, apps.yaml-derived default, friendly
    # name, icon). The settings key is None for the two keep-surprise
    # flags, which are single-shot per-pick signals (yarr.py itself
    # flips them back to "off" once consumed) rather than a durable
    # preference — losing one across a restart just means the next
    # pending pick isn't auto-kept, nowhere near as costly as an on/off
    # feature toggle silently reverting, so they're not persisted below.
    def _boolean_entity_defaults(self):
        return {
            "input_boolean.yarr_enable": (
                "yarr_enable", "on", "yArr Engine Master Switch", "mdi:movie-open-play"),
            "input_boolean.yarr_keep_surprise": (
                None, "off", "yArr: Keep the pending surprise film", "mdi:heart"),
            "input_boolean.yarr_keep_surprise_tv": (
                None, "off", "yArr: Keep the pending surprise show", "mdi:heart"),
            "input_boolean.yarr_dry_run": (
                "dry_run", "on" if self.cfg.dry_run else "off",
                "yArr: Dry run (log only, no real adds/deletes)", "mdi:test-tube"),
            "input_boolean.yarr_genre_auto_add_enabled": (
                "genre_auto_add_enabled", "on" if self.cfg.genre_auto_add_enabled else "off",
                "yArr: Genre auto-add (movies)", "mdi:movie-search-outline"),
            "input_boolean.yarr_tv_genre_auto_add_enabled": (
                "tv_genre_auto_add_enabled", "on" if self.cfg.tv_genre_auto_add_enabled else "off",
                "yArr: Genre auto-add (TV)", "mdi:movie-search-outline"),
            "input_boolean.yarr_surprise_enabled": (
                "surprise_enabled", "on" if self.cfg.surprise_enabled else "off",
                "yArr: Surprise me (movies)", "mdi:dice-5-outline"),
            "input_boolean.yarr_tv_surprise_enabled": (
                "tv_surprise_enabled", "on" if self.cfg.tv_surprise_enabled else "off",
                "yArr: Surprise me (TV)", "mdi:dice-5-outline"),
            "input_boolean.yarr_surprise_requires_approval": (
                "surprise_requires_approval", "on" if self.cfg.surprise_requires_approval else "off",
                "yArr: Surprises need Accept/Deny", "mdi:check-decagram-outline"),
            "input_boolean.yarr_learn_genres_from_library": (
                "learn_genres_from_library", "on" if self.cfg.learn_genres_from_library else "off",
                "yArr: Learn genres from library", "mdi:brain"),
            "input_boolean.yarr_stuck_download_cleanup_enabled": (
                "stuck_download_cleanup_enabled", "on" if self.cfg.stuck_download_cleanup_enabled else "off",
                "yArr: Auto-clean stuck downloads", "mdi:download-off-outline"),
        }

    def _ensure_boolean_states(self):
        """Creates the toggle states yArr uses if they don't already
        exist — these are AppDaemon-owned virtual states, not real
        input_boolean helpers (see the run script's comment on why),
        so the web UI sets them via HA's raw /api/states/<id> endpoint
        rather than an input_boolean service call.

        Unlike a real input_boolean helper, a raw state like this has
        no backing integration, so Home Assistant does NOT restore it
        across its own restart — only surviving an AppDaemon-only
        restart (HA itself staying up) is free. A plain HA core
        restart (an update, a reboot — nothing AppDaemon-specific)
        used to wipe every one of these, so this method would recreate
        them from apps.yaml's compiled-in defaults, silently
        re-enabling anything (surprise_enabled, genre_auto_add_enabled,
        ...) a user had explicitly turned off since. Seeding from
        self.state_data.settings first — the disk-backed file every
        other piece of yArr's state already survives restarts through —
        fixes that: apps.yaml's default is only used the FIRST time an
        entity is ever created (key absent from settings), exactly
        like before upgrading also never touched an existing value."""
        backfilled = False
        for entity_id, (key, apps_yaml_default, name, icon) in self._boolean_entity_defaults().items():
            if not self.entity_exists(entity_id):
                persisted = self.state_data.settings.get(key) if key else None
                seed_state = persisted if persisted is not None else apps_yaml_default
                self.set_state(entity_id, state=seed_state,
                                attributes={"friendly_name": name, "icon": icon})
            elif key and key not in self.state_data.settings:
                # The entity survived (HA stayed up) but its value was never
                # saved: it was set before persistence existed, or only ever
                # changed while the listener wasn't running. Save it now, or
                # the next HA restart reseeds it from apps.yaml and silently
                # turns a switched-off feature back on.
                current = self.get_state(entity_id)
                if current in ("on", "off"):
                    self.state_data = core_state.set_setting(self.state_data, key, current)
                    backfilled = True
        if backfilled:
            self._save_state()

    def _on_persisted_toggle_changed(self, entity, attribute, old, new, kwargs):
        key = kwargs["key"]
        if new not in ("on", "off") or new == old:
            return
        self.state_data = core_state.set_setting(self.state_data, key, new)
        self._save_state()

    def _listen_for_toggle_changes(self):
        """Keeps self.state_data.settings (disk-backed) in sync with
        every boolean entity flip — from the web UI, the HA frontend,
        or an automation — so _ensure_boolean_states() above always has
        the latest value to reseed from after HA loses the raw state on
        its own restart. See that method's docstring for why this is
        needed at all."""
        for entity_id, (key, _default, _name, _icon) in self._boolean_entity_defaults().items():
            if key:
                self.listen_state(self._on_persisted_toggle_changed, entity_id, key=key)

    def _list_setting(self, entity_id, default):
        val = self.get_state(entity_id, attribute="value")
        return list(val) if val is not None else list(default)

    def _nullable_list_setting(self, entity_id):
        val = self.get_state(entity_id, attribute="value")
        return list(val) if val is not None else None

    def _number_setting(self, entity_id, default):
        val = self.get_state(entity_id)
        try:
            return float(val)
        except (TypeError, ValueError):
            return default

    def _genres(self):
        return self._list_setting("input_text.yarr_genres", self.cfg.genres)

    def _tv_genres(self):
        return self._list_setting("input_text.yarr_tv_genres", self.cfg.tv_genres)

    def _extra_junk_scan_paths(self):
        """Settings-tab folders scanned for leftover-unpack junk and
        stranded unpacks only — never for duplicates, since a download
        folder legitimately holds a second copy mid-import. For SABnzbd's
        completed folder once it lives outside the library."""
        return self._list_setting("input_text.yarr_extra_junk_scan_paths", [])

    def _excluded_genres(self):
        return self._list_setting("input_text.yarr_excluded_genres", self.cfg.excluded_genres)

    def _surprise_genres(self):
        return self._nullable_list_setting("input_text.yarr_surprise_genres")

    def _tv_surprise_genres(self):
        return self._nullable_list_setting("input_text.yarr_tv_surprise_genres")

    def _min_rating(self):
        return self._number_setting("input_number.yarr_min_rating", self.cfg.min_rating)

    def _max_suggestions_per_run(self):
        return int(self._number_setting(
            "input_number.yarr_max_suggestions_per_run", self.cfg.max_suggestions_per_run))

    def _tv_min_rating(self):
        return self._number_setting("input_number.yarr_tv_min_rating", self.cfg.tv_min_rating)

    def _tv_max_suggestions_per_run(self):
        return int(self._number_setting(
            "input_number.yarr_tv_max_suggestions_per_run", self.cfg.tv_max_suggestions_per_run))

    def _stuck_download_cleanup_enabled(self) -> bool:
        return self.get_state("input_boolean.yarr_stuck_download_cleanup_enabled") == "on"

    def _stuck_download_max_hours(self):
        return self._number_setting(
            "input_number.yarr_stuck_download_max_hours", self.cfg.stuck_download_max_hours)

    def _ensure_value_states(self):
        """Same idea as _ensure_boolean_states() above, generalized from
        on/off to lists and numbers: genres/tv_genres/excluded_genres/
        surprise_genres/tv_surprise_genres and min_rating/
        max_suggestions_per_run (+ tv_ equivalents) are now live-editable
        in the web UI's Settings tab instead of apps.yaml-only. Seeded
        from apps.yaml's CURRENT value (self.cfg.X, never a live-read
        helper — reading back an entity this method itself is about to
        create would see nothing yet and seed an empty/wrong default)
        the first time each entity is created; apps.yaml is never
        consulted again for these after that.

        List values live in attributes["value"], not the bare state
        string — HA's raw state field has a practical ~255-char limit,
        which a JSON-encoded genre list could plausibly hit, while
        attributes have no such ceiling (same reason every other
        non-trivial value in this app — surprises, blocked titles,
        library rows — already lives in a sensor's attributes rather
        than its bare state). Numbers stay in the bare state string
        (always short, no attributes needed).

        Same restart hazard as _ensure_boolean_states() above (a raw HA
        state has no backing integration to restore it across an HA
        core restart), so these are seeded from self.state_data.settings
        first too, falling back to apps.yaml only on a true first-ever
        run — see that method's docstring. surprise_genres/
        tv_surprise_genres genuinely use None (not just an unseeded key)
        to mean "inherit the main genre list", so presence in the dict
        is checked explicitly rather than via a plain truthy/`.get`
        default."""
        list_defaults = {
            "genres": ("input_text.yarr_genres", self.cfg.genres),
            "tv_genres": ("input_text.yarr_tv_genres", self.cfg.tv_genres),
            "excluded_genres": ("input_text.yarr_excluded_genres", self.cfg.excluded_genres),
            "surprise_genres": ("input_text.yarr_surprise_genres", self.cfg.surprise_genres),
            "tv_surprise_genres": ("input_text.yarr_tv_surprise_genres", self.cfg.tv_surprise_genres),
            "extra_junk_scan_paths": ("input_text.yarr_extra_junk_scan_paths", []),
        }
        backfilled = False
        for key, (entity_id, apps_yaml_default) in list_defaults.items():
            if not self.entity_exists(entity_id):
                settings = self.state_data.settings
                seed = settings[key] if key in settings else apps_yaml_default
                self.set_state(entity_id, state="set", attributes={"value": seed})
            elif key not in self.state_data.settings:
                # Never saved (see _ensure_boolean_states): save it now.
                current = self.get_state(entity_id, attribute="value")
                if current is not None or key in ("surprise_genres", "tv_surprise_genres"):
                    self.state_data = core_state.set_setting(self.state_data, key, current)
                    backfilled = True

        number_defaults = {
            "min_rating": ("input_number.yarr_min_rating", self.cfg.min_rating),
            "max_suggestions_per_run": (
                "input_number.yarr_max_suggestions_per_run", self.cfg.max_suggestions_per_run),
            "tv_min_rating": ("input_number.yarr_tv_min_rating", self.cfg.tv_min_rating),
            "tv_max_suggestions_per_run": (
                "input_number.yarr_tv_max_suggestions_per_run", self.cfg.tv_max_suggestions_per_run),
            "stuck_download_max_hours": (
                "input_number.yarr_stuck_download_max_hours", self.cfg.stuck_download_max_hours),
        }
        for key, (entity_id, apps_yaml_default) in number_defaults.items():
            if not self.entity_exists(entity_id):
                persisted = self.state_data.settings.get(key)
                seed = persisted if persisted is not None else apps_yaml_default
                self.set_state(entity_id, state=str(seed))
            elif self.state_data.settings.get(key) is None:
                try:
                    current = float(self.get_state(entity_id))
                except (TypeError, ValueError):
                    continue
                self.state_data = core_state.set_setting(self.state_data, key, current)
                backfilled = True
        if backfilled:
            self._save_state()

    def _listen_for_value_changes(self):
        """Same idea as _listen_for_toggle_changes() above, for the
        genre-list/number Settings-tab entities _ensure_value_states()
        seeds — keeps self.state_data.settings current so a lost entity
        is reseeded from the last real value, not apps.yaml's default,
        after an HA core restart."""
        for key, (entity_id, _default) in {
            "genres": ("input_text.yarr_genres", None),
            "tv_genres": ("input_text.yarr_tv_genres", None),
            "excluded_genres": ("input_text.yarr_excluded_genres", None),
            "surprise_genres": ("input_text.yarr_surprise_genres", None),
            "tv_surprise_genres": ("input_text.yarr_tv_surprise_genres", None),
            "extra_junk_scan_paths": ("input_text.yarr_extra_junk_scan_paths", None),
        }.items():
            self.listen_state(self._on_persisted_list_changed, entity_id,
                               attribute="value", key=key)
        for key, entity_id in {
            "min_rating": "input_number.yarr_min_rating",
            "max_suggestions_per_run": "input_number.yarr_max_suggestions_per_run",
            "tv_min_rating": "input_number.yarr_tv_min_rating",
            "tv_max_suggestions_per_run": "input_number.yarr_tv_max_suggestions_per_run",
            "stuck_download_max_hours": "input_number.yarr_stuck_download_max_hours",
        }.items():
            self.listen_state(self._on_persisted_number_changed, entity_id, key=key)

    def _on_persisted_list_changed(self, entity, attribute, old, new, kwargs):
        if new == old:
            return
        self.state_data = core_state.set_setting(self.state_data, kwargs["key"], new)
        self._save_state()

    def _on_persisted_number_changed(self, entity, attribute, old, new, kwargs):
        if new == old:
            return
        try:
            value = float(new)
        except (TypeError, ValueError):
            return
        self.state_data = core_state.set_setting(self.state_data, kwargs["key"], value)
        self._save_state()

    # ------------------------------------------------------------------
    # LOCAL STATE
    # ------------------------------------------------------------------

    @staticmethod
    def _load_json(path):
        import json
        try:
            with open(path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _save_state(self):
        core_state.save(self.state_data, STATE_PATH)

    def _log_event(self, message, level="info"):
        """Appends to the persisted rolling event log (surfaced in the
        web UI's Log section) in addition to AppDaemon's own log —
        persisted so a restart doesn't wipe today's activity, and
        capped by core_state.add_log_event() so the state file can't
        grow unbounded."""
        self.state_data = core_state.add_log_event(
            self.state_data, message, datetime.now(timezone.utc), level=level)
        self._save_state()
        if level == "error":
            self.error(message)
        else:
            self.log(message)

    def _jellyfin_user(self):
        if self._jellyfin_user_id is None:
            self._jellyfin_user_id = self.jellyfin.resolve_user_id(self.cfg.jellyfin_username)
        return self._jellyfin_user_id

    def _effective_genres(self):
        if self._learn_genres_from_library() and self.state_data.learned_genres:
            return self.state_data.learned_genres
        return self._genres()

    def _effective_tv_genres(self):
        if self._learn_genres_from_library() and self.state_data.learned_tv_genres:
            return self.state_data.learned_tv_genres
        return self._tv_genres()

    # ------------------------------------------------------------------
    # WATCHED-CACHE / TASTE RESYNC — shared cadence for movies + TV
    # ------------------------------------------------------------------

    def _resync_watched_and_taste_if_stale(self, now):
        synced_at = self.state_data.watched_cache_synced_at
        stale = (synced_at is None or
                 now >= datetime.fromisoformat(synced_at) +
                 timedelta(hours=self.cfg.watched_resync_hours))
        if not stale:
            return
        user_id = self._jellyfin_user()
        self.state_data.watched_tmdb_cache = list(self.jellyfin.get_watched_tmdb_ids(user_id))
        if self.cfg.tv_enabled:
            self.state_data.watched_tvdb_cache = list(self.jellyfin.get_watched_tvdb_ids(user_id))
        self.state_data.watched_cache_synced_at = now.isoformat()

        if self._learn_genres_from_library():
            # Blends two signals: what Jellyfin says you've actually
            # watched (real play_count/favourite weighting) and what's
            # sitting in your full Radarr/Sonarr library at all (the
            # Library tab's data — a weaker signal on its own, since
            # owning something isn't the same as liking it, but still
            # worth counting). A title that's both owned and watched
            # naturally ends up weighted higher than one merely owned,
            # since it contributes to both lists — no special-cased
            # blending math needed, see core_taste.library_items_as_watched.
            movie_items = (self.jellyfin.get_watched_items_for_taste(user_id, "Movie")
                           + core_taste.library_items_as_watched(self.state_data.library_movies))
            self.state_data.learned_genres = core_taste.top_genres(
                movie_items, top_n=self.cfg.taste_top_n_genres, exclude=self._excluded_genres())
            if self.cfg.tv_enabled:
                show_items = (self.jellyfin.get_watched_items_for_taste(user_id, "Series")
                              + core_taste.library_items_as_watched(self.state_data.library_shows))
                self.state_data.learned_tv_genres = core_taste.top_genres(
                    show_items, top_n=self.cfg.taste_top_n_genres, exclude=self._excluded_genres())

        self._save_state()

    # ------------------------------------------------------------------
    # MOVIE DISCOVERY / SURPRISE
    # ------------------------------------------------------------------

    def tick_discovery(self, kwargs):
        if not self._enabled() or not self._genre_auto_add_enabled() or self.missing_secrets:
            return
        now = datetime.now(timezone.utc)
        try:
            self._resync_watched_and_taste_if_stale(now)
            candidates = self.tmdb.discover(self._effective_genres(), self._min_rating(),
                                             pages=self.cfg.tmdb_pages)
            radarr_ids = self.radarr.get_library_tmdb_ids()
            radarr_excluded = self.radarr.get_excluded_tmdb_ids()
        except (TMDBError, RadarrError, JellyfinError) as exc:
            self._log_event(f"tick_discovery failed: {exc}", level="error")
            return

        picks = core_discovery.filter_candidates(
            candidates,
            allowed_genres=self._effective_genres(),
            min_rating=self._min_rating(),
            watched_tmdb_ids=set(self.state_data.watched_tmdb_cache),
            radarr_tmdb_ids=radarr_ids, arr_excluded_ids=radarr_excluded,
            already_suggested_tmdb_ids={int(k) for k in self.state_data.suggested} |
                                        {int(k) for k in self.state_data.blocked_movies},
            excluded_genres=self._excluded_genres())
        picks = picks[: self._max_suggestions_per_run()]

        for c in picks:
            radarr_movie_id = None
            if not self._dry_run():
                try:
                    qp_id = self.radarr.resolve_quality_profile_id(self._arr_default('radarr', 'profile'))
                    radarr_movie_id = self.radarr.add_movie(
                        c, root_folder=self._arr_default('radarr', 'root_folder'),
                        quality_profile_id=qp_id,
                        minimum_availability=self.cfg.radarr_minimum_availability)
                except RadarrError as exc:
                    self._log_event(f"Could not add {c.title!r} to Radarr: {exc}", level="error")
                    continue
            self._log_event(f"Added {c.title!r} ({c.year}) — rating {c.rating}")
            self.state_data = core_state.record_suggestion(self.state_data, core_state.SuggestedFilm(
                tmdb_id=c.tmdb_id, imdb_id=c.imdb_id, title=c.title, year=c.year, source="genre",
                decision="added", suggested_at=now.isoformat(), radarr_movie_id=radarr_movie_id))
        if picks:
            self._save_state()

    def on_surprise_now_pressed(self, event_name, data, kwargs):
        # publish_status normally only runs on its own 60s tick — a
        # button press republishes immediately afterward so the web UI
        # (polling every 5s) doesn't look like it did nothing for up to
        # a minute.
        self._run_surprise_pick()
        self.publish_status({})

    def tick_surprise_check(self, kwargs):
        if not self._enabled() or not self._surprise_enabled():
            return
        now = datetime.now(timezone.utc)
        if not core_surprise.is_surprise_due(now, self.state_data.next_surprise_at):
            return
        self._run_surprise_pick()

    def _run_surprise_pick(self):
        if self.missing_secrets:
            return
        if self._surprise_requires_approval() and self.state_data.pending_surprise is not None:
            self._log_event("A surprise proposal is already awaiting accept/deny — skipping.")
            return
        now = datetime.now(timezone.utc)
        surprise_genres = self._surprise_genres()
        genres = surprise_genres if surprise_genres is not None else self._effective_genres()
        excluded = list(self._excluded_genres())
        try:
            self._resync_watched_and_taste_if_stale(now)
            candidates = self.tmdb.discover(genres, self._min_rating(), pages=self.cfg.tmdb_pages)
            radarr_ids = self.radarr.get_library_tmdb_ids()
            radarr_excluded = self.radarr.get_excluded_tmdb_ids()
        except (TMDBError, RadarrError, JellyfinError) as exc:
            self._log_event(f"surprise pick failed: {exc}", level="error")
            return

        pool = core_discovery.filter_candidates(
            candidates, allowed_genres=genres, min_rating=self._min_rating(),
            watched_tmdb_ids=set(self.state_data.watched_tmdb_cache),
            radarr_tmdb_ids=radarr_ids, arr_excluded_ids=radarr_excluded,
            already_suggested_tmdb_ids={int(k) for k in self.state_data.suggested} |
                                        {int(k) for k in self.state_data.surprises} |
                                        {int(k) for k in self.state_data.blocked_movies},
            excluded_genres=excluded)
        pick = core_discovery.pick_surprise(pool, exclude_tmdb_ids=set())

        window = core_surprise.SurpriseWindow(self.cfg.surprise_min_days, self.cfg.surprise_max_days)
        self.state_data.next_surprise_at = core_surprise.next_surprise_time(now, window).isoformat()

        if pick is None:
            self._log_event("No surprise candidate matched your filters this time.")
            return

        if self._surprise_requires_approval():
            proposal = core_state.PendingSurprise(
                tmdb_id=pick.tmdb_id, imdb_id=pick.imdb_id, title=pick.title, year=pick.year,
                genres=list(pick.genres), rating=pick.rating, proposed_at=now.isoformat())
            self.state_data = core_state.set_pending_surprise(self.state_data, proposal)
            self._log_event(f"Proposed surprise: {pick.title!r} ({pick.year}) — "
                             "accept or deny in the web UI.")
            self.call_service(
                "persistent_notification/create", title="yArr surprise proposed",
                message=f"{pick.title} ({pick.year}) — check yArr's web UI to accept or deny.")
            return

        self._add_surprise_movie(pick, now)

    def _add_surprise_movie(self, pick, now):
        """pick may be a core_discovery.Candidate (approval disabled)
        or a core_state.PendingSurprise (approval accepted) — both
        carry the tmdb_id/title/year/imdb_id fields add_movie() and
        record_surprise_added() need."""
        radarr_movie_id = None
        imdb_id = pick.imdb_id
        if not self._dry_run():
            try:
                qp_id = self.radarr.resolve_quality_profile_id(self._arr_default('radarr', 'profile'))
                tag_id = self.radarr.ensure_tag(self.cfg.surprise_tag)
                radarr_movie_id = self.radarr.add_movie(
                    pick, root_folder=self._arr_default('radarr', 'root_folder'),
                    quality_profile_id=qp_id, tag_ids=[tag_id],
                    minimum_availability=self.cfg.radarr_minimum_availability)
            except RadarrError as exc:
                self._log_event(f"Could not add surprise {pick.title!r} to Radarr: {exc}", level="error")
                return
            if not imdb_id:
                try:
                    # Worth the extra call now (unlike regular
                    # suggestions, which never get deleted) — it's the
                    # fallback match key if a Jellyfin webhook payload
                    # ever omits Provider_tmdb.
                    imdb_id = self.tmdb.get_imdb_id(pick.tmdb_id)
                except TMDBError:
                    pass

        self._log_event(f"Surprise: {pick.title!r} ({pick.year})")
        self.state_data = core_state.record_surprise_added(
            self.state_data, tmdb_id=pick.tmdb_id, imdb_id=imdb_id, year=pick.year,
            title=pick.title, radarr_movie_id=radarr_movie_id, now=now)
        self._save_state()
        self.call_service("persistent_notification/create", title="yArr surprise",
                           message=f"Tonight's surprise: {pick.title} ({pick.year})")

    def on_accept_surprise(self, event_name, data, kwargs):
        pending = self.state_data.pending_surprise
        if pending is None:
            return
        now = datetime.now(timezone.utc)
        self.state_data = core_state.clear_pending_surprise(self.state_data)
        self._add_surprise_movie(pending, now)
        self.publish_status({})

    def on_deny_surprise(self, event_name, data, kwargs):
        pending = self.state_data.pending_surprise
        if pending is None:
            return
        now = datetime.now(timezone.utc)
        # Denying blocks the exact title outright, everywhere — never
        # comes back via genre auto-add or a future surprise pick, on
        # the first denial. See core_state.block_movie / the Blocked tab.
        self.state_data = core_state.block_movie(
            self.state_data, pending.tmdb_id, pending.title, pending.year, now)
        self.state_data = core_state.clear_pending_surprise(self.state_data)
        self._log_event(f"Denied and blocked surprise: {pending.title!r} "
                         f"(genres: {', '.join(pending.genres) or 'none'}).")
        self.publish_status({})

    def on_delete_surprise_now(self, event_name, data, kwargs):
        """Immediate manual delete of an already-added surprise —
        independent of the watched/grace-period flow, for "this was
        rubbish, get rid of it now" regardless of watch status."""
        tmdb_id = (data or {}).get("tmdb_id")
        if tmdb_id is None:
            return
        film = self.state_data.surprises.get(str(tmdb_id))
        if film is None:
            return
        if not self._dry_run() and film.radarr_movie_id is not None:
            try:
                self.radarr.delete_movie(film.radarr_movie_id)
            except RadarrError as exc:
                # Untrack anyway rather than leaving this stuck forever —
                # the usual cause is it's already gone from Radarr (e.g.
                # deleted there directly), which makes every future
                # attempt fail identically. Worst case if it wasn't
                # actually gone: it just sits in Radarr untracked.
                self._log_event(f"Could not delete {film.title!r} from Radarr ({exc}) — "
                                 "untracking anyway, probably already removed there directly.",
                                 level="warn")
        self.state_data = core_state.confirm_deleted(self.state_data, int(tmdb_id))
        self._log_event(f"Deleted {film.title!r} — removed manually.")
        self.publish_status({})

    # ------------------------------------------------------------------
    # TV DISCOVERY / SURPRISE (opt-in — only wired up when cfg.tv_enabled)
    # ------------------------------------------------------------------

    def tick_tv_discovery(self, kwargs):
        if not self._enabled() or not self._tv_genre_auto_add_enabled() or self.missing_secrets:
            return
        now = datetime.now(timezone.utc)
        try:
            self._resync_watched_and_taste_if_stale(now)
            candidates = self.tmdb.discover_tv(self._effective_tv_genres(), self._tv_min_rating(),
                                                pages=self.cfg.tmdb_pages)
            sonarr_ids = self.sonarr.get_library_tvdb_ids()
            sonarr_excluded = self.sonarr.get_excluded_tvdb_ids()
        except (TMDBError, SonarrError, JellyfinError) as exc:
            self._log_event(f"tick_tv_discovery failed: {exc}", level="error")
            return

        picks = core_discovery.filter_candidates(
            candidates,
            allowed_genres=self._effective_tv_genres(),
            min_rating=self._tv_min_rating(),
            watched_tmdb_ids=set(self.state_data.watched_tvdb_cache),
            radarr_tmdb_ids=sonarr_ids, arr_excluded_ids=sonarr_excluded,
            already_suggested_tmdb_ids={int(k) for k in self.state_data.suggested_shows} |
                                        {int(k) for k in self.state_data.blocked_shows},
            key="tvdb_id", excluded_genres=self._excluded_genres())
        picks = picks[: self._tv_max_suggestions_per_run()]

        for c in picks:
            sonarr_series_id = None
            if not self._dry_run():
                try:
                    qp_id = self.sonarr.resolve_quality_profile_id(self._arr_default('sonarr', 'profile'))
                    sonarr_series_id = self.sonarr.add_series(
                        c, root_folder=self._arr_default('sonarr', 'root_folder'),
                        quality_profile_id=qp_id,
                        language_profile_id=self.cfg.sonarr_language_profile_id)
                except SonarrError as exc:
                    self._log_event(f"Could not add {c.title!r} to Sonarr: {exc}", level="error")
                    continue
            self._log_event(f"Added show {c.title!r} ({c.year}) — rating {c.rating}")
            self.state_data = core_state.record_suggestion_show(
                self.state_data, core_state.SuggestedShow(
                    tvdb_id=c.tvdb_id, tmdb_id=c.tmdb_id, imdb_id=c.imdb_id, title=c.title,
                    year=c.year, source="genre", decision="added", suggested_at=now.isoformat(),
                    sonarr_series_id=sonarr_series_id))
        if picks:
            self._save_state()

    def on_surprise_tv_now_pressed(self, event_name, data, kwargs):
        self._run_tv_surprise_pick()
        self.publish_status({})

    def tick_tv_surprise_check(self, kwargs):
        if not self._enabled() or not self._tv_surprise_enabled():
            return
        now = datetime.now(timezone.utc)
        if not core_surprise.is_surprise_due(now, self.state_data.next_tv_surprise_at):
            return
        self._run_tv_surprise_pick()

    def _run_tv_surprise_pick(self):
        if self.missing_secrets or not self.cfg.tv_enabled:
            return
        if self._surprise_requires_approval() and self.state_data.pending_tv_surprise is not None:
            self._log_event("A TV surprise proposal is already awaiting accept/deny — skipping.")
            return
        now = datetime.now(timezone.utc)
        tv_surprise_genres = self._tv_surprise_genres()
        genres = tv_surprise_genres if tv_surprise_genres is not None else self._effective_tv_genres()
        excluded = list(self._excluded_genres())
        try:
            self._resync_watched_and_taste_if_stale(now)
            candidates = self.tmdb.discover_tv(genres, self._tv_min_rating(), pages=self.cfg.tmdb_pages)
            sonarr_ids = self.sonarr.get_library_tvdb_ids()
            sonarr_excluded = self.sonarr.get_excluded_tvdb_ids()
        except (TMDBError, SonarrError, JellyfinError) as exc:
            self._log_event(f"TV surprise pick failed: {exc}", level="error")
            return

        pool = core_discovery.filter_candidates(
            candidates, allowed_genres=genres, min_rating=self._tv_min_rating(),
            watched_tmdb_ids=set(self.state_data.watched_tvdb_cache),
            radarr_tmdb_ids=sonarr_ids, arr_excluded_ids=sonarr_excluded,
            already_suggested_tmdb_ids={int(k) for k in self.state_data.suggested_shows} |
                                        {int(k) for k in self.state_data.surprises_shows} |
                                        {int(k) for k in self.state_data.blocked_shows},
            key="tvdb_id", excluded_genres=excluded)
        pick = core_discovery.pick_surprise(pool, exclude_tmdb_ids=set(), key="tvdb_id")

        window = core_surprise.SurpriseWindow(self.cfg.tv_surprise_min_days, self.cfg.tv_surprise_max_days)
        self.state_data.next_tv_surprise_at = core_surprise.next_surprise_time(now, window).isoformat()

        if pick is None:
            self._log_event("No TV surprise candidate matched your filters this time.")
            return

        if self._surprise_requires_approval():
            proposal = core_state.PendingSurprise(
                tmdb_id=pick.tmdb_id, tvdb_id=pick.tvdb_id, imdb_id=pick.imdb_id, title=pick.title,
                year=pick.year, genres=list(pick.genres), rating=pick.rating, proposed_at=now.isoformat())
            self.state_data = core_state.set_pending_tv_surprise(self.state_data, proposal)
            self._log_event(f"Proposed TV surprise: {pick.title!r} ({pick.year}) — "
                             "accept or deny in the web UI.")
            self.call_service(
                "persistent_notification/create", title="yArr TV surprise proposed",
                message=f"{pick.title} ({pick.year}) — check yArr's web UI to accept or deny.")
            return

        self._add_surprise_show(pick, now)

    def _add_surprise_show(self, pick, now):
        """pick may be a core_discovery.TVCandidate (approval disabled)
        or a core_state.PendingSurprise (approval accepted) — both
        carry the tvdb_id/tmdb_id/title/year/imdb_id fields
        add_series()/record_surprise_show_added() need."""
        sonarr_series_id = None
        if not self._dry_run():
            try:
                qp_id = self.sonarr.resolve_quality_profile_id(self._arr_default('sonarr', 'profile'))
                tag_id = self.sonarr.ensure_tag(self.cfg.tv_surprise_tag)
                sonarr_series_id = self.sonarr.add_series(
                    pick, root_folder=self._arr_default('sonarr', 'root_folder'),
                    quality_profile_id=qp_id, tag_ids=[tag_id],
                    language_profile_id=self.cfg.sonarr_language_profile_id)
            except SonarrError as exc:
                self._log_event(f"Could not add surprise show {pick.title!r} to Sonarr: {exc}", level="error")
                return

        self._log_event(f"TV surprise: {pick.title!r} ({pick.year})")
        self.state_data = core_state.record_surprise_show_added(
            self.state_data, tvdb_id=pick.tvdb_id, tmdb_id=pick.tmdb_id, imdb_id=pick.imdb_id,
            title=pick.title, year=pick.year, sonarr_series_id=sonarr_series_id, now=now)
        self._save_state()
        self.call_service("persistent_notification/create", title="yArr TV surprise",
                           message=f"Tonight's surprise show: {pick.title} ({pick.year})")

    def on_accept_tv_surprise(self, event_name, data, kwargs):
        pending = self.state_data.pending_tv_surprise
        if pending is None:
            return
        now = datetime.now(timezone.utc)
        self.state_data = core_state.clear_pending_tv_surprise(self.state_data)
        self._add_surprise_show(pending, now)
        self.publish_status({})

    def on_deny_tv_surprise(self, event_name, data, kwargs):
        pending = self.state_data.pending_tv_surprise
        if pending is None:
            return
        now = datetime.now(timezone.utc)
        self.state_data = core_state.block_show(
            self.state_data, pending.tvdb_id, pending.title, pending.year, now)
        self.state_data = core_state.clear_pending_tv_surprise(self.state_data)
        self._log_event(f"Denied and blocked TV surprise: {pending.title!r} "
                         f"(genres: {', '.join(pending.genres) or 'none'}).")
        self.publish_status({})

    def on_unblock_movie(self, event_name, data, kwargs):
        tmdb_id = (data or {}).get("tmdb_id")
        if tmdb_id is None:
            return
        item = self.state_data.blocked_movies.get(str(tmdb_id))
        if item is None:
            return
        self.state_data = core_state.unblock_movie(self.state_data, tmdb_id)
        self._log_event(f"Unblocked {item['title']!r} — eligible for auto-add/surprise again.")
        self.publish_status({})

    def on_unblock_show(self, event_name, data, kwargs):
        tvdb_id = (data or {}).get("tvdb_id")
        if tvdb_id is None or not self.cfg.tv_enabled:
            return
        item = self.state_data.blocked_shows.get(str(tvdb_id))
        if item is None:
            return
        self.state_data = core_state.unblock_show(self.state_data, tvdb_id)
        self._log_event(f"Unblocked {item['title']!r} — eligible for auto-add/surprise again.")
        self.publish_status({})

    def on_delete_tv_surprise_now(self, event_name, data, kwargs):
        tvdb_id = (data or {}).get("tvdb_id")
        if tvdb_id is None or not self.cfg.tv_enabled:
            return
        show = self.state_data.surprises_shows.get(str(tvdb_id))
        if show is None:
            return
        if not self._dry_run() and show.sonarr_series_id is not None:
            try:
                self.sonarr.delete_series(show.sonarr_series_id)
            except SonarrError as exc:
                # Untrack anyway — see on_delete_surprise_now's comment.
                self._log_event(f"Could not delete {show.title!r} from Sonarr ({exc}) — "
                                 "untracking anyway, probably already removed there directly.",
                                 level="warn")
        self.state_data = core_state.confirm_show_deleted(self.state_data, int(tvdb_id))
        self._log_event(f"Deleted {show.title!r} — removed manually.")
        self.publish_status({})

    # ------------------------------------------------------------------
    # JELLYFIN WEBHOOK (movie PlaybackStop + episode PlaybackStop) / DELETE GUARD
    # ------------------------------------------------------------------

    def on_jellyfin_webhook(self, event_name, data, kwargs):
        payload = (data or {}).get("payload")

        movie_event = core_webhook.parse_jellyfin_payload(payload)
        if movie_event is not None:
            self._handle_movie_watched(movie_event)
            return

        episode_event = core_webhook.parse_jellyfin_episode_payload(payload)
        if episode_event is not None:
            self._handle_episode_watched(episode_event)

    def _handle_movie_watched(self, event):
        film = core_webhook.matches_surprise(event, self.state_data.surprises)
        if film is None:
            return
        if event.percentage < self.cfg.completion_threshold_pct:
            return

        now = datetime.now(timezone.utc)
        self.state_data = core_state.mark_watched(self.state_data, film.tmdb_id, now)
        self.state_data = core_state.schedule_deletion(
            self.state_data, film.tmdb_id, now, self.cfg.delete_grace_period_hours)
        self.set_state("input_boolean.yarr_keep_surprise", state="off")
        self._log_event(f"Watched {film.title!r} — deleting in "
                         f"{self.cfg.delete_grace_period_hours:g}h unless kept.")
        self.call_service(
            "persistent_notification/create", title="yArr: surprise film watched",
            message=(f"{film.title} will be deleted in {self.cfg.delete_grace_period_hours:g}h. "
                     "Flip 'yArr: Keep the pending surprise film' on to keep it instead."))

    def _handle_episode_watched(self, event):
        if not self.cfg.tv_enabled:
            return
        if event.percentage < self.cfg.completion_threshold_pct:
            return
        tvdb_id = self.jellyfin.get_series_tvdb_id(event.series_item_id)
        show = core_webhook.matches_surprise_show(tvdb_id, self.state_data.surprises_shows)
        if show is None:
            return
        # Only the LAST episode finishing the whole series counts as
        # "watched" for deletion purposes — a mid-series episode
        # crossing the completion threshold shouldn't trigger it.
        try:
            fully_watched = self.jellyfin.is_series_fully_watched(
                self._jellyfin_user(), event.series_item_id)
        except JellyfinError as exc:
            self._log_event(f"Could not confirm series watched status for {show.title!r}: {exc}",
                             level="error")
            return
        if not fully_watched:
            return

        now = datetime.now(timezone.utc)
        self.state_data = core_state.mark_show_watched(self.state_data, show.tvdb_id, now)
        self.state_data = core_state.schedule_show_deletion(
            self.state_data, show.tvdb_id, now, self.cfg.delete_grace_period_hours)
        self.set_state("input_boolean.yarr_keep_surprise_tv", state="off")
        self._log_event(f"Finished {show.title!r} — deleting in "
                         f"{self.cfg.delete_grace_period_hours:g}h unless kept.")
        self.call_service(
            "persistent_notification/create", title="yArr: surprise show finished",
            message=(f"{show.title} will be deleted in {self.cfg.delete_grace_period_hours:g}h. "
                     "Flip 'yArr: Keep the pending surprise show' on to keep it instead."))

    def tick_delete_guard(self, kwargs):
        now = datetime.now(timezone.utc)

        due = core_state.due_deletions(self.state_data, now)
        if due:
            keep = self.get_state("input_boolean.yarr_keep_surprise") == "on"
            for film in due:
                if keep:
                    self.state_data = core_state.cancel_deletion(self.state_data, film.tmdb_id)
                    self._log_event(f"Kept {film.title!r} — deletion cancelled.")
                    continue
                if not self._dry_run() and film.radarr_movie_id is not None:
                    try:
                        self.radarr.delete_movie(film.radarr_movie_id)
                    except RadarrError as exc:
                        # Untrack anyway — see on_delete_surprise_now's
                        # comment; otherwise a title already removed
                        # from Radarr directly fails this same way every
                        # 15 minutes forever.
                        self._log_event(f"Could not delete {film.title!r} from Radarr ({exc}) — "
                                         "untracking anyway, probably already removed there directly.",
                                         level="warn")
                self._log_event(f"Deleted {film.title!r} after the grace period.")
                self.state_data = core_state.confirm_deleted(self.state_data, film.tmdb_id)
            self.set_state("input_boolean.yarr_keep_surprise", state="off")

        if self.cfg.tv_enabled:
            due_shows = core_state.due_show_deletions(self.state_data, now)
            if due_shows:
                keep_tv = self.get_state("input_boolean.yarr_keep_surprise_tv") == "on"
                for show in due_shows:
                    if keep_tv:
                        self.state_data = core_state.cancel_show_deletion(self.state_data, show.tvdb_id)
                        self._log_event(f"Kept {show.title!r} — deletion cancelled.")
                        continue
                    if not self._dry_run() and show.sonarr_series_id is not None:
                        try:
                            self.sonarr.delete_series(show.sonarr_series_id)
                        except SonarrError as exc:
                            self._log_event(f"Could not delete {show.title!r} from Sonarr ({exc}) — "
                                             "untracking anyway, probably already removed there directly.",
                                             level="warn")
                    self._log_event(f"Deleted {show.title!r} after the grace period.")
                    self.state_data = core_state.confirm_show_deleted(self.state_data, show.tvdb_id)
                self.set_state("input_boolean.yarr_keep_surprise_tv", state="off")

        self._save_state()

    def tick_reconcile_surprises(self, kwargs):
        """yArr only learns about a deletion through its own delete
        flow — if a tracked surprise is removed directly in Radarr/
        Sonarr instead, yArr's state never finds out and keeps showing
        it as tracked forever. Periodically cross-checks the current
        library against what's tracked and untracks anything that's no
        longer actually there, regardless of how it disappeared."""
        if self.missing_secrets:
            return
        try:
            radarr_ids = self.radarr.get_library_tmdb_ids()
        except RadarrError as exc:
            self._log_event(f"tick_reconcile_surprises (movies) failed: {exc}", level="error")
            radarr_ids = None
        if radarr_ids is not None:
            for key, film in list(self.state_data.surprises.items()):
                if film.radarr_movie_id is not None and film.tmdb_id not in radarr_ids:
                    self.state_data = core_state.confirm_deleted(self.state_data, film.tmdb_id)
                    self._log_event(f"{film.title!r} is no longer in Radarr — untracked "
                                     "(deleted outside yArr?).")

        if self.cfg.tv_enabled:
            try:
                sonarr_ids = self.sonarr.get_library_tvdb_ids()
            except SonarrError as exc:
                self._log_event(f"tick_reconcile_surprises (TV) failed: {exc}", level="error")
                sonarr_ids = None
            if sonarr_ids is not None:
                for key, show in list(self.state_data.surprises_shows.items()):
                    if show.sonarr_series_id is not None and show.tvdb_id not in sonarr_ids:
                        self.state_data = core_state.confirm_show_deleted(self.state_data, show.tvdb_id)
                        self._log_event(f"{show.title!r} is no longer in Sonarr — untracked "
                                         "(deleted outside yArr?).")

        self._save_state()

    def tick_stuck_downloads(self, kwargs):
        """Some NZBs have dead links (missing articles, a fake release
        from the indexer) and never resolve — Radarr's/Sonarr's own
        queue just sits there "downloading" forever, even with their own
        stalled-download settings enabled. Checks each medium's queue
        and removes+blocklists anything Radarr/Sonarr itself already
        flagged as errored, or that's simply been queued longer than
        stuck_download_max_hours — the same single call as manually
        pressing Remove+Blocklist in the Activity/Queue UI, which also
        makes Radarr/Sonarr search for a replacement immediately. Only
        ever touches Radarr's/Sonarr's own queue — never talks to
        SABnzbd directly (see DOCS.md; SABnzbd monitoring stays
        read-only)."""
        if not self._enabled() or not self._stuck_download_cleanup_enabled() or self.missing_secrets:
            return
        now = datetime.now(timezone.utc)
        max_hours = self._stuck_download_max_hours()

        try:
            movie_queue = self.radarr.get_queue()
        except RadarrError as exc:
            self._log_event(f"Stuck-download check (movies) failed: {exc}", level="error")
            movie_queue = []
        self._clear_stuck_downloads(movie_queue, now, max_hours, self.radarr, "cleared_stuck_downloads")

        if self.cfg.tv_enabled:
            try:
                show_queue = self.sonarr.get_queue()
            except SonarrError as exc:
                self._log_event(f"Stuck-download check (TV) failed: {exc}", level="error")
                show_queue = []
            self._clear_stuck_downloads(
                show_queue, now, max_hours, self.sonarr, "cleared_stuck_downloads_shows")

        self.publish_status({})

    def _clear_stuck_downloads(self, queue_items, now, max_hours, client, state_field):
        stuck = core_queue.find_stuck_downloads(queue_items, now, max_hours)
        for item in stuck:
            if self._dry_run():
                self._log_event(f"[dry_run] Would clear stuck download: {item['title']!r} "
                                 f"({item['stuck_reason']}).")
                continue
            try:
                client.remove_queue_item(item["id"])
            except (RadarrError, SonarrError) as exc:
                self._log_event(f"Could not clear stuck download {item['title']!r}: {exc}",
                                 level="error")
                continue
            self._log_event(f"Cleared stuck download ({item['stuck_reason']}): {item['title']!r} "
                             "— blocklisted, Radarr/Sonarr will search for a replacement.")
            entry = {"title": item["title"], "reason": item["stuck_reason"],
                     "cleared_at": now.isoformat()}
            current = getattr(self.state_data, state_field)
            setattr(self.state_data, state_field, ([entry] + current)[:10])
        if stuck:
            self._save_state()

    # ------------------------------------------------------------------
    # DUPLICATE MEDIA SCAN (read-only, report-only)
    # ------------------------------------------------------------------

    @staticmethod
    def _dir_contents(path):
        """(total_bytes, [(name, size), ...]) for everything under this
        directory, or None if any file couldn't be measured. A network
        hiccup mid-walk must never silently look like "this folder is
        empty" — an undercounted size was exactly the kind of false
        signal that could make a real, wanted, multi-GB download look
        safe to auto-delete as if it were 0 bytes. None means
        couldn't-tell-try-again-later, never assume-it-was-zero. The
        per-file listing feeds core_junk.contains_likely_video — a
        folder that actually has a complete video sitting in it isn't
        junk, however it's named."""
        total = 0
        files = []
        for dirpath, _dirnames, filenames in os.walk(path):
            for name in filenames:
                try:
                    size = os.path.getsize(os.path.join(dirpath, name))
                except OSError:
                    return None
                total += size
                files.append((name, size))
        return total, files

    @staticmethod
    def _latest_mtime_in_dir(path) -> float:
        """Newest mtime of anything in this directory tree — used to
        tell a genuinely abandoned unpack folder apart from one
        SABnzbd is actively writing to right now, which would
        otherwise look identical. Biased toward "this looks fresh" on
        any read failure (returns right now, not the Unix epoch): an
        inability to determine a folder's age must never be mistaken
        for confirmation that it's old enough to be safe."""
        try:
            latest = os.path.getmtime(path)
        except OSError:
            return time.time()
        for dirpath, _dirnames, filenames in os.walk(path):
            for name in filenames:
                try:
                    latest = max(latest, os.path.getmtime(os.path.join(dirpath, name)))
                except OSError:
                    return time.time()
        return latest

    def _sabnzbd_active_names(self) -> set:
        """Display names of everything currently in SABnzbd's own
        queue (downloading, paused, or mid-repair/extraction) — the
        one signal that actually knows whether a job is still active,
        as opposed to guessing from file age alone. Empty set (never
        raises) if SABnzbd isn't configured or is unreachable right
        now, in which case age is the only signal available."""
        if not self.cfg.sabnzbd_enabled:
            return set()
        try:
            queue = self.sabnzbd.get_queue()
        except SABnzbdError:
            return set()
        return {item["filename"] for item in queue["items"] if item.get("filename")}

    def _walk_media_and_junk(self, active_job_names):
        """The actual filesystem I/O — deliberately kept out of
        core/dupes.py and core/junk.py so those stay pure/unit-testable.
        Single os.walk pass per root feeding both the duplicate scan
        and the leftover-SABnzbd-unpack-junk scan, rather than walking
        a (potentially huge, network-mounted) library twice. Any
        unreadable file/directory is skipped rather than aborting the
        whole scan (permissions quirks on a network share are common
        and shouldn't take out the rest of the results). A directory
        matching core_junk's _UNPACK_/_FAILED_ naming is recorded whole
        and never descended into — everything inside it is being
        deleted as one unit, not inspected file-by-file.

        Four independent gates before anything is ever called junk —
        all four defaulting toward "leave it alone" on any doubt, since
        the failure mode here is real, wanted data getting deleted:
        (1) old enough (_latest_mtime_in_dir, biased toward "looks
        fresh" on a read error), (2) its contents could actually be
        measured (_dir_contents returning None means "unknown," not
        "empty"), (3) it doesn't match anything SABnzbd's own live
        queue still considers active (active_job_names) — file age
        alone can't tell a stalled job apart from one stuck on slow
        par2 repair or one you paused on purpose, which is exactly what
        let a real download get swept up as "junk" once — and (4) it
        doesn't actually contain a complete-looking video file, since
        something can finish extracting and still sit under an
        _UNPACK_ name if only the final rename/import step got
        interrupted.

        Folders that fail only gate (4) — old, inactive, readable, but
        holding a real video — are returned separately as "stranded"
        rather than silently skipped: finished content Radarr/Sonarr
        never imported, which still shows up in Jellyfin as an
        "UNPACK ..." entry and needs a human decision, not a sweep."""
        age_cutoff = time.time() - self.cfg.junk_min_age_hours * 3600
        media_files = []
        junk_entries = []
        stranded = []
        roots = [(p, True) for p in self.cfg.media_scan_paths]
        for p in self._extra_junk_scan_paths():
            if os.path.isdir(p):
                roots.append((p, False))
            else:
                self._log_event(f"Extra junk scan folder {p!r} doesn't exist (as Home Assistant sees it) — "
                                 "skipped.", level="warn")
        for root_path, scan_duplicates in roots:
            for dirpath, dirnames, filenames in os.walk(root_path):
                keep_dirs = []
                for d in dirnames:
                    full_path = os.path.join(dirpath, d)
                    is_candidate = (
                        core_junk.is_junk_dir_name(d)
                        and self._latest_mtime_in_dir(full_path) <= age_cutoff
                        and not core_junk.matches_active_job(d, active_job_names))
                    contents = self._dir_contents(full_path) if is_candidate else None
                    if is_candidate and contents is not None and not core_junk.contains_likely_video(contents[1]):
                        junk_entries.append({"path": full_path, "size": contents[0], "is_dir": True})
                    elif is_candidate and contents is not None:
                        stranded.append({"path": full_path, "size": contents[0], "videos": [
                            name for name, size in contents[1]
                            if core_junk.contains_likely_video([(name, size)])]})
                    else:
                        keep_dirs.append(d)
                dirnames[:] = keep_dirs

                for name in filenames:
                    full_path = os.path.join(dirpath, name)
                    try:
                        size = os.path.getsize(full_path)
                    except OSError:
                        continue
                    if core_junk.is_junk_file_name(name):
                        try:
                            mtime = os.path.getmtime(full_path)
                        except OSError:
                            continue
                        if mtime <= age_cutoff and not core_junk.matches_active_job(name, active_job_names):
                            junk_entries.append({"path": full_path, "size": size, "is_dir": False})
                        continue
                    if scan_duplicates:
                        media_files.append(core_dupes.MediaFile(path=full_path, size=size))
        return media_files, junk_entries, stranded

    def _all_tracked_media_basenames(self) -> set:
        """Every tracked file's BASENAME — not full path — that Radarr
        (and Sonarr, if enabled) currently track. Used by
        core_dupes.files_to_delete to tell a duplicate group's real,
        tracked copy apart from a stray leftover. Basename, because
        Radarr/Sonarr and yArr routinely see the same physical file
        through different mount prefixes (their own Docker container's
        mount vs. Home Assistant's /media share) — comparing full paths
        would never match in that setup, which is the normal case, not
        an edge case, and previously left every group's bulk-delete
        count stuck at 0 with no error at all."""
        paths = set(self.radarr.get_all_movie_file_paths())
        if self.cfg.tv_enabled:
            paths |= self.sonarr.get_all_episode_file_paths()
        return {os.path.basename(p) for p in paths}

    def on_scan_duplicates_now_pressed(self, event_name, data, kwargs):
        self.tick_scan_duplicates({})

    def tick_scan_duplicates(self, kwargs):
        if not self.cfg.media_scan_enabled:
            return
        active_job_names = self._sabnzbd_active_names()
        try:
            files, junk_entries, self._stranded_unpacks = self._walk_media_and_junk(active_job_names)
        except OSError as exc:
            self._log_event(f"Media duplicate scan failed: {exc}", level="error")
            self.publish_status({})
            return

        junk_entries = self._drop_in_use_folders(junk_entries, "junk")
        self._stranded_unpacks = self._drop_in_use_folders(self._stranded_unpacks, "stranded unpack")

        min_size_bytes = int(self.cfg.media_scan_min_size_mb * 1_000_000)
        groups = core_dupes.find_duplicate_groups(files, min_size_bytes=min_size_bytes)
        try:
            title_paths = self.jellyfin.get_movie_file_groups()
        except (JellyfinError, OSError, ValueError) as exc:
            self._log_event(f"Same-film duplicate check skipped, Jellyfin unreachable: {exc}", level="warn")
        else:
            groups += core_dupes.find_same_title_groups(
                title_paths, files, size_groups=groups, min_size_bytes=min_size_bytes)
        self.state_data.duplicate_groups = [
            [{"path": f.path, "size": f.size} for f in group] for group in groups]
        self.state_data.duplicate_scan_at = datetime.now(timezone.utc).isoformat()
        self.state_data.junk_scan_at = self.state_data.duplicate_scan_at

        # A junk item with nothing in it (SABnzbd created the folder
        # but never wrote any real data before dying, or a truly
        # zero-byte stray archive fragment) can't cost you anything by
        # removing it — no media content is at risk — so this is the
        # one case in the whole add-on where a delete happens without a
        # button press. Anything with real bytes in it still needs one.
        auto_delete_now, remaining_junk = [], []
        for e in junk_entries:
            (auto_delete_now if e["size"] == 0 else remaining_junk).append(e)

        auto_deleted = []
        if auto_delete_now and self._dry_run():
            self._log_event(f"[dry_run] Would auto-delete {len(auto_delete_now)} empty junk item(s).")
            remaining_junk.extend(auto_delete_now)
        elif auto_delete_now:
            for e in auto_delete_now:
                try:
                    if e["is_dir"]:
                        shutil.rmtree(e["path"])
                    else:
                        os.remove(e["path"])
                except OSError as exc:
                    self._log_event(f"Could not auto-delete empty junk {e['path']!r}: {exc}", level="warn")
                    remaining_junk.append(e)
                    continue
                self._cleanup_empty_dirs(e["path"])
                auto_deleted.append(e)

        self.state_data.junk_entries = remaining_junk
        if auto_deleted:
            self._log_event(f"Auto-deleted {len(auto_deleted)} empty leftover-unpack item(s) "
                             "(0 bytes — nothing to lose).")
            try:
                self.jellyfin.refresh_library()
            except JellyfinError as exc:
                self._log_event(f"Jellyfin library refresh after junk auto-delete failed: {exc}",
                                 level="warn")

        try:
            tracked_basenames = self._all_tracked_media_basenames()
        except (RadarrError, SonarrError) as exc:
            self._log_event(f"Could not compute bulk-deletable duplicates: {exc}", level="warn")
            self.state_data.duplicate_deletable_count = None
            self.state_data.duplicate_deletable_bytes = None
        else:
            deletable = [f for group in self.state_data.duplicate_groups
                         for f in core_dupes.files_to_delete(group, tracked_basenames)]
            self.state_data.duplicate_deletable_count = len(deletable)
            self.state_data.duplicate_deletable_bytes = sum(f["size"] for f in deletable)

        self._save_state()

        if groups:
            wasted_gb = core_dupes.wasted_bytes(groups) / 1_000_000_000
            self._log_event(f"Media scan: {len(groups)} possible duplicate group(s) found "
                             f"(~{wasted_gb:.1f} GB) — review in the web UI.")
        else:
            self._log_event("Media scan: no duplicates found.")
        if remaining_junk:
            junk_gb = sum(e["size"] for e in remaining_junk) / 1_000_000_000
            self._log_event(f"Media scan: {len(remaining_junk)} leftover unpack/junk item(s) found "
                             f"(~{junk_gb:.1f} GB) — review in the web UI.")
        self.publish_status({})

    def on_bulk_delete_duplicates_pressed(self, event_name, data, kwargs):
        """Deletes every duplicate whose group has exactly one file
        that matches Radarr/Sonarr's actually-tracked path, in one go —
        the group is left alone if zero or more than one file in it
        matches (core_dupes.files_to_delete's ambiguity rule), so this
        never guesses which copy to keep."""
        if not self.cfg.media_scan_enabled:
            return
        try:
            tracked_basenames = self._all_tracked_media_basenames()
        except (RadarrError, SonarrError) as exc:
            self._log_event(f"Bulk duplicate delete aborted — could not fetch tracked files: {exc}",
                             level="error")
            self.publish_status({})
            return

        to_delete_by_group = [
            (group, core_dupes.files_to_delete(group, tracked_basenames))
            for group in self.state_data.duplicate_groups]
        total_to_delete = sum(len(d) for _, d in to_delete_by_group)

        if self._dry_run():
            self._log_event(f"[dry_run] Would bulk-delete {total_to_delete} duplicate file(s).")
            self.publish_status({})
            return

        deleted = []
        skipped_groups = 0
        new_groups = []
        for group, to_delete in to_delete_by_group:
            if not to_delete:
                skipped_groups += 1
                new_groups.append(group)
                continue
            deleted_paths = set()
            for f in to_delete:
                try:
                    os.remove(f["path"])
                except OSError as exc:
                    self._log_event(f"Could not delete {f['path']!r}: {exc}", level="error")
                    continue
                self._cleanup_empty_dirs(f["path"])
                deleted.append(f)
                deleted_paths.add(f["path"])
            remaining = [f for f in group if f["path"] not in deleted_paths]
            if len(remaining) > 1:
                new_groups.append(remaining)

        self.state_data.duplicate_groups = new_groups
        self.state_data.duplicate_deletable_count = 0
        self.state_data.duplicate_deletable_bytes = 0

        freed_gb = sum(f["size"] for f in deleted) / 1_000_000_000
        self._log_event(
            f"Bulk duplicate cleanup: deleted {len(deleted)} file(s) (~{freed_gb:.1f} GB freed)"
            + (f", skipped {skipped_groups} ambiguous group(s) for manual review" if skipped_groups else "")
            + ".")

        if deleted:
            try:
                self.radarr.rescan_library()
            except RadarrError as exc:
                self._log_event(f"Radarr rescan after bulk delete failed: {exc}", level="warn")
            if self.cfg.tv_enabled:
                try:
                    self.sonarr.rescan_library()
                except SonarrError as exc:
                    self._log_event(f"Sonarr rescan after bulk delete failed: {exc}", level="warn")
            self._refresh_jellyfin("bulk duplicate delete")

        self._save_state()
        self.publish_status({})

    def _refresh_jellyfin(self, after):
        """Asks Jellyfin to rescan its libraries after yArr removed media
        files, so the deleted file's entry disappears instead of
        lingering as an unplayable "dead" episode/movie until Jellyfin's
        own scheduled scan. Failure is a warning, never fatal — the
        delete itself already succeeded."""
        try:
            self.jellyfin.refresh_library()
        except JellyfinError as exc:
            self._log_event(f"Jellyfin library refresh after {after} failed: {exc}", level="warn")

    def on_refresh_jellyfin_pressed(self, event_name, data, kwargs):
        try:
            self.jellyfin.refresh_library()
        except JellyfinError as exc:
            self._log_event(f"Could not start a Jellyfin library scan: {exc}", level="error")
        else:
            self._log_event("Asked Jellyfin to rescan its libraries — entries for files that no "
                             "longer exist drop out once the scan finishes (can take a few minutes).")
        self.publish_status({})

    def _cleanup_empty_dirs(self, deleted_path):
        """Walks upward from a just-deleted file's directory, removing
        it and its parents while they're empty — stops the moment a
        directory still has content, or the moment it reaches one of
        the configured scan roots (never deletes the root itself, and
        never walks outside it either, so this can't reach anywhere on
        the mount yArr wasn't told to manage)."""
        roots = [os.path.normpath(p) for p in self.cfg.media_scan_paths + self._extra_junk_scan_paths()]
        directory = os.path.dirname(os.path.normpath(deleted_path))
        while directory not in roots and any(
                directory.startswith(root + os.sep) for root in roots):
            try:
                if os.listdir(directory):
                    break
                os.rmdir(directory)
            except OSError as exc:
                self._log_event(f"Could not remove empty folder {directory!r}: {exc}", level="warn")
                break
            self._log_event(f"Removed empty folder: {directory!r}.")
            directory = os.path.dirname(directory)

    def _rename_surviving_copy(self, survivor_path):
        """Best-effort: after a duplicate is deleted, the copy that's
        left behind may not match your configured naming format (it's
        arbitrary which of the duplicates got tagged as "the" file by
        Radarr/Sonarr originally) — this looks it up and asks
        Radarr/Sonarr to rename it properly. Failures here are logged
        but never block the delete itself from having succeeded."""
        try:
            movie_id = self.radarr.find_movie_id_by_file_path(survivor_path)
            if movie_id is not None:
                self.radarr.rename_movie_files(movie_id)
        except RadarrError as exc:
            self._log_event(f"Radarr rename after duplicate delete failed: {exc}", level="warn")
        if self.cfg.tv_enabled:
            try:
                series_id = self.sonarr.find_series_id_by_file_path(survivor_path)
                if series_id is not None:
                    self.sonarr.rename_series_files(series_id)
            except SonarrError as exc:
                self._log_event(f"Sonarr rename after duplicate delete failed: {exc}", level="warn")

    def on_delete_duplicate_file(self, event_name, data, kwargs):
        """Deletes exactly one file off the NAS mount, cleans up any
        now-empty parent folders, renames the surviving copy to match
        your naming format, then tells Radarr/Sonarr to rescan so their
        databases don't go stale after a delete that bypassed their own
        delete flow entirely. Only ever acts on a path that was
        actually part of the last scan's results — never an arbitrary
        path from the event payload — since this is the one place yArr
        writes to the media mount at all."""
        path = (data or {}).get("path")
        if not path:
            return
        known_paths = {f["path"] for group in self.state_data.duplicate_groups for f in group}
        if path not in known_paths:
            self._log_event(f"Refused to delete {path!r} — not part of the last duplicate scan.",
                             level="error")
            self.publish_status({})
            return
        if self._dry_run():
            self._log_event(f"[dry_run] Would delete duplicate file: {path!r}.")
            self.publish_status({})
            return
        try:
            os.remove(path)
        except OSError as exc:
            self._log_event(f"Could not delete {path!r}: {exc}", level="error")
            self.publish_status({})
            return
        self._cleanup_empty_dirs(path)

        survivor_paths = []
        new_groups = []
        for group in self.state_data.duplicate_groups:
            if any(f["path"] == path for f in group):
                survivor_paths = [f["path"] for f in group if f["path"] != path]
            remaining = [f for f in group if f["path"] != path]
            if len(remaining) > 1:
                new_groups.append(remaining)
        self.state_data.duplicate_groups = new_groups
        self._log_event(f"Deleted duplicate file: {path!r}.")

        try:
            self.radarr.rescan_library()
        except RadarrError as exc:
            self._log_event(f"Radarr rescan after duplicate delete failed: {exc}", level="warn")
        if self.cfg.tv_enabled:
            try:
                self.sonarr.rescan_library()
            except SonarrError as exc:
                self._log_event(f"Sonarr rescan after duplicate delete failed: {exc}", level="warn")
        self._refresh_jellyfin("duplicate delete")

        for survivor in survivor_paths:
            self._rename_surviving_copy(survivor)

        self.publish_status({})

    def on_delete_junk_entry(self, event_name, data, kwargs):
        """Deletes exactly one leftover-SABnzbd-unpack junk entry — a
        whole directory (shutil.rmtree) for an _UNPACK_/_FAILED_
        folder, or a single stray archive-part file. Same safety rule
        as on_delete_duplicate_file: only ever acts on a path that was
        actually part of the last scan's results, never an arbitrary
        path from the event payload. Refreshes Jellyfin's library
        afterward — the one write this add-on ever makes to Jellyfin —
        so the bogus entry these folders cause disappears without
        waiting for Jellyfin's own scheduled scan."""
        path = (data or {}).get("path")
        if not path:
            return
        entry = next((e for e in self.state_data.junk_entries if e["path"] == path), None)
        if entry is None:
            self._log_event(f"Refused to delete {path!r} — not part of the last scan.", level="error")
            self.publish_status({})
            return
        if self._dry_run():
            self._log_event(f"[dry_run] Would delete junk {'folder' if entry['is_dir'] else 'file'}: "
                             f"{path!r}.")
            self.publish_status({})
            return
        if entry["is_dir"]:
            try:
                in_use = self._folder_in_use(path, self._tracked_index())
            except (RadarrError, SonarrError) as exc:
                self._log_event(f"Junk delete aborted: could not check against Radarr/Sonarr ({exc}).",
                                 level="error")
                self.publish_status({})
                return
            if in_use:
                self._log_event(f"Refused to delete {path!r}: Radarr/Sonarr keep a title there.", level="error")
                self.publish_status({})
                return
        try:
            if entry["is_dir"]:
                shutil.rmtree(path)
            else:
                os.remove(path)
        except OSError as exc:
            self._log_event(f"Could not delete {path!r}: {exc}", level="error")
            self.publish_status({})
            return
        self._cleanup_empty_dirs(path)

        self.state_data.junk_entries = [e for e in self.state_data.junk_entries if e["path"] != path]
        self._log_event(f"Deleted junk {'folder' if entry['is_dir'] else 'file'}: {path!r}.")

        self._refresh_jellyfin("junk delete")

        self.publish_status({})

    def _tracked_index(self):
        """Raises RadarrError/SonarrError when either is unreachable:
        callers then delete nothing (fail closed)."""
        paths = set(self.radarr.get_all_movie_file_paths())
        if self.cfg.tv_enabled:
            paths |= self.sonarr.get_all_episode_file_paths()
        return core_junk.tracked_index(paths)

    def _drop_in_use_folders(self, entries, what, index=None):
        """Removes every folder Radarr/Sonarr actually use from a junk
        or stranded list. Unknown (either app unreachable) means none
        of the folders can be listed for deletion."""
        dirs = [e for e in entries if e.get("is_dir", True)]
        if not dirs:
            return entries
        if index is None:
            try:
                index = self._tracked_index()
            except (RadarrError, SonarrError) as exc:
                self._log_event(f"Not listing {len(dirs)} {what} folder(s): could not check them against "
                                 f"Radarr/Sonarr ({exc}).", level="warn")
                return [e for e in entries if not e.get("is_dir", True)]
        kept = []
        for e in entries:
            names = e.get("videos") or []
            if e.get("is_dir", True) and core_junk.in_use_by_arr(e["path"], names, index):
                self._log_event(f"Skipped {e['path']!r}: Radarr/Sonarr keep a title there, so it is not "
                                 f"a {what} folder.", level="warn")
                continue
            kept.append(e)
        return kept

    def _folder_in_use(self, path, index) -> bool:
        """Re-checked right before a delete, from the folder as it is
        now (not the scan's snapshot). A folder that can't be listed
        counts as in use."""
        try:
            names = [n for _, _, fs in os.walk(path) for n in fs]
        except OSError:
            return True
        return core_junk.in_use_by_arr(path, names, index)

    def _delete_stranded(self, entries):
        try:
            index = self._tracked_index()
        except (RadarrError, SonarrError) as exc:
            self._log_event(f"Stranded delete aborted: could not check against Radarr/Sonarr ({exc}).",
                             level="error")
            return []
        deleted = []
        for e in entries:
            if self._folder_in_use(e["path"], index):
                self._log_event(f"Refused to delete {e['path']!r}: Radarr/Sonarr keep a title there.",
                                 level="error")
                continue
            try:
                shutil.rmtree(e["path"])
            except OSError as exc:
                self._log_event(f"Could not delete {e['path']!r}: {exc}", level="error")
                continue
            self._cleanup_empty_dirs(e["path"])
            self._log_event(f"Deleted stranded unpack folder: {e['path']!r}.")
            deleted.append(e)
        gone = {e["path"] for e in deleted}
        self._stranded_unpacks = [e for e in self._stranded_unpacks if e["path"] not in gone]
        return deleted

    def on_delete_stranded(self, event_name, data, kwargs):
        """Deletes one stranded unpack folder — real video inside, so
        only ever on an explicit button press, and only a path from the
        last scan's own stranded list."""
        path = (data or {}).get("path")
        entry = next((e for e in self._stranded_unpacks if e["path"] == path), None)
        if entry is None:
            self._log_event(f"Refused to delete {path!r} — not on the stranded-unpack list.", level="error")
        elif self._dry_run():
            self._log_event(f"[dry_run] Would delete stranded unpack folder: {path!r}.")
        elif self._delete_stranded([entry]):
            self._refresh_jellyfin("stranded unpack delete")
        self.publish_status({})

    def on_bulk_delete_stranded(self, event_name, data, kwargs):
        entries = list(self._stranded_unpacks)
        if not entries:
            return
        if self._dry_run():
            self._log_event(f"[dry_run] Would delete {len(entries)} stranded unpack folder(s).")
        else:
            deleted = self._delete_stranded(entries)
            if deleted:
                freed_gb = sum(e["size"] for e in deleted) / 1_000_000_000
                self._log_event(f"Deleted {len(deleted)} stranded unpack folder(s) (~{freed_gb:.1f} GB freed).")
                self._refresh_jellyfin("stranded unpack delete")
        self.publish_status({})

    def on_bulk_delete_junk_pressed(self, event_name, data, kwargs):
        """Deletes every junk item the last scan reported, in one pass.
        Unlike bulk duplicate delete there's no ambiguity to resolve —
        a junk entry is unambiguously junk by definition (name pattern
        plus old enough to not be an active unpack) — so this just
        clears out everything currently listed."""
        if not self.cfg.media_scan_enabled:
            return
        entries = list(self.state_data.junk_entries)
        if not entries:
            self.publish_status({})
            return
        if self._dry_run():
            self._log_event(f"[dry_run] Would bulk-delete {len(entries)} junk item(s).")
            self.publish_status({})
            return

        index = None
        if any(e["is_dir"] for e in entries):
            try:
                index = self._tracked_index()
            except (RadarrError, SonarrError) as exc:
                self._log_event(f"Bulk junk delete aborted: could not check against Radarr/Sonarr ({exc}).",
                                 level="error")
                self.publish_status({})
                return

        deleted = []
        remaining = []
        for e in entries:
            if e["is_dir"] and self._folder_in_use(e["path"], index):
                self._log_event(f"Refused to delete {e['path']!r}: Radarr/Sonarr keep a title there.",
                                 level="error")
                continue
            try:
                if e["is_dir"]:
                    shutil.rmtree(e["path"])
                else:
                    os.remove(e["path"])
            except OSError as exc:
                self._log_event(f"Could not delete {e['path']!r}: {exc}", level="error")
                remaining.append(e)
                continue
            self._cleanup_empty_dirs(e["path"])
            deleted.append(e)

        self.state_data.junk_entries = remaining
        freed_gb = sum(e["size"] for e in deleted) / 1_000_000_000
        self._log_event(f"Bulk junk cleanup: deleted {len(deleted)} item(s) (~{freed_gb:.1f} GB freed).")

        if deleted:
            self._refresh_jellyfin("bulk junk delete")

        self.publish_status({})

    # ------------------------------------------------------------------
    # LIBRARY: full-library browse/manage + search-and-request hub
    # ------------------------------------------------------------------

    def tick_refresh_library(self, kwargs):
        """Cheap compared to the NAS duplicate/junk scan — just a
        Radarr/Sonarr GET each, no filesystem walk — so this runs far
        more often (library_refresh_interval_hours, default 1h)."""
        if self.missing_secrets:
            return
        try:
            self.state_data.library_movies = self.radarr.get_library_movies()
            if self.cfg.tv_enabled:
                self.state_data.library_shows = self.sonarr.get_library_series()
        except (RadarrError, SonarrError) as exc:
            self._log_event(f"Library refresh failed: {exc}", level="error")
            return
        self.state_data.library_synced_at = datetime.now(timezone.utc).isoformat()
        self._save_state()
        self._refresh_arr_admin()
        self._refresh_dv_files()

    def on_refresh_library_pressed(self, event_name, data, kwargs):
        self.tick_refresh_library({})
        self.publish_status({})

    def tick_refresh_calendar(self, kwargs):
        """Calendar tab: upcoming movie release dates + TV episode air
        dates across the whole library (not just what yArr itself
        suggested) — a read-only mirror of Radarr's/Sonarr's own
        Calendar data, no new write capability."""
        if self.missing_secrets:
            return
        now = datetime.now(timezone.utc)
        start = (now - timedelta(days=self.cfg.calendar_window_days_past)).strftime("%Y-%m-%d")
        end = (now + timedelta(days=self.cfg.calendar_window_days_future)).strftime("%Y-%m-%d")
        try:
            movies = self.radarr.get_calendar(start, end)
            episodes = self.sonarr.get_calendar(start, end) if self.cfg.tv_enabled else []
        except (RadarrError, SonarrError) as exc:
            self._log_event(f"Calendar refresh failed: {exc}", level="error")
            return
        self.state_data.calendar_entries = core_calendar.merge_calendar_entries(movies, episodes)
        self.state_data.calendar_synced_at = now.isoformat()
        self._save_state()

    def on_refresh_calendar_pressed(self, event_name, data, kwargs):
        self.tick_refresh_calendar({})
        self.publish_status({})

    def tick_check_space(self, kwargs):
        """Free Up Space: checks real disk usage on the media mount and,
        only when it crosses low_space_threshold_pct, ranks the library's
        least-recently-active titles as candidates for you to review and
        delete yourself — never auto-deleted. Reuses library_movies/
        library_shows as already refreshed by tick_refresh_library."""
        if not self.cfg.media_scan_enabled or self.missing_secrets:
            return
        try:
            usage = shutil.disk_usage(self.cfg.media_scan_paths[0])
        except OSError as exc:
            self._log_event(f"Disk space check failed: {exc}", level="error")
            return
        pct_used = (usage.used / usage.total) * 100 if usage.total else 0.0
        free_gb = usage.free / 1_000_000_000
        self.state_data.disk_used_pct = pct_used
        self.state_data.disk_free_gb = free_gb
        self.state_data.cycle_check_at = datetime.now(timezone.utc).isoformat()

        if pct_used < self.cfg.low_space_threshold_pct:
            if self.state_data.cycle_candidates_movies or self.state_data.cycle_candidates_shows:
                self.state_data.cycle_candidates_movies = []
                self.state_data.cycle_candidates_shows = []
                self._log_event(f"NAS space healthy again ({pct_used:.0f}% used) — "
                                 "cleared cycle candidates.")
            self._save_state()
            self.publish_status({})
            return

        try:
            user_id = self._jellyfin_user()
            last_played_movies = self.jellyfin.get_last_played(user_id, "Movie")
            self.state_data.cycle_candidates_movies = core_library.rank_cycle_candidates(
                self.state_data.library_movies, last_played_movies,
                key="tmdb_id", limit=self.cfg.cycle_candidates_count)
            if self.cfg.tv_enabled:
                last_played_shows = self.jellyfin.get_last_played(user_id, "Series")
                self.state_data.cycle_candidates_shows = core_library.rank_cycle_candidates(
                    self.state_data.library_shows, last_played_shows,
                    key="tvdb_id", limit=self.cfg.cycle_candidates_count)
        except JellyfinError as exc:
            self._log_event(f"Cycle-candidate ranking failed: {exc}", level="error")
            self._save_state()
            self.publish_status({})
            return

        n = len(self.state_data.cycle_candidates_movies) + len(self.state_data.cycle_candidates_shows)
        self._log_event(f"NAS at {pct_used:.0f}% used ({free_gb:.0f}GB free) — {n} cycle "
                         "candidate(s) ready for review in the Library tab.")
        self._save_state()
        self.publish_status({})

    def on_check_space_pressed(self, event_name, data, kwargs):
        self.tick_check_space({})

    def on_search_media(self, event_name, data, kwargs):
        """query/media_type come straight from the event payload — the
        one place in this feature trusting the raw payload is fine,
        since this only drives a read-only TMDB search, never a write.
        Cross-checks results against the current library so the web UI
        can show "already have it" instead of offering to re-add."""
        if self.missing_secrets:
            return
        query = (data or {}).get("query", "").strip()
        if not query:
            return
        media_type = "tv" if (data or {}).get("media_type") == "tv" and self.cfg.tv_enabled else "movie"
        try:
            if media_type == "tv":
                results = self.tmdb.search_tv(query)
                library_ids = self.sonarr.get_library_tvdb_ids()
                key = "tvdb_id"
            else:
                results = self.tmdb.search_movies(query)
                library_ids = self.radarr.get_library_tmdb_ids()
                key = "tmdb_id"
        except (TMDBError, RadarrError, SonarrError) as exc:
            self._log_event(f"Search failed: {exc}", level="error")
            self.publish_status({})
            return

        rows = core_library.mark_in_library(results, library_ids, key=key)
        self.state_data.last_search_query = query
        self.state_data.last_search_media_type = media_type
        self.state_data.last_search_results = rows
        self.state_data.last_search_at = datetime.now(timezone.utc).isoformat()
        self._log_event(f"Searched {media_type} for {query!r} — {len(rows)} result(s).")
        self.publish_status({})

    def on_request_add_movie(self, event_name, data, kwargs):
        """Adds a specific search result to Radarr — only ever acts on
        a tmdb_id present in the last search's results (never trusts
        the raw event payload alone for a write, same rule as
        on_delete_duplicate_file), and reuses the exact same add path
        as genre auto-add/surprise-add: same root folder, same quality
        profile, same Radarr client call."""
        tmdb_id = (data or {}).get("tmdb_id")
        if tmdb_id is None:
            return
        row = next((r for r in self.state_data.last_search_results if r.get("tmdb_id") == tmdb_id), None)
        if row is None or self.state_data.last_search_media_type != "movie":
            self._log_event(f"Refused to add tmdb_id {tmdb_id!r} — not part of the last search.",
                             level="error")
            self.publish_status({})
            return
        if row["in_library"]:
            self.publish_status({})
            return

        radarr_movie_id = None
        if not self._dry_run():
            try:
                qp_id = self.radarr.resolve_quality_profile_id(self._arr_default('radarr', 'profile'))
                candidate = core_discovery.Candidate(
                    tmdb_id=row["tmdb_id"], imdb_id=None, title=row["title"],
                    year=row["year"], genres=[], rating=row.get("rating", 0.0))
                radarr_movie_id = self.radarr.add_movie(
                    candidate, root_folder=self._arr_default('radarr', 'root_folder'), quality_profile_id=qp_id,
                    minimum_availability=self.cfg.radarr_minimum_availability)
            except RadarrError as exc:
                self._log_event(f"Could not add requested {row['title']!r}: {exc}", level="error")
                self.publish_status({})
                return

        self._log_event(f"Requested and added {row['title']!r} ({row['year']}).")
        self.state_data = core_state.record_suggestion(self.state_data, core_state.SuggestedFilm(
            tmdb_id=row["tmdb_id"], title=row["title"], year=row["year"], source="requested",
            decision="added", suggested_at=datetime.now(timezone.utc).isoformat(),
            radarr_movie_id=radarr_movie_id))
        # Mark it in_library in the still-displayed search results too,
        # so the Add button doesn't stay clickable for what was just added.
        self.state_data.last_search_results = [
            {**r, "in_library": True} if r.get("tmdb_id") == tmdb_id else r
            for r in self.state_data.last_search_results]
        self._save_state()
        self.publish_status({})

    def on_request_add_show(self, event_name, data, kwargs):
        tvdb_id = (data or {}).get("tvdb_id")
        if tvdb_id is None or not self.cfg.tv_enabled:
            return
        row = next((r for r in self.state_data.last_search_results if r.get("tvdb_id") == tvdb_id), None)
        if row is None or self.state_data.last_search_media_type != "tv":
            self._log_event(f"Refused to add tvdb_id {tvdb_id!r} — not part of the last search.",
                             level="error")
            self.publish_status({})
            return
        if row["in_library"]:
            self.publish_status({})
            return

        sonarr_series_id = None
        if not self._dry_run():
            try:
                qp_id = self.sonarr.resolve_quality_profile_id(self._arr_default('sonarr', 'profile'))
                candidate = core_discovery.TVCandidate(
                    tmdb_id=row["tmdb_id"], tvdb_id=row["tvdb_id"], imdb_id=None,
                    title=row["title"], year=row["year"], genres=[], rating=row.get("rating", 0.0))
                sonarr_series_id = self.sonarr.add_series(
                    candidate, root_folder=self._arr_default('sonarr', 'root_folder'), quality_profile_id=qp_id,
                    language_profile_id=self.cfg.sonarr_language_profile_id)
            except SonarrError as exc:
                self._log_event(f"Could not add requested show {row['title']!r}: {exc}", level="error")
                self.publish_status({})
                return

        self._log_event(f"Requested and added show {row['title']!r} ({row['year']}).")
        self.state_data = core_state.record_suggestion_show(
            self.state_data, core_state.SuggestedShow(
                tvdb_id=row["tvdb_id"], tmdb_id=row["tmdb_id"], title=row["title"], year=row["year"],
                source="requested", decision="added", suggested_at=datetime.now(timezone.utc).isoformat(),
                sonarr_series_id=sonarr_series_id))
        self.state_data.last_search_results = [
            {**r, "in_library": True} if r.get("tvdb_id") == tvdb_id else r
            for r in self.state_data.last_search_results]
        self._save_state()
        self.publish_status({})

    def on_library_delete_movie(self, event_name, data, kwargs):
        """The highest-blast-radius delete in yArr: unlike every other
        delete here, this can remove a movie you've had for years and
        never touched by yArr at all — so it's gated behind an
        explicit, separate apps.yaml opt-in on top of the web UI's own
        confirm dialog. Deliberately never touches state_data.surprises
        /suggested even if the deleted movie happens to also be
        tracked there — tick_reconcile_surprises already notices
        anything that vanishes from Radarr and untracks it on its own,
        with its own log line, so there's no need to duplicate that
        here and risk two code paths racing on the same state key."""
        if not self.cfg.allow_library_delete:
            self._log_event("Library delete refused — allow_library_delete is not enabled in apps.yaml.",
                             level="error")
            self.publish_status({})
            return
        movie_id = (data or {}).get("id")
        item = next((m for m in self.state_data.library_movies if m["id"] == movie_id), None)
        if item is None:
            self._log_event(f"Refused to delete library movie id {movie_id!r} — not part of the "
                             "last library listing.", level="error")
            self.publish_status({})
            return
        if self._dry_run():
            self._log_event(f"[dry_run] Would permanently delete {item['title']!r} from the library.")
            self.publish_status({})
            return
        try:
            self.radarr.delete_movie(item["id"])
        except RadarrError as exc:
            self._log_event(f"Could not delete {item['title']!r} from Radarr: {exc}", level="error")
            self.publish_status({})
            return
        self._log_event(f"Library delete: permanently removed {item['title']!r} ({item['year']}) "
                         "— requested from the Library tab.")
        self.state_data.library_movies = [m for m in self.state_data.library_movies if m["id"] != movie_id]
        self._save_state()
        self._refresh_jellyfin("library delete")
        self.publish_status({})

    def on_library_delete_show(self, event_name, data, kwargs):
        if not self.cfg.tv_enabled:
            return
        if not self.cfg.allow_library_delete:
            self._log_event("Library delete refused — allow_library_delete is not enabled in apps.yaml.",
                             level="error")
            self.publish_status({})
            return
        series_id = (data or {}).get("id")
        item = next((s for s in self.state_data.library_shows if s["id"] == series_id), None)
        if item is None:
            self._log_event(f"Refused to delete library show id {series_id!r} — not part of the "
                             "last library listing.", level="error")
            self.publish_status({})
            return
        if self._dry_run():
            self._log_event(f"[dry_run] Would permanently delete {item['title']!r} from the library.")
            self.publish_status({})
            return
        try:
            self.sonarr.delete_series(item["id"])
        except SonarrError as exc:
            self._log_event(f"Could not delete {item['title']!r} from Sonarr: {exc}", level="error")
            self.publish_status({})
            return
        self._log_event(f"Library delete: permanently removed {item['title']!r} ({item['year']}) "
                         "— requested from the Library tab.")
        self.state_data.library_shows = [s for s in self.state_data.library_shows if s["id"] != series_id]
        self._save_state()
        self._refresh_jellyfin("library delete")
        self.publish_status({})

    # ------------------------------------------------------------------
    # RADARR/SONARR MANAGEMENT: quality profiles, add defaults, per-title
    # profile/monitoring/search (Profiles tab + Library detail panel)
    # ------------------------------------------------------------------

    def _arr(self, app):
        """-> (client, its error class, display name), or None for an
        unknown app name or Sonarr while TV is disabled."""
        if app == "radarr":
            return self.radarr, RadarrError, "Radarr"
        if app == "sonarr" and self.cfg.tv_enabled:
            return self.sonarr, SonarrError, "Sonarr"
        return None

    def _arr_default(self, app, kind):
        """The quality profile name / root folder new adds use: whatever
        was last picked on the Profiles tab (persisted in settings, so
        it survives restarts), else apps.yaml's value. Stored by name,
        not id, to keep apps.yaml's existing semantics."""
        cfg_default = getattr(self.cfg, f"{app}_quality_profile_name" if kind == "profile"
                              else f"{app}_root_folder")
        return self.state_data.settings.get(f"{app}_default_{kind}") or cfg_default

    def _refresh_arr_admin(self):
        if self.missing_secrets:
            return
        for app in ("radarr", "sonarr"):
            arr = self._arr(app)
            if arr is None:
                continue
            client, error, name = arr
            try:
                profiles = client.get_quality_profiles()
                format_id = core_dv.find_format_id(client.get_custom_formats())
                self._arr_admin[app].update({
                    "profiles": [core_arr_profiles.summarize_profile(p) for p in profiles],
                    "root_folders": client.get_root_folders(),
                    "dv": {"format_id": format_id,
                           "blocked_profiles": sum(core_dv.is_blocked(p, format_id) for p in profiles),
                           "total_profiles": len(profiles)},
                })
            except error as exc:
                self._log_event(f"{name} profile/root folder refresh failed: {exc}", level="error")

    def on_refresh_arr_admin(self, event_name, data, kwargs):
        self._refresh_arr_admin()
        self.publish_status({})

    def _known_profile(self, app, profile_id):
        """Reloads once on a miss: right after a restart the startup
        refresh can still be queued behind the duplicate scan, and a
        profile created in Radarr/Sonarr directly isn't known until the
        next refresh either — neither should make a valid click fail."""
        def find():
            return next((p for p in self._arr_admin[app]["profiles"] if p["id"] == profile_id), None)
        if find() is None:
            self._refresh_arr_admin()
        return find()

    def _arr_write(self, description, write, *, error, refresh_library=False):
        """Shared tail of every management action: honours dry run the
        same way request-add does, logs the outcome either way, then
        refreshes whatever the write changed and republishes so the web
        UI's poll picks the result up immediately."""
        if self._dry_run():
            self._log_event(f"Dry run — would have {description}.")
        else:
            try:
                write()
            except error as exc:
                self._log_event(f"Could not {description}: {exc}", level="error")
                self.publish_status({})
                return False
            self._log_event(f"{description[0].upper()}{description[1:]}.")
        if refresh_library:
            self.tick_refresh_library({})
        else:
            self._refresh_arr_admin()
        self.publish_status({})
        return True

    def on_arr_profile_save(self, event_name, data, kwargs):
        data = data or {}
        app, profile_id = data.get("app"), data.get("id")
        arr = self._arr(app)
        if arr is None or self._known_profile(app, profile_id) is None:
            self._log_event(f"Refused profile edit — unknown {app!r} profile {profile_id!r}.", level="error")
            self.publish_status({})
            return
        client, error, name = arr
        try:
            current = client.get_quality_profile(profile_id)
            edited = core_arr_profiles.apply_profile_edit(
                current, name=data.get("name"), upgrade_allowed=bool(data.get("upgrade_allowed")),
                cutoff=data.get("cutoff"), allowed_keys=data.get("allowed") or [])
        except (error, core_arr_profiles.ProfileEditError) as exc:
            self._log_event(f"Could not save {name} profile: {exc}", level="error")
            self.publish_status({})
            return
        saved = self._arr_write(f"saved {name} quality profile {edited['name']!r}",
                                lambda: client.update_quality_profile(edited), error=error)
        # Defaults are stored by name — follow a rename so new adds
        # don't start failing with "no profile named ...".
        if (saved and current["name"] != edited["name"] and not self._dry_run()
                and self._arr_default(app, "profile") == current["name"]):
            self.state_data = core_state.set_setting(
                self.state_data, f"{app}_default_profile", edited["name"])
            self._save_state()
            self.publish_status({})

    def on_arr_profile_clone(self, event_name, data, kwargs):
        data = data or {}
        app, source_id = data.get("app"), data.get("source_id")
        arr = self._arr(app)
        if arr is None or self._known_profile(app, source_id) is None:
            self._log_event(f"Refused profile copy — unknown {app!r} profile {source_id!r}.", level="error")
            self.publish_status({})
            return
        client, error, name = arr
        try:
            cloned = core_arr_profiles.clone_profile(client.get_quality_profile(source_id), data.get("name"))
        except (error, core_arr_profiles.ProfileEditError) as exc:
            self._log_event(f"Could not copy {name} profile: {exc}", level="error")
            self.publish_status({})
            return
        self._arr_write(f"created {name} quality profile {cloned['name']!r}",
                        lambda: client.create_quality_profile(cloned), error=error)

    def on_arr_profile_delete(self, event_name, data, kwargs):
        data = data or {}
        app, profile_id = data.get("app"), data.get("id")
        arr = self._arr(app)
        profile = self._known_profile(app, profile_id) if arr else None
        if profile is None:
            self._log_event(f"Refused profile delete — unknown {app!r} profile {profile_id!r}.", level="error")
            self.publish_status({})
            return
        client, error, name = arr
        if profile["name"] == self._arr_default(app, "profile"):
            self._log_event(f"Won't delete {profile['name']!r} — it's yArr's default {name} profile for "
                             "new adds. Pick a different default first.", level="error")
            self.publish_status({})
            return
        self._arr_write(f"deleted {name} quality profile {profile['name']!r}",
                        lambda: client.delete_quality_profile(profile_id), error=error)

    def on_arr_set_default(self, event_name, data, kwargs):
        data = data or {}
        app = data.get("app")
        arr = self._arr(app)
        if arr is None:
            return
        _, _, name = arr
        if not self._arr_admin[app]["profiles"]:
            self._refresh_arr_admin()  # same startup race as _known_profile
        admin = self._arr_admin[app]
        profile_name, root_folder = data.get("profile"), data.get("root_folder")
        if profile_name is not None:
            if profile_name not in {p["name"] for p in admin["profiles"]}:
                self._log_event(f"Refused — {name} has no quality profile named {profile_name!r}.",
                                 level="error")
            else:
                self.state_data = core_state.set_setting(self.state_data, f"{app}_default_profile",
                                                         profile_name)
                self._log_event(f"New {name} adds will use quality profile {profile_name!r}.")
        if root_folder is not None:
            if root_folder not in {r["path"] for r in admin["root_folders"]}:
                self._log_event(f"Refused — {root_folder!r} isn't a {name} root folder.", level="error")
            else:
                self.state_data = core_state.set_setting(self.state_data, f"{app}_default_root_folder",
                                                         root_folder)
                self._log_event(f"New {name} adds will go to {root_folder!r}.")
        self._save_state()
        self.publish_status({})

    def _library_row(self, app, item_id):
        rows = self.state_data.library_movies if app == "radarr" else self.state_data.library_shows
        return next((r for r in rows if r.get("id") == item_id), None)

    def _validated_library_target(self, data, action):
        """-> (app, row, client, error, name) for a Library-tab action,
        or None (already logged) when the app or id isn't one yArr
        itself last fetched."""
        app, item_id = data.get("app"), data.get("id")
        arr = self._arr(app)
        row = self._library_row(app, item_id) if arr else None
        if row is None:
            self._log_event(f"Refused {action} — {item_id!r} isn't in your {app} library "
                             "(press Refresh Library?).", level="error")
            self.publish_status({})
            return None
        return (app, row) + arr

    def on_library_set_profile(self, event_name, data, kwargs):
        data = data or {}
        target = self._validated_library_target(data, "profile change")
        if target is None:
            return
        app, row, client, error, _ = target
        profile = self._known_profile(app, data.get("profile_id"))
        if profile is None:
            self._log_event(f"Refused profile change — unknown profile {data.get('profile_id')!r}.",
                             level="error")
            self.publish_status({})
            return
        write = (lambda: client.set_movies_quality_profile([row["id"]], profile["id"])) if app == "radarr" \
            else (lambda: client.set_series_quality_profile([row["id"]], profile["id"]))
        self._arr_write(f"switched {row['title']!r} to quality profile {profile['name']!r}",
                        write, error=error, refresh_library=True)

    def on_library_set_monitored(self, event_name, data, kwargs):
        data = data or {}
        target = self._validated_library_target(data, "monitor change")
        if target is None:
            return
        app, row, client, error, _ = target
        monitored = bool(data.get("monitored"))
        write = (lambda: client.set_movies_monitored([row["id"]], monitored)) if app == "radarr" \
            else (lambda: client.set_series_monitored([row["id"]], monitored))
        self._arr_write(f"{'monitored' if monitored else 'unmonitored'} {row['title']!r}",
                        write, error=error, refresh_library=True)

    def on_library_set_season_monitored(self, event_name, data, kwargs):
        data = {**(data or {}), "app": "sonarr"}
        target = self._validated_library_target(data, "season monitor change")
        if target is None:
            return
        _, row, client, error, _ = target
        season = data.get("season_number")
        if season not in {se["season_number"] for se in row.get("seasons") or []}:
            self._log_event(f"Refused — {row['title']!r} has no season {season!r}.", level="error")
            self.publish_status({})
            return
        monitored = bool(data.get("monitored"))
        self._arr_write(f"{'monitored' if monitored else 'unmonitored'} {row['title']!r} season {season}",
                        lambda: client.set_season_monitored(row["id"], season, monitored),
                        error=error, refresh_library=True)

    def on_library_search(self, event_name, data, kwargs):
        data = data or {}
        target = self._validated_library_target(data, "search")
        if target is None:
            return
        app, row, client, error, name = target
        season = data.get("season_number")
        if app == "radarr":
            write, what = (lambda: client.search_movies([row["id"]])), repr(row["title"])
        elif season is not None:
            write, what = (lambda: client.search_season(row["id"], season)), \
                f"{row['title']!r} season {season}"
        else:
            write, what = (lambda: client.search_series(row["id"])), repr(row["title"])
        self._arr_write(f"started a {name} search for {what}", write, error=error)

    def on_search_missing(self, event_name, data, kwargs):
        arr = self._arr((data or {}).get("app"))
        if arr is None:
            return
        client, error, name = arr
        self._arr_write(f"started a {name} search for everything missing", client.search_missing,
                        error=error)

    # Dolby Vision without HDR fallback ("purple picture") — see
    # core/dolby_vision.py for what this is and why it's blocked.

    def _refresh_dv_files(self):
        """Lists library files whose video is Dolby Vision with no
        fallback layer, from Radarr's/Sonarr's own media info. Movies
        come free with the library listing; episodes need one
        /episodefile call per series, so this only runs with the
        library refresh, not after every Profiles-tab action."""
        if self.missing_secrets:
            return
        self._arr_admin["radarr"]["dv_files"] = [
            {"id": m["movie_file_id"], "item_id": m["id"], "title": m["title"],
             "detail": str(m.get("year") or ""), "file_name": m.get("file_name", "")}
            for m in self.state_data.library_movies
            if m.get("movie_file_id") and core_dv.is_dv_without_fallback(m.get("dynamic_range"))]
        if not self.cfg.tv_enabled:
            return
        titles = {s["id"]: s["title"] for s in self.state_data.library_shows}
        try:
            files = self.sonarr.get_episode_files_with_media_info(list(titles))
        except SonarrError as exc:
            self._log_event(f"Dolby Vision file check (Sonarr) failed: {exc}", level="warn")
            return
        self._arr_admin["sonarr"]["dv_files"] = [
            {"id": f["id"], "item_id": f["series_id"], "title": titles.get(f["series_id"], "?"),
             "detail": f"Season {f['season_number']}", "file_name": f["file_name"]}
            for f in files if f.get("id") and core_dv.is_dv_without_fallback(f.get("dynamic_range"))]

    def on_dv_block(self, event_name, data, kwargs):
        """Creates the custom format if missing, then scores it
        BLOCK_SCORE in every quality profile so Radarr/Sonarr reject
        those releases from now on — including as upgrades."""
        arr = self._arr((data or {}).get("app"))
        if arr is None:
            return
        client, error, name = arr

        def write():
            format_id = core_dv.find_format_id(client.get_custom_formats())
            if format_id is None:
                format_id = client.create_custom_format(core_dv.block_custom_format())["id"]
            for profile in client.get_quality_profiles():
                if not core_dv.is_blocked(profile, format_id):
                    client.update_quality_profile(core_dv.with_block_score(profile, format_id))

        if self._arr_write(f"blocked Dolby Vision-without-HDR-fallback releases in every {name} "
                           "quality profile", write, error=error):
            # The rule only stops future grabs — clear out what's
            # already queued too.
            self._cancel_queued_dv(data.get("app"))
            self.publish_status({})

    def _cancel_queued_dv(self, app):
        """Removes every queued release whose title the DV rule matches,
        with blocklist — cancels it in SABnzbd (removeFromClient) and
        stops Radarr/Sonarr from ever grabbing that exact release again,
        then they search for another one (which the rule now filters)."""
        arr = self._arr(app)
        if arr is None:
            return
        client, error, name = arr
        try:
            matches = [q for q in client.get_queue() if core_dv.title_matches(q["title"])]
        except error as exc:
            self._log_event(f"Could not read the {name} queue: {exc}", level="error")
            return
        if not matches:
            self._log_event(f"No Dolby Vision-without-fallback downloads queued in {name}.")
            return
        if self._dry_run():
            self._log_event(f"Dry run — would have cancelled {len(matches)} purple download(s) in {name}.")
            return
        cancelled = []
        for q in matches:
            try:
                client.remove_queue_item(q["id"], blocklist=True)
                cancelled.append(q["title"])
            except error as exc:
                self._log_event(f"Could not cancel {q['title']!r}: {exc}", level="error")
        if cancelled:
            self._log_event(f"Cancelled and blocklisted {len(cancelled)} purple download(s) in {name}: "
                             + "; ".join(cancelled[:10]) + (" …" if len(cancelled) > 10 else ""))

    def on_dv_cancel_queued(self, event_name, data, kwargs):
        apps = [(data or {}).get("app")] if (data or {}).get("app") else ["radarr", "sonarr"]
        for app in apps:
            self._cancel_queued_dv(app)
        self.publish_status({})

    def _dv_replace_write(self, app, client, f):
        if app == "radarr":
            client.delete_movie_file(f["id"])
            client.search_movies([f["item_id"]])
        else:
            client.delete_episode_file_and_search(f["item_id"], f["id"])

    def _dv_replace_ready(self, app):
        """-> (client, error, name) once replacing is safe, else None
        (logged). Replacing before blocking would just let the search
        grab another Dolby Vision copy."""
        arr = self._arr(app)
        if arr is None:
            return None
        dv = self._arr_admin[app].get("dv") or {}
        if not dv.get("total_profiles") or dv.get("blocked_profiles") != dv.get("total_profiles"):
            self._log_event(f"Block Dolby Vision in {arr[2]} first — otherwise the replacement search "
                             "could grab another purple copy.", level="error")
            self.publish_status({})
            return None
        return arr

    def on_dv_replace(self, event_name, data, kwargs):
        data = data or {}
        app = data.get("app")
        arr = self._dv_replace_ready(app)
        if arr is None:
            return
        client, error, name = arr
        f = next((x for x in self._arr_admin[app]["dv_files"] if x["id"] == data.get("file_id")), None)
        if f is None:
            self._log_event(f"Refused — file {data.get('file_id')!r} isn't on the Dolby Vision list.",
                             level="error")
            self.publish_status({})
            return
        if self._arr_write(f"deleted the purple Dolby Vision file for {f['title']!r} {f['detail']} "
                           f"and searched {name} for a replacement",
                           lambda: self._dv_replace_write(app, client, f), error=error):
            self._after_dv_replace(app, [f])

    def on_dv_replace_all(self, event_name, data, kwargs):
        app = (data or {}).get("app")
        arr = self._dv_replace_ready(app)
        if arr is None:
            return
        client, error, name = arr
        files = list(self._arr_admin[app]["dv_files"])
        if not files:
            return
        done = []

        def write():
            for f in files:
                self._dv_replace_write(app, client, f)
                done.append(f)

        self._arr_write(f"deleted {len(files)} purple Dolby Vision file(s) and searched {name} for "
                        "replacements", write, error=error)
        if done:
            self._after_dv_replace(app, done)

    def _after_dv_replace(self, app, replaced):
        if self._dry_run():
            return
        gone = {f["id"] for f in replaced}
        self._arr_admin[app]["dv_files"] = [f for f in self._arr_admin[app]["dv_files"]
                                            if f["id"] not in gone]
        self._refresh_jellyfin("replacing Dolby Vision files")
        self.publish_status({})

    def on_check_paths(self, event_name, data, kwargs):
        """Read-only snapshot of where everything lives — SABnzbd's
        download/complete/category folders, Radarr/Sonarr root folders
        and remote path mappings, Jellyfin's library folders — to spot a
        download folder sitting inside a folder Jellyfin scans (the
        cause of "UNPACK ..." entries appearing in Jellyfin)."""
        report, errors = {}, []
        for key, fetch, error in (
                ("sabnzbd", lambda: self.sabnzbd.get_folder_config() if self.sabnzbd else None, SABnzbdError),
                ("jellyfin", self.jellyfin.get_library_folders, JellyfinError),
                ("radarr_roots", self.radarr.get_root_folders, RadarrError),
                ("radarr_mappings", self.radarr.get_remote_path_mappings, RadarrError),
                ("sonarr_roots", lambda: self.sonarr.get_root_folders() if self.sonarr else None, SonarrError),
                ("sonarr_mappings", lambda: self.sonarr.get_remote_path_mappings() if self.sonarr else None,
                 SonarrError)):
            try:
                report[key] = fetch()
            except (error, OSError) as exc:
                errors.append(f"{key}: {exc}")
        report["errors"] = errors
        report["checked_at"] = datetime.now(timezone.utc).isoformat()
        self._paths_report = report
        self._log_event("Checked download/library folder layout" + (f" ({len(errors)} error(s))" if errors else "") + ".",
                         level="warn" if errors else "info")
        self.publish_status({})

    def on_sabnzbd_set_complete_dir(self, event_name, data, kwargs):
        """Moves SABnzbd's completed-download folder, refusing anything
        that overlaps a Radarr/Sonarr library root (checked against
        their live root folders, not a cached list)."""
        if not self.sabnzbd:
            return
        try:
            roots = [r["path"] for r in self.radarr.get_root_folders()]
            if self.sonarr:
                roots += [r["path"] for r in self.sonarr.get_root_folders()]
            path = core_paths.validate_complete_dir((data or {}).get("path"), roots)
        except (RadarrError, SonarrError, ValueError) as exc:
            self._log_event(f"Refused to move SABnzbd's completed folder: {exc}", level="error")
            self.publish_status({})
            return
        if self._dry_run():
            self._log_event(f"Dry run — would have moved SABnzbd's completed folder to {path!r}.")
        else:
            try:
                self.sabnzbd.set_complete_dir(path)
            except SABnzbdError as exc:
                self._log_event(f"Could not move SABnzbd's completed folder: {exc}", level="error")
                self.publish_status({})
                return
            self._log_event(f"SABnzbd now finishes downloads in {path!r}, outside the library — "
                             "Radarr/Sonarr move them in on import.")
        self.on_check_paths(None, None, None)

    # ------------------------------------------------------------------
    # SABNZBD: monitoring + global pause/resume
    # ------------------------------------------------------------------

    def _sabnzbd_control(self, action, call):
        try:
            call()
        except SABnzbdError as exc:
            self._log_event(f"Could not {action} SABnzbd: {exc}", level="error")
        else:
            self._log_event(f"SABnzbd {'paused' if action == 'pause' else 'resumed'} from yArr.")
        self.tick_sabnzbd_status({})
        self.publish_status({})

    def on_sabnzbd_pause(self, event_name, data, kwargs):
        self._sabnzbd_control("pause", self.sabnzbd.pause)

    def on_sabnzbd_resume(self, event_name, data, kwargs):
        self._sabnzbd_control("resume", self.sabnzbd.resume)


    def tick_sabnzbd_status(self, kwargs):
        try:
            queue = self.sabnzbd.get_queue()
        except SABnzbdError as exc:
            self.error(f"SABnzbd queue fetch failed: {exc}")
            return
        self.set_state("sensor.yarr_sabnzbd_status", state=queue["status"], attributes={
            "speed_kbps": queue["speed_kbps"],
            "size_left": queue["size_left"],
            "eta": queue["eta"],
            "paused": queue["paused"],
            "queue_count": len(queue["items"]),
            "items": queue["items"][:10],
        })

    # ------------------------------------------------------------------
    # AUDIOBOOKS (LazyLibrarian) — opt-in, only wired up when configured
    # ------------------------------------------------------------------

    def tick_prowlarr(self, kwargs):
        try:
            indexers = self.prowlarr.get_indexers()
        except ProwlarrError as exc:
            self.error(f"Prowlarr fetch failed: {exc}")
            return
        self.set_state("sensor.yarr_prowlarr", state=sum(1 for i in indexers if i["enabled"]),
                       attributes={"indexers": indexers, "synced_at": datetime.now(timezone.utc).isoformat()})

    def tick_audiobooks(self, kwargs):
        try:
            books = self.lazylibrarian.get_audiobooks()
        except LazyLibrarianError as exc:
            self.error(f"LazyLibrarian fetch failed: {exc}")
            return
        order = {"downloading": 0, "wanted": 1, "failed": 2, "have": 3}
        books.sort(key=lambda b: (order.get(b["status"], 4), b["author"].lower(), b["title"].lower()))
        counts = {}
        for b in books:
            counts[b["status"]] = counts.get(b["status"], 0) + 1
        self.set_state("sensor.yarr_audiobooks", state=len(books), attributes={
            "counts": counts,
            "items": books[:400],
            "results": self._audiobook_results[:30],
            "query": self._audiobook_query,
        })

    def on_audiobook_find(self, event_name, data, kwargs):
        query = str((data or {}).get("query") or "").strip()[:120]
        if not query:
            return
        try:
            self._audiobook_results = self.lazylibrarian.find_book(query)
        except LazyLibrarianError as exc:
            self._log_event(f"Audiobook lookup for {query!r} failed: {exc}", level="error")
            return
        self._audiobook_query = query
        self._log_event(f"Audiobook lookup {query!r}: {len(self._audiobook_results)} result(s).")
        self.tick_audiobooks({})

    def on_audiobook_want(self, event_name, data, kwargs):
        book_id = str((data or {}).get("book_id") or "")
        hit = next((r for r in self._audiobook_results if r["book_id"] == book_id), None)
        if hit is None:
            self._log_event(f"Refused: {book_id!r} isn't in the last audiobook lookup.", level="error")
            return
        try:
            self.lazylibrarian.want_audiobook(book_id)
        except LazyLibrarianError as exc:
            self._log_event(f"Could not request audiobook {hit['title']!r}: {exc}", level="error")
            return
        self._log_event(f"Requested audiobook {hit['title']!r} by {hit['author']}; searching now.")
        self.tick_audiobooks({})

    def on_audiobook_search_wanted(self, event_name, data, kwargs):
        try:
            self.lazylibrarian.search_wanted()
        except LazyLibrarianError as exc:
            self._log_event(f"Audiobook search failed: {exc}", level="error")
            return
        self._log_event("Searching for every wanted audiobook.")

    # ------------------------------------------------------------------
    # STATUS
    # ------------------------------------------------------------------

    @staticmethod
    def _film_status(film):
        if film.pending_deletion and not film.pending_deletion.keep_requested:
            return "deleting_soon"
        if film.watched:
            return "watched"
        return "pending_watch"

    def _recent_suggested(self, suggested_dict, limit=8):
        rows = sorted(suggested_dict.values(), key=lambda f: f.suggested_at, reverse=True)
        return [{"title": f.title, "year": f.year, "decision": f.decision} for f in rows[:limit]]

    @staticmethod
    def _blocked_rows(blocked_dict):
        rows = [{"id": int(k), "title": v["title"], "year": v["year"], "blocked_at": v["blocked_at"]}
                for k, v in blocked_dict.items()]
        return sorted(rows, key=lambda r: r["blocked_at"], reverse=True)

    def _surprise_rows(self, surprises_dict, id_field="tmdb_id"):
        rows = sorted(surprises_dict.values(), key=lambda f: f.added_at, reverse=True)
        out = []
        for f in rows:
            row = {"id": getattr(f, id_field), "title": f.title, "year": f.year,
                   "status": self._film_status(f)}
            if f.pending_deletion:
                row["delete_at"] = f.pending_deletion.delete_at
            out.append(row)
        return out

    @staticmethod
    def _pending_row(pending):
        if pending is None:
            return None
        return {"title": pending.title, "year": pending.year, "rating": pending.rating,
                "genres": pending.genres}

    def _tool_links(self):
        """Header links to each tool's own web UI — the same URLs yArr
        talks to, minus any user:password@ in them (never published to
        an HA attribute). Only as reachable from the browser as they are
        from yArr: a container-internal hostname won't open."""
        links = []
        for name, url, on in (("Radarr", self.cfg.radarr_url, True),
                              ("Sonarr", self.cfg.sonarr_url, self.cfg.tv_enabled),
                              ("SABnzbd", self.cfg.sabnzbd_url, self.cfg.sabnzbd_enabled),
                              ("Jellyfin", self.cfg.jellyfin_url, True),
                              ("Prowlarr", self.cfg.prowlarr_url, self.cfg.prowlarr_enabled),
                              ("LazyLibrarian", self.cfg.lazylibrarian_url, self.cfg.audiobooks_enabled),
                              ("Audiobookshelf", self.cfg.audiobookshelf_url, bool(self.cfg.audiobookshelf_url))):
            parts = urllib.parse.urlsplit(url or "")
            if on and parts.scheme in ("http", "https") and parts.hostname:
                netloc = parts.hostname + (f":{parts.port}" if parts.port else "")
                links.append({"name": name, "url": urllib.parse.urlunsplit(
                    (parts.scheme, netloc, parts.path, "", ""))})
        return links

    def publish_status(self, kwargs):
        attrs = {
            "tool_links": self._tool_links(),
            "suggested_count": len(self.state_data.suggested),
            "surprise_count": len(self.state_data.surprises),
            "next_surprise_at": self.state_data.next_surprise_at,
            "missing_secrets": self.missing_secrets,
            "tv_enabled": self.cfg.tv_enabled,
            "sabnzbd_enabled": self.cfg.sabnzbd_enabled,
            "audiobooks_enabled": self.cfg.audiobooks_enabled,
            "prowlarr_enabled": self.cfg.prowlarr_enabled,
            "media_scan_enabled": self.cfg.media_scan_enabled,
            "excluded_genres": self._excluded_genres(),
            "effective_genres": self._effective_genres(),
            "learned_genres": self.state_data.learned_genres,
            "recent_suggested": self._recent_suggested(self.state_data.suggested),
            "surprises": self._surprise_rows(self.state_data.surprises, id_field="tmdb_id"),
            "pending_surprise": self._pending_row(self.state_data.pending_surprise),
            "blocked_movies": self._blocked_rows(self.state_data.blocked_movies),
            "log": list(reversed(self.state_data.event_log[-30:])),
            # Library tab — always published (not gated on an opt-in
            # feature flag like the sections below), since browsing and
            # searching are core functionality once shipped. Capped
            # generously (not the [:50] used for duplicate/junk lists,
            # which would be useless for a real library) as a hard
            # ceiling against unbounded HA attribute payload size.
            "library_movies": self.state_data.library_movies[:2000],
            "library_movie_count": len(self.state_data.library_movies),
            "library_synced_at": self.state_data.library_synced_at,
            "last_search_query": self.state_data.last_search_query,
            "last_search_media_type": self.state_data.last_search_media_type,
            "last_search_results": self.state_data.last_search_results,
            "last_search_at": self.state_data.last_search_at,
            "allow_library_delete": self.cfg.allow_library_delete,
            "cleared_stuck_downloads": self.state_data.cleared_stuck_downloads[:10],
            "calendar_entries": self.state_data.calendar_entries[:1000],
            "calendar_synced_at": self.state_data.calendar_synced_at,
        }
        if self.cfg.tv_enabled:
            attrs.update({
                "suggested_shows_count": len(self.state_data.suggested_shows),
                "surprise_shows_count": len(self.state_data.surprises_shows),
                "next_tv_surprise_at": self.state_data.next_tv_surprise_at,
                "effective_tv_genres": self._effective_tv_genres(),
                "learned_tv_genres": self.state_data.learned_tv_genres,
                "recent_suggested_shows": self._recent_suggested(self.state_data.suggested_shows),
                "surprise_shows": self._surprise_rows(self.state_data.surprises_shows, id_field="tvdb_id"),
                "pending_tv_surprise": self._pending_row(self.state_data.pending_tv_surprise),
                "blocked_shows": self._blocked_rows(self.state_data.blocked_shows),
                "library_shows": self.state_data.library_shows[:2000],
                "library_show_count": len(self.state_data.library_shows),
                "bogus_shows": core_library.find_bogus_series(self.state_data.library_shows),
                "cleared_stuck_downloads_shows": self.state_data.cleared_stuck_downloads_shows[:10],
            })
        if self.cfg.media_scan_enabled:
            attrs.update({
                "duplicate_groups": self.state_data.duplicate_groups[:50],
                "duplicate_group_count": len(self.state_data.duplicate_groups),
                "duplicate_wasted_bytes": core_dupes.wasted_bytes(
                    [g for g in self.state_data.duplicate_groups if g]),
                "duplicate_scan_at": self.state_data.duplicate_scan_at,
                "duplicate_deletable_count": self.state_data.duplicate_deletable_count,
                "duplicate_deletable_bytes": self.state_data.duplicate_deletable_bytes,
                "junk_entries": self.state_data.junk_entries[:50],
                "junk_count": len(self.state_data.junk_entries),
                "junk_bytes": sum(e["size"] for e in self.state_data.junk_entries),
                "junk_scan_at": self.state_data.junk_scan_at,
                "stranded_unpacks": self._stranded_unpacks[:100],
                "disk_used_pct": self.state_data.disk_used_pct,
                "disk_free_gb": self.state_data.disk_free_gb,
                "cycle_check_at": self.state_data.cycle_check_at,
                "low_space_threshold_pct": self.cfg.low_space_threshold_pct,
                "cycle_candidates_movies": self.state_data.cycle_candidates_movies,
                "cycle_candidates_shows": self.state_data.cycle_candidates_shows,
            })
        self.set_state("sensor.yarr_status",
                        state="Not Configured" if self.missing_secrets else "OK",
                        attributes=attrs)
        # Separate sensor so profile data (dozens of qualities per
        # profile) doesn't bloat sensor.yarr_status's already-large
        # attribute payload.
        admin_attrs = {}
        for app in ("radarr", "sonarr"):
            if self._arr(app) is None:
                continue
            admin_attrs[app] = {**self._arr_admin[app],
                                "default_profile": self._arr_default(app, "profile"),
                                "default_root_folder": self._arr_default(app, "root_folder")}
        admin_attrs["paths"] = self._paths_report
        self.set_state("sensor.yarr_arr_admin", state="OK", attributes=admin_attrs)
        self.set_state("sensor.yarr_heartbeat", state=datetime.now(timezone.utc).isoformat())
