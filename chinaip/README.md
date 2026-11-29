# chinaip：自动整理「中国 IP」与各运营商 IP 列表

只用公开权威数据自动重建 **中国 IP 全表** 和 **中国移动 / 中国电信 / 中国联通 / 中国广电 / 中国教育网 / 中国科技网** 六个运营商列表，每天可全量重算，不依赖任何人工维护的名单。

- 数据源全部公开：5 个 RIR 登记表 + APNIC WHOIS/IRR 转储 + BGP 全表（RouteViews）+ CERNET 维护的 ip.cn 境内分配表 + 第三方参考列表（仅旁证）。
- **零第三方依赖**：只用 Python 3.9+ 标准库（连 `requests` 都不用），任何有 `python3` 的机器直接跑。
- 产出 txt / csv / RouterOS / ipset / nftables，并自带交叉校验报告与审计文件。

```
python3 chinaip.py update                  # 下载 + 重建 + 校验（日常只用这一条）
python3 chinaip.py build                   # 不联网，用 .cache 里的缓存重建
python3 chinaip.py query 114.114.114.114   # 查某个 IP 在哪些列表里
python3 chinaip.py query AS4134            # 查某个 ASN 归属与宣告规模
```

首次联网构建约 5 分钟（瓶颈是 BGP 全表，约 90MB 压缩 / 1.5GB 明文）。

---

## 1. 为什么不能只用一份现成名单

网上流传的中国 IP 列表基本都是「某人手工维护的一份 CIDR 文本」，问题是：

1. **谁维护**——IP 每天都在转手、拆分、重新分配，手工表会越用越旧；
2. **怎么分的**——绝大多数列表只给结果不给依据，出错时无从修正；
3. **运营商归属怎么定**——同一段地址可能「电信登记、联通承载、移动出口」，靠人工判断必然互相抄。

本项目把「判定」和「依据」都拆开，每一步都可追溯到具体某条 WHOIS 对象或某条 BGP 宣告，错了就改规则、重算即可，不需要维护数据本身。

## 2. 两条互不相同的判定轴

这是整个设计的地基：**「是不是中国地址」和「属于哪个运营商」是两个独立问题**，混在一起就会把「电信登记但联通承载」这种段判飞。

### 轴 A：是不是中国地址（决定 `china/ipv4.txt`）

按并集累加，再减手工剔除：

| # | 依据 | 说明 |
|---|---|---|
| 1 | RIR delegated-stats 中 `cc=CN` 的分配 | 唯一权威依据，覆盖约 3.43 亿 IPv4 地址、2034 段 IPv6 |
| 2 | ip.cn（CERNET 境内分配表）判定为境内 | 境内机器才拉得到；境外自动跳过 |
| 3 | 参考列表判定为境内（`reference.mode=china`） | 只用它判「境内」，不允许它判运营商 |
| 4 | **无任何 RIR 登记**、但由境内 ASN 作为 origin 宣告（仅 IPv4） | 补「从境外 RIR 买到的 PI 空间在国内宣告」这类情况；明细见 `audit/announced-not-registered.txt` |
| 5 | 手工 `manual_include_v4/v6` | 已知特例 |
| − | 手工 `manual_exclude_v4/v6` | 例如 `1.202.161.153/32`（境内登记但实际在境外使用） |

可选：`china.include_whois_country_cc=true` 把 WHOIS `country:CN` 也并进轴 A。**默认关闭，实测是坑**，见 §4。

`exclude_asn` 里的 ASN（45102 / 142111 / 134963，阿里云系）不作为第 4 条的依据——它们宣告大量海外段，否则会把阿里云新加坡、硅谷的段拽进中国表。

### 轴 B：属于哪个运营商（决定六个运营商列表）

同一前段有多条证据时，按「证据等级」从高到低消解，等级相同则更长前缀优先，再同级则按 `operators.json` 里的 `priority`：

| rank | 证据 | 来源 |
|---|---|---|
| 1 | 手工规则 | `operators.json` 里点名的 `prefixes` / `asn` |
| 2 | WHOIS / IRR 注册 | `inetnum`/`inet6num` 的 `descr`·`org`·`mntner`、`route`/`route6` 的 `descr`、`aut-num` 的 `as-name` |
| 3 | ip.cn / 参考列表 | 仅在 `reference.mode=merge` 时参与 |
| 4 | BGP **origin** ASN | RIB 路径最右端 |
| 5 | BGP **AS_PATH 第一跳**是可信国内骨干 | `china.trusted_backbone_asn`，用于补 origin 是中小 ISP 的情况 |
| 9 | 只有登记事实，判不出运营商 | 留在 `china/` 里，进 `audit/china-other-operator.txt` |

