// Wi-Fi and the IoT core device key, both typed into the setup hotspot: no passwords or
// keys in the code. First boot opens a hotspot ("Forge-Setup-XXXX", password forge-setup);
// join it, pick your network, paste the device key from your Forge project, Save.
// Hold the button for 5 seconds to forget Wi-Fi and the key and open the hotspot again.
#include <WiFi.h>
#include <WiFiManager.h>     // tzapu/WiFiManager
#include <MicroscaleIoT.h>

#define PIN_BUTTON 0
#define PIN_RELAY  26

WiFiManager wm;
MicroscaleIoT iot;
WiFiManagerParameter keyField("iotkey", "IoT core device key (from your Forge project)", "", 80);
uint32_t lastReading = 0, pressedAt = 0;

void saveParams() {
  if (!MicroscaleIoT::saveKey(keyField.getValue())) {
    Serial.println("That is not a device key (they start msk_); IoT core stays off.");
    return;
  }
  iot.begin();   // picks up the key just saved
}

void setup() {
  Serial.begin(115200);
  pinMode(PIN_BUTTON, INPUT_PULLUP);
  pinMode(PIN_RELAY, OUTPUT);

  String saved = MicroscaleIoT::savedKey();
  keyField.setValue(saved.c_str(), 80);
  wm.addParameter(&keyField);
  wm.setSaveParamsCallback(saveParams);
  wm.setConfigPortalBlocking(false);
  wm.autoConnect("Forge-Setup", "forge-setup");

  iot.describe("forge.smart-switch", "load");
  iot.point("device.relay");
  iot.command("device.relay", [](const IotValue& want) {
    digitalWrite(PIN_RELAY, want.truthy() ? HIGH : LOW);
    return MicroscaleIoT::onOff(digitalRead(PIN_RELAY) == HIGH);
  });
  iot.begin();   // no key yet = state NO_KEY; the device still works locally
}

void loop() {
  wm.process();
  iot.tick();

  if (digitalRead(PIN_BUTTON) == LOW) {
    if (!pressedAt) pressedAt = millis();
    if (millis() - pressedAt > 5000) {
      MicroscaleIoT::forgetKey();
      wm.resetSettings();
      ESP.restart();
    }
  } else {
    pressedAt = 0;
  }

  if (millis() - lastReading >= 30000) {
    lastReading = millis();
    iot.publish("device.relay", MicroscaleIoT::onOff(digitalRead(PIN_RELAY) == HIGH).str.c_str());
    Serial.println(iot.stateText());
  }
}
