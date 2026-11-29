#!/usr/bin/env bash
# 定时任务入口：加锁 -> 重试 -> 构建 -> 校验 -> 后置钩子
#
#   crontab:  17 4 * * *  /srv/chinaip/run.sh >> /srv/chinaip/logs/cron.log 2>&1
#   systemd:  systemctl enable --now chinaip.timer   （见 deploy/chinaip.timer）
#
# 可覆盖的环境变量
#   CHINAIP_PYTHON   默认 python3
#   CHINAIP_FORMATS  默认 txt,csv,rsc,ipset,nft
#   CHINAIP_RIB      本地 MRT 全表路径（境内机器拉 routeviews 慢时，用本机 route-server 的 dump）
#   CHINAIP_POSTHOOK 构建成功后执行的命令，例如 reload ipset / scp 到路由器
set -uo pipefail
cd "$(dirname "$0")"

PY="${CHINAIP_PYTHON:-python3}"
LOGDIR="${CHINAIP_LOGDIR:-logs}"
LOCK="${CHINAIP_LOCK:-.cache/chinaip.lock}"
mkdir -p "$LOGDIR" .cache

if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCK"
    flock -n 9 || { echo "[$(date -Is)] 已有构建在运行，跳过"; exit 0; }
fi

MODE="${1:-update}"
case "$MODE" in update|build|fetch) ;; *) echo "用法: run.sh [update|build|fetch]"; exit 2 ;; esac

args=("$MODE" --formats "${CHINAIP_FORMATS:-txt,csv,rsc,ipset,nft}" --timeout 300)
[ -n "${CHINAIP_RIB:-}" ] && args+=(--rib "$CHINAIP_RIB")

rc=1
for i in 1 2 3; do
    echo "[$(date -Is)] 第 $i 次尝试：chinaip.py ${args[*]}"
    set -o pipefail
    if "$PY" chinaip.py "${args[@]}" 2>&1 | tee "$LOGDIR/build-$(date +%F).log"; then
        rc=0
        break
    fi
    echo "[$(date -Is)] 本次失败，15 秒后重试"
    sleep 15
done

# build 只在全部 verify 通过后写 data/，失败时上一次产出仍然可用
if [ "$rc" -eq 0 ]; then
    echo "[$(date -Is)] 完成：$(cat data/last-build.txt 2>/dev/null || true)"
    ${CHINAIP_POSTHOOK:-true} || echo "[$(date -Is)] 后置命令失败（列表本身已更新）"
else
    echo "[$(date -Is)] 三次均失败，保留上一次产出" >&2
fi
exit "$rc"
