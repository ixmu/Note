#!/bin/bash
# ocserv 1.6.x 容器调试脚本 (podman)
#
# 用法:
#   bash debug.sh test          仅校验配置 (ocserv --test-config)
#   bash debug.sh server        前台启动服务端 (--foreground --log-stderr --debug 3)
#   bash debug.sh client        用 openconnect 以 anyconnect 协议连接并测评
#   bash debug.sh all           test + server(后台) + client + 日志
#   bash debug.sh stop          停止并清理调试容器/网络
#
# 说明:
#   - 服务端镜像: docker.io/ocserv/ocserv:1.6.0 (最新稳定版)
#   - 客户端镜像: ocserv-openconnect-perf:v9.21 (最新版 openconnect v9.21, 见 Dockerfile.openconnect-perf)
#   - 服务端 --debug 3 / --log-stderr 便于观察握手、认证、DTLS 全过程
#   - 客户端使用 --servercert pin-sha256:... (新版 openconnect 已移除 --no-cert-check)
#   - 配置里的证书名 server-cert.pem 等与镜像默认不同, 脚本会自动建软链

set -u
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
IMG_SERVER="docker.io/ocserv/ocserv:1.6.0"
IMG_CLIENT="ocserv-openconnect-perf:v9.21"   # 自建最新版 openconnect v9.21 (见 Dockerfile.openconnect-perf)
NET="ocserv-debug-net"
SRV="ocserv-debug-srv"
CLIENT="ocserv-debug-client"
SERVER_IP=""   # 动态获取: 见 get_server_ip()
CONF="$HERE/ocserv.conf"
GROUP_DIR="$HERE/config-per-group"
WORK="/tmp/ocserv-debug-$(id -u)"
ETC="$WORK/etc/ocserv"
RUN="$WORK/run"
USER="${OCDEBUG_USER:-test}"
PASS="${OCDEBUG_PASS:-testpass}"

function prepare() {
  mkdir -p "$ETC/config-per-group" "$ETC/config-per-user" "$RUN"
  cp -f "$CONF" "$ETC/ocserv.conf"
  [ -d "$GROUP_DIR" ] && cp -rf "$GROUP_DIR"/. "$ETC/config-per-group/" 2>/dev/null

  cd "$ETC" || return 1
  # 证书: 若不存在则生成自签证书 (按配置里的文件名)
  # CA 证书 (basicConstraints=CA:TRUE)
  [ -f server-ca.pem ] || openssl req -x509 -sha256 -newkey ec \
    -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
    -subj "/CN=ocserv.debug CA" -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -keyout ca.key.pem -out server-ca.pem >/dev/null 2>&1
  # 服务端证书 (由 CA 签发)
  [ -f server-cert.pem ] || { \
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
      -subj "/CN=ocserv.debug" -keyout server-key.pem -out server.csr >/dev/null 2>&1
    openssl x509 -req -in server.csr -CA server-ca.pem -CAkey ca.key.pem \
      -CAcreateserial -days 3650 -sha256 \
      -extfile <(printf 'basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth,clientAuth\n') \
      -out server-cert.pem >/dev/null 2>&1
  }
  [ -f server-dh.pem ] || openssl dhparam -out server-dh.pem 1024 >/dev/null 2>&1
  # 镜像 run.sh 默认证书名 -> 软链, 避免重复生成
  ln -sf server-cert.pem server.crt.pem
  ln -sf server-key.pem server.key.pem
  ln -sf server-ca.pem ca.crt.pem

  # 测试账号: Default 组, 密码 testpass (可用环境变量覆盖)
  printf '%s:Default:%s\n' "$USER" "$(openssl passwd -6 "$PASS")" > "$ETC/ocpasswd"
  chmod -R 777 "$WORK"
}

function ensure_net() {
  podman network exists "$NET" >/dev/null 2>&1 || \
    podman network create --subnet 10.99.77.0/24 "$NET" >/dev/null
}

