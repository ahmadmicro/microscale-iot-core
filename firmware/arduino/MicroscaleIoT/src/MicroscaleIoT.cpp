#include "MicroscaleIoT.h"

#include <ArduinoJson.h>
#include <Preferences.h>
#include <WiFi.h>
#include <sys/time.h>

#include "esp_crt_bundle.h"
#include "esp_http_client.h"
#include "esp_sntp.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "mqtt_client.h"

static const char* NVS_NS = "msiot";
static const char* NVS_KEY = "key";
static const uint32_t KEY_REJECTED_RETRY_MS = 10UL * 60UL * 1000UL;
static const uint32_t CONNECT_TIMEOUT_MS = 30000;
static const int OUTBOX_LIMIT_BYTES = 16 * 1024;   // above this, keep readings in our buffer
static const int SENDS_PER_TICK = 20;

struct MicroscaleIoT::TokenJob {
  std::string url, key;
  std::atomic<bool> done{false};
  int status = 0;
  std::string token, site, device, username, error;
  uint32_t expiresIn = 0;
};

struct MicroscaleIoT::Inbound {
  std::string topic, payload;
};

#define MQTT_CLIENT ((esp_mqtt_client_handle_t)client_)

MicroscaleIoT::MicroscaleIoT(const char* server) : server_(server ? server : "iot.microscale.net") {}

void MicroscaleIoT::describe(const char* model, const char* role, const char* source) {
  model_.model = model ? model : "";
  model_.role = role ? role : "";
  model_.source = source ? source : "";
}

bool MicroscaleIoT::point(const char* metric, const char* channel) {
  std::string why;
  if (model_.addPoint(metric, channel, false, &why)) return true;
  warnOnce(why);
  return false;
}

bool MicroscaleIoT::command(const char* metric, CommandHandler handler, const char* channel) {
  std::string why;
  if (!model_.addPoint(metric, channel, true, &why)) {
    warnOnce(why);
    return false;
  }
  model_.setHandler((size_t)model_.findPoint(metric, channel), handler);
  return true;
}

// ---- key storage ----

bool MicroscaleIoT::looksLikeKey(const char* key) {
  if (!key || strncmp(key, "msk_", 4) != 0 || strlen(key) < 20 || strlen(key) > 120) return false;
  for (const char* p = key + 4; *p; p++)
    if (!isalnum((unsigned char)*p) && *p != '-' && *p != '_') return false;
  return true;
}

bool MicroscaleIoT::saveKey(const char* key) {
  String k = key ? String(key) : String();
  k.trim();  // a pasted key often carries a space or newline
  if (!looksLikeKey(k.c_str())) return false;
  Preferences p;
  if (!p.begin(NVS_NS, false)) return false;
  bool ok = p.putString(NVS_KEY, k) > 0;
  p.end();
  return ok;
}

String MicroscaleIoT::savedKey() {
  Preferences p;
  if (!p.begin(NVS_NS, true)) return String();
  String k = p.getString(NVS_KEY, "");
  p.end();
  return k;
}

void MicroscaleIoT::forgetKey() {
  Preferences p;
  if (p.begin(NVS_NS, false)) {
    p.remove(NVS_KEY);
    p.end();
  }
}

// ---- lifecycle ----

bool MicroscaleIoT::begin(const char* key) {
  String k = key ? String(key) : savedKey();
  k.trim();
  key_ = k.c_str();
  if (!inbox_) inbox_ = xQueueCreate(8, sizeof(Inbound*));
  brokerUri_ = "wss://" + server_ + "/mqtt";
  state_ = WAITING_FOR_WIFI;
  if (key_.empty()) {
    setState(NO_KEY);
    return false;
  }
  if (!looksLikeKey(key_.c_str())) {
    warnOnce("the saved device key is not a Microscale device key (they start msk_)");
    setState(KEY_REJECTED);
    retryAt_ = millis() + KEY_REJECTED_RETRY_MS;
    return false;
  }
  retryAt_ = millis();
  return true;
}

