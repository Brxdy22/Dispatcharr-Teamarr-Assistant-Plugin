"""Teamarr Assistant: helps Teamarr work with Dispatcharr.

Teamarr sync. Teamarr only sees new provider streams when it next generates. After each
refresh of the chosen account, the stream names in the chosen groups are compared with
the last check, and new names start a generation. Names are compared rather than the
refresh's "streams updated" count, which is rarely zero.

Daily run. With a daily time set, the first refresh at or after it also starts one
generation, so Teamarr's own scheduler can be switched off. That scheduler also refreshes
Teamarr's team and league cache, so the daily run does that first when it is stale. A
cache refresh takes minutes, so it is started and the generation follows on a later
refresh. New streams found before that day's daily run wait for it, which stops the date
change at midnight from causing two runs.

Linear attach: see the section further down.

Team tags (up to 2.1) are gone: Teamarr 2.28's Broadcaster Teams settings now tell it
which team a regional network belongs to, so stream names are no longer changed.
"""
import copy
import json
import logging
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from datetime import timezone as dt_timezone
from zoneinfo import ZoneInfo

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugin.json"), encoding="utf-8") as _f:
    _MANIFEST = json.load(_f)

PLUGIN_KEY = "teamarr_assistant"
LOGGER_NAME = f"apps.plugins.{PLUGIN_KEY}"
STATE_FILE = "sync_state.json"
HTTP_TIMEOUT = 8
# A generation takes minutes and the request only returns when it ends. Teamarr keeps
# running after we hang up, so wait briefly and then confirm through its status endpoint.
START_TIMEOUT = 8
MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_MONTH_RE = (
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTH_DAY = re.compile(rf"\b{_MONTH_RE}\.?\s+(\d{{1,2}})(?![\d:])", re.I)
_DAY_MONTH = re.compile(rf"\b(\d{{1,2}})\s+{_MONTH_RE}\b", re.I)


def _number(settings, key, default):
    try:
        return max(0, int(float(settings.get(key, default))))
    except (TypeError, ValueError):
        return default


def _sync_settings(settings):
    field_default = {f["id"]: f.get("default") for f in _MANIFEST["fields"]}
    value = lambda key: settings.get(key, field_default.get(key))  # noqa: E731
    return {
        "enabled": bool(value("sync_enabled")),
        "url": (value("teamarr_url") or "").strip().rstrip("/"),
        "accounts": _group_list(value("sync_account")),
        "groups": _group_list(value("sync_groups")),
        "today_only": bool(value("sync_today_only")),
        "min_new": max(1, _number(settings, "sync_min_new", 1)),
        "cooldown": _number(settings, "sync_cooldown_minutes", 10),
        "daily_time": _clock(value("sync_daily_time")),
    }


def _group_list(value):
    """The saved list of groups. Comma-separated text from before the dropdown also works."""
    items = value.split(",") if isinstance(value, str) else value or []
    return [g.strip() for g in items if g.strip()]


def _clock(text):
    """'0:30' -> '00:30'. Blank or 'off' -> ''. Anything else -> None, reported as a problem."""
    text = (text or "").strip()
    if not text or text.lower() == "off":
        return ""
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text)
    return f"{int(match[1]):02d}:{match[2]}" if match else None


def _dated_today(name, today):
    """True if the name carries today's date, False if only other dates, None if undated.

    Names can carry a date twice, and not always the same way, so any match counts.
    A day and month with no year is taken as this year.
    """
    found = False
    for year, month, day in _ISO_DATE.findall(name):
        found = True
        if (int(year), int(month), int(day)) == (today.year, today.month, today.day):
            return True
    pairs = [(m, d) for m, d in _MONTH_DAY.findall(name)] + [(m, d) for d, m in _DAY_MONTH.findall(name)]
    for month, day in pairs:
        found = True
        if (MONTHS[month[:3].lower()], int(day)) == (today.month, today.day):
            return True
    return False if found else None


def _relevant(names, today, today_only):
    if not today_only:
        return set(names)
    return {n for n in names if _dated_today(n, today) is not False}


def _load_state(data_dir):
    try:
        with open(os.path.join(data_dir, STATE_FILE), encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) and isinstance(state.get("names"), list) else None
    except (OSError, ValueError):
        return None


def _save_state(data_dir, state):
    path = os.path.join(data_dir, STATE_FILE)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(path + ".tmp", path)


def _get_json(url):
    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as response:
        return json.load(response)


