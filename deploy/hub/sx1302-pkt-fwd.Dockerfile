# The SX1302 packet forwarder (Semtech's sx1302_hal lora_pkt_fwd) for the hub's `lorawan` profiles
# (docs/lorawan.md). Built on the hub by `docker compose build` (it fetches the HAL from GitHub at
# that tag). The config and the entrypoint are mounted from config/lorawan/sx1302.
FROM debian:bookworm-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends build-essential git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ARG HAL_VERSION=V2.1.0
RUN git clone --depth 1 --branch ${HAL_VERSION} https://github.com/Lora-net/sx1302_hal.git /hal
WORKDIR /hal
RUN make

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends gpiod jq \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /hal/packet_forwarder/lora_pkt_fwd /hal/util_chip_id/chip_id /usr/local/bin/
ENTRYPOINT ["/bin/sh", "/etc/lora/entrypoint.sh"]
