// MicroscaleIoT - put an ESP32 product on Microscale IoT core (iot.microscale.net).
//
//   MicroscaleIoT iot;
//   void setup() {
//     ...join Wi-Fi however you like (WiFiManager, WiFi.begin)...
//     iot.describe("forge.battery-monitor", "meter");
//     iot.point("battery.voltage", "battery");
//     iot.command("device.relay", [](const IotValue& want) {
//       digitalWrite(PIN_RELAY, want.truthy());
//       return MicroscaleIoT::onOff(digitalRead(PIN_RELAY));   // the REAL state, not the request
//     });
//     iot.begin();                       // the device key saved with MicroscaleIoT::saveKey()
//   }
//   void loop() {
//     iot.tick();                        // never blocks
//     iot.publish("battery.voltage", volts, "battery");
//   }
//
// The device holds one long-lived device key (msk_...) and trades it over HTTPS for a
// short-lived broker token, then speaks MQTT over secure WebSocket on port 443 (the only
// port the hosted broker opens). Readings follow the canonical contract: retained, QoS 1,
// per-point seq, $meta + $online with a Last-Will, offline readings replayed as q:"stale",
// and commands answered with the state the hardware actually reached.
#pragma once

#if !defined(ESP32)
#error "MicroscaleIoT needs an ESP32-family board (ESP32, ESP32-S3, ESP32-C3). Other boards can publish through an edge gateway."
#endif

#include <Arduino.h>

#include <atomic>
#include <string>
#include <vector>

#include "iotcore_model.h"

using IotValue = iotcore::Value;

class MicroscaleIoT {
 public:
  enum State {
    NOT_STARTED,       // begin() not called
    NO_KEY,            // no device key saved yet: the setup page needs one
    WAITING_FOR_WIFI,
    GETTING_TOKEN,     // trading the device key for a broker token
    CONNECTING,
    ONLINE,
    RETRYING,          // lost or failed; trying again after a back-off
    KEY_REJECTED,      // the server refused the key (wrong, or revoked); retries every 10 min
  };
  using CommandHandler = std::function<IotValue(const IotValue& requested)>;

  explicit MicroscaleIoT(const char* server = "iot.microscale.net");

  // What this device is, for its $meta descriptor. role: load|source|storage|meter|gateway.
  // source: grid|generator|solar|battery|unknown (carbon tag on energy readings).
  void describe(const char* model, const char* role = nullptr, const char* source = nullptr);
  // Declare every point before begin(); publish() refuses undeclared ones so $meta stays true.
  bool point(const char* metric, const char* channel = "main");
  // A writable point. The handler applies the request and returns the resulting state.
  bool command(const char* metric, CommandHandler handler, const char* channel = "main");
  void setBufferSize(size_t readings) { model_.bufferMax = readings; }  // default 200
  void setLogging(bool on) { log_ = on; }

  // Start (non-blocking). key = nullptr uses the key saved in flash.
  bool begin(const char* key = nullptr);
  // Call every loop(). Connects, reconnects, refreshes the token, sends, handles commands.
  void tick();

  bool publish(const char* metric, double value, const char* channel = "main");
  bool publish(const char* metric, float value, const char* channel = "main") { return publish(metric, (double)value, channel); }
  bool publish(const char* metric, int value, const char* channel = "main") { return publish(metric, (double)value, channel); }
  bool publish(const char* metric, long value, const char* channel = "main") { return publish(metric, (double)value, channel); }
  bool publish(const char* metric, long long value, const char* channel = "main") { return publish(metric, (double)value, channel); }
  bool publish(const char* metric, unsigned int value, const char* channel = "main") { return publish(metric, (double)value, channel); }
  bool publish(const char* metric, unsigned long value, const char* channel = "main") { return publish(metric, (double)value, channel); }
  bool publish(const char* metric, bool value, const char* channel = "main");
  bool publish(const char* metric, const char* value, const char* channel = "main");
  bool publish(const char* metric, const String& value, const char* channel = "main") { return publish(metric, value.c_str(), channel); }

  State state() const { return state_; }
  const char* stateText() const;      // short, for a status line or display
  bool online() const { return state_ == ONLINE; }
  String site() const { return model_.site.c_str(); }
  String deviceId() const { return model_.device.c_str(); }
  uint32_t dropped() const { return model_.dropped; }   // readings lost to a full buffer

  // The device key lives in flash (NVS), so it survives power cuts. A setup page saves it;
  // a factory reset forgets it.
  static bool saveKey(const char* key);
  static String savedKey();
  static void forgetKey();
  static bool looksLikeKey(const char* key);   // msk_ followed by url-safe characters

  static IotValue onOff(bool on) { return IotValue::text(on ? "on" : "off"); }

 private:
  struct TokenJob;
  struct Inbound;

  iotcore::Model model_;
  std::string server_, key_, token_, username_, brokerUri_, willTopic_;
  void* client_ = nullptr;           // esp_mqtt_client_handle_t
  void* inbox_ = nullptr;            // QueueHandle_t of Inbound*
  TokenJob* job_ = nullptr;
  State state_ = NOT_STARTED;
  uint32_t retryAt_ = 0, backoff_ = 0, connectStartedAt_ = 0;
  uint32_t tokenExpiresAt_ = 0, tokenTtl_ = 0, refreshAfter_ = 0;
  bool clockStarted_ = false, log_ = true;
  std::vector<std::string> warned_;
  std::atomic<bool> evConnected_{false}, evDisconnected_{false}, evAuthRefused_{false};

  static void onEvent(void* self, const char* base, int32_t id, void* data);
  static void tokenTask(void* job);
  void startClock();
  int64_t epochMs() const;
  int32_t tokenRemaining(uint32_t now) const { return (int32_t)(tokenExpiresAt_ - now); }
  void startTokenJob();
  void finishTokenJob(uint32_t now);
  void connect(uint32_t now);
  void dropClient();
  void scheduleRetry(uint32_t now);
  void handleEvents(uint32_t now);
  void onConnected();
  void dispatchInbox();
  void flush();
  void send(const iotcore::Outgoing& o, int qos);
  bool record(const char* metric, const char* channel, const IotValue& v);
  void setState(State s);
  void warnOnce(const std::string& msg);
};
