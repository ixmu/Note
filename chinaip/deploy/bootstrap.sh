#!/usr/bin/env bash
# Debian 13 构建机一键初始化：装运行时 -> 同步代码 -> 源可达性自检 -> 跑单测 -> 装 timer。
# 幂等，可反复执行。
#
#   sudo bash deploy/bootstrap.sh
#   CHINAIP_HOME=/data/chinaip CHINAIP_TIMER=off sudo -E bash deploy/bootstrap.sh
#
# 本项目运行时只用 Python 3 标准库（零第三方依赖）。curl/ca-certificates 用于拉源，
# bzip2/xz-utils 用于读 RIB 的 .bz2/.lz3。ipset/nftables 只在验收规则文件时才需要装。

HERE="$(cd "$(dirname "$0")/.." && pwd)"
HOME_DIR=$CHINAIP_HOME                       # 位置参数 $1 优先，其次环境变量，最后 /opt/chinaip
SERVICE_USER=$CHINAIP_USER
TIMER_ON=$CHINAIP_TIMER
FIRST=$1
set -euo pipefail
if [ -z "$HOME_DIR" ]; then HOME_DIR=/opt/chinaip; fi
if [ -n "$FIRST" ]; then HOME_DIR="$FIRST"; fi
if [ -z "$SERVICE_USER" ]; then SERVICE_USER=root; fi
if [ -z "$TIMER_ON" ]; then TIMER_ON=daily; fi

log() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m!!\033[0m %s\n' "$*" >&2; exit 1; }

log "1/5 apt 依赖"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
  python3 ca-certificates curl tar gzip bzip2 xz-utils iproute2 || die "apt 安装失败"
python3 -c 'import sys; print("    python %s" % sys.version.split()[0])'

log "2/5 同步代码 -> $HOME_DIR"
install -d -m 0755 "$HOME_DIR"
if [ "$HERE" != "$HOME_DIR" ]; then
  # 用 tar 管道整体覆盖，不依赖 rsync
  ( cd "$HERE" && tar -cf - --exclude=.cache --exclude=.git --exclude=__pycache__ . ) \
    | ( cd "$HOME_DIR" && tar -xf - )
fi
install -d -m 0755 "$HOME_DIR/.cache" "$HOME_DIR/logs"
chmod 0755 "$HOME_DIR/chinaip.py" "$HOME_DIR/run.sh" 2>/dev/null || true
for f in "$HOME_DIR"/deploy/*.sh; do if [ -f "$f" ]; then chmod 0755 "$f"; fi; done
chown -R "$SERVICE_USER:$SERVICE_USER" "$HOME_DIR"

log "3/5 数据源可达性自检"
check() {
  # check URL 说明 超时 不可达时的补充提示
  if curl -fsS --max-time "$3" -o /dev/null "$1"; then
    log "    可达    $2"
    return 0
  fi
  log "    不可达  $2  $4"
  return 1
}
check https://ftp.apnic.net/apnic/whois/index.html ftp.apnic.net 25 "" \
  || die "APNIC 拉不到，无法构建"
check https://www.rir-stats.be/ext/apnic.txt "RIR 统计镜像" 25 "" || true
check https://download.ip.cn/cernet/ipv4 \
  "download.ip.cn（境内源，唯一直接给中文运营商名的公开源）" 25 \
  "-> 境内机器才可达；境外请把 config/sources.json 的 ipcn.enabled 保持 false"

log "4/5 离线单测（不联网，几秒）"
sudo -u "$SERVICE_USER" bash -c "cd '$HOME_DIR' && python3 -m unittest discover -s tests -t . -v" 2>&1 | tail -8 \
  || die "单测未通过"

log "5/5 systemd timer（每天 04:17 + 随机抖动）"
if [ "$TIMER_ON" = off ]; then
  log "    CHINAIP_TIMER=off，跳过定时。手动：sudo -u $SERVICE_USER bash $HOME_DIR/run.sh"
else
  sed "s#/opt/chinaip#$HOME_DIR#g; s#^User=.*#User=$SERVICE_USER#" \
      "$HOME_DIR/deploy/chinaip.service" > /etc/systemd/system/chinaip.service
  install -m 0644 "$HOME_DIR/deploy/chinaip.timer" /etc/systemd/system/chinaip.timer
  systemctl daemon-reload
  systemctl enable --now chinaip.timer
  systemctl list-timers 'chinaip*' --no-pager | head -3 || true
  log "    立刻试跑：systemctl start chinaip.service   日志：journalctl -u chinaip.service -f"
fi

log "完成。产物：$HOME_DIR/data/（report.md、stat.json、<列表>/ipv4.txt …）"
log "取回本地：scp -r chinaip:$HOME_DIR/data ./data-remote"
