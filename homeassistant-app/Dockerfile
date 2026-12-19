# Built from the top folder of the repository: docker build -f homeassistant-app/Dockerfile .
FROM python:3.13-slim
ARG BUILD_VERSION=dev
LABEL io.hass.type="app" io.hass.arch="aarch64|amd64" io.hass.version="${BUILD_VERSION}" \
      org.opencontainers.image.source="https://github.com/tuskalra/offpeakev" \
      org.opencontainers.image.licenses="MIT"
COPY . /src
RUN pip install --no-cache-dir "/src[ha-app]" && rm -rf /src
HEALTHCHECK --interval=5m --start-period=15m CMD ["python", "-m", "offpeakev.ha_app", "--health"]
# Starts as root to read the settings, then continues as nobody
CMD ["python", "-m", "offpeakev.ha_app"]
