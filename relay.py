#!/usr/bin/env python3
"""
Signal Media Relay
==================

Receives webhooks from Sonarr, Radarr and/or Jellyfin and announces new movies
and episodes in a Signal group (or to a phone number). Messages are sent through
signal-cli-rest-api (bbernhard/signal-cli-rest-api).

Endpoints (POST, JSON or form data):
    /sonarr    Sonarr  -> Settings > Connect > Webhook
    /radarr    Radarr  -> Settings > Connect > Webhook
    /jellyfin  Jellyfin Webhook plugin ("Generic" or "Generic Form", template see README)
    /health    GET, status check

Auth (any one of):
    - Basic Auth, password = RELAY_TOKEN (Sonarr/Radarr: username/password fields)
    - Header "X-Relay-Token: <RELAY_TOKEN>" (Jellyfin: header in the webhook plugin)
    - ?token=<RELAY_TOKEN> in the URL (fallback, may end up in other people's logs)

Optional (REQUESTS_ENABLED=true): listens on the signal-cli-rest-api WebSocket and
handles "!request <title>" from the group (or via direct message from group members):
searches Radarr/Sonarr, adds the title and replies. Bot language: BOT_LANGUAGE=en|de.

Python standard library only, no dependencies.
"""

from __future__ import annotations

__version__ = "0.12.0"

import base64
import datetime
import binascii
import difflib
import hashlib
import hmac
import html
import json
import logging
import os
import queue
import re
import signal
import socket
import ssl
import struct
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name, "").strip()
    return value if value else default


def _env_bool(name: str, default: bool) -> bool:
    value = _env(name)
    if value is None:
        return default
    return value.lower() in ("1", "true", "yes", "ja", "on")


def _env_int(name: str, default: int) -> int:
    value = _env(name)
    try:
        return int(value) if value is not None else default
    except ValueError:
        sys.exit(f"Configuration error: {name} must be a number (is: {value!r})")


SIGNAL_API_URL = (_env("SIGNAL_API_URL", "http://signal-api:8080") or "").rstrip("/")
SIGNAL_NUMBER = _env("SIGNAL_NUMBER")
SIGNAL_RECIPIENT = _env("SIGNAL_RECIPIENT")
# Optional second group for !request – announcements keep going to SIGNAL_RECIPIENT
REQUEST_GROUP = _env("REQUEST_GROUP") or SIGNAL_RECIPIENT
SEPARATE_REQUEST_GROUP = REQUEST_GROUP != SIGNAL_RECIPIENT
RELAY_TOKEN = _env("RELAY_TOKEN", "")
LISTEN_HOST = _env("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = _env_int("LISTEN_PORT", 8090)
BOT_LANGUAGE = (_env("BOT_LANGUAGE", "en") or "en").lower()
AGGREGATE_SECONDS = _env_int("AGGREGATE_SECONDS", 60)        # quiet time: post after N s without a new episode
# Announce a show/movie only when Sonarr/Radarr has nothing left for it in the download queue
ANNOUNCE_WAIT_FOR_QUEUE = _env_bool("ANNOUNCE_WAIT_FOR_QUEUE", True)
ANNOUNCE_MAX_WAIT_SECONDS = _env_int("ANNOUNCE_MAX_WAIT_SECONDS", 6 * 3600)   # post anyway after this long
QUEUE_RECHECK_SECONDS = _env_int("QUEUE_RECHECK_SECONDS", 120)              # how often to ask the queue again
DEDUPE_HOURS = _env_int("DEDUPE_HOURS", 24)
MAX_EPISODES_LISTED = _env_int("MAX_EPISODES_LISTED", 10)
OVERVIEW_MAX_CHARS = _env_int("OVERVIEW_MAX_CHARS", 350)
DISPLAY_MOVIE_PLOT = _env_bool("DISPLAY_MOVIE_PLOT", True) and OVERVIEW_MAX_CHARS > 0   # plot under movies
ANNOUNCE_UPGRADES = _env_bool("ANNOUNCE_UPGRADES", False)
ANNOUNCE_TESTS = _env_bool("ANNOUNCE_TESTS", False)
SEND_POSTERS = _env_bool("SEND_POSTERS", True)
JELLYFIN_URL = (_env("JELLYFIN_URL", "") or "").rstrip("/")
JELLYFIN_API_KEY = _env("JELLYFIN_API_KEY", "")
LOG_LEVEL = (_env("LOG_LEVEL", "INFO") or "INFO").upper()
ALLOW_INSECURE_NO_TOKEN = _env_bool("ALLOW_INSECURE_NO_TOKEN", False)
# Posters are only downloaded from these hosts (incl. subdomains); JELLYFIN_URL is added automatically.
POSTER_ALLOWED_HOSTS = {
    h.strip().lower().lstrip(".")
    for h in (_env("POSTER_ALLOWED_HOSTS", "artworks.thetvdb.com,image.tmdb.org,assets.fanart.tv") or "").split(",")
    if h.strip()
}
if JELLYFIN_URL:
    _jf_host = urllib.parse.urlsplit(JELLYFIN_URL).hostname
    if _jf_host:
        POSTER_ALLOWED_HOSTS.add(_jf_host.lower())

MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_POSTER_BYTES = 8 * 1024 * 1024
MAX_FIELD_CHARS = 300
MAX_OUTBOX = 500
REQUEST_TIMEOUT_SECONDS = 15

# --- !request feature (requests from the Signal group to Radarr/Sonarr) -------
REQUESTS_ENABLED = _env_bool("REQUESTS_ENABLED", False)
RADARR_URL = (_env("RADARR_URL", "") or "").rstrip("/")
RADARR_API_KEY = _env("RADARR_API_KEY", "")
RADARR_QUALITY_PROFILE = _env("RADARR_QUALITY_PROFILE", "")      # name or ID, empty = first profile
RADARR_ROOT_FOLDER = _env("RADARR_ROOT_FOLDER", "")              # path, empty = first root folder
RADARR_MINIMUM_AVAILABILITY = _env("RADARR_MINIMUM_AVAILABILITY", "released")
SONARR_URL = (_env("SONARR_URL", "") or "").rstrip("/")
SONARR_API_KEY = _env("SONARR_API_KEY", "")
SONARR_QUALITY_PROFILE = _env("SONARR_QUALITY_PROFILE", "")
SONARR_ROOT_FOLDER = _env("SONARR_ROOT_FOLDER", "")
SONARR_MONITOR = _env("SONARR_MONITOR", "all")                   # all, future, missing, firstSeason, ...
REQUEST_LIMIT_PER_DAY = _env_int("REQUEST_LIMIT_PER_DAY", 5)     # titles per person / 24 h, 0 = unlimited
REQUEST_VIA_DM = _env_bool("REQUEST_VIA_DM", True)               # accept direct messages from group members
REQUEST_ALLOWED_SENDERS = {                                       # empty = all group members
    s.strip() for s in (_env("REQUEST_ALLOWED_SENDERS", "") or "").split(",") if s.strip()
}
REQUEST_ADMINS = {                                                # may grab releases the profile rejects, no limit
    s.strip() for s in (_env("REQUEST_ADMINS", "") or "").split(",") if s.strip()
}
RELEASES_SHOWN = _env_int("RELEASES_SHOWN", 8)                    # releases per page of a list ("!more" shows the next page)
RELEASE_SEARCH_TIMEOUT = _env_int("RELEASE_SEARCH_TIMEOUT", 180)  # seconds for the indexer search
REQUEST_MAX_AGE_SECONDS = 3600      # ignore older commands (e.g. delivered late after downtime)
# how long a result/release list is valid; an unpicked release list then removes the title again
SELECTION_TTL_SECONDS = max(_env_int("SELECTION_TTL_SECONDS", 600), 2)
SELECTION_CHECK_SECONDS = max(1, min(15, SELECTION_TTL_SECONDS // 4))
MAX_RELEASES_KEPT = 200             # releases kept per list for "!more" (indexers can return hundreds)
# Radarr/Sonarr (or their metadata server) down while adding: "!request 1" retries the request in the background
REQUEST_RETRY_INTERVAL = _env_int("REQUEST_RETRY_INTERVAL", 300)   # seconds between attempts
REQUEST_RETRY_WINDOW = _env_int("REQUEST_RETRY_WINDOW", 86400)     # give up after this many seconds
MAX_RETRY_REQUESTS = 50
COMMANDS_PER_MINUTE = _env_int("REQUEST_COMMANDS_PER_MINUTE", 6)   # spam brake per person
# Signal unreachable: failed messages go to a "retry later" list instead of being dropped
SIGNAL_RETRY_INTERVAL = _env_int("SIGNAL_RETRY_INTERVAL", 60)      # seconds between retries
SIGNAL_RETRY_WINDOW = _env_int("SIGNAL_RETRY_WINDOW", 900)         # give up after this many seconds
MAX_RETRY_MESSAGES = 50
HEALTH_GRACE_SECONDS = _env_int("HEALTH_GRACE_SECONDS", 120)   # /health: unhealthy after this long without Signal
MAX_WS_MESSAGE_BYTES = 4 * 1024 * 1024
MAX_ARR_RESPONSE_BYTES = 16 * 1024 * 1024

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)-7s %(message)s",
)
log = logging.getLogger("relay")


# --------------------------------------------------------------------------- #
# Bot texts (BOT_LANGUAGE=en|de)
# --------------------------------------------------------------------------- #

MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        # announcements
        "new_movie": "🎬 **New movie:** {title}",
        "quality": "Quality: {quality}",
        "requested_by": "🙋 Requested by {name}",
        "new_episode": "New episode",
        "new_episodes": "{count} new episodes",
        "season": "Season {n}",
        "seasons_list": "Seasons {numbers}",
        "specials": "Specials",
        "more_episodes": "… and {count} more",
        "test_ok": "✅ Connection test from {source} successful.",
        "unknown_movie": "Unknown movie",
        "unknown_series": "Unknown show",
        # help / general
        "usage": ("ℹ️ **How to request something:**\n"
                  "!request <title> – movie or show; the bot shows the matching releases\n"
                  "!grab <no.> – download a release from the list (nothing is downloaded before)\n"
                  "!more – next releases of the list\n"
                  "No matching release yet? Then it is downloaded automatically once one is available.\n"
                  "Shows: whole seasons only – the bot asks which season (0 = all, A = all with the best release) "
                  "or directly: “!request Example Show s2”\n"
                  "!request movie <title> / !request show <title> – movies only / shows only\n"
                  "Tip: add the year, e.g. “!request Example Movie 2021”\n"
                  "\n"
                  "**More:**\n"
                  "!releases <title> – release list only (shows: “!releases <title> s2”)\n"
                  "!releases – list for the title you picked last\n"
                  "!release <release name> – download exactly this release (also single episodes)\n"
                  "\n"
                  "Tip: you can also reply to a bot list with just the number (as a quote).\n"
                  "!id – sends you your Signal ID privately (for admin settings)"),
        "someone": "someone",
        "here": "here",
        "in_group": "in the group",
        "in_announce_group": "in the announcement group",
        "slow_down": "🐢 Too many commands at once – please wait a minute.",
        "internal_error": "⚠️ Something went wrong internally – please try again later.",
        "not_allowed": "⛔ You are not allowed to make requests.",
        "id_header": "🆔 **Your Signal IDs** (for REQUEST_ADMINS / REQUEST_ALLOWED_SENDERS):",
        "id_number": "Number: {value}",
        "id_uuid": "UUID: {value}",
        "id_sent": "📬 I sent you your ID privately.",
        # searching titles
        "list_expired": "⌛ Your result list has expired – please search again.",
        "title_missing": "❓ Please give a title, e.g. “{action} Example Movie”.",
        "movies": "Movies",
        "shows": "Shows",
        "cannot_request": "⚠️ {kind} can't be requested here.",
        "cannot_request_media": "⚠️ Movies/shows can't be requested here.",
        "nothing_found": "🔍 Nothing found for “{query}”.",
        "tip_release": "Tip: for a release name use “!release {query}”.",
        "results": "🔍 **Results for “{query}”:**",
        "already_there": " – already there",
        "reply_with": "Reply with “{action} <no.>{hint}” (valid for {minutes} min)",
        "limit": "⛔ You already requested {count} titles in the last 24 hours (limit {limit}). Please try again later.",
        "seasons_count_1": "1 season",
        "seasons_count": "{count} seasons",
        # shows / seasons
        "which_season_q": "📺 **{label}** – which season?",
        "all_seasons_item": "0. All seasons",
        "auto_seasons_item": "A. All seasons automatically – the release with the most points for each",
        "auto_reply": " – for A: “!request A”",
        "season_item": "{n}. Season {n}",
        "episodes_count": " ({count} episodes)",
        "season_available": " ✔️ available",
        "season_requested": " ⏳ requested",
        "season_list_expired": "⌛ The season choice has expired – please send “!request <title>” again.",
        "what_all": "all seasons",
        "what_one": "season {n}",
        "what_many": "seasons {numbers}",
        "season_complete": "{label} – {what} is already complete 🍿",
        "already_in_arr": "{label} is already in {arr} 📚",
        "no_such_season": "❓ {label} has no season {season}. Available: {known}.",
        "series_later": ("✅ **Requested:** {label}\nNo season is out yet – Sonarr downloads the episodes as they air; "
                         "they will be announced {where}."),
        "none": "none",
        # movies
        "movie_available": "{label} is already available 🍿",
        "movie_searching": "{label} has already been requested and is being searched ⏳{hint}",
        "release_hint": "\n📅 Not out for download yet{when} – it will be downloaded automatically once available.",
        "release_hint_when": " (expected from {date})",
        # releases
        "which_title": "❓ Which title? E.g. “!releases Example Movie 2021” or “!releases Example Show s2”.",
        "which_season": "❓ Which season of {label}? E.g. “!releases s1”.{known}",
        "available_seasons": " Available: {numbers}.",
        "searching_releases": "🔎 Searching releases for {what} at the indexers … (may take up to a minute)",
        "season_suffix": " – Season {n}",
        "not_found_in_arr": "⚠️ {label} can't be found in {arr}.",
        "no_releases": "📭 No matching releases found for {label}{extra}.",
        "no_releases_hidden": " ({count} don't match the quality profile – only an admin may grab those)",
        "releases_header": "📦 **Releases for {label}**{season}:",
        "grab_hint": "Reply with “!grab <no.>” (valid for {minutes} min)",
        "pick_hint": "ℹ️ Nothing is downloaded until you pick a release.",
        "auto_later": ("📭 No matching release for {what} right now{extra}.\n✅ {arr} will download it automatically "
                       "as soon as one is available – it will be announced {where}.{hint}"),
        "pick_expired": "⌛ No release picked for {what} – nothing will be downloaded.",
        "pick_expired_removed": " {label} was removed from {arr} again.",
        "pick_restart": "🔄 The bot is restarting – your release list for {what} is closed, nothing was downloaded.",
        "more_hint": "\n➡️ {count} more: “!more”",
        "page_range": " ({first}–{last} of {total})",
        "no_more_releases": "📭 That was all – the list has {count} releases. Reply with “!grab <no.>”.",
        "score": "{quality} ({score} pts)",
        "score_only": "{score} pts",
        "seeds": "{count} seeds",
        "rejected_default": "rejected by the profile",
        "grab_usage": "❓ Usage: “!grab <no.>” – the number from your last “!releases” list.",
        "no_release_list": "❓ You have no open release list – use “!releases <title>” first.",
        "release_list_expired": "⌛ Your release list has expired – please run “!releases” again.",
        "pick_range": "❓ Please pick a number from 1 to {count}.",
        "admin_only": "⛔ “{title}” doesn't match the quality profile ({reason}). Only an admin may download it.",
        "not_in_cache": "⌛ The release is no longer in {arr}'s cache – please run “!releases” again.",
        "downloading": "⬇️ **Downloading:** {title}\nfor {label} – it will be announced {where} once it's done.{override}",
        "admin_override": "\n⚠️ Admin override: doesn't actually match the profile.",
        "release_usage": ("❓ Usage: “!release <exact release name>”, "
                          "e.g. “!release Example.Movie.2024.2160p.WEB-DL.DDP5.1-GROUP”."),
        "season_missing_in_name": ("❓ The release name has no season (e.g. S02). For anime with absolute episode "
                                   "numbers please use “!releases <title> s<season>”."),
        "cannot_read_name": "❓ I couldn't read the release name – is it spelled correctly?",
        "no_title_for": "🔍 I can't find a movie/show for “{title}”{year} in {arr}.",
        "searching_release": "🔎 Searching “{name}” at the indexers … (may take a while)",
        "similar_releases": "🔍 “{name}” doesn't exist like that – similar releases for {label}:",
        "release_not_found": "🔍 The indexers don't have “{name}” (any more){checked}.",
        "checked": " (checked: {titles})",
        "episodes_downloading": ("⬇️ **Downloading:** {episodes} from “{group}” for {label}\n"
                                 "There is no season pack – these are the single episodes of the same release. "
                                 "They will be announced {where} once they're done."),
        "episodes_missing": "\n🔍 Not at the indexers: {episodes}",
        "episodes_rejected": "\n⛔ Don't match the quality profile (or already there), not downloaded: {episodes}",
        "episodes_failed": "\n⚠️ Could not be downloaded: {episodes}",
        "episodes_unaired": "\n📅 Not out yet: {episodes} – Sonarr downloads them once they air.",
        "fill_q": ("📭 Episodes of {label} that are already out are still missing: {episodes}\n"
                   "Download them from other releases?"),
        "fill_items": ("0. Don't download\n1. Manually – one release list per episode\n"
                       "2. Automatically – for each episode the release with the most points"),
        "fill_expired": "⌛ The question about the missing episodes has expired.",
        "fill_declined": "👍 OK, the missing episodes of {label} are not downloaded from other releases.",
        "fill_searching": "🔎 Searching {episodes} one by one at the indexers … (may take a while)",
        "fill_done": "⬇️ **Downloading:** {label}\n{lines}\nThey will be announced {where} once they're done.",
        "fill_none": ("📭 No matching release right now for {episodes} of {label} – Sonarr downloads them "
                      "automatically once one shows up."),
        "episode_suffix": " – {episode}",
        "episodes_none_approved": ("⛔ “{group}” has no season pack for {label}, and its single episodes don't match "
                                   "the quality profile (or are already there): {episodes}"),
        # Radarr/Sonarr errors
        "arr_forbidden": "⚠️ {arr} denies access (wrong API key?) – please tell an admin.",
        "arr_error": "⚠️ {arr} reports an error: {reason}",
        "arr_unreachable": "⚠️ {arr} is not reachable right now. Please try again later.",
        "arr_metadata_down": ("⚠️ {arr} can't load the title data right now – {arr}'s metadata server (Servarr) "
                              "isn't answering. That's an outage at the {arr} project, not on our side."),
        "arr_timeout": ("⚠️ {arr} isn't answering in time – usually its metadata server (Servarr) "
                        "has an outage then."),
        # Radarr/Sonarr down while adding: retry later?
        "retry_choice": ("\n\n0. Cancel the request\n"
                         "1. Request it automatically as soon as {arr} works again – {arr} then downloads "
                         "the best release of the quality profile by itself"),
        "retry_cancelled": "👍 Okay, the request for {label} is cancelled.",
        "retry_queued": ("⏳ Got it: I'll try to request {label} every {every} (for up to {duration}) "
                         "and tell you here once it worked."),
        "search_retry_choice": ("\n\n0. Cancel the request\n"
                                "1. Search again automatically as soon as {arr} works again – a clear match is "
                                "requested right away ({arr} then downloads the best release of the quality "
                                "profile by itself), otherwise you get the list"),
        "search_queued": ("⏳ Got it: I'll search for {label} again every {every} (for up to {duration}) "
                          "and tell you here."),
        "search_back": "✅ {arr} works again.",
        "query_label": "“{query}”",
        "duration_h": "{n} h",
        "duration_min": "{n} min",
        "duration_s": "{n} s",
        "retry_waiting": "⏳ {label} is already waiting – I'll tell you once it worked.",
        "retry_too_many": "⛔ You already have {limit} requests waiting – please wait until they are through.",
        "retry_full": "⚠️ Too many requests are waiting already – please try “!request <title>” again later.",
        "retry_offer_expired": "⌛ The choice has expired – please send “!request <title>” again.",
        "retry_done": ("✅ **Requested:** {label}\n{arr} works again and downloads the best release of the "
                       "quality profile as soon as one is available – it will be announced {where}.{hint}"),
        "retry_failed": "⚠️ {label} couldn't be requested after all:",
        "retry_gave_up": ("⌛ {arr} didn't work for {duration} – the request for {label} is cancelled. "
                          "Please try “!request <title>” again later."),
        "retry_restart": ("🔄 The bot is restarting – the waiting request for {label} is cancelled. "
                          "Please send “!request <title>” again afterwards."),
        "arr_too_much": "⚠️ {arr} returned too much data.",
        "arr_unexpected": "⚠️ {arr} answered unexpectedly – please tell an admin.",
        "arr_misconfigured": "⚠️ {arr} is not set up correctly – please tell an admin.",
    },
    "de": {
        "new_movie": "🎬 **Neuer Film:** {title}",
        "quality": "Qualität: {quality}",
        "requested_by": "🙋 Angefragt von {name}",
        "new_episode": "Neue Folge",
        "new_episodes": "{count} neue Folgen",
        "season": "Staffel {n}",
        "seasons_list": "Staffeln {numbers}",
        "specials": "Specials",
        "more_episodes": "… und {count} weitere",
        "test_ok": "✅ Verbindungstest von {source} erfolgreich.",
        "unknown_movie": "Unbekannter Film",
        "unknown_series": "Unbekannte Serie",
        "usage": ("ℹ️ **So fragst du etwas an:**\n"
                  "!request <Titel> – Film oder Serie; der Bot zeigt die passenden Releases\n"
                  "!grab <Nr> – Release aus der Liste laden (vorher wird nichts geladen)\n"
                  "!mehr – weitere Releases der Liste\n"
                  "Noch kein passendes Release? Dann wird automatisch geladen, sobald eins verfügbar ist.\n"
                  "Serien: nur ganze Staffeln – der Bot fragt nach der Staffel (0 = alle, A = alle mit dem besten Release) "
                  "oder direkt: „!request Beispielserie s2“\n"
                  "!request film <Titel> / !request serie <Titel> – nur Filme / nur Serien\n"
                  "Tipp: Jahr anhängen, z. B. „!request Beispielfilm 2021“\n"
                  "\n"
                  "**Mehr:**\n"
                  "!releases <Titel> – nur die Release-Liste (Serien: „!releases <Titel> s2“)\n"
                  "!releases – Liste für deinen zuletzt gewählten Titel\n"
                  "!release <Release-Name> – genau dieses Release laden (auch einzelne Folgen)\n"
                  "\n"
                  "Tipp: Auf eine Liste des Bots kannst du auch einfach mit der Nummer antworten (Zitat).\n"
                  "!id – schickt dir deine Signal-ID privat (für Admin-Einstellungen)"),
        "someone": "jemand",
        "here": "hier",
        "in_group": "in der Gruppe",
        "in_announce_group": "in der Ankündigungsgruppe",
        "slow_down": "🐢 Zu viele Befehle auf einmal – bitte eine Minute warten.",
        "internal_error": "⚠️ Da ist intern etwas schiefgelaufen – bitte später nochmal versuchen.",
        "not_allowed": "⛔ Du bist für Anfragen nicht freigeschaltet.",
        "id_header": "🆔 **Deine Signal-IDs** (für REQUEST_ADMINS / REQUEST_ALLOWED_SENDERS):",
        "id_number": "Nummer: {value}",
        "id_uuid": "UUID: {value}",
        "id_sent": "📬 Ich habe dir deine ID privat geschickt.",
        "list_expired": "⌛ Deine Trefferliste ist abgelaufen – bitte nochmal suchen.",
        "title_missing": "❓ Bitte einen Titel angeben, z. B. „{action} Beispielfilm“.",
        "movies": "Filme",
        "shows": "Serien",
        "cannot_request": "⚠️ {kind} können hier nicht angefragt werden.",
        "cannot_request_media": "⚠️ Filme/Serien können hier nicht angefragt werden.",
        "nothing_found": "🔍 Nichts gefunden für „{query}“.",
        "tip_release": "Tipp: Für einen Release-Namen nimm „!release {query}“.",
        "results": "🔍 **Treffer für „{query}“:**",
        "already_there": " – schon vorhanden",
        "reply_with": "Antworte mit „{action} <Nr>{hint}“ (gilt {minutes} Min.)",
        "limit": ("⛔ Du hast in den letzten 24 Stunden schon {count} Titel angefragt (Limit {limit}). "
                  "Bitte später nochmal."),
        "seasons_count_1": "1 Staffel",
        "seasons_count": "{count} Staffeln",
        "which_season_q": "📺 **{label}** – welche Staffel?",
        "all_seasons_item": "0. Alle Staffeln",
        "auto_seasons_item": "A. Alle Staffeln automatisch – je Staffel das Release mit den meisten Punkten",
        "auto_reply": " – für A: „!request A“",
        "season_item": "{n}. Staffel {n}",
        "episodes_count": " ({count} Folgen)",
        "season_available": " ✔️ vorhanden",
        "season_requested": " ⏳ angefragt",
        "season_list_expired": "⌛ Die Staffelauswahl ist abgelaufen – bitte nochmal „!request <Titel>“.",
        "what_all": "alle Staffeln",
        "what_one": "Staffel {n}",
        "what_many": "Staffeln {numbers}",
        "season_complete": "{label} – {what} ist schon vollständig da 🍿",
        "already_in_arr": "{label} ist schon in {arr} vorhanden 📚",
        "no_such_season": "❓ Staffel {season} gibt es bei {label} nicht. Verfügbar: {known}.",
        "series_later": ("✅ **Angefragt:** {label}\nNoch keine Staffel erschienen – Sonarr lädt die Folgen, sobald sie "
                         "erscheinen; sie werden {where} angekündigt."),
        "none": "keine",
        "movie_available": "{label} ist schon verfügbar 🍿",
        "movie_searching": "{label} ist schon angefragt und wird gesucht ⏳{hint}",
        "release_hint": "\n📅 Noch nicht als Download erschienen{when} – wird automatisch geladen, sobald es verfügbar ist.",
        "release_hint_when": " (voraussichtlich ab {date})",
        "which_title": "❓ Für welchen Titel? Z. B. „!releases Beispielfilm 2021“ oder „!releases Beispielserie s2“.",
        "which_season": "❓ Welche Staffel von {label}? Z. B. „!releases s1“.{known}",
        "available_seasons": " Verfügbar: {numbers}.",
        "searching_releases": "🔎 Suche Releases für {what} bei den Indexern … (kann bis zu einer Minute dauern)",
        "season_suffix": " – Staffel {n}",
        "not_found_in_arr": "⚠️ {label} ist in {arr} nicht auffindbar.",
        "no_releases": "📭 Keine passenden Releases für {label} gefunden{extra}.",
        "no_releases_hidden": " ({count} passen nicht zum Qualitätsprofil – die darf nur ein Admin holen)",
        "releases_header": "📦 **Releases für {label}**{season}:",
        "grab_hint": "Antworte mit „!grab <Nr>“ (gilt {minutes} Min.)",
        "pick_hint": "ℹ️ Geladen wird erst, wenn du ein Release auswählst.",
        "auto_later": ("📭 Für {what} gibt es gerade kein passendes Release{extra}.\n✅ {arr} lädt es automatisch, "
                       "sobald eins verfügbar ist – es wird {where} angekündigt.{hint}"),
        "pick_expired": "⌛ Für {what} wurde kein Release gewählt – es wird nichts geladen.",
        "pick_expired_removed": " {label} wurde wieder aus {arr} entfernt.",
        "pick_restart": "🔄 Der Bot startet neu – deine Release-Liste für {what} ist geschlossen, es wurde nichts geladen.",
        "more_hint": "\n➡️ {count} weitere: „!mehr“",
        "page_range": " ({first}–{last} von {total})",
        "no_more_releases": "📭 Das war alles – die Liste hat {count} Releases. Antworte mit „!grab <Nr>“.",
        "score": "{quality} ({score} Pkt.)",
        "score_only": "{score} Pkt.",
        "seeds": "{count} Seeds",
        "rejected_default": "vom Profil abgelehnt",
        "grab_usage": "❓ Nutzung: „!grab <Nr>“ – die Nummer aus deiner letzten „!releases“-Liste.",
        "no_release_list": "❓ Du hast keine offene Release-Liste – erst „!releases <Titel>“.",
        "release_list_expired": "⌛ Deine Release-Liste ist abgelaufen – bitte „!releases“ nochmal ausführen.",
        "pick_range": "❓ Bitte eine Nummer von 1 bis {count} wählen.",
        "admin_only": "⛔ „{title}“ passt nicht zum Qualitätsprofil ({reason}). Das darf nur ein Admin laden.",
        "not_in_cache": ("⌛ Das Release ist nicht mehr im Zwischenspeicher von {arr} – "
                         "bitte „!releases“ nochmal ausführen."),
        "downloading": "⬇️ **Wird geladen:** {title}\nfür {label} – sobald es fertig ist, wird es {where} angekündigt.{override}",
        "admin_override": "\n⚠️ Admin-Override: passt eigentlich nicht zum Profil.",
        "release_usage": ("❓ Nutzung: „!release <exakter Release-Name>“, "
                          "z. B. „!release Beispielfilm.2024.2160p.WEB-DL.DDP5.1-GROUP“."),
        "season_missing_in_name": ("❓ Im Release-Namen fehlt die Staffel (z. B. S02). Bei Anime mit durchgehender "
                                   "Folgennummer bitte „!releases <Titel> s<Staffel>“ nutzen."),
        "cannot_read_name": "❓ Den Release-Namen konnte ich nicht lesen – stimmt die Schreibweise?",
        "no_title_for": "🔍 Zu „{title}“{year} finde ich in {arr} keinen Film/keine Serie.",
        "searching_release": "🔎 Suche „{name}“ bei den Indexern … (kann etwas dauern)",
        "similar_releases": "🔍 „{name}“ gibt es so nicht – ähnliche Releases für {label}:",
        "release_not_found": "🔍 „{name}“ haben die Indexer nicht (mehr){checked}.",
        "checked": " (geprüft: {titles})",
        "episodes_downloading": ("⬇️ **Wird geladen:** {episodes} von „{group}“ für {label}\n"
                                 "Ein Staffelpaket gibt es nicht – das sind die einzelnen Folgen desselben Releases. "
                                 "Sobald sie fertig sind, werden sie {where} angekündigt."),
        "episodes_missing": "\n🔍 Nicht bei den Indexern: {episodes}",
        "episodes_rejected": "\n⛔ Passen nicht zum Qualitätsprofil (oder schon vorhanden), nicht geladen: {episodes}",
        "episodes_failed": "\n⚠️ Konnte nicht geladen werden: {episodes}",
        "episodes_unaired": "\n📅 Noch nicht erschienen: {episodes} – Sonarr lädt sie, sobald sie erscheinen.",
        "fill_q": ("📭 Von {label} fehlen noch Folgen, die schon erschienen sind: {episodes}\n"
                   "Aus anderen Releases nachladen?"),
        "fill_items": ("0. Nicht nachladen\n1. Manuell – je Folge eine Release-Liste\n"
                       "2. Automatisch – je Folge das Release mit den meisten Punkten"),
        "fill_expired": "⌛ Die Frage zu den fehlenden Folgen ist abgelaufen.",
        "fill_declined": "👍 Gut, die fehlenden Folgen von {label} werden nicht aus anderen Releases nachgeladen.",
        "fill_searching": "🔎 Suche {episodes} einzeln bei den Indexern … (kann etwas dauern)",
        "fill_done": "⬇️ **Wird nachgeladen:** {label}\n{lines}\nSobald sie fertig sind, werden sie {where} angekündigt.",
        "fill_none": ("📭 Für {episodes} von {label} gibt es gerade kein passendes Release – Sonarr lädt sie "
                      "automatisch, sobald eins auftaucht."),
        "episode_suffix": " – {episode}",
        "episodes_none_approved": ("⛔ Von „{group}“ gibt es für {label} kein Staffelpaket, und die einzelnen Folgen "
                                   "passen nicht zum Qualitätsprofil (oder sind schon da): {episodes}"),
        "arr_forbidden": "⚠️ {arr} verweigert den Zugriff (API-Key falsch?) – bitte Admin Bescheid geben.",
        "arr_error": "⚠️ {arr} meldet einen Fehler: {reason}",
        "arr_unreachable": "⚠️ {arr} ist gerade nicht erreichbar. Bitte später nochmal versuchen.",
        "arr_metadata_down": ("⚠️ {arr} kann die Titeldaten gerade nicht laden – der Metadaten-Server von {arr} "
                              "(Servarr) antwortet nicht. Das ist eine Störung beim {arr}-Projekt, nicht bei uns."),
        "arr_timeout": ("⚠️ {arr} antwortet nicht rechtzeitig – meist ist dann sein Metadaten-Server (Servarr) "
                        "gestört."),
        "retry_choice": ("\n\n0. Anfrage abbrechen\n"
                         "1. Automatisch anfordern, sobald {arr} wieder funktioniert – {arr} lädt dann selbst "
                         "das beste Release laut Qualitätsprofil"),
        "retry_cancelled": "👍 Okay, die Anfrage für {label} ist abgebrochen.",
        "retry_queued": ("⏳ Alles klar: Ich versuche alle {every} (bis zu {duration}), {label} anzufordern, "
                         "und melde mich hier, sobald es geklappt hat."),
        "search_retry_choice": ("\n\n0. Anfrage abbrechen\n"
                                "1. Automatisch neu suchen, sobald {arr} wieder funktioniert – ein eindeutiger "
                                "Treffer wird gleich angefordert ({arr} lädt dann selbst das beste Release laut "
                                "Qualitätsprofil), sonst bekommst du die Trefferliste"),
        "search_queued": ("⏳ Alles klar: Ich suche alle {every} (bis zu {duration}) erneut nach {label} "
                          "und melde mich hier."),
        "search_back": "✅ {arr} funktioniert wieder.",
        "query_label": "„{query}“",
        "duration_h": "{n} Std.",
        "duration_min": "{n} Min.",
        "duration_s": "{n} Sek.",
        "retry_waiting": "⏳ {label} wartet schon – ich melde mich, sobald es geklappt hat.",
        "retry_too_many": "⛔ Bei dir warten schon {limit} Anfragen – bitte warte, bis sie durch sind.",
        "retry_full": "⚠️ Es warten schon zu viele Anfragen – bitte später nochmal „!request <Titel>“.",
        "retry_offer_expired": "⌛ Die Auswahl ist abgelaufen – bitte nochmal „!request <Titel>“.",
        "retry_done": ("✅ **Angefordert:** {label}\n{arr} funktioniert wieder und lädt das beste Release laut "
                       "Qualitätsprofil, sobald eins verfügbar ist – es wird {where} angekündigt.{hint}"),
        "retry_failed": "⚠️ {label} konnte doch nicht angefordert werden:",
        "retry_gave_up": ("⌛ {arr} hat {duration} lang nicht funktioniert – die Anfrage für {label} ist "
                          "abgebrochen. Bitte später nochmal „!request <Titel>“."),
        "retry_restart": ("🔄 Der Bot startet neu – die wartende Anfrage für {label} ist abgebrochen. "
                          "Bitte danach nochmal „!request <Titel>“."),
        "arr_too_much": "⚠️ {arr} hat zu viele Daten geliefert.",
        "arr_unexpected": "⚠️ {arr} antwortet unerwartet – bitte Admin Bescheid geben.",
        "arr_misconfigured": "⚠️ {arr} ist nicht richtig eingerichtet – bitte Admin Bescheid geben.",
    },
}


