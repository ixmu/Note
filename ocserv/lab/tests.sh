#!/bin/bash
# 由 run-lab.sh 调用；也可在已启动 audit-srv 的环境下单独运行。
# 断言全部来自 2026-11-29 的 ocserv 1.6.0 真机容器实测，见 baseline-1.6.0.json。
set -e
HERE="$(dirname "$(readlink -f "$0")")"
ETC="${ETC:-/tmp/ocserv-lab/etc}"
LOGD="${LOGD:-/tmp/ocserv-lab/log}"
NET="${NET:-ocserv-audit-net2}"
IMG="${IMG:-docker.io/ocserv/ocserv:1.6.0}"
PW="${PW:-testpass}"
SRC="${SRC:-$(readlink -f "$HERE/../ocserv")}"
CHECKER="${CHECKER:-$HERE/check-conf.py}"
mkdir -p "$LOGD"

PASS=0; FAIL=0; FAILED=()
want() {
  [ -z "${ONLY:-}" ] && return 0
  local p
  for p in ${ONLY//,/ }; do case "$1" in $p*) return 0;; esac; done
  return 1
}
result() {
  local id="$1" desc="$2" rc="$3"
  if [ "$rc" -eq 0 ]; then PASS=$((PASS+1)); printf 'PASS %-4s %s\n' "$id" "$desc"
  else FAIL=$((FAIL+1)); FAILED+=("$id $desc"); printf 'FAIL %-4s %s\n' "$id" "$desc"; fi
}
ck() {
  local id="$1" desc="$2" cmd="$3" out="$LOGD/$1.out"
  want "$id" || return 0
  if eval "$cmd" >"$out" 2>&1; then result "$id" "$desc" 0
  else result "$id" "$desc" 1; tail -n 15 "$out" | sed 's/^/    | /'; fi
}

stop_srv() {
  podman stop audit-srv >/dev/null 2>&1 || true
  podman rm audit-srv >/dev/null 2>&1 || true
}
start_srv() {
  local conf="$1"
  stop_srv
  cp "$conf" "$ETC/ocserv.active.conf"
  podman run -d --name audit-srv --privileged --device /dev/net/tun \
    --network "$NET" --sysctl net.ipv4.ip_forward=1 \
    -v "$ETC:/etc/ocserv:z" -v "${RUN:-/tmp/ocserv-lab/run}:/run:z" \
    --entrypoint /usr/sbin/ocserv "$IMG" \
    --foreground --log-stderr --config /etc/ocserv/ocserv.active.conf >/dev/null
  sleep 2
}
srv_ip() { podman inspect audit-srv --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}'; }
pin() {
  openssl x509 -in "$ETC/server-cert.pem" -pubkey -noout \
    | openssl pkey -pubin -outform der | openssl dgst -sha256 -binary | base64 -w0
}
login() {
  local user="$1" path="$2" tag="$3" iface="$4"
  ip link del "$iface" >/dev/null 2>&1 || true
  : > "$LOGD/$tag.pid"; : > "$LOGD/$tag.oc.log"
  echo "$PW" | timeout 45 openconnect -vvv -u "$user" -i "$iface" --non-inter --passwd-on-stdin \
    --servercert="pin-sha256:$(pin)" -s /bin/true --pid-file "$LOGD/$tag.pid" -b \
    "https://$(srv_ip)$path" > "$LOGD/$tag.oc.log" 2>&1
  sleep 2
}
logout() {
  local tag="$1" iface="$2"
  if [ -s "$LOGD/$tag.pid" ]; then kill "$(cat "$LOGD/$tag.pid")" 2>/dev/null || true; fi
  sleep 1
  ip link del "$iface" >/dev/null 2>&1 || true
}
oc_count() {
  local user="$1" key="$2" json="$LOGD/$1.$2.json"
  podman exec audit-srv occtl -s /run/occtl.socket --json show user "$user" > "$json" 2>/dev/null
  python3 -c 'import json,sys
def walk(o,k):
    if isinstance(o,dict):
        for a,b in o.items():
            if a==k: yield b
            yield from walk(b,k)
    elif isinstance(o,list):
        for b in o: yield from walk(b,k)
d=json.load(open(sys.argv[1]))
g=[x for x in walk(d,sys.argv[2]) if x not in ([],None,"")]
print(g[0] if g and isinstance(g[0],str) else (len(g[0]) if g else 0))' "$json" "$key"
}
gen_client_cert() {
  printf '%s\n' 'basicConstraints=CA:FALSE' 'keyUsage=digitalSignature,keyEncipherment' \
    'extendedKeyUsage=clientAuth' > "$LOGD/client.ext"
  openssl req -newkey rsa:2048 -nodes -keyout "$LOGD/client.key.pem" \
    -out "$LOGD/client.csr" -subj "/CN=Route/O=Route/OU=Route" >/dev/null 2>&1
  openssl x509 -req -in "$LOGD/client.csr" -CA "$ETC/server-ca.pem" \
    -CAkey "$ETC/ca.key.pem" -CAcreateserial -out "$LOGD/client.crt.pem" \
    -days 30 -extfile "$LOGD/client.ext" >/dev/null 2>&1
}
cert_attempt() {
  local iface="$1" tag="$2"
  ip link del "$iface" >/dev/null 2>&1 || true
  : > "$LOGD/$tag.pid"; : > "$LOGD/$tag.oc.log"
  timeout 25 openconnect -vvv -i "$iface" --non-inter \
    --servercert="pin-sha256:$(pin)" -s /bin/true --pid-file "$LOGD/$tag.pid" -b \
    --certificate="$LOGD/client.crt.pem" --sslkey="$LOGD/client.key.pem" \
    "https://$(srv_ip)/Route" > "$LOGD/$tag.oc.log" 2>&1
}
cleanup() {
  local f
  podman stop audit-srv >/dev/null 2>&1 || true
  podman rm audit-srv >/dev/null 2>&1 || true
  for f in "$LOGD"/*.pid; do
    [ -s "$f" ] && kill "$(cat "$f")" 2>/dev/null || true
  done
  for f in lab-route lab-noroute lab-default lab-dup lab-missing lab-cert; do
    ip link del "$f" >/dev/null 2>&1 || true
  done
  printf '\n汇总 PASS=%d FAIL=%d\n' "$PASS" "$FAIL"
  [ "$FAIL" -eq 0 ]
}
trap cleanup EXIT

ck T01 "静态审计器：最终配置 0 ERROR" "python3 '$CHECKER' '$ETC/ocserv.conf'"
ck T02 "ocserv 1.6.0 --test-config 通过" \
  "podman run --rm -v '$ETC:/etc/ocserv:z' -v '${RUN:-/tmp/ocserv-lab/run}:/run:z' --entrypoint /usr/sbin/ocserv '$IMG' --test-config --config /etc/ocserv/ocserv.conf"

ck T03 "最终配置 Route=171 且 X-DTLS-CipherSuite=PSK-NEGOTIATE" \
  "start_srv '$ETC/ocserv.conf' && login Route /Route lab-route lab-route && [ \"\$(oc_count Route Routes)\" = 171 ] && grep -q '^X-CSTP-Split-Include: ' '$LOGD/lab-route.oc.log' && grep -q '^X-DTLS-CipherSuite: PSK-NEGOTIATE' '$LOGD/lab-route.oc.log' && logout lab-route lab-route"
ck T04 "最终配置 NoRoute=200 且 Routes=defaultroute；Default=defaultroute" \
  "start_srv '$ETC/ocserv.conf' && login NoRoute /NoRoute lab-noroute lab-noroute && [ \"\$(oc_count NoRoute No-routes)\" = 200 ] && [ \"\$(oc_count NoRoute Routes)\" = defaultroute ] && logout lab-noroute lab-noroute && login Default / lab-default lab-default && [ \"\$(oc_count Default Routes)\" = defaultroute ] && logout lab-default lab-default"
ck T05 "worker Seccomp=2（isolate-workers=true）" \
  "start_srv '$ETC/ocserv.conf' && login Route /Route lab-route lab-route && podman exec audit-srv sh -c 'for p in /proc/[0-9]*; do if [ -r \"\$p/comm\" ] && grep -q ocserv-worker \"\$p/comm\"; then grep -q \"^Seccomp:\\s*2\" \"\$p/status\" && exit 0; fi; done; exit 1' && logout lab-route lab-route"

ck T06 "原配置同目录复用：Route 被重复下发为 342 条" \
  "mkdir -p '$ETC/group' && cp -a '$SRC/config-per-group/.' '$ETC/group/' && start_srv '$ETC/ocserv.conf.orig' && login Route /Route lab-dup lab-dup && [ \"\$(oc_count Route Routes)\" = 342 ] && logout lab-dup lab-dup"
ck T07 "原配置 group 目录缺失：Route 退化为 defaultroute" \
  "SAVED=\"$ETC/group.off.\$\$\"; mv \"$ETC/group\" \"\$SAVED\"; start_srv '$ETC/ocserv.conf.orig'; login Route /Route lab-missing lab-missing; r=\"\$(oc_count Route Routes)\"; logout lab-missing lab-missing; mv \"\$SAVED\" \"$ETC/group\"; [ \"\$r\" = defaultroute ]"

ck T08 "原配置 enable-auth=certificate：纯证书可绕过口令" \
  "gen_client_cert && start_srv '$ETC/ocserv.conf.orig' && cert_attempt lab-cert lab-cert && podman logs audit-srv 2>&1 | grep -q \"using 'certificate' authentication\""
ck T09 "最终配置默认禁用证书认证：纯证书登录被拒绝" \
  "gen_client_cert && start_srv '$ETC/ocserv.conf' && ! cert_attempt lab-cert lab-cert && grep -q 'Please enter your username and password' '$LOGD/lab-cert.oc.log'"

ck T10 "GnuTLS 基础串排除 DTLS1.0；ocserv 追加后 DTLS1.0 重现" \
  "s=\"\$(grep '^tls-priorities' '$ETC/ocserv.conf' | sed 's/^[^=]*= *//; s/^\"//; s/\"$//')\"; gnutls-cli --list --priority=\"\$s\" 2>/dev/null | grep -q 'VERS-TLS1.3'; ! gnutls-cli --list --priority=\"\$s\" 2>/dev/null | grep -q 'VERS-DTLS1.0'; gnutls-cli --list --priority=\"\$s:-VERS-ALL:-KX-ALL:+PSK:+VERS-DTLS-ALL\" 2>/dev/null | grep -q 'VERS-DTLS1.0'"

[ "$FAIL" -eq 0 ]