def _teamarr_running(url):
    return bool(_get_json(f"{url}/api/v1/epg/generate/status").get("in_progress"))


def _start_generation(url):
    """Start a generation. Returns 'started', or 'busy' if one is already running."""
    if _teamarr_running(url):
        return "busy"
    request = urllib.request.Request(
        f"{url}/api/v1/epg/generate",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=START_TIMEOUT):
            return "started"
    except urllib.error.HTTPError as e:
        if e.code == 409:
            return "busy"
        raise
    except TimeoutError:
        pass
    except urllib.error.URLError as e:
        if not isinstance(e.reason, TimeoutError):
            raise
    if _teamarr_running(url):
        return "started"
    raise RuntimeError("Teamarr did not confirm the generation started")


def _start_daily(url):
    """Like _start_generation, but brings a stale cache up to date first.

    Returns 'busy' while the cache refreshes, so a later refresh starts the generation.
    A cache that failed to refresh must not block the day's generation.
    """
    cache = _get_json(f"{url}/api/v1/cache/status")
    if cache.get("refresh_in_progress"):
        return "busy"
    if cache.get("is_stale") and not cache.get("last_error"):
        request = urllib.request.Request(f"{url}/api/v1/cache/refresh", data=b"", method="POST")
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT):
                pass
        except urllib.error.HTTPError as e:
            if e.code != 409:
                raise
        return "busy"
    return _start_generation(url)


def _now():
    try:
        from core.models import CoreSettings

        return datetime.now(ZoneInfo(CoreSettings.get_system_time_zone()))
    except Exception:
        return datetime.now()


def _ci_accounts(accounts):
    """Account names for an __in filter, matched case-insensitively against the DB."""
    from apps.m3u.models import M3UAccount

    wanted = {a.lower() for a in accounts}
    return [n for n in M3UAccount.objects.values_list("name", flat=True) if n.lower() in wanted]


def _watched_names(cfg):
    from django.db.models import Q
    from apps.channels.models import Stream

    groups = Q()
    for group in cfg["groups"]:
        groups |= Q(channel_group__name__iexact=group)
    streams = Stream.objects.filter(groups, m3u_account__name__in=_ci_accounts(cfg["accounts"]), is_stale=False)
    return set(streams.values_list("name", flat=True))


def sync_check(cfg, names, today, state, now, start, write, clock="00:00", start_daily=None):
    """Decide what one refresh means. Returns (message, new_state or None).

    `state` is None before the first check. Names only move into the saved list once
    Teamarr accepts a run, so anything that has to wait stays new for the next refresh.
    """
    current = _relevant(names, today, cfg["today_only"])
    if state is None:
        return f"Sync: first check, saved {len(current)} stream(s) to compare against.", {
            "names": sorted(current),
            "last_run": 0,
        }
    seen = set(state["names"])
    new = sorted(current - seen)
    keep = {**state, "names": sorted(seen & current)}
    daily = cfg.get("daily_time")
    pending_daily = bool(daily) and state.get("last_daily") != today.isoformat()
    if pending_daily and clock >= daily:
        if not write:
            return "Sync: the daily run is due. Would start it.", None
        if start_daily() == "busy":
            return "Sync: daily run is due, Teamarr is busy, will retry on the next refresh.", keep
        done = {**state, "names": sorted(current), "last_run": now, "last_daily": today.isoformat()}
        return "Sync: started the daily Teamarr generation.", done
    if len(new) < cfg["min_new"]:
        return f"Sync: {len(new)} new of {len(current)} stream(s), no generation needed.", keep
    listing = f"{len(new)} new stream(s), e.g. {new[0]}"
    if pending_daily:
        return f"Sync: {listing}. Waiting for the daily run at {daily}.", keep
    if not write:
        return f"Sync: {listing}. Would start a generation.", None
    wait = cfg["cooldown"] * 60 - (now - state.get("last_run", 0))
    if wait > 0:
        return f"Sync: {listing}. Waiting, last generation was too recent.", keep
    if start() == "busy":
        return f"Sync: {listing}. Teamarr is busy, will retry on the next refresh.", keep
    return f"Sync: {listing}. Started a Teamarr generation.", {**state, "names": sorted(current), "last_run": now}


def _time_options():
    options = [{"value": "off", "label": "Off"}]
    for minutes in range(0, 24 * 60, 30):
        hour, minute = divmod(minutes, 60)
        label = f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"
        options.append({"value": f"{hour:02d}:{minute:02d}", "label": label})
    return options


