# OxiDNS 分流解析配置

OxiDNS 1.7.x 的生产配置：境内 DoH + 境外 DoH 双上游、geosite/geoip 分流、本地 hosts、
响应缓存、地址测速优选、境外 AAAA 抑制，以及 geosite/geoip 规则的定时下载与热重载。

- 配置文件：[`config.yaml`](config.yaml)（路径以 `/etc/oxidns` 为基准，面向 Linux / 容器部署）
- 规则清单：`rules/hosts.txt`、`rules/cegn_cn.txt`（手工维护，入库）
- 规则数据：`rules/geosite.dat`、`rules/geoip.dat`（28MB 级，由 `download` 插件在部署机上下载，
  已用 `.gitignore` 排除、不入库。注意 `startup_if_missing: true` 只在文件**缺失**时下载，
  存在但为 0 字节的占位文件不会被刷新，也不会报错——部署机上直接删掉空文件让插件拉取）

---

## 1. 分流决策表

| 请求 | 处理 | 上游 | 位置 |
| --- | --- | --- | --- |
| 客户端不在内网段 | 直接 `REFUSED`(5) | — | `seq_main` 第 1 条 |
| 命中 `hosts.txt` | 本地应答，TTL 固定 10s | — | `local_hosts`（`short_circuit`） |
| `cegn_cn.txt` 后缀命中 | 只走固定明文上游，不测速 | `udp://1.2.4.8:53`、`udp://210.2.4.8:53`（CNNIC） | `pipe_cegn` |
| `geosite:cn` | 境内 DoH 双发，保留 A/AAAA | `alidns_doh`、`dohpub_doh` | `pipe_direct` |
| `geolocation-!cn` / `geosite:gfw` | 境外 DoH 双发 + AAAA 抑制 | `cloudflare_doh`、`google_doh` | `pipe_proxy` |
| 其他域名（A/AAAA） | 先境内探测，答案含 CN IP 才采纳，否则换境外 | 境内 →（800ms 阈值）→ 境外 | `pipe_fallback_probe` |
| 其他域名的非 A/AAAA（TXT/SRV/HTTPS…） | 走境内 DoH | `upstream_direct` | `seq_main` 末条 `goto pipe_direct` |
| proxy 域名的任意 QTYPE | 仍走境外（proxy 规则不限 QTYPE） | `upstream_proxy` | `pipe_proxy` |

所有上游分支都带 `ttl 60-600`，把上游返回的 TTL 夹到 1 分钟 ~ 10 分钟；
`!has_resp` 时统一 `reject 2`（SERVFAIL），不会返回空答案误导客户端。

## 2. DNS 上游清单

| tag | 地址 | 域名解析方式 | timeout | 连接池 |
| --- | --- | --- | --- | --- |
| `alidns_doh` | `https://dns.alidns.com/dns-query`（阿里云 AliDNS） | `dial_addr: 223.5.5.5` | 5s | `idle_timeout 300` / `min_conns 1` |
| `dohpub_doh` | `https://doh.pub/dns-query`（DNSPod） | `dial_addr: 1.12.12.12` | 5s | `idle_timeout 300` / `min_conns 1` |
| `cloudflare_doh` | `https://cloudflare-dns.com/dns-query` | `dial_addr: 1.1.1.1` | 8s | `idle_timeout 300` / `min_conns 1` |
| `google_doh` | `https://dns.google/dns-query` | `dial_addr: 8.8.8.8` | 8s | `idle_timeout 300` / `min_conns 1` |
| `cnnic_dns_1/2` | `udp://1.2.4.8:53` / `udp://210.2.4.8:53`（CNNIC） | 已是 IP，无需解析 | 2s | UDP 无连接池 |

