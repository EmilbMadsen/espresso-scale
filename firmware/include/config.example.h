// Copy to include/config.h and fill in. config.h is git-ignored.
#pragma once

#define WIFI_SSID "my-wifi"
#define WIFI_PASSWORD "secret"

// The upload endpoint on the VPS (through the Cloudflare Tunnel).
#define API_URL "https://scale.example.com/api/shots"  // scale.<DOMAIN>
// Same value as the server's ingest token (secrets/scale_ingest_token).
#define API_INGEST_TOKEN "change-me"

// POSIX TZ string for local time in logs. Uploads always use UTC epoch milliseconds.
#define TZ_INFO "CET-1CEST,M3.5.0,M10.5.0/3"

// Firmware updates over the local network (ArduinoOTA). Leave OTA_PASSWORD out to turn them off.
// Make one with `openssl rand -hex 16`. scripts/ota_auth.py reads it from here for uploads.
#define OTA_PASSWORD "change-me-too"
// Optional: the name on the LAN (<name>.local). Default "espresso-scale".
// #define OTA_HOSTNAME "espresso-scale"