def _keep_saved(options, saved):
    """Add saved values missing from the list. Dispatcharr refuses to save a multi-select
    holding a value it doesn't offer, so a removed group would otherwise block every save."""
    known = {o["value"] for o in options}
    return options + [{"value": v, "label": v} for v in saved if v and v not in known]


def _build_fields(accounts, groups, settings):
    """Manifest fields with their dropdowns filled. groups: (group, account) name pairs."""
    fields = copy.deepcopy(_MANIFEST["fields"])
    owners = {}
    for group, account in groups:
        owners.setdefault(group, []).append(account)
    group_options = [
        {"value": group, "label": f"{group} ({', '.join(sorted(owners[group]))})"}
        for group in sorted(owners, key=str.lower)
    ]
    options = {
        "sync_account": _keep_saved(
            [{"value": a, "label": a} for a in sorted(accounts, key=str.lower)],
            _group_list(settings.get("sync_account")),
        ),
        "sync_groups": _keep_saved(group_options, _group_list(settings.get("sync_groups"))),
        "sync_daily_time": _keep_saved(_time_options(), [(settings.get("sync_daily_time") or "").strip()]),
    }
    for field in fields:
        if field["id"] in options:
            field["options"] = options[field["id"]]
    return fields


def _choices():
    """Accounts, groups and saved settings from Dispatcharr."""
    from apps.channels.models import ChannelGroupM3UAccount
    from apps.m3u.models import M3UAccount
    from apps.plugins.models import PluginConfig

    live = {"is_active": True, "locked": False}
    accounts = M3UAccount.objects.filter(**live).values_list("name", flat=True)
    groups = ChannelGroupM3UAccount.objects.filter(
        enabled=True, m3u_account__is_active=True, m3u_account__locked=False
    ).values_list("channel_group__name", "m3u_account__name")
    config = PluginConfig.objects.filter(key=PLUGIN_KEY).first()
    settings = (config.settings if config else None) or {}
    if config and isinstance(settings.get("sync_account"), str):
        # Older versions saved one account as text; the page needs a list.
        settings["sync_account"] = _group_list(settings["sync_account"])
        config.settings = settings
        config.save(update_fields=["settings"])
    return list(accounts), list(groups), settings


# ---------------------------------------------------------------------------
# Linear attach (2.1)
#
# Teamarr's guide matcher misses some linear broadcasts, e.g. a sub-title like
# "Conference Championship: Away Team at Home Team" (no space before the colon).
# After each Teamarr generation this adds the streams of linear channels (national sports networks)
# whose Dispatcharr guide names both teams of a game near kickoff to that game's
# Teamarr channel. Streams are only ever added, never removed.
#
# Teamarr re-pushes its own stream list on a generation, which drops these extra
# streams, so they are added again after every generation. A stream that goes missing
# with no generation in between was removed by the user and is not added again.
# ---------------------------------------------------------------------------
LINEAR_STATE_FILE = "linear_state.json"
LINEAR_LOCK_FILE = "linear.lock"
LINEAR_POLL_SECONDS = 30
LINEAR_POLL_LIMIT = 90 * 60
LEAGUE_CACHE_SECONDS = 12 * 3600
_PREFIX_SEP = re.compile(r"\s*:\s+|\s+:\s*|\s+[-–—]\s+")
_league_cache = {}
_watching = set()


def _linear_settings(settings):
    field_default = {f["id"]: f.get("default") for f in _MANIFEST["fields"]}
    value = lambda key: settings.get(key, field_default.get(key))  # noqa: E731
    leagues = value("linear_leagues") or ""
    leagues = leagues if isinstance(leagues, list) else leagues.split(",")
    return {
        "enabled": bool(value("linear_enabled")),
        "url": (value("teamarr_url") or "").strip().rstrip("/"),
        "window": _number(settings, "linear_window_minutes", field_default.get("linear_window_minutes", 15)),
        "max": _number(settings, "linear_max_streams", field_default.get("linear_max_streams", 6)),
        "leagues": {x.strip().lower() for x in leagues if x and x.strip()},
        "dry_run": bool(value("linear_dry_run")),
    }


