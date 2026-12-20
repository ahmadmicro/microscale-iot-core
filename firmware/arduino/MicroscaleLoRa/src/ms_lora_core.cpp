// Microscale LoRa link core (see ms_lora_core.h). AES-128 here is the plain byte-oriented
// FIPS-197 cipher, small enough for an ATmega; its S-box lives in flash on AVR.
#include "ms_lora_core.h"

#include <string.h>

#if defined(__AVR__)
#include <avr/pgmspace.h>
#define MS_FLASH PROGMEM
#define MS_SBOX(i) pgm_read_byte(&SBOX[(i)])
#else
#define MS_FLASH
#define MS_SBOX(i) SBOX[(i)]
#endif

namespace mslora {

static const uint8_t SBOX[256] MS_FLASH = {
  0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
  0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
  0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
  0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
  0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
  0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
  0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
  0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
  0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
  0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
  0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
  0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
  0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
  0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
  0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
  0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
};

static uint8_t xtime(uint8_t x) { return (uint8_t)((x << 1) ^ ((x & 0x80) ? 0x1b : 0x00)); }

void aes128_encrypt(const uint8_t key[16], const uint8_t in[16], uint8_t out[16]) {
  uint8_t s[16], rk[16];
  memcpy(rk, key, 16);
  for (int i = 0; i < 16; i++) s[i] = in[i] ^ rk[i];
  uint8_t rcon = 1;
  for (int round = 1; round <= 10; round++) {
    // next round key (expanded on the fly: 16 bytes of RAM instead of 176)
    uint8_t t0 = MS_SBOX(rk[13]) ^ rcon, t1 = MS_SBOX(rk[14]), t2 = MS_SBOX(rk[15]), t3 = MS_SBOX(rk[12]);
    rk[0] ^= t0; rk[1] ^= t1; rk[2] ^= t2; rk[3] ^= t3;
    for (int i = 4; i < 16; i++) rk[i] ^= rk[i - 4];
    rcon = xtime(rcon);
    // SubBytes + ShiftRows
    uint8_t t[16];
    for (int c = 0; c < 4; c++)
      for (int r = 0; r < 4; r++) t[4 * c + r] = MS_SBOX(s[4 * ((c + r) & 3) + r]);
    // MixColumns (not in the last round)
    if (round < 10) {
      for (int c = 0; c < 4; c++) {
        uint8_t* col = &t[4 * c];
        uint8_t a0 = col[0], a1 = col[1], a2 = col[2], a3 = col[3], all = a0 ^ a1 ^ a2 ^ a3;
        col[0] ^= all ^ xtime(a0 ^ a1);
        col[1] ^= all ^ xtime(a1 ^ a2);
        col[2] ^= all ^ xtime(a2 ^ a3);
        col[3] ^= all ^ xtime(a3 ^ a0);
      }
    }
    for (int i = 0; i < 16; i++) s[i] = t[i] ^ rk[i];
  }
  memcpy(out, s, 16);
}

static void shift_left(const uint8_t in[16], uint8_t out[16]) {
  uint8_t carry = 0;
  for (int i = 15; i >= 0; i--) {
    out[i] = (uint8_t)((in[i] << 1) | carry);
    carry = in[i] >> 7;
  }
}

void aes_cmac(const uint8_t key[16], const uint8_t* msg, size_t len, uint8_t tag[16]) {
  uint8_t l[16], k1[16], k2[16], zero[16] = {0};
  aes128_encrypt(key, zero, l);
  shift_left(l, k1);
  if (l[0] & 0x80) k1[15] ^= 0x87;
  shift_left(k1, k2);
  if (k1[0] & 0x80) k2[15] ^= 0x87;

  size_t blocks = (len + 15) / 16;
  bool whole = len > 0 && len % 16 == 0;
  if (blocks == 0) blocks = 1;
  uint8_t x[16] = {0}, y[16];
  for (size_t b = 0; b + 1 < blocks; b++) {
    for (int i = 0; i < 16; i++) y[i] = x[i] ^ msg[16 * b + i];
    aes128_encrypt(key, y, x);
  }
  uint8_t last[16] = {0};
  size_t off = 16 * (blocks - 1), rem = len - off;
  memcpy(last, msg + off, rem);
  if (whole) {
    for (int i = 0; i < 16; i++) last[i] ^= k1[i];
  } else {
    last[rem] = 0x80;
    for (int i = 0; i < 16; i++) last[i] ^= k2[i];
  }
  for (int i = 0; i < 16; i++) y[i] = x[i] ^ last[i];
  aes128_encrypt(key, y, tag);
}

void Keys::derive(const uint8_t root[16]) {
  uint8_t b[16] = {0};
  b[0] = 0x01;
  aes128_encrypt(root, b, enc);
  b[0] = 0x02;
  aes128_encrypt(root, b, mic);
}

static void put32(uint8_t* p, uint32_t v) {
  p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); p[2] = (uint8_t)(v >> 16); p[3] = (uint8_t)(v >> 24);
}
static uint32_t get32(const uint8_t* p) {
  return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

// LoRaWAN-style block: tag | 4 x 0 | dir | node id | seq | 0 | last
static void block(uint8_t tag, uint8_t dir, uint32_t node_id, uint32_t seq, uint8_t last, uint8_t b[16]) {
  memset(b, 0, 16);
  b[0] = tag;
  b[5] = dir;
  put32(b + 6, node_id);
  put32(b + 10, seq);
  b[15] = last;
}

static void ctr(const Keys& k, uint8_t dir, uint32_t node_id, uint32_t seq, uint8_t* data, size_t len) {
  uint8_t a[16], s[16];
  for (size_t i = 0; i * 16 < len; i++) {
    block(0x01, dir, node_id, seq, (uint8_t)(i + 1), a);
    aes128_encrypt(k.enc, a, s);
    for (size_t j = 0; j < 16 && 16 * i + j < len; j++) data[16 * i + j] ^= s[j];
  }
}

static void mic(const Keys& k, uint8_t dir, uint32_t node_id, uint32_t seq, const uint8_t* msg, size_t len,
                uint8_t out[MIC_LEN]) {
  uint8_t buf[16 + MAX_PAYLOAD], tag[16];
  block(0x49, dir, node_id, seq, (uint8_t)len, buf);
  memcpy(buf + 16, msg, len);
  aes_cmac(k.mic, buf, 16 + len, tag);
  memcpy(out, tag, MIC_LEN);
}

size_t encode(uint8_t type, uint32_t node_id, uint32_t seq, const Keys& k,
              const Reading* readings, uint8_t n, uint8_t flags, uint8_t* out) {
  if (n > MAX_READINGS) return 0;
  out[0] = (uint8_t)((VERSION << 4) | type);
  put32(out + 1, node_id);
  put32(out + 5, seq);
  uint8_t* p = out + HEADER;
  *p++ = flags;
  for (uint8_t i = 0; i < n; i++) {
    *p++ = readings[i].metric;
    *p++ = readings[i].channel;
    memcpy(p, &readings[i].value, 4);   // every MCU we build for is little-endian IEEE 754
    p += 4;
  }
  size_t body = (size_t)(p - out);
  ctr(k, type, node_id, seq, out + HEADER, body - HEADER);
  mic(k, type, node_id, seq, out, body, out + body);
  return body + MIC_LEN;
}

int decode(const uint8_t* raw, size_t len, uint8_t type, uint32_t node_id, const Keys& k,
           uint32_t* seq, uint8_t* flags, Reading* readings, uint8_t max_readings) {
  if (len < (size_t)(HEADER + 1 + MIC_LEN) || len > MAX_PAYLOAD) return -1;
  if (raw[0] != (uint8_t)((VERSION << 4) | type)) return -1;
  if (get32(raw + 1) != node_id) return -1;
  uint32_t s = get32(raw + 5);
  size_t body = len - MIC_LEN;
  uint8_t m[MIC_LEN];
  mic(k, type, node_id, s, raw, body, m);
  uint8_t diff = 0;
  for (int i = 0; i < MIC_LEN; i++) diff |= (uint8_t)(m[i] ^ raw[body + i]);
  if (diff) return -1;
  size_t plen = body - HEADER;
  if ((plen - 1) % READING) return -1;
  uint8_t plain[MAX_PAYLOAD];
  memcpy(plain, raw + HEADER, plen);
  ctr(k, type, node_id, s, plain, plen);
  int n = (int)((plen - 1) / READING);
  if (n > max_readings) n = max_readings;
  for (int i = 0; i < n; i++) {
    const uint8_t* r = plain + 1 + READING * i;
    readings[i].metric = r[0];
    readings[i].channel = r[1];
    memcpy(&readings[i].value, r + 2, 4);
  }
  *seq = s;
  *flags = plain[0];
  return n;
}

uint32_t airtime_ms(uint8_t sf, uint32_t bw_hz, uint8_t payload_len) {
  // in microseconds of symbol time to keep it integer: tsym = 2^sf / bw
  uint32_t tsym_us = (uint32_t)(((uint64_t)1000000 << sf) / bw_hz);
  int de = tsym_us > 16000 ? 1 : 0;
  int32_t num = 8 * payload_len - 4 * sf + 28 + 16;
  int32_t den = 4 * (sf - 2 * de);
  int32_t ceil_ = num > 0 ? (num + den - 1) / den : 0;
  uint32_t symbols = 8 + (uint32_t)ceil_ * 5;              // CR 4/5
  // preamble 8 + 4.25 = 12.25 symbols = 49/4 tsym, then the payload symbols
  uint64_t us = (uint64_t)tsym_us * 49 / 4 + (uint64_t)symbols * tsym_us;
  return (uint32_t)((us + 999) / 1000);
}

uint16_t duty_per_mille(uint32_t f) {
  if (f >= 868000000UL && f < 868600000UL) return 10;     // g1: 1 %
  if (f >= 869400000UL && f < 869650000UL) return 100;    // g3: 10 %
  if (f >= 869700000UL && f < 870000000UL) return 10;
  if (f >= 863000000UL && f < 870000000UL) return 1;      // the rest of 863-870: 0.1 %
  if (f >= 433050000UL && f < 434790000UL) return 100;    // 433 MHz SRD, at 10 mW
  return 0;
}

uint32_t off_time_ms(uint32_t freq_hz, uint32_t air_ms) {
  uint16_t d = duty_per_mille(freq_hz);
  if (d == 0) return 0xFFFFFFFFUL;                         // not a band we may use
  return (uint32_t)((uint64_t)air_ms * (1000 - d) / d);
}

}  // namespace mslora
