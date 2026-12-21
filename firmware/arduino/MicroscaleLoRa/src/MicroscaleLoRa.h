// Microscale LoRa link, node side (docs/lora-node.md). Works with any RadioLib LoRa radio
// (SX1262 on the Ra-01SC, SX1278 on the Ra-01) and any board RadioLib runs on.
//
//   #include <RadioLib.h>
//   #include <MicroscaleLoRa.h>
//   SX1262 radio = new Module(CS, DIO1, RST, BUSY);
//   MicroscaleLoRa<SX1262> node(radio);
//   const uint8_t KEY[16] = MS_LORA_KEY;
//
//   void setup() { node.begin(MS_LORA_NODE_ID, KEY); node.onCommand(apply); }
//   void loop() {
//     node.add(MS_LORA_ENVIRONMENT_TEMPERATURE, 1, readTemp());
//     node.add(MS_LORA_DEVICE_RELAY, 2, relayOn ? 1 : 0);
//     node.send(true);                  // true: listen for commands after this frame
//     delay(node.minIntervalMs());      // or deep-sleep at least this long
//   }
//
// The frame counter is kept in flash (Preferences on ESP32, EEPROM on AVR), written once per
// MSLORA_SEQ_STEP frames, so the hub never sees a counter go backwards after a reset.
#pragma once
#include <Arduino.h>

#include "ms_lora_core.h"
#include "ms_lora_ids.h"
#include "ms_lora_radio.h"

#if defined(ESP32)
#include <Preferences.h>
#elif defined(__AVR__)
#include <EEPROM.h>
#ifndef MSLORA_EEPROM_ADDR
#define MSLORA_EEPROM_ADDR 0      // 8 bytes: frame counter reserve + last downlink counter
#endif
#endif

#if defined(ESP32)
#define MSLORA_ISR IRAM_ATTR
#else
#define MSLORA_ISR
#endif

#ifndef MSLORA_SEQ_STEP
#define MSLORA_SEQ_STEP 64
#endif

// Europe's bands (docs/radios.md, "Frequency: Europe's rules"). 868 MHz for everything we make;
// #define MSLORA_BAND 433 before the include for a 433 MHz radio (Ra-01), which may only send 10 mW.
#ifndef MSLORA_BAND
#define MSLORA_BAND 868
#endif
#if MSLORA_BAND == 433
#define MSLORA_UPLINK_HZ 433175000UL
#define MSLORA_DOWNLINK_HZ 434665000UL
#define MSLORA_POWER_DBM 10       // 10 mW e.r.p.: the 433 MHz limit
#elif MSLORA_BAND == 868
#define MSLORA_UPLINK_HZ 868100000UL
#define MSLORA_DOWNLINK_HZ 869525000UL
#define MSLORA_POWER_DBM 14       // 25 mW e.r.p. with an antenna of 2 dBi or less
#else
#error "MSLORA_BAND must be 868 or 433"
#endif
// in Hz, so they mean the same to RadioLib 7 and 8 (ms_lora_radio.h); the MHz forms are for reading
#define MSLORA_UPLINK_MHZ (MSLORA_UPLINK_HZ / 1e6)
#define MSLORA_DOWNLINK_MHZ (MSLORA_DOWNLINK_HZ / 1e6)
#define MSLORA_BW_HZ 125000UL
#define MSLORA_SF 9
#define MSLORA_CR 5               // 4/5
#define MSLORA_SYNC_WORD 0x12     // private network, not LoRaWAN's 0x34
#define MSLORA_PREAMBLE 8
#define MSLORA_RX_DELAY_MS 1000

enum MsLoraResult {
  MSLORA_SENT = 0,          // sent; no command came back
  MSLORA_SENT_GOT_COMMANDS, // sent, and the hub's commands were applied
  MSLORA_TOO_SOON,          // the duty cycle says wait (minIntervalMs)
  MSLORA_RADIO_ERROR,
};

typedef void (*MsLoraCommandFn)(uint8_t metric, uint8_t channel, float value);

template <class Radio>
class MicroscaleLoRa {
 public:
  explicit MicroscaleLoRa(Radio& radio) : radio_(radio) {}

  // Starts the radio on the uplink channel. Returns RadioLib's status (0 = ok).
  int begin(uint32_t nodeId, const uint8_t key[16]) {
    nodeId_ = nodeId;
    keys_.derive(key);
    loadCounters();
    return mslora::radioBegin(radio_, MSLORA_UPLINK_HZ, MSLORA_BW_HZ, MSLORA_SF, MSLORA_CR, MSLORA_SYNC_WORD,
                              MSLORA_POWER_DBM, MSLORA_PREAMBLE);
  }

  void onCommand(MsLoraCommandFn fn) { onCommand_ = fn; }

  // Queue a reading for the next frame (at most 6; the oldest is kept when full).
  bool add(uint8_t metric, uint8_t channel, float value) {
    if (n_ >= mslora::MAX_READINGS) return false;
    pending_[n_++] = {metric, channel, value};
    return true;
  }