def t(key: str, **values) -> str:
    """Bot text in BOT_LANGUAGE (falls back to English)."""
    template = MESSAGES.get(BOT_LANGUAGE, {}).get(key) or MESSAGES["en"][key]
    return template.format(**values) if values else template


def _fmt_duration(seconds: int) -> str:
    """300 -> '5 min', 86400 -> '24 h' (in BOT_LANGUAGE)."""
    if seconds >= 3600:
        return t("duration_h", n=round(seconds / 3600))
    if seconds >= 60:
        return t("duration_min", n=round(seconds / 60))
    return t("duration_s", n=seconds)


def _fmt_date(iso_date: str) -> str:
    """'2099-05-01' -> en: 2099-05-01, de: 01.05.2099"""
    if BOT_LANGUAGE == "de":
        return f"{iso_date[8:10]}.{iso_date[5:7]}.{iso_date[:4]}"
    return iso_date


# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #


@dataclass
class Poster:
    url: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class OutgoingMessage:
    text: str
    poster: Poster | None = None
    recipient: str | None = None     # None = SIGNAL_RECIPIENT
    quote: dict | None = None        # quote_timestamp / quote_author / quote_message


@dataclass
class EpisodeGroup:
    """All new episodes of ONE show (across seasons) until it is announced."""
    series: str
    year: str
    source: str
    episodes: dict[tuple[int, int], str] = field(default_factory=dict)   # (season, episode) -> title
    qualities: set[str] = field(default_factory=set)
    poster: Poster | None = None
    requester: str = ""
    due: float = 0.0                 # earliest time to post (moves on with every new episode)
    first_seen: float = 0.0          # for ANNOUNCE_MAX_WAIT_SECONDS
    arr_id: int | None = None        # Sonarr series ID (for the queue check); None = no check (e.g. Jellyfin)
    postponed: bool = False


@dataclass
class PendingMovie:
    title: str
    year: str
    overview: str
    quality: str
    poster: Poster | None
    source: str
    requester: str = ""
    due: float = 0.0
    first_seen: float = 0.0
    arr_id: int | None = None        # Radarr movie ID (for the queue check)
    postponed: bool = False


USER_AGENT = f"signal-media-relay/{__version__}"


def _norm(text: str) -> str:
    """Comparison form: accents removed, letters/digits only – also for non-Latin titles
    (these used to become "" and collided in duplicate detection)."""
    text = unicodedata.normalize("NFKD", (text or "").casefold())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[\W_]+", "", text)


# Signal "styled" text: *italic*, **bold**, ~strikethrough~, `mono`, ||spoiler||.
# Foreign text (titles, names, release names) must not break the layout.
_STYLE_MARKERS = str.maketrans({"*": "∗", "~": "∼", "`": "ˋ", "|": "∣"})


def _plain(text: str) -> str:
    return (text or "").translate(_STYLE_MARKERS)


