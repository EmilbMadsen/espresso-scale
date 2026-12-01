// AtomS3 Lite bridge: BOOKOO Themis scale (BLE) -> shot detection -> HTTPS POST to the VPS.
//
// LED: blue = looking for the scale, green = scale connected, purple = recording a shot,
//      white flash = shot uploaded, red blink = no Wi-Fi.
//      yellow = firmware update over Wi-Fi in progress.
// Shots wait in LittleFS (/q) until the upload succeeds, so a Wi-Fi or server outage loses
// nothing. Serial log at 115200 baud.
// With OTA_PASSWORD in config.h the bridge takes firmware updates over the local network
// (ArduinoOTA, `pio run -e atoms3-ota -t upload`), never while a shot is being recorded.

#include <Arduino.h>
#include <ArduinoOTA.h>
#include <HTTPClient.h>
#include <LittleFS.h>
#include <NimBLEDevice.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <esp_wifi.h>
#include <sys/time.h>
#include <time.h>

#include <vector>

#include "bookoo.h"
#include "config.h"
#include "root_certs.h"
#include "shot_detector.h"

#ifndef VERIFY_CHECKSUM
#define VERIFY_CHECKSUM 1
#endif

#ifndef OTA_HOSTNAME
#define OTA_HOSTNAME "espresso-scale"
#endif

static const char* kFwVersion = "0.2.0";
static const int kLedPin = 35;  // AtomS3 Lite RGB LED (WS2812)
static const char* kQueueDir = "/q";
static const size_t kMaxQueuedFiles = 50;

static String deviceId;

// ---------------------------------------------------------------- LED

static uint32_t flashUntil = 0;

static void led(uint8_t r, uint8_t g, uint8_t b) { neopixelWrite(kLedPin, r, g, b); }

// ---------------------------------------------------------------- BLE

struct Packet {
  uint8_t len;
  uint8_t data[bookoo::kWeightPacketLen];
  uint32_t t_ms;
};

static QueueHandle_t packetQueue;
static NimBLEClient* bleClient = nullptr;
static NimBLEAddress scaleAddress;
static volatile bool scaleFound = false;
static volatile bool scaleConnected = false;
static uint32_t nextConnectAttempt = 0;

static uint32_t okPackets = 0, badChecksumPackets = 0, otherPackets = 0;
static bookoo::Reading lastReading{};

class ScanCallbacks : public NimBLEScanCallbacks {
  void onResult(const NimBLEAdvertisedDevice* dev) override {
    const bool byService = dev->isAdvertisingService(NimBLEUUID(bookoo::kServiceUuid));
    const bool byName = dev->getName().rfind("BOOKOO", 0) == 0;
    if ((byService || byName) && !scaleFound) {
      scaleAddress = dev->getAddress();
      scaleFound = true;
      Serial.printf("[ble] found %s (%s) rssi %d\n", dev->getName().c_str(),
                    scaleAddress.toString().c_str(), dev->getRSSI());
      NimBLEDevice::getScan()->stop();
    }
  }
} scanCallbacks;

class ClientCallbacks : public NimBLEClientCallbacks {
  void onDisconnect(NimBLEClient* client, int reason) override {
    scaleConnected = false;
    scaleFound = false;
    Serial.printf("[ble] disconnected (reason %d)\n", reason);
  }
} clientCallbacks;

static void onWeightNotify(NimBLERemoteCharacteristic*, uint8_t* data, size_t len, bool) {
  Packet p;
  p.len = len > sizeof(p.data) ? sizeof(p.data) : len;
  memcpy(p.data, data, p.len);
  if (len > sizeof(p.data)) p.len = 0;  // oversized: mark invalid
  p.t_ms = millis();
  xQueueSend(packetQueue, &p, 0);  // drop if the main loop is far behind
}

static bool connectScale() {
  if (bleClient == nullptr) {
    bleClient = NimBLEDevice::createClient();
    bleClient->setClientCallbacks(&clientCallbacks, false);
    bleClient->setConnectTimeout(5000);
  }
  // 20-byte packets fit the default MTU; skip the MTU exchange, which some scales dislike.
  if (!bleClient->connect(scaleAddress, true, false, false)) {
    Serial.println("[ble] connect failed");
    return false;
  }
  NimBLERemoteService* svc = bleClient->getService(NimBLEUUID(bookoo::kServiceUuid));
  NimBLERemoteCharacteristic* chr =
      svc ? svc->getCharacteristic(NimBLEUUID(bookoo::kWeightCharUuid)) : nullptr;
  if (chr == nullptr || !chr->canNotify() || !chr->subscribe(true, onWeightNotify)) {
    Serial.println("[ble] weight characteristic missing or subscribe failed");
    bleClient->disconnect();
    return false;
  }
  scaleConnected = true;
  Serial.println("[ble] subscribed to weight notifications");
  return true;
}

