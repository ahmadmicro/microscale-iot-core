// Runs iotcore::Model on a PC (no board, no broker). Prints one JSON object per line for
// tests/test_arduino_sdk.py to check against the canonical JSON Schemas, then a "check"
// line per behavioural assertion. Build:
//   c++ -std=c++17 -I<ArduinoJson>/src -I../../src host_test.cpp ../../src/iotcore_model.cpp
#include <stdio.h>

#include <string>

#include "iotcore_model.h"

using namespace iotcore;

static void emit(const char* kind, const std::string& topic, const std::string& payload) {
  // payload is already JSON (or a bare true/false); topic is plain ascii
  printf("{\"kind\":\"%s\",\"topic\":\"%s\",\"payload\":%s}\n", kind, topic.c_str(), payload.c_str());
}

static void check(const char* name, bool ok, const std::string& raw = "") {
  std::string detail;
  for (char c : raw) {
    if (c == '"' || c == '\\') detail += '\\';
    detail += c;
  }
  printf("{\"kind\":\"check\",\"name\":\"%s\",\"ok\":%s,\"detail\":\"%s\"}\n", name,
         ok ? "true" : "false", detail.c_str());
}

static void drain(Model& m, int64_t now, uint32_t up) {
  Outgoing o;
  while (m.next(now, up, &o)) emit("reading", o.topic, o.payload);
}

int main() {
  const int64_t T0 = 1787904000000LL;
  Model m;
  m.site = "forge-a1";
  m.device = "batmon-01";
  m.model = "forge.battery-monitor";
  m.role = "meter";
  std::string why;

  check("declare voltage", m.addPoint("battery.voltage", "battery", false, &why), why);
  check("declare current", m.addPoint("battery.current", "battery", false, &why), why);
  check("declare relay", m.addPoint("device.relay", "main", true, &why), why);
  check("unknown metric refused", !m.addPoint("battery.volts", "battery", false, &why), why);
  check("read-only metric cannot be a command", !m.addPoint("battery.voltage", "x", true, &why), why);
  check("bad channel refused", !m.addPoint("battery.soc", "Main/1", false, &why), why);

  bool relay = false;
  m.setHandler(2, [&](const Value& v) {
    relay = v.truthy();
    return Value::text(relay ? "on" : "off");
  });

  emit("descriptor", m.base() + "/$meta", m.descriptorJson());

  // online with the clock set
  check("record", m.record("battery.voltage", "battery", Value::number(12.61), T0, 5000, true, &why), why);
  check("undeclared point refused", !m.record("battery.soc", "battery", Value::number(80), T0, 5000, true, &why), why);
  check("wrong type refused", !m.record("battery.voltage", "battery", Value::text("12"), T0, 5000, true, &why), why);
  check("NaN refused", !m.record("battery.voltage", "battery", Value::number(0.0 / 0.0), T0, 5000, true, &why), why);
  drain(m, T0, 5000);

  // offline: buffered, replayed as stale with the measured time
  m.record("battery.voltage", "battery", Value::number(12.5), T0 + 1000, 6000, false, &why);
  m.record("battery.current", "battery", Value::number(-1.25), T0 + 1000, 6000, false, &why);
  drain(m, T0 + 9000, 14000);

  // no clock yet: held, then back-dated from uptime once the clock is set
  m.record("battery.voltage", "battery", Value::number(12.4), 0, 20000, true, &why);
  Outgoing o;
  check("held without a clock", !m.next(0, 20500, &o) && m.pending() == 1);
  check("released once the clock is set", m.next(T0 + 60000, 25000, &o) &&
        o.payload.find("\"t\":1787904055000") != std::string::npos, o.payload);
  emit("reading", o.topic, o.payload);

  // buffer bound: oldest dropped
  Model small;
  small.site = "s"; small.device = "d"; small.bufferMax = 3;
  small.addPoint("battery.soc", "main", false, &why);
  for (int i = 0; i < 5; i++) small.record("battery.soc", "main", Value::number(i), T0, 0, false, &why);
  check("buffer keeps the newest", small.pending() == 3 && small.dropped == 2);
  small.next(T0, 0, &o);
  check("oldest kept is the third", o.payload.find("\"v\":2") != std::string::npos, o.payload);

  // commands: bare v1.0 form, no ack
  std::string cmd = m.base() + "/main/device.relay/cmd";
  CommandResult r = m.onMessage(cmd, "\"on\"", T0 + 70000, 30000, true);
  check("bare command handled", r.handled && relay && r.publish.empty());
  drain(m, T0 + 70000, 30000);
  // a bool for an off|on switch
  r = m.onMessage(cmd, "false", T0 + 71000, 31000, true);
  check("bool switch", r.handled && !relay);
  drain(m, T0 + 71000, 31000);
  // v1.1 envelope: ack + cid on the reading
  r = m.onMessage(cmd, "{\"v\":\"on\",\"id\":\"c-42\",\"by\":\"dashboard\"}", T0 + 72000, 32000, true);
  check("envelope command acked", r.handled && relay && r.publish.size() == 1);
  for (auto& a : r.publish) emit("ack", a.topic, a.payload);
  drain(m, T0 + 72000, 32000);
  // out of range: refused, acked, handler not called
  relay = false;
  r = m.onMessage(cmd, "{\"v\":\"maybe\",\"id\":\"c-43\"}", T0 + 73000, 33000, true);
  check("out-of-range refused", r.handled && !relay && r.publish.size() == 1 &&
        r.publish[0].payload.find("out_of_range") != std::string::npos, r.publish[0].payload);
  for (auto& a : r.publish) emit("ack", a.topic, a.payload);
  // not ours
  check("other device ignored", !m.onMessage("ms/forge-a1/other/main/device.relay/cmd", "\"on\"", T0, 0, true).handled);
  check("reading topic ignored", !m.onMessage(m.base() + "/battery/battery.voltage/cmd", "1", T0, 0, true).handled);
  return 0;
}
