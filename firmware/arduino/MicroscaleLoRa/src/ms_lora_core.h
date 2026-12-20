// Microscale LoRa link: frames, keys, airtime and duty cycle (docs/lora-link.md).
// Portable C++ with no Arduino or radio code, so tests/test_lora_arduino.py can build it on a
// PC and check every byte against the hub's Python (sdk/iotcore/lora.py).
//
// Frame:  | 0x10|type | node id (4, LE) | seq (4, LE) | AES-CTR( flags | readings ) | MIC (4) |
// reading: metric id (1) | channel (1) | value float32 LE (4)
#pragma once
#include <stddef.h>
#include <stdint.h>

namespace mslora {

static const uint8_t VERSION = 1;
static const uint8_t UP = 0, DOWN = 1;
static const uint8_t HEADER = 9, MIC_LEN = 4, READING = 6;
static const uint8_t MAX_PAYLOAD = 51;
static const uint8_t MAX_READINGS = (MAX_PAYLOAD - HEADER - MIC_LEN - 1) / READING;  // 6
static const uint8_t F_LISTENING = 0x01;   // uplink: the node listens after this frame
static const uint8_t F_MORE = 0x01;        // downlink: more commands wait

struct Reading {
  uint8_t metric;
  uint8_t channel;
  float value;
};

// AES-128, encryption only (CTR and CMAC need nothing else).
void aes128_encrypt(const uint8_t key[16], const uint8_t in[16], uint8_t out[16]);
// RFC 4493 AES-CMAC (full 16-byte tag).
void aes_cmac(const uint8_t key[16], const uint8_t* msg, size_t len, uint8_t tag[16]);

struct Keys {
  uint8_t enc[16];
  uint8_t mic[16];
  // the two session keys from a node's root key, as the hub derives them
  void derive(const uint8_t root[16]);
};

// Build a frame into out (at least MAX_PAYLOAD bytes). Returns its length, 0 if too many readings.
size_t encode(uint8_t type, uint32_t node_id, uint32_t seq, const Keys& k,
              const Reading* readings, uint8_t n, uint8_t flags, uint8_t* out);

// Check and open a frame meant for node_id. Returns the number of readings (>= 0), or -1 when
// it is not a valid frame of this type for this node (wrong node, bad MIC, bad length).
int decode(const uint8_t* raw, size_t len, uint8_t type, uint32_t node_id, const Keys& k,
           uint32_t* seq, uint8_t* flags, Reading* readings, uint8_t max_readings);

// Semtech AN1200.13 time on air (explicit header, CRC on, CR 4/5, 8-symbol preamble), in ms.
uint32_t airtime_ms(uint8_t sf, uint32_t bw_hz, uint8_t payload_len);

// EU868 duty cycle for a frequency, in parts per thousand (10 = 1 %); 0 outside EU868.
uint16_t duty_per_mille(uint32_t freq_hz);

// How long a sub-band stays quiet after sending for airtime_ms: T * (1/d - 1).
uint32_t off_time_ms(uint32_t freq_hz, uint32_t airtime_ms);

}  // namespace mslora
