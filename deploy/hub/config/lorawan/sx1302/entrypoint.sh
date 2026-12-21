#!/bin/sh
# The SX1302 packet forwarder on the hub (docs/lorawan.md). Environment, from .env (./hubctl setup):
#   LORAWAN_COM_TYPE   SPI (a Pi HAT) or USB (a CoreCell USB module)
#   LORAWAN_PORT       mounted as /dev/lorawan (an SPI device or the USB serial port)
#   LORAWAN_RESET_GPIO the HAT's SX1302 reset pin (SPI only; 17 on RAK and Seeed HATs)
#   LORAWAN_POWER_GPIO a power-enable pin (0 = none)
#   GPIO_CHIP          gpiochip0 (Pi 4; Pi 5 on recent kernels). NOT CHECKED on a Pi 5.
#   GATEWAY_EUI        empty: read from the concentrator with the HAL's chip_id
set -eu
COM=${LORAWAN_COM_TYPE:-SPI}
CHIP=${GPIO_CHIP:-gpiochip0}
if [ "$COM" = "SPI" ]; then
  if [ "${LORAWAN_POWER_GPIO:-0}" != "0" ]; then gpioset "$CHIP" "$LORAWAN_POWER_GPIO=1"; sleep 0.1; fi
  if [ "${LORAWAN_RESET_GPIO:-0}" != "0" ]; then
    gpioset "$CHIP" "$LORAWAN_RESET_GPIO=1"; sleep 0.1
    gpioset "$CHIP" "$LORAWAN_RESET_GPIO=0"; sleep 0.1
  fi
  ID_ARGS="-d /dev/lorawan"
else
  ID_ARGS="-u -d /dev/lorawan"
fi
EUI=${GATEWAY_EUI:-}
if [ -z "$EUI" ]; then
  # chip_id prints "concentrator EUI: 0x0016c001ff1a2b3c"
  EUI=$(chip_id $ID_ARGS 2>&1 | sed -n 's/.*concentrator EUI: *0x\([0-9a-fA-F]\{16\}\).*/\1/p' | head -n1)
fi
[ -n "$EUI" ] || { echo "could not read the concentrator's EUI: set gateway_eui in hub.yaml"; exit 1; }
echo "gateway EUI $EUI ($COM)"
mkdir -p /run/lora
jq --arg com "$COM" --arg eui "$EUI" \
   '.SX130x_conf.com_type=$com | .SX130x_conf.com_path="/dev/lorawan" | .gateway_conf.gateway_ID=$eui' \
   /etc/lora/global_conf.eu868.json > /run/lora/global_conf.json
cd /run/lora
exec lora_pkt_fwd -c /run/lora/global_conf.json