  // Send the queued readings. listen = open the receive window for commands afterwards.
  MsLoraResult send(bool listen = true) {
    uint32_t now = millis();
    if (sentOnce_ && (int32_t)(now - freeAt_) < 0) return MSLORA_TOO_SOON;
    uint8_t frame[mslora::MAX_PAYLOAD];
    nextSeq();
    size_t len = mslora::encode(mslora::UP, nodeId_, seq_, keys_, pending_, n_,
                                listen ? mslora::F_LISTENING : 0, frame);
    lastAirMs_ = mslora::airtime_ms(MSLORA_SF, MSLORA_BW_HZ, (uint8_t)len);
    int st = radio_.transmit(frame, len);
    uint32_t done = millis();
    sentOnce_ = true;
    freeAt_ = done + mslora::off_time_ms(MSLORA_UPLINK_HZ, lastAirMs_);
    n_ = 0;
    if (st != 0) return MSLORA_RADIO_ERROR;
    if (!listen) return MSLORA_SENT;
    return receiveWindow(done) ? MSLORA_SENT_GOT_COMMANDS : MSLORA_SENT;
  }

  // The shortest wait before the next frame of this size is allowed (1 % duty cycle).
  uint32_t minIntervalMs(uint8_t readings = mslora::MAX_READINGS) const {
    uint8_t len = mslora::HEADER + 1 + mslora::READING * readings + mslora::MIC_LEN;
    uint32_t air = mslora::airtime_ms(MSLORA_SF, MSLORA_BW_HZ, len);
    return air + mslora::off_time_ms(MSLORA_UPLINK_HZ, air);
  }

  uint32_t frameCounter() const { return seq_; }

 private:
  bool receiveWindow(uint32_t txDone) {
    mslora::radioFrequency(radio_, MSLORA_DOWNLINK_HZ);
    // listen from a little before the hub sends until its longest frame could have ended
    while ((int32_t)(millis() - (txDone + MSLORA_RX_DELAY_MS - 50)) < 0) delay(1);
    uint32_t until = txDone + MSLORA_RX_DELAY_MS + mslora::airtime_ms(MSLORA_SF, MSLORA_BW_HZ, mslora::MAX_PAYLOAD) + 100;
    bool got = false;
    flag_ = false;
    self_ = this;
    mslora::radioOnPacket(radio_, onPacket);
    radio_.startReceive();
    while ((int32_t)(millis() - until) < 0 && !flag_) delay(1);
    if (flag_) {
      uint8_t raw[mslora::MAX_PAYLOAD + 8];
      size_t len = radio_.getPacketLength();
      if (len <= sizeof raw && radio_.readData(raw, len) == 0) {
        uint32_t seq;
        uint8_t flags;
        mslora::Reading cmds[mslora::MAX_READINGS];
        int n = mslora::decode(raw, len, mslora::DOWN, nodeId_, keys_, &seq, &flags, cmds, mslora::MAX_READINGS);
        if (n >= 0 && seq > downSeq_) {           // a replayed downlink is ignored
          downSeq_ = seq;
          saveCounters();
          for (int i = 0; i < n; i++)
            if (onCommand_) onCommand_(cmds[i].metric, cmds[i].channel, cmds[i].value);
          got = n > 0;
        }
      }
    }
    radio_.standby();
    mslora::radioClearOnPacket(radio_);
    mslora::radioFrequency(radio_, MSLORA_UPLINK_HZ);
    return got;
  }

  static void MSLORA_ISR onPacket() {
    if (self_) self_->flag_ = true;
  }

  void nextSeq() {
    seq_++;
    if (seq_ >= reserved_) {               // claim the next block before using it
      reserved_ = seq_ + MSLORA_SEQ_STEP;
      saveCounters();
    }
  }

  void loadCounters() {
    uint32_t r = 0, d = 0;
#if defined(ESP32)
    Preferences p;
    p.begin("mslora", true);
    r = p.getULong("seq", 0);
    d = p.getULong("down", 0);
    p.end();
#elif defined(__AVR__)
    EEPROM.get(MSLORA_EEPROM_ADDR, r);
    EEPROM.get(MSLORA_EEPROM_ADDR + 4, d);
    if (r == 0xFFFFFFFFUL) r = 0;            // a fresh EEPROM
    if (d == 0xFFFFFFFFUL) d = 0;
#endif
    seq_ = r;                                // everything below the old reserve may have been sent
    reserved_ = r;                           // so the first frame claims a new block
    downSeq_ = d;
  }

  void saveCounters() {
#if defined(ESP32)
    Preferences p;
    p.begin("mslora", false);
    p.putULong("seq", reserved_);
    p.putULong("down", downSeq_);
    p.end();
#elif defined(__AVR__)
    EEPROM.put(MSLORA_EEPROM_ADDR, reserved_);
    EEPROM.put(MSLORA_EEPROM_ADDR + 4, downSeq_);
#endif
  }

  Radio& radio_;
  uint32_t nodeId_ = 0, seq_ = 0, reserved_ = 0, downSeq_ = 0;
  uint32_t freeAt_ = 0, lastAirMs_ = 0;
  bool sentOnce_ = false;
  mslora::Keys keys_;
  mslora::Reading pending_[mslora::MAX_READINGS];
  uint8_t n_ = 0;
  MsLoraCommandFn onCommand_ = nullptr;
  volatile bool flag_ = false;
  static MicroscaleLoRa* self_;
};

template <class Radio>
MicroscaleLoRa<Radio>* MicroscaleLoRa<Radio>::self_ = nullptr;