def _norm(text):
    """Lower case, accents and punctuation gone, 'State'/'Saint' -> 'st', padded with spaces."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"['’`.]", "", text.replace("&", " and "))
    words = re.sub(r"[^a-z0-9]+", " ", text).split()
    return " " + " ".join("st" if w in ("state", "saint") else w for w in words) + " "


def _strip_prefix(title):
    """'College Football: A at B' -> 'A at B'. Takes ' : ', ': ' and ' - ' (first one only)."""
    parts = _PREFIX_SEP.split(title or "", maxsplit=1)
    return parts[1].strip() if len(parts) == 2 and parts[1].strip() else (title or "").strip()


def _team_variants(full, short_names=()):
    """Names a guide may use for a team: full name, short name(s), and the place name
    without the mascot ('GA Southern' + 'Georgia Southern Eagles' -> 'georgia southern')."""
    full_words = _norm(full).split()
    names = {" ".join(full_words)}
    for short in short_names:
        short_words = _norm(short).split()
        if not short_words:
            continue
        names.add(" ".join(short_words))
        last = short_words[-1]
        if last in full_words:
            cut = len(full_words) - full_words[::-1].index(last)
            names.add(" ".join(full_words[:cut]))
    if len(full_words) >= 2:
        names.add(" ".join(full_words[:-1]))
    return sorted((n for n in names if len(n) >= 3), key=len, reverse=True)


def _abbrev_re(abbrev):
    abbrev = (abbrev or "").strip()
    if len(abbrev) < 3 or not abbrev.isalnum():
        return None
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(abbrev)}(?![A-Za-z0-9])")


def _find_team(norm_text, raw_text, team):
    """Length of the best name of `team` found in the text (0 = none), and that name."""
    for name in team["variants"]:
        if f" {name} " in norm_text:
            return len(name), name
    if team["abbrev"] and team["abbrev"].search(raw_text):
        return 1, None
    return 0, None


def _names_both(text, home, away):
    """Score > 0 when the text names both teams. The longer name is blanked out before
    the other team is looked for, so 'Georgia' does not match inside 'Georgia Tech'."""
    raw = unicodedata.normalize("NFKD", text or "")
    norm = _norm(text)
    found = [(_find_team(norm, raw, t), t) for t in (home, away)]
    found.sort(key=lambda f: f[0][0], reverse=True)
    (first_score, first_name), _ = found[0]
    if not first_score:
        return 0
    if first_name:
        norm = norm.replace(f" {first_name} ", " # ")
    second_score, _ = _find_team(norm, raw, found[1][1])
    return first_score + second_score if second_score else 0


def _programme_score(title, sub_title, description, home, away):
    """Title (category prefix stripped) and sub-title first, then everything."""
    core = f"{_strip_prefix(title)} | {sub_title or ''}"
    score = _names_both(core, home, away)
    if score:
        return score
    return _names_both(f"{title or ''} | {sub_title or ''} | {description or ''}", home, away)


def _parse_time(value):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=dt_timezone.utc)


def _make_team(full, abbrev, short_names):
    return {"name": full, "variants": _team_variants(full, short_names), "abbrev": _abbrev_re(abbrev)}


def _games(managed, league_teams, leagues):
    """Teamarr managed channels -> game dicts. league_teams: {league: {full name lower: [short names]}}."""
    games = []
    for row in managed:
        start = _parse_time(row.get("event_date"))
        league = (row.get("league") or "").lower()
        if (
            row.get("channel_type", "event") != "event"
            or row.get("deleted_at")
            or not row.get("dispatcharr_channel_id")
            or not row.get("home_team")
            or not row.get("away_team")
            or start is None
            or (leagues and league not in leagues)
        ):
            continue
        shorts = league_teams.get(league) or {}
        games.append({
            "channel": int(row["dispatcharr_channel_id"]),
            "teamarr_id": row.get("id"),
            "name": row.get("channel_name") or row.get("event_name") or "",
            "league": league,
            "start": start,
            "home": _make_team(row["home_team"], row.get("home_team_abbrev"), shorts.get(row["home_team"].lower(), [])),
            "away": _make_team(row["away_team"], row.get("away_team_abbrev"), shorts.get(row["away_team"].lower(), [])),
        })
    return games


def match_programmes(games, programmes, epg_channels, window):
    """Pair games with linear channels whose guide names both teams near kickoff.

    programmes: [(epg_id, start, title, sub_title, description)].
    epg_channels: {epg_id: [(channel_id, channel_name)]}.
    Returns {game channel: [(source channel id, source name, shown title)]}, sources in guide order.
    A programme that fits several games goes to the best-named one only; a tie goes to none.
    """
    from datetime import timedelta

    span = timedelta(minutes=window)
    found = {}
    for epg_id, start, title, sub_title, description in programmes:
        if epg_id not in epg_channels:
            continue
        scored = []
        for game in games:
            if abs(start - game["start"]) > span:
                continue
            score = _programme_score(title, sub_title, description, game["home"], game["away"])
            if score:
                scored.append((score, game))
        if not scored:
            continue
        best = max(s for s, _ in scored)
        winners = [g for s, g in scored if s == best]
        if len(winners) != 1:
            continue
        shown = _strip_prefix(f"{title}: {sub_title}" if sub_title else title)
        for channel_id, name in epg_channels[epg_id]:
            pairs = found.setdefault(winners[0]["channel"], [])
            if all(channel_id != c for c, _, _ in pairs):
                pairs.append((channel_id, name, shown))
    return found


def detect_removed(state, current, generation_done):
    """Move tracked streams that went missing into 'user_removed'.

    current: {game channel: [stream ids now on it]}. generation_done: epoch of the last
    finished Teamarr generation. Missing since a later generation = Teamarr dropped it
    (add again). Missing with no generation since we saw it = the user removed it.
    """
    tracked = state.setdefault("tracked", {})
    removed = state.setdefault("user_removed", {})
    changed = False
    for channel, streams in list(tracked.items()):
        if int(channel) not in current:
            continue
        present = set(current[int(channel)])
        for sid, seen_at in list(streams.items()):
            if int(sid) in present:
                continue
            del streams[sid]
            changed = True
            if generation_done <= seen_at:
                removed.setdefault(channel, [])
                if int(sid) not in removed[channel]:
                    removed[channel].append(int(sid))
        if not streams:
            del tracked[channel]
    return changed


def plan_adds(matches, source_streams, current, state, limit):
    """Streams to add per game channel, and streams already there to track.

    source_streams: {source channel: [stream ids in order]}. Never more than `limit`
    linear streams per channel; never one the user removed.
    """
    tracked = state.get("tracked", {})
    removed = state.get("user_removed", {})
    adds, present = {}, {}
    for channel, sources in matches.items():
        on_channel = set(current.get(channel, []))
        gone = set(removed.get(str(channel), []))
        ours = set(int(s) for s in tracked.get(str(channel), {}))
        wanted = []
        for source_id, _, _ in sources:
            for sid in source_streams.get(source_id, []):
                if sid not in wanted and sid not in gone:
                    wanted.append(sid)
        have = [s for s in wanted if s in on_channel]
        present[channel] = have
        room = max(0, limit - len(set(have) | (ours & on_channel)))
        new = [s for s in wanted if s not in on_channel][:room]
        if new:
            adds[channel] = new
    return adds, present


def _load_linear_state(data_dir):
    try:
        with open(os.path.join(data_dir, LINEAR_STATE_FILE), encoding="utf-8") as f:
            state = json.load(f)
        if isinstance(state, dict):
            return state
    except (OSError, ValueError):
        pass
    return {}


def _save_linear_state(data_dir, state):
    path = os.path.join(data_dir, LINEAR_STATE_FILE)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(path + ".tmp", path)


def _league_teams(url, leagues):
    """{league: {full name lower: [short names]}} from Teamarr's team cache (one call per league, cached)."""
    out = {}
    for league in sorted(leagues):
        cached = _league_cache.get(league)
        if cached and time.time() - cached[0] < LEAGUE_CACHE_SECONDS:
            out[league] = cached[1]
            continue
        try:
            rows = _get_json(f"{url}/api/v1/cache/leagues/{urllib.parse.quote(league)}/teams")
        except Exception:
            logging.getLogger(LOGGER_NAME).warning("Teamarr Assistant: no team list for %s", league)
            rows = []
        names = {}
        for row in rows if isinstance(rows, list) else []:
            full, short = row.get("team_name"), row.get("team_short_name")
            if full and short and short not in names.setdefault(full.lower(), []):
                names[full.lower()].append(short)
        _league_cache[league] = (time.time(), names)
        out[league] = names
    return out