冲突消解用「刷漆」实现：所有标签按 `(rank, -前缀长度, -priority)` 排序，先刷的高优先级占位，后来的只能刷剩余空隙，因此**六个运营商列表天然互斥，且并集 ⊆ china 列表**（`verify` 会强制检查这条包含关系）。

> 「教育网经电信线路转接」仍然是教育网：origin ASN 是 rank 4，转接回溯是 rank 5，都低于教育网自己的注册信息（rank 2）。想让宣告压过注册，加 `--prefer-transit`。

## 3. 数据源

| 源 | 作用 | 地址 | 境外可达 | 失败时 |
|---|---|---|---|---|
| RIR delegated-stats ×5 | 轴 A 主依据 + 境内 ASN 名单 | `ftp.apnic.net`、`ftp.ripe.net`、`ftp.arin.net`、`ftp.lacnic.net`、`ftp.afrinic.net` 的 `delegated-*-extended-latest` | ✅ | 硬失败 |
| APNIC WHOIS 转储 | 轴 B 最强证据（rank 2） | `ftp.apnic.net/apnic/whois/apnic.db.{inetnum,inet6num,route,route6,aut-num}.gz` | ✅ | 硬失败 |
| RIPE WHOIS 转储 | 同上（RIPE 区的 CN 记录） | `ftp.ripe.net/ripe/dbase/split/ripe.db.inetnum.gz`（223MB） | ✅ | 默认关闭，`--all-whois` 打开 |
| `asn.txt` | ASN → 名称，给未匹配 ASN 审计用 | `ftp.ripe.net/ripe/asnames/asn.txt` | ✅ | soft_fail |
| BGP 全表 | 轴 B 的现实证据（rank 4/5）、轴 A 第 4 条 | `archive.routeviews.org/route-views4/bgpdata/`（默认 1 个视图）、`data.ris.ripe.net/rrc00/` 备用 | ✅ | 可用 `--rib` 指向本地 dump |
| ip.cn 境内分配表 | 唯一直接给中文运营商名的公开源 | `download.ip.cn/cernet/{ipv4,ipv6}` | ❌ 境内机可达 | soft_fail，自动跳过 |
| 参考列表（旁证） | 交叉校验覆盖率、判境内 | `raw.githubusercontent.com/gaoyifan/china-operator-ip/ip-lists/` | ✅ | soft_fail |

RIR stats 的两个解析陷阱：IPv4 行的 size 字段是**地址个数**（1024 → /22），IPv6 行的同名列是**前缀长度**（`2408:8000::|29` 表示 `2408:8000::/29`）；`status=available` 的行要跳过，否则会把未分配的聚合大块当成已分配。

## 4. 两个被实测数据否决的想法

写下来免得以后又有人（包括我）提出来。

**① WHOIS 的 `country:CN` 不能当境内依据。** APNIC 每个 `inetnum`/`inet6num` 都有 `country:` 字段（实测 cc 缺失率 0），看起来比 `descr` 更结构化。但它是**注册机构所在国**，不是 IP 使用地：相对「RIR 登记为 CN ∪ 参考库」，`country:CN` 额外多出 257 段 / 847 万个地址，按所属登记记录的国家分组是 `SG 47 段 845 万` · `HK 118 段 1.4 万` · `AU 46 段 4.8 千`，其余十国合计不到 3.4 千——也就是说多出来的几乎全是境外注册商的假阳性。典型例子：`43.0.0.0/10`（父记录 cc=SG，1989 年分配）、`8.128.0.0/11` + `8.160.0.0/11`（阿里云海外，父 `8.128.0.0/10` cc=SG）、`170.33.0.0/22`、`206.109.70.0/23`、`163.8.34.0/23`。
因此该特性保留为可选项 `include_whois_country_cc`，**默认 false**，打开时构建日志和 `stat.json` 会单独报告它贡献了多少地址（`counts.whois_country_cc_v4`）。

**② 从 inetnum 文本再挖一层运营商标签的回调。** 设想是：对 cc=CN 但没匹配上任何运营商的 `descr`，交给一个回调去补。实测这些段本来就都在轴 A 的境内依据里（`country:CN` 覆盖率 100%），且剩下的确实是 FITI、DXTNET、火山引擎、SKYUNNET、CHINACACHE、GWBN（长城宽带）、Netease 一类中小 ISP / 云厂商——它们不属于六家，判成「未定运营商」是正确行为，回调只会引入误判。方案已放弃。