四条 DoH 上游一律写域名、不写裸 IP：证书签给域名（`dns.alidns.com`、`doh.pub`、
`cloudflare-dns.com`、`dns.google`），用 IP 做 `addr` 会撞上 SNI/证书名不匹配，且 oxidns 没有关闭证书校验的开关。IP 只出现在 `dial_addr` 里，用来避免"解析上游域名要依赖本机 DNS"
的启动环路。境内组用 DoH 的原因：UDP 53 在部分运营商链路上会被劫持或降级，明文查询也拿不到真实视图。
阿里与 DNSPod、Cloudflare 与 Google 各分属不同厂商，避免同源故障。

**2026-12-05 `oxidns probe upstream` 实测（本机出口）**

> 下表是**换上游之前**的旧端点数据：境内 alidns 走自定义接入点、境外两条走自建反代
> （`sdns.ixnic.net` / `pdns.ixnic.net`）。换成官方域名后需重跑
> `oxidns probe upstream <ADDR> --dial-addr <IP> --json` 再更新本表，不要直接引用旧延迟。

| 上游 | 串行基线 | 16 并发 ×2 轮 | 结论 |
| --- | --- | --- | --- |
| `alidns_doh`（dial 223.5.5.5） | 2/2，均值 71ms | 32/32，106ms | supported |
| `dohpub_doh`（dial 1.12.12.12） | 2/2，均值 90ms | 31/32，309ms，1 次 `H2 response error: connection reset` | unstable（本配置只并发 2，可接受） |
| `cloudflare_doh`（bootstrap 解析到 43.174.247.64） | 2/2，均值 821ms | 32/32，655ms | supported（境外链路，延迟符合预期） |

**端到端实测（同机 v1.7.1 full，UDP `:53`，全部无 WARN/ERROR）**：境内 5 个新域名 5/5 命中
`alidns_doh`（`forward_latency_sum_ms` 162ms/5 次）；`www.google.com A` 705ms 返回 8 条 A、
AAAA 被抑制（an=0）、HTTPS(65) 透传；`pve.ixmu.net A` 3ms 走 hosts；`gz.cegn.cn A` 40ms 走校园 DNS；
不存在的域名 `rcode=3`，`fallback_primary_error_total=1` 且 secondary 正常接管。

## 3. 主流程顺序为什么这样排

`seq_main` 的顺序是：**拒绝非内网 → hosts → ip_selector → cache → 分流**。

- `ip_selector` 放在 `cache` 之前（官方推荐）：缓存里存的是原始上游响应，重排在回程完成，
  所以缓存命中也会按最新探测评分返回顺序；否则会被"入缓存那一刻的排序"长期锁死。
  守卫条件 `$match_qtype_ip` / `!$match_qname_cegn` / `!has_resp` 保证：只作用于 A/AAAA、
  不改变 cegn 分支的原策略、hosts 已应答时不再注册钩子。
- `cache` 开启 `short_circuit`：命中即返回，不重复查上游，也不重复执行 `prefer_ipv4`。
  `lazy_cache_ttl: 60` 让过期条目先返回旧值再后台刷新。
- 未命中任何规则的 A/AAAA 用 `fallback` 而不是裸 `sequence`：境内组全挂时 sequence 会把错误
  直接冒泡成 SERVFAIL，不会回退境外；`fallback` 以"分支是否产生 response"判定成败，
  境内报错/无响应立刻放行 secondary，超过 `threshold 800ms` 也会放行。
  `pipe_direct_cn_probe` 里的 `drop_resp` 是这套判定的关键：答案不含中国 IP 就当作"本分支无响应"。
  `threshold` 必须明显小于上游 `timeout`（800ms << 5s），否则等于没有兜底。

## 4. 运行要求

- **bundle**：需要 `standard` 或 `full`。`geosite` / `geoip` provider 与 `ip_selector` 都不在
  `minimal` 里，用 minimal 包启动会报插件未注册。用 `oxidns build-info` 或 `GET /api/build` 确认。
- **端口**：`udp/tcp :53`（DNS，绑所有网卡）、`:80`（管理 API + WebUI，`":80"` 绑成双栈 `[::]:80`）。
- **必须预先手工创建的目录**：`/etc/oxidns/logs`、`/etc/oxidns/cache`。
  `log.file` 和 `cache.dump_file` 的父目录不存在时只告警并停止持久化，不会自动创建。
  （`download` 插件相反，它会自动创建目标目录。）