def _teamarr_removed(url, teamarr_id):
    """Stream ids the user removed from this channel in Teamarr."""
    data = _get_json(f"{url}/api/v1/channels/managed/{int(teamarr_id)}/streams")
    return {int(r["dispatcharr_stream_id"]) for r in data.get("removed_streams") or [] if r.get("dispatcharr_stream_id")}


def _epoch(value):
    moment = _parse_time(value) if value else None
    return moment.timestamp() if moment else 0


def _current_streams(channel_ids):
    from apps.channels.models import ChannelStream

    current = {int(c): [] for c in channel_ids}
    rows = ChannelStream.objects.filter(channel_id__in=list(current)).order_by("channel_id", "order", "id")
    for channel, sid in rows.values_list("channel_id", "stream_id"):
        current[channel].append(sid)
    return current


def _linear_sources(exclude):
    """{epg_id: [(channel id, name)]} for channels with a guide that Teamarr does not manage."""
    from django.db.models import Q
    from apps.channels.models import Channel

    rows = (
        Channel.objects.filter(Q(epg_data__isnull=False) | Q(override__epg_data__isnull=False))
        .exclude(id__in=list(exclude))
        .order_by("channel_number", "id")
        .values("id", "name", "epg_data_id", "epg_data__tvg_id", "override__epg_data_id", "override__epg_data__tvg_id")
    )
    out = {}
    for r in rows:
        epg_id = r["override__epg_data_id"] or r["epg_data_id"]
        tvg = (r["override__epg_data__tvg_id"] if r["override__epg_data_id"] else r["epg_data__tvg_id"]) or ""
        if epg_id and not tvg.lower().startswith("teamarr"):
            out.setdefault(epg_id, []).append((r["id"], r["name"]))
    return out


