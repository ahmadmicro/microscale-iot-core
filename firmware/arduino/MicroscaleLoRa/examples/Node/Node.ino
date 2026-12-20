// A Microscale LoRa node: sends a temperature and a relay's state every 5 minutes, and switches
// the relay when the hub says so. ESP32-C3 + Ra-01SC (SX1262, 868 MHz) as wired below.
//
// On the hub, make the node its id and key:
//   python adapters/lora_bridge.py lora_bridge.yaml add-node --model forge-example --channels main,sensor,relay
// and paste the two lines it prints over the ones below.
#include <RadioLib.h>
#include <MicroscaleLoRa.h>

#define MS_LORA_NODE_ID 0x00000000UL                       // from add-node
#define MS_LORA_KEY { 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0 }   // from add-node
// channels: 0 = main, 1 = sensor, 2 = relay

const int PIN_NSS = 7, PIN_DIO1 = 3, PIN_RST = 2, PIN_BUSY = 4;   // Ra-01SC on the C3's SPI
const int PIN_RELAY = 10;
const uint32_t SEND_EVERY_MS = 5UL * 60UL * 1000UL;

SX1262 radio = new Module(PIN_NSS, PIN_DIO1, PIN_RST, PIN_BUSY);
MicroscaleLoRa<SX1262> node(radio);
const uint8_t KEY[16] = MS_LORA_KEY;
bool relayOn = false;

void apply(uint8_t metric, uint8_t channel, float value) {
  if (metric == MS_LORA_DEVICE_RELAY && channel == 2) {
    relayOn = value >= 0.5f;
    digitalWrite(PIN_RELAY, relayOn ? HIGH : LOW);
  }
}

void setup() {
  Serial.begin(115200);
  pinMode(PIN_RELAY, OUTPUT);
  int st = node.begin(MS_LORA_NODE_ID, KEY);
  if (st != 0) Serial.printf("LoRa radio did not start (%d): check the wiring\n", st);
  node.onCommand(apply);
}

void loop() {
  node.add(MS_LORA_ENVIRONMENT_TEMPERATURE, 1, temperatureRead());   // the C3's own sensor
  node.add(MS_LORA_DEVICE_RELAY, 2, relayOn ? 1 : 0);
  MsLoraResult r = node.send(true);
  Serial.printf("frame %lu: %d\n", (unsigned long)node.frameCounter(), (int)r);
  delay(max(SEND_EVERY_MS, node.minIntervalMs()));
}
