// BOOKOO Themis (Mini / Ultra) BLE protocol.
// Source: https://github.com/BooKooCode/OpenSource (bookoo_mini_scale/protocols.md,
// bookoo_ultra_scale/protocols.md). Pure C++ so it can be unit tested on the host.
#pragma once

#include <cstddef>
#include <cstdint>

namespace bookoo {

constexpr uint16_t kServiceUuid = 0x0FFE;
constexpr uint16_t kWeightCharUuid = 0xFF11;   // notify
constexpr uint16_t kCommandCharUuid = 0xFF12;  // write

constexpr size_t kWeightPacketLen = 20;
constexpr uint8_t kProduct = 0x03;
constexpr uint8_t kTypeWeight = 0x0B;

struct Reading {
  uint32_t timer_ms;    // the scale's own timer
  float weight_g;       // signed grams
  float flow_gps;       // signed g/s, as computed (and possibly smoothed) by the scale
  uint8_t battery_pct;
};

inline uint8_t xorChecksum(const uint8_t* data, size_t len) {
  uint8_t x = 0;
  for (size_t i = 0; i < len; ++i) x ^= data[i];
  return x;
}

enum class ParseResult { Ok, WrongLength, NotWeight, BadChecksum };

// Parses a 20-byte weight notification (03 0B ...). Layout (1-based byte numbers in the doc):
//  3-5  timer ms (u24 BE)   7 weight sign   8-10 weight*100 (u24 BE)
//  11 flow sign   12-13 flow*100 (u16 BE)   14 battery %   20 XOR of bytes 1-19
// With verify_checksum=false a packet with a bad checksum is still decoded (and reported as Ok),
// in case a firmware version computes it differently from the published docs.
inline ParseResult parseWeight(const uint8_t* p, size_t len, Reading& out,
                               bool verify_checksum = true) {
  if (len != kWeightPacketLen) return ParseResult::WrongLength;
  if (p[0] != kProduct || p[1] != kTypeWeight) return ParseResult::NotWeight;
  if (verify_checksum && xorChecksum(p, 19) != p[19]) return ParseResult::BadChecksum;

  out.timer_ms = (uint32_t(p[2]) << 16) | (uint32_t(p[3]) << 8) | p[4];
  const uint32_t w = (uint32_t(p[7]) << 16) | (uint32_t(p[8]) << 8) | p[9];
  out.weight_g = (p[6] == '-' ? -1.0f : 1.0f) * float(w) / 100.0f;
  const uint32_t f = (uint32_t(p[11]) << 8) | p[12];
  out.flow_gps = (p[10] == '-' ? -1.0f : 1.0f) * float(f) / 100.0f;
  out.battery_pct = p[13];
  return ParseResult::Ok;
}

// Command: 03 0A <type> <d1> <d2> <xor>. Writes 6 bytes into out.
inline void buildCommand(uint8_t type, uint8_t d1, uint8_t d2, uint8_t out[6]) {
  out[0] = kProduct;
  out[1] = 0x0A;
  out[2] = type;
  out[3] = d1;
  out[4] = d2;
  out[5] = xorChecksum(out, 5);
}

constexpr uint8_t kCmdTare = 0x01;
constexpr uint8_t kCmdTareAndStartTimer = 0x07;

}  // namespace bookoo