void MicroscaleIoT::tick() {
  if (state_ == NOT_STARTED) return;
  uint32_t now = millis();
  bool wifi = WiFi.status() == WL_CONNECTED;
  if (wifi && !clockStarted_) startClock();
  if (job_ && job_->done) finishTokenJob(now);
  handleEvents(now);
  dispatchInbox();

  if (state_ == ONLINE) {
    flush();
    // refresh the token before the broker drops us at its expiry
    if (!job_ && tokenRemaining(now) < (int32_t)std::max<uint32_t>(60000, std::min<uint32_t>(tokenTtl_ / 10, 600000)) &&
        (int32_t)(now - refreshAfter_) >= 0)
      startTokenJob();
    return;
  }
  if (client_) {  // a connection attempt is under way
    if (now - connectStartedAt_ > CONNECT_TIMEOUT_MS) {
      dropClient();
      setState(RETRYING);
      scheduleRetry(now);
    }
    return;
  }
  if (job_) return;
  if (key_.empty()) { setState(NO_KEY); return; }
  if (!wifi) {
    if (state_ != KEY_REJECTED) setState(WAITING_FOR_WIFI);
    return;
  }
  if ((int32_t)(now - retryAt_) < 0) return;
  if (token_.empty() || tokenRemaining(now) < 120000) {
    startTokenJob();
    setState(GETTING_TOKEN);
    return;
  }
  connect(now);
}

// ---- token: device key -> short-lived broker JWT, over HTTPS, off the loop task ----

void MicroscaleIoT::tokenTask(void* arg) {
  TokenJob* j = (TokenJob*)arg;
  esp_http_client_config_t c = {};
  c.url = j->url.c_str();
  c.method = HTTP_METHOD_POST;
  c.timeout_ms = 15000;
  c.crt_bundle_attach = esp_crt_bundle_attach;
  esp_http_client_handle_t h = esp_http_client_init(&c);
  std::string body = "{\"key\":\"" + j->key + "\"}";  // the key is url-safe: nothing to escape
  esp_http_client_set_header(h, "Content-Type", "application/json");
  if (h && esp_http_client_open(h, body.size()) == ESP_OK) {
    esp_http_client_write(h, body.data(), body.size());
    esp_http_client_fetch_headers(h);
    j->status = esp_http_client_get_status_code(h);
    std::string resp;
    char buf[256];
    int n;
    while ((n = esp_http_client_read(h, buf, sizeof buf)) > 0 && resp.size() < 4096) resp.append(buf, n);
    if (j->status == 200) {
      JsonDocument d;
      if (deserializeJson(d, resp) == DeserializationError::Ok && d["token"].is<const char*>()) {
        j->token = d["token"].as<const char*>();
        j->site = d["site"] | "";
        j->device = d["device"] | "";
        j->username = d["username"] | "";
        j->expiresIn = d["expires_in"] | 3600;
      } else {
        j->status = -2;
        j->error = "unreadable token response";
      }
    }
  } else {
    j->status = -1;
    j->error = "could not reach the token service";
  }
  if (h) {
    esp_http_client_close(h);
    esp_http_client_cleanup(h);
  }
  j->done = true;  // last touch of the job: the loop task owns it from here
  vTaskDelete(nullptr);
}

void MicroscaleIoT::startTokenJob() {
  job_ = new TokenJob();
  job_->url = "https://" + server_ + "/api/token";
  job_->key = key_;
  if (xTaskCreate(tokenTask, "msiot_token", 8192, job_, 1, nullptr) != pdPASS) {
    delete job_;
    job_ = nullptr;
    refreshAfter_ = millis() + 60000;
    scheduleRetry(millis());
  }
}

void MicroscaleIoT::finishTokenJob(uint32_t now) {
  TokenJob* j = job_;
  job_ = nullptr;
  if (j->status == 200 && !j->token.empty() && !j->site.empty() && !j->device.empty()) {
    token_ = j->token;
    username_ = j->username.empty() ? j->site + "." + j->device : j->username;
    model_.site = j->site;
    model_.device = j->device;
    willTopic_ = model_.base() + "/$online";
    uint32_t ttl = std::min<uint32_t>(j->expiresIn, 20UL * 86400UL);
    tokenTtl_ = ttl * 1000UL;
    tokenExpiresAt_ = now + tokenTtl_;
    if (state_ == ONLINE) {
      // planned refresh: a clean disconnect (no Last-Will) and straight back in
      dropClient();
      connect(now);
    } else {
      retryAt_ = now;
    }
  } else if (j->status == 401) {
    token_.clear();
    warnOnce("IoT core refused this device key (wrong, or revoked). Enter the key from your Forge project.");
    if (state_ == ONLINE) dropClient();
    setState(KEY_REJECTED);
    retryAt_ = now + KEY_REJECTED_RETRY_MS;
  } else {
    if (log_) Serial.printf("[iot] token: %s (HTTP %d)\n", j->error.c_str(), j->status);
    if (state_ == ONLINE) {
      refreshAfter_ = now + 60000;  // still connected on the old token: try again shortly
    } else {
      setState(RETRYING);
      scheduleRetry(now);
    }
  }
  delete j;
}

