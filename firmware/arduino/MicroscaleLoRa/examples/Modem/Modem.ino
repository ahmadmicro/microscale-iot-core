// The hub's LoRa modem: an ESP32 + SX1262 on USB serial for adapters/lora_bridge.py. It knows
// no keys and decides nothing: it passes every frame it hears up, and sends a downlink at the
// exact time the bridge asks for (the node's receive window). One JSON object per line.
//
//   modem -> hub  {"rx":"<hex>","rssi":-87.0,"snr":7.5,"t":<µs>}   {"txd":<µs>}   {"err":"..."}
//   hub -> modem  {"cfg":{"f":868100000,"sf":9,"bw":125000,"sw":18}}
//                 {"tx":"<hex>","f":869525000,"sf":9,"bw":125000,"p":14,"at":<µs>}
//
// Times are this board's esp_timer clock, so the bridge only ever adds to a time it was given.
#include <ArduinoJson.h>
#include <RadioLib.h>
#include <ms_lora_radio.h>                           // RadioLib 7 and 8, in Hz (MicroscaleLoRa)

const int PIN_NSS = 7, PIN_DIO1 = 3, PIN_RST = 2, PIN_BUSY = 4;

SX1262 radio = new Module(PIN_NSS, PIN_DIO1, PIN_RST, PIN_BUSY);

struct Params { uint32_t hz = 868100000UL; uint32_t bwHz = 125000UL; uint8_t sf = 9; uint8_t sw = 0x12; } rx;
volatile bool received = false;
volatile int64_t receivedAt = 0;

struct Tx { bool waiting = false; uint8_t data[64]; size_t len = 0; uint32_t hz = 869525000UL; uint8_t sf = 9; uint32_t bwHz = 125000UL; int8_t dbm = 14; int64_t at = 0; } tx;

void IRAM_ATTR onPacket() {
  receivedAt = esp_timer_get_time();
  received = true;
}

void listen() {
  mslora::radioFrequency(radio, rx.hz);
  radio.setSpreadingFactor(rx.sf);
  mslora::radioBandwidth(radio, rx.bwHz);
  radio.startReceive();
}

void report(const char* key, const char* value) {
  JsonDocument d;
  d[key] = value;
  serializeJson(d, Serial);
  Serial.println();
}

void setup() {
  Serial.begin(115200);
  int st = mslora::radioBegin(radio, rx.hz, rx.bwHz, rx.sf, 5, rx.sw, 14, 8);
  if (st != 0) {
    report("err", "radio did not start: check the wiring");
  }
  mslora::radioOnPacket(radio, onPacket);
  listen();
}

void handleLine(const String& line) {
  JsonDocument d;
  if (deserializeJson(d, line)) return;
  if (d["hello"].is<int>()) {                         // the hub's setup asking what is on this port
    JsonDocument r;
    r["modem"] = "microscale-lora";
    r["v"] = 1;
    serializeJson(r, Serial);
    Serial.println();
  } else if (d["cfg"].is<JsonObject>()) {
    rx.hz = d["cfg"]["f"] | 868100000UL;
    rx.sf = d["cfg"]["sf"] | 9;
    rx.bwHz = d["cfg"]["bw"] | 125000UL;
    rx.sw = d["cfg"]["sw"] | 0x12;
    radio.setSyncWord(rx.sw);
    listen();
  } else if (d["tx"].is<const char*>()) {
    const char* hex = d["tx"];
    size_t n = strlen(hex) / 2;
    if (n > sizeof tx.data) { report("err", "frame too long"); return; }
    for (size_t i = 0; i < n; i++) sscanf(hex + 2 * i, "%2hhx", &tx.data[i]);
    tx.len = n;
    tx.hz = d["f"] | 869525000UL;
    tx.sf = d["sf"] | 9;
    tx.bwHz = d["bw"] | 125000UL;
    tx.dbm = d["p"] | 14;
    tx.at = d["at"].as<int64_t>();
    tx.waiting = true;
  }
}

void loop() {
  static String line;
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n') { handleLine(line); line = ""; }
    else if (line.length() < 300) line += c;
  }

  if (received) {
    received = false;
    uint8_t buf[256];
    size_t len = radio.getPacketLength();
    if (len <= sizeof buf && radio.readData(buf, len) == 0) {
      char hex[2 * sizeof buf + 1];
      for (size_t i = 0; i < len; i++) sprintf(hex + 2 * i, "%02x", buf[i]);
      JsonDocument d;
      d["rx"] = hex;
      d["rssi"] = radio.getRSSI();
      d["snr"] = radio.getSNR();
      d["t"] = receivedAt;
      serializeJson(d, Serial);
      Serial.println();
    }
    radio.startReceive();
  }

  if (tx.waiting) {
    int64_t now = esp_timer_get_time();
    if (now > tx.at + 20000) {                       // the node has stopped listening
      tx.waiting = false;
      report("err", "downlink too late for the receive window");
    } else if (now >= tx.at - 2000) {                // switching the radio takes ~1-2 ms
      tx.waiting = false;
      radio.standby();
      mslora::radioFrequency(radio, tx.hz);
      radio.setSpreadingFactor(tx.sf);
      mslora::radioBandwidth(radio, tx.bwHz);
      radio.setOutputPower(tx.dbm);
      while (esp_timer_get_time() < tx.at) {}
      int st = radio.transmit(tx.data, tx.len);
      if (st == 0) {
        JsonDocument d;
        d["txd"] = tx.at;
        serializeJson(d, Serial);
        Serial.println();
      } else {
        report("err", "downlink failed in the radio");
      }
      radio.setOutputPower(14);
      listen();
    }
  }
}
