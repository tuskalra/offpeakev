# The state and the config live in /data, so a new version keeps them.
FROM python:3.13-slim
COPY . /src
RUN pip install --no-cache-dir "/src[ocpp]" && rm -rf /src \
 && useradd --uid 1000 --create-home offpeakev && mkdir /data && chown offpeakev /data
USER offpeakev
# "~" in the settings is /data, whichever user number it runs as
ENV HOME=/data
VOLUME /data
EXPOSE 8321
HEALTHCHECK --interval=5m --start-period=2m CMD ["offpeakev", "status", "--check", "-c", "/data/config.toml"]
ENTRYPOINT ["offpeakev"]
CMD ["run", "-c", "/data/config.toml"]