def _programmes(epg_ids, starts, window):
    """The single guide query of a run: programmes on these guides starting near any kickoff."""
    from datetime import timedelta
    from django.db.models import Q
    from apps.epg.models import ProgramData

    span = timedelta(minutes=window)
    near = Q()
    for start in sorted(set(starts)):
        near |= Q(start_time__gte=start - span, start_time__lte=start + span)
    if not epg_ids or not starts:
        return []
    rows = ProgramData.objects.filter(near, epg_id__in=list(epg_ids)).order_by("start_time", "id")
    return list(rows.values_list("epg_id", "start_time", "title", "sub_title", "description"))


def _write_adds(adds):
    from django.db import transaction
    from django.db.models import Max
    from apps.channels.models import ChannelStream

    created = 0
    with transaction.atomic():
        for channel, sids in adds.items():
            top = ChannelStream.objects.filter(channel_id=channel).aggregate(m=Max("order"))["m"]
            order = -1 if top is None else top
            for sid in sids:
                order += 1
                _, new = ChannelStream.objects.get_or_create(channel_id=channel, stream_id=sid, defaults={"order": order})
                created += int(new)
    return created


class _Lock:
    """One linear run at a time per data dir (refresh events and the watcher may overlap)."""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, LINEAR_LOCK_FILE)
        self.file = None

    def __enter__(self):
        import fcntl

        self.file = open(self.path, "w")
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def __exit__(self, *exc):
        self.file.close()