// ---- MQTT over WSS ----

void MicroscaleIoT::connect(uint32_t now) {
  esp_mqtt_client_config_t cfg = {};
  cfg.broker.address.uri = brokerUri_.c_str();
  cfg.broker.verification.crt_bundle_attach = esp_crt_bundle_attach;
  cfg.credentials.username = username_.c_str();
  cfg.credentials.client_id = username_.c_str();
  cfg.credentials.authentication.password = token_.c_str();
  cfg.session.last_will.topic = willTopic_.c_str();
  cfg.session.last_will.msg = "false";
  cfg.session.last_will.msg_len = 5;
  cfg.session.last_will.qos = 1;
  cfg.session.last_will.retain = 1;
  cfg.session.keepalive = 30;
  cfg.network.disable_auto_reconnect = true;  // tick() decides when, so it can renew the token first
  cfg.network.timeout_ms = 10000;
  cfg.buffer.size = 2048;
  esp_mqtt_client_handle_t c = esp_mqtt_client_init(&cfg);
  if (!c) {
    setState(RETRYING);
    scheduleRetry(now);
    return;
  }
  client_ = c;
  evConnected_ = evDisconnected_ = evAuthRefused_ = false;
  esp_mqtt_client_register_event(c, MQTT_EVENT_ANY, (esp_event_handler_t)onEvent, this);
  connectStartedAt_ = now;
  setState(CONNECTING);
  if (esp_mqtt_client_start(c) != ESP_OK) {
    dropClient();
    setState(RETRYING);
    scheduleRetry(now);
  }
}

void MicroscaleIoT::dropClient() {
  if (!client_) return;
  esp_mqtt_client_destroy(MQTT_CLIENT);  // stops the client task; a live session gets a clean DISCONNECT
  client_ = nullptr;
}

void MicroscaleIoT::scheduleRetry(uint32_t now) {
  backoff_ = backoff_ ? std::min<uint32_t>(backoff_ * 2, 300000) : 2000;
  retryAt_ = now + backoff_ + (esp_random() % 1000);
}

// Runs on the MQTT client's task: only set flags and queue messages; tick() does the work.
void MicroscaleIoT::onEvent(void* arg, const char*, int32_t id, void* data) {
  MicroscaleIoT* self = (MicroscaleIoT*)arg;
  esp_mqtt_event_handle_t e = (esp_mqtt_event_handle_t)data;
  switch (id) {
    case MQTT_EVENT_CONNECTED:
      self->evConnected_ = true;
      break;
    case MQTT_EVENT_DISCONNECTED:
      self->evDisconnected_ = true;
      break;
    case MQTT_EVENT_ERROR:
      if (e->error_handle && e->error_handle->error_type == MQTT_ERROR_TYPE_CONNECTION_REFUSED) {
        esp_mqtt_connect_return_code_t rc = e->error_handle->connect_return_code;
        if (rc == MQTT_CONNECTION_REFUSE_NOT_AUTHORIZED || rc == MQTT_CONNECTION_REFUSE_BAD_USERNAME)
          self->evAuthRefused_ = true;
        else
          self->evDisconnected_ = true;
      }
      break;
    case MQTT_EVENT_DATA:
      // commands are small; anything fragmented or oversized is not one of ours
      if (e->current_data_offset == 0 && e->data_len == e->total_data_len && e->topic_len > 0 &&
          e->topic_len < 200 && e->data_len < 512) {
        Inbound* m = new Inbound{std::string(e->topic, e->topic_len), std::string(e->data, e->data_len)};
        if (xQueueSend((QueueHandle_t)self->inbox_, &m, 0) != pdTRUE) delete m;
      }
      break;
    default:
      break;
  }
}

void MicroscaleIoT::handleEvents(uint32_t now) {
  if (evConnected_.exchange(false) && client_) {
    backoff_ = 0;
    setState(ONLINE);
    onConnected();
  }
  bool auth = evAuthRefused_.exchange(false);
  bool lost = evDisconnected_.exchange(false);
  if (!auth && !lost) return;
  if (!client_) return;  // already dropped (planned refresh)
  dropClient();
  if (auth) token_.clear();  // fetch a fresh token before the next try
  setState(RETRYING);
  scheduleRetry(now);
}

