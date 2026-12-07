"""Run: python3 -m unittest test_plugin (from this folder)."""
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import date, datetime
from unittest import mock

import plugin as p

TODAY = date(2026, 11, 5)
CFG = {"today_only": True, "min_new": 1, "cooldown": 10}


class Dates(unittest.TestCase):
    def check(self, name, expected):
        self.assertIs(p._dated_today(name, TODAY), expected, name)

    def test_real_formats(self):
        self.check("Sports 59: A vs. B Nov 05 5:00PM ET (2026-11-05 17:00:15)", True)
        self.check("Sports 7: Basketball: A vs. B (A vs. B) (2026-11-05 11:00:20)", True)
        self.check("GROUP 03: A vs. B (NET) @ 5 Nov 01:00 PM ET", True)
        self.check("GROUP 02: Basketball (W) A at B Thu @ Nov 05 06:30PM ET", True)

    def test_other_dates(self):
        self.check("Sports 590: (2098-12-31 08:07:11)", False)
        self.check("GROUP 03: A vs. B (NET) @ 4 Nov 01:00 PM ET", False)
        self.check("Sports 1: A vs. B Nov 04 5:00PM ET (2026-11-04 17:00:15)", False)

    def test_time_is_not_a_day(self):
        # "Nov 06:00" must not read as Nov 6, and "5 Nov" is the real date.
        self.check("GROUP 01: A vs. B @ 5 Nov 06:00 PM ET", True)
        self.check("GROUP 01: A vs. B @ 6 Nov 05:00 PM ET", False)

    def test_undated(self):
        self.check("Football 27: 1pm Marshall at Old Dominion", None)
        self.check("Marshall 5 at Mayfield", None)


class Check(unittest.TestCase):
    def run_check(self, names, state, start=None, now=10000, write=True, **cfg):
        start = start or mock.Mock(return_value="started")
        return p.sync_check({**CFG, **cfg}, names, TODAY, state, now, start, write), start

    def test_first_check_only_saves(self):
        (msg, state), start = self.run_check({"A Nov 05"}, None)
        start.assert_not_called()
        self.assertEqual(state["names"], ["A Nov 05"])

    def test_nothing_new(self):
        (_, state), start = self.run_check({"A Nov 05"}, {"names": ["A Nov 05"], "last_run": 0})
        start.assert_not_called()
        self.assertEqual(state["names"], ["A Nov 05"])

    def test_new_name_starts_once(self):
        old = {"names": ["A Nov 05"], "last_run": 0}
        (_, state), start = self.run_check({"A Nov 05", "B Nov 05"}, old)
        start.assert_called_once()
        self.assertEqual(state, {"names": ["A Nov 05", "B Nov 05"], "last_run": 10000})
        (_, _), again = self.run_check({"A Nov 05", "B Nov 05"}, state, now=20000)
        again.assert_not_called()

    def test_other_day_ignored(self):
        (_, _), start = self.run_check({"A Nov 04", "B Nov 06"}, {"names": [], "last_run": 0})
        start.assert_not_called()

    def test_today_filter_off(self):
        (_, _), start = self.run_check({"B Nov 06"}, {"names": [], "last_run": 0}, today_only=False)
        start.assert_called_once()

    def test_undated_counts(self):
        (_, _), start = self.run_check({"Football 1: 1pm A at B"}, {"names": [], "last_run": 0})
        start.assert_called_once()

    def test_busy_stays_new(self):
        busy = mock.Mock(return_value="busy")
        old = {"names": [], "last_run": 0}
        (_, state), _ = self.run_check({"B Nov 05"}, old, start=busy)
        self.assertEqual(state["names"], [])
        (_, _), start = self.run_check({"B Nov 05"}, state)
        start.assert_called_once()

    def test_cooldown_stays_new(self):
        old = {"names": [], "last_run": 9900}
        (_, state), start = self.run_check({"B Nov 05"}, old)
        start.assert_not_called()
        self.assertEqual(state["names"], [])
        self.assertEqual(state["last_run"], 9900)

    def test_min_new_accumulates(self):
        (_, state), start = self.run_check({"A Nov 05"}, {"names": [], "last_run": 0}, min_new=2)
        start.assert_not_called()
        (_, _), start = self.run_check({"A Nov 05", "B Nov 05"}, state, min_new=2)
        start.assert_called_once()

    def test_removed_names_forgotten(self):
        (_, state), _ = self.run_check(set(), {"names": ["A Nov 05"], "last_run": 5})
        self.assertEqual(state, {"names": [], "last_run": 5})

    def test_preview_never_starts_or_saves(self):
        (_, state), start = self.run_check({"B Nov 05"}, {"names": [], "last_run": 0}, write=False)
        start.assert_not_called()
        self.assertIsNone(state)

    def test_failure_propagates(self):
        boom = mock.Mock(side_effect=OSError("down"))
        with self.assertRaises(OSError):
            self.run_check({"B Nov 05"}, {"names": [], "last_run": 0}, start=boom)