## 5. 输出结构

```
data/
├── china/                  ipv4.txt  ipv6.txt  ipv46.txt  ipv4.csv  ipv6.csv
├── china-telecom/          同上五份
├── china-unicom/
├── china-mobile/
├── china-broadcast/        中国广电
├── china-cernet/           中国教育网
├── china-cstnet/           中国科技网
├── formats/
│   ├── ipset/china.tar     ipset create + add 脚本（逐条，避免单条命令超长）
│   ├── nft/                nft add element，按 16 地址族分块（v6 set 必须指定 family）
│   └── routeros/           /ipv6 address add address=... 条目
├── audit/
│   ├── sources.json        每个源的状态、耗时、错误摘要
│   ├── asn-owner.txt       ASN → 运营商（含宣告前缀数），含未匹配的境内 ASN
│   ├── conflicts.txt       多标签冲突前缀与消解结果
│   ├── china-other-operator.txt  境内但判不出运营商的段
│   ├── cn-asn-unmatched.txt      境内 ASN 但规则没覆盖（补规则从这里开始）
│   └── announced-not-registered.txt  无登记但由境内 ASN 宣告的段
├── report.md               规模、来源状态、证据分布、与参考库交叉校验
├── stat.json               机器可读版
└── last-build.txt          一行：成功构建的关键数字（给监控用）
```

各列表**彼此独立**：运营商列表被 `china` 列表包含，但 `china` 不会被运营商列表挖洞（一段地址既是「中国」又是「电信」是正常的）。要「仅中国且不属于六个运营商」的段，用 `china` 减去六个运营商列表的并集（`audit/china-other-operator.txt` 已直接给出）。

## 6. 校验（防「悄悄变小」）

`build` 结束会跑 `verify()`，任一项不过则退出码非 0（cron / CI 会因此告警）：

- 每个列表的规模下限（中国 ≥ 3.40 亿 IPv4、≥ 2000 段 IPv6，各运营商分别设线）
- 六个运营商列表对 `china` 的包含关系必须 0 违例（互斥性由算法保证，包含性靠这一步验证）
- 「境内但判不出运营商」占比 ≤ 45%（当前 18.0%）
- **与上一次构建相比中国 IPv4 跌幅 ≤ 15%**：防止上游改版 / 解析回归导致列表一夜少一半
- 至少有一个数据源成功

阈值按 2026-11 的实测值留了余量，写在 `config/sources.json` 的 `verify` 段，跑半年后要重新校准。

## 7. 命令行

| 命令 | 说明 |
|---|---|
| `update`（默认） | 下载全部启用的源并重建 |
| `fetch` | 只下载到 `.cache`，不解析（先攒缓存再离线跑） |
| `build` | 完全离线，只用缓存重建 |
| `verify` | 不重建，只按现有 `data/stat.json` 复跑校验 |
| `report` | 从 `stat.json` 重新渲染 `report.md` |
| `query <IP\|ASn>` | 查询地址命中的所有列表 / 查询 ASN 归属与宣告数 |

常用开关：`--no-bgp`（跳过 BGP，快很多但归属变差）、`--no-whois`（跳过 WHOIS 转储）、`--all-whois`（连 RIPE 223MB 也拉）、`--prefer-transit`（宣告优先于注册）、`--ref-mode audit\|china\|merge`、`--formats txt,csv,rsc,ipset,nft`、`--rib <file>`（用本地 MRT 全表）、`--cache`、`--out`、`--config`、`--operators`、`--offline`、`--timeout`。

## 8. 配置

`config/operators.json` 是全部规则，六家运营商各一段：

| 字段 | 含义 |
|---|---|
| `patterns` | 正则，匹配 WHOIS/IRR 里的 `descr`/`org`/`as-name`/`remarks` |
| `anti` | 反向词，命中即否决（如「telecom egypt」），先于 `patterns` 判 |
| `mntainers` | 匹配 `mntner`/`owner` 类字段 |
| `asn` / `asn_exclude` | 归属 ASN 白名单 / 其中的例外 |
| `prefixes` | 手工点名的前缀，rank 1 |
| `priority` | 同 rank 内的裁决顺序：教育网 90 > 科技网 85 > 广电 80 > 移动 70 > 电信 60 > 联通 50 |

裸词（无正则元字符）会自动加词边界，避免 `EDU` 命中 `EDUCATION-CITY`；`CN` 的判定只看 `cn_country_codes=["CN"]`，所以**港澳台地址不混进来，也不单独列出**。

