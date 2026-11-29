#!/bin/bash
# ocserv 性能 / 跨境体验测评 (podman)
#
# 拓扑 (客户端无法经 docker 网络直连 iperf3, 流量必须走 VPN 隧道):
#   client容器(ext网) --[VPN 隧道]--> ocserv容器(ext+int网) --[int网]--> iperf3容器
#
# 用法:
#   bash perf-test.sh baseline          旧兼容基线 (cisco compat, 用于对比)
#   bash perf-test.sh modern            当前主配置 (跨境优化, 见 ocserv.conf)
#   bash perf-test.sh tcp               TCP-only 模式 (模拟 UDP 被封锁的跨境链路)
#   bash perf-test.sh compare           baseline vs modern 多维度对比
#   bash perf-test.sh crossborder       跨境高 RTT + 丢包模拟下的对比
#   bash perf-test.sh clean             清理容器/网络
#
# 可调环境变量:
#   PERF_DURATION=10        iperf3 测试秒数 (默认 10)
#   PERF_PARALLEL=4         并发流数 (默认 4)
#   NETEM_DELAY=150         跨境 RTT 单向延迟 ms (crossborder 默认 150)
#   NETEM_LOSS=0.5          跨境丢包 % (crossborder 默认 0.5)
#   OCDEBUG_USER / OCDEBUG_PASS  测试账号
set -u
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
IMG_SERVER="docker.io/ocserv/ocserv:1.6.0"
IMG_CLIENT="ocserv-openconnect-perf:v9.21"   # 自建最新版 openconnect v9.21
IMG_IPERF="docker.io/networkstatic/iperf3:latest"
NET_EXT="ocserv-debug-net"      # 客户端 + 服务端外网
NET_INT="ocserv-internal"       # 服务端内网 + iperf3
SRV="ocserv-perf-srv"
CLIENT="ocserv-perf-client"
IPERF="perf-srv"
WORK="/tmp/ocserv-perf-$(id -u)"
ETC="$WORK/etc/ocserv"
RUN="$WORK/run"
DURATION="${PERF_DURATION:-10}"
PARALLEL="${PERF_PARALLEL:-4}"
USER="${OCDEBUG_USER:-test}"
PASS="${OCDEBUG_PASS:-testpass}"
DELAY="${NETEM_DELAY:-150}"
TWEAK="${PERF_TWEAK:-}"
LOSS="${NETEM_LOSS:-0.5}"

# 按网络名精确取 IP (避免多网卡时顺序错乱)
net_ip() {
  podman inspect "$1" --format "{{(index .NetworkSettings.Networks \"$2\").IPAddress}}" 2>/dev/null
}

function prep_certs() {
  mkdir -p "$ETC/config-per-group" "$ETC/config-per-user" "$RUN"
  cp -rf "$HERE/config-per-group"/. "$ETC/config-per-group/" 2>/dev/null
  cd "$ETC" || return 1
  [ -f server-ca.pem ] || openssl req -x509 -sha256 -newkey ec \
    -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
    -subj "/CN=ocserv.perf CA" -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -keyout ca.key.pem -out server-ca.pem >/dev/null 2>&1
  [ -f server-cert.pem ] || {
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
      -subj "/CN=ocserv.perf" -keyout server-key.pem -out server.csr >/dev/null 2>&1
    openssl x509 -req -in server.csr -CA server-ca.pem -CAkey ca.key.pem \
      -CAcreateserial -days 3650 -sha256 \
      -extfile <(printf 'basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth,clientAuth\n') \
      -out server-cert.pem >/dev/null 2>&1
  }
  [ -f server-dh.pem ] || openssl dhparam -out server-dh.pem 1024 >/dev/null 2>&1
  ln -sf server-cert.pem server.crt.pem
  ln -sf server-key.pem server.key.pem
  ln -sf server-ca.pem ca.crt.pem
  printf '%s:Default:%s\n' "$USER" "$(openssl passwd -6 "$PASS")" > "$ETC/ocpasswd"
  chmod -R 777 "$WORK"
}

