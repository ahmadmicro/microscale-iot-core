# The hub's Python programs: cloud link, scheduler, setup and the radio bridges.
# Build from the REPO ROOT (compose does): docker build -f deploy/hub/Dockerfile .
FROM python:3.11-slim
RUN pip install --no-cache-dir "paho-mqtt>=1.6,<2.0" "PyYAML>=6.0" "pyserial>=3.5" "websockets>=12" \
    "cryptography>=42"
WORKDIR /app
COPY sdk/ sdk/
COPY schema/ schema/
COPY adapters/ adapters/
COPY hub/ hub/
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "hub.cloud_link", "/config/run/link.yaml"]