class Daily(unittest.TestCase):
    def go(self, state, clock, names=frozenset({"A Nov 05"}), write=True, daily_result="started"):
        start = mock.Mock(return_value="started")
        daily = mock.Mock(return_value=daily_result)
        cfg = {**CFG, "daily_time": "00:30"}
        out = p.sync_check(cfg, set(names), TODAY, state, 10000, start, write, clock=clock, start_daily=daily)
        return out, start, daily

    def test_due_runs_once(self):
        (_, state), start, daily = self.go({"names": ["A Nov 05"], "last_run": 0}, "00:30")
        daily.assert_called_once()
        start.assert_not_called()
        self.assertEqual(state["last_daily"], "2026-11-05")
        (_, _), _, daily = self.go(state, "00:45")
        daily.assert_not_called()

    def test_catches_up_late(self):
        (_, _), _, daily = self.go({"names": [], "last_run": 0, "last_daily": "2026-11-03"}, "09:15")
        daily.assert_called_once()

    def test_ignores_cooldown(self):
        (_, _), _, daily = self.go({"names": [], "last_run": 9999}, "00:30")
        daily.assert_called_once()

    def test_midnight_names_wait(self):
        (_, state), start, daily = self.go({"names": [], "last_run": 0}, "00:00")
        start.assert_not_called()
        daily.assert_not_called()
        self.assertEqual(state["names"], [])

    def test_busy_retries(self):
        (_, state), _, _ = self.go({"names": [], "last_run": 0}, "00:30", daily_result="busy")
        self.assertNotIn("last_daily", state)
        (_, _), _, daily = self.go(state, "00:45")
        daily.assert_called_once()

    def test_new_after_daily_runs_normally(self):
        state = {"names": [], "last_run": 0, "last_daily": "2026-11-05"}
        (_, new), start, _ = self.go(state, "14:00")
        start.assert_called_once()
        self.assertEqual(new["last_daily"], "2026-11-05")

    def test_preview_writes_nothing(self):
        (_, state), _, daily = self.go({"names": [], "last_run": 0}, "00:30", write=False)
        daily.assert_not_called()
        self.assertIsNone(state)

    def test_off_when_blank(self):
        start = mock.Mock(return_value="started")
        p.sync_check({**CFG, "daily_time": ""}, {"A Nov 05"}, TODAY, {"names": [], "last_run": 0}, 10000, start, True)
        start.assert_called_once()

    def test_clock(self):
        self.assertEqual(p._clock("0:30"), "00:30")
        self.assertEqual(p._clock(" "), "")
        self.assertIsNone(p._clock("25:00"))
        self.assertIsNone(p._clock("noon"))


class Starting(unittest.TestCase):
    def response(self, body=b"{}"):
        r = mock.MagicMock()
        r.__enter__.return_value = r
        r.read.return_value = body
        return r

    def status(self, running):
        return self.response(json.dumps({"in_progress": running}).encode())

    def test_busy_skips_post(self):
        with mock.patch("urllib.request.urlopen", side_effect=[self.status(True)]) as u:
            self.assertEqual(p._start_generation("http://t"), "busy")
        self.assertEqual(u.call_count, 1)

    def test_fast_finish(self):
        with mock.patch("urllib.request.urlopen", side_effect=[self.status(False), self.response()]):
            self.assertEqual(p._start_generation("http://t"), "started")

    def test_conflict_is_busy(self):
        err = urllib.error.HTTPError("u", 409, "x", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=[self.status(False), err]):
            self.assertEqual(p._start_generation("http://t"), "busy")

    def test_timeout_confirmed_by_status(self):
        for timeout in (TimeoutError(), urllib.error.URLError(TimeoutError())):
            with mock.patch("urllib.request.urlopen", side_effect=[self.status(False), timeout, self.status(True)]):
                self.assertEqual(p._start_generation("http://t"), "started")

    def test_timeout_not_confirmed_raises(self):
        with mock.patch("urllib.request.urlopen", side_effect=[self.status(False), TimeoutError(), self.status(False)]):
            with self.assertRaises(RuntimeError):
                p._start_generation("http://t")


