# ocserv 性能与跨境体验实测

> 测试日期：2026-11-28
> 环境：Debian 13 / podman 5.4.2 / 4 核 CPU (AES-NI) / 3.8GiB RAM
> 服务端：`docker.io/ocserv/ocserv:1.6.0` (GnuTLS 3.8.11)
> 客户端：自建 `ocserv-openconnect-perf:v9.21`（[Dockerfile.openconnect-perf](./Dockerfile.openconnect-perf)，最新版 openconnect v9.21 + GnuTLS 3.7.9）
> 测速：iperf3 4 并发流 / 8 秒，流量必经 VPN 隧道（客户端无法直连 iperf3 内网）
> 工具：[perf-test.sh](./perf-test.sh)（`bash perf-test.sh crossborder` 等）

## 1. 测试拓扑

```
client 容器 (外网 10.99.77.0/24)
   │  openconnect v9.21 (anyconnect)
   │  VPN 隧道 (DTLS 或 CSTP/TCP)
   ▼
ocserv 容器 (外网 + 内网 10.99.78.0/24)  ──iptables SNAT──▶  iperf3 容器
```

- 服务端只向客户端下发 `route = 10.99.78.0/24`
- 客户端无到 iperf3 网段的直连路由，所有测速流量必经隧道

## 2. 实测数据

### 2.1 局域网 / 无损链路（基线吞吐上限）

| 配置 | 协议 | 发送 | 接收 | 重传 |
|---|---|---|---|---|
| baseline（cisco compat + DTLS） | DTLS1.2 ECDHE-RSA+AES-256-GCM | 254.75 | 253.27 | 3091 |
| modern（TLS1.3 + DTLS-PSK + output-buffer 12 + MTU 1380） | DTLS1.2 **PSK**+AES-256-GCM | 261.38 | 259.55 | 3117 |

> 结论：无损链路下两者差异很小（~254 vs ~261 Mbit/s）。**吞吐瓶颈不在加密方式**，而在容器/CPU/tun 层。调优重点应放在弱网体验，而非裸吞吐。

### 2.2 跨境高 RTT + 丢包（150ms 延迟 + 0.5% 丢包）

| 配置 | 协议 | 发送 | 接收 | 重传 |
|---|---|---|---|---|
| baseline | DTLS1.2 ECDHE+AES-GCM | 13.17 | 9.26 | 325 |
| modern | DTLS1.2 **PSK**+AES-GCM | 11.99 | 8.75 | **90** |
| baseline --no-dtls | CSTP / TLS1.3 over TCP | 10.87 | **6.01** | TCP 内部 |

> 结论：
> - 0.5% 丢包让所有模式吞吐骤降到 ~10 Mbit/s，**丢包是跨境体验的头号杀手**（不是 RTT 本身）。
> - DTLS-PSK 把重传从 325 降到 90，弱网稳定性显著更好。
> - TCP-only（禁 DTLS）接收仅 6 Mbit/s，最差 —— 高丢包下 TCP 拥塞控制与隧道内 TCP 叠加，双重退避。

### 2.3 跨境纯高 RTT（120ms 延迟，0% 丢包）— 反直觉发现

| 配置 | 协议 | 发送 | 接收 | 重传 |
|---|---|---|---|---|
| baseline | DTLS1.2 ECDHE+AES-GCM | 37.13 | 32.79 | 320 |
| modern | DTLS1.2 PSK+AES-GCM | 40.50 | 34.73 | 286 |
| baseline --no-dtls | CSTP / TLS1.3 over TCP | **84.21** | **75.96** | 965 |

> 结论（重要且反直觉）：
> - **纯延迟、无丢包时，TCP-only 吞吐反而是 DTLS 的 2 倍多**（84 vs 37）。
> - 原因：iperf3 本身是 TCP，跑在 DTLS(UDP) 上时，隧道内 TCP 与外层 UDP 的丢包恢复解耦；而 netem 延迟下 CSTP 的 TCP 拥塞窗口能增长得更好。
> - 但 TCP-only 重传数高达 965，一旦加入丢包（见 2.2）性能立刻崩塌。
> - **实践指导**：链路质量好（低丢包）时 DTLS/TCP 都可用；链路有丢包时**必须优先 DTLS**（尤其 DTLS-PSK）。不要盲目禁用 DTLS。

## 3. 关键认知修正（审计 vs 实测）

| 项 | 先前理解 | 实测/文档确认 |
|---|---|---|
| `dtls-legacy` | 以为强制 DTLS1.0 | 实为 legacy **pre-draft DTLS 协商/resumption**；cisco compat 下仍是 DTLS1.2+AES-GCM |
| `cisco-client-compat=true` 禁用 TLS1.3 | 服务端会禁 TLS1.3 | 官方 NEWS 确认；但 openconnect v9.21 控制通道仍协商 TLS1.3，兼容良好 |
| `dtls-psk` | 仅"更快握手" | 弱网（丢包）下重传显著减少，是跨境体验关键开关 |
| `rekey-method=ssl` | 每 24h 重建隧道 | 1.6.0 起 TLS1.3 透明 KeyUpdate（#745），长连接不再断 |

## 4. 推荐配置

分三档，按客户端兼容性与安全要求选择：

1. **旧客户端兼容** → `bash perf-test.sh baseline` 会临时回退到 cisco compat 配置（仅测试用）；旧 AnyConnect 客户端需此模式，生产请按需另存配置。
2. **跨境体验优化** → 主配置 [ocserv.conf](./ocserv.conf) 已并入全部优化值（DTLS-PSK、TLS1.3、rekey KeyUpdate、MTU 探测、output-buffer、激进 DPD、可选分流）。旧兼容基线可用 `bash perf-test.sh baseline` 复现对比。**不降低认证与 cipher 强度**。
3. **极致吞吐（不推荐默认）** → 开启压缩（有 CRIME 类安全风险）、全隧道改分流。仅在对内容无保密要求且已评估风险时使用。

## 5. 复现命令

```bash
cd /root/Note/ocserv/ocserv
# 构建最新版 openconnect 客户端镜像（仅首次）
podman build -t ocserv-openconnect-perf:v9.21 -f Dockerfile.openconnect-perf .

bash perf-test.sh baseline            # 无损基线
bash perf-test.sh modern              # 现代优化
bash perf-test.sh compare             # 两者对比
NETEM_DELAY=150 NETEM_LOSS=0.5 bash perf-test.sh crossborder   # 跨境高 RTT+丢包
NETEM_DELAY=120 NETEM_LOSS=0    bash perf-test.sh crossborder   # 纯高 RTT
bash perf-test.sh tcp-cross           # TCP-only (UDP 被封锁场景)
bash perf-test.sh clean               # 清理
```

## 6. 未覆盖 / 后续

- 未模拟运营商 UDP QoS 限速（DTLS 被降速到 TCP 级）—— 可用 `--no-dtls` + netem rate 扩展。
- 未测 TLS1.3 0-RTT session resumption 的首连延迟收益。
- 未测多用户并发下的 sec-mod 扩展性（`sec-mod-scale`）。
- 容器网络（veth/tun）本身有开销，裸机数据会更高。
- 压缩仅在高丢包+可压缩文本场景才可能受益，默认关闭。
