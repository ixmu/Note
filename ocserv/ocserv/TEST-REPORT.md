# ocserv.conf 审计与优化报告

- 审计日期：2026-11-29
- 远程提交：`d15e6f4 Delete index.html`
- 审计对象：`/root/Note/ocserv/ocserv/ocserv.conf`
- 原始备份：`/root/Note/ocserv/ocserv/ocserv.conf.orig`
- 说明：仓库远程最新版已将旧 `Ocserv/` 重命名为小写 `ocserv/`。工作区残留的未跟踪 `Ocserv/` 是旧路径，不是本次审计目标。

## 1. 结论摘要

本次审计在 `docker.io/ocserv/ocserv:1.6.0` 特权容器 + 宿主机 `openconnect 9.12` 上完成真实登录验证，不是只看 `ocserv --test-config`。

已修复并实测确认：

| 项目 | 审计前 | 审计后 | 验证方式 |
|---|---:|---:|---|
| `config-per-user` / `config-per-group` | 同指向不存在的 `/etc/ocserv/group/` | 拆分为 `/etc/ocserv/config-per-user/`、`/etc/ocserv/config-per-group/` | 静态审计 0 ERROR；真实登录 |
| `Route` 组路由 | 同目录复用时 **342 条重复**；目录缺失时 **0 条全隧道** | **171 条**，无默认路由 | `occtl --json show user` + `X-CSTP-Split-Include` |
| `NoRoute` 组 | 受同一路径 bug 影响 | `No-routes=200`，`Routes=defaultroute` | `occtl` 服务端视角 |
| 证书认证 | `enable-auth=certificate` 可被单独用于绕过口令 | 默认注释禁用；纯证书登录被拒绝 | 真实客户端证书登录 |
| worker 沙箱 | `isolate-workers=false` | `true`，`/proc/.../status` 中 `Seccomp: 2` |容器内读取 |
| 会话上限 | `max-clients=0`、`max-same-clients=0` | `1024` / `2` | 配置审计 |
| 认证/漫游超时 | `auth-timeout=60`、`cookie-timeout=60` | `240` / `300` | 源码与弱网场景审计 |
| 持久 cookie | `true` | `false` | 配置审计 |
| DTLS-PSK | 保留 | 保留，`X-DTLS-CipherSuite: PSK-NEGOTIATE` | 真实登录响应头 |

最终 lab 结果：**PASS=10, FAIL=0**。复现命令：

```bash
bash /root/Note/ocserv/lab/run-lab.sh
```

## 2. 测试环境

- 容器镜像：`docker.io/ocserv/ocserv:1.6.0`
- 客户端：`OpenConnect v9.12-3+deb13u2`
- GnuTLS：`3.8.9`
- OpenSSL：`3.5.9`
- podman 网络：`ocserv-audit-net2`，使用 `--disable-dns` 规避宿主 `dnsmasq` 占用 UDP/53 导致的 netavark DNS 冲突。
- 服务端证书：ECDSA P-256，由测试 CA 签发；客户端使用 `--servercert=pin-sha256:...` 校验。
- 测试账号：`Default`、`NoRoute`、`Route`，口令 `testpass`。

## 3. 静态审计与 `--test-config` 的边界

静态审计器：

```bash
python3 /root/Note/ocserv/lab/check-conf.py /root/Note/ocserv/ocserv/ocserv.conf
```

最终结果：`0 ERROR / 4 WARN / 1 INFO`。

4 条 WARN 是 baseline 中历史选项迁移提示（`always-require-cert`、`min-reauth-time`、`use-dbus`、`use-seccomp`），当前配置并未使用这些历史项，不构成错误。

容器语法校验：

```bash
podman run --rm \
  -v /tmp/ocserv-lab/etc:/etc/ocserv:z \
  -v /tmp/ocserv-lab/run:/run:z \
  --entrypoint /usr/sbin/ocserv docker.io/ocserv/ocserv:1.6.0 \
  --test-config --config /etc/ocserv/ocserv.conf
```

输出只有：

```text
note: vhost:default: setting 'plain' as primary authentication method
note: setting 'file' as supplemental config option
```

重要结论：`ocserv --test-config` 只能证明配置可解析，无法证明路由、认证、seccomp、DTLS 行为正确。本次关键问题都是通过真实登录 + `occtl` 服务端视角发现的。

## 4. 实测矩阵

| ID | 断言 | 结果 |
|---|---|---|
| T01 | 最终配置静态审计 0 ERROR | PASS |
| T02 | 1.6.0 `--test-config` 通过 | PASS |
| T03 | 最终配置 `Route=171`，`PSK-NEGOTIATE` | PASS |
| T04 | `NoRoute=200` / `Routes=defaultroute`；`Default=defaultroute` | PASS |
| T05 | worker `Seccomp: 2` | PASS |
| T06 | 原始配置同目录复用导致 `Route=342` | PASS（复现 bug） |
| T07 | 原始配置 `group/` 缺失导致 `defaultroute` | PASS（复现 bug） |
| T08 | 原始配置下纯客户端证书可登录 | PASS（复现风险） |
| T09 | 最终配置下纯证书登录被拒绝 | PASS |
| T10 | GnuTLS 基础串排除 DTLS1.0；ocserv 追加后 DTLS1.0 重现 | PASS |

