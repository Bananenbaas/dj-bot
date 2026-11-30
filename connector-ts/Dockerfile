# syntax=docker/dockerfile:1

# --- plugin bouwen tegen de officiële TS3 plugin-SDK (gepind op commit) ---
FROM debian:bookworm-slim AS plugin
ARG PLUGINSDK_COMMIT=4aa90a53aa150cbf81e13bc97e68c0431b26499f
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates curl gcc libc6-dev && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl -fsSL "https://github.com/TeamSpeak-Systems/ts3client-pluginsdk/archive/${PLUGINSDK_COMMIT}.tar.gz" \
      | tar xz --strip-components=1
COPY plugin/bridge.c .
RUN gcc -O2 -Wall -Wextra -Werror -fPIC -shared -fvisibility=hidden -Iinclude \
        -o libdjbot_bridge.so bridge.c -lpthread

# --- runtime: de TeamSpeak-client zelf zit NIET in het image (licentie), die wordt
#     bij de eerste start gedownload naar /data (zie entrypoint.sh) ---
FROM debian:bookworm-slim

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates curl bzip2 xvfb xauth sqlite3 procps x11-apps \
        libxkbcommon0 libxkbcommon-x11-0 libxcursor1 libnss3 libegl1 libasound2 libglib2.0-0 \
        libxcomposite1 libevent-2.1-7 libxcb-xinerama0 liblcms2-2 libatomic1 libxcb-icccm4 \
        libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 libxcb-shape0 libxcb-xkb1 libpci3 \
        libxslt1.1 libxcb-image0 libxcb-cursor0 libxcb-xfixes0 libfontconfig1 libdbus-1-3 \
        libxdamage1 libxrandr2 libxtst6 libxi6 libgl1 libharfbuzz0b \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 djbot && mkdir -p /data && chown djbot:djbot /data

COPY --from=plugin /build/libdjbot_bridge.so /opt/djbot/libdjbot_bridge.so
COPY seed-settings.sql /opt/djbot/seed-settings.sql
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 755 /usr/local/bin/entrypoint.sh

USER djbot
ENV HOME=/data/home \
    DISPLAY=:99 \
    QT_QPA_PLATFORM=xcb \
    DJBOT_BRIDGE_PORT=7600 \
    TS3_VERSION=3.6.2 \
    TS3_SHA256=59f110438971a23f904a700e7dd0a811cf99d4e6b975ba3aa45962d43b006422

VOLUME /data
EXPOSE 7600
HEALTHCHECK --interval=30s --timeout=5s --start-period=180s \
    CMD pgrep -f ts3client_linux_amd64 >/dev/null || exit 1
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