class Cache(unittest.TestCase):
    def response(self, data):
        r = mock.MagicMock()
        r.__enter__.return_value = r
        r.read.return_value = json.dumps(data).encode()
        return r

    def test_stale_starts_refresh_then_waits(self):
        calls = [self.response({"is_stale": True}), self.response({})]
        with mock.patch("urllib.request.urlopen", side_effect=calls) as u, \
                mock.patch.object(p, "_start_generation") as g:
            self.assertEqual(p._start_daily("http://t"), "busy")
        g.assert_not_called()
        self.assertEqual(u.call_args_list[1].args[0].get_method(), "POST")

    def test_refreshing_waits(self):
        with mock.patch("urllib.request.urlopen", side_effect=[self.response({"refresh_in_progress": True})]), \
                mock.patch.object(p, "_start_generation") as g:
            self.assertEqual(p._start_daily("http://t"), "busy")
        g.assert_not_called()

    def test_fresh_generates(self):
        with mock.patch("urllib.request.urlopen", side_effect=[self.response({"is_stale": False})]), \
                mock.patch.object(p, "_start_generation", return_value="started"):
            self.assertEqual(p._start_daily("http://t"), "started")

    def test_failed_cache_does_not_block(self):
        with mock.patch("urllib.request.urlopen", side_effect=[self.response({"is_stale": True, "last_error": "x"})]), \
                mock.patch.object(p, "_start_generation", return_value="started"):
            self.assertEqual(p._start_daily("http://t"), "started")