static void serviceBle() {
  if (scaleConnected) return;
  NimBLEScan* scan = NimBLEDevice::getScan();
  if (scaleFound) {
    if (millis() < nextConnectAttempt) return;
    if (!connectScale()) {
      scaleFound = false;  // scan again
      nextConnectAttempt = millis() + 3000;
    }
    return;
  }
  if (!scan->isScanning()) scan->start(5000, false, true);
}

// ---------------------------------------------------------------- time

static bool clockSynced() { return time(nullptr) > 1700000000; }

static int64_t epochMs() {
  struct timeval tv;
  gettimeofday(&tv, nullptr);
  return int64_t(tv.tv_sec) * 1000 + tv.tv_usec / 1000;
}

// ---------------------------------------------------------------- shots -> queue

static ShotDetector detector;
static std::vector<Shot> unsyncedShots;  // finished before the clock was set

static String shotJson(const Shot& shot, int64_t startedAtMs) {
  const uint32_t t0 = shot.samples.front().t_ms;
  String s;
  s.reserve(shot.samples.size() * 26 + 512);
  char buf[96];
  s += "{\"device\":\"" + deviceId + "\",\"fw\":\"" + kFwVersion + "\",";
  snprintf(buf, sizeof(buf), "\"started_at_ms\":%lld,", (long long)startedAtMs);
  s += buf;
  s += "\"detector\":{";
  s += "\"flow_start_ms\":" + String(shot.flow_start_ms);
  s += ",\"flow_end_ms\":" + String(shot.flow_end_ms);
  s += ",\"baseline_g\":" + String(shot.baseline_g, 2);
  s += ",\"yield_g\":" + String(shot.yield_g, 2);
  s += ",\"ended_by_step\":" + String(shot.ended_by_step ? "true" : "false");
  s += "},\"scale\":{\"battery_pct\":" + String(lastReading.battery_pct);
  s += ",\"rssi\":" + String(scaleConnected && bleClient ? bleClient->getRssi() : 0);
  // How the bridge itself was doing when the shot ended: logged by the server, not shown.
  s += "},\"bridge\":{\"wifi_rssi\":" +
       String(WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0);
  s += ",\"wifi_channel\":" + String(WiFi.status() == WL_CONNECTED ? WiFi.channel() : 0);
  s += ",\"uptime_s\":" + String(millis() / 1000);
  s += ",\"free_heap\":" + String(ESP.getFreeHeap());
  s += "},\"samples\":{\"t_ms\":[";
  for (size_t i = 0; i < shot.samples.size(); ++i) {
    if (i) s += ',';
    s += String(shot.samples[i].t_ms - t0);
  }
  s += "],\"weight_g\":[";
  for (size_t i = 0; i < shot.samples.size(); ++i) {
    if (i) s += ',';
    s += String(shot.samples[i].weight_g, 2);
  }
  s += "],\"flow_gps\":[";
  for (size_t i = 0; i < shot.samples.size(); ++i) {
    if (i) s += ',';
    s += String(shot.samples[i].scale_flow_gps, 2);
  }
  s += "]}}";
  return s;
}

static std::vector<String> queuedFiles() {
  std::vector<String> names;
  File dir = LittleFS.open(kQueueDir);
  for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
    names.push_back(String(kQueueDir) + "/" + f.name());
  }
  std::sort(names.begin(), names.end());  // names are epoch ms, all 13 digits: oldest first
  return names;
}

static void saveShot(const Shot& shot) {
  const int64_t startedAt = epochMs() - int64_t(millis() - shot.samples.front().t_ms);
  const String json = shotJson(shot, startedAt);
  char path[48];
  snprintf(path, sizeof(path), "%s/%lld.json", kQueueDir, (long long)startedAt);

  std::vector<String> files = queuedFiles();
  for (size_t i = 0; files.size() - i >= kMaxQueuedFiles; ++i) {
    Serial.printf("[queue] full, dropping %s\n", files[i].c_str());
    LittleFS.remove(files[i]);
  }
  File f = LittleFS.open(path, FILE_WRITE);
  if (!f) {
    Serial.println("[queue] could not write shot");
    return;
  }
  f.print(json);
  f.close();
  Serial.printf("[queue] saved %s (%u bytes, %u samples)\n", path, json.length(),
                (unsigned)shot.samples.size());
}

