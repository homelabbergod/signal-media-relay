# Signal Media Relay

**Version 0.12.0** · [Changelog](CHANGELOG.md) · [Releases](https://github.com/homelabbergod/signal-media-relay/releases) · [Source on GitHub](https://github.com/homelabbergod/signal-media-relay) · Docker image: [`homelabbergod/signal-media-relay`](https://hub.docker.com/r/homelabbergod/signal-media-relay)

Announces new movies and episodes from **Sonarr/Radarr** (or **Jellyfin**) in a **Signal group**. Group members can request movies and shows right from the chat.

```
🎬 New movie: Example Movie (2024)            📺 3 new episodes: Example Show – Season 2
Quality: Bluray-1080p                         S02E01 – Episode One
🙋 Requested by Anna             [poster]     S02E02 – Episode Two …            [poster]
```

- One message per show instead of one per episode: it waits until Sonarr/Radarr finished downloading that show or movie. Posters included, no duplicates.
- `!request <title>` in the chat adds movies and shows to Radarr/Sonarr. You can also pick a specific release.
- Bot messages in English or German (`BOT_LANGUAGE=en|de`).
- A single Python file with no dependencies, running in a hardened container (non-root, read-only).

```
Sonarr / Radarr / Jellyfin ──webhook──▶ relay :8090 ──▶ signal-cli-rest-api ──▶ Signal group
```

## Quick start (Docker Compose)

You need Docker and a phone number for the bot. A dedicated number is recommended; see [Security](#security).

```bash
git clone https://github.com/homelabbergod/signal-media-relay.git && cd signal-media-relay
docker compose up -d signal-api
```

1. **Link the bot account:** open `http://localhost:8080/v1/qrcodelink?device_name=media-relay` and scan the code in Signal under *Settings → Linked devices*.
2. **Create a group** with the bot in it. Then open `http://localhost:8080/v1/groups/<bot-number>` and copy the `"id"` (`group.…`).
3. **Configure** the `environment:` block in `docker-compose.yml`. Every option is commented there. At least set:
   ```yaml
   SIGNAL_NUMBER: "+4900000000000"
   SIGNAL_RECIPIENT: "group.…"
   RELAY_TOKEN: "…"        # python -c "import secrets;print(secrets.token_urlsafe(24))"
   BOT_LANGUAGE: "en"      # or "de"
   ```
4. **Start the relay:** run `docker compose up -d --build`. Then `http://localhost:8090/health` should show `"status": "ok"`.

> Signal has no broadcast channels. To make the group act like one, set *Group settings → Send messages → Only admins*. Members can still use the bot via direct message.

## Unraid

1. **Private network:** run `docker network create signal-net` in the Unraid terminal. Then set *Settings → Docker → Preserve user defined networks* to **Yes**.
2. **Signal API container:**

   | Setting | Value |
   |---|---|
   | Name | `signal-api` |
   | Repository | `bbernhard/signal-cli-rest-api:0.101` |
   | Network | `signal-net` |
   | `MODE` | `json-rpc` |
   | Path | `/home/.local/share/signal-cli` → `/mnt/user/appdata/signal-cli-rest-api` |
   | Port | `8080` (temporary, for setup only) |

   Link the account and get the group ID as in steps 1–2 above, using `http://<unraid-ip>:<port>`. **Then remove the port.**
3. **Relay container:** copy [`unraid/my-signal-media-relay.xml`](unraid/my-signal-media-relay.xml) to `/boot/config/plugins/dockerMan/templates-user/`. Then go to *Docker → Add Container* and pick the template. The network and hardening options are preset; fill in the values.
4. **Updates:** the template uses a fixed version. To update, change the tag in *Repository* after reading the [Changelog](CHANGELOG.md).

**Radarr/Sonarr behind gluetun:**
- **Relay → Radarr/Sonarr:** use `http://<unraid-ip>:7878` and `:8989`.
- **Radarr/Sonarr → relay (webhooks):** use `http://<unraid-ip>:8090/radarr` and `/sonarr`. gluetun must allow your LAN: set `FIREWALL_OUTBOUND_SUBNETS=192.168.1.0/24`, adjusted to your network.

## Connect a source

**Sonarr / Radarr** (recommended): *Settings → Connect → + → Webhook*

| Field | Value |
|---|---|
| Triggers | On File Import (optionally On File Upgrade) |
| URL | `http://<relay-host>:8090/sonarr`, or `/radarr` for Radarr |
| Username / Password | `relay` / your `RELAY_TOKEN` |

**Jellyfin** (alternative): install the *Webhook* plugin and add a *Generic* (or *Generic Form*) destination.

| Field | Value |
|---|---|
| URL | `http://<relay-host>:8090/jellyfin` |
| Notification type / Item type | Item Added / Movies, Episodes |
| Template | [`jellyfin-template.json`](jellyfin-template.json) |
| Header | `X-Relay-Token: <RELAY_TOKEN>` |

For Jellyfin posters and descriptions, also set `JELLYFIN_URL` and `JELLYFIN_API_KEY`. Use one source per library.

## Requests from the chat

To turn this on, set `REQUESTS_ENABLED: "true"` plus `RADARR_URL`/`RADARR_API_KEY` and/or `SONARR_URL`/`SONARR_API_KEY`. The API key is under *Settings → General → Security*.

```
Ben:  !request Example Show
Bot:  📺 Example Show (2022) – which season?
      0. All seasons
      1. Season 1 (9 episodes) ✔️ available
      2. Season 2 (10 episodes)
      A. All seasons automatically – the release with the most points for each
Ben:  2                      (reply to the list, or: !request 2)
Bot:  📦 Releases for 📺 Example Show (2022) – Season 2:
      1. Example.Show.S02.1080p.WEB-DL-GRP
         WEBDL-1080p (1250 pts) · 20.0 GB · 50 seeds
      Reply with “!grab <no.>” (valid for 10 min)
      ℹ️ Nothing is downloaded until you pick a release.
Ben:  !grab 1
Bot:  ⬇️ Downloading: Example.Show.S02.1080p.WEB-DL-GRP
```

**Picking a release is mandatory.** Nothing is downloaded until someone picks one, so Radarr/Sonarr never fetch a title twice.
- The bot adds a new title **unmonitored**. After `!grab` it monitors exactly what was grabbed (the movie or the season), without starting another search.
- Members only see releases that match the quality profile. Admins also see rejected ones, with the reason.
- **Shows:** only whole seasons (season packs). With “0 = all seasons” the lists come one season after another. With “A” (`!request A`) the bot asks nothing more: for each season it grabs the release with the highest custom format score among those that match the quality profile (on a tie, the first one in Sonarr's order). A season without a matching pack is monitored, as below. Single episodes work with `!release <release name>`.
- **No matching release yet** (e.g. a movie that isn't out): the bot monitors the title, and Radarr/Sonarr download it as soon as a release shows up.
- **Nothing picked within 10 minutes:** a title the bot added for the list is removed again (files are never deleted), and the bot says so. The same happens for open lists when the container stops (update, restart).
- A title only counts towards the daily limit once something was grabbed or monitored.
- **Radarr/Sonarr down:** this happens most often when their metadata server (Servarr) has an outage. If the search or the add fails because Radarr/Sonarr can't be reached, doesn't answer in time or reports a server error, the bot says so and asks: `0` cancels the request, `1` lets the bot try again every 5 minutes (`REQUEST_RETRY_INTERVAL`, for up to `REQUEST_RETRY_WINDOW`, default 24 h).
  - **The add failed:** once it works, the title is added monitored with a search. Radarr/Sonarr then download the best release of the quality profile on their own, and the bot tells the requester.
  - **The search failed:** once it works, the bot searches again. A single clear match (a movie, or a show with `s2`) is requested right away as above. Otherwise the requester gets the result list or the season question, then the usual flow follows. Nothing found: the bot says so.
  - Errors that won't go away by waiting (wrong API key, validation errors) are reported without the choice. Waiting requests only live in memory: a restart cancels them, and the bot says so.
  - The daily limit still applies: it is checked again right before a waiting title is added, and each person can have at most `REQUEST_LIMIT_PER_DAY` requests waiting (admins: no limit).

| Command | What it does |
|---|---|
| `!request <title>` | Shows the matching releases of a movie, or asks which season for a show. Add a year or `s2` to be precise. |
| `!grab <no.>` | Download a release from the bot's list |
| `!more` / `!mehr` | Next page of a long release list; the numbers continue (`RELEASES_SHOWN` per page, default 8) |
| `!releases <title>` | Release list only, like *Interactive Search* (shows: `!releases <title> s2`) |
| `!release <release name>` | Download exactly this release, also a single episode. The title is detected from the name, German release names included. A season pack name (`Show.S01.GERMAN.DL.1080p.BluRay.x264-GRP`) that the indexers only have as single episodes loads those episodes instead (`Show.S01E01.GERMAN.DL.1080p.BluRay.x264-GRP`, …). If episodes that are already out are still missing, the bot asks: `0` don't download them, `1` one release list per episode, `2` per episode the release with the most points. |
| `!id` | Sends you your Signal ID privately, for the admin and allow lists |
| `!help` / `!hilfe` | Help |

The bot replies to each request with a quote. You can also reply to a bot list with just the number, and edited messages count too.

**Protection built in:**
- a daily limit per person (`REQUEST_LIMIT_PER_DAY`, default 5 titles) and a spam brake
- only group members can make requests, and DMs from strangers are ignored
- members only get releases your quality profile accepts; `REQUEST_ADMINS` may override that and have no limit
- the bot never deletes your files; it only removes titles it added itself for a list nobody picked from

## Configuration

All options are commented in [`docker-compose.yml`](docker-compose.yml) and in the Unraid template. The most important ones:

| Variable | Default | Purpose |
|---|---|---|
| `SIGNAL_NUMBER`, `SIGNAL_RECIPIENT`, `RELAY_TOKEN` | – | Required (see quick start) |
| `BOT_LANGUAGE` | `en` | `en` or `de` |
| `ANNOUNCE_TESTS` | `false` | Post the *Test* button of Sonarr/Radarr into the group |
| `ANNOUNCE_WAIT_FOR_QUEUE` | `true` | Announce a show/movie only when Sonarr/Radarr has nothing left for it in the download queue (needs `SONARR_URL`/`RADARR_URL` + API key; max. `ANNOUNCE_MAX_WAIT_SECONDS`, default 6 h) |
| `DISPLAY_MOVIE_PLOT` | `true` | Show the plot under new movies. Title and plot follow `BOT_LANGUAGE` when Radarr's *Settings → UI → Movie Info Language* is the same language (needs `RADARR_URL` + API key); otherwise they are English and the log says what to change |
| `REQUESTS_ENABLED` | `false` | Turn on chat requests |
| `REQUEST_LIMIT_PER_DAY` | `5` | Titles per person per 24 h (`0` = unlimited) |
| `REQUEST_ADMINS` | – | Numbers/UUIDs (from `!id`) with extra rights |
| `REQUEST_GROUP` | – | Optional second group (`group.…`) for `!request`. Announcements stay in `SIGNAL_RECIPIENT`; commands there are then ignored. The bot account must be a member of both groups. |
| `SELECTION_TTL_SECONDS` | `600` | How long a bot list stays valid; an unpicked release list then removes its title again |
| `REQUEST_RETRY_INTERVAL` | `300` | Seconds between attempts for a request that waits for Radarr/Sonarr (`!request 1` after an outage) |
| `REQUEST_RETRY_WINDOW` | `86400` | Give up on a waiting request after this many seconds (24 h) |

Changes take effect with `docker compose up -d`. A plain `restart` keeps the old values.

## Security

- **Keep `signal-cli-rest-api` on a private network that only the relay joins**, and don't publish its port after setup. It has **no authentication**: whoever can reach it can read and send all messages of the linked account.
- **Use a dedicated number for the bot** if you can. If you link your personal account, the bot sees your private messages, and its replies come from you.
- **Keep the relay in your LAN.** It speaks plain HTTP; put a TLS reverse proxy in front if it has to leave the LAN.
- **`signal-cli-rest-api:0.101` has known CVEs** that only its maintainer can fix. Update it when new releases appear.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Configuration error` at start | A required value is missing or wrong. The log says which one. |
| `/health` returns 503 | It lists the `problems`, e.g. Signal API unreachable. Messages are retried for 15 min. |
| `401` in Sonarr/Radarr | The password is not your `RELAY_TOKEN` |
| *Test* fails behind gluetun | Set `FIREWALL_OUTBOUND_SUBNETS` on gluetun to your LAN |
| `!request` gets no answer | The log must show `Signal receiver connected`, and signal-api needs `MODE=json-rpc` |
| "not set up correctly" | The quality profile or root folder was not found. The log lists the available ones. |
| "metadata server (Servarr) isn't answering" / `Http request timed out` in Radarr | An outage at Servarr (e.g. HTTP 521 in Radarr's update check), not in your setup. Answer `!request 1` and the bot requests the title once it works again. |

## Development

`python tests/smoketest.py` and `python tests/test_requests.py` run the relay against fake Signal and Radarr/Sonarr servers. You need no Docker and no accounts. CI runs both on every push.

## License

[GPL-3.0](LICENSE)
