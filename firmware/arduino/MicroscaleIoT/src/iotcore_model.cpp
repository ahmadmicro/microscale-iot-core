#include "iotcore_model.h"

#include <math.h>
#include <string.h>

#include <ArduinoJson.h>

namespace iotcore {

const MetricInfo* findMetric(const char* name) {
  if (!name) return nullptr;
  for (unsigned i = 0; i < METRIC_COUNT; i++)
    if (strcmp(METRICS[i].name, name) == 0) return &METRICS[i];
  return nullptr;
}

bool validId(const std::string& id) {
  if (id.empty() || id.size() > 63) return false;
  for (size_t i = 0; i < id.size(); i++) {
    char c = id[i];
    bool ok = (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || (i > 0 && (c == '-' || c == '_'));
    if (!ok) return false;
  }
  return true;
}

bool Value::truthy() const {
  switch (type) {
    case IOT_BOOL: return b;
    case IOT_NUMBER: return num != 0;
    default: return str == "on" || str == "true" || str == "1";
  }
}

static bool inEnum(const char* enums, const std::string& s) {
  if (!enums) return true;
  const char* p = enums;
  while (*p) {
    const char* bar = strchr(p, '|');
    size_t len = bar ? (size_t)(bar - p) : strlen(p);
    if (s.size() == len && strncmp(p, s.c_str(), len) == 0) return true;
    if (!bar) break;
    p = bar + 1;
  }
  return false;
}

bool coerce(const MetricInfo& m, Value& v, std::string* why) {
  if (m.type == IOT_NUMBER) {
    if (v.type == IOT_BOOL) v = Value::number(v.b ? 1 : 0);
    if (v.type != IOT_NUMBER) { if (why) *why = std::string(m.name) + " takes a number"; return false; }
    if (isnan(v.num) || isinf(v.num)) { if (why) *why = std::string(m.name) + ": not a finite number"; return false; }
    return true;
  }
  if (m.type == IOT_BOOL) {
    if (v.type == IOT_NUMBER) v = Value::boolean(v.num != 0);
    else if (v.type == IOT_STRING) {
      if (v.str == "true" || v.str == "on") v = Value::boolean(true);
      else if (v.str == "false" || v.str == "off") v = Value::boolean(false);
    }
    if (v.type != IOT_BOOL) { if (why) *why = std::string(m.name) + " takes true/false"; return false; }
    return true;
  }
  // string / enum. A switch for an off|on enum may come as a bool or 0/1.
  if (v.type != IOT_STRING && m.enums && strcmp(m.enums, "off|on") == 0)
    v = Value::text(v.truthy() ? "on" : "off");
  if (v.type != IOT_STRING) { if (why) *why = std::string(m.name) + " takes text"; return false; }
  if (!inEnum(m.enums, v.str)) {
    if (why) *why = std::string(m.name) + " must be one of " + m.enums;
    return false;
  }
  return true;
}

bool Model::addPoint(const char* metric, const char* channel, bool command, std::string* why) {
  const MetricInfo* m = findMetric(metric);
  if (!m) { if (why) *why = std::string("unknown metric ") + (metric ? metric : "(null)"); return false; }
  std::string ch = channel && *channel ? channel : "main";
  if (!validId(ch)) { if (why) *why = "bad channel id " + ch; return false; }
  if (command && !m->writable) {
    if (why) *why = std::string(metric) + " is not writable in the registry";
    return false;
  }
  int existing = findPoint(metric, ch.c_str());
  if (existing >= 0) {  // declaring a reading point as a command upgrades it
    points[existing].command = points[existing].command || command;
    return true;
  }
  points.push_back(Point{m, ch, command, 0});
  handlers_.push_back(nullptr);
  return true;
}

void Model::setHandler(size_t point, Handler h) {
  if (point < handlers_.size()) handlers_[point] = h;
}

int Model::findPoint(const char* metric, const char* channel) const {
  std::string ch = channel && *channel ? channel : "main";
  for (size_t i = 0; i < points.size(); i++)
    if (strcmp(points[i].metric->name, metric) == 0 && points[i].channel == ch) return (int)i;
  return -1;
}

std::string Model::topic(size_t point) const {
  return base() + "/" + points[point].channel + "/" + points[point].metric->name;
}

std::string Model::descriptorJson() const {
  JsonDocument d;
  d["schema_version"] = REGISTRY_VERSION;
  d["device_id"] = device;
  d["site"] = site;
  if (!model.empty()) d["model"] = model;
  d["adapter"] = ADAPTER;
  d["online"] = true;
  if (!source.empty()) d["source"] = source;
  if (!role.empty()) d["role"] = role;
  JsonArray channels = d["channels"].to<JsonArray>();
  std::vector<std::string> seen;
  for (const Point& p : points) {
    bool have = false;
    for (const std::string& s : seen) have = have || s == p.channel;
    if (have) continue;
    seen.push_back(p.channel);
    JsonObject c = channels.add<JsonObject>();
    c["id"] = p.channel;
    JsonArray pts = c["points"].to<JsonArray>();
    for (const Point& q : points)
      if (q.channel == p.channel) pts.add(q.metric->name);
  }
  std::string out;
  serializeJson(d, out);
  return out;
}

bool Model::record(const char* metric, const char* channel, Value v, int64_t now_ms,
                   uint32_t uptime_ms, bool online, std::string* why) {
  int i = findPoint(metric ? metric : "", channel);
  if (i < 0) {
    if (why)
      *why = std::string(metric ? metric : "(null)") + " on channel " +
             (channel && *channel ? channel : "main") +
             " was not declared with point() - declare it so $meta lists it";
    return false;
  }
  if (!coerce(*points[i].metric, v, why)) return false;
  Pending p;
  p.point = (size_t)i;
  p.value = v;
  p.seq = ++points[i].seq;
  p.t_ms = now_ms;
  p.taken_ms = uptime_ms;
  p.offline = !online;
  queue_.push_back(p);
  while (queue_.size() > bufferMax) {  // oldest goes first: the newest value matters most
    queue_.pop_front();
    dropped++;
  }
  return true;
}

std::string Model::envelopeJson(const Pending& p, int64_t t_ms) const {
  const MetricInfo& m = *points[p.point].metric;
  JsonDocument d;
  d["t"] = t_ms;
  switch (p.value.type) {
    case IOT_NUMBER: d["v"] = p.value.num; break;
    case IOT_BOOL: d["v"] = p.value.b; break;
    default: d["v"] = p.value.str; break;
  }
  d["u"] = m.unit;
  if (p.offline) d["q"] = "stale";
  if (!source.empty()) d["src"] = source;
  d["seq"] = p.seq;
  if (!p.cid.empty()) d["cid"] = p.cid;
  std::string out;
  serializeJson(d, out);
  return out;
}

bool Model::next(int64_t now_ms, uint32_t uptime_ms, Outgoing* out) {
  if (queue_.empty()) return false;
  Pending p = queue_.front();
  int64_t t = p.t_ms;
  if (t == 0) {
    if (now_ms == 0) return false;  // no clock yet: hold everything, never send 1970
    t = now_ms - (int64_t)(uint32_t)(uptime_ms - p.taken_ms);
  }
  queue_.pop_front();
  p.t_ms = t;
  last_ = p;
  out->topic = topic(p.point);
  out->payload = envelopeJson(p, t);
  out->retain = true;
  return true;
}

static Outgoing ack(const std::string& pointTopic, const std::string& id, bool ok,
                    const Value* state, const char* err, int64_t now_ms) {
  JsonDocument d;
  d["id"] = id;
  d["ok"] = ok;
  d["t"] = now_ms;
  if (state) {
    switch (state->type) {
      case IOT_NUMBER: d["state"] = state->num; break;
      case IOT_BOOL: d["state"] = state->b; break;
      default: d["state"] = state->str; break;
    }
  }
  if (err) d["err"] = err;
  Outgoing o;
  o.topic = pointTopic + "/ack";
  serializeJson(d, o.payload);
  o.retain = false;
  return o;
}

CommandResult Model::onMessage(const std::string& topic, const std::string& payload,
                               int64_t now_ms, uint32_t uptime_ms, bool online) {
  CommandResult r;
  std::string prefix = base() + "/";
  const std::string suffix = "/cmd";
  if (topic.size() <= prefix.size() + suffix.size() || topic.compare(0, prefix.size(), prefix) != 0 ||
      topic.compare(topic.size() - suffix.size(), suffix.size(), suffix) != 0)
    return r;
  std::string rest = topic.substr(prefix.size(), topic.size() - prefix.size() - suffix.size());
  size_t slash = rest.find('/');
  if (slash == std::string::npos) return r;
  std::string channel = rest.substr(0, slash), metric = rest.substr(slash + 1);
  int i = findPoint(metric.c_str(), channel.c_str());
  if (i < 0 || !points[i].command) return r;
  r.handled = true;
  std::string pointTopic = this->topic((size_t)i);

  // bare scalar (v1.0) or {v, id, ...} (v1.1); anything that is not JSON is taken as text
  Value requested;
  std::string id;
  JsonDocument d;
  if (deserializeJson(d, payload) == DeserializationError::Ok) {
    JsonVariant v = d.is<JsonObject>() ? JsonVariant(d["v"]) : d.as<JsonVariant>();
    if (d.is<JsonObject>() && d["id"].is<const char*>()) id = d["id"].as<const char*>();
    if (v.is<bool>()) requested = Value::boolean(v.as<bool>());
    else if (v.is<double>()) requested = Value::number(v.as<double>());
    else if (v.is<const char*>()) requested = Value::text(v.as<const char*>());
    else {
      if (!id.empty()) r.publish.push_back(ack(pointTopic, id, false, nullptr, "out_of_range", now_ms));
      return r;
    }
  } else {
    requested = Value::text(payload.c_str());
  }

  std::string why;
  const MetricInfo& m = *points[i].metric;
  if (!coerce(m, requested, &why)) {
    if (!id.empty()) r.publish.push_back(ack(pointTopic, id, false, nullptr, "out_of_range", now_ms));
    return r;
  }
  if (!handlers_[i]) {
    if (!id.empty()) r.publish.push_back(ack(pointTopic, id, false, nullptr, "not_writable", now_ms));
    return r;
  }
  // the handler applies the write and returns what the hardware is ACTUALLY doing now
  Value state = handlers_[i](requested);
  if (!coerce(m, state, &why)) {
    if (!id.empty()) r.publish.push_back(ack(pointTopic, id, false, nullptr, "device_error", now_ms));
    return r;
  }
  if (record(m.name, channel.c_str(), state, now_ms, uptime_ms, online, &why) && !id.empty())
    queue_.back().cid = id;
  if (!id.empty()) r.publish.push_back(ack(pointTopic, id, true, &state, nullptr, now_ms));
  return r;
}

}  // namespace iotcore
