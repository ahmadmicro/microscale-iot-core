// Host build of the LoRa core for tests/test_lora_arduino.py: prints what the firmware would
// put on air, so the test can compare it with the hub's Python byte for byte.
//   c++ -std=c++17 -I../src host_test.cpp ../src/ms_lora_core.cpp -o host_test
//   ./host_test <downlink hex made by the hub>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "ms_lora_core.h"

using namespace mslora;

static void hex(const char* label, const uint8_t* b, size_t n) {
  printf("%s ", label);
  for (size_t i = 0; i < n; i++) printf("%02x", b[i]);
  printf("\n");
}

static size_t unhex(const char* s, uint8_t* out) {
  size_t n = strlen(s) / 2;
  for (size_t i = 0; i < n; i++) {
    unsigned v;
    sscanf(s + 2 * i, "%2x", &v);
    out[i] = (uint8_t)v;
  }
  return n;
}

int main(int argc, char** argv) {
  // FIPS-197 appendix C.1
  uint8_t k[16], pt[16], ct[16];
  for (int i = 0; i < 16; i++) { k[i] = (uint8_t)i; pt[i] = (uint8_t)(i * 0x11); }
  aes128_encrypt(k, pt, ct);
  hex("fips197", ct, 16);

  // RFC 4493 examples 1-4
  uint8_t rk[16];
  unhex("2b7e151628aed2a6abf7158809cf4f3c", rk);
  uint8_t m[64];
  unhex("6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e51"
        "30c81c46a35ce411e5fbc1191a0a52eff69f2445df4f9b17ad2b417be66c3710", m);
  size_t lens[] = {0, 16, 40, 64};
  for (size_t len : lens) {
    uint8_t tag[16];
    aes_cmac(rk, m, len, tag);
    char label[16];
    snprintf(label, sizeof label, "cmac%zu", len);
    hex(label, tag, 16);
  }

  // an uplink, as the node sends it
  uint8_t root[16];
  for (int i = 0; i < 16; i++) root[i] = (uint8_t)i;
  Keys keys;
  keys.derive(root);
  Reading up[2] = {{44, 1, 21.5f}, {69, 2, 1.0f}};
  uint8_t frame[MAX_PAYLOAD];
  size_t n = encode(UP, 0x1A2B3C4DUL, 7, keys, up, 2, F_LISTENING, frame);
  hex("uplink", frame, n);

  // a downlink from the hub
  if (argc > 1) {
    uint8_t raw[MAX_PAYLOAD + 8];
    size_t len = unhex(argv[1], raw);
    uint32_t seq;
    uint8_t flags;
    Reading r[MAX_READINGS];
    int got = decode(raw, len, DOWN, 0x1A2B3C4DUL, keys, &seq, &flags, r, MAX_READINGS);
    printf("downlink %d seq %u flags %u", got, (unsigned)seq, flags);
    for (int i = 0; i < got; i++) printf(" %u/%u/%g", r[i].metric, r[i].channel, (double)r[i].value);
    printf("\n");
    raw[len - 1] ^= 1;   // one changed bit must be refused
    printf("tampered %d\n", decode(raw, len, DOWN, 0x1A2B3C4DUL, keys, &seq, &flags, r, MAX_READINGS));
  }

  printf("airtime %u %u %u\n", airtime_ms(7, 125000, 20), airtime_ms(12, 125000, 64), airtime_ms(9, 125000, 34));
  printf("offtime %u %u %u\n", off_time_ms(868100000UL, 247), off_time_ms(869525000UL, 247),
         off_time_ms(915000000UL, 247) == 0xFFFFFFFFUL ? 1u : 0u);
  return 0;
}
