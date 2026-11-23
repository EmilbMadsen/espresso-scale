// Host tests for the protocol parser and the shot detector. Run: test/host/run.sh
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <functional>

#include "../../src/bookoo.h"
#include "../../src/shot_detector.h"

static int failures = 0;
#define CHECK(cond)                                                    \
  do {                                                                 \
    if (!(cond)) {                                                     \
      std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);      \
      failures++;                                                      \
    }                                                                  \
  } while (0)
#define CHECK_NEAR(a, b, tol) CHECK(std::fabs((a) - (b)) <= (tol))

static void makePacket(uint8_t p[20], uint32_t ms, float weight, float flow, uint8_t bat) {
  for (int i = 0; i < 20; ++i) p[i] = 0;
  p[0] = 0x03;
  p[1] = 0x0B;
  p[2] = ms >> 16;
  p[3] = ms >> 8;
  p[4] = ms;
  p[5] = 0x01;
  p[6] = weight < 0 ? '-' : '+';
  const uint32_t w = uint32_t(std::lround(std::fabs(weight) * 100));
  p[7] = w >> 16;
  p[8] = w >> 8;
  p[9] = w;
  p[10] = flow < 0 ? '-' : '+';
  const uint32_t f = uint32_t(std::lround(std::fabs(flow) * 100));
  p[11] = f >> 8;
  p[12] = f;
  p[13] = bat;
  p[19] = bookoo::xorChecksum(p, 19);
}

static void testParser() {
  uint8_t p[20];
  bookoo::Reading r{};
  makePacket(p, 123456, 36.45f, 1.87f, 88);
  CHECK(bookoo::parseWeight(p, 20, r) == bookoo::ParseResult::Ok);
  CHECK(r.timer_ms == 123456);
  CHECK_NEAR(r.weight_g, 36.45f, 0.001f);
  CHECK_NEAR(r.flow_gps, 1.87f, 0.001f);
  CHECK(r.battery_pct == 88);

  makePacket(p, 0, -0.3f, -0.1f, 50);
  CHECK(bookoo::parseWeight(p, 20, r) == bookoo::ParseResult::Ok);
  CHECK_NEAR(r.weight_g, -0.3f, 0.001f);
  CHECK_NEAR(r.flow_gps, -0.1f, 0.001f);

  p[19] ^= 0xFF;
  CHECK(bookoo::parseWeight(p, 20, r) == bookoo::ParseResult::BadChecksum);
  CHECK(bookoo::parseWeight(p, 20, r, false) == bookoo::ParseResult::Ok);
  CHECK(bookoo::parseWeight(p, 19, r) == bookoo::ParseResult::WrongLength);
  p[1] = 0x0D;
  CHECK(bookoo::parseWeight(p, 20, r) == bookoo::ParseResult::NotWeight);

  uint8_t cmd[6];
  bookoo::buildCommand(bookoo::kCmdTare, 0, 0, cmd);
  const uint8_t tare[6] = {0x03, 0x0A, 0x01, 0x00, 0x00, 0x08};  // printed in the docs
  for (int i = 0; i < 6; ++i) CHECK(cmd[i] == tare[i]);

  // A real notification from a Themis Mini (BOOKOO_SC), captured with nRF Connect.
  const uint8_t real[20] = {0x03, 0x0B, 0x00, 0x00, 0x00, 0x01, 0x2B, 0x00, 0x00, 0x00,
                            0x2D, 0x00, 0x69, 0x3C, 0x00, 0x96, 0x01, 0x00, 0x00, 0xCD};
  CHECK(bookoo::parseWeight(real, 20, r) == bookoo::ParseResult::Ok);
  CHECK(r.timer_ms == 0);
  CHECK_NEAR(r.weight_g, 0.0f, 0.001f);
  CHECK_NEAR(r.flow_gps, -1.05f, 0.001f);
  CHECK(r.battery_pct == 60);
}

// Feeds a weight(t) function at 10 Hz with a little deterministic noise; returns events seen.
struct Run {
  int started = 0, finished = 0, discarded = 0;
  Shot last;
};