已知假阳性：教育网没有独立 ASN 时可能显示为「电信转接」；广电的宽带 + 移动两张网在 WHOIS 里用不同名（CBN / China Broadnet / 广电），靠多组 `patterns` 兜。

## 9. 部署

### Debian 13（推荐，境内机器收益最大）

```
sudo bash deploy/bootstrap.sh            # 装依赖 → 同步到 /opt/chinaip → 源可达性自检 → 跑单测 → 装 timer
```

- `deploy/chinaip.service` + `deploy/chinaip.timer`：每天 04:17 + 最长 15 分钟随机抖动（RIR 数据 00:00 UTC 后更新），`Persistent=true` 保证漏跑补一次。
- `run.sh` 是入口：`flock` 防并发、失败重试 3 次、日志写 `logs/`、成功后执行 `CHINAIP_POSTHOOK`。支持 `run.sh [update|build|fetch]`。
- 环境变量：`CHINAIP_PYTHON`、`CHINAIP_FORMATS`、`CHINAIP_RIB`、`CHINAIP_POSTHOOK`、`CHINAIP_LOGDIR`。
- 手动：`systemctl start chinaip.service`；日志：`journalctl -u chinaip.service -f`。
- 想要 crontab：`17 4 * * * /opt/chinaip/run.sh >> /opt/chinaip/logs/cron.log 2>&1`

### GitHub Actions

`.github/workflows/update.yml`：UTC 20:17（北京 04:17）跑一次，装完直接跑单测再构建，产物上传 artifact 并强推到 orphan 的 `data` 分支供 raw 下载。境外 runner 拉不到 ip.cn（会自动跳过），其余源可达。

### 境内 Linux 值得做的三件事

1. 打开 `ipcn.enabled`——`download.ip.cn/cernet/*` 是唯一直接给中文运营商名的公开源，境外访问不到，目前构建只能软跳过；
2. 用本机或本机的 route-server dump 通过 `CHINAIP_RIB` 喂 BGP 全表，比跨境拉 90MB 快得多，还能同时用 RIS `rrc00` 等多视图取并集，减少单视图偏差；
3. 就在机器上验收 `ipset` / `nftables` / RouterOS 规则（能 build 不代表能 load）。

## 10. 开发

```
python3 -m unittest discover -s tests      # 55 个用例，全部离线，1 秒内
```

- `tests/test_net.py` — 区间集合、CIDR 拆分/合并/挖洞（`IntervalSet`）
- `tests/test_sources.py` — 手写 MRT 字节流（TABLE_DUMP_V2）、RIR stats、WHOIS 对象、ip.cn、参考列表解析
- `tests/test_classify.py` — 运营商正则、`anti`、ASN 表、假阳性用例
- `tests/test_pipeline.py` — mini 全量数据源跑通 `build`，验证两条轴、转接不抢归属、互斥性、手工增删、审计文件、`query`

| 文件 | 职责 |
|---|---|
| `chinaip.py` | 编排：六步加载 → 刷漆消解 → 汇总两条轴 → 写文件 + 校验 |
| `lib/lib_net.py` | 区间集合 `IntervalSet`：CIDR ↔ 区间互转、union/minus/insert 挖洞 |
| `lib/lib_sources.py` | 每个源一个解析器，全部生成器流式（1.5GB 的 RIB 不全进内存） |
| `lib/lib_classify.py` | `Operator` / `Classifier`：正则、ASN、mntner 匹配 |
| `lib/lib_output.py` | txt/csv/RouterOS/ipset/nft 渲染、`report.md`、`stat.json` |

内存峰值出现在 inetnum 扫描（约 400MB）和 RIB 解析（约 500MB），2GB 内存的 VPS 够用；`IntervalSet` 存的是区间而非 CIDR 列表，最终 5 千多条前缀只占几十 KB。

## 11. 署名

- 参考交叉校验：[gaoyifan/china-operator-ip](https://github.com/gaoyifan/china-operator-ip)（`ip-lists` 分支，MIT）——本项目把它当旁证，当 `mode=china` 时参与境内判定，`mode=merge` 时以 rank 3 参与运营商归类，请在下游保留其署名。
- 境内分配表：ip.cn / CERNET。
- BGP 全表：University of Oregon [RouteViews](http://www.routeviews.org/)、RIPE [RIS](https://www.ris.ripe.net/)。
- 登记与转储：APNIC / RIPE NCC / ARIN / LACNIC / AFRINIC。