function get_server_ip() {
  podman inspect "$SRV" --format "{{(index .NetworkSettings.Networks \"$NET\").IPAddress}}" 2>/dev/null
}

function get_pin() {
  openssl x509 -in "$ETC/server-cert.pem" -pubkey -noout | \
    openssl pkey -pubin -outform der 2>/dev/null | \
    openssl dgst -sha256 -binary | base64 -w0 | sed 's/^/pin-sha256:/'
}

function do_test() {
  echo "=== [1/3] prepare ==="; prepare
  echo "=== [2/3] ocserv --test-config (1.6.0) ==="
  podman run --rm \
    -v "$ETC":/etc/ocserv:z -v "$RUN":/run:z \
    --entrypoint /usr/sbin/ocserv "$IMG_SERVER" \
    --test-config --config /etc/ocserv/ocserv.conf
  echo "test-config EXIT=$?"
}

function do_server() {
  ensure_net
  echo "=== prepare ==="; prepare
  podman rm -f "$SRV" >/dev/null 2>&1
  echo "=== start server (foreground + stderr + debug 3) ==="
  podman run -d --name "$SRV" --privileged --network "$NET" \
    --cap-add NET_ADMIN --cap-add SYS_ADMIN \
    -v "$ETC":/etc/ocserv:z -v "$RUN":/run:z \
    --entrypoint /bin/sh "$IMG_SERVER" \
    -c 'sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1; exec /usr/sbin/ocserv \
        --foreground --log-stderr --debug 3 --config /etc/ocserv/ocserv.conf'
  sleep 2
  podman ps --filter "name=$SRV" --format '{{.Status}}'
  podman logs "$SRV" 2>&1 | tail -20
}

function do_client() {
  ensure_net
  local pin
  pin="$(get_pin)"
  SERVER_IP="$(get_server_ip)"
  echo "=== client: openconnect(anyconnect) -> $SERVER_IP:443 ==="
  echo "servercert: $pin"
  # --passwd-on-stdin 让密码从 stdin 读取, 避免非 tty 下 fgets 失败
  # 客户端需要 /dev/net/tun 才能完成隧道 (无 tun 时仅到 DTLS 后失败)
  local tunarg=""
  [ -e /dev/net/tun ] && tunarg="-v /dev/net/tun:/dev/net/tun"
  # 客户端用 --background 后台建隧道, 验证后 kill pid 优雅断开
  # 用 --background 在容器内连接, 避免 podman run -i + timeout 的管道挂起问题
  podman run --rm --network "$NET" --privileged \
    $tunarg "$IMG_CLIENT" sh -c "
      echo '$PASS' | openconnect --protocol=anyconnect --servercert '$pin' \
        --passwd-on-stdin -u '$USER' --background --pid-file=/tmp/oc.pid \
        $SERVER_IP:443 >/tmp/oc.log 2>&1
      for i in \$(seq 1 20); do ip link show tun0 >/dev/null 2>&1 && break; sleep 0.5; done
      echo '--- tunnel ---'; ip -4 addr show tun0 2>&1 | head -3
      echo '--- handshake ---'; grep -iE 'DTLS|CSTP|Configured|Connected to HTTPS' /tmp/oc.log 2>/dev/null | head -6 || true
      kill \$(cat /tmp/oc.pid) 2>/dev/null
    "
  echo "=== server logs ==="
  podman logs "$SRV" 2>&1 | tail -40
}

function do_stop() {
  podman rm -f "$SRV" "$CLIENT" >/dev/null 2>&1
  podman network rm "$NET" >/dev/null 2>&1
  echo "cleaned."
}

case "${1:-}" in
  test)    do_test ;;
  server)  do_server ;;
  client)  do_client ;;
  all)     do_test; do_server; do_client ;;
  stop)    do_stop ;;
  *)       sed -n '2,20p' "$0" ;;
esac
