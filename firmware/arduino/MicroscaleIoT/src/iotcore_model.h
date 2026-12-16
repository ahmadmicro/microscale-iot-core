// The canonical contract, transport-free: envelopes, $meta, per-point seq, the offline
// buffer, and /cmd parsing. No Arduino or ESP-IDF headers, so extras/test/host_test.cpp runs
// it on a PC and tests/test_arduino_sdk.py checks its output against the JSON Schemas.
// MicroscaleIoT (the ESP32 transport) is a thin layer over this.
#pragma once

#include <stdint.h>

#include <deque>
#include <functional>
#include <string>
#include <vector>

#include "iotcore_registry.h"

namespace iotcore {

static const char* const ADAPTER = "fw-arduino@0.1";

const MetricInfo* findMetric(const char* name);

struct Value {
  ValueType type = IOT_NUMBER;
  double num = 0;
  bool b = false;
  std::string str;

  static Value number(double v) { Value x; x.type = IOT_NUMBER; x.num = v; return x; }
  static Value boolean(bool v) { Value x; x.type = IOT_BOOL; x.b = v; return x; }
  static Value text(const char* v) { Value x; x.type = IOT_STRING; x.str = v ? v : ""; return x; }
  // true for true, a non-zero number, or "on"/"true"/"1" (how a switch arrives in any form)
  bool truthy() const;
};

// Checks a value against the registry: its type, enum membership, and no NaN/Inf.
// May convert a near-miss for convenience (a bool for an off|on enum becomes "off"/"on").
bool coerce(const MetricInfo& m, Value& v, std::string* why);

struct Point {
  const MetricInfo* metric;
  std::string channel;
  bool command;
  uint32_t seq;
};

struct Pending {
  size_t point;        // index into Model::points
  Value value;
  uint32_t seq;
  int64_t t_ms;        // epoch ms; 0 = the clock was not set yet, stamp at send time
  uint32_t taken_ms;   // device uptime when measured (millis())
  bool offline;        // measured while not connected -> replayed as q:"stale"
  std::string cid;     // correlation id of the command this reading answers
};

struct Outgoing {
  std::string topic;
  std::string payload;
  bool retain;
};

struct CommandResult {
  bool handled = false;           // the topic was one of our /cmd topics
  std::vector<Outgoing> publish;  // ack (if the command had an id); the reading is queued
};

using Handler = std::function<Value(const Value& requested)>;

class Model {
 public:
  std::string site, device, model, role, source;
  std::vector<Point> points;
  size_t bufferMax = 200;
  uint32_t dropped = 0;  // readings lost to a full buffer since boot

  // Declare a point. Fails (false + reason) for an unknown metric, a command on a metric the
  // registry does not mark writable, or a bad channel id.
  bool addPoint(const char* metric, const char* channel, bool command, std::string* why);
  void setHandler(size_t point, Handler h);
  int findPoint(const char* metric, const char* channel) const;

  std::string base() const { return "ms/" + site + "/" + device; }
  std::string topic(size_t point) const;
  std::string descriptorJson() const;

  // Queue a reading. now_ms = epoch ms or 0 when the clock is not set yet.
  bool record(const char* metric, const char* channel, Value v, int64_t now_ms,
              uint32_t uptime_ms, bool online, std::string* why);
  size_t pending() const { return queue_.size(); }

  // Pop the oldest queued reading as an MQTT message. Readings measured before the clock was
  // set are back-dated from uptime. Returns false when empty or the clock is still unset.
  bool next(int64_t now_ms, uint32_t uptime_ms, Outgoing* out);
  // put a message back at the head (the transport could not take it)
  void unpop(const Pending& p) { queue_.push_front(p); }
  const Pending& last() const { return last_; }

  std::string envelopeJson(const Pending& p, int64_t t_ms) const;

  // A message arrived on `topic`. Runs the point's handler and queues the resulting state.
  CommandResult onMessage(const std::string& topic, const std::string& payload, int64_t now_ms,
                          uint32_t uptime_ms, bool online);

 private:
  std::deque<Pending> queue_;
  std::vector<Handler> handlers_;
  Pending last_;
};

bool validId(const std::string& id);

}  // namespace iotcore