## 5. 关键问题与修复

### 5.1 `config-per-user` / `config-per-group` 路径错误

原始配置：

```text
config-per-user = /etc/ocserv/group/
config-per-group = /etc/ocserv/group/
```

但仓库部署包和 `ctl.sh` 使用 `/etc/ocserv/config-per-group/`，没有 `group/`。

两种真实故障表现：

1. `group/` 存在且与 `config-per-group/` 内容相同：per-user 与 per-group 各加载一次同名 `Route`，`route =` 从 171 条变成 **342 条**。
2. `group/` 不存在：分组路由静默失效，`Route` 会话变成 `Routes: defaultroute`，0 条 `X-CSTP-Split-Include`。

修复：

```text
config-per-user = /etc/ocserv/config-per-user/
config-per-group = /etc/ocserv/config-per-group/
```

并新增：

- `/root/Note/ocserv/ocserv/config-per-user/README`

同时修正：

- `/root/Note/ocserv/ocserv/debug.sh`
- `/root/Note/ocserv/ocserv/perf-test.sh`

它们此前会把 `config-per-group/*` 复制到 `$ETC/group/`，会在部署后重新引入该 bug。

### 5.2 `enable-auth = "certificate"` 是 OR 认证，不是第二因子

`auth` 与 `enable-auth` 是并列认证方法。只要启用了 certificate，持有合法客户端证书者可绕过口令。

实测原始配置：

```text
Using client certificate 'Route'
worker: client certificate verification succeeded
sec-mod: using 'certificate' authentication to authenticate user
main[Route]: user logged in
```

未提供任何口令。

最终配置默认注释掉该行：

```text
# enable-auth = "certificate"  # 仅在确有客户端证书体系时取消注释
```

若确实要启用证书登录，必须同时补齐：

- 客户端 CA 与签发流程；
- `crl` 或 OCSP 吊销检查；
- 证书用户/组 OID 策略；
- 证书私钥保护与轮换流程。

当前配置未配置 `crl`，不应默认开启证书认证。

### 5.3 worker 沙箱

原始：

```text
isolate-workers = false
```

修复：

```text
isolate-workers = true
```

实测容器内 worker：

```text
/proc/3 Seccomp: 2
```

### 5.4 会话上限与弱网超时

已改为：

```text
max-clients = 1024
max-same-clients = 2
auth-timeout = 240
cookie-timeout = 300
persistent-cookies = false
```

依据：

- `max-clients=0` / `max-same-clients=0` 表示无显式上限，不利于容量规划与滥用控制。
- 上游默认 `auth-timeout` 为 240s；60s 对高 RTT、移动/卫星链路偏短。
- cookie 实际寿命约为 `cookie_timeout + AUTH_SLACK_TIME(15)`；原 60s 实际约 75s，漫游或休眠后容易重新认证。
- `persistent-cookies=true` 会在显式断开后保留 cookie，扩大被盗 cookie 窗口；上游默认 false。

### 5.5 日志注释错误

原注释声称 `--debug` 命令行可覆盖配置文件 `log-level`。源码顺序是：

1. `-d` 先设置 `global_log_prio`；
2. `parse_cfg_file()` 随后解析文件中的 `log-level`；
3. 文件值覆盖命令行值。

因此最终注释改为：

```text
# 日志 (0=default 2=info 3=debug；文件中的 log-level 会覆盖命令行 -d；输出用 --log-stderr/--syslog)
```

补充事实：

- `-e` / `-s` 短选项无效，getopt 串里没有；必须用 `--log-stderr` / `--syslog`。
- `ERR/WARNING/NOTICE` 不受 `log-level` 限制，始终输出。

### 5.6 其他清理

- `no-compress-limit = 512` 在 `compression = false` 时是 no-op，已注释。
- `debug.sh` / `perf-test.sh` 的分组目录路径已同步修正。
- 跨境调优方向保留：`dtls-psk = true`、`cisco-client-compat = false`、`mtu = 1340`、`output-buffer = 12`。`PERFORMANCE.md` 的实测结论是：0.5% 丢包是跨境体验头号杀手，DTLS-PSK 能显著减少重传；纯高 RTT 无丢包时 TCP-only 才更快，因此不应盲目禁用 DTLS。

## 6. TLS / DTLS 优先级串求解

正确求解方式必须带 `--priority`：

```bash
gnutls-cli --list --priority="$TLS_PRIORITIES"
```

仅运行 `gnutls-cli --list` 会列出库支持的全部算法，不能反映配置串效果。

最终基础串求解结果：

```text
Protocols: VERS-TLS1.3, VERS-TLS1.2, VERS-DTLS1.2
```

关键澄清：

