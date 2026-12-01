# espresso-scale

Logs every espresso shot's weight and flow curve automatically, and matches it with the
La Marzocco machine's own record of the shot.

```
BOOKOO Themis Mini ──BLE──▶ M5Stack AtomS3 Lite ──HTTPS──▶ scale.<DOMAIN>/api/shots
                                                            │  (Cloudflare Tunnel, VPS)
La Marzocco cloud ◀── matches shots (lamarzocco-mcp) ───────┤
claude.ai ◀──────────── MCP + OAuth (mcp-owner-auth) ───────┤  scale.<DOMAIN>/mcp
phone browser ◀──────── web app (Cloudflare Access) ────────┘  scale.<DOMAIN>/app
```

- [`firmware/`](firmware): PlatformIO project for the AtomS3 Lite. Finds the scale, detects
  shots in the weight stream, queues them on flash and uploads them.
- [`server/`](server): MCP server (`list_shots`, `get_shot`, `annotate_shot`, `match_shots`)
  behind the same single-user OAuth as the other MCP servers, plus the upload endpoint for the
  bridge, which uses a static token because the device can't do OAuth. Also serves a web app
  for the phone at `/app`.
- [`deploy/compose.service.yaml`](deploy/compose.service.yaml): the service block for
  `mcp-hosting`.

## How a shot is detected