function make_config() {
  local variant="$1"
  cp -f "$HERE/ocserv.conf" "$ETC/ocserv.conf"
  # 下发 iperf3 内网路由: 客户端只有经 VPN 隧道才能到达
  echo "route = 10.99.78.0/24" >> "$ETC/ocserv.conf"
  if [ -n "$TWEAK" ]; then
    local expr
    IFS=';' read -ra exprs <<< "$TWEAK"
    for expr in "${exprs[@]}"; do
      [ -n "$expr" ] && sed -i "$expr" "$ETC/ocserv.conf"
    done
  fi
  # ocserv.conf 主配置已采用跨境优化。baseline 显式回退到旧兼容基线以便对比。
  case "$variant" in
    baseline)
      sed -i 's/^cisco-client-compat = .*/cisco-client-compat = true/' "$ETC/ocserv.conf"
      sed -i 's/^dtls-legacy = .*/dtls-legacy = true/' "$ETC/ocserv.conf"
      sed -i 's/^dtls-psk = .*/dtls-psk = false/' "$ETC/ocserv.conf"
      sed -i 's|^tls-priorities = .*|tls-priorities = "NORMAL:%SERVER_PRECEDENCE:%COMPAT:-VERS-SSL3.0:-VERS-TLS1.0:-VERS-TLS1.1"|' "$ETC/ocserv.conf"
      sed -i 's/^output-buffer = .*/output-buffer = 0/' "$ETC/ocserv.conf"
      sed -i 's/^persistent-cookies = .*/persistent-cookies = false/' "$ETC/ocserv.conf"
      sed -i 's/^cookie-timeout = .*/cookie-timeout = 30/' "$ETC/ocserv.conf"
      sed -i 's/^dpd = .*/dpd = 60/' "$ETC/ocserv.conf"
      sed -i 's/^mobile-dpd = .*/mobile-dpd = 1800/' "$ETC/ocserv.conf"
      sed -i 's/^switch-to-tcp-timeout = .*/switch-to-tcp-timeout = 25/' "$ETC/ocserv.conf"
      sed -i 's/^max-ban-score = .*/max-ban-score = 80/' "$ETC/ocserv.conf"
      ;;
    *)
      # modern: 直接用主配置 (跨境优化值)
      ;;
  esac
}

function ensure_nets() {
  podman network exists "$NET_EXT" >/dev/null 2>&1 || podman network create --subnet 10.99.77.0/24 "$NET_EXT" >/dev/null
  podman network exists "$NET_INT" >/dev/null 2>&1 || podman network create --subnet 10.99.78.0/24 "$NET_INT" >/dev/null
}

function start_infra() {
  ensure_nets
  podman rm -f "$SRV" "$IPERF" "$CLIENT" >/dev/null 2>&1
  podman run -d --name "$IPERF" --network "$NET_INT" "$IMG_IPERF" iperf3 -s >/dev/null
  podman run -d --name "$SRV" --privileged --network "$NET_EXT" \
    --cap-add NET_ADMIN --cap-add SYS_ADMIN \
    -v "$ETC":/etc/ocserv:z -v "$RUN":/run:z \
    --entrypoint /bin/sh "$IMG_SERVER" \
    -c 'sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1; exec /usr/sbin/ocserv --foreground --log-stderr --debug 1 --config /etc/ocserv/ocserv.conf' >/dev/null
  podman network connect "$NET_INT" "$SRV" >/dev/null 2>&1
  # 在服务端配置内网侧转发/NAT (tun <-> internal), 必须在两网卡都就绪后执行
  podman exec "$SRV" sh -c '
    intif=$(ip -o addr | awk "/10\.99\.78\./{print \$2; exit}")
    [ -n "$intif" ] || exit 1
    iptables -t nat -A POSTROUTING -o "$intif" -j MASQUERADE 2>/dev/null
    iptables -A FORWARD -i tun+ -o "$intif" -j ACCEPT 2>/dev/null
    iptables -A FORWARD -i "$intif" -o tun+ -j ACCEPT 2>/dev/null
    echo "internal iface: $intif"
  ' 2>&1 | sed 's/^/  [infra] /'
  sleep 2
  SRV_IP="$(net_ip "$SRV" "$NET_EXT")"
  IPERF_IP="$(net_ip "$IPERF" "$NET_INT")"
  echo "  [infra] server=$SRV_IP iperf3=$IPERF_IP"
}

function get_pin() {
  openssl x509 -in "$ETC/server-cert.pem" -pubkey -noout | \
    openssl pkey -pubin -outform der 2>/dev/null | \
    openssl dgst -sha256 -binary | base64 -w0 | sed 's/^/pin-sha256:/'
}

