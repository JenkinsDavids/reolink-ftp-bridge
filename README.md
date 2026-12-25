# Reolink FTP Bridge

A Home Assistant add-on that turns **Reolink battery-camera FTP uploads into
Home Assistant webhook events**.

## Why

Some Reolink battery cameras — the Argus 3 Pro connected directly to Home
Assistant, without a Reolink Home Hub or NVR — never push motion / person /
pet events to Home Assistant. The integration connects, entities appear,
settings work, but the event connection falls back to "Fast polling" and no
event ever arrives. HA's own docs only list the Battery Video Doorbell
(2nd Gen) as tested working directly connected; the Argus 3 Pro is tested
through a Home Hub/NVR.

The camera itself detects fine: it records to its SD card and pushes to the
Reolink app. It can also **upload a snapshot/clip over FTP when it detects
something**. This add-on treats that upload as the event:

```
Camera detects motion/person/pet
  -> camera logs in over FTP and uploads a file
  -> this add-on accepts it (discards it by default)
  -> POSTs a JSON webhook to Home Assistant
  -> your automation reacts (garden lights, notifications, ...)
```

Prior art: [robertklep/reolink-ftp-webhook](https://github.com/robertklep/reolink-ftp-webhook)
fires a webhook on FTP login. This is the same idea packaged as a proper
HA add-on, with upload-based triggers, burst coalescing, and filename
detection hints.

## Status / honesty box

- The FTP server and webhook logic are tested locally with a simulated
  camera (`tests/test_bridge.py`, 24 checks).
- **Not yet proven on real hardware**: whether an Argus 3 Pro on battery
  uploads over FTP promptly on motion, what its filenames look like, and
  the exact FTP menu path in the current Reolink app all need a real
  garden-walk test. Treat v0.1.0 as "ready to test", not "known working".
- FTP is **plaintext**. LAN only. Never port-forward the FTP ports, and
  use a password you use nowhere else.

## Install (once this repo is on GitHub)

1. In Home Assistant: **Settings → Add-ons → Add-on store → ⋮ →
   Repositories**, add this repository's URL.
2. Install **Reolink FTP Bridge**.
3. On the add-on **Configuration** tab set:
   - `ftp_username` — e.g. `garden-cam`
   - `ftp_password` — a long password used nowhere else (min 8 chars;
     the add-on refuses to start with a weak/missing one)
   - `advertised_host` — your HA host's LAN IP, e.g. `192.168.1.10`.
     **This matters**: inside the add-on container the socket address is a
     container IP the camera cannot reach, so passive-mode replies must
     advertise the host IP.
   - `webhook_url` — e.g. `http://192.168.1.10:8123/api/webhook/<your-id>`
     (or set `webhook_id` and leave the URL empty). Create the webhook ID
     by adding a webhook-trigger automation in HA first, see below.
4. Start the add-on and check the log: `FTP server listening ...`.

Local install without GitHub is also possible: copy the
`reolink_ftp_bridge/` folder to `/addons/` on the HA host (via the Samba or
SSH add-on), then **Settings → Add-ons → ⋮ → Check for updates**.

## Camera setup (Reolink app)

Exact menu wording varies by app/firmware version — **to verify on the
real camera**. Roughly: camera **Settings → Advanced / Network → FTP**,
enable FTP upload on motion, then enter:

| Field | Value |
|---|---|
| Server / Host | your HA host LAN IP, e.g. `192.168.1.10` |
| Port | `2121` |
| Username | the `ftp_username` you set in the add-on |
| Password | the `ftp_password` you set in the add-on |
| Directory / Path | `/` (anything works; the server is flat) |
| Anonymous | **off** |

Also enable the upload trigger for the detection types you care about
(motion / person / pet / vehicle) and choose snapshot (`.jpg`) and/or
video upload. Snapshot-only is faster and kinder to the battery; the file
content is discarded by default anyway — the upload *is* the signal.

Then walk in front of the camera and watch the add-on log plus
**Settings → Automations → your webhook automation → Traces**.

## Options

| Option | Default | Meaning |
|---|---|---|
| `ftp_username` | `reolink` | FTP login the camera uses |
| `ftp_password` | *(empty)* | Required, min 8 chars; add-on won't start without it |
| `ftp_port` | `2121` | Control port (must match `ports:` in config.yaml) |
| `passive_port_min/max` | `40000`/`40010` | Passive data port range (must match `ports:`) |
| `advertised_host` | *(empty)* | LAN IP advertised in PASV replies — set to HA host IP |
| `webhook_url` | *(empty)* | Full HA webhook URL; wins over `webhook_id` |
| `webhook_id` | *(empty)* | Webhook ID; URL built from `ha_base_url` |
| `ha_base_url` | `http://172.30.32.1:8123` | HA address used with `webhook_id` |
| `trigger_on` | `upload_start` | `login` (fastest, least info), `upload_start`, or `upload_complete` |
| `debounce_seconds` | `3` | Coalesce bursts into one webhook with a `count`; 0 = every event |
| `save_uploads` | `false` | Keep uploaded files instead of discarding |
| `save_dir` | `/media/reolink-ftp-bridge` | Where saved uploads go |
| `max_saved_files` | `200` | Rotation cap for saved uploads |
| `max_upload_mb` | `50` | Per-upload size cap |
| `log_level` | `info` | `debug` / `info` / `warning` / `error` |

## Webhook payload

```json
{
  "event": "upload_start",
  "count": 2,
  "username": "garden-cam",
  "remote_ip": "192.168.1.123",
  "timestamp": "2026-12-25T11:49:00+00:00",
  "filenames": ["Garden_person_20261225114900.jpg", "Garden_person_20261225114901.mp4"],
  "hints": ["person"],
  "events": [ { "...": "one object per coalesced event" } ]
}
```

`hints` is a best-effort parse of the filename/path for
`person` / `pet` / `vehicle` / `motion`. Reolink filename formats vary and
may encode nothing at all — the raw filenames are always included, and
automations should work without hints (treat any upload as "something is
in the garden") unless your camera's filenames prove reliable.

In HA automation templates the payload is available as `trigger.json`,
e.g. `{{ trigger.json.hints }}`, `{{ trigger.json.filenames[0] }}`.

## Example automations

Examples only — adapt entity IDs, and test before relying on them.
Full YAML in [`examples/automations.yaml`](examples/automations.yaml):
garden lights after dark, and a fox-watch notification (pet hint, or any
upload after dark if hints prove unreliable).

## Security

- Anonymous login refused; constant-time password comparison; passwords
  never logged and never in the webhook payload.
- Failed-login lockout: 5 failures from one address in 60 s → locked out
  for the rest of that minute.
- Filenames sanitised (no directory traversal); uploads discarded unless
  `save_uploads` is on, then saved under a timestamped safe name with a
  rotation cap. Upload size and idle-session time capped.
- Active-mode `PORT` only connects back to the control-connection peer
  (no FTP bounce).
- Still plaintext FTP: LAN only, unique password, no port forwarding.
  Anyone on your LAN could sniff the password — if that worries you, the
  Home Hub route is the supported alternative.

## Development / tests

Pure Python 3 standard library, no dependencies. Run the simulated-camera
tests anywhere:

```bash
python3 tests/test_bridge.py
```

Covers: wrong password rejected with no webhook, anonymous refused,
one upload = one webhook with correct payload, burst coalescing with
count, traversal filenames, CWD/MKD-then-upload, login trigger.

## Rollback / uninstall

Uninstall the add-on (Settings → Add-ons → Reolink FTP Bridge →
Uninstall), turn FTP upload off in the Reolink app, and delete/disable the
webhook automations. Nothing else in HA is touched; the direct Reolink
integration keeps working as before.

## Licence

MIT — see [LICENSE](LICENSE).