def _truncate(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", (text or "")).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0] + "…"


def _to_int(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


_CONTROL_CHARS = re.compile("[\x00-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩]")


def _clean(value, limit: int = MAX_FIELD_CHARS) -> str:
    """Defuse foreign strings: remove control/newline/bidi characters, limit length."""
    if value is None:
        return ""
    text = _CONTROL_CHARS.sub(" ", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _redact(text: str) -> str:
    return re.sub(r"(token=)[^&\s]+", r"\1***", text)


# --------------------------------------------------------------------------- #
# Outgoing HTTP requests (hardened against SSRF)
# --------------------------------------------------------------------------- #


def _url_allowed(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname.lower()
    return any(host == h or host.endswith("." + h) for h in POSTER_ALLOWED_HOSTS)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirects only to allowed hosts; never forward auth headers to other hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _url_allowed(newurl):
            raise urllib.error.URLError(f"redirect to a URL that is not allowed was blocked: {newurl}")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            for name in list(new.headers):
                if name.lower() in ("authorization", "x-emby-token"):
                    del new.headers[name]
        return new


def _build_opener(redirects: bool) -> urllib.request.OpenerDirector:
    # Deliberately not build_opener(): that would also support file://, ftp:// and data:.
    opener = urllib.request.OpenerDirector()
    handlers = [urllib.request.UnknownHandler(), urllib.request.HTTPHandler(),
                urllib.request.HTTPSHandler(), urllib.request.HTTPDefaultErrorHandler(),
                urllib.request.HTTPErrorProcessor()]
    if redirects:
        handlers.append(_SafeRedirectHandler())
    for handler in handlers:
        opener.add_handler(handler)
    return opener


_FETCH_OPENER = _build_opener(redirects=True)    # posters / Jellyfin
_SIGNAL_OPENER = _build_opener(redirects=False)  # signal-cli-rest-api


def _http_get(url: str, headers: dict[str, str] | None = None, timeout: float = 10.0,
              max_bytes: int = MAX_POSTER_BYTES) -> tuple[bytes, str]:
    if not _url_allowed(url):
        raise ValueError("URL not allowed (scheme/host not in POSTER_ALLOWED_HOSTS)")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with _FETCH_OPENER.open(req, timeout=timeout) as resp:
        content_type = resp.headers.get("Content-Type", "")
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("response too large")
    return data, content_type


def _fetch_poster_b64(poster: Poster) -> str | None:
    try:
        # Generous timeout: Jellyfin resizes images of new titles on first request (can take >10 s)
        data, content_type = _http_get(poster.url, poster.headers, timeout=30)
        if not content_type.lower().startswith("image/"):
            raise ValueError(f"not an image (Content-Type {content_type!r})")
        return base64.b64encode(data).decode("ascii")
    except Exception as exc:  # noqa: BLE001 - posters are optional
        log.warning("Could not load poster (%s): %s", poster.url, exc)
        return None


# --------------------------------------------------------------------------- #
# Sending to Signal
# --------------------------------------------------------------------------- #


def send_signal(msg: OutgoingMessage) -> None:
    payload: dict = {
        "message": msg.text,
        "number": SIGNAL_NUMBER,
        "recipients": [msg.recipient or SIGNAL_RECIPIENT],
        "text_mode": "styled",
    }
    if msg.quote:
        payload.update(msg.quote)
    if SEND_POSTERS and msg.poster:
        b64 = _fetch_poster_b64(msg.poster)
        if b64:
            payload["base64_attachments"] = [b64]

    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{SIGNAL_API_URL}/v2/send",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with _SIGNAL_OPENER.open(req, timeout=60) as resp:
        resp.read()


# --------------------------------------------------------------------------- #
# Relay core: de-duplication, bundling, send queue
# --------------------------------------------------------------------------- #


class Relay:
    def __init__(self, queue_check=None) -> None:
        """queue_check(kind, arr_id) -> True while Sonarr/Radarr still downloads/imports something
        for that show/movie. None = no Sonarr/Radarr configured -> only the quiet time applies."""
        self._queue_check = queue_check if ANNOUNCE_WAIT_FOR_QUEUE else None
        self._lock = threading.Lock()
        self._pending: dict[str, EpisodeGroup | PendingMovie] = {}
        self._seen: dict[str, float] = {}
        self._requested: dict[str, tuple[str, float]] = {}   # "movie:<tmdbId>"/"series:<tvdbId>" -> (name, time)
        self._outbox: "queue.Queue[OutgoingMessage]" = queue.Queue(maxsize=MAX_OUTBOX)
        # (next try, give up at, message) – Signal temporarily unreachable
        self._retry: list[tuple[float, float, OutgoingMessage]] = []
        self.signal_failing_since: float | None = None   # for /health
        self.last_sent: float = 0.0
        self.sender_thread = threading.Thread(target=self._sender_loop, name="signal-sender", daemon=True)
        self.sender_thread.start()
        # A single thread posts bundles that are due. Previously: one timer thread per show –
        # a large import (many shows at once) blew the container's pids_limit.
        self.flusher_thread = threading.Thread(target=self._flusher_loop, name="episode-flusher", daemon=True)
        self.flusher_thread.start()

    def _flusher_loop(self) -> None:
        while True:
            time.sleep(1)
            try:   # this thread must never die – otherwise announcements are never posted
                now = time.time()
                with self._lock:
                    due = [k for k, item in self._pending.items() if item.due <= now]
                for key in due:
                    self._try_flush(key)
            except Exception:  # noqa: BLE001
                log.exception("Error in the announcement flusher – continuing")

    def _try_flush(self, key: str) -> None:
        """Post a due item – unless Sonarr/Radarr is still downloading/importing for it."""
        with self._lock:
            item = self._pending.get(key)
        if item is None:
            return
        name = item.series if isinstance(item, EpisodeGroup) else item.title
        waited = time.time() - item.first_seen
        if self._queue_check and item.arr_id:
            if waited >= ANNOUNCE_MAX_WAIT_SECONDS:
                log.warning("Still downloading after %d min – announcing anyway: %s", waited // 60, name)
            elif self._queue_check("sonarr" if isinstance(item, EpisodeGroup) else "radarr", item.arr_id):
                with self._lock:
                    item.due = time.time() + QUEUE_RECHECK_SECONDS
                (log.debug if item.postponed else log.info)(
                    "Still downloading/importing – announcement postponed: %s", name)
                item.postponed = True
                return
        self._flush(key)

    @property
    def retry_count(self) -> int:
        return len(self._retry)

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def _enqueue(self, msg: OutgoingMessage) -> None:
        try:
            self._outbox.put_nowait(msg)
        except queue.Full:
            log.error("Send queue full (%d) – message dropped: %s", MAX_OUTBOX, msg.text.splitlines()[0])

    def send(self, text: str, *, recipient: str | None = None, quote: dict | None = None,
             poster: Poster | None = None) -> None:
        self._enqueue(OutgoingMessage(text, poster, recipient, quote))

    # -- Who requested what? (for "Requested by ..." in the announcement) --------
    def note_requester(self, key: str, name: str) -> None:
        now = time.time()
        with self._lock:
            for k in [k for k, (_, ts) in self._requested.items() if now - ts > 30 * 86400]:
                del self._requested[k]
            self._requested.setdefault(key, (name, now))   # the first person who asked stays credited

    def pop_requester(self, key: str) -> str:
        if not key:
            return ""
        with self._lock:
            entry = self._requested.pop(key, None)
        return entry[0] if entry else ""

    def wait_until_sent(self, timeout: float) -> None:
        deadline = time.time() + timeout
        while self._outbox.unfinished_tasks and time.time() < deadline:
            time.sleep(0.2)

    # -- De-duplication ---------------------------------------------------------- #
    def _is_dupe(self, key: str) -> bool:
        """True if key was already announced within DEDUPE_HOURS."""
        if DEDUPE_HOURS <= 0:
            return False
        now = time.time()
        ttl = DEDUPE_HOURS * 3600
        with self._lock:
            for k in [k for k, ts in self._seen.items() if now - ts > ttl]:
                del self._seen[k]
            if key in self._seen:
                return True
            self._seen[key] = now
            return False

    # -- Movies -------------------------------------------------------------------- #
    def add_movie(self, *, title: str, year: str, overview: str, quality: str,
                  poster: Poster | None, source: str, requester_key: str = "", arr_id: int | None = None) -> None:
        if self._is_dupe(f"movie|{_norm(title)}|{year}"):
            log.info("Movie already announced, skipped: %s (%s)", title, year)
            return
        now = time.time()
        movie = PendingMovie(title=title, year=year, overview=overview, quality=quality, poster=poster,
                             source=source, requester=self.pop_requester(requester_key),
                             due=now + max(AGGREGATE_SECONDS, 0), first_seen=now, arr_id=arr_id)
        with self._lock:
            self._pending[f"movie|{_norm(title)}|{year}"] = movie
        log.info("[%s] Movie queued: %s (%s)", source, title, year)

    # -- Episodes (bundled per show, across seasons) --------------------------------- #
    def add_episodes(self, *, series: str, year: str, episodes: list[tuple[int, int, str]],
                     quality: str, poster: Poster | None, source: str, requester_key: str = "",
                     arr_id: int | None = None) -> None:
        """episodes: list of (season, episode, title)."""
        requester = self.pop_requester(requester_key)
        gkey = f"series|{_norm(series)}"
        for season, number, title in episodes:
            if self._is_dupe(f"ep|{_norm(series)}|{season}|{number}"):
                log.info("Episode already announced, skipped: %s S%02dE%02d", series, season, number)
                continue
            now = time.time()
            with self._lock:
                group = self._pending.get(gkey)
                if group is None:
                    group = EpisodeGroup(series=series, year=year, source=source, poster=poster, first_seen=now)
                    self._pending[gkey] = group
                # quiet time: every new episode pushes the announcement back a little
                group.due = now + max(AGGREGATE_SECONDS, 0)
                group.episodes[(season, number)] = title or group.episodes.get((season, number), "")
                if quality:
                    group.qualities.add(quality)
                if group.poster is None and poster is not None:
                    group.poster = poster
                if requester and not group.requester:
                    group.requester = requester
                if arr_id and not group.arr_id:
                    group.arr_id = arr_id
            log.info("[%s] Episode queued: %s S%02dE%02d", source, series, season, number)

    def _flush(self, key: str) -> None:
        with self._lock:
            item = self._pending.pop(key, None)
        if isinstance(item, PendingMovie):
            log.info("[%s] Movie announced: %s (%s)", item.source, item.title, item.year)
            self._enqueue(OutgoingMessage(self._format_movie(item), item.poster))
        elif isinstance(item, EpisodeGroup) and item.episodes:
            self._enqueue(OutgoingMessage(self._format_group(item), item.poster))

    @staticmethod
    def _format_movie(m: PendingMovie) -> str:
        lines = [t("new_movie", title=_plain(m.title)) + (f" ({_plain(m.year)})" if m.year else "")]
        if m.quality:
            lines.append(t("quality", quality=_plain(m.quality)))
        if m.requester:
            lines.append(t("requested_by", name=_plain(m.requester)))
        if m.overview and DISPLAY_MOVIE_PLOT:
            lines.append("")
            lines.append(f"*{_plain(_truncate(m.overview, OVERVIEW_MAX_CHARS))}*")
        return "\n".join(lines)

    @staticmethod
    def _format_group(g: EpisodeGroup) -> str:
        count = len(g.episodes)
        label = t("new_episode") if count == 1 else t("new_episodes", count=count)
        seasons = sorted({season for season, _ in g.episodes})
        if len(seasons) == 1:
            season_txt = t("specials") if seasons[0] == 0 else t("season", n=seasons[0])
        else:
            season_txt = t("seasons_list", numbers=", ".join(map(str, seasons)))
        lines = [f"📺 **{label}:** {_plain(g.series)} – {season_txt}"]
        keys = sorted(g.episodes)
        for season, number in keys[:MAX_EPISODES_LISTED]:
            title = g.episodes[(season, number)]
            lines.append(f"S{season:02d}E{number:02d}" + (f" – {_plain(title)}" if title else ""))
        if count > MAX_EPISODES_LISTED:
            lines.append(t("more_episodes", count=count - MAX_EPISODES_LISTED))
        if g.qualities:
            lines.append(t("quality", quality=_plain(", ".join(sorted(g.qualities)))))
        if g.requester:
            lines.append(t("requested_by", name=_plain(g.requester)))
        return "\n".join(lines)

    # -- Misc ---------------------------------------------------------------------- #
    def add_text(self, text: str) -> None:
        self._enqueue(OutgoingMessage(text))

    def flush_all(self) -> None:
        """On shutdown: post everything that is still waiting (no queue check)."""
        with self._lock:
            keys = list(self._pending)
        for key in keys:
            self._flush(key)

    def _sender_loop(self) -> None:
        while True:
            try:   # this thread must never die – otherwise announcements stop silently
                try:
                    msg = self._outbox.get(timeout=5)
                except queue.Empty:
                    msg = None
                if msg is not None:
                    try:
                        if self._deliver(msg, attempts=3) == "retry":
                            self._schedule_retry(msg)
                    finally:
                        self._outbox.task_done()
                self._run_due_retries()
            except Exception:  # noqa: BLE001
                log.exception("Error in the Signal sender – continuing")

    def _schedule_retry(self, msg: OutgoingMessage) -> None:
        if len(self._retry) >= MAX_RETRY_MESSAGES:
            log.error("Retry list full (%d) – message dropped: %s", MAX_RETRY_MESSAGES, msg.text.splitlines()[0])
            return
        now = time.time()
        self._retry.append((now + SIGNAL_RETRY_INTERVAL, now + SIGNAL_RETRY_WINDOW, msg))
        log.warning("Signal unreachable – will retry every %d s for up to %d min: %s",
                    SIGNAL_RETRY_INTERVAL, SIGNAL_RETRY_WINDOW // 60, msg.text.splitlines()[0])

    def _run_due_retries(self) -> None:
        now = time.time()
        due = [entry for entry in self._retry if entry[0] <= now]
        for entry in due:
            self._retry.remove(entry)
            _, give_up_at, msg = entry
            result = self._deliver(msg, attempts=1)
            if result == "retry":
                if time.time() >= give_up_at:
                    log.error("Signal still unreachable after %d min – message dropped: %s",
                              SIGNAL_RETRY_WINDOW // 60, msg.text.splitlines()[0])
                else:
                    self._retry.append((time.time() + SIGNAL_RETRY_INTERVAL, give_up_at, msg))
                break   # Signal still down – don't hammer it with the rest of the list right now

    def _deliver(self, msg: OutgoingMessage, attempts: int) -> str:
        """Try to send. Returns "sent", "drop" (permanent error) or "retry" (temporary error)."""
        for attempt in range(1, attempts + 1):
            try:
                send_signal(msg)
                self.signal_failing_since = None
                self.last_sent = time.time()
                log.info("Signal message sent: %s", msg.text.splitlines()[0])
                return "sent"
            except urllib.error.HTTPError as exc:
                try:   # reading the error body can fail too (connection reset) – never let that escape
                    detail = exc.read().decode("utf-8", "replace")[:500]
                except Exception as read_exc:  # noqa: BLE001
                    detail = f"(could not read error body: {read_exc})"
                log.error("Signal API error %s (attempt %d/%d): %s", exc.code, attempt, attempts, detail)
                if 400 <= exc.code < 500 and exc.code != 429:
                    if msg.quote:   # e.g. unknown quote author -> try again without the quote
                        log.warning("Sending with quote was rejected – retrying without quote")
                        msg.quote = None
                        return self._deliver(msg, attempts)
                    log.error("Permanent error (configuration? check SIGNAL_NUMBER/SIGNAL_RECIPIENT) "
                              "– message dropped: %s", msg.text.splitlines()[0])
                    return "drop"
            except Exception as exc:  # noqa: BLE001 - connection errors, timeouts, broken responses
                log.error("Sending to Signal failed (attempt %d/%d): %s", attempt, attempts, exc)
            if self.signal_failing_since is None:
                self.signal_failing_since = time.time()
            if attempt < attempts:
                time.sleep(2 ** attempt)
        return "retry"


RELAY: Relay | None = None
REQUESTS: "RequestService | None" = None


def health_status() -> tuple[int, dict]:
    """Honest health: 503 if a worker thread died, Signal has been unreachable for a while
    or (with !request) the Signal receiver is disconnected. Docker/Unraid then show "unhealthy"."""
    now = time.time()
    problems: list[str] = []
    body: dict = {"version": __version__}
    if RELAY is not None:
        body["sender"] = "running" if RELAY.sender_thread.is_alive() else "stopped"
        body["flusher"] = "running" if RELAY.flusher_thread.is_alive() else "stopped"
        body["signal"] = "failing" if RELAY.signal_failing_since else "ok"
        body["pending_retries"] = RELAY.retry_count
        body["pending_announcements"] = RELAY.pending_count
        if body["sender"] == "stopped":
            problems.append("Signal sender thread stopped")
        if body["flusher"] == "stopped":
            problems.append("episode flusher thread stopped")
        if RELAY.signal_failing_since and now - RELAY.signal_failing_since > HEALTH_GRACE_SECONDS:
            problems.append(f"Signal API unreachable for {int(now - RELAY.signal_failing_since)} s")
    if REQUESTS is not None:
        body["receiver"] = "connected" if REQUESTS.receiver_connected else "disconnected"
        if not REQUESTS.receiver_connected and now - REQUESTS.receiver_down_since > HEALTH_GRACE_SECONDS:
            problems.append(f"Signal receiver disconnected for {int(now - REQUESTS.receiver_down_since)} s")
    body["status"] = "unhealthy" if problems else "ok"
    if problems:
        body["problems"] = problems
    return (503 if problems else 200), body


# --------------------------------------------------------------------------- #
# Payload parsers
# --------------------------------------------------------------------------- #


def _arr_poster(images) -> Poster | None:
    if not isinstance(images, list):
        return None
    for img in images:
        if not isinstance(img, dict):
            continue
        url = img.get("remoteUrl")
        if str(img.get("coverType") or "").lower() == "poster" and isinstance(url, str):
            if _url_allowed(url):
                return Poster(url)
            log.warning("Poster URL not allowed, ignored: %s", _clean(url, 200))
    return None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def handle_test(source: str) -> str:
    log.info("Test event received from %s", source)
    if ANNOUNCE_TESTS:
        RELAY.add_text(t("test_ok", source=source))
    return "test ok"


def handle_sonarr(data: dict) -> str:
    event = data.get("eventType", "")
    if event == "Test":
        return handle_test("Sonarr")
    if event != "Download":
        return f"ignored: {event}"
    if data.get("isUpgrade") and not ANNOUNCE_UPGRADES:
        return "ignored: upgrade"

    series = _dict(data.get("series"))
    title = _clean(series.get("title")) or t("unknown_series")
    episodes = []
    for ep in _list(data.get("episodes")):
        ep = _dict(ep)
        season, number = _to_int(ep.get("seasonNumber")), _to_int(ep.get("episodeNumber"))
        if season is None or number is None or not (0 <= season < 10000 and 0 <= number < 100000):
            continue
        episodes.append((season, number, _clean(ep.get("title"))))
    if not episodes:
        return "ignored: no episodes"

    quality = _clean(_dict(data.get("episodeFile")).get("quality"), 60)
    tvdb_id = _to_int(series.get("tvdbId"))
    RELAY.add_episodes(series=title, year=_clean(series.get("year"), 4), episodes=episodes,
                       quality=quality, poster=_arr_poster(series.get("images")), source="Sonarr",
                       requester_key=f"series:{tvdb_id}" if tvdb_id else "",
                       arr_id=_to_int(series.get("id")))
    return "ok"


_RADARR_LANGUAGE_IDS = {"en": 1, "de": 4}    # Radarr language ids (verified against Radarr's /language)
_radarr_language: list = [0.0, None]          # [checked at, Radarr's movieInfoLanguage]


def _radarr_language_matches(client: "ArrClient") -> bool:
    """Is Radarr's "Movie Info Language" (Settings -> UI) the bot language? Checked at most once an hour."""
    now = time.time()
    if now - _radarr_language[0] > 3600:
        try:
            language = _to_int(_dict(client.call("GET", "/config/ui", timeout=5)).get("movieInfoLanguage"))
        except ArrError as exc:
            log.info("Radarr language setting not readable (%s)", exc.user_msg)
            return False
        _radarr_language[:] = [now, language]
        if language != _RADARR_LANGUAGE_IDS.get(BOT_LANGUAGE):
            log.warning("Radarr's movie info language doesn't match BOT_LANGUAGE=%s – movie titles/plots are "
                        "announced in English. Fix: Radarr -> Settings -> UI -> Movie Info Language = %s",
                        BOT_LANGUAGE, "German" if BOT_LANGUAGE == "de" else "English")
    return _radarr_language[1] == _RADARR_LANGUAGE_IDS.get(BOT_LANGUAGE)


def _radarr_translation(movie_id: int | None) -> tuple[str, str]:
    """Title and plot in the bot language. The webhook only carries the English text; Radarr's API returns
    the translation in its "Movie Info Language" – used if that matches BOT_LANGUAGE.
    Needs RADARR_URL + RADARR_API_KEY; otherwise (or on errors) the webhook text is used."""
    if not (movie_id and RADARR_URL and RADARR_API_KEY):
        return "", ""
    client = ArrClient("radarr", RADARR_URL, RADARR_API_KEY, "", "")
    if not _radarr_language_matches(client):
        return "", ""
    try:
        movie = _dict(client.call("GET", f"/movie/{movie_id}", timeout=5))
    except ArrError as exc:
        log.info("Translated movie text not available (%s) – using the webhook text", exc.user_msg)
        return "", ""
    return _clean(movie.get("title")), _clean(movie.get("overview"), 2000)


def handle_radarr(data: dict) -> str:
    event = data.get("eventType", "")
    if event == "Test":
        return handle_test("Radarr")
    if event != "Download":
        return f"ignored: {event}"
    if data.get("isUpgrade") and not ANNOUNCE_UPGRADES:
        return "ignored: upgrade"

    movie = _dict(data.get("movie"))
    tmdb_id = _to_int(movie.get("tmdbId"))
    title, overview = _radarr_translation(_to_int(movie.get("id")))
    RELAY.add_movie(
        requester_key=f"movie:{tmdb_id}" if tmdb_id else "",
        title=title or _clean(movie.get("title")) or t("unknown_movie"),
        year=_clean(movie.get("year"), 4),
        overview=overview or _clean(movie.get("overview"), 2000),
        quality=_clean(_dict(data.get("movieFile")).get("quality"), 60),
        poster=_arr_poster(movie.get("images")),
        source="Radarr",
        arr_id=_to_int(movie.get("id")),
    )
    return "ok"


def _jellyfin_headers() -> dict[str, str]:
    return {
        "Authorization": f'MediaBrowser Token="{JELLYFIN_API_KEY}"',
        "X-Emby-Token": JELLYFIN_API_KEY,
    }


_JELLYFIN_ID = re.compile(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _jellyfin_id(value) -> str:
    """Only accept real Jellyfin IDs (GUIDs) – prevents path manipulation with the API key."""
    value = str(value or "").strip()
    return value if _JELLYFIN_ID.fullmatch(value) else ""


def _jf_text(value, limit: int = MAX_FIELD_CHARS) -> str:
    # The webhook plugin (Handlebars) HTML-escapes values: "Cat &amp; Mouse" -> "Cat & Mouse"
    return _clean(html.unescape(str(value or "")), limit)


def _jellyfin_poster(item_id: str) -> Poster | None:
    if not (JELLYFIN_URL and item_id):
        return None
    return Poster(
        f"{JELLYFIN_URL}/Items/{item_id}/Images/Primary?maxHeight=900&quality=85",
        _jellyfin_headers() if JELLYFIN_API_KEY else {},
    )


def _jellyfin_overview(item_id: str) -> str:
    """Load the overview via the API (in the webhook template it is risky because of JSON escaping)."""
    if not (JELLYFIN_URL and JELLYFIN_API_KEY and item_id):
        return ""
    try:
        url = f"{JELLYFIN_URL}/Items?ids={item_id}&fields=Overview"
        raw, _ = _http_get(url, _jellyfin_headers(), timeout=5, max_bytes=MAX_BODY_BYTES)
        items = _list(_dict(json.loads(raw)).get("Items"))
        return _clean(_dict(items[0]).get("Overview"), 2000) if items else ""
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not load Jellyfin overview: %s", exc)
        return ""


def handle_jellyfin(data: dict) -> str:
    ntype = _clean(data.get("NotificationType"), 50)
    if ntype == "Test" or data.get("Event") == "Test":
        return handle_test("Jellyfin")
    if ntype and ntype != "ItemAdded":
        return f"ignored: {ntype}"

    item_type = _clean(data.get("ItemType"), 50)
    if item_type == "Movie":
        item_id = _jellyfin_id(data.get("ItemId"))
        RELAY.add_movie(
            title=_jf_text(data.get("Name")) or t("unknown_movie"),
            year=_jf_text(data.get("Year"), 4),
            overview=_jf_text(data.get("Overview"), 2000) or _jellyfin_overview(item_id),
            quality="",
            poster=_jellyfin_poster(item_id),
            source="Jellyfin",
        )
        return "ok"

    if item_type == "Episode":
        season = _to_int(data.get("SeasonNumber"))
        number = _to_int(data.get("EpisodeNumber"))
        if season is None or number is None or not (0 <= season < 10000 and 0 <= number < 100000):
            return "ignored: season/episode missing"
        RELAY.add_episodes(
            series=_jf_text(data.get("SeriesName")) or t("unknown_series"),
            year=_jf_text(data.get("Year"), 4),
            episodes=[(season, number, _jf_text(data.get("Name")))],
            quality="",
            poster=_jellyfin_poster(_jellyfin_id(data.get("SeriesId")) or _jellyfin_id(data.get("ItemId"))),
            source="Jellyfin",
        )
        return "ok"

    return f"ignored: ItemType {item_type or '?'}"


ROUTES = {"/sonarr": handle_sonarr, "/radarr": handle_radarr, "/jellyfin": handle_jellyfin}


# --------------------------------------------------------------------------- #
# !request: requests from the Signal group to Radarr/Sonarr
# --------------------------------------------------------------------------- #


def _mask_number(value: str | None) -> str:
    """Only log phone numbers/UUIDs shortened."""
    value = value or ""
    return f"{value[:3]}…{value[-2:]}" if len(value) > 6 else "…"


def _internal_group_id(recipient: str) -> str:
    """'group.<base64>' (REST API ID) -> internal Signal group ID as it appears in incoming messages."""
    if not (recipient or "").startswith("group."):
        return ""
    try:
        return base64.b64decode(recipient[6:], validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return ""


class WebSocketClient:
    """Minimal WebSocket client (RFC 6455) – enough for /v1/receive of signal-cli-rest-api."""

    _GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, url: str, timeout: float = 30.0) -> None:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("ws", "wss") or not parts.hostname:
            raise ValueError(f"invalid WebSocket URL: {url}")
        secure = parts.scheme == "wss"
        port = parts.port or (443 if secure else 80)
        sock = socket.create_connection((parts.hostname, port), timeout=timeout)
        if secure:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=parts.hostname)
        self.sock = sock
        self._buf = b""
        self._in_frame = False

        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        host = parts.hostname if parts.port is None else f"{parts.hostname}:{parts.port}"
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                      f"User-Agent: {USER_AGENT}\r\n\r\n").encode())
        while b"\r\n\r\n" not in self._buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("handshake aborted")
            self._buf += chunk
            if len(self._buf) > 65536:
                raise ConnectionError("handshake response too large")
        head, self._buf = self._buf.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        status = lines[0].split()
        if len(status) < 2 or status[1] != "101":
            raise ConnectionError(f"WebSocket rejected: {lines[0]}")
        headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}
        expected = base64.b64encode(hashlib.sha1((key + self._GUID).encode()).digest()).decode()
        if headers.get("sec-websocket-accept") != expected:
            raise ConnectionError("invalid WebSocket handshake")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("connection closed")
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def _read_frame(self) -> tuple[bool, int, bytes]:
        b1, b2 = self._read_exact(2)
        self._in_frame = True
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        if length > MAX_WS_MESSAGE_BYTES:
            raise ConnectionError("WebSocket frame too large")
        mask = self._read_exact(4) if b2 & 0x80 else b""
        payload = self._read_exact(length) if length else b""
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._in_frame = False
        return bool(b1 & 0x80), b1 & 0x0F, payload

    def _send(self, opcode: int, payload: bytes = b"") -> None:
        n = len(payload)
        header = bytes([0x80 | opcode])
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", n)
        mask = os.urandom(4)   # client frames must be masked
        self.sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def recv(self) -> str | None:
        """Next text message; None if the server closes the connection."""
        fragments: list[bytes] = []
        unanswered_pings = 0
        while True:
            try:
                fin, opcode, payload = self._read_frame()
            except socket.timeout:
                if self._in_frame or self._buf or fragments:
                    raise ConnectionError("timeout in the middle of a message")
                if unanswered_pings >= 2:
                    raise ConnectionError("no answer to ping")
                self._send(0x9, b"keepalive")
                unanswered_pings += 1
                continue
            unanswered_pings = 0
            if opcode == 0x8:                       # close
                try:
                    self._send(0x8, payload[:2])
                except OSError:
                    pass
                return None
            if opcode == 0x9:                       # ping -> pong
                self._send(0xA, payload)
                continue
            if opcode == 0xA:                       # pong
                continue
            fragments.append(payload)
            if sum(map(len, fragments)) > MAX_WS_MESSAGE_BYTES:
                raise ConnectionError("WebSocket message too large")
            if fin:
                return b"".join(fragments).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self._send(0x8, struct.pack("!H", 1000))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class ArrError(Exception):
    def __init__(self, user_msg: str, *, status: int = 0, errors: list[tuple[str, str]] | None = None,
                 retryable: bool = False) -> None:
        super().__init__(user_msg)
        self.user_msg = user_msg
        self.status = status
        self.errors = errors or []
        self.retryable = retryable   # Radarr/Sonarr or their metadata server down: worth trying again later

    @property
    def already_exists(self) -> bool:
        return any("exist" in code.lower() or "already" in msg.lower() for code, msg in self.errors)


def _arr_errors(detail: str) -> list[tuple[str, str]]:
    """Read validation errors from a Sonarr/Radarr error response."""
    try:
        data = json.loads(detail)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    return [(str(e.get("errorCode") or ""), str(e.get("errorMessage") or e.get("message") or ""))
            for e in _list(data) if isinstance(e, dict)]


# Radarr/Sonarr could not reach their metadata server (SkyHook / Servarr, often behind Cloudflare: 52x)
_METADATA_DOWN = re.compile(r"timed out|skyhook|radarrapi|servarr|radarr\.video|sonarr\.tv|"
                            r"unable to communicate|error code: 52\d", re.IGNORECASE)

_ARR_OPENER = _build_opener(redirects=False)


class ArrClient:
    def __init__(self, kind: str, url: str, api_key: str, quality_profile: str, root_folder: str) -> None:
        self.kind = kind                                   # "radarr" | "sonarr"
        self.name = "Radarr" if kind == "radarr" else "Sonarr"
        self.url, self.api_key = url, api_key
        self.quality_profile, self.root_folder = quality_profile, root_folder
        self._defaults: tuple[int, str, dict] | None = None
        self._lock = threading.Lock()
        self.timeout_cap: float | None = None              # set on shutdown: keep within Docker's stop timeout

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.api_key)

    def call(self, method: str, path: str, body=None, timeout: float = 20):
        req = urllib.request.Request(
            f"{self.url}/api/v3{path}", method=method,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={"X-Api-Key": self.api_key, "Accept": "application/json",
                     "Content-Type": "application/json", "User-Agent": USER_AGENT})
        if self.timeout_cap is not None:
            timeout = min(timeout, self.timeout_cap)
        try:
            with _ARR_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read(MAX_ARR_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            detail = exc.read(20000).decode("utf-8", "replace")
            log.warning("%s %s %s -> HTTP %s: %s", self.name, method, path.split("?")[0], exc.code, _clean(detail, 500))
            if exc.code in (401, 403):
                raise ArrError(t("arr_forbidden", arr=self.name), status=exc.code)
            errors = _arr_errors(detail)
            if exc.code >= 500 and _METADATA_DOWN.search(detail):
                raise ArrError(t("arr_metadata_down", arr=self.name), status=exc.code, errors=errors, retryable=True)
            reason = _clean(errors[0][1], 200) if errors and errors[0][1] else f"HTTP {exc.code}"
            raise ArrError(t("arr_error", arr=self.name, reason=_plain(reason)), status=exc.code, errors=errors,
                           retryable=exc.code >= 500)
        except (urllib.error.URLError, OSError) as exc:
            if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
                # Radarr/Sonarr itself answers – it is waiting for its metadata server (the usual cause)
                log.warning("%s %s %s: no answer within %s s", self.name, method, path.split("?")[0], timeout)
                raise ArrError(t("arr_timeout", arr=self.name), retryable=True)
            log.warning("%s not reachable (%s): %s", self.name, self.url, exc)
            raise ArrError(t("arr_unreachable", arr=self.name), retryable=True)
        if len(raw) > MAX_ARR_RESPONSE_BYTES:
            raise ArrError(t("arr_too_much", arr=self.name))
        try:
            return json.loads(raw) if raw.strip() else None
        except ValueError:
            log.warning("%s: response is not JSON – is %s_URL correct?", self.name, self.kind.upper())
            raise ArrError(t("arr_unexpected", arr=self.name))

    def _get_defaults(self) -> tuple[int, str, dict]:
        """Determine quality profile, root folder (and for Sonarr v3 the language profile) once."""
        with self._lock:
            if self._defaults:
                return self._defaults
            config_error = ArrError(t("arr_misconfigured", arr=self.name))
            profiles = [p for p in _list(self.call("GET", "/qualityprofile")) if isinstance(p, dict)]
            wanted = self.quality_profile.strip()
            if wanted:
                profile = next((p for p in profiles if str(p.get("id")) == wanted
                                or str(p.get("name", "")).casefold() == wanted.casefold()), None)
            else:
                profile = profiles[0] if profiles else None
            if not profile:
                log.error("%s: quality profile %r not found. Available: %s", self.name, wanted,
                          ", ".join(f"{p.get('name')} (id {p.get('id')})" for p in profiles) or "none")
                raise config_error
            folders = [f for f in _list(self.call("GET", "/rootfolder")) if isinstance(f, dict)]
            wanted_folder = self.root_folder.strip().rstrip("/\\")
            if wanted_folder:
                folder = next((f for f in folders if str(f.get("path", "")).rstrip("/\\") == wanted_folder), None)
            else:
                folder = folders[0] if folders else None
            if not folder:
                log.error("%s: root folder %r not found. Available: %s", self.name, wanted_folder,
                          ", ".join(str(f.get("path")) for f in folders) or "none")
                raise config_error
            extra: dict = {}
            if self.kind == "sonarr":
                version = str(_dict(self.call("GET", "/system/status")).get("version", ""))
                if version.startswith("3."):   # Sonarr v3 still needs a language profile
                    languages = _list(self.call("GET", "/languageprofile"))
                    if languages:
                        extra["languageProfileId"] = _dict(languages[0]).get("id")
            self._defaults = (int(profile["id"]), str(folder["path"]), extra)
            log.info("%s: using quality profile '%s' and root folder '%s'", self.name, profile.get("name"), folder["path"])
            return self._defaults

    def lookup(self, term: str) -> list[dict]:
        path = "/movie/lookup" if self.kind == "radarr" else "/series/lookup"
        result = self.call("GET", f"{path}?term={urllib.parse.quote(term)}")
        return [r for r in _list(result) if isinstance(r, dict)]

    def add(self, item: dict, search: bool = True, seasons: set[int] | None = None,
            monitored: bool = True) -> dict:
        """Add a title. search=False: don't start an automatic search.
        monitored=False: nothing is monitored – Radarr/Sonarr won't grab anything on their own, not even via
        RSS (used until the user picked a release; verified with Radarr and Sonarr v4).
        seasons (Sonarr only): monitor exactly these seasons; None = SONARR_MONITOR."""
        profile_id, root_folder, extra = self._get_defaults()
        body = dict(item)
        body.update(qualityProfileId=profile_id, rootFolderPath=root_folder, monitored=monitored, **extra)
        if self.kind == "radarr":
            body["minimumAvailability"] = RADARR_MINIMUM_AVAILABILITY
            body["addOptions"] = {"searchForMovie": search and monitored,
                                  "monitor": "movieOnly" if monitored else "none"}
            return _dict(self.call("POST", "/movie", body))
        body["seasonFolder"] = True
        if not monitored:
            body["seasons"] = [dict(_dict(s), monitored=False) for s in _list(item.get("seasons"))]
            body["addOptions"] = {"monitor": "none", "searchForMissingEpisodes": False,
                                  "searchForCutoffUnmetEpisodes": False}
            return _dict(self.call("POST", "/series", body))
        monitor = SONARR_MONITOR
        if seasons is not None:
            # Tested with Sonarr v4: season flags + monitor "skip" -> exactly these seasons incl. episodes
            body["seasons"] = [dict(_dict(s), monitored=_to_int(_dict(s).get("seasonNumber")) in seasons)
                               for s in _list(item.get("seasons"))]
            monitor = "skip"
        body["addOptions"] = {"monitor": monitor, "searchForMissingEpisodes": search,
                              "searchForCutoffUnmetEpisodes": False}
        return _dict(self.call("POST", "/series", body))

    def movie(self, movie_id: int) -> dict:
        return _dict(self.call("GET", f"/movie/{movie_id}"))

    def find(self, item: dict) -> dict | None:
        """The library entry for a lookup result (by TMDB/TVDB ID), or None."""
        key = "tmdbId" if self.kind == "radarr" else "tvdbId"
        wanted = _to_int(item.get(key))
        if not wanted:
            return None
        path = f"/movie?tmdbId={wanted}" if self.kind == "radarr" else f"/series?tvdbId={wanted}"
        return next((e for e in _list(self.call("GET", path)) if isinstance(e, dict) and _to_int(e.get(key)) == wanted),
                    None)

    def monitor_movie(self, movie_id: int) -> None:
        """Monitor and search an existing, unmonitored movie again (tested with Radarr)."""
        movie = self.movie(movie_id)
        movie["monitored"] = True
        self.call("PUT", f"/movie/{movie_id}", movie)
        self.call("POST", "/command", {"name": "MoviesSearch", "movieIds": [movie_id]})

    def remove(self, item_id: int) -> None:
        """Only for titles the bot added itself (without search) in the same command. Never deletes files."""
        if self.kind == "radarr":
            self.call("DELETE", f"/movie/{item_id}?deleteFiles=false&addImportExclusion=false")
        else:
            self.call("DELETE", f"/series/{item_id}?deleteFiles=false&addImportListExclusion=false")

    def series(self, series_id: int) -> dict:
        return _dict(self.call("GET", f"/series/{series_id}"))

    def set_movie_monitored(self, movie_id: int) -> None:
        """Monitor a movie WITHOUT starting a search (after the user grabbed a release – no second download)."""
        movie = self.movie(movie_id)
        movie["monitored"] = True
        self.call("PUT", f"/movie/{movie_id}", movie)

    def episodes(self, series_id: int, season: int) -> list[dict]:
        return [e for e in _list(self.call("GET", f"/episode?seriesId={series_id}&seasonNumber={season}"))
                if isinstance(e, dict)]

    def monitor_episodes(self, series_id: int, episode_ids: list[int]) -> None:
        """Monitor single episodes (and the show) without a search – after grabbing a single-episode release."""
        series = self.series(series_id)
        if not series.get("monitored"):
            series["monitored"] = True
            self.call("PUT", f"/series/{series_id}", series)
        self.call("PUT", "/episode/monitor", {"episodeIds": episode_ids, "monitored": True})

    def monitor_seasons(self, series_id: int, seasons: set[int], search: bool = True) -> None:
        """Additionally monitor seasons; search=True: then search for them."""
        series = self.series(series_id)
        series["monitored"] = True
        series["seasons"] = [dict(_dict(s), monitored=bool(_dict(s).get("monitored"))
                                  or _to_int(_dict(s).get("seasonNumber")) in seasons)
                             for s in _list(series.get("seasons"))]
        self.call("PUT", f"/series/{series_id}", series)
        if not search:
            return
        if len(seasons) == 1:
            self.call("POST", "/command", {"name": "SeasonSearch", "seriesId": series_id,
                                           "seasonNumber": next(iter(seasons))})
        else:
            self.call("POST", "/command", {"name": "SeriesSearch", "seriesId": series_id})

    def wait_for_episodes(self, series_id: int, attempts: int = 8) -> None:
        """Sonarr fills in the episodes of a freshly added show asynchronously – a season search before
        that finds nothing. Wait briefly (at most ~12 s)."""
        for _ in range(attempts):
            try:
                if _list(self.call("GET", f"/episode?seriesId={series_id}")):
                    return
            except ArrError:
                return
            time.sleep(1.5)

    def parse(self, release_name: str) -> dict:
        """Let Radarr/Sonarr parse a release name (title, year, season/episode)."""
        return _dict(self.call("GET", f"/parse?title={urllib.parse.quote(release_name)}"))

    def releases(self, item_id: int, season: int | None = None, episode_id: int | None = None) -> list[dict]:
        """Interactive search at the indexers – the same list as "Interactive Search" in the UI."""
        if self.kind == "radarr":
            path = f"/release?movieId={item_id}"
        elif episode_id:
            path = f"/release?episodeId={episode_id}"
        else:
            path = f"/release?seriesId={item_id}&seasonNumber={season or 0}"
        return [r for r in _list(self.call("GET", path, timeout=RELEASE_SEARCH_TIMEOUT)) if isinstance(r, dict)]

    def grab(self, release: dict) -> None:
        self.call("POST", "/release", {"guid": release.get("guid"), "indexerId": release.get("indexerId")}, timeout=60)


_QUEUE_BUSY_STATES = {"downloading", "importpending", "importing"}   # trackedDownloadState
_QUEUE_WAITING_STATUSES = {"queued", "delay", "downloading"}         # status (delay = delay profile)


def make_queue_check(clients: list[ArrClient]):
    """Returns queue_check(kind, arr_id) for the Relay, or None if neither Sonarr nor Radarr is configured.
    Uses /queue/details?seriesId= / ?movieId= (verified to exist on Sonarr v4 and Radarr)."""
    by_kind = {c.kind: c for c in clients if c.enabled}
    if not by_kind:
        return None

    def queue_check(kind: str, arr_id: int) -> bool:
        client = by_kind.get(kind)
        if client is None:
            return False
        param = "seriesId" if kind == "sonarr" else "movieId"
        try:
            records = _list(client.call("GET", f"/queue/details?{param}={arr_id}"))
        except ArrError as exc:
            # Never let an unreachable Sonarr/Radarr swallow an announcement – post instead
            log.warning("%s queue not readable (%s) – announcing without waiting", client.name, exc.user_msg)
            return False
        for record in records:
            record = _dict(record)
            # stuck items (warning/error: failed, import blocked, …) must not block forever
            if str(record.get("trackedDownloadStatus") or "ok").lower() != "ok":
                continue
            state = str(record.get("trackedDownloadState") or "").lower()
            status = str(record.get("status") or "").lower()
            if state in _QUEUE_BUSY_STATES or status in _QUEUE_WAITING_STATUSES:
                return True
        return False

    return queue_check


@dataclass(eq=False)
class Candidate:
    client: ArrClient
    item: dict

    @property
    def is_movie(self) -> bool:
        return self.client.kind == "radarr"

    @property
    def title(self) -> str:
        return _plain(_clean(self.item.get("title"), 150)) or "?"

    @property
    def year(self) -> int | None:
        year = _to_int(self.item.get("year"))
        return year if year and year > 0 else None

    @property
    def key(self) -> str:
        return f"movie:{self.item.get('tmdbId')}" if self.is_movie else f"series:{self.item.get('tvdbId')}"

    @property
    def exists(self) -> bool:
        return (_to_int(self.item.get("id")) or 0) > 0

    def label(self, details: bool = False) -> str:
        text = f"{'🎬' if self.is_movie else '📺'} {self.title}" + (f" ({self.year})" if self.year else "")
        if details and not self.is_movie:
            seasons = [s for s in _list(self.item.get("seasons")) if _to_int(_dict(s).get("seasonNumber"))]
            if seasons:
                count = len(seasons)
                text += " – " + (t("seasons_count_1") if count == 1 else t("seasons_count", count=count))
        return text

    def poster(self) -> Poster | None:
        poster = _arr_poster(self.item.get("images"))
        remote = self.item.get("remotePoster")
        if poster is None and isinstance(remote, str) and _url_allowed(remote):
            poster = Poster(remote)
        return poster


@dataclass
class Command:
    text: str
    number: str
    uuid: str
    name: str
    timestamp: int
    in_group: bool
    reply_to: str
    quote_timestamp: int = 0         # for edited messages: the original message

    @property
    def sender(self) -> str:
        return self.uuid or self.number


@dataclass(eq=False)
class Selection:
    """An open release list ("!grab <no.>"). Nothing is downloaded until the user picks a release:
    titles the bot added for it stay unmonitored and are removed again if nothing is picked."""
    cmd: Command
    cand: Candidate
    seasons: list[int] = field(default_factory=list)   # shows: seasons still to offer after the current one
    season: int | None = None                           # season of the current list (shows)
    episode_id: int | None = None                       # !release of a single episode
    episode_no: int | None = None                       # number of that episode, if known (for the texts)
    episode_queue: list[tuple[int, int]] = field(default_factory=list)   # fill-in: (number, id) still to offer
    added_now: bool = False      # added by the bot for this selection -> removed again if nothing is picked
    mandatory: bool = False      # from !request: no matching release -> monitor, Radarr/Sonarr load it later
    auto: bool = False           # "A" in the season question: grab the highest-scoring release, no list
    committed: bool = False      # something was grabbed or monitored -> the title stays
    releases: list[dict] = field(default_factory=list)   # all visible releases (up to MAX_RELEASES_KEPT)
    shown: int = 0               # how many of them were sent so far ("!more" sends the next page)
    header: str = ""             # custom first-page header (e.g. "similar releases")
    expires: float = 0.0


@dataclass(eq=False)
class WaitingRequest:
    """A request that failed because Radarr/Sonarr (or their metadata server) was down and that the user
    wants retried ("!request 1"). Either the add failed (cand set) or already the search (cand None: search
    `query` again). The title is added monitored with a search, so Radarr/Sonarr grab the best release of the
    quality profile by themselves – there is nobody left to pick from a list."""
    cmd: Command
    cand: Candidate | None
    seasons: set[int] | None = None   # shows: seasons to monitor (None = SONARR_MONITOR); movies: None
    query: str = ""                   # search jobs: the "!request" text (kind word included, season not)
    season: int | None = None         # search jobs: season given as "s2"
    arrs: str = ""                    # search jobs: who failed, for the texts ("Radarr", "Radarr/Sonarr")
    next_try: float = 0.0
    give_up: float = 0.0

    @property
    def label(self) -> str:
        if self.cand:
            return self.cand.label()
        first, _, rest = self.query.partition(" ")
        query = rest.strip() if first.lower() in _KIND_WORDS and rest.strip() else self.query
        return t("query_label", query=_plain(query))

    @property
    def key(self) -> str:
        return self.cand.key if self.cand else "search:" + _norm(self.query)

    @property
    def arr(self) -> str:
        return self.cand.client.name if self.cand else self.arrs


@dataclass
class SearchResult:
    query: str
    title: str
    year: int | None
    clients: list
    candidates: list = field(default_factory=list)
    exact: list = field(default_factory=list)
    notes: list = field(default_factory=list)      # error texts of Radarr/Sonarr that failed
    down: list = field(default_factory=list)       # names of those that failed with a retryable error


_COMMANDS = ("!request", "!releases", "!release", "!grab", "!more", "!mehr", "!help", "!hilfe", "!id")
# Every selection list of the bot contains this hint (both languages)
_LIST_HINT = re.compile(r"[„“\"](!request|!releases|!grab) <(?:Nr|no\.)>")
_SEASON_SUFFIX = re.compile(r"\s+(?:s|season\s*|staffel\s*)(\d{1,2})$", re.IGNORECASE)
_EPISODE_TAG = re.compile(r"\bS\d{1,2}(?:E\d{1,3})?\b", re.IGNORECASE)
_UMLAUTS = (("ae", "ä"), ("oe", "ö"), ("ue", "ü"), ("Ae", "Ä"), ("Oe", "Ö"), ("Ue", "Ü"))


def _with_umlauts(text: str) -> str:
    """German release names spell out umlauts ("Verrueckte") – the title search only finds "Verrückte"."""
    for plain, umlaut in _UMLAUTS:
        text = text.replace(plain, umlaut)
    return text


def _fold(text: str) -> str:
    """Comparison form: umlauts spelled out, lowercase letters/digits only."""
    text = (text or "").lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    return _norm(text)


def _fmt_size(value) -> str:
    size = _to_int(value) or 0
    if size <= 0:
        return ""
    return f"{size / 1024 ** 3:.1f} GB" if size >= 1024 ** 3 else f"{size / 1024 ** 2:.0f} MB"


def _rejection(release: dict) -> str:
    reasons = _list(release.get("rejections"))
    if not reasons:
        return t("rejected_default")
    first = reasons[0]
    return _clean(first.get("reason") if isinstance(first, dict) else first, 120) or t("rejected_default")


def _score(release: dict) -> int:
    """Custom format score of the quality profile (0 if Radarr/Sonarr didn't send one)."""
    score = release.get("customFormatScore")
    return score if isinstance(score, int) and not isinstance(score, bool) else 0


def _release_lines(index: int, release: dict) -> str:
    quality = _clean(_dict(_dict(release.get("quality")).get("quality")).get("name"), 30)
    score = release.get("customFormatScore")
    if isinstance(score, int) and not isinstance(score, bool):   # custom format score of the quality profile
        quality = t("score", quality=quality, score=score) if quality else t("score_only", score=score)
    facts = [quality, _fmt_size(release.get("size"))]
    if release.get("protocol") == "torrent" and release.get("seeders") is not None:
        facts.append(t("seeds", count=_to_int(release.get("seeders")) or 0))
    text = f"{index}. {_plain(_clean(release.get('title'), 100))}\n    " + _plain(" · ".join(f for f in facts if f))
    if not release.get("approved"):
        text += f"\n    ⛔ {_plain(_rejection(release))}"
    return text


def _release_hint(item: dict) -> str:
    """Hint for movies that are not released yet (Radarr will only download them later)."""
    status = str(item.get("status") or "").lower()
    if status not in ("announced", "incinemas", "tba"):
        return ""
    today = time.strftime("%Y-%m-%d")
    dates = sorted(str(item.get(k))[:10] for k in ("digitalRelease", "physicalRelease")
                   if item.get(k) and str(item.get(k))[:10] >= today)
    when = t("release_hint_when", date=_fmt_date(dates[0])) if dates else ""
    return t("release_hint", when=when)


_RELEASE_JUNK = re.compile(r"\.(mkv|mp4|avi|m4v|ts|wmv|nzb|torrent)$", re.IGNORECASE)


# "S01" in a season pack name / "S01E01", "S01E01E02", "S01E01-E02", "S01E01-02" in an episode release name
_SEASON_TOKEN = re.compile(r"(?<![a-z0-9])S(\d{1,3})(?![a-z0-9])", re.IGNORECASE)
_EPISODE_TOKEN = re.compile(r"(?<![a-z0-9])S(\d{1,3})(E\d{1,4}(?:-?E?\d{1,4})*)(?![a-z0-9])", re.IGNORECASE)


def _episode_numbers(token: str) -> list[int]:
    """Episode numbers of "E01", "E01E02", "E01-E03" (a range), "E01-03"."""
    nums = [int(n) for n in re.findall(r"\d+", token)]
    if "-" in token and len(nums) == 2 and 0 < nums[1] - nums[0] < 100:
        return list(range(nums[0], nums[1] + 1))
    return nums


def _episodes_of_pack(name: str, season: int, releases: list[dict]) -> list[tuple[bool, list[int], dict]]:
    """Single-episode releases that belong to the season pack `name`: the same name with "S01" replaced by
    "S01E05" (an episode title after the number or a short indexer suffix at the end are allowed).
    Returns (exact name, episode numbers, release)."""
    pack = next((m for m in _SEASON_TOKEN.finditer(name) if int(m.group(1)) == season), None)
    if pack is None:
        return []
    before, after = _norm(name[:pack.start()]), _norm(name[pack.end():])
    if not after:
        return []
    found = []
    for release in releases:
        title = str(release.get("title") or "")
        m = _EPISODE_TOKEN.search(title)
        if release.get("fullSeason") or m is None or int(m.group(1)) != season or _norm(title[:m.start()]) != before:
            continue
        rest = _norm(title[m.end():])
        exact = rest == after
        if exact or rest.endswith(after) or (rest.startswith(after) and len(rest) - len(after) <= 15):
            numbers = _episode_numbers(m.group(2))
            if numbers:
                found.append((exact, numbers, release))
    return found


def _parse_utc(value) -> float | None:
    """Sonarr's "2024-03-01T20:00:00Z" as a timestamp; None if missing or unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _fmt_episodes(season: int, numbers) -> str:
    """S01E01–E04, E06, E09"""
    numbers = sorted(set(numbers))
    parts, i = [], 0
    while i < len(numbers):
        j = i
        while j + 1 < len(numbers) and numbers[j + 1] == numbers[j] + 1:
            j += 1
        part = f"E{numbers[i]:02d}" + (f"–E{numbers[j]:02d}" if j > i else "")
        parts.append(part)
        i = j + 1
    return (f"S{season:02d}" + ", ".join(parts)) if parts else ""


def _clean_release_name(text: str) -> str:
    """Tidy up pasted release names: quotes/backticks/<>, file extension."""
    text = _clean(text, 250).strip().strip("\"'`„“”‚‘’<>«»").strip()
    return _RELEASE_JUNK.sub("", text)


_KIND_WORDS = {"film": "radarr", "filme": "radarr", "movie": "radarr", "movies": "radarr",
               "serie": "sonarr", "serien": "sonarr", "series": "sonarr", "show": "sonarr", "shows": "sonarr",
               "tv": "sonarr"}
_TRAILING_YEAR = re.compile(r"^(.*\S)\s+\(?((?:19|20)\d{2})\)?$")


class RequestService:
    def __init__(self, relay: Relay) -> None:
        self.relay = relay
        self.clients = [c for c in (
            ArrClient("radarr", RADARR_URL, RADARR_API_KEY, RADARR_QUALITY_PROFILE, RADARR_ROOT_FOLDER),
            ArrClient("sonarr", SONARR_URL, SONARR_API_KEY, SONARR_QUALITY_PROFILE, SONARR_ROOT_FOLDER),
        ) if c.enabled]
        self.group_id = _internal_group_id(REQUEST_GROUP)
        self._commands: "queue.Queue[Command]" = queue.Queue(maxsize=100)
        self._pending: dict[str, tuple[float, list[Candidate]]] = {}
        self._adds: dict[str, list[tuple[float, str]]] = {}   # (time, title key) for the daily limit
        self._recent: dict[str, list[float]] = {}
        self._warned: dict[str, float] = {}
        self._last_title: dict[str, tuple[float, Candidate]] = {}                 # for "!releases" without title
        self._season_lists: dict[str, tuple[float, Candidate, list[int]]] = {}    # season question for shows
        self._release_lists: dict[str, Selection] = {}                           # for "!grab <no.>"
        self._retry_offers: dict[str, tuple[float, WaitingRequest]] = {}         # "0 = cancel, 1 = retry"
        # missing episodes after "!release <pack>": (expires, title, season, [(number, episode id)])
        self._fill_offers: dict[str, tuple[float, Candidate, int, list[tuple[int, int]]]] = {}
        self._waiting: list[WaitingRequest] = []                                 # retried in the background
        self._members: tuple[float, frozenset[str]] = (0.0, frozenset())
        # _throttle runs on the receiver thread, _prune on the worker thread – they share these dicts
        self._state_lock = threading.Lock()
        self.receiver_connected = False
        self.receiver_down_since = time.time()
        self._busy = threading.Lock()     # held by the worker while it processes; shutdown waits for it briefly
        self._stopping = False

    def start(self) -> None:
        for target, name in ((self._receiver_loop, "signal-receiver"), (self._worker_loop, "request-worker"),
                             (self._check_clients, "arr-check")):
            threading.Thread(target=target, name=name, daemon=True).start()
        log.info("!request enabled for: %s", ", ".join(c.name for c in self.clients))

    def _check_clients(self) -> None:
        for client in self.clients:
            try:
                status = _dict(client.call("GET", "/system/status"))
                log.info("%s reachable (version %s)", client.name, status.get("version", "?"))
            except ArrError as exc:
                log.warning("%s not usable at startup: %s", client.name, exc.user_msg)

    # -- Receiving ---------------------------------------------------------------- #
    def _receive_url(self) -> str:
        parts = urllib.parse.urlsplit(SIGNAL_API_URL)
        scheme = "wss" if parts.scheme == "https" else "ws"
        number = urllib.parse.quote(SIGNAL_NUMBER, safe="+")
        return f"{scheme}://{parts.netloc}{parts.path.rstrip('/')}/v1/receive/{number}"

    def _receiver_loop(self) -> None:
        backoff = 2
        while True:
            ws = None
            try:
                ws = WebSocketClient(self._receive_url(), timeout=30)
                log.info("Signal receiver connected – waiting for !request")
                self.receiver_connected = True
                backoff = 2
                while True:
                    raw = ws.recv()
                    if raw is None:
                        raise ConnectionError("closed by the server")
                    self.on_raw_message(raw)
            except Exception as exc:  # noqa: BLE001 - receiving must keep running
                log.warning("Signal receiver interrupted (%s) – retrying in %d s", exc, backoff)
            finally:
                if self.receiver_connected:
                    self.receiver_connected = False
                    self.receiver_down_since = time.time()
                if ws:
                    ws.close()
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)

    def on_raw_message(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except ValueError:
            return
        cmd = self.parse(_dict(data))
        if cmd is None:
            return
        # Drop direct messages from non-members right here: otherwise strangers would
        # e.g. get the spam-brake reply and could fill the command queue.
        if not cmd.in_group and not {i for i in (cmd.number, cmd.uuid) if i} & self._group_members():
            log.info("Direct message from a non-member ignored (%s)", _mask_number(cmd.sender))
            return
        if not self._throttle(cmd):
            return
        try:
            self._commands.put_nowait(cmd)
        except queue.Full:
            log.warning("Too many open requests – command dropped")

    def parse(self, data: dict) -> Command | None:
        """Signal envelope -> Command (or None if it is not a command for us)."""
        envelope = _dict(data.get("envelope") or _dict(data.get("params")).get("envelope"))
        # Formats (captured live from signal-cli-rest-api 0.101, json-rpc):
        #   other members:            envelope.dataMessage
        #   ... edited:               envelope.editMessage.dataMessage
        #   own account (phone):      envelope.syncMessage.sentMessage
        #   ... edited:               envelope.syncMessage.sentMessage.editMessage.dataMessage
        edit = _dict(envelope.get("editMessage"))
        message = _dict(envelope.get("dataMessage")) or _dict(edit.get("dataMessage"))
        own = False
        if not message:   # own message from another device of the same account
            sent = _dict(_dict(envelope.get("syncMessage")).get("sentMessage"))
            edit = _dict(sent.get("editMessage"))
            message = _dict(edit.get("dataMessage")) or sent
            own = bool(message)
        # For edits, quote the original message (that is what Signal shows)
        quote_ts = _to_int(edit.get("targetSentTimestamp")) or 0
        text = message.get("message")
        if not isinstance(text, str):
            return None
        # @mentions appear as placeholder characters (U+FFFC) in the text, e.g. "@Bot !request ..."
        text = text.replace("￼", " ").strip()
        first_word = text.split(None, 1)[0].lower() if text else ""
        if first_word not in _COMMANDS:
            # Reply (as a quote) to a selection list of the bot: just "2" instead of "!request 2"
            quote = _dict(message.get("quote"))
            quoted_bot = SIGNAL_NUMBER in (quote.get("authorNumber"), quote.get("author"))
            hint = _LIST_HINT.search(str(quote.get("text") or ""))
            auto = (text.lower() == "a" and hint is not None and hint.group(1) == "!request"
                    and t("auto_seasons_item") in str(quote.get("text") or ""))
            if not ((text.isdigit() or auto) and quoted_bot and hint):
                return None
            text = f"{hint.group(1)} {text}"

        timestamp = _to_int(message.get("timestamp") or envelope.get("timestamp")) or 0
        if timestamp and time.time() - timestamp / 1000 > REQUEST_MAX_AGE_SECONDS:
            log.info("Outdated command ignored")
            return None
        number = str(envelope.get("sourceNumber") or envelope.get("source") or "")
        uuid = str(envelope.get("sourceUuid") or "")
        if not (number or uuid):
            return None

        group_id = _dict(message.get("groupInfo")).get("groupId") or _dict(message.get("groupV2")).get("id")
        if group_id:
            if not self.group_id or group_id != self.group_id:
                return None                                  # another group
            in_group, reply_to = True, REQUEST_GROUP
        else:
            if own or not REQUEST_VIA_DM:
                return None                                  # own DMs to third parties / DMs disabled
            in_group, reply_to = False, number or uuid
        return Command(text=_clean(text, 300), number=number, uuid=uuid,
                       name=_plain(_clean(envelope.get("sourceName"), 60)) or t("someone"),
                       timestamp=timestamp, in_group=in_group, reply_to=reply_to,
                       quote_timestamp=quote_ts or timestamp)

    def _throttle(self, cmd: Command) -> bool:
        now = time.time()
        with self._state_lock:   # shared with _prune on the worker thread
            recent = [ts for ts in self._recent.get(cmd.sender, []) if now - ts < 60]
            if len(recent) >= COMMANDS_PER_MINUTE:
                warn = now - self._warned.get(cmd.sender, 0) > 60     # only notify once per minute
                if warn:
                    self._warned[cmd.sender] = now
            else:
                recent.append(now)
                self._recent[cmd.sender] = recent
                return True
        log.warning("Spam brake: command from %s ignored", _mask_number(cmd.sender))
        if warn:
            self._reply(cmd, t("slow_down"))
        return False

    # -- Processing ----------------------------------------------------------------- #
    def _prune(self) -> None:
        """Clean up expired selection lists and old counters (otherwise memory slowly grows)."""
        now = time.time()
        # one hour of grace, so "list expired" can still be reported
        for store in (self._pending, self._last_title, self._season_lists, self._retry_offers, self._fill_offers):
            for key in [k for k, v in store.items() if v[0] < now - 3600]:
                del store[key]
        self._expire_selections()
        with self._state_lock:   # _recent/_warned are written by _throttle on the receiver thread
            for key in [k for k, v in self._recent.items() if not v or now - v[-1] > 60]:
                del self._recent[key]
            for key in [k for k, ts in self._warned.items() if now - ts > 60]:
                del self._warned[key]
        for key in [k for k, v in self._adds.items() if not v or now - v[-1][0] > 86400]:
            del self._adds[key]

    def _worker_loop(self) -> None:
        while True:
            try:
                cmd = self._commands.get(timeout=min(SELECTION_CHECK_SECONDS, REQUEST_RETRY_INTERVAL))
            except queue.Empty:
                cmd = None
            with self._busy:
                if self._stopping:
                    continue
                if cmd is None:
                    try:   # also without new commands: expired selections remove their unpicked titles
                        self._expire_selections()
                    except Exception:  # noqa: BLE001
                        log.exception("Error while expiring release lists")
                    try:
                        self._run_waiting()
                    except Exception:  # noqa: BLE001
                        log.exception("Error while retrying waiting requests")
                    continue
                try:
                    self._prune()
                    self.handle(cmd)
                except Exception:  # noqa: BLE001
                    log.exception("Error while processing %r", cmd.text)
                    self._reply(cmd, t("internal_error"))

    def shutdown(self, seconds: float = 5.0) -> None:
        """The container stops (update, restart): open release lists only live in memory. Remove the titles
        the bot added for them now – after the restart nobody knows about them any more, and they would stay
        unmonitored in Radarr/Sonarr forever. Same checks as on expiry (never files, never monitored titles)."""
        deadline = time.time() + seconds
        locked = self._busy.acquire(timeout=2)   # let a running command finish (a release search may not)
        self._stopping = True
        try:
            for client in self.clients:
                client.timeout_cap = 2
            for sel in list(self._release_lists.values()):
                if time.time() > deadline:
                    log.warning("Shutdown: no time left to clean up %d open release list(s)", len(self._release_lists))
                    break
                self._expire(sel, "pick_restart")
            for job in self._waiting:   # only kept in memory – tell the requesters instead of silently forgetting
                self._reply(job.cmd, t("retry_restart", label=job.label))
            self._waiting.clear()
        finally:
            if locked:
                self._busy.release()

    def _reply(self, cmd: Command, text: str, poster: Poster | None = None) -> None:
        author = cmd.number or cmd.uuid
        quote_ts = cmd.quote_timestamp or cmd.timestamp
        quote = ({"quote_timestamp": quote_ts, "quote_author": author, "quote_message": cmd.text}
                 if quote_ts and author else None)
        self.relay.send(text, recipient=cmd.reply_to, quote=quote, poster=poster)

    def _group_members(self) -> frozenset[str]:
        now = time.time()
        fetched_at, members = self._members
        if now - fetched_at < 600:
            return members
        if not self.group_id:
            members = frozenset({REQUEST_GROUP})
        else:
            url = (f"{SIGNAL_API_URL}/v1/groups/{urllib.parse.quote(SIGNAL_NUMBER, safe='+')}/"
                   f"{urllib.parse.quote(REQUEST_GROUP, safe='=')}")
            try:
                with _SIGNAL_OPENER.open(urllib.request.Request(url), timeout=15) as resp:
                    data = _dict(json.loads(resp.read(MAX_BODY_BYTES)))
                members = frozenset(str(m) for m in _list(data.get("members")))
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not fetch group members: %s", exc)
                return members
        self._members = (now, members)
        return members

    @staticmethod
    def _where(cmd: Command) -> str:
        """Where finished downloads are announced, seen from the person asking."""
        if SEPARATE_REQUEST_GROUP:
            return t("in_announce_group")
        return t("here") if cmd.in_group else t("in_group")

    def _is_admin(self, cmd: Command) -> bool:
        return bool({i for i in (cmd.number, cmd.uuid) if i} & REQUEST_ADMINS)

    def _authorized(self, cmd: Command) -> bool:
        ids = {i for i in (cmd.number, cmd.uuid) if i}
        if REQUEST_ALLOWED_SENDERS and not ids & (REQUEST_ALLOWED_SENDERS | REQUEST_ADMINS):
            self._reply(cmd, t("not_allowed"))
            return False
        if not cmd.in_group and not ids & self._group_members():
            log.info("Direct message from a non-member ignored (%s)", _mask_number(cmd.sender))
            return False
        return True

    def handle(self, cmd: Command) -> None:
        if not self._authorized(cmd):
            return
        word, _, args = cmd.text.partition(" ")
        word, args = word.lower(), args.strip()
        if word in ("!help", "!hilfe") or (word == "!request" and not args):
            self._reply(cmd, t("usage"))
        elif word == "!id":
            self._cmd_id(cmd)
        elif word == "!request":
            if args.isdigit() and (self._season_choice(cmd, int(args)) or self._retry_choice(cmd, int(args))
                                   or self._fill_choice(cmd, int(args))):
                return
            if args.lower() == "a" and self._season_choice(cmd, 0, auto=True):
                return
            if not args.isdigit():
                self._season_lists.pop(cmd.sender, None)   # new search: the old season question no longer applies
                self._retry_offers.pop(cmd.sender, None)
                self._fill_offers.pop(cmd.sender, None)
            season = None
            match = _SEASON_SUFFIX.search(" " + args)
            if match:
                season, args = int(match.group(1)), (" " + args)[:match.start()].strip()
            cand = self._resolve(cmd, args, "!request", f" s{season}" if season is not None else "",
                                 offer_retry=True, season=season)
            if cand:
                self._add(cmd, cand, season)
        elif word == "!releases":
            self._cmd_releases(cmd, args)
        elif word == "!grab":
            self._cmd_grab(cmd, args)
        elif word in ("!more", "!mehr"):
            self._cmd_more(cmd)
        elif word == "!release":
            self._cmd_release(cmd, args)

    def _cmd_id(self, cmd: Command) -> None:
        """Send your own Signal IDs privately – needed for REQUEST_ADMINS/REQUEST_ALLOWED_SENDERS,
        especially for people who hide their phone number in Signal (then only the UUID counts)."""
        lines = [t("id_header")]
        if cmd.number:
            lines.append(t("id_number", value=cmd.number))
        if cmd.uuid:
            lines.append(t("id_uuid", value=cmd.uuid))
        if cmd.in_group:
            self._reply(cmd, t("id_sent"))
        self.relay.send("\n".join(lines), recipient=cmd.number or cmd.uuid)

    # -- Finding titles -------------------------------------------------------------- #
    def _resolve(self, cmd: Command, args: str, action: str, hint: str = "", *, offer_retry: bool = False,
                 season: int | None = None) -> Candidate | None:
        """Determine a title by list number or search. Several matches: send a list, return None.
        offer_retry (!request): the search failed because Radarr/Sonarr is down -> offer to search again later."""
        if args.isdigit():
            choice = int(args)
            expires, options = self._pending.get(cmd.sender, (0.0, []))
            if 1 <= choice <= len(options):
                if time.time() > expires:
                    self._pending.pop(cmd.sender, None)
                    self._reply(cmd, t("list_expired"))
                    return None
                self._pending.pop(cmd.sender, None)
                return options[choice - 1]

        found = self._search(cmd, args, action)
        if found is None:
            return None
        if not found.candidates:
            if offer_retry and found.down:
                self._offer_retry(WaitingRequest(cmd, None, query=args, season=season, arrs="/".join(found.down)),
                                  "\n".join(found.notes), "search_retry_choice")
                return None
            self._nothing_found(cmd, found)
            return None
        if len(found.exact) == 1 and not found.notes:
            return found.exact[0]
        self._show_results(cmd, found, action, hint)
        return None

    def _search(self, cmd: Command, args: str, action: str) -> SearchResult | None:
        """Search Radarr and/or Sonarr ("film"/"serie" first = only one of them). None = already answered."""
        query, wanted = args, None
        first, _, rest = args.partition(" ")
        if first.lower() in _KIND_WORDS and rest.strip():
            wanted, query = _KIND_WORDS[first.lower()], rest
        query = _clean(query, 100)
        if len(query) < 2:
            self._reply(cmd, t("title_missing", action=action))
            return None
        clients = [c for c in self.clients if wanted in (None, c.kind)]
        if not clients:
            self._reply(cmd, t("cannot_request", kind=t("movies") if wanted == "radarr" else t("shows")))
            return None

        title, year = query, None
        match = _TRAILING_YEAR.match(query)
        if match:
            title, year = match.group(1), int(match.group(2))

        found = SearchResult(query, title, year, clients)
        for client in clients:
            try:
                items = client.lookup(query)
                if not items and year:
                    # e.g. Sonarr doesn't find "Title 2022" but does find "Title" -> check the year afterwards
                    items = client.lookup(title)
                found.candidates += [Candidate(client, item) for item in items[:10]]
            except ArrError as exc:
                found.notes.append(exc.user_msg)
                if exc.retryable:
                    found.down.append(client.name)
        found.exact = [c for c in found.candidates
                       if _norm(c.title) == _norm(title) and (year is None or c.year == year)]
        return found

    def _nothing_found(self, cmd: Command, found: SearchResult, header: str = "") -> None:
        text = "\n".join(found.notes) if found.notes else t("nothing_found", query=_plain(found.query))
        if _EPISODE_TAG.search(found.query) or found.query.count(".") >= 3:   # looks like a release name
            text += "\n" + t("tip_release", query=_plain(found.query))
        self._reply(cmd, (header + "\n" if header else "") + text)

    def _show_results(self, cmd: Command, found: SearchResult, action: str, hint: str, header: str = "") -> None:
        per_kind = 4 if len(found.clients) > 1 else 8
        shown, counts = [], {}
        for cand in found.exact + [c for c in found.candidates if c not in found.exact]:
            if counts.get(cand.client.kind, 0) < per_kind and len(shown) < 8:
                shown.append(cand)
                counts[cand.client.kind] = counts.get(cand.client.kind, 0) + 1
        self._pending[cmd.sender] = (time.time() + SELECTION_TTL_SECONDS, shown)
        self._season_lists.pop(cmd.sender, None)      # a new result list replaces an open season question
        self._retry_offers.pop(cmd.sender, None)      # ... and an open retry question
        self._fill_offers.pop(cmd.sender, None)       # ... and an open question about missing episodes
        lines = ([header] if header else []) + [t("results", query=_plain(found.query))]
        lines += [f"{i}. {c.label(details=True)}" + (t("already_there") if c.exists else "")
                  for i, c in enumerate(shown, 1)]
        lines += ["", t("reply_with", action=action, hint=hint, minutes=SELECTION_TTL_SECONDS // 60 or 1)]
        lines += found.notes
        self._reply(cmd, "\n".join(lines))

    # -- Limit (counted per title, admins unlimited) ------------------------------------ #
    def _limit_reached(self, cmd: Command, key: str) -> bool:
        if REQUEST_LIMIT_PER_DAY <= 0 or self._is_admin(cmd):
            return False
        now = time.time()
        history = [(ts, k) for ts, k in self._adds.get(cmd.sender, []) if now - ts < 86400]
        self._adds[cmd.sender] = history
        keys = {k for _, k in history}
        if key in keys or len(keys) < REQUEST_LIMIT_PER_DAY:
            return False
        self._reply(cmd, t("limit", count=len(keys), limit=REQUEST_LIMIT_PER_DAY))
        return True

    def _count(self, cmd: Command, cand: Candidate) -> None:
        self._adds.setdefault(cmd.sender, []).append((time.time(), cand.key))
        self.relay.note_requester(cand.key, cmd.name)

    # -- Shows: choose seasons ------------------------------------------------------------ #
    def _season_overview(self, cand: Candidate) -> tuple[list[int], dict[int, dict]]:
        """Season numbers (without specials) and – for shows in the library – state per season."""
        seasons = cand.item.get("seasons")
        if cand.exists:
            try:
                seasons = cand.client.series(_to_int(cand.item.get("id")) or 0).get("seasons")
            except ArrError:
                pass   # then without details
        info = {}
        for season in _list(seasons):
            season = _dict(season)
            number = _to_int(season.get("seasonNumber"))
            if number and number > 0:
                info[number] = season
        return sorted(info), info

    @staticmethod
    def _season_complete(season: dict) -> bool:
        stats = _dict(season.get("statistics"))
        total = _to_int(stats.get("totalEpisodeCount")) or 0
        return total > 0 and (_to_int(stats.get("episodeFileCount")) or 0) >= total

    def _ask_season(self, cmd: Command, cand: Candidate, numbers: list[int], info: dict[int, dict],
                    header: str = "") -> None:
        self._season_lists[cmd.sender] = (time.time() + SELECTION_TTL_SECONDS, cand, numbers)
        self._retry_offers.pop(cmd.sender, None)
        self._fill_offers.pop(cmd.sender, None)
        lines = ([header] if header else []) + [t("which_season_q", label=cand.label()), t("all_seasons_item")]
        for n in numbers:
            season = info.get(n, {})
            total = _to_int(_dict(season.get("statistics")).get("totalEpisodeCount"))
            line = t("season_item", n=n) + (t("episodes_count", count=total) if total else "")
            if self._season_complete(season):
                line += t("season_available")
            elif cand.exists and season.get("monitored"):
                line += t("season_requested")
            lines.append(line)
        lines += [t("auto_seasons_item"), "",
                  t("reply_with", action="!request", hint="", minutes=SELECTION_TTL_SECONDS // 60 or 1)
                  + t("auto_reply")]
        self._reply(cmd, "\n".join(lines), poster=cand.poster())

    def _season_choice(self, cmd: Command, choice: int, auto: bool = False) -> bool:
        """'!request <no.>' after a season question. False = no matching season question open.
        auto=True ('!request A'): all seasons, each with its highest-scoring release, without lists."""
        expires, cand, numbers = self._season_lists.get(cmd.sender, (0.0, None, []))
        if cand is None or (choice != 0 and choice not in numbers):
            return False
        self._season_lists.pop(cmd.sender, None)
        if time.time() > expires:
            self._reply(cmd, t("season_list_expired"))
            return True
        self._add_series(cmd, cand, set(numbers) if choice == 0 else {choice}, numbers, auto=auto)
        return True

    def _add_series(self, cmd: Command, cand: Candidate, chosen: set[int], numbers: list[int],
                    auto: bool = False) -> None:
        info: dict[int, dict] = {}
        if cand.exists:
            _, info = self._season_overview(cand)
            if chosen and all(self._season_complete(info.get(n, {})) for n in chosen):
                if len(chosen) > 1 and chosen == set(numbers):
                    what = t("what_all")
                elif len(chosen) == 1:
                    what = t("what_one", n=next(iter(chosen)))
                else:
                    what = t("what_many", numbers=", ".join(map(str, sorted(chosen))))
                self._reply(cmd, t("season_complete", label=cand.label(), what=what))
                return
        if self._limit_reached(cmd, cand.key):
            return
        where = self._where(cmd)
        if not chosen:
            # No season known yet (show hasn't started): there are no season packs to pick from ->
            # Sonarr downloads the episodes as they air (SONARR_MONITOR)
            try:
                if cand.exists:
                    cand.client.monitor_seasons(_to_int(cand.item.get("id")) or 0, set(), search=True)
                else:
                    cand.item = dict(cand.item, **cand.client.add(cand.item, search=True))
            except ArrError as exc:
                self._add_failed(cmd, cand, exc, retry=True)
                return
            self._count(cmd, cand)
            log.info("Requested by %s: %s (no seasons yet) -> Sonarr", _mask_number(cmd.sender), cand.label())
            self._reply(cmd, t("series_later", label=cand.label(), where=where), poster=cand.poster())
            return
        added_now = False
        if not cand.exists:
            try:   # nothing monitored: Sonarr must not download anything before a release is picked
                cand.item = dict(cand.item, **cand.client.add(cand.item, search=False, monitored=False))
            except ArrError as exc:
                self._add_failed(cmd, cand, exc, retry=True, seasons=set(chosen))
                return
            added_now = True
            cand.client.wait_for_episodes(_to_int(cand.item.get("id")) or 0)
        todo = [n for n in sorted(chosen) if not self._season_complete(info.get(n, {}))]
        self._offer(Selection(cmd, cand, seasons=todo, added_now=added_now, mandatory=True, auto=auto))

    def _add_failed(self, cmd: Command, cand: Candidate, exc: ArrError, *, retry: bool = False,
                    seasons: set[int] | None = None) -> None:
        """retry=True (!request): Radarr/Sonarr down -> offer "0 = cancel, 1 = request once it works again"."""
        if exc.already_exists:
            self._reply(cmd, t("already_in_arr", label=cand.label(), arr=cand.client.name))
        elif retry and exc.retryable:
            self._offer_retry(WaitingRequest(cmd, cand, seasons), exc.user_msg, "retry_choice", cand.poster())
        else:
            self._reply(cmd, exc.user_msg)

    def _offer_retry(self, offer: WaitingRequest, text: str, choice: str, poster: Poster | None = None) -> None:
        self._retry_offers[offer.cmd.sender] = (time.time() + SELECTION_TTL_SECONDS, offer)
        text += t(choice, arr=offer.arr) + "\n\n" \
            + t("reply_with", action="!request", hint="", minutes=SELECTION_TTL_SECONDS // 60 or 1)
        self._reply(offer.cmd, text, poster=poster)

    # -- Retry once Radarr/Sonarr work again ------------------------------------------------ #
    def _retry_choice(self, cmd: Command, choice: int) -> bool:
        """'!request 0|1' after a failed search or add. False = no retry question open."""
        expires, offer = self._retry_offers.get(cmd.sender, (0.0, None))
        if offer is None or choice not in (0, 1):
            return False
        self._retry_offers.pop(cmd.sender, None)
        if time.time() > expires:
            self._reply(cmd, t("retry_offer_expired"))
        elif choice == 0:
            self._reply(cmd, t("retry_cancelled", label=offer.label))
        elif any(j.cmd.sender == cmd.sender and j.key == offer.key for j in self._waiting):
            self._reply(cmd, t("retry_waiting", label=offer.label))
        elif (REQUEST_LIMIT_PER_DAY > 0 and not self._is_admin(cmd)
              and sum(j.cmd.sender == cmd.sender for j in self._waiting) >= REQUEST_LIMIT_PER_DAY):
            # one person must not fill the shared waiting list (searches don't count towards the limit yet)
            self._reply(cmd, t("retry_too_many", limit=REQUEST_LIMIT_PER_DAY))
        elif len(self._waiting) >= MAX_RETRY_REQUESTS:
            self._reply(cmd, t("retry_full"))
        elif offer.cand is None or not self._limit_reached(cmd, offer.cand.key):
            now = time.time()
            offer.next_try, offer.give_up = now + REQUEST_RETRY_INTERVAL, now + REQUEST_RETRY_WINDOW
            self._waiting.append(offer)
            log.info("Request waits for %s by %s: %s", offer.arr, _mask_number(cmd.sender), offer.label)
            self._reply(cmd, t("retry_queued" if offer.cand else "search_queued", label=offer.label,
                               every=_fmt_duration(REQUEST_RETRY_INTERVAL),
                               duration=_fmt_duration(REQUEST_RETRY_WINDOW)))
        return True

    def _run_waiting(self) -> None:
        """Try the waiting requests that are due. One failure per Radarr/Sonarr is enough: the others for the
        same one are postponed without another attempt. A failed one moves to the end of the line, so one
        broken title can't keep the others from ever being tried."""
        now = time.time()
        down: set[str] = set()
        for job in [j for j in self._waiting if j.next_try <= now]:
            if job.arr in down:
                job.next_try = now + REQUEST_RETRY_INTERVAL
                continue
            try:
                self._attempt(job)
            except ArrError as exc:
                if exc.retryable and time.time() < job.give_up:
                    down.add(job.arr)
                    job.next_try = time.time() + REQUEST_RETRY_INTERVAL
                    self._waiting.remove(job)
                    self._waiting.append(job)
                    log.info("%s still not working, %s keeps waiting", job.arr, job.label)
                    continue
                self._waiting.remove(job)
                if exc.retryable:
                    log.info("Waiting request given up: %s", job.label)
                    self._reply(job.cmd, t("retry_gave_up", arr=job.arr, label=job.label,
                                           duration=_fmt_duration(REQUEST_RETRY_WINDOW)))
                else:
                    self._reply(job.cmd, t("retry_failed", label=job.label) + "\n" + exc.user_msg)
                continue
            if job in self._waiting:
                self._waiting.remove(job)

    def _attempt(self, job: WaitingRequest) -> None:
        """One attempt. Raises ArrError (retryable = keep waiting); otherwise the requester has been answered."""
        if job.cand is None and not self._retry_search(job):
            return
        cand = job.cand
        # Checked again here: waiting titles only count towards the limit once they are added, so
        # someone could otherwise queue more titles during an outage than the limit allows
        if self._limit_reached(job.cmd, cand.key):
            log.info("Waiting request dropped, daily limit reached: %s", cand.label())
            return
        if self._retry_add(job):
            self._reply(job.cmd, t("movie_available", label=cand.label()))
            return
        self._count(job.cmd, cand)
        log.info("Waiting request done for %s: %s -> %s", _mask_number(job.cmd.sender), cand.label(), cand.client.name)
        hint = _release_hint(cand.item) if cand.is_movie else ""
        self._reply(job.cmd, t("retry_done", label=cand.label(), arr=cand.client.name, where=self._where(job.cmd),
                               hint=hint), poster=cand.poster())

    def _retry_search(self, job: WaitingRequest) -> bool:
        """Search again. True = exactly one match that can be requested right away (job.cand is set now).
        Otherwise the requester gets the result list, the season question or "nothing found"."""
        found = self._search(job.cmd, job.query, "!request")
        if found is None:
            return False
        if not found.candidates and found.down:
            raise ArrError(found.notes[0], retryable=True)
        back = t("search_back", arr=job.arrs)
        if not found.candidates:
            self._nothing_found(job.cmd, found, back)
            return False
        if len(found.exact) != 1 or found.notes:
            hint = f" s{job.season}" if job.season is not None else ""
            self._show_results(job.cmd, found, "!request", hint, back)
            return False
        cand = found.exact[0]
        seasons = None
        if not cand.is_movie:
            numbers, info = self._season_overview(cand)
            if job.season is not None:
                seasons = {job.season}
            elif len(numbers) > 1:   # which season(s)? Only the requester can say
                self._ask_season(job.cmd, cand, numbers, info, back)
                return False
            elif numbers:
                seasons = set(numbers)
        job.cand, job.seasons = cand, seasons   # the daily limit is checked in _attempt
        return True

    @staticmethod
    def _retry_add(job: WaitingRequest) -> bool:
        """Add the title monitored with a search. Already there (e.g. the timed-out add went through after all,
        unmonitored): monitor and search it. Returns True if the movie is already downloaded."""
        cand, client = job.cand, job.cand.client
        try:
            cand.item = dict(cand.item, **client.add(cand.item, search=True, seasons=job.seasons))
            return False
        except ArrError as exc:
            if not exc.already_exists:
                raise
        existing = client.find(cand.item)
        if not existing:
            raise ArrError(t("not_found_in_arr", label=cand.label(), arr=client.name))
        cand.item = dict(cand.item, **existing)
        item_id = _to_int(existing.get("id")) or 0
        if cand.is_movie:
            if existing.get("hasFile"):
                return True
            client.monitor_movie(item_id)
        else:
            client.monitor_seasons(item_id, job.seasons or set(), search=True)
        return False

    # -- !request -------------------------------------------------------------------------- #
    def _add(self, cmd: Command, cand: Candidate, season: int | None = None) -> None:
        self._last_title[cmd.sender] = (time.time() + 3600, cand)
        if not cand.is_movie:
            numbers, info = self._season_overview(cand)
            if season is not None:
                if season not in numbers:
                    known = ", ".join(map(str, numbers)) or t("none")
                    self._reply(cmd, t("no_such_season", label=cand.label(), season=season, known=known))
                    return
                self._add_series(cmd, cand, {season}, numbers)
            elif len(numbers) > 1:
                self._ask_season(cmd, cand, numbers, info)
            else:
                self._add_series(cmd, cand, set(numbers), numbers)   # only one season -> no question
            return
        if cand.exists:
            # The search doesn't report hasFile/monitored reliably for existing movies -> ask directly
            try:
                movie = cand.client.movie(_to_int(cand.item.get("id")) or 0)
            except ArrError as exc:
                self._reply(cmd, exc.user_msg)
                return
            if movie.get("hasFile"):
                self._reply(cmd, t("movie_available", label=cand.label()))
                return
            if movie.get("monitored"):
                self._reply(cmd, t("movie_searching", label=cand.label(), hint=_release_hint(movie)))
                return
            # in Radarr but unmonitored -> offer the release list like for a new movie
            if self._limit_reached(cmd, cand.key):
                return
            cand.item = dict(cand.item, **movie)
            self._offer(Selection(cmd, cand, mandatory=True))
            return
        if self._limit_reached(cmd, cand.key):
            return
        try:   # unmonitored: Radarr must not download anything before a release is picked
            cand.item = dict(cand.item, **cand.client.add(cand.item, search=False, monitored=False))
        except ArrError as exc:
            self._add_failed(cmd, cand, exc, retry=True)
            return
        log.info("Added unmonitored for the release choice by %s: %s", _mask_number(cmd.sender), cand.label())
        self._offer(Selection(cmd, cand, added_now=True, mandatory=True))

    # -- !releases ------------------------------------------------------------------------- #
    def _cmd_releases(self, cmd: Command, args: str) -> None:
        season = None
        match = _SEASON_SUFFIX.search(" " + args)
        if match:
            season, args = int(match.group(1)), (" " + args)[:match.start()].strip()
        season_hint = f" s{season}" if season is not None else ""
        if args:
            cand = self._resolve(cmd, args, "!releases", season_hint)
        else:
            expires, cand = self._last_title.get(cmd.sender, (0.0, None))
            if not cand or time.time() > expires:
                self._reply(cmd, t("which_title"))
                return
        if not cand:
            return
        self._last_title[cmd.sender] = (time.time() + 3600, cand)
        if not cand.is_movie and season is None:
            seasons = sorted(n for n in (_to_int(_dict(s).get("seasonNumber")) for s in _list(cand.item.get("seasons")))
                             if n)
            known = t("available_seasons", numbers=", ".join(map(str, seasons))) if seasons else ""
            self._reply(cmd, t("which_season", label=cand.label(), known=known))
            return
        added_now = False
        if not cand.exists:
            # The release search needs the title in Radarr/Sonarr – add it unmonitored, it is only
            # monitored once a release is picked (otherwise removed again when the list expires)
            if self._limit_reached(cmd, cand.key):
                return
            try:
                cand.item = dict(cand.item, **cand.client.add(cand.item, search=False, monitored=False))
            except ArrError as exc:
                self._add_failed(cmd, cand, exc)
                return
            added_now = True
            if not cand.is_movie:
                cand.client.wait_for_episodes(_to_int(cand.item.get("id")) or 0)
        self._offer(Selection(cmd, cand, seasons=[season] if season is not None else [], added_now=added_now))

    def _search_releases(self, cmd: Command, cand: Candidate, season: int | None,
                         episode_id: int | None = None, what: str = "") -> list[dict] | None:
        what = what or cand.label() + (t("season_suffix", n=season) if season is not None and not episode_id else "")
        self._reply(cmd, t("searching_releases", what=what))
        item_id = _to_int(cand.item.get("id"))
        if not item_id:
            self._reply(cmd, t("not_found_in_arr", label=cand.label(), arr=cand.client.name))
            return None
        try:
            return cand.client.releases(item_id, season, episode_id)
        except ArrError as exc:
            self._reply(cmd, exc.user_msg)
            return None

    # -- Release selection (mandatory for !request) ------------------------------------------ #
    def _offer(self, sel: Selection) -> None:
        """Show the next release list of a selection – nothing is downloaded until the user picks one.
        Shows: season packs only, one list per season, one after another. Members only see releases
        that match the quality profile. No matching release (mandatory): monitor, so Radarr/Sonarr
        download it on their own as soon as one shows up."""
        cmd, cand = sel.cmd, sel.cand
        if sel.episode_queue:
            self._offer_episodes(sel)
            return
        while True:
            if not cand.is_movie:
                if not sel.seasons:
                    self._close(sel)
                    return
                sel.season = sel.seasons.pop(0)
            releases = self._search_releases(cmd, cand, sel.season)
            if releases is None:
                self._close(sel)
                return
            packs = [r for r in releases if cand.is_movie or r.get("fullSeason")]
            if sel.auto:
                # Only releases that match the quality profile – also for admins, nobody checks the pick.
                # Most points wins; on a tie the first one, i.e. Radarr/Sonarr's own order.
                approved = [r for r in packs if r.get("approved")]
                if approved:
                    if not self._grab(cmd, sel, max(approved, key=_score), next_list=False):
                        self._close(sel)   # the requester was told why (e.g. daily limit)
                        return
                    continue
            visible = [r for r in packs if self._is_admin(cmd) or r.get("approved")]
            if visible:
                self._present(sel, visible)
                return
            hidden = len(packs)
            extra = t("no_releases_hidden", count=hidden) if hidden else ""
            what = cand.label() + (t("season_suffix", n=sel.season) if sel.season is not None else "")
            if not sel.mandatory:
                self._reply(cmd, t("no_releases", label=what, extra=extra))
                self._close(sel)
                return
            if not self._monitor_later(sel, what, extra):
                self._close(sel)
                return
            if cand.is_movie:
                self._close(sel)
                return

    def _monitor_later(self, sel: Selection, what: str, extra: str) -> bool:
        """No matching release right now: monitor (+ search), Radarr/Sonarr then download it later."""
        cmd, cand = sel.cmd, sel.cand
        item_id = _to_int(cand.item.get("id")) or 0
        try:
            if cand.is_movie:
                cand.client.monitor_movie(item_id)
            else:
                cand.client.monitor_seasons(item_id, {sel.season or 0}, search=True)
        except ArrError as exc:
            self._reply(cmd, exc.user_msg)
            return False
        self._commit(cmd, sel)
        log.info("No matching release, monitored for later by %s: %s", _mask_number(cmd.sender), what)
        hint = _release_hint(cand.item) if cand.is_movie else ""
        self._reply(cmd, t("auto_later", what=what, extra=extra, arr=cand.client.name,
                           where=self._where(cmd), hint=hint), poster=cand.poster())
        return True

    def _present(self, sel: Selection, visible: list[dict], header: str = "") -> None:
        sel.releases = visible[:MAX_RELEASES_KEPT]
        sel.shown = 0
        sel.header = header
        self._store_selection(sel)
        self._send_page(sel, sel.cmd)

    def _send_page(self, sel: Selection, cmd: Command) -> None:
        """Next page of the release list. Numbers continue across pages, so "!grab 12" works on page 2."""
        cand = sel.cand
        start = sel.shown
        page = sel.releases[start:start + max(RELEASES_SHOWN, 1)]
        sel.shown = start + len(page)
        sel.expires = time.time() + SELECTION_TTL_SECONDS
        total = len(sel.releases)
        season_txt = t("season_suffix", n=sel.season) if sel.season is not None and not sel.episode_id else ""
        if sel.episode_no is not None:
            season_txt = t("episode_suffix", episode=_fmt_episodes(sel.season or 0, [sel.episode_no]))
        if start == 0 and sel.header:
            header = sel.header
        else:
            header = t("releases_header", label=cand.label(), season=season_txt)
        if total > len(page) or start:   # "(9–16 of 40)" before the closing colon of the header
            colon = header.endswith(":")
            header = header.rstrip(":") + t("page_range", first=start + 1, last=sel.shown, total=total) \
                + (":" if colon else "")
        lines = [header]
        lines += [_release_lines(i, r) for i, r in enumerate(page, start + 1)]
        remaining = total - sel.shown
        lines += ["", t("grab_hint", minutes=SELECTION_TTL_SECONDS // 60 or 1)
                  + (t("more_hint", count=remaining) if remaining > 0 else "")]
        if sel.mandatory or sel.added_now:
            lines.append(t("pick_hint"))
        self._reply(cmd, "\n".join(lines))

    def _open_selection(self, cmd: Command) -> Selection | None:
        """The sender's open release list – or None after telling them why there is none."""
        sel = self._release_lists.get(cmd.sender)
        if sel is None or not sel.releases:
            self._reply(cmd, t("no_release_list"))
            return None
        if time.time() > sel.expires:
            if not self._expire(sel):
                self._reply(cmd, t("release_list_expired"))
            return None
        return sel

    def _cmd_more(self, cmd: Command) -> None:
        sel = self._open_selection(cmd)
        if sel is None:
            return
        if sel.shown >= len(sel.releases):
            self._reply(cmd, t("no_more_releases", count=sel.shown))
            return
        self._send_page(sel, cmd)

    def _store_selection(self, sel: Selection) -> None:
        """A new list replaces the sender's open one. Its unpicked title is removed again – unless it
        is the same title (e.g. "!releases" again), then the new list takes over the cleanup."""
        old = self._release_lists.get(sel.cmd.sender)
        if old is not None and old is not sel and not old.committed:
            if old.cand.key == sel.cand.key:
                sel.added_now = sel.added_now or old.added_now
            else:
                self._remove_unpicked(old)
        self._release_lists[sel.cmd.sender] = sel

    def _commit(self, cmd: Command, sel: Selection) -> None:
        """Something was grabbed or monitored: the title stays and counts towards the daily limit."""
        if not sel.committed:
            self._count(cmd, sel.cand)
        sel.committed = True

    def _close(self, sel: Selection) -> None:
        """No further list for this selection: if nothing was picked, remove a title the bot added."""
        if self._release_lists.get(sel.cmd.sender) is sel:
            del self._release_lists[sel.cmd.sender]
        if not sel.committed:
            self._remove_unpicked(sel)

    def _remove_unpicked(self, sel: Selection) -> bool:
        """Remove a title the bot added for a release choice that nobody picked. Checks Radarr/Sonarr first:
        if it is monitored or has files by now (another request, an admin), it stays."""
        if not sel.added_now or sel.committed:
            return False
        sel.added_now = False
        cand = sel.cand
        item_id = _to_int(cand.item.get("id")) or 0
        try:
            current = cand.client.movie(item_id) if cand.is_movie else cand.client.series(item_id)
        except ArrError as exc:
            log.warning("Could not check %s before removing it: %s", cand.label(), exc.user_msg)
            return False
        files = _to_int(_dict(current.get("statistics")).get("episodeFileCount")) or 0
        if current.get("monitored") or current.get("hasFile") or files:
            return False
        return self._rollback(cand, True)

    def _expire_selections(self) -> None:
        now = time.time()
        for sel in [s for s in self._release_lists.values() if now > s.expires]:
            self._expire(sel)

    def _expire(self, sel: Selection, reason: str = "pick_expired") -> bool:
        """Release list expired (or the bot stops) without a pick. Returns True if the user was told."""
        if self._release_lists.get(sel.cmd.sender) is sel:
            del self._release_lists[sel.cmd.sender]
        removed = self._remove_unpicked(sel)
        if not (sel.mandatory or removed):
            return False
        left = ([sel.season] if sel.season is not None else []) + sel.seasons
        if len(left) > 1:
            what = sel.cand.label() + " – " + t("what_many", numbers=", ".join(map(str, left)))
        else:
            what = sel.cand.label() + (t("season_suffix", n=left[0]) if left else "")
        text = t(reason, what=what)
        if removed:
            text += t("pick_expired_removed", label=sel.cand.label(), arr=sel.cand.client.name)
        log.info("Release list %s without a pick: %s%s", "closed on shutdown" if reason == "pick_restart" else "expired",
                 what, " (title removed)" if removed else "")
        self._reply(sel.cmd, text)
        return True

    # -- !grab -------------------------------------------------------------------------- #
    def _cmd_grab(self, cmd: Command, args: str) -> None:
        if not args.isdigit():
            self._reply(cmd, t("grab_usage"))
            return
        sel = self._open_selection(cmd)
        if sel is None:
            return
        choice = int(args)
        if not 1 <= choice <= sel.shown:
            self._reply(cmd, t("pick_range", count=sel.shown))
            return
        self._grab(cmd, sel, sel.releases[choice - 1])

    def _grab(self, cmd: Command, sel: Selection, release: dict, next_list: bool = True) -> bool:
        """next_list=False: the caller offers the next season itself (automatic choice)."""
        cand = sel.cand
        title = _plain(_clean(release.get("title"), 120))
        if not release.get("approved") and not self._is_admin(cmd):
            self._reply(cmd, t("admin_only", title=title, reason=_plain(_rejection(release))))
            return False
        if self._limit_reached(cmd, cand.key):
            return False
        try:
            cand.client.grab(release)
        except ArrError as exc:
            if exc.status == 404:
                self._reply(cmd, t("not_in_cache", arr=cand.client.name))
            else:
                self._reply(cmd, exc.user_msg)
            return False
        self._monitor_after_grab(sel)
        self._commit(cmd, sel)
        if self._release_lists.get(cmd.sender) is sel:
            del self._release_lists[cmd.sender]
        log.info("Release grabbed by %s: %s (%s)", _mask_number(cmd.sender), title, cand.label())
        override = "" if release.get("approved") else t("admin_override")
        self._reply(cmd, t("downloading", title=title, label=cand.label(), override=override,
                           where=self._where(cmd)))
        if (sel.seasons or sel.episode_queue) and next_list:   # "0 = all seasons" / missing episodes: next list
            sel.cmd = cmd
            self._offer(sel)
        return True

    @staticmethod
    def _monitor_after_grab(sel: Selection) -> None:
        """Monitor what was grabbed WITHOUT a new search (no second download) – so Radarr/Sonarr
        import it, keep it and upgrade it within the profile."""
        cand = sel.cand
        item_id = _to_int(cand.item.get("id")) or 0
        try:
            if cand.is_movie:
                cand.client.set_movie_monitored(item_id)
            elif sel.episode_id:
                cand.client.monitor_episodes(item_id, [sel.episode_id])
            elif sel.season is not None:
                cand.client.monitor_seasons(item_id, {sel.season}, search=False)
        except ArrError as exc:
            log.warning("Could not monitor %s after the grab: %s", cand.label(), exc.user_msg)

    def _grab_episodes(self, cmd: Command, sel: Selection, episodes: list[tuple[bool, list[int], dict]],
                       group: str) -> bool:
        """Grab the single episodes of a season pack name (one release per episode; preferred: the exact name,
        then more points, then more seeders). Only releases that match the profile – there is no list
        to look at, not even for admins. Then the season is monitored without a search, like after a pack."""
        cand, season = sel.cand, sel.season or 0

        def rank(entry: tuple[bool, list[int], dict]) -> tuple:
            exact, _, release = entry
            return (not exact, -_score(release), -(_to_int(release.get("seeders")) or 0))

        chosen, covered = [], set()
        for _, numbers, release in sorted((e for e in episodes if e[2].get("approved")), key=rank):
            if not set(numbers) <= covered:
                chosen.append((numbers, release))
                covered |= set(numbers)
        rejected = {n for _, numbers, release in episodes if not release.get("approved") for n in numbers} - covered
        if not chosen:
            self._reply(cmd, t("episodes_none_approved", group=group, label=cand.label() + t("season_suffix", n=season),
                               episodes=_fmt_episodes(season, rejected)))
            return False
        if self._limit_reached(cmd, cand.key):
            return False
        grabbed, failed, error = set(), set(), ""
        for numbers, release in sorted(chosen, key=lambda c: c[0]):
            try:
                cand.client.grab(release)
                grabbed |= set(numbers)
            except ArrError as exc:
                failed |= set(numbers)
                error = error or exc.user_msg
        if not grabbed:
            self._reply(cmd, error)
            return False
        self._monitor_after_grab(sel)
        self._commit(cmd, sel)
        log.info("Episodes grabbed by %s: %s %s (%s)", _mask_number(cmd.sender), cand.label(),
                 _fmt_episodes(season, grabbed), group)
        # The season's episodes in Sonarr: which ones are out but still missing, which ones aren't out yet
        aired: dict[int, int] = {}   # number -> episode id (out, no file yet)
        unaired: set[int] = set()
        try:
            now = time.time()
            for ep in cand.client.episodes(_to_int(cand.item.get("id")) or 0, season):
                number, ep_id = _to_int(ep.get("episodeNumber")), _to_int(ep.get("id"))
                if not number or not ep_id or ep.get("hasFile"):
                    continue
                aired_at = _parse_utc(ep.get("airDateUtc"))
                if aired_at is not None and aired_at <= now:
                    aired[number] = ep_id
                else:
                    unaired.add(number)
        except ArrError as exc:
            log.warning("Episodes of %s not readable: %s", cand.label(), exc.user_msg)
        missing = set(aired) - grabbed - failed - rejected
        text = t("episodes_downloading", episodes=_fmt_episodes(season, grabbed), group=group,
                 label=cand.label(), where=self._where(cmd))
        for key, numbers in (("episodes_failed", failed), ("episodes_rejected", rejected),
                             ("episodes_missing", missing), ("episodes_unaired", unaired - grabbed)):
            if numbers:
                text += t(key, episodes=_fmt_episodes(season, numbers))
        self._reply(cmd, text)
        fill = sorted((n, ep_id) for n, ep_id in aired.items() if n not in grabbed)
        if fill:
            self._ask_fill(cmd, cand, season, fill)
        return True

    # -- Missing episodes: download them from other releases? ------------------------------- #
    def _ask_fill(self, cmd: Command, cand: Candidate, season: int, fill: list[tuple[int, int]]) -> None:
        self._fill_offers[cmd.sender] = (time.time() + SELECTION_TTL_SECONDS, cand, season, fill)
        self._season_lists.pop(cmd.sender, None)
        self._retry_offers.pop(cmd.sender, None)
        self._reply(cmd, "\n".join([
            t("fill_q", label=cand.label(), episodes=_fmt_episodes(season, [n for n, _ in fill])),
            t("fill_items"), "",
            t("reply_with", action="!request", hint="", minutes=SELECTION_TTL_SECONDS // 60 or 1)]))

    def _fill_choice(self, cmd: Command, choice: int) -> bool:
        """'!request 0|1|2' after the question about missing episodes. False = no such question open."""
        expires, cand, season, fill = self._fill_offers.get(cmd.sender, (0.0, None, 0, []))
        if cand is None or choice not in (0, 1, 2):
            return False
        self._fill_offers.pop(cmd.sender, None)
        if time.time() > expires:
            self._reply(cmd, t("fill_expired"))
        elif choice == 0:
            self._reply(cmd, t("fill_declined", label=cand.label()))
        else:
            # The title is already committed (episodes were grabbed): nothing to clean up afterwards
            sel = Selection(cmd, cand, season=season, episode_queue=list(fill), auto=choice == 2, committed=True)
            self._offer(sel)
        return True

    def _offer_episodes(self, sel: Selection) -> None:
        """Missing episodes one by one. Manually: one release list per episode (single episodes only, members:
        profile matches only). Automatically: per episode the approved release with the most points, one
        summary at the end. Without a matching release the episode is left to Sonarr (the season is monitored)."""
        cmd, cand, season = sel.cmd, sel.cand, sel.season or 0
        item_id = _to_int(cand.item.get("id")) or 0
        if sel.auto:
            self._reply(cmd, t("fill_searching", episodes=_fmt_episodes(season, [n for n, _ in sel.episode_queue])))
        grabbed: list[str] = []
        none: list[int] = []
        while sel.episode_queue:
            number, ep_id = sel.episode_queue.pop(0)
            sel.episode_id, sel.episode_no = ep_id, number
            what = _fmt_episodes(season, [number])
            if sel.auto:
                try:
                    releases = cand.client.releases(item_id, season, ep_id)
                except ArrError as exc:
                    self._reply(cmd, exc.user_msg)
                    break
            else:
                releases = self._search_releases(cmd, cand, season, ep_id, what=cand.label() + t(
                    "episode_suffix", episode=what))
                if releases is None:
                    break
            singles = [r for r in releases if not r.get("fullSeason")]
            if sel.auto:
                approved = [r for r in singles if r.get("approved")]
                if not approved:
                    none.append(number)
                    continue
                if self._limit_reached(cmd, cand.key):
                    break
                best = max(approved, key=_score)
                try:
                    cand.client.grab(best)
                except ArrError as exc:
                    self._reply(cmd, exc.user_msg)
                    none.append(number)
                    continue
                self._monitor_after_grab(sel)
                log.info("Missing episode grabbed by %s: %s %s", _mask_number(cmd.sender), cand.label(), what)
                grabbed.append(f"{what}: {_plain(_clean(best.get('title'), 100))}")
                continue
            visible = [r for r in singles if self._is_admin(cmd) or r.get("approved")]
            if visible:
                self._present(sel, visible)
                return
            self._reply(cmd, t("fill_none", episodes=what, label=cand.label()))
        if grabbed:
            self._reply(cmd, t("fill_done", label=cand.label(), lines="\n".join(grabbed), where=self._where(cmd)))
        if none:
            self._reply(cmd, t("fill_none", episodes=_fmt_episodes(season, none), label=cand.label()))
        self._close(sel)

    # -- !release <release name> --------------------------------------------------------- #
    def _cmd_release(self, cmd: Command, args: str) -> None:
        name = _clean_release_name(args)
        if len(name) < 5:
            self._reply(cmd, t("release_usage"))
            return
        # Show releases are recognisable by S01 / S01E02 – otherwise try as a movie first. If Radarr
        # doesn't understand the name (no year), try Sonarr (e.g. show packs without a season tag).
        order = ("sonarr", "radarr") if _EPISODE_TAG.search(name) else ("radarr", "sonarr")
        parsed, client, kind = {}, None, ""
        for candidate_kind in order:
            arr = next((c for c in self.clients if c.kind == candidate_kind), None)
            if arr is None:
                continue
            try:
                result = arr.parse(name)
            except ArrError as exc:
                self._reply(cmd, exc.user_msg)
                return
            info = _dict(result.get("parsedMovieInfo" if candidate_kind == "radarr" else "parsedEpisodeInfo"))
            usable = (result.get("movie") or result.get("series")
                      or (info.get("year") if candidate_kind == "radarr" else info.get("seriesTitle")))
            if client is None or usable:
                parsed, client, kind = result, arr, candidate_kind
            if usable:
                break
        if client is None:
            self._reply(cmd, t("cannot_request_media"))
            return
        info = _dict(parsed.get("parsedMovieInfo") if kind == "radarr" else parsed.get("parsedEpisodeInfo"))
        known = _dict(parsed.get("movie") if kind == "radarr" else parsed.get("series"))

        season, episode = None, None
        if kind == "sonarr":
            season = _to_int(info.get("seasonNumber"))
            if season is None:
                self._reply(cmd, t("season_missing_in_name"))
                return
            numbers = _list(info.get("episodeNumbers"))
            if not info.get("fullSeason") and numbers:
                episode = _to_int(numbers[0])

        if known:
            candidates = [Candidate(client, known)]
        else:
            if kind == "radarr":
                titles = _list(info.get("movieTitles")) or [info.get("movieTitle")]
                title = _clean(titles[0] if titles else "", 100)
                year = _to_int(info.get("year")) or None
            else:
                title, year = _clean(info.get("seriesTitle"), 100), None
            if not title:
                self._reply(cmd, t("cannot_read_name"))
                return
            try:
                candidates = self._release_candidates(client, title, year)
            except ArrError as exc:
                self._reply(cmd, exc.user_msg)
                return
            if not candidates:
                self._reply(cmd, t("no_title_for", title=_plain(title), year=f" ({year})" if year else "",
                                   arr=client.name))
                return

        self._reply(cmd, t("searching_release", name=_plain(name)))
        tried: list[str] = []
        for cand in candidates:
            added_now = False
            if not cand.exists:
                if self._limit_reached(cmd, cand.key):
                    return
                try:   # unmonitored until the release is grabbed
                    cand.item = dict(cand.item, **client.add(cand.item, search=False, monitored=False))
                    added_now = True
                except ArrError as exc:
                    self._reply(cmd, exc.user_msg)
                    return
            item_id = _to_int(cand.item.get("id")) or 0
            if added_now and kind == "sonarr" and episode is None:
                client.wait_for_episodes(item_id)
            episode_id = self._episode_id(client, name, season, episode) if episode is not None else None
            # what gets monitored after the grab: the movie, the season (pack) or only this episode
            sel = Selection(cmd, cand, season=season if episode is None else None, episode_id=episode_id,
                            added_now=added_now)
            try:
                releases = client.releases(item_id, season, episode_id)
            except ArrError as exc:
                self._rollback(cand, added_now)
                self._reply(cmd, exc.user_msg)
                return
            target = _norm(name)
            titles = [(_norm(str(r.get("title", ""))), r) for r in releases]
            release = next((r for norm_title, r in titles if norm_title == target), None)
            if release is None:
                # Some indexers append something ("-xpost", "[eztv]") -> a unique prefix match counts
                prefixed = [r for norm_title, r in titles
                            if norm_title.startswith(target) and len(norm_title) - len(target) <= 15]
                release = prefixed[0] if len(prefixed) == 1 else None
            if release is not None:
                self._last_title[cmd.sender] = (time.time() + 3600, cand)
                if added_now:
                    log.info("Added for !release (unmonitored until grabbed): %s", cand.label())
                if not self._grab(cmd, sel, release):
                    self._rollback(cand, added_now)
                return
            # A season pack that doesn't exist as such: the single episodes of the same release instead
            episodes = _episodes_of_pack(name, season, releases) if kind == "sonarr" and episode is None else []
            if episodes:
                self._last_title[cmd.sender] = (time.time() + 3600, cand)
                if added_now:
                    log.info("Added for !release (unmonitored until grabbed): %s", cand.label())
                group = _clean(info.get("releaseGroup"), 40) or name.rpartition("-")[2] or name
                if not self._grab_episodes(cmd, sel, episodes, _plain(group)):
                    self._rollback(cand, added_now)
                return
            # Not exactly there, but very similar releases (typo, other group/quality)?
            # Then it is very likely the right title -> offer a selection.
            scored = sorted(((difflib.SequenceMatcher(None, target, norm_title).ratio(), r)
                             for norm_title, r in titles), key=lambda pair: pair[0], reverse=True)
            close = [r for score, r in scored if score >= 0.8 and (self._is_admin(cmd) or r.get("approved"))][:5]
            if close:
                # A title added for this list stays unmonitored and uncounted: it counts once a release
                # is grabbed and is removed again if nothing is picked (no limit bypass).
                self._last_title[cmd.sender] = (time.time() + 3600, cand)
                self._present(sel, close, header=t("similar_releases", name=_plain(name), label=cand.label()))
                return
            tried.append(cand.label())
            self._rollback(cand, added_now)   # wrong title -> remove again, try the next candidate

        checked = t("checked", titles=", ".join(tried)) if tried else ""
        self._reply(cmd, t("release_not_found", name=_plain(name), checked=checked))

    def _release_candidates(self, client: ArrClient, title: str, year: int | None) -> list[Candidate]:
        """Possible titles for a release name: with/without year, with umlauts restored.
        The real check happens afterwards: only if EXACTLY this release exists, it is downloaded."""
        terms: list[str] = []
        for variant in (title, _with_umlauts(title)):
            for term in ((f"{variant} {year}",) if year else ()) + (variant,):
                if term not in terms:
                    terms.append(term)
        hits: list[Candidate] = []
        for term in terms:
            hits = [Candidate(client, item) for item in client.lookup(term)]
            if hits:
                break

        def rank(cand: Candidate) -> tuple[int, int]:
            names = [cand.title, str(cand.item.get("originalTitle") or "")]
            names += [str(_dict(a).get("title") or "") for a in _list(cand.item.get("alternateTitles"))]
            title_match = any(_fold(n) == _fold(title) for n in names if n)
            return (0 if title_match else 1, 0 if year is None or cand.year == year else 1)

        return sorted(hits, key=rank)[:3]   # sorted() is stable: otherwise the search order applies

    def _rollback(self, cand: Candidate, added_now: bool) -> bool:
        if not added_now:
            return False
        try:
            cand.client.remove(_to_int(cand.item.get("id")) or 0)
            log.info("Removed again (no release picked/found): %s", cand.label())
            return True
        except ArrError as exc:
            log.warning("Could not remove %s again: %s", cand.label(), exc.user_msg)
            return False

    @staticmethod
    def _episode_id(client: ArrClient, name: str, season: int, number: int | None) -> int | None:
        """Episode ID for a single episode; for freshly added shows wait briefly for Sonarr."""
        for _ in range(6):
            try:
                episodes = _list(client.parse(name).get("episodes"))
            except ArrError:
                return None
            for ep in episodes:
                ep = _dict(ep)
                if _to_int(ep.get("seasonNumber")) == season and _to_int(ep.get("episodeNumber")) == number:
                    return _to_int(ep.get("id"))
            time.sleep(2)
        return None


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #


def _parse_body(raw: bytes, content_type: str = "") -> dict:  # noqa: ARG001 - header only matters for the log
    """JSON – or form data. Jellyfin's webhook plugin has two almost identically named destinations:
    "Generic" sends JSON, "Generic Form" sends key=value&... (even if the header claims JSON)."""
    text = raw.decode("utf-8").lstrip("﻿ \t\r\n")
    # Decide by content, not by header – "Generic Form" may claim application/json.
    if text.startswith(("{", "[")):
        data = json.loads(text)
    else:
        fields = urllib.parse.parse_qs(text, keep_blank_values=True, strict_parsing=True)
        data = {key: values[-1] for key, values in fields.items()}
    if not isinstance(data, dict) or not data:
        raise ValueError("expected a JSON object or form data")
    return data


class Handler(BaseHTTPRequestHandler):
    server_version = "SignalMediaRelay"
    sys_version = ""
    timeout = REQUEST_TIMEOUT_SECONDS  # socket timeout against hanging/slow clients

    def log_message(self, fmt, *args):  # access log only at DEBUG, token redacted
        log.debug("%s - %s", self.address_string(), _redact(fmt % args))

    def _reply(self, code: int, body: dict) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _supplied_tokens(self, query: dict) -> list[str]:
        tokens = []
        header = self.headers.get("X-Relay-Token")
        if header:
            tokens.append(header.strip())
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth[6:].strip(), validate=True).decode("utf-8")
                tokens.append(decoded.partition(":")[2])  # password part
            except (binascii.Error, UnicodeDecodeError):
                pass
        tokens.extend(query.get("token") or [])
        return tokens

    def _authorized(self, query: dict) -> bool:
        if not RELAY_TOKEN:
            return ALLOW_INSECURE_NO_TOKEN
        expected = RELAY_TOKEN.encode()
        return any(hmac.compare_digest(tok.encode(), expected) for tok in self._supplied_tokens(query))

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        if path == "/health":
            self._reply(*health_status())
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path.rstrip("/")
        handler = ROUTES.get(path)
        if handler is None:
            self._reply(404, {"error": "not found"})
            return
        if not self._authorized(urllib.parse.parse_qs(parts.query)):
            log.warning("Rejected (wrong token) from %s on %s", self.address_string(), path)
            self._reply(401, {"error": "unauthorized"})
            return

        length = _to_int(self.headers.get("Content-Length")) or 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._reply(400, {"error": "invalid body size"})
            return
        raw = self.rfile.read(length)
        try:
            data = _parse_body(raw, self.headers.get("Content-Type") or "")
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:   # RecursionError: nested too deep
            # log the start of the body (cleaned/shortened) – e.g. to spot a broken Jellyfin template
            log.warning("Invalid body on %s (%s, Content-Type %r): %s", path, exc,
                        self.headers.get("Content-Type"), _clean(raw[:200].decode("utf-8", "replace"), 200))
            self._reply(400, {"error": "invalid json"})
            return

        log.debug("Payload %s: %s", path, json.dumps(data)[:2000])
        try:
            result = handler(data)
        except Exception:  # noqa: BLE001
            log.exception("Error while processing %s", path)
            self._reply(500, {"error": "internal error"})
            return
        log.debug("%s -> %s", path, result)
        self._reply(200, {"result": result})


_RADARR_AVAILABILITY = {"announced", "inCinemas", "released"}
_SONARR_MONITOR_TYPES = {"all", "future", "missing", "existing", "firstSeason", "lastSeason", "latestSeason",
                         "pilot", "recent", "monitorSpecials", "unmonitorSpecials", "none"}


def validate_config() -> list[str]:
    """Report configuration typos at startup instead of at the first request in the chat."""
    problems = []
    if not re.fullmatch(r"\+\d{6,15}", SIGNAL_NUMBER or ""):
        problems.append("SIGNAL_NUMBER must look like +4900000000000")
    if not (SIGNAL_RECIPIENT.startswith("group.") and _internal_group_id(SIGNAL_RECIPIENT)) \
            and not re.fullmatch(r"\+\d{6,15}", SIGNAL_RECIPIENT):
        problems.append("SIGNAL_RECIPIENT must be a valid group ID (group.…) or phone number")
    if _env("REQUEST_GROUP") and not (REQUEST_GROUP.startswith("group.") and _internal_group_id(REQUEST_GROUP)):
        problems.append("REQUEST_GROUP must be a valid group ID (group.…)")
    for name, url in (("SIGNAL_API_URL", SIGNAL_API_URL), ("JELLYFIN_URL", JELLYFIN_URL),
                      ("RADARR_URL", RADARR_URL), ("SONARR_URL", SONARR_URL)):
        if url and urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            problems.append(f"{name} must start with http:// or https://")
    if BOT_LANGUAGE not in MESSAGES:
        problems.append(f"BOT_LANGUAGE must be one of {sorted(MESSAGES)}")
    if LOG_LEVEL not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        problems.append("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
    for name, value, low, high in (("LISTEN_PORT", LISTEN_PORT, 1, 65535),
                                   ("AGGREGATE_SECONDS", AGGREGATE_SECONDS, 0, 3600),
                                   ("RELEASES_SHOWN", RELEASES_SHOWN, 1, 20),
                                   ("RELEASE_SEARCH_TIMEOUT", RELEASE_SEARCH_TIMEOUT, 10, 900),
                                   ("REQUEST_COMMANDS_PER_MINUTE", COMMANDS_PER_MINUTE, 1, 60),
                                   ("SIGNAL_RETRY_INTERVAL", SIGNAL_RETRY_INTERVAL, 1, 600),
                                   ("SIGNAL_RETRY_WINDOW", SIGNAL_RETRY_WINDOW, 0, 86400),
                                   ("HEALTH_GRACE_SECONDS", HEALTH_GRACE_SECONDS, 1, 3600),
                                   ("ANNOUNCE_MAX_WAIT_SECONDS", ANNOUNCE_MAX_WAIT_SECONDS, 0, 7 * 86400),
                                   ("QUEUE_RECHECK_SECONDS", QUEUE_RECHECK_SECONDS, 1, 3600),
                                   ("REQUEST_RETRY_INTERVAL", REQUEST_RETRY_INTERVAL, 1, 86400),
                                   ("REQUEST_RETRY_WINDOW", REQUEST_RETRY_WINDOW, 1, 7 * 86400)):
        if not low <= value <= high:
            problems.append(f"{name} must be between {low} and {high} (is {value})")
    if REQUESTS_ENABLED:
        if RADARR_MINIMUM_AVAILABILITY not in _RADARR_AVAILABILITY:
            problems.append(f"RADARR_MINIMUM_AVAILABILITY must be one of {sorted(_RADARR_AVAILABILITY)}")
        if SONARR_MONITOR not in _SONARR_MONITOR_TYPES:
            problems.append(f"SONARR_MONITOR must be one of {sorted(_SONARR_MONITOR_TYPES)}")
        if (RADARR_URL and not RADARR_API_KEY) or (RADARR_API_KEY and not RADARR_URL):
            problems.append("set RADARR_URL and RADARR_API_KEY together")
        if (SONARR_URL and not SONARR_API_KEY) or (SONARR_API_KEY and not SONARR_URL):
            problems.append("set SONARR_URL and SONARR_API_KEY together")
    return problems


def main() -> None:
    global RELAY, REQUESTS
    missing = [n for n, v in (("SIGNAL_NUMBER", SIGNAL_NUMBER), ("SIGNAL_RECIPIENT", SIGNAL_RECIPIENT)) if not v]
    if missing:
        sys.exit(f"Configuration error: missing variables: {', '.join(missing)}")
    problems = validate_config()
    if problems:
        sys.exit("Configuration error:\n  - " + "\n  - ".join(problems))
    if not RELAY_TOKEN:
        if not ALLOW_INSECURE_NO_TOKEN:
            sys.exit("Configuration error: RELAY_TOKEN is missing "
                     "(to deliberately disable it: ALLOW_INSECURE_NO_TOKEN=true)")
        log.warning("RELAY_TOKEN is empty – webhooks are accepted without authentication!")
    elif RELAY_TOKEN in ("change-me", "changeme") or len(RELAY_TOKEN) < 16:
        sys.exit("Configuration error: RELAY_TOKEN is too weak (at least 16 characters, not 'change-me')")

    def _on_sigterm(*_):  # Docker stops via SIGTERM -> shut down cleanly
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _on_sigterm)
    if hasattr(signal, "SIGBREAK"):   # Windows (tests): CTRL_BREAK instead of SIGTERM
        signal.signal(signal.SIGBREAK, _on_sigterm)

    if REQUESTS_ENABLED:
        if not ((RADARR_URL and RADARR_API_KEY) or (SONARR_URL and SONARR_API_KEY)):
            sys.exit("Configuration error: REQUESTS_ENABLED=true, but neither RADARR_URL+RADARR_API_KEY "
                     "nor SONARR_URL+SONARR_API_KEY is set")
        if not REQUEST_GROUP.startswith("group.") and not REQUEST_ALLOWED_SENDERS:
            log.warning("SIGNAL_RECIPIENT is not a group – !request is only accepted via direct message "
                        "from the recipient")
        if SEPARATE_REQUEST_GROUP:
            log.info("Requests via group %s, announcements via %s",
                     _mask_number(REQUEST_GROUP), _mask_number(SIGNAL_RECIPIENT))

    if not _env("BOT_LANGUAGE"):
        # 0.9.0 changed the default from German to English – existing installs would switch silently
        log.warning("BOT_LANGUAGE is not set – bot messages are in English. "
                    "Set BOT_LANGUAGE=de for German (the default changed in 0.9.0).")

    queue_check = make_queue_check([
        ArrClient("sonarr", SONARR_URL, SONARR_API_KEY, SONARR_QUALITY_PROFILE, SONARR_ROOT_FOLDER),
        ArrClient("radarr", RADARR_URL, RADARR_API_KEY, RADARR_QUALITY_PROFILE, RADARR_ROOT_FOLDER),
    ])
    if ANNOUNCE_WAIT_FOR_QUEUE:
        log.info("Announcements wait for an empty download queue per show/movie: %s",
                 "enabled" if queue_check else "no Sonarr/Radarr configured – quiet time only")
    RELAY = Relay(queue_check=queue_check)
    if REQUESTS_ENABLED:
        REQUESTS = RequestService(RELAY)
        REQUESTS.start()
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    log.info("Signal Media Relay %s listening on %s:%d -> %s (recipient %s, language %s)",
             __version__, LISTEN_HOST, LISTEN_PORT, SIGNAL_API_URL, _mask_number(SIGNAL_RECIPIENT), BOT_LANGUAGE)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        log.info("Shutting down – sending pending announcements …")
        if REQUESTS is not None:
            try:
                REQUESTS.shutdown()
            except Exception:  # noqa: BLE001
                log.exception("Error while closing open release lists")
        RELAY.flush_all()
        RELAY.wait_until_sent(timeout=20)
        if RELAY.retry_count:
            log.warning("%d message(s) waiting for Signal are lost on shutdown", RELAY.retry_count)
        server.server_close()


if __name__ == "__main__":
    main()