class Refresh(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.ctx = lambda s: {"settings": s, "data_dir": self.dir}
        self.on = {"sync_enabled": True, "teamarr_url": "http://t", "sync_account": "Prov", "sync_groups": "G"}
        patcher = mock.patch.object(p.Plugin, "_linear_auto", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def event(self, settings, account="Prov"):
        params = {"event": "m3u_refresh", "payload": {"account_name": account}}
        with mock.patch.object(p.Plugin, "_sync", return_value={"message": "synced"}) as s:
            result = p.Plugin().run("refresh_check", params, self.ctx(settings))
        return s, result

    def test_refresh_syncs(self):
        s, result = self.event(self.on)
        s.assert_called_once()
        self.assertEqual(result, {"status": "ok", "message": "synced"})

    def test_other_account_no_sync(self):
        s, result = self.event(self.on, account="Other")
        s.assert_not_called()
        self.assertEqual(result["status"], "ok")

    def test_disabled_no_sync(self):
        s, _ = self.event({**self.on, "sync_enabled": False})
        s.assert_not_called()

    def test_refresh_never_renames_streams(self):
        # 3.0: no team tags. Old tag rows in saved settings are ignored and no stream is written.
        old = {**self.on, "channels": [{"channel": "X", "teams": "Y"}], "mappings": "X = Y"}
        stream_model = mock.MagicMock()
        models = mock.MagicMock(Stream=stream_model, ChannelStream=mock.MagicMock())
        with mock.patch.dict("sys.modules", {"apps": mock.MagicMock(), "apps.channels": mock.MagicMock(),
                                             "apps.channels.models": models}):
            s, result = self.event(old)
        s.assert_called_once()
        stream_model.objects.filter.return_value.update.assert_not_called()
        self.assertNotIn("Tag", result["message"])
        for name in ("_apply", "_remove", "_matches", "_rules", "_strip_tags", "_parse"):
            self.assertFalse(hasattr(p.Plugin, name) or hasattr(p, name), name)

    def test_tag_actions_gone(self):
        for action in ("apply", "preview", "remove_tags"):
            r = p.Plugin().run(action, {}, self.ctx(self.on))
            self.assertEqual(r["status"], "error", action)

    def test_manual_refresh_check_uses_chosen_account(self):
        with mock.patch.object(p.Plugin, "_sync", return_value={"message": "synced"}) as s:
            r = p.Plugin().run("refresh_check", {}, self.ctx(self.on))
        s.assert_called_once()
        self.assertEqual(r["message"], "synced")

    def test_nothing_to_report(self):
        s, result = self.event({**self.on, "sync_enabled": False})
        self.assertEqual(result, {"status": "ok", "message": "Nothing to do."})

    def test_failed_start_saves_nothing(self):
        p._save_state(self.dir, {"names": [], "last_run": 0})
        with mock.patch.object(p, "_watched_names", return_value={"B Nov 05"}), \
                mock.patch.object(p, "_now", return_value=datetime(2026, 11, 5, 12, 0)), \
                mock.patch.object(p, "_start_generation", side_effect=OSError("down")):
            r = p.Plugin()._sync(self.on, self.ctx(self.on), write=True)
        self.assertEqual(r["status"], "error")
        self.assertEqual(p._load_state(self.dir)["names"], [])

    def test_missing_settings(self):
        r = p.Plugin().run("sync_check", {}, self.ctx({}))
        self.assertEqual(r["status"], "error")

    def test_corrupt_state_is_first_check(self):
        with open(os.path.join(self.dir, p.STATE_FILE), "w") as f:
            f.write("{bad")
        self.assertIsNone(p._load_state(self.dir))


class Dropdowns(unittest.TestCase):
    def build(self, accounts=(), groups=(), settings=None):
        return {f["id"]: f for f in p._build_fields(list(accounts), list(groups), settings or {})}

    def values(self, field):
        return [o["value"] for o in field["options"]]

    def test_accounts_and_groups(self):
        fields = self.build(["b", "A"], [("Zed", "A"), ("news", "A"), ("news", "b")])
        self.assertEqual(self.values(fields["sync_account"]), ["A", "b"])
        self.assertEqual(
            fields["sync_groups"]["options"],
            [{"value": "news", "label": "news (A, b)"}, {"value": "Zed", "label": "Zed (A)"}],
        )

    def test_saved_values_stay_offered(self):
        saved = {"sync_account": "Gone", "sync_groups": ["Old", "Live"], "sync_daily_time": "07:45"}
        fields = self.build(["A"], [("Live", "A")], saved)
        self.assertEqual(self.values(fields["sync_account"]), ["A", "Gone"])
        self.assertEqual(self.values(fields["sync_groups"]), ["Live", "Old"])
        self.assertIn("07:45", self.values(fields["sync_daily_time"]))

    def test_old_text_groups_stay_offered(self):
        fields = self.build(settings={"sync_groups": "A, B"})
        self.assertEqual(self.values(fields["sync_groups"]), ["A", "B"])

    def test_no_blank_option_values(self):
        # Dispatcharr's field check drops a whole field over one blank option value.
        for field in self.build(settings={"sync_account": "", "sync_daily_time": ""}).values():
            self.assertTrue(all(o["value"] for o in field.get("options", [])), field["id"])

    def test_times(self):
        options = {o["value"]: o["label"] for o in p._time_options()}
        self.assertEqual(len(options), 49)
        self.assertEqual(options["off"], "Off")
        self.assertEqual(options["00:30"], "12:30 AM")
        self.assertEqual(options["12:00"], "12:00 PM")
        self.assertEqual(options["23:30"], "11:30 PM")

    def test_settings_read_both_forms(self):
        self.assertEqual(p._sync_settings({"sync_groups": ["A, B", " C "]})["groups"], ["A, B", "C"])
        self.assertEqual(p._sync_settings({"sync_groups": "A, B"})["groups"], ["A", "B"])
        self.assertEqual(p._sync_settings({})["groups"], [])

    def test_daily_off(self):
        self.assertEqual(p._sync_settings({"sync_daily_time": "off"})["daily_time"], "")
        self.assertEqual(p._sync_settings({})["daily_time"], "")
        self.assertEqual(p._sync_settings({"sync_daily_time": "00:30"})["daily_time"], "00:30")

    def test_lists_failing_keeps_plugin_loading(self):
        with mock.patch.object(p, "_choices", side_effect=RuntimeError):
            with self.assertLogs(p.LOGGER_NAME, "ERROR"):
                fields = {f["id"]: f for f in p.Plugin().fields}
        self.assertEqual(fields["sync_groups"]["options"], [])
        self.assertEqual(len(fields["sync_daily_time"]["options"]), 49)


class Manifest(unittest.TestCase):
    def test_no_provider_defaults(self):
        fields = {f["id"]: f for f in p._MANIFEST["fields"]}
        self.assertFalse(fields["sync_enabled"]["default"])
        self.assertEqual(fields["sync_account"]["default"], "")
        self.assertEqual(fields["sync_groups"]["default"], [])
        self.assertEqual(fields["sync_groups"]["options"], [])
        self.assertEqual(fields["sync_account"]["options"], [])

    def test_event_on_refresh_check_only(self):
        with_events = [a["id"] for a in p._MANIFEST["actions"] if a.get("events")]
        self.assertEqual(with_events, ["refresh_check"])

    def test_no_tag_fields_or_actions(self):
        self.assertFalse({"help", "channels", "mappings"} & {f["id"] for f in p._MANIFEST["fields"]})
        self.assertFalse({"apply", "preview", "remove_tags"} & {a["id"] for a in p._MANIFEST["actions"]})
        self.assertNotIn("tag", json.dumps(p._MANIFEST).lower())


# ---------------------------------------------------------------- linear attach (2.1)
from datetime import timedelta, timezone  # noqa: E402

UTC = timezone.utc
KICK = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)
GAME = 501
NET = 601  # linear channel, streams 11, 12, 13
NET2 = 602  # second linear channel, streams 21, 22
BCAST = 603  # broadcast channel whose guide never names the game, stream 31


def managed_row(channel=GAME, home="Georgia Southern Eagles", away="Louisiana Tech Bulldogs",
                start=KICK, league="college-football", tid=None, home_abbrev="GASO", away_abbrev="LT"):
    return {
        "id": tid or channel + 1000, "channel_type": "event", "dispatcharr_channel_id": channel,
        "channel_name": f"Football | {away_abbrev}/{home_abbrev}", "home_team": home, "away_team": away,
        "home_team_abbrev": home_abbrev, "away_team_abbrev": away_abbrev,
        "event_date": start.isoformat(), "league": league, "deleted_at": None,
    }


TEAMS = [
    {"team_name": "Georgia Southern Eagles", "team_short_name": "GA Southern"},
    {"team_name": "Louisiana Tech Bulldogs", "team_short_name": "Louisiana Tech"},
    {"team_name": "Duke Blue Devils", "team_short_name": "Duke"},
    {"team_name": "North Carolina Tar Heels", "team_short_name": "North Carolina"},
    {"team_name": "Kansas Jayhawks", "team_short_name": "Kansas"},
    {"team_name": "Kentucky Wildcats", "team_short_name": "Kentucky"},
]


class FakeWorld:
    """Teamarr API + Dispatcharr tables, enough for linear_run."""

    def __init__(self, test, managed, programmes, removed_in_teamarr=None):
        self.managed = managed
        self.programmes = programmes
        self.removed_in_teamarr = removed_in_teamarr or {}
        self.status = {"in_progress": False, "completed_at": "2026-12-04T20:00:00+00:00"}
        self.streams = {GAME: [1], NET: [11, 12, 13], NET2: [21, 22], BCAST: [31]}
        for row in managed:
            self.streams.setdefault(row["dispatcharr_channel_id"], [])
        self.guides = {7001: [(NET, "Sports Network")], 7002: [(NET2, "Sports Network 2")], 7003: [(BCAST, "Broadcast")]}
        self.writes = []
        self.calls = []
        p._league_cache.clear()
        for name, fake in (("_get_json", self.get_json), ("_current_streams", self.current),
                           ("_linear_sources", self.sources), ("_programmes", self.guide),
                           ("_write_adds", self.write)):
            patcher = mock.patch.object(p, name, side_effect=fake)
            patcher.start()
            test.addCleanup(patcher.stop)

    def get_json(self, url):
        self.calls.append(url)
        if url.endswith("/epg/generate/status"):
            return dict(self.status)
        if url.endswith("/channels/managed"):
            return {"channels": self.managed}
        if "/cache/leagues/" in url:
            return [dict(t) for t in TEAMS]
        if url.endswith("/streams"):
            tid = int(url.split("/")[-2])
            return {"removed_streams": [{"dispatcharr_stream_id": s} for s in self.removed_in_teamarr.get(tid, [])]}
        raise AssertionError(url)

    def current(self, ids):
        return {int(c): list(self.streams.get(int(c), [])) for c in ids}

    def sources(self, exclude):
        return {e: [x for x in v if x[0] not in exclude] for e, v in self.guides.items()}

    def guide(self, epg_ids, starts, window):
        return [r for r in self.programmes if r[0] in epg_ids]

    def write(self, adds):
        self.writes.append(adds)
        n = 0
        for ch, sids in adds.items():
            for sid in sids:
                if sid not in self.streams[ch]:
                    self.streams[ch].append(sid)
                    n += 1
        return n

    def generation(self, when):
        self.status = {"in_progress": False, "completed_at": when}


def prog(epg, title, sub=None, desc=None, start=KICK):
    return (epg, start, title, sub, desc)


class Linear(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg = p._linear_settings({"teamarr_url": "http://t"})

    def run_linear(self, world, force=False, **cfg):
        return p.linear_run({**self.cfg, **cfg}, self.dir, force=force)

    def test_settings_defaults(self):
        self.assertEqual((self.cfg["enabled"], self.cfg["window"], self.cfg["max"], self.cfg["leagues"],
                          self.cfg["dry_run"]), (True, 15, 6, set(), False))
        cfg = p._linear_settings({"linear_leagues": "NBA, college-football", "linear_dry_run": True})
        self.assertEqual(cfg["leagues"], {"nba", "college-football"})
        self.assertTrue(cfg["dry_run"])

    def test_colon_without_space_attaches(self):
        title = "College Football Sun Belt Championship: Louisiana Tech at Georgia Southern"
        world = FakeWorld(self, [managed_row()], [prog(7001, title)])
        message = self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1, 11, 12, 13])
        self.assertIn("Attached 3 stream(s) to 1 channel(s)", message)
        self.assertIn("'Louisiana Tech at Georgia Southern'", message)

    def test_title_and_sub_title_split(self):
        world = FakeWorld(self, [managed_row()], [
            prog(7001, "College Football", "Sun Belt Championship: Louisiana Tech at Georgia Southern")])
        self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1, 11, 12, 13])

    def test_no_matchup_text_attaches_nothing(self):
        world = FakeWorld(self, [managed_row()], [
            prog(7003, "College Football", "Conference Football", "Live coverage of the game.")])
        message = self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1])
        self.assertEqual(world.writes, [])
        self.assertIn("0 of 1 game(s)", message)

    def test_two_games_same_time_no_cross_attach(self):
        other = managed_row(channel=502, home="North Carolina Tar Heels", away="Duke Blue Devils",
                            home_abbrev="UNC", away_abbrev="DUKE", league="mens-college-basketball")
        world = FakeWorld(self, [managed_row(), other], [
            prog(7001, "College Football: Louisiana Tech at Georgia Southern"),
            prog(7002, "Men's College Basketball", "Duke at North Carolina")])
        self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1, 11, 12, 13])
        self.assertEqual(world.streams[502], [21, 22])

    def test_outside_window_ignored(self):
        world = FakeWorld(self, [managed_row()], [
            prog(7001, "Louisiana Tech at Georgia Southern", start=KICK + timedelta(minutes=31))])
        self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1])

    def test_inside_window_counts(self):
        world = FakeWorld(self, [managed_row()], [
            prog(7001, "Louisiana Tech at Georgia Southern", start=KICK - timedelta(minutes=15))])
        self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1, 11, 12, 13])

    def test_idempotent_rerun(self):
        world = FakeWorld(self, [managed_row()], [prog(7001, "Louisiana Tech at Georgia Southern")])
        world.streams[GAME] = [1, 11, 13]  # already added by hand
        self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1, 11, 13, 12])
        message = self.run_linear(world, force=True)
        self.assertEqual(world.streams[GAME], [1, 11, 13, 12])
        self.assertEqual(len(world.writes), 1)
        self.assertIn("0 new, 3 already there", message)

    def test_only_runs_once_per_generation(self):
        world = FakeWorld(self, [managed_row()], [prog(7001, "Louisiana Tech at Georgia Southern")])
        self.assertIsNotNone(self.run_linear(world))
        self.assertIsNone(self.run_linear(world))
        self.assertEqual(sum(u.endswith("/channels/managed") for u in world.calls), 1)

    def test_waits_while_generating(self):
        world = FakeWorld(self, [managed_row()], [prog(7001, "Louisiana Tech at Georgia Southern")])
        world.status = {"in_progress": True, "completed_at": "x"}
        self.assertIsNone(self.run_linear(world))
        self.assertEqual(world.writes, [])

    def test_user_removed_stream_not_added_again(self):
        world = FakeWorld(self, [managed_row()], [prog(7001, "Louisiana Tech at Georgia Southern")])
        self.run_linear(world)
        world.streams[GAME].remove(12)  # the user removes one, no generation since
        self.run_linear(world)  # refresh pass notices it
        world.streams[GAME] = [1]  # next generation drops all extras
        world.generation("2099-01-01T00:00:00+00:00")
        self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1, 11, 13])

    def test_teamarr_drop_is_added_back(self):
        world = FakeWorld(self, [managed_row()], [prog(7001, "Louisiana Tech at Georgia Southern")])
        self.run_linear(world)
        world.streams[GAME] = [1]
        world.generation("2099-01-01T00:00:00+00:00")
        self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1, 11, 12, 13])

    def test_removed_in_teamarr_skipped(self):
        world = FakeWorld(self, [managed_row(tid=77)], [prog(7001, "Louisiana Tech at Georgia Southern")],
                          removed_in_teamarr={77: [12]})
        self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1, 11, 13])

    def test_dry_run_writes_nothing(self):
        world = FakeWorld(self, [managed_row()], [prog(7001, "Louisiana Tech at Georgia Southern")])
        message = self.run_linear(world, dry_run=True)
        self.assertEqual(world.writes, [])
        self.assertEqual(world.streams[GAME], [1])
        self.assertIn("Would attach 3 stream(s)", message)
        self.assertEqual(p._load_linear_state(self.dir).get("tracked", {}), {})

    def test_abbrev_and_full_names(self):
        for text in ("Louisiana Tech at GA Southern", "Louisiana Tech vs. Georgia Southern",
                     "LOUISIANA TECH @ GEORGIA SOUTHERN EAGLES"):
            with self.subTest(text=text):
                self.dir = tempfile.mkdtemp()
                world = FakeWorld(self, [managed_row()], [prog(7001, "College Football", text)])
                self.run_linear(world)
                self.assertEqual(world.streams[GAME], [1, 11, 12, 13])

    def test_full_name_guide_short_team(self):
        variants = p._team_variants("Georgia Southern Eagles", ["GA Southern"])
        self.assertIn("georgia southern", variants)
        self.assertIn("ga southern", variants)

    def test_accents_case_and_state(self):
        home = p._make_team("San José State Spartans", "SJSU", ["San José St"])
        away = p._make_team("Hawai'i Rainbow Warriors", "HAW", ["Hawai'i"])
        self.assertTrue(p._programme_score("SAN JOSE STATE vs. Hawaii", None, None, home, away))
        self.assertTrue(p._programme_score("San Jose St. at Hawai`i", None, None, home, away))

    def test_abbrev_needs_upper_case_word(self):
        home = p._make_team("Tennessee Titans", "TEN", ["Titans"])
        away = p._make_team("Seattle Seahawks", "SEA", ["Seahawks"])
        self.assertTrue(p._programme_score("NFL Football", "TEN at SEA", None, home, away))
        self.assertFalse(p._programme_score("Big Ten talk", "ten minutes at sea", None, home, away))

    def test_longer_name_not_reused(self):
        home = p._make_team("Georgia Bulldogs", "UGA", ["Georgia"])
        away = p._make_team("Georgia Tech Yellow Jackets", "GT", ["Georgia Tech"])
        self.assertFalse(p._programme_score("Georgia Tech at Clemson", None, None, home, away))
        self.assertTrue(p._programme_score("Georgia Tech at Georgia", None, None, home, away))

    def test_strip_prefix(self):
        for title in ("College Football : A at B", "College Football: A at B", "College Football - A at B",
                      "Football Championship:  A at B"):
            self.assertEqual(p._strip_prefix(title), "A at B")
        self.assertEqual(p._strip_prefix("A at B"), "A at B")
        self.assertEqual(p._strip_prefix("Time: 7:30"), "7:30")

    def test_cap_per_channel(self):
        world = FakeWorld(self, [managed_row()], [
            prog(7001, "Louisiana Tech at Georgia Southern"), prog(7002, "Louisiana Tech at Georgia Southern")])
        self.run_linear(world, max=4)
        self.assertEqual(world.streams[GAME], [1, 11, 12, 13, 21])

    def test_league_filter(self):
        world = FakeWorld(self, [managed_row()], [prog(7001, "Louisiana Tech at Georgia Southern")])
        self.run_linear(world, leagues={"nba"})
        self.assertEqual(world.streams[GAME], [1])

    def test_teamarr_channels_are_not_sources(self):
        world = FakeWorld(self, [managed_row()], [prog(7001, "Louisiana Tech at Georgia Southern")])
        world.guides[7004] = [(GAME, "Teamarr game")]
        world.programmes.append(prog(7004, "Louisiana Tech at Georgia Southern"))
        self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1, 11, 12, 13])

    def test_tie_goes_nowhere(self):
        twin = managed_row(channel=502, tid=1502)
        world = FakeWorld(self, [managed_row(), twin], [prog(7001, "Louisiana Tech at Georgia Southern")])
        self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1])
        self.assertEqual(world.streams[502], [])

    def test_deleted_and_team_channels_skipped(self):
        rows = [dict(managed_row(), deleted_at="2026-12-04"), dict(managed_row(channel=502), channel_type="team")]
        self.assertEqual(p._games(rows, {}, set()), [])

    def test_removed_lookup_failure_skips_channel(self):
        world = FakeWorld(self, [managed_row()], [prog(7001, "Louisiana Tech at Georgia Southern")])
        real = world.get_json

        def broken(url):
            if url.endswith("/streams"):
                raise OSError("down")
            return real(url)

        p._get_json.side_effect = broken
        self.run_linear(world)
        self.assertEqual(world.streams[GAME], [1])

    def test_other_run_holds_lock(self):
        world = FakeWorld(self, [managed_row()], [prog(7001, "Louisiana Tech at Georgia Southern")])
        with p._Lock(self.dir) as got:
            self.assertTrue(got)
            self.assertIn("another run", self.run_linear(world))
        self.assertEqual(world.writes, [])