def linear_run(cfg, data_dir, status=None, managed=None, force=False):
    """One linear attach pass. Returns a message, or None when there was nothing to do.

    force=False: attach only when a Teamarr generation finished since the last pass,
    otherwise just notice streams the user removed. force=True (the manual action): attach now.
    """
    log = logging.getLogger(LOGGER_NAME)
    with _Lock(data_dir) as got:
        if not got:
            return "Linear: another run is in progress."
        status = status if status is not None else _get_json(f"{cfg['url']}/api/v1/epg/generate/status")
        if status.get("in_progress"):
            return "Linear: Teamarr is generating, will attach when it ends." if force else None
        marker = status.get("completed_at") or ""
        done = _epoch(marker)
        state = _load_linear_state(data_dir)
        new_generation = bool(marker) and marker != state.get("last_generation")
        if not force and not new_generation:
            tracked = [int(c) for c in state.get("tracked", {})]
            if tracked and not cfg["dry_run"] and detect_removed(state, _current_streams(tracked), done):
                _save_linear_state(data_dir, state)
            return None

        if managed is None:
            managed = _get_json(f"{cfg['url']}/api/v1/channels/managed").get("channels") or []
        leagues = {(r.get("league") or "").lower() for r in managed if r.get("league")}
        if cfg["leagues"]:
            leagues &= cfg["leagues"]
        games = _games(managed, _league_teams(cfg["url"], leagues), cfg["leagues"])
        managed_ids = {int(r["dispatcharr_channel_id"]) for r in managed if r.get("dispatcharr_channel_id")}
        epg_channels = _linear_sources(managed_ids)
        programmes = _programmes(epg_channels, [g["start"] for g in games], cfg["window"])
        matches = match_programmes(games, programmes, epg_channels, cfg["window"])

        source_ids = {c for pairs in matches.values() for c, _, _ in pairs}
        both = _current_streams(set(matches) | source_ids | {int(c) for c in state.get("tracked", {})})
        current = {c: v for c, v in both.items() if c not in source_ids}
        saved = state
        state = copy.deepcopy(state)  # a dry run works on a copy and saves only the marker
        detect_removed(state, current, done)
        # Channels Teamarr no longer manages: forget them.
        for key in ("tracked", "user_removed"):
            state[key] = {c: v for c, v in state.get(key, {}).items() if int(c) in managed_ids}

        adds, present = plan_adds(matches, {c: both.get(c, []) for c in source_ids}, current, state, cfg["max"])
        by_channel = {g["channel"]: g for g in games}
        for channel in list(adds):
            try:
                gone = _teamarr_removed(cfg["url"], by_channel[channel]["teamarr_id"])
            except Exception as e:
                log.warning("Teamarr Assistant: could not read removed streams for %s: %s", channel, e)
                del adds[channel]
                continue
            adds[channel] = [s for s in adds[channel] if s not in gone]
            if not adds[channel]:
                del adds[channel]

        verb = "Would attach" if cfg["dry_run"] else "Attached"
        lines = []
        for channel, sources in sorted(matches.items()):
            names = ", ".join(sorted({n for _, n, _ in sources}))
            new = adds.get(channel, [])
            lines.append(
                f"{by_channel[channel]['name']} <- {names} '{sources[0][2]}': "
                f"{len(new)} new, {len(present.get(channel, []))} already there"
            )
        created = 0
        if not cfg["dry_run"]:
            created = _write_adds(adds) if adds else 0
            now = time.time()
            for channel in matches:
                keep = state.setdefault("tracked", {}).setdefault(str(channel), {})
                for sid in present.get(channel, []) + adds.get(channel, []):
                    keep[str(sid)] = now
        if cfg["dry_run"]:
            state = saved
        state["last_generation"] = marker
        state["last_run"] = time.time()
        _save_linear_state(data_dir, state)
        count = created if not cfg["dry_run"] else sum(len(v) for v in adds.values())
        summary = (
            f"Linear: {verb} {count} stream(s) to {len(adds)} channel(s); "
            f"{len(matches)} of {len(games)} game(s) found in the guide."
        )
        if count or cfg["dry_run"] or force:
            log.info("Teamarr Assistant: %s %s", summary, " | ".join(lines))
        return "\n".join([summary] + lines[:40])


def _watch_generation(settings, data_dir):
    """Wait in the background for the generation we started, then attach."""
    cfg = _linear_settings(settings)
    if not cfg["enabled"] or not cfg["url"] or data_dir in _watching:
        return
    _watching.add(data_dir)

    def wait():
        log = logging.getLogger(LOGGER_NAME)
        try:
            try:
                from django.db import close_old_connections

                close_old_connections()
            except ImportError:
                pass
            deadline = time.time() + LINEAR_POLL_LIMIT
            while time.time() < deadline:
                time.sleep(LINEAR_POLL_SECONDS)
                status = _get_json(f"{cfg['url']}/api/v1/epg/generate/status")
                if not status.get("in_progress"):
                    linear_run(cfg, data_dir, status=status)
                    return
        except Exception:
            log.exception("Teamarr Assistant: linear attach after generation failed")
        finally:
            _watching.discard(data_dir)
            try:
                from django.db import connection

                connection.close()
            except Exception:
                pass

    threading.Thread(target=wait, name="teamarr-assistant-linear", daemon=True).start()


