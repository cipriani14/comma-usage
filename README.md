# Comma Usage

Self-hosted dashboard for comma / openpilot drive metrics. It syncs routes from
the Comma Connect API daily into a local SQLite database.

![Dashboard overview: totals, engagement by trip type, and a comparison of driving models](docs/screenshots/overview.webp)

<details>
<summary>More screenshots</summary>

![Weekly heatmap, engagement per trip, and miles over time](docs/screenshots/charts.webp)

![Drives table with the driving model used on each drive](docs/screenshots/drives.webp)

</details>

_Screenshots use made-up data._

## Running on Unraid (Docker Compose)

1. Copy `.env.example` to `.env` and set at least `APP_PASSWORD`.
2. `docker compose up -d --build`
3. Open `http://<server>:8492`. Your browser will ask for `APP_USERNAME` / `APP_PASSWORD`.

The container starts as root only long enough to give `./data` to
`PUID:PGID` (Unraid defaults 99:100), then runs the app as that user.

## How syncing works

comma keeps your drives (metadata and engagement data), but its API only
**lists** roughly the last 3 days. Older drives can only be fetched by their
exact name, and names contain a random part, so they can't be guessed. So:

- The app syncs every 6 hours (`SYNC_INTERVAL_HOURS`), starting at the
  "first sync time" in Settings, and catches up at startup. As long as a sync
  succeeds at least every ~3 days, no drive is missed.
- Each sync also asks your device which drives it still holds and fetches any
  the app is missing by name. This only works while the device is online
  (usually with the car on). To repair a gap: switch the car on, wait a
  minute, then click **Sync now**.
- Drives stored by older versions of this app have their estimated
  engagement replaced with real measurements, by name.
- Engagement is measured, not estimated: each drive's per-minute
  `events.json` (openpilot on/off/overriding) and `coords.json` (GPS distance)
  are downloaded, using the same rules as comma's own timeline. Drives with no
  data show "n/a" and are left out of engagement statistics.
- A disengagement is openpilot turning off, except when it stays off for the
  last 2 minutes of a drive: that's you taking over to park. (comma connect
  counts that one too, so its totals are higher.) When these rules change,
  stored drives are re-measured automatically.
- The clean streak is the longest distance driven engaged in one go, without
  a disengagement.
- Each drive's driving model is read from its log (`qlog`), which records the
  model picked on the device (sunnypilot and forks such as BluePilot). When none
  was picked, the default model's name is looked up in the software's public
  GitHub repository, from the exact commit the drive ran. Drives whose log comma
  doesn't have show "—".
- With JetLink on (BluePilot), the log also says which model drove each moment.
  A drive counts as the big model's when it drove at least 80% of the engaged
  time, as the on-device model's when that did, and as "Mixed" otherwise. The
  miles and disengagements of such a drive are divided over the two models: a
  disengagement belongs to the model that was driving just before it. The log
  can't say why you disengaged, but it does show when JetLink was waiting to
  take over, which it only does at a stop or a disengagement. The
  big model is named from JetLink's public model index. Big models on a
  chestnut are not detected: those drives show the on-device model.
- "All time" shows comma's lifetime drive and mile totals, which include
  drives the device deleted before this app stored them. Engagement figures
  only cover stored drives.
- Settings shows how many drives comma counts that aren't stored here.

### Comma tokens expire every 90 days

Because comma only lists ~3 days of drives, an expired token for longer than
that means drives the app has to recover from the device later. The dashboard
shows a banner 14 days before your token expires and when syncs fail. To be
told without opening the dashboard, set `NOTIFY_URL` (ntfy topic, Discord or
Slack webhook, or any JSON webhook) in `.env`: you get an alert 14 days before
the token expires and when no sync has succeeded for 36 hours, at most once a
day.

## Security notes

- **Set `APP_PASSWORD`.** Without it, anyone who can reach port 8492 can read
  your driving history and change the stored Comma token. The app logs a
  warning at startup when it is unset.
- Login uses HTTP Basic auth, which is only as private as the connection. On
  your LAN that is usually fine; to reach it from outside, put it behind a
  reverse proxy with HTTPS (and set `BEHIND_PROXY=1`) or a VPN such as
  Tailscale/WireGuard. Do not port-forward 8492 directly.
- Your Comma JWT is stored in `data/comma_usage.db`. Treat that file (and
  backups of it) as a secret.

## Development

```bash
pip install -r requirements-dev.txt
RELOAD=1 python run.py
pytest
```