function run_client_test() {
  local label="$1" mode="$2" pin log
  pin="$(get_pin)"
  log="/tmp/perf-$label.log"
  echo "  [$label] openconnect v9.21 connect (mode=$mode) ..."
  podman run -d --name "$CLIENT" --privileged --network "$NET_EXT" \
    -v /dev/net/tun:/dev/net/tun "$IMG_CLIENT" sleep 100000 >/dev/null

  # 跨境链路损伤: 在客户端外网口加 RTT/丢包 (影响隧道流量)
  if [[ "$mode" == *cross* ]]; then
    podman exec "$CLIENT" sh -c "tc qdisc add dev eth0 root netem delay ${DELAY}ms loss ${LOSS}% 2>/dev/null; echo netem: delay=${DELAY}ms loss=${LOSS}%"
  fi

  local tcpflag=""
  case "$mode" in tcp|tcp-cross) tcpflag="--no-dtls" ;; esac

  podman exec "$CLIENT" sh -c "
    echo '$PASS' | openconnect --protocol=anyconnect --servercert '$pin' \
      --passwd-on-stdin -u '$USER' $tcpflag --background --pid-file=/tmp/oc.pid \
      '$SRV_IP:443' >/tmp/oc.log 2>&1
    for i in \$(seq 1 40); do ip link show tun0 >/dev/null 2>&1 && break; sleep 0.5; done
    echo '--- tun0 ---'; ip -4 addr show tun0 2>&1 | head -4
    echo '--- route ---'; ip route get '$IPERF_IP' 2>&1 | head -2
  " 2>&1 | tail -12

  echo "  [$label] openconnect log:"
  podman exec "$CLIENT" sh -c 'head -15 /tmp/oc.log' 2>&1 | tail -12

  echo "  [$label] iperf3 ($PARALLEL streams, ${DURATION}s) ..."
  podman exec "$CLIENT" iperf3 -c "$IPERF_IP" -P "$PARALLEL" -t "$DURATION" -J \
    > "/tmp/perf-$label.json" 2>/dev/null
  if [ -s "/tmp/perf-$label.json" ]; then
    python3 -c "
import json
d=json.load(open('/tmp/perf-$label.json'))
end=d.get('end',{})
s=end.get('sum_sent',{}); r=end.get('sum_received',{})
print('  [%s] sent=%.2f Mbit/s recv=%.2f Mbit/s retrans=%s' % (
    '$label', s.get('bits_per_second',0)/1e6, r.get('bits_per_second',0)/1e6, s.get('retransmits','?')))
" 2>&1
  else
    echo "  [$label] FAILED - empty result"
  fi
  podman rm -f "$CLIENT" >/dev/null 2>&1
}

function do_run() {
  local variant="$1"
  local mode="${2:-normal}"
  local label="$variant-${mode}"
  echo "========== $label (variant=$variant, mode=$mode) =========="
  prep_certs
  make_config "$variant"
  echo "  --- test-config ---"
  podman run --rm -v "$ETC":/etc/ocserv:z -v "$RUN":/run:z \
    --entrypoint /usr/sbin/ocserv "$IMG_SERVER" --test-config --config /etc/ocserv/ocserv.conf 2>&1 | tail -5
  start_infra
  run_client_test "$label" "$mode"
  echo "  --- server log tail ---"
  podman logs "$SRV" 2>&1 | tail -6
}

function do_clean() {
  podman rm -f "$SRV" "$IPERF" "$CLIENT" >/dev/null 2>&1
  podman network rm "$NET_EXT" "$NET_INT" >/dev/null 2>&1
  echo "cleaned."
}

case "${1:-}" in
  custom)      do_run "baseline" "${PERF_MODE:-normal}" ;;
  baseline)    do_run baseline normal ;;
  modern)      do_run modern normal ;;
  tcp)         do_run baseline tcp ;;
  tcp-cross)   do_run baseline tcp-cross ;;
  crossborder)
    echo "### 跨境模拟: RTT=${DELAY}ms 丢包=${LOSS}% ###"
    do_run baseline cross
    do_run modern cross
    do_run baseline tcp-cross
    ;;
  compare)
    do_run baseline normal
    do_run modern normal
    ;;
  clean)       do_clean ;;
  *)           sed -n '2,24p' "$0" ;;
esac