void MicroscaleIoT::onConnected() {
  iotcore::Outgoing meta{model_.base() + "/$meta", model_.descriptorJson(), true};
  send(meta, 1);
  iotcore::Outgoing on{willTopic_, "true", true};
  send(on, 1);
  for (size_t i = 0; i < model_.points.size(); i++)
    if (model_.points[i].command)
      esp_mqtt_client_subscribe_single(MQTT_CLIENT, (model_.topic(i) + "/cmd").c_str(), 1);
}

void MicroscaleIoT::dispatchInbox() {
  if (!inbox_) return;
  Inbound* m = nullptr;
  while (xQueueReceive((QueueHandle_t)inbox_, &m, 0) == pdTRUE) {
    iotcore::CommandResult r = model_.onMessage(m->topic, m->payload, epochMs(), millis(), online());
    if (online())
      for (const iotcore::Outgoing& a : r.publish) send(a, 1);
    delete m;
  }
}

void MicroscaleIoT::send(const iotcore::Outgoing& o, int qos) {
  if (!client_) return;
  esp_mqtt_client_enqueue(MQTT_CLIENT, o.topic.c_str(), o.payload.data(), (int)o.payload.size(), qos,
                          o.retain ? 1 : 0, true);
}

void MicroscaleIoT::flush() {
  int64_t now = epochMs();
  iotcore::Outgoing o;
  for (int n = 0; n < SENDS_PER_TICK; n++) {
    if (esp_mqtt_client_get_outbox_size(MQTT_CLIENT) > OUTBOX_LIMIT_BYTES) return;
    if (!model_.next(now, millis(), &o)) return;
    int id = esp_mqtt_client_enqueue(MQTT_CLIENT, o.topic.c_str(), o.payload.data(), (int)o.payload.size(),
                                     1, 1, true);
    if (id < 0) {
      model_.unpop(model_.last());
      return;
    }
  }
}

// ---- readings ----

bool MicroscaleIoT::record(const char* metric, const char* channel, const IotValue& v) {
  std::string why;
  if (model_.record(metric, channel, v, epochMs(), millis(), online(), &why)) return true;
  warnOnce(why);
  return false;
}

bool MicroscaleIoT::publish(const char* metric, double value, const char* channel) {
  return record(metric, channel, IotValue::number(value));
}
bool MicroscaleIoT::publish(const char* metric, bool value, const char* channel) {
  return record(metric, channel, IotValue::boolean(value));
}
bool MicroscaleIoT::publish(const char* metric, const char* value, const char* channel) {
  return record(metric, channel, IotValue::text(value));
}

// ---- time: real epoch ms, never 1970 ----

void MicroscaleIoT::startClock() {
  clockStarted_ = true;
  if (esp_sntp_enabled()) return;  // the sketch already runs NTP
  // configTzTime sets TZ; pass the sketch's own TZ back so local-time displays are unchanged
  const char* tz = getenv("TZ");
  static std::string keep;
  keep = tz && *tz ? tz : "UTC0";
  configTzTime(keep.c_str(), "pool.ntp.org", "time.google.com");
}

int64_t MicroscaleIoT::epochMs() const {
  struct timeval tv;
  gettimeofday(&tv, nullptr);
  if (tv.tv_sec < 1700000000) return 0;  // not set yet
  return (int64_t)tv.tv_sec * 1000 + tv.tv_usec / 1000;
}

// ---- status ----

const char* MicroscaleIoT::stateText() const {
  switch (state_) {
    case NOT_STARTED: return "IoT off";
    case NO_KEY: return "IoT: no key";
    case WAITING_FOR_WIFI: return "IoT: no Wi-Fi";
    case GETTING_TOKEN: return "IoT: signing in";
    case CONNECTING: return "IoT: connecting";
    case ONLINE: return "IoT: online";
    case RETRYING: return "IoT: retrying";
    case KEY_REJECTED: return "IoT: key refused";
  }
  return "IoT";
}

void MicroscaleIoT::setState(State s) {
  if (s == state_) return;
  state_ = s;
  if (log_) Serial.printf("[iot] %s\n", stateText());
}

void MicroscaleIoT::warnOnce(const std::string& msg) {
  for (const std::string& w : warned_)
    if (w == msg) return;
  if (warned_.size() < 16) warned_.push_back(msg);
  if (log_) Serial.printf("[iot] %s\n", msg.c_str());
}