The firmware reads the scale's weight notifications (the protocol is published by BOOKOO:
[BooKooCode/OpenSource](https://github.com/BooKooCode/OpenSource)) and computes its own flow over
the last second.

- **Start:** flow ≥ 0.3 g/s and the weight is ≥ 0.8 g above the baseline. The baseline is the
  weight before the start, so forgetting to tare doesn't matter.
- **End:** flow < 0.15 g/s for 4 s, or the cup is lifted (any jump > 3 g between two readings).
- **Ignored:** placing or removing a cup, taring, and pours under 5 g or shorter than 5 s
  (e.g. a flush).

The upload holds the raw samples (`t_ms`, `weight_g`, the scale's own `flow_gps`) including 3 s
of pre-roll. The server recomputes all metrics from them:

- yield
- first drops
- flow duration
- mean flow, main flow (10–90 % of the yield) and peak flow
- curves

So the definitions can change later without reflashing the device.

## Matching with the machine

La Marzocco keeps the machine's last 15 shots, with end time and pump time. The server matches
a scale shot when the scale's flow end is within −10…+20 s of the machine's end. It tries
30 s after the upload, then again every 10 minutes for 24 h. A match adds
`pump_to_first_drops_s`, the time from pump start to the first 0.5 g in the cup.

## Firmware

```bash
cd firmware
cp include/config.example.h include/config.h   # Wi-Fi, API_URL, API_INGEST_TOKEN, OTA_PASSWORD
pio run -e atoms3 -t upload && pio device monitor
test/host/run.sh                               # parser + detector tests on the Mac
```

### Updates over Wi-Fi

Once the bridge runs firmware with `OTA_PASSWORD` in `config.h` (flashed over USB once), later
versions go over the local network, so it can stay in the cabinet:

```bash
cd firmware
pio run -e atoms3-ota -t upload                # finds espresso-scale.local over mDNS
pio run -e atoms3-ota -t upload --upload-port 192.168.1.50   # if mDNS doesn't resolve
```

`scripts/ota_auth.py` takes the password from `config.h`, so it never goes into
`platformio.ini`. The bridge only listens on the LAN (ArduinoOTA on UDP 3232), refuses an update
without the password, and won't start one while a shot is being recorded. The LED is yellow
during the transfer, then the bridge reboots into the new firmware. A failed transfer keeps the
running firmware. Firmware that boots but can't reach Wi-Fi can only be fixed over USB again.

Each upload also carries the bridge's health: the scale's battery and BLE signal, and the
bridge's Wi-Fi signal, channel, uptime and free heap. The server keeps it with the shot and logs
it (`docker compose logs scale`); the web app doesn't show it.

LED colours:

| Colour | Meaning |
|---|---|
| Blue | Looking for the scale |
| Green | Scale connected |
| Purple | Recording a shot |
| White flash | Shot uploaded |
| Red blink | No Wi-Fi |
| Yellow | Firmware update over Wi-Fi |

The serial log prints the scale's RSSI, which tells you whether the device can stay in the
network cabinet.

`src/root_certs.h` pins the root CAs Cloudflare uses: Google Trust Services, Let's Encrypt and
SSL.com. Regenerate it with `scripts/gen_certs.sh`.

**Hardware notes** (checked with the real scale and an AtomS3 Lite, model C124; the older Atom
Lite, C008, has an ESP32-PICO and won't work):

- The scale advertises as `BOOKOO_SC <serial>` and is found by name.
- It sends about 10 weight notifications per second, and they all pass the XOR checksum, so
  `VERIFY_CHECKSUM` stays on.
- It accepts only one BLE connection at a time and stops advertising while the BOOKOO app is
  connected. Close the app (or turn off Bluetooth on the phone) for the bridge to find it.
- The ESP32-S3 only does 2.4 GHz Wi-Fi. The firmware sets the country code to DK so channels
  12–13 work, and logs why Wi-Fi drops: reason 201 means the network wasn't found (check the
  SSID), 15 means a wrong password.
- If the Mac doesn't see a serial port (`/dev/cu.usbmodem*`), the USB-C cable is probably
  charge-only. Hold the button while plugging in for download mode if flashing still fails.

## Server

```bash
cd server
uv sync
uv run pytest && uv run ruff check . && uv run mypy
```

Environment:

| Variable | Meaning |
|---|---|
| `ESPRESSO_SCALE_PUBLIC_URL` | e.g. `https://scale.example.com` |
| `ESPRESSO_SCALE_INGEST_TOKEN_FILE` | The bridge's upload token, 24+ characters |
| `LAMARZOCCO_CREDENTIALS_FILE` | Same JSON secret as the `lamarzocco` service |
| `ESPRESSO_SCALE_STATE_DIR` | Holds `shots.db`, `auth.db` and `audit.log` |
| `ESPRESSO_SCALE_TZ` | Default `Europe/Copenhagen` |
| `ESPRESSO_SCALE_CLIENT_IP_HEADER` | Client IP header, e.g. `CF-Connecting-IP` |
| `ESPRESSO_SCALE_ACCESS_TEAM_DOMAIN` | Cloudflare Access team domain, e.g. `myteam.cloudflareaccess.com` |
| `ESPRESSO_SCALE_ACCESS_AUD` | The Access application's audience (AUD) tag |

The login is managed with `espresso-scale-server auth init | status | revoke-all | unlock |
rotate-client`, the same as the other servers.

### Web app

`/app` is a page for the phone: recent shots with their curves, one shot in detail with its
metrics and the matched machine shot, roaster/coffee/grind/dose/notes, and up to four curves on
top of each other. Empty fields show the last value in grey (the grind is the last one for that
coffee); tapping a field fills it in, and only filled-in fields are saved. A matched shot shows the
machine's timeline (pump start, first drops, pump stop, flow end, and what dripped in after the
pump stopped). One shot per coffee can be starred as its best; other shots of that coffee draw its
weight curve dashed behind theirs. The list can also be viewed per coffee ("Kaffer"). Times in the list are the machine's pump time once a shot is matched. The list fetches
new shots every 30 s and when the app comes back to the foreground. A shot can be deleted until
it is matched with a machine shot. It can be added to the home screen.

It sits behind Cloudflare Access, and the server checks the Access JWT on every request too, so
a gap in the Access setup doesn't expose the shots. Without both `ACCESS_` variables the web app
is off. Writes also need a same-origin `Origin` header.

To try it locally without Access (only binds to 127.0.0.1):

```bash
ESPRESSO_SCALE_PUBLIC_URL=http://127.0.0.1:8000 ESPRESSO_SCALE_INGEST_TOKEN=$(openssl rand -hex 16) \
ESPRESSO_SCALE_AUTH_MODE=static_bearer ESPRESSO_SCALE_STATIC_BEARER_FILE=./bearer \
  uv run espresso-scale-server serve --web-dev
```

(`./bearer` holds any 32+ character string.) Then open `http://127.0.0.1:8000/app/`.

## Deploying

Runs as the `scale` service in `mcp-hosting` (see its README for everyday operations).

1. Clone this repo to `/srv/mcp/src/espresso-scale` on the VPS.
2. Create the ingest token with `openssl rand -hex 32` and write it to
   `secrets/scale_ingest_token` (owner 10001, mode 0400) and to `API_INGEST_TOKEN` in
   `firmware/include/config.h`.
3. Merge [`deploy/compose.service.yaml`](deploy/compose.service.yaml) into `mcp-hosting`, and
   add the tunnel route `scale.<DOMAIN>` → HTTP `scale:8000`.
4. `docker compose build scale`, then `docker compose run --rm scale auth init` (interactive:
   `ssh -t`), then `docker compose up -d scale`.
5. Add the connector `https://scale.<DOMAIN>/mcp` in claude.ai.
6. Check that Cloudflare lets the bridge through: `POST /api/shots` without a token must get
   401 from the server, not a 403 challenge (Bot Fight Mode or WAF), since the ESP32 can't solve
   one.
7. For the web app: in Cloudflare Zero Trust, add a self-hosted Access application for
   `scale.<DOMAIN>` with path `app`, and a policy that allows only your email. Put the team
   domain and the application's AUD tag in `.env` as `ACCESS_TEAM_DOMAIN` and `ACCESS_AUD`, then
   `docker compose up -d scale`. Don't let the Access application cover `/api/shots`, `/mcp` or
   the OAuth paths.

Update with `git -C src/espresso-scale pull && docker compose up -d --build scale`.

If the bridge was flashed before the tunnel route existed, the local router may cache the
hostname as non-existent for up to 30 minutes (Cloudflare's negative TTL). Shots wait in the
queue on flash and upload once it resolves.