- **日志文件名带日期后缀**：`rotation.type: daily` 下实际文件是 `oxidns.log.2026-12-05`，
  `max_files: 3` 只保留 3 个历史文件；排查时要按日期后缀找文件，别只 grep `oxidns.log`。
- **工作目录**：相对路径（`./webui`）一律以 `-d/--working-dir` 为基准。`check` 用的 `-d`
  必须和服务启动参数一致，否则规则、日志、dump、WebUI 会指向不同位置。
- **WebUI**：可选。从 release 包里的 `webui/` 解压到 `<工作目录>/webui`，或
  `oxidns upgrade apply -c /etc/oxidns/config.yaml -d /etc/oxidns --webui-dir /etc/oxidns/webui`
  （`--skip-webui` 跳过）。目录缺失只影响 `/` 页面，`/api/*` 正常。

```bash
mkdir -p /etc/oxidns/{logs,cache,webui}
oxidns check -c /etc/oxidns/config.yaml -d /etc/oxidns --graph     # 校验 + 看依赖图
oxidns start   -c /etc/oxidns/config.yaml -d /etc/oxidns -l debug   # 前台诊断
oxidns service install -c /etc/oxidns/config.yaml -d /etc/oxidns
oxidns service start   # 另有 stop / restart / uninstall
```
## 5. 改规则 / 改配置后怎么生效（端点均已实测）

| 改了什么 | 生效方式（实测响应） |
| --- | --- |
| `config.yaml`（插件拓扑、全局字段、`hosts.txt` 内容） | `oxidns check` 后全量 reload：`POST /api/reload` -> `202 {"ok":true,"status":"accepted"}`，用 `GET /api/reload/status` 跟进；或直接 `oxidns service restart` |
| `rules/cegn_cn.txt`、`geosite.dat`、`geoip.dat` | provider 级热重载：`POST /api/plugins/set_site_cegn/reload`、`/api/plugins/set_site_cn/reload`、`/api/plugins/set_site_proxy/reload`、`/api/plugins/set_ip_cn/reload` -> `200` |
| 重新拉取规则 + 热重载一条龙 | `POST /api/plugins/cron_refresh/jobs/refresh_rules_job/run` -> `202 {"ok":true,"status":"started","trigger":"manual"}`（等价于 cron 的 12 小时任务） |
| 只触发下载 | `GET /api/plugins/task_rule_download/downloads` 看清单，`POST /api/plugins/task_rule_download/download`（`{}` 全部 / `{"index":0}` 单项）。下载完不会自动生效，仍要重载 provider |
| 清缓存 | `GET /api/plugins/cache_main/flush` -> `{"ok":true,"cleared_entries":N}`（注意是 **GET**，POST 返回 404）；`GET /api/plugins/cache_main/entries` 看条目 |
| 健康检查 | `GET /api/healthz` -> `ok`（只证明 API 起来了）；`GET /api/readyz` -> `ready`（插件初始化 + server 已启动）；`GET /api/health`、`GET /api/build` 看版本/bundle；`GET /api/logs` 直接取日志缓冲 |

```bash
CURL='curl -s -u admin:password'
$CURL http://127.0.0.1/api/readyz
$CURL -X POST http://127.0.0.1/api/plugins/set_site_cn/reload
$CURL -X POST http://127.0.0.1/api/plugins/cron_refresh/jobs/refresh_rules_job/run
$CURL -X POST http://127.0.0.1/api/reload
$CURL http://127.0.0.1/api/metrics | grep -E 'forward_|fallback_|cache_|ip_selector_'
```

> **`hosts` 不是 provider**：`POST /api/plugins/local_hosts/reload` 实测 404，`oxidns check` 阶段把
> `$local_hosts` 交给 `reload_provider` 也会报 `expects provider plugin, but 'local_hosts' is
> executor (type 'hosts')`。改 `hosts.txt` 只能全量 reload 或重启服务。

