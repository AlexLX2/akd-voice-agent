#!/bin/sh
# Render the Asterisk configuration from the environment and start Asterisk in the foreground.
set -eu
: "${PBX_DOMAIN:?PBX_DOMAIN is required (e.g. firma.pbx.moldcell.md)}"
: "${SIP_USER:?SIP_USER is required (SIP login of the robot employee)}"
: "${SIP_PASSWORD:?SIP_PASSWORD is required}"
: "${PUBLIC_IP:?PUBLIC_IP is required (public IPv4 of this server)}"
export SIP_PORT="${SIP_PORT:-5060}"
export RTP_START="${RTP_START:-10000}"
export RTP_END="${RTP_END:-10200}"
export PBX_SUBNET="${PBX_SUBNET:-79.170.228.0/27}"
export VOICE_HOST="${VOICE_HOST:-127.0.0.1}"
export VOICE_AUDIOSOCKET_PORT="${VOICE_AUDIOSOCKET_PORT:-9092}"
export VOICE_HTTP_PORT="${VOICE_HTTP_PORT:-8080}"

TEMPLATES="${TEMPLATES:-/opt/akd/conf}"
TARGET="${TARGET:-/etc/asterisk}"
# only these variables: Asterisk's own ${...} in the dialplan must stay as they are
VARS='$PBX_DOMAIN $SIP_USER $SIP_PASSWORD $PUBLIC_IP $SIP_PORT $RTP_START $RTP_END $PBX_SUBNET $VOICE_HOST $VOICE_AUDIOSOCKET_PORT $VOICE_HTTP_PORT'
mkdir -p "$TARGET"
for file in "$TEMPLATES"/*; do
  name=$(basename "$file")
  case "$name" in
    *.tmpl) envsubst "$VARS" < "$file" > "$TARGET/${name%.tmpl}" ;;
    *) cp "$file" "$TARGET/$name" ;;
  esac
done
chmod 600 "$TARGET/pjsip.conf"
[ "${RENDER_ONLY:-0}" = "1" ] && exit 0
exec /usr/sbin/asterisk -f -vvv
