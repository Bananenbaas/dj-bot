#!/usr/bin/env bash
set -euo pipefail

: "${TS_HOST:?TS_HOST is required}"
: "${DJBOT_BRIDGE_TOKEN:?DJBOT_BRIDGE_TOKEN is required}"

CLIENT_DIR=/data/ts3client

if [ "${TS3_ACCEPT_LICENSE:-}" != "yes" ]; then
    echo "The TeamSpeak 3 client is downloaded on first start and is subject to the TeamSpeak license"
    echo "(https://www.teamspeak.com/en/privacy-and-terms/). Set TS3_ACCEPT_LICENSE=yes to accept it."
    exit 1
fi

install_client() {
    local tmp
    tmp=$(mktemp -d /data/.ts3install.XXXXXX)
    echo "Installing TeamSpeak client ${TS3_VERSION}..."
    curl -fsSL -o "$tmp/ts3.run" \
        "https://files.teamspeak-services.com/releases/client/${TS3_VERSION}/TeamSpeak3-Client-linux_amd64-${TS3_VERSION}.run"
    echo "${TS3_SHA256}  $tmp/ts3.run" | sha256sum -c - >/dev/null
    chmod +x "$tmp/ts3.run"
    # `yes` krijgt SIGPIPE zodra de installer klaar is; met pipefail zou dat het script stoppen.
    (cd "$tmp" && { yes 2>/dev/null || true; } | ./ts3.run --quiet --target "$tmp/client" >/dev/null)
    rm -f "$tmp/client/xcbglintegrations/libqxcb-glx-integration.so"
    [ -x "$tmp/client/ts3client_linux_amd64" ] || { echo "Client install incomplete"; rm -rf "$tmp"; exit 1; }
    echo "$TS3_VERSION" > "$tmp/client/.djbot-version"
    # Atomisch vervangen: een mislukte download laat de huidige client staan.
    rm -rf "${CLIENT_DIR}.old"
    [ -d "$CLIENT_DIR" ] && mv "$CLIENT_DIR" "${CLIENT_DIR}.old"
    mv "$tmp/client" "$CLIENT_DIR"
    rm -rf "$tmp" "${CLIENT_DIR}.old"
}

rm -rf /data/.ts3install.*
if [ "$(cat "$CLIENT_DIR/.djbot-version" 2>/dev/null)" != "$TS3_VERSION" ]; then
    install_client
fi

mkdir -p "$CLIENT_DIR/plugins"
cp /opt/djbot/libdjbot_bridge.so "$CLIENT_DIR/plugins/libdjbot_bridge.so"

# Dialogen uitschakelen en custom audio-devices instellen (zie seed-settings.sql).
# Bij een nieuwe licentieversie van TeamSpeak moet TS3_LICENSE_VERSION omhoog.
mkdir -p "$HOME/.ts3client"
sed "s/__LICENSE__/${TS3_LICENSE_VERSION:-5}/" /opt/djbot/seed-settings.sql \
    | sqlite3 "$HOME/.ts3client/settings.db"

rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
Xvfb :99 -screen 0 1280x800x24 -nolisten tcp >/dev/null 2>&1 &
for _ in $(seq 1 50); do [ -e /tmp/.X11-unix/X99 ] && break; sleep 0.1; done

urlencode() {
    local s="$1" out="" c i
    for ((i = 0; i < ${#s}; i++)); do
        c="${s:i:1}"
        case "$c" in
            [a-zA-Z0-9.~_-]) out+="$c" ;;
            *) out+=$(printf '%%%02X' "'$c") ;;
        esac
    done
    printf '%s' "$out"
}

# Verbinden via een ts3server://-URL: die wordt op de GUI-thread afgehandeld.
url="ts3server://${TS_HOST}?port=${TS_PORT:-9987}&nickname=$(urlencode "${BOT_NICKNAME:-Huis DJ Johan}")"
[ -n "${TS_SERVER_PASSWORD:-}" ] && url+="&password=$(urlencode "$TS_SERVER_PASSWORD")"
[ -n "${TS_CHANNEL_ID:-}" ] && url+="&cid=$(urlencode "$TS_CHANNEL_ID")"
[ -n "${TS_CHANNEL_PASSWORD:-}" ] && url+="&channelpassword=$(urlencode "$TS_CHANNEL_PASSWORD")"

# Zelfde omgeving als ts3client_runscript.sh, maar de client direct exec'en zodat hij
# SIGTERM ontvangt (de plugin logt dan netjes uit; zie CLAUDE.md).
cd "$CLIENT_DIR"
export KDEDIRS= KDEDIR= QTDIR=. QT_PLUGIN_PATH=. LD_LIBRARY_PATH=".:${LD_LIBRARY_PATH:-}"
exec ./ts3client_linux_amd64 "$url"