static void handleEvent(ShotDetector::Event ev) {
  switch (ev) {
    case ShotDetector::Event::Started:
      Serial.printf("[shot] started, baseline %.2f g\n", detector.shot().baseline_g);
      break;
    case ShotDetector::Event::Finished: {
      const Shot& sh = detector.shot();
      Serial.printf("[shot] finished: %.1f g in %.1f s%s\n", sh.yield_g,
                    (sh.flow_end_ms - sh.flow_start_ms) / 1000.0f,
                    sh.ended_by_step ? " (cup lifted)" : "");
      if (clockSynced()) {
        saveShot(sh);
      } else if (unsyncedShots.size() < 5) {
        unsyncedShots.push_back(sh);
      }
      break;
    }
    case ShotDetector::Event::Discarded:
      Serial.printf("[shot] discarded (%.1f g) - too small or too short\n",
                    detector.shot().yield_g);
      break;
    case ShotDetector::Event::None:
      break;
  }
}

static void processPackets() {
  Packet p;
  while (xQueueReceive(packetQueue, &p, 0) == pdTRUE) {
    bookoo::Reading r;
    switch (bookoo::parseWeight(p.data, p.len, r, VERIFY_CHECKSUM)) {
      case bookoo::ParseResult::Ok:
        okPackets++;
        lastReading = r;
        handleEvent(detector.feed({p.t_ms, r.weight_g, r.flow_gps}));
        break;
      case bookoo::ParseResult::BadChecksum:
        if (badChecksumPackets++ == 20 && okPackets == 0) {
          Serial.println("[ble] every packet fails the checksum: build with -DVERIFY_CHECKSUM=0");
        }
        break;
      default:
        otherPackets++;
        break;
    }
  }
}

// ---------------------------------------------------------------- upload

static uint32_t nextUpload = 0;
static uint32_t uploadBackoffMs = 5000;

static void serviceUpload() {
  if (millis() < nextUpload) return;
  if (WiFi.status() != WL_CONNECTED || detector.state() == ShotDetector::State::Pouring) return;
  std::vector<String> files = queuedFiles();
  if (files.empty()) {
    nextUpload = millis() + 2000;
    return;
  }
  File f = LittleFS.open(files.front());
  const String body = f.readString();
  f.close();

  WiFiClientSecure tls;
  tls.setCACert(kRootCerts);
  HTTPClient http;
  http.setTimeout(15000);
  http.begin(tls, API_URL);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("Authorization", String("Bearer ") + API_INGEST_TOKEN);
  const int code = http.POST(body);
  http.end();

  if (code >= 200 && code < 300) {
    Serial.printf("[upload] %s -> %d\n", files.front().c_str(), code);
    LittleFS.remove(files.front());
    flashUntil = millis() + 400;
    uploadBackoffMs = 5000;
    nextUpload = millis() + 500;
  } else if (code == 400 || code == 413 || code == 422) {
    // The server will never accept this one; don't block the queue with it.
    Serial.printf("[upload] %s rejected (%d), deleting\n", files.front().c_str(), code);
    LittleFS.remove(files.front());
    nextUpload = millis() + 500;
  } else {
    Serial.printf("[upload] failed (%d), retry in %u s\n", code, uploadBackoffMs / 1000);
    nextUpload = millis() + uploadBackoffMs;
    uploadBackoffMs = min<uint32_t>(uploadBackoffMs * 2, 300000);
  }
}

// ---------------------------------------------------------------- firmware updates (OTA)

static bool otaRunning = false;

static void setupOta() {
#ifdef OTA_PASSWORD
  ArduinoOTA.setHostname(OTA_HOSTNAME);  // also announced over mDNS as <hostname>.local
  ArduinoOTA.setPassword(OTA_PASSWORD);
  ArduinoOTA.setRebootOnSuccess(true);
  ArduinoOTA.onStart([]() {
    otaRunning = true;
    Serial.println("[ota] update started");
    // Free the radio for the transfer; the scale reconnects after the reboot.
    NimBLEDevice::getScan()->stop();
    if (bleClient && bleClient->isConnected()) bleClient->disconnect();
    led(40, 30, 0);
  });
  ArduinoOTA.onProgress([](unsigned int done, unsigned int total) {
    static unsigned lastPct = 101;
    const unsigned pct = total ? done * 100 / total : 0;
    if (pct / 10 != lastPct / 10) Serial.printf("[ota] %u %%\n", pct);
    lastPct = pct;
    led((millis() / 250) % 2 ? 40 : 0, (millis() / 250) % 2 ? 30 : 0, 0);
  });
  ArduinoOTA.onEnd([]() { Serial.println("[ota] done, rebooting"); });
  ArduinoOTA.onError([](ota_error_t err) {
    otaRunning = false;
    Serial.printf("[ota] failed (error %u), keeping the running firmware\n", (unsigned)err);
  });
  ArduinoOTA.begin();  // starts once Wi-Fi is up; listens on the LAN only
  Serial.printf("[ota] ready as %s.local\n", OTA_HOSTNAME);
#endif
}

