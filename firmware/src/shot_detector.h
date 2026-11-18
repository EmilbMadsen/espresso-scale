// Detects espresso shots in a stream of scale readings. Pure C++ (no Arduino), so it can be
// unit tested on the host (see test/host).
//
// IDLE      wait for weight to rise steadily (own flow over the last second >= start_flow and
//           weight >= baseline + start_rise). A sudden jump (cup placed/removed, tare) is a "step"
//           and never starts a shot.
// POURING   record every reading. The shot ends when flow has stayed below end_flow for
//           settle_ms, when a step happens (cup lifted / tare), or after max_shot_ms.
// COOLDOWN  ignore readings for cooldown_ms so late drips don't start a new shot.
//
// The server recomputes all metrics from the raw samples; the values here only decide what is
// a shot and what to send.
#pragma once

#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <vector>

struct Sample {
  uint32_t t_ms;         // local monotonic time (millis())
  float weight_g;
  float scale_flow_gps;  // the scale's own flow value
};

struct DetectorConfig {
  float start_flow_gps = 0.3f;
  float start_rise_g = 0.8f;
  float end_flow_gps = 0.15f;
  uint32_t settle_ms = 4000;
  float step_g = 3.0f;              // jump between two readings that counts as a step
  uint32_t step_quiet_ms = 1500;    // no shot can start this soon after a step
  uint32_t flow_window_ms = 1000;
  uint32_t preroll_ms = 3000;       // history kept (and sent) from before the start
  uint32_t min_history_ms = 2000;   // history needed before a start, for a stable baseline
  uint32_t min_sample_interval_ms = 50;  // decimate faster streams
  uint32_t max_shot_ms = 120000;
  float min_yield_g = 5.0f;
  uint32_t min_pour_ms = 5000;
  uint32_t cooldown_ms = 5000;
  size_t max_samples = 3000;
};

struct Shot {
  std::vector<Sample> samples;  // includes the pre-roll
  uint32_t flow_start_ms = 0;   // relative to samples[0].t_ms
  uint32_t flow_end_ms = 0;     // relative to samples[0].t_ms
  float baseline_g = 0;
  float yield_g = 0;
  bool ended_by_step = false;
};

class ShotDetector {
 public:
  enum class Event { None, Started, Finished, Discarded };
  enum class State { Idle, Pouring, Cooldown };

  explicit ShotDetector(DetectorConfig cfg = DetectorConfig()) : cfg_(cfg) {}

  State state() const { return state_; }
  const Shot& shot() const { return shot_; }
  // Last computed own flow (g/s), for logging.
  float flow() const { return flow_; }

  Event feed(const Sample& s) {
    const bool have_prev = has_prev_;
    const Sample prev = prev_;
    prev_ = s;
    has_prev_ = true;
    const bool step = have_prev && std::abs(s.weight_g - prev.weight_g) > cfg_.step_g;

    switch (state_) {
      case State::Cooldown:
        if (s.t_ms - cooldown_until_ >= 0x80000000u) return Event::None;  // not yet
        state_ = State::Idle;
        history_.clear();
        last_step_ms_ = s.t_ms;
        has_step_ = true;
        pushHistory(s);
        return Event::None;

      case State::Idle: {
        if (step) {
          history_.clear();
          last_step_ms_ = s.t_ms;
          has_step_ = true;
        }
        pushHistory(s);
        flow_ = ownFlow(history_, s);
        if (step) return Event::None;
        if (has_step_ && s.t_ms - last_step_ms_ < cfg_.step_quiet_ms) return Event::None;
        if (history_.back().t_ms - history_.front().t_ms < cfg_.min_history_ms) return Event::None;
        const float baseline = baselineOf(history_);
        if (flow_ >= cfg_.start_flow_gps && s.weight_g - baseline >= cfg_.start_rise_g) {
          start(baseline);
          return Event::Started;
        }
        return Event::None;
      }

      case State::Pouring: {
        if (step) return finish(prev, /*by_step=*/true);
        pushHistory(s);
        flow_ = ownFlow(history_, s);
        if (s.t_ms - shot_.samples.back().t_ms >= cfg_.min_sample_interval_ms) {
          shot_.samples.push_back(s);
        }
        if (flow_ >= cfg_.end_flow_gps) {
          last_high_flow_ms_ = s.t_ms;
          low_since_valid_ = false;
        } else if (!low_since_valid_) {
          low_since_ms_ = s.t_ms;
          low_since_valid_ = true;
        }
        const uint32_t t0 = shot_.samples.front().t_ms;
        if ((low_since_valid_ && s.t_ms - low_since_ms_ >= cfg_.settle_ms) ||
            s.t_ms - t0 >= cfg_.max_shot_ms || shot_.samples.size() >= cfg_.max_samples) {
          return finish(s, /*by_step=*/false);
        }
        return Event::None;
      }
    }
    return Event::None;
  }