class LinearHooks(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.ctx = {"settings": {"teamarr_url": "http://t"}, "data_dir": self.dir}

    def test_refresh_runs_linear_pass(self):
        with mock.patch.object(p, "linear_run", return_value="Linear: done") as run:
            r = p.Plugin().run("refresh_check", {"event": "m3u_refresh", "payload": {"account_name": "X"}},
                               {**self.ctx, "settings": {"teamarr_url": "http://t"}})
        run.assert_called_once()
        self.assertEqual(r["message"], "Linear: done")

    def test_refresh_linear_disabled(self):
        with mock.patch.object(p, "linear_run") as run:
            p.Plugin()._linear_auto({"teamarr_url": "http://t", "linear_enabled": False}, self.ctx)
        run.assert_not_called()

    def test_refresh_linear_error_is_quiet(self):
        with mock.patch.object(p, "linear_run", side_effect=OSError("down")):
            self.assertIsNone(p.Plugin()._linear_auto({"teamarr_url": "http://t"}, self.ctx))

    def test_manual_action_forces(self):
        with mock.patch.object(p, "linear_run", return_value="Linear: x") as run:
            r = p.Plugin().run("linear_attach", {}, self.ctx)
        self.assertEqual(r, {"status": "ok", "message": "Linear: x"})
        self.assertTrue(run.call_args.kwargs["force"])

    def test_manual_action_needs_url(self):
        r = p.Plugin().run("linear_attach", {}, {"settings": {"teamarr_url": ""}, "data_dir": self.dir})
        self.assertEqual(r["status"], "error")

    def test_watch_only_after_start(self):
        with mock.patch.object(p, "_watch_generation") as watch:
            self.assertEqual(p.Plugin._started("busy", {}, self.dir), "busy")
            watch.assert_not_called()
            self.assertEqual(p.Plugin._started("started", {}, self.dir), "started")
            watch.assert_called_once()

    def test_sync_now_starts_watcher(self):
        on = {"sync_enabled": True, "teamarr_url": "http://t", "sync_account": "Prov", "sync_groups": "G"}
        with mock.patch.object(p, "_start_generation", return_value="started"), \
                mock.patch.object(p, "_watched_names", return_value=set()), \
                mock.patch.object(p, "_watch_generation") as watch:
            p.Plugin().run("sync_now", {}, {"settings": on, "data_dir": self.dir})
        watch.assert_called_once()

    def test_watcher_attaches_when_done(self):
        statuses = iter([{"in_progress": True}, {"in_progress": False, "completed_at": "z"}])
        done = mock.Mock()
        with mock.patch.object(p, "_get_json", side_effect=lambda u: next(statuses)), \
                mock.patch.object(p, "linear_run", side_effect=lambda *a, **k: done()), \
                mock.patch.object(p.time, "sleep"), \
                mock.patch.object(p.threading, "Thread") as thread:
            p._watch_generation({"teamarr_url": "http://t"}, self.dir)
            thread.call_args.kwargs["target"]()
        done.assert_called_once()
        self.assertNotIn(self.dir, p._watching)

    def test_watcher_off_when_disabled(self):
        with mock.patch.object(p.threading, "Thread") as thread:
            p._watch_generation({"teamarr_url": "http://t", "linear_enabled": False}, self.dir)
        thread.assert_not_called()


class LinearManifest(unittest.TestCase):
    def test_fields_and_action(self):
        fields = {f["id"]: f for f in p._MANIFEST["fields"]}
        self.assertTrue(fields["linear_enabled"]["default"])
        self.assertEqual(fields["linear_window_minutes"]["default"], 15)
        self.assertEqual(fields["linear_max_streams"]["default"], 6)
        self.assertEqual(fields["linear_leagues"]["default"], "")
        self.assertFalse(fields["linear_dry_run"]["default"])
        self.assertIn("linear_attach", [a["id"] for a in p._MANIFEST["actions"]])
        self.assertEqual(p._MANIFEST["version"], "3.0.0.1")


if __name__ == "__main__":
    unittest.main()