## 6. 值得知道的取舍与坑

1. `concurrent: 2` + `prefer_positive`：**每个查询对境内两条 DoH 各发一份，QPS 翻倍**。
   完整正响应先到先返回；NXDOMAIN/NODATA/SERVFAIL 会等两条都结束（最坏接近 `timeout`）。
   实测不存在的域名约 1.5s。想压低负响应延迟可改 `balanced`（负响应只等 100ms 宽限窗），
   代价是偶发采到境内假阴性。
2. `dial_addr` 与 `bootstrap` 互斥（同时配置时 `bootstrap` 被忽略），本配置四条 DoH 全部用
   `dial_addr` 钉各自官方 anycast（223.5.5.5、1.12.12.12、1.1.1.1、8.8.8.8，长期稳定）。
   境外两条刻意不写 `bootstrap`：境外域名交给境内 resolver 解析有污染风险，且 `doh.pub` 一类
   A 记录 TTL 只有 15s 左右、经常换地址段，用 `bootstrap` 会反复触发
   `Upstream IP address changed, refreshing connection pool` 并重建 H2 连接池（握手重做、延迟抖动）。
   `dial_addr` 的代价是服务方换 IP 后整条上游静默失效：2026-12-05 就在自建反代域名
   `pdns.ixnic.net` 上实测到过——它已从 162.159.36.x 迁到 43.174.246.64 / 43.174.247.64（TTL 约 35s），
   钉死旧 IP 会收到 TLS `fatal alert: HandshakeFailure` 并产生 `Failed to prefill PipelinePool` 告警。
   钉 IP 前先用 `oxidns probe upstream <ADDR> --dial-addr <IP>` 验证。
3. `min_conns: 1` 确实对 DoH 生效（启动即预填 H2 连接，失败时会看到
   `Failed to prefill PipelinePool`）。带 `bootstrap` 的上游启动日志里那条
   `Creating ReusePool ... min_size=0 max_size=1` 只是 bootstrap 占位池，首次解析出 IP 后会换成
   真正遵循 `min_conns`/`idle_timeout` 的池，不是配置失效。
   `enable_pipeline` 只对 TCP/DoT 有意义，配在 DoH 上是空操作。
4. `enable_http3` / `h3://` 未实测，暂未启用；境内链路的 QUIC/UDP 443 连通性不确定，验证后再改。
5. `hosts` 命中的应答 TTL 固定 10 秒（不受 `ttl 60-600` 影响，`short_circuit` 已收口）；
   名字命中但请求家族没有地址时返回 NODATA（NoError + 空 Answer + SOA），**不会**回退上游。
   无前缀规则等价 `full:`（精确名，不含子域），要覆盖子域写 `domain:ixmu.net 10.0.0.10`。
6. `api.http.listen: ":80"` 绑所有网卡（`[::]:80`）、口令明文。公网机器请改 `127.0.0.1:80` 或配 `ssl`。
   用环境变量替换（`password: "${OXIDNS_API_PASSWORD:-password}"`）注意：整段标量恰好是一个占位符时
   会再做一次 YAML 1.2 类型恢复，纯数字 / `true` 形态的口令会让 `api.http` 反序列化失败（已实测），
   口令至少含一个字母才安全。
7. `ip_selector` 用 `best_within_budget` + `top_n: 0`：只按实测延迟重排、不裁剪记录；探测走
   `tcp:443`/`tcp:80`，评分有缓存，不是每次查询都重测（实测 `ip_selector_probe_total` 每个方法 12 次，
   `ip_selector_selected_total{source="cache"}` 说明命中缓存时用的是已有评分）。cegn 分支刻意跳过测速优选。
8. `prefer_ipv4_proxy.probe_executor: upstream_proxy`（写不带 `$` 的普通 tag）：A 记录存在性探针
   复用境外上游，因此每个 AAAA 抑制判断也会双发 DoH。
