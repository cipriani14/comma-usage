# Comma Usage

Self-hosted dashboard for comma / openpilot drive metrics. It syncs routes from
the Comma Connect API daily into a local SQLite database.

![The top of the dashboard: how much of your driving comma did, and your latest drive drawn as a line with a comma at every takeover](docs/screenshots/top.webp)

<details>
<summary>More screenshots</summary>

![Miles per day by who drove, trip lengths, when you drive, and driving models compared](docs/screenshots/report.webp)

![Lifetime comma miles along famous roads, personal bests, and every drive](docs/screenshots/road.webp)

![On a phone, at day and at night](docs/screenshots/phone.webp)

</details>

_Screenshots use made-up data._

## Reading it

- Every drive is drawn as its own shape. The thick line is comma driving (blue
  with JetLink), the dotted line is you, and each pink **comma is a takeover**:
  the moment openpilot was turned off mid-drive. A hollow comma is a takeover
  that let a waiting JetLink in. Play replays the drive.
- **Miles between takeovers** is the main number: the distance comma drove
  divided by the number of takeovers.
- The dashboard follows your device's light or dark mode, and can be added to
  a phone's home screen.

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
  data say "not measured" and are left out of engagement statistics.
- A takeover (disengagement) is openpilot turning off, except when it stays off for the
  last 2 minutes of a drive: that's you taking over to park. (comma connect
  counts that one too, so its totals are higher.) When these rules change,
  stored drives are re-measured automatically.
- The drawn shapes come from GPS, but only the outline is stored: no
  coordinates, place, or scale. Someone who knows your roads could still
  recognize one. Drives stored before version 2 get their shape when they're
  re-measured, up to 150 per sync; until then they show as a straight bar.
- "7 days" and "30 days" are whole days in your timezone, today included.
- The longest stretch is the longest distance driven engaged in one go, without
  a disengagement.
- Each drive's driving model is read from its log (`qlog`), which records the
  model picked on the device (sunnypilot and forks such as BluePilot). When none
  was picked, the default model's name is looked up in the software's public
  GitHub repository, from the exact commit the drive ran. Drives whose log comma
  doesn't have show no model.
- With JetLink on (BluePilot), the log also says which model drove each moment.
  A drive counts as the big model's when it drove at least 80% of the engaged
  time, as the on-device model's when that did, and as both otherwise. The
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

To try it with made-up drives (stored in the database, so use a separate one):

```bash
export DATABASE_URL=sqlite:///./demo.db
python -m backend.app.demo
python run.py
```
