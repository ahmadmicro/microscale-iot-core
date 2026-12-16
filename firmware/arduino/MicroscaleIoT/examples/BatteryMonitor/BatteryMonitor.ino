// A battery monitor on IoT core: voltage, current and power from an INA226, and a relay
// that can be switched from the dashboard. Fill in your Wi-Fi and the device key from your
// Forge project, then upload.
#include <WiFi.h>
#include <MicroscaleIoT.h>

#define WIFI_SSID   "your-network"
#define WIFI_PASS   "your-password"
#define DEVICE_KEY  "msk_paste-your-device-key-here"
#define PIN_RELAY   26

MicroscaleIoT iot;
uint32_t lastReading = 0;

// stand-ins for your sensor code
float readVolts() { return 12.6; }
float readAmps()  { return -1.2; }   // + = charging

void setup() {
  Serial.begin(115200);
  pinMode(PIN_RELAY, OUTPUT);
  WiFi.begin(WIFI_SSID, WIFI_PASS);   // no waiting: iot.tick() connects when Wi-Fi is up

  iot.describe("forge.battery-monitor", "meter", "battery");
  iot.point("battery.voltage", "battery");
  iot.point("battery.current", "battery");
  iot.point("battery.power", "battery");
  iot.command("device.relay", [](const IotValue& want) {
    digitalWrite(PIN_RELAY, want.truthy() ? HIGH : LOW);
    return MicroscaleIoT::onOff(digitalRead(PIN_RELAY) == HIGH);   // what the pin really is
  });
  iot.begin(DEVICE_KEY);
}

void loop() {
  iot.tick();
  if (millis() - lastReading >= 10000) {
    lastReading = millis();
    float v = readVolts(), a = readAmps();
    iot.publish("battery.voltage", v, "battery");
    iot.publish("battery.current", a, "battery");
    iot.publish("battery.power", v * a, "battery");
  }
}
