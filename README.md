<img src="logo.png" alt="" width="96">

# Teamarr Assistant

A plugin for [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr) that helps it work with [Teamarr](https://github.com/Pharaoh-Labs/teamarr). Formerly Team Feeds.

- **Teamarr sync:** starts a Teamarr generation when new streams appear in the M3U groups you choose, so channels show up soon after your provider posts them.
- **Linear attach:** after each Teamarr generation, adds a linear channel's streams to a Teamarr game channel when the Dispatcharr guide on that linear channel names both teams near kickoff. Catches guide titles Teamarr's own matcher misses, such as `College Football Conference Championship: Away Team at Home Team`.

Tested on Dispatcharr 0.33.0 and Teamarr 2.25.1. Version 3 tested on Dispatcharr 0.34.1 and Teamarr 2.28.1.

## Install

Copy this repository's files into `/data/plugins/teamarr_assistant` in your Dispatcharr data folder, then enable **Teamarr Assistant** on the Plugins page.

Or download `teamarr_assistant-3.0.1.zip` from Releases and import it on the Plugins page. Use that zip rather than GitHub's source zip, because Dispatcharr names the plugin after the zip's top folder.


## Upgrading from 2.x: team tags removed

Version 3 no longer adds team tags such as `(Team Name)` to stream names. Teamarr 2.28 and later does this itself: add each regional network and its team(s) under **Broadcaster Teams** in Teamarr's settings, and Teamarr puts that network's streams in the right home or away feed.

Before upgrading, copy your channel rows into Teamarr's Broadcaster Teams, then press **Remove Tags** in 2.x so the stream names go back to the provider's. Otherwise the tags stay until the next M3U refresh of that account. Teamarr matches the channel text as a whole word in the stream name, so `NETWORK` also covers `NETWORK 2`, but not `NETWORKSN`.

## Teamarr sync

1. Give each watched M3U account a frequent refresh schedule in Dispatcharr, for example a cron of `*/15 * * * *`. Dispatcharr only sees provider changes when it refreshes.
2. Fill in the Teamarr URL, pick one or more M3U accounts and the groups to watch, then turn on **Start Teamarr when new streams appear**. Press **Reload Plugin** on this plugin's page to see newly added accounts and groups in the lists.
3. Use **Check Sync** to see what it would do. **Refresh Check** runs the same steps as after a refresh of the chosen account.

Keep Teamarr's own schedule running as well, unless you use the daily run below. Generations also create the day's channels, remove finished ones, and attach and detach time-windowed streams from linear channels.

### Plugin-only generations

To have Teamarr generate only when this plugin says so:

1. Set **Daily run time**, for example `12:30 AM`.
2. In Teamarr, set the stream pre-buffer to `1440` minutes, so time-windowed streams attach during the daily run.
3. Turn off Teamarr's scheduler.

The daily run also refreshes Teamarr's team and league cache when it is stale, then generates on a later refresh. If Dispatcharr is down, Teamarr will not generate at all until it is back.

The first refresh after turning it on only records the current streams. A generation starts when later refreshes find new names. Teamarr's API must be reachable from Dispatcharr without a login.

## Linear attach

On by default. After every Teamarr generation (the plugin waits for one it started, and checks after each M3U refresh for any other), it looks at Teamarr's game channels and the Dispatcharr guide:

- A linear channel (any Dispatcharr channel with a guide that Teamarr does not manage) counts for a game when one of its programmes starts within the **Kickoff window** of the game and its title, sub-title or description names both teams. Team names come from Teamarr: full name, short name, the name without the mascot, and the team code in capitals. Accents, case, `State`/`St.` and category prefixes such as `College Football: ` are ignored.
- All of that channel's streams are added to the game channel, after the streams already there, up to **Most linear streams per channel**. Streams already on the channel are left alone.
- Nothing is ever removed. Teamarr resets a channel's streams on its next generation, so they are added again after each one.
- A stream you remove from a game channel in Dispatcharr is not added back to it, and neither is a stream you removed in Teamarr. The plugin keeps a small state file of what it saw for this.
- A programme that fits two game channels equally well (for example home and away feed channels of the same game) is skipped.
- **Leagues** limits it to some Teamarr league codes. **Dry run** only logs what it would add. **Attach Linear Streams Now** runs it at once.

It reads the guide with one database query per run, and calls Teamarr once for the channel list, once per league for team names (cached for 12 hours), and once for each channel that gets new streams.

## More by Brxdy22

- [M3U Failover](https://github.com/Brxdy22/Dispatcharr-M3U-Failover): Proxy that gives an M3U account several provider URLs and fails over between them. Docker image: [brxdy22/m3u-failover](https://hub.docker.com/r/brxdy22/m3u-failover).
- [Failover Manager](https://github.com/Brxdy22/Dispatcharr-Failover-Manager-Plugin): Retries a failed VOD stream on the next provider account that carries the title.
- [Gluetun AutoSwitch](https://github.com/Brxdy22/Dispatcharr-Gluetun-AutoSwitch-Plugin): Moves Gluetun to another VPN exit when streams slow down, VOD is refused or speed tests fail.
- [Clean Titles](https://github.com/Brxdy22/Dispatcharr-Clean-Titles-Plugin): Renames VOD movies and series to their official TMDB titles and tidies provider categories.

## Release notes

See [Releases](https://github.com/Brxdy22/Dispatcharr-Teamarr-Assistant-Plugin/releases/latest).

## Licence

MIT
