# The state and the config live in /data, so a new version keeps them.
FROM python:3.13-slim
COPY . /src
RUN pip install --no-cache-dir "/src[ocpp]" && rm -rf /src \
 && useradd --uid 1000 --create-home offpeakev && mkdir /data && chown offpeakev /data
USER offpeakev
# "~" in the settings is /data, whichever user number it runs as
ENV HOME=/data OFFPEAKEV_CONFIG=/data/config.toml
VOLUME /data
EXPOSE 8321
# Only whether it runs. A warning about your car is no reason to restart it
HEALTHCHECK --interval=5m --start-period=2m CMD ["offpeakev", "status", "--check", "--alive", "--max-age", "900"]
ENTRYPOINT ["offpeakev"]
CMD ["run"]
