ARG BUILD_FROM
FROM $BUILD_FROM

RUN pip3 install --no-cache-dir "paho-mqtt>=1.6,<2.0" "PyYAML>=6.0" "websockets>=12"

# app/ is filled by deploy/ha-addon/build.sh from the repo: the SDK, the bridge, the schema.
COPY app/ /app/
WORKDIR /app
CMD ["python3", "-u", "adapters/home_assistant_bridge.py", "--addon", "/data/options.json"]