class Plugin:
    name = _MANIFEST["name"]
    version = _MANIFEST["version"]
    description = _MANIFEST["description"]
    author = _MANIFEST["author"]

    @property
    def fields(self):
        """Read when the plugin loads, so Reload Plugin updates the dropdowns."""
        try:
            return _build_fields(*_choices())
        except Exception:
            logging.getLogger(LOGGER_NAME).exception("Could not load the account and group lists")
            return _build_fields([], [], {})

    def run(self, action_id, params, context):
        settings = context.get("settings") or {}
        params = params or {}
        if action_id == "sync_check":
            return self._sync(settings, context, write=False)
        if action_id == "sync_now":
            return self._sync_now(settings, context)
        if action_id == "linear_attach":
            return self._linear_now(settings, context)
        if action_id == "refresh_check":
            if params.get("event") == "m3u_refresh":
                payload = params.get("payload") or {}
            else:
                # Pressed by hand: act as after a refresh of the chosen account.
                payload = {"account_name": (_sync_settings(settings)["accounts"] or [""])[0]}
            return self._after_refresh(settings, context, payload)
        return {"status": "error", "message": f"Unknown action '{action_id}'"}

    def _after_refresh(self, settings, context, payload):
        """Sync check for the chosen account, then the linear attach check."""
        messages = []
        cfg = _sync_settings(settings)
        if cfg["enabled"] and (payload.get("account_name") or "").lower() in {a.lower() for a in cfg["accounts"]}:
            messages.append(self._sync(settings, context, write=True)["message"])
        linear = self._linear_auto(settings, context)
        if linear:
            messages.append(linear)
        return {"status": "ok", "message": "\n".join(messages) or "Nothing to do."}

    @staticmethod
    def _linear_auto(settings, context):
        """After a refresh: attach if a generation ended since the last pass. Never raises."""
        cfg = _linear_settings(settings)
        if not cfg["enabled"] or not cfg["url"]:
            return None
        try:
            return linear_run(cfg, context["data_dir"])
        except Exception as e:
            logging.getLogger(LOGGER_NAME).warning("Teamarr Assistant: linear attach skipped: %s", e)
            return None

    @staticmethod
    def _linear_now(settings, context):
        cfg = _linear_settings(settings)
        if not cfg["url"]:
            return {"status": "error", "message": "Linear: fill in the Teamarr URL first."}
        try:
            return {"status": "ok", "message": linear_run(cfg, context["data_dir"], force=True)}
        except Exception as e:
            logging.getLogger(LOGGER_NAME).exception("Teamarr Assistant: linear attach failed")
            return {"status": "error", "message": f"Linear: failed: {e}"}

    @staticmethod
    def _started(result, settings, data_dir):
        """Pass a start result through; when a generation started, attach once it ends."""
        if result == "started":
            _watch_generation(settings, data_dir)
        return result

    @staticmethod
    def _sync_problem(cfg):
        if not cfg["url"] or not cfg["accounts"] or not cfg["groups"]:
            return "Sync: fill in the Teamarr URL, M3U account(s) and groups first."
        if cfg["daily_time"] is None:
            return "Sync: the daily run time must look like 00:30, or be blank."
        return None

    def _sync(self, settings, context, write):
        log = logging.getLogger(LOGGER_NAME)
        cfg = _sync_settings(settings)
        problem = self._sync_problem(cfg)
        if problem:
            return {"status": "error", "message": problem}
        data_dir = context["data_dir"]
        state = _load_state(data_dir)
        names = _watched_names(cfg)
        try:
            now = _now()
            message, new_state = sync_check(
                cfg,
                names,
                now.date(),
                state,
                time.time(),
                lambda: self._started(_start_generation(cfg["url"]), settings, data_dir),
                write,
                clock=now.strftime("%H:%M"),
                start_daily=lambda: self._started(_start_daily(cfg["url"]), settings, data_dir),
            )
        except Exception as e:
            # Nothing is saved, so the same streams count as new on the next refresh.
            log.warning("Teamarr Assistant: could not start Teamarr: %s", e)
            return {"status": "error", "message": f"Sync: could not reach Teamarr at {cfg['url']}: {e}"}
        if write and new_state is not None:
            _save_state(data_dir, new_state)
            log.info("Teamarr Assistant: %s", message)
        if not write:
            message = f"Watching {len(names)} stream(s) in {', '.join(cfg['groups'])}.\n{message}"
            if state is None:
                message += " (Preview only, nothing was saved.)"
        return {"status": "ok", "message": message}

    def _sync_now(self, settings, context):
        cfg = _sync_settings(settings)
        problem = self._sync_problem(cfg)
        if problem:
            return {"status": "error", "message": problem}
        try:
            result = _start_generation(cfg["url"])
        except Exception as e:
            return {"status": "error", "message": f"Could not reach Teamarr at {cfg['url']}: {e}"}
        if result == "busy":
            return {"status": "ok", "message": "Teamarr is already generating."}
        self._started(result, settings, context["data_dir"])
        current = _relevant(_watched_names(cfg), _now().date(), cfg["today_only"])
        state = _load_state(context["data_dir"]) or {}
        _save_state(context["data_dir"], {**state, "names": sorted(current), "last_run": time.time()})
        return {"status": "ok", "message": "Started a Teamarr generation."}