9. `ttl 60-600` + 缓存 `max_positive_ttl: 600`：短 TTL 记录（CDN 常见 1~30s）被抬到 60s，
   换取上游压力可控；对 HTTP/3 Alt-Svc、CDN 快速调度敏感的域名可适当放宽。
10. 指标口径：`forward_upstream_success_total` 只统计被 selection 采纳的那份响应（快速正响应只计胜者，
    等全部上游的负响应会两边都计），所以两条上游计数不相等 **不等于** 另一条故障；判断故障看
    `forward_upstream_error_total` / `forward_upstream_timeout_total` 和 `forward_error_total`。
11. `download` 失败只写 WARN 且不阻断后续项；下载是先写隐藏临时文件再原子改名（形如
    `.geosite.dat.<ns>.tmp`），进程被强杀会在 `rules/` 留下残留 —— 已被 `.gitignore` 的 `*.tmp` 覆盖，
    看到它不会污染仓库，但要手工删掉。

## 7. 排障速查

| 现象 | 先看 |
| --- | --- |
| 全部查询 SERVFAIL | `forward_upstream_error_total`/`forward_upstream_timeout_total`；`GET /api/logs` 第一条因果错误 |
| 境外域名首查很慢 | `Failed to prefill PipelinePool`、`Upstream IP address changed, refreshing connection pool` |
| 不存在的域名很慢 | `prefer_positive` 在等两条上游都结束，属预期；可换 `balanced` |
| 缓存像没生效 | `cache_hit_total` / `cache_miss_total` / `cache_skip_total`；确认 `cache/` 目录已预建（dump 写不进去只告警） |
| 规则改了没反应 | 见第 5 节：`hosts.txt` 必须全量 reload；geosite/geoip 走 provider reload 或 cron 任务 |
| 怀疑某条上游 | `oxidns probe upstream <ADDR> [--dial-addr IP 或 --bootstrap 223.5.5.5:53] --json` |
| 启动即报插件未注册 | bundle 不是 standard/full：`oxidns build-info` / `GET /api/build` |

## 8. 变更记录

- **2026-12-05**
  - 境内组改用 DoH：`https://27392-83x0sdjb1pr64hnc.alidns.com/dns-query`（`dial_addr 223.5.5.5`）
    与 `https://doh.pub/dns-query`（`dial_addr 1.12.12.12`），替代原明文 UDP 上游。
  - `cloudflare_doh` 由 `dial_addr` 回退为 `bootstrap` + `bootstrap_version: 4`（实测服务 IP 已迁移）。
  - 精简 `config.yaml` 注释：删除分隔横幅、默认值清单与实测流水账（148 -> 57 行），只保留部署踩坑要点。
  - **上游全部改为各家官方 DoH 域名**：`dns.alidns.com`（阿里）、`doh.pub`（DNSPod）、
    `cloudflare-dns.com`（Cloudflare）、`dns.google`（Google）；自建反代 `sdns.ixnic.net` /
    `pdns.ixnic.net` 与 AliDNS 自定义接入点下线（后者留作注释备查），`vpc_doh` 更名为 `cloudflare_doh`、
    原 `cloudflare_doh` 位置改为 `google_doh`。四条统一 `dial_addr`，不再使用 `bootstrap`。
  - 校园组上游换成 CNNIC 明文 UDP（`cnnic_dns_1/2` = `1.2.4.8` / `210.2.4.8`），取代 `59.215.244.10/11`。
  - 规则数据不再入库：`geosite.dat` / `geoip.dat` 从版本控制移除并由新增的 `oxidns/.gitignore`
    排除（含 `logs/`、`cache/`、`webui/`、`*.tmp`），仓库体积回落、也不再产生 28MB 级 diff。
  - `ip_selector` 上移到 `cache` 之前并加 QTYPE/cegn/`has_resp` 守卫；未知域名分支由裸 sequence 改为
    `fallback_direct_proxy`（`threshold 800`）。
  - 新增 `.gitignore`（排除 28MB 规则数据、日志、dump、webui、升级缓存）与本 README；
    全部决策与实测数据写入 `config.yaml` 注释。