- 原始串中 `+ECDHE-RSA` 并没有排除 ECDSA；求解结果仍包含 `ECDHE-ECDSA`，实测服务端也使用 ECDSA 证书完成 TLS1.3 握手。
- 原始串仍包含 DTLS1.0；最终串加入 `-VERS-DTLS1.0` 后，基础串不再包含 DTLS1.0。
- 但 ocserv 为 DTLS-PSK 会追加类似 `:-VERS-ALL:-KX-ALL:+PSK:+VERS-DTLS-ALL` 的策略，实测求解后 DTLS1.0 会重新出现。
- 因此不能声称“完全禁用 DTLS1.0”；只能说用户基础串已排除，ocserv 的 DTLS-PSK 会话仍可能启用。

残留建议：若合规要求严格 AEAD，可进一步显式排除 TLS1.2 的 CBC/CCM 套件，但需先做客户端矩阵回归，避免影响旧 AnyConnect。

## 7. DTLS-PSK 与 rekey 响应头

实测响应头：

```text
X-DTLS-Port: 443
X-DTLS-CipherSuite: PSK-NEGOTIATE
X-DTLS-Rekey-Time: <动态值>
X-DTLS-Rekey-Method: ssl
```

客户端侧 DTLS cipher：

```text
(DTLS1.2)-(PSK)-(AES-256-GCM)
```

关于 `X-DTLS-Rekey-Time`：

- `src/worker-vpn.c:2286` 输出 `rekey_time + 10`；
- 但 `src/worker-vpn.c:1923` 在握手前执行 `FUZZ(WSCONFIG(ws)->rekey_time, 30, rnd)`；
- `FUZZ` 宏在 `src/worker-vpn.c:1188` 定义为 `x += rnd % diff`，C 语言余数可负；
- 所以配置 `rekey-time = 86400` 时，响应头合理范围约为 **86381–86439**，不是固定 86410。

本次观测值包括 `86410`、`86426`、`86434`、`86388`、`86438`、`86439`，均落在该范围内。

## 8. 源码级行为备注

这些结论用于解释为什么只看配置或 `--test-config` 不够：

- `check_if_banned()` 通过 `if_address_test_local()` 使用启动时网卡地址快照做同子网判断；来自回环或服务器同子网的客户端不会被真正拒绝，但仍可能出现在 `occtl show ip bans` 中。强制验证真实封禁需 netns + 非本地子网源地址。
- plain backend 每次认证都重新 `fopen(ocpasswd)`，没有认证结果缓存；组列表逗号分隔；URL 指定非成员组是拒绝而非回落。
- `cisco-client-compat` 会强制 `dtls-legacy=true` 和 `select-group-by-url=true`；`match-tls-dtls-ciphers` 与 `dtls-legacy` / `cisco-client-compat` 同时为真会直接退出。
- `occtl --json show user` 常用键包括 `TLS ciphersuite`、`DTLS cipher`、`Routes`、`No-routes`、`iRoutes`、`Split-DNS-Domains`、`Restricted to routes`。
- 空 Routes 在文本模式下会显示 `Routes: defaultroute`。

## 9. 构建包漂移（需后续单独处理）

当前仓库存在新旧两套部署逻辑，未在本次 `ocserv.conf` 主配置审计中直接改动：

1. `/root/Note/ocserv/build/ocserv_config.tar.gz`
   - 内含 `etc/ocserv/config-per-group/`，布局与最终配置一致。
   - 但其 `etc/ocserv/ocserv.conf` 仍是旧 1.4 风格：`udp-port = 0`、`config-per-group = /etc/ocserv/group`、无 DTLS-PSK。
2. `/root/Note/ocserv/build/ctl.sh`
   - 仍使用 `${ConfigPath}/group`。
   - 与 tarball 的 `config-per-group/` 不一致。
3. `/root/Note/ocserv/ocserv_install.sh`
   - 写死 `OCSERV_VERSION="1.4.0"`。
   - 下载路径仍含大写 `Ocserv/`，与远程重命名后的小写 `ocserv/` 不一致。
4. `/root/Note/ocserv/ocserv/ctl.sh`
   - 已使用 `config-per-group/`，与最终配置一致。

建议后续将 `build/` 与 `ocserv_install.sh` 统一到 1.6.0 + 小写路径 + `config-per-group/` + `config-per-user/`，否则按旧安装脚本部署仍会回退到旧行为。

## 10. 变更清单

- `/root/Note/ocserv/ocserv/ocserv.conf`：优化后的主配置。
- `/root/Note/ocserv/ocserv/ocserv.conf.orig`：远程原始配置备份，用于差分复现。
- `/root/Note/ocserv/ocserv/config-per-user/README`：解释 per-user 与 per-group 必须拆开。
- `/root/Note/ocserv/ocserv/debug.sh`：修正分组目录路径。
- `/root/Note/ocserv/ocserv/perf-test.sh`：修正分组目录路径。
- `/root/Note/ocserv/ocserv/TEST-REPORT.md`：本报告。
- `/root/Note/ocserv/lab/run-lab.sh`：一键启动测试环境。
- `/root/Note/ocserv/lab/tests.sh`：10 项真实断言。
- `/root/Note/ocserv/lab/check-conf.py`：静态审计器。
- `/root/Note/ocserv/lab/baseline-1.6.0.json`：审计器所需选项快照。
- `/root/Note/ocserv/lab/observations-1.6.0.json`：本次实测基线数据。
