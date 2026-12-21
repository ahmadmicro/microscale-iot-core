// RadioLib 7 and 8 in one set of calls. RadioLib 8.0 takes frequencies and bandwidths as whole
// Hz (uint32_t) where 7 took MHz and kHz as floats, starts a radio from one ConfigLoRa_t, and
// renamed the packet-received callback. A float in MHz still compiles against 8 (868.1 becomes
// 868 Hz), so every radio call in this library and its examples goes through these, in Hz.
#pragma once
#include <RadioLib.h>

#ifndef RADIOLIB_VERSION_MAJOR
#error "MicroscaleLoRa needs RadioLib 7 or 8"
#endif

namespace mslora {

template <class Radio>
int16_t radioBegin(Radio& r, uint32_t hz, uint32_t bwHz, uint8_t sf, uint8_t cr, uint8_t syncWord,
                   int8_t dbm, uint16_t preamble) {
#if RADIOLIB_VERSION_MAJOR >= 8
  ConfigLoRa_t c;
  c.frequency = hz;
  c.bandwidth = bwHz;
  c.spreadingFactor = sf;
  c.codingRate = cr;
  c.syncWord = syncWord;
  c.power = dbm;
  c.preambleLength = preamble;
  return r.begin(c);
#else
  return r.begin(hz / 1e6f, bwHz / 1e3f, sf, cr, syncWord, dbm, preamble);
#endif
}

template <class Radio>
int16_t radioFrequency(Radio& r, uint32_t hz) {
#if RADIOLIB_VERSION_MAJOR >= 8
  return r.setFrequency(hz);
#else
  return r.setFrequency(hz / 1e6f);
#endif
}

template <class Radio>
int16_t radioBandwidth(Radio& r, uint32_t bwHz) {
#if RADIOLIB_VERSION_MAJOR >= 8
  return r.setBandwidth(bwHz);
#else
  return r.setBandwidth(bwHz / 1e3f);
#endif
}

// Called from the radio's interrupt when a packet has arrived (DIO1 on SX126x, DIO0 on SX127x).
template <class Radio>
void radioOnPacket(Radio& r, void (*fn)(void)) {
#if RADIOLIB_VERSION_MAJOR >= 8
  r.setIrqAction(fn);
#else
  r.setPacketReceivedAction(fn);
#endif
}

template <class Radio>
void radioClearOnPacket(Radio& r) {
#if RADIOLIB_VERSION_MAJOR >= 8
  r.clearIrqAction();
#else
  r.clearPacketReceivedAction();
#endif
}

}  // namespace mslora
