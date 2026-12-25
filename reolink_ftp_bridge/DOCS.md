# Reolink FTP Bridge

Turns Reolink battery-camera FTP uploads into Home Assistant webhook
events, for cameras (e.g. Argus 3 Pro direct-connected, no Home Hub)
whose motion/person/pet events never reach Home Assistant.

## Setup

1. Set `ftp_username` and a unique `ftp_password` (min 8 characters; the
   add-on refuses to start without one).
2. Set `advertised_host` to your Home Assistant host's LAN IP
   (e.g. `192.168.1.10`) so passive-mode FTP replies point somewhere the
   camera can reach.
3. Set `webhook_url` to your HA webhook, e.g.
   `http://192.168.1.10:8123/api/webhook/<your-id>` — create the ID by
   adding a webhook-trigger automation first.
4. Start the add-on; the log should say `FTP server listening ...`.
5. In the Reolink app, enable FTP upload on motion and point it at this
   host: server = HA LAN IP, port `2121`, the username/password above,
   anonymous off. Exact menu path varies by app version — to verify.

Walk in front of the camera and check the add-on log and your automation
traces. Full documentation, payload format, example automations and the
honesty box about what is/isn't proven on real hardware are in the
repository README.

FTP is plaintext: LAN only, never port-forward, unique password.