 private:
  void pushHistory(const Sample& s) {
    if (!history_.empty() && s.t_ms - history_.back().t_ms < cfg_.min_sample_interval_ms) {
      return;
    }
    history_.push_back(s);
    while (history_.size() > 1 && s.t_ms - history_.front().t_ms > cfg_.preroll_ms) {
      history_.pop_front();
    }
  }

  // Weight change per second over the last flow_window_ms.
  float ownFlow(const std::deque<Sample>& h, const Sample& now) const {
    for (const Sample& old : h) {
      const uint32_t dt = now.t_ms - old.t_ms;
      if (dt <= cfg_.flow_window_ms) {
        if (dt < cfg_.flow_window_ms / 2) return 0.0f;
        return (now.weight_g - old.weight_g) * 1000.0f / float(dt);
      }
    }
    return 0.0f;
  }

  // Median of the oldest second of history: the weight before anything started dripping.
  float baselineOf(const std::deque<Sample>& h) const {
    std::vector<float> w;
    for (const Sample& x : h) {
      if (x.t_ms - h.front().t_ms > 1000) break;
      w.push_back(x.weight_g);
    }
    return median(w);
  }

  static float median(std::vector<float> v) {
    if (v.empty()) return 0.0f;
    std::sort(v.begin(), v.end());
    const size_t n = v.size();
    return n % 2 ? v[n / 2] : (v[n / 2 - 1] + v[n / 2]) / 2.0f;
  }

  void start(float baseline) {
    shot_ = Shot();
    shot_.baseline_g = baseline;
    shot_.samples.assign(history_.begin(), history_.end());
    state_ = State::Pouring;
    last_high_flow_ms_ = history_.back().t_ms;
    low_since_valid_ = false;
  }

  Event finish(const Sample& last, bool by_step) {
    Shot& sh = shot_;
    sh.ended_by_step = by_step;
    const uint32_t t0 = sh.samples.front().t_ms;

    // Yield: median of the readings up to `last` (the reading before a step, if any). After a
    // settled end the last second is flat; when the cup was lifted mid-flow, only the last
    // 300 ms are close to the final weight.
    const uint32_t window_ms = by_step ? 300 : 1000;
    std::vector<float> tail;
    for (auto it = sh.samples.rbegin(); it != sh.samples.rend(); ++it) {
      if (it->t_ms > last.t_ms) continue;
      if (last.t_ms - it->t_ms > window_ms) break;
      tail.push_back(it->weight_g);
    }
    sh.yield_g = median(tail) - sh.baseline_g;

    sh.flow_start_ms = 0;
    for (const Sample& x : sh.samples) {
      if (x.weight_g > sh.baseline_g + 0.3f) {
        sh.flow_start_ms = x.t_ms - t0;
        break;
      }
    }
    sh.flow_end_ms = last_high_flow_ms_ - t0;

    state_ = State::Cooldown;
    cooldown_until_ = last.t_ms + cfg_.cooldown_ms;
    history_.clear();

    const bool ok = sh.yield_g >= cfg_.min_yield_g &&
                    sh.flow_end_ms > sh.flow_start_ms &&
                    sh.flow_end_ms - sh.flow_start_ms >= cfg_.min_pour_ms;
    return ok ? Event::Finished : Event::Discarded;
  }

  DetectorConfig cfg_;
  State state_ = State::Idle;
  std::deque<Sample> history_;
  Shot shot_;
  Sample prev_{};
  bool has_prev_ = false;
  bool has_step_ = false;
  uint32_t last_step_ms_ = 0;
  uint32_t last_high_flow_ms_ = 0;
  uint32_t low_since_ms_ = 0;
  bool low_since_valid_ = false;
  uint32_t cooldown_until_ = 0;
  float flow_ = 0;
};
