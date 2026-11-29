#!/bin/bash
# 在 podman 特权容器里复现 ocserv.conf 审计。
#   bash /root/Note/ocserv/lab/run-lab.sh
#   ONLY=T03,T09 bash /root/Note/ocserv/lab/run-lab.sh
set -e
cd "$(dirname "$(readlink -f "$0")")"
SRC="$(readlink -f ../ocserv)"
WORK="${WORK:-/tmp/ocserv-lab}"
ETC="$WORK/etc"
RUN="$WORK/run"
LOGD="$WORK/log"
NET="${NET:-ocserv-audit-net2}"
IMG="${IMG:-docker.io/ocserv/ocserv:1.6.0}"
PW="${PW:-testpass}"
export ETC RUN LOGD NET IMG PW SRC

mkdir -p "$ETC/config-per-group" "$ETC/config-per-user" "$LOGD" "$RUN"
cp "$SRC/ocserv.conf" "$ETC/ocserv.conf"
cp "$SRC/ocserv.conf.orig" "$ETC/ocserv.conf.orig"
cp -a "$SRC/config-per-group/." "$ETC/config-per-group/"
cp "$SRC/config-per-user/README" "$ETC/config-per-user/README"

if [ ! -s "$ETC/server-ca.pem" ]; then
  openssl ecparam -genkey -name prime256v1 -noout -out "$ETC/ca.key.pem"
  openssl req -x509 -new -key "$ETC/ca.key.pem" -sha256 -days 3650 \
    -subj "/CN=ocserv audit CA" -out "$ETC/server-ca.pem"
fi
if [ ! -s "$ETC/server-cert.pem" ]; then
  openssl ecparam -genkey -name prime256v1 -noout -out "$ETC/server-key.pem"
  openssl req -new -key "$ETC/server-key.pem" -subj "/CN=ocserv.lab" -out "$WORK/server.csr"
  printf '%s\n' 'basicConstraints=CA:FALSE' 'keyUsage=digitalSignature,keyEncipherment' \
    'extendedKeyUsage=serverAuth' > "$WORK/server.ext"
  openssl x509 -req -in "$WORK/server.csr" -CA "$ETC/server-ca.pem" \
    -CAkey "$ETC/ca.key.pem" -CAcreateserial -days 3650 -sha256 \
    -extfile "$WORK/server.ext" -out "$ETC/server-cert.pem"
fi
if [ ! -s "$ETC/server-dh.pem" ]; then
  openssl dhparam -out "$ETC/server-dh.pem" 2048 >/dev/null 2>&1
fi

: > "$ETC/ocpasswd"
for g in Default NoRoute Route; do
  printf '%s:%s:%s\n' "$g" "$g" "$(openssl passwd -6 "$PW")" >> "$ETC/ocpasswd"
done
chmod 600 "$ETC/ocpasswd"

podman network inspect "$NET" >/dev/null 2>&1 || \
  podman network create --subnet 10.99.91.0/24 --disable-dns "$NET"

bash tests.sh