static Run simulate(ShotDetector& d, uint32_t from_ms, uint32_t to_ms,
                    const std::function<float(uint32_t)>& weight) {
  Run run;
  uint32_t seed = 1;
  for (uint32_t t = from_ms; t <= to_ms; t += 100) {
    seed = seed * 1103515245u + 12345u;
    const float noise = (float((seed >> 16) % 11) - 5.0f) / 100.0f;  // +-0.05 g
    switch (d.feed({t, weight(t) + noise, 0.0f})) {
      case ShotDetector::Event::Started: run.started++; break;
      case ShotDetector::Event::Finished: run.finished++; run.last = d.shot(); break;
      case ShotDetector::Event::Discarded: run.discarded++; run.last = d.shot(); break;
      default: break;
    }
  }
  return run;
}

// Cup placed at 1 s, tared at 3 s, drops from 12 s, ~2 g/s for 18 s, then slow drips.
static float normalShot(uint32_t t) {
  if (t < 1000) return 0.0f;
  if (t < 3000) return 118.0f;
  if (t < 12000) return 0.0f;
  if (t < 30000) {
    const float s = (t - 12000) / 1000.0f;
    return s < 3 ? 0.3f * s * s : 2.7f + 2.0f * (s - 3);  // slow start, then 2 g/s
  }
  return 32.7f + 0.03f * (t - 30000) / 1000.0f;  // drips
}

static void testNormalShot() {
  ShotDetector d;
  Run run = simulate(d, 0, 60000, normalShot);
  CHECK(run.started == 1);
  CHECK(run.finished == 1);
  CHECK(run.discarded == 0);
  CHECK_NEAR(run.last.baseline_g, 0.0f, 0.1f);
  CHECK_NEAR(run.last.yield_g, 32.8f, 0.5f);
  CHECK(!run.last.ended_by_step);
  const uint32_t t0 = run.last.samples.front().t_ms;
  CHECK_NEAR((t0 + run.last.flow_start_ms) / 1000.0f, 13.0f, 1.0f);  // first 0.3 g at ~13 s
  CHECK_NEAR((t0 + run.last.flow_end_ms) / 1000.0f, 30.0f, 1.5f);
}

static void testCupLiftedEarly() {
  ShotDetector d;
  Run run = simulate(d, 0, 40000, [](uint32_t t) {
    if (t >= 26000) return 0.0f;  // cup lifted while it still runs: weight drops to ~0
    return normalShot(t);
  });
  CHECK(run.finished == 1);
  CHECK(run.last.ended_by_step);
  CHECK_NEAR(run.last.yield_g, normalShot(25900), 1.0f);
}

static void testNotTaredUsesBaseline() {
  ShotDetector d;
  Run run = simulate(d, 0, 60000, [](uint32_t t) {
    if (t < 1000) return 0.0f;
    if (t < 12000) return 118.0f;  // cup never tared
    return 118.0f + normalShot(t);
  });
  CHECK(run.finished == 1);
  CHECK_NEAR(run.last.baseline_g, 118.0f, 0.1f);
  CHECK_NEAR(run.last.yield_g, 32.8f, 0.5f);
}

static void testCupAloneIsNoShot() {
  ShotDetector d;
  Run run = simulate(d, 0, 30000, [](uint32_t t) {
    if (t < 2000) return 0.0f;
    if (t < 15000) return 118.0f;
    return 0.0f;
  });
  CHECK(run.started == 0);
  CHECK(run.finished == 0);
}

static void testSmallPourIsDiscarded() {
  ShotDetector d;
  Run run = simulate(d, 0, 30000, [](uint32_t t) {
    if (t < 5000) return 0.0f;
    if (t < 7000) return 1.5f * (t - 5000) / 1000.0f;  // 3 g of water from a flush
    return 3.0f;
  });
  CHECK(run.finished == 0);
  CHECK(run.discarded == 1);
}

static void testTwoShotsInARow() {
  ShotDetector d;
  Run run = simulate(d, 0, 140000, [](uint32_t t) {
    if (t < 60000) return normalShot(t);
    if (t < 62000) return 0.0f;  // cup removed and tared
    return normalShot(t - 60000);
  });
  CHECK(run.finished == 2);
}

int main() {
  testParser();
  testNormalShot();
  testCupLiftedEarly();
  testNotTaredUsesBaseline();
  testCupAloneIsNoShot();
  testSmallPourIsDiscarded();
  testTwoShotsInARow();
  if (failures) {
    std::printf("%d check(s) failed\n", failures);
    return 1;
  }
  std::printf("all host tests passed\n");
  return 0;
}
