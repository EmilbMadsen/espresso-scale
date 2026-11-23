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
cp include/config.example.h include/config.h   # Wi-Fi, API_URL, API_INGEST_TOKEN
pio run -e atoms3 -t upload && pio device monitor
test/host/run.sh                               # parser + detector tests on the Mac
```

LED colours:

| Colour | Meaning |
|---|---|
| Blue | Looking for the scale |
| Green | Scale connected |
| Purple | Recording a shot |
| White flash | Shot uploaded |
| Red blink | No Wi-Fi |

The serial log prints the scale's RSSI, which tells you whether the device can stay in the
network cabinet.

`src/root_certs.h` pins the root CAs Cloudflare uses: Google Trust Services, Let's Encrypt and
SSL.com. Regenerate it with `scripts/gen_certs.sh`.

**Check when the scale arrives**

- Does the scale advertise service `0x0FFE` or a name starting with `BOOKOO`?
- Do the weight packets pass the XOR checksum? If every packet fails, build with
  `-DVERIFY_CHECKSUM=0`.
- What is the notification rate? It affects how detailed the curve is.
- Is the BOOKOO app locked out while the bridge is connected? Most likely the scale accepts only
  one BLE connection at a time.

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
metrics and the matched machine shot, dose/bean/notes, and up to four curves on top of each
other. It can be added to the home screen.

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

## Deploying (later, when the hardware is here)

1. Clone this repo to `/srv/mcp/src/espresso-scale` on the VPS.
2. Create the ingest token:
   `openssl rand -hex 32 > secrets/scale_ingest_token`, then
   `chown 10001 secrets/scale_ingest_token` and `chmod 0400 secrets/scale_ingest_token`.
   Put the same value in `firmware/include/config.h`.
3. Merge [`deploy/compose.service.yaml`](deploy/compose.service.yaml) into `mcp-hosting`, and
   add the tunnel route `scale.<DOMAIN>` → `scale:8000`.
4. Run `docker compose run --rm scale auth init`, then `docker compose up -d scale`.
5. Add the connector `https://scale.<DOMAIN>/mcp` in claude.ai.
6. Make sure Cloudflare's Bot Fight Mode or WAF rules don't challenge `POST /api/shots`, since
   the ESP32 can't solve a challenge.
7. For the web app: in Cloudflare Zero Trust, add a self-hosted Access application for
   `scale.<DOMAIN>` with path `app`, and a policy that allows only your email. Put the team
   domain and the application's AUD tag in `.env` as `ACCESS_TEAM_DOMAIN` and `ACCESS_AUD`, then
   `docker compose up -d scale`. Don't let the Access application cover `/api/shots`, `/mcp` or
   the OAuth paths.