static void serviceOta() {
#ifdef OTA_PASSWORD
  static bool started = false;
  if (WiFi.status() != WL_CONNECTED) return;
  if (!started) {
    setupOta();
    started = true;
  }
  // Never start an update in the middle of a shot.
  if (detector.state() != ShotDetector::State::Pouring || otaRunning) ArduinoOTA.handle();
#endif
}

// ---------------------------------------------------------------- setup / loop

void setup() {
  Serial.begin(115200);
  led(0, 0, 20);
  delay(500);

  uint8_t mac[6];
  WiFi.macAddress(mac);
  char id[24];
  snprintf(id, sizeof(id), "atoms3-%02x%02x%02x", mac[3], mac[4], mac[5]);
  deviceId = id;
  Serial.printf("\nespresso-scale %s, %s\n", kFwVersion, id);
#ifndef OTA_PASSWORD
  Serial.println("[ota] off: no OTA_PASSWORD in config.h");
#endif

  if (!LittleFS.begin(true)) Serial.println("[fs] LittleFS mount failed");
  LittleFS.mkdir(kQueueDir);

  packetQueue = xQueueCreate(64, sizeof(Packet));

  // Log why Wi-Fi drops: 201 = network not found (wrong SSID or 5 GHz only),
  // 15/202/204 = wrong password, 200/203 = signal or AP trouble.
  WiFi.onEvent([](WiFiEvent_t, WiFiEventInfo_t info) {
    Serial.printf("[wifi] disconnected (reason %u)\n", info.wifi_sta_disconnected.reason);
  }, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
  WiFi.onEvent([](WiFiEvent_t, WiFiEventInfo_t) {
    Serial.printf("[wifi] connected, ip %s, rssi %d\n", WiFi.localIP().toString().c_str(),
                  WiFi.RSSI());
  }, ARDUINO_EVENT_WIFI_STA_GOT_IP);

  WiFi.mode(WIFI_STA);
  esp_wifi_set_country_code("DK", true);  // channels 1-13; the default may stop at 11

  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);  // modem sleep stays on: required next to BLE
  configTzTime(TZ_INFO, "pool.ntp.org", "time.cloudflare.com");

  NimBLEDevice::init("");
  NimBLEScan* scan = NimBLEDevice::getScan();
  scan->setScanCallbacks(&scanCallbacks, false);
  scan->setActiveScan(true);
  scan->setInterval(100);
  scan->setWindow(50);
}

void loop() {
  serviceOta();
  if (otaRunning) {  // the transfer runs inside ArduinoOTA.handle(); nothing else meanwhile
    delay(1);
    return;
  }
  processPackets();
  serviceBle();
  if (!scaleConnected && detector.state() == ShotDetector::State::Pouring) {
    Serial.println("[shot] scale disconnected mid-shot, shot dropped");
    detector = ShotDetector();
  }

  if (!unsyncedShots.empty() && clockSynced()) {
    for (const Shot& s : unsyncedShots) saveShot(s);
    unsyncedShots.clear();
  }
  serviceUpload();

  static uint32_t lastStatus = 0;
  if (millis() - lastStatus > 10000) {
    lastStatus = millis();
    Serial.printf("[status] wifi=%d scale=%d w=%.2f g flow=%.2f g/s bat=%u%% ok=%u bad=%u "
                  "queued=%u heap=%u\n",
                  WiFi.status() == WL_CONNECTED, scaleConnected, lastReading.weight_g,
                  detector.flow(), lastReading.battery_pct, okPackets, badChecksumPackets,
                  (unsigned)queuedFiles().size(), ESP.getFreeHeap());
  }

  if (millis() < flashUntil) {
    led(40, 40, 40);
  } else if (detector.state() == ShotDetector::State::Pouring) {
    led(40, 0, 40);
  } else if (WiFi.status() != WL_CONNECTED) {
    led((millis() / 500) % 2 ? 40 : 0, 0, 0);
  } else if (scaleConnected) {
    led(0, 20, 0);
  } else {
    led(0, 0, 20);
  }
  delay(5);
}
