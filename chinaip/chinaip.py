#!/usr/bin/env python3
"""chinaip：自动整理中国 IP 列表与中国移动 / 电信 / 联通 / 广电 / 教育网 / 科技网 IP 列表。

用法：
    python chinaip.py update              # 下载最新数据 + 重建（日常用这一条）
    python chinaip.py build               # 不联网，用 .cache 里的缓存重建
    python chinaip.py fetch               # 只下载
    python chinaip.py query 114.114.114.114   # 查 IP 或 ASN 归属
    python chinaip.py report              # 重新渲染 data/report.md

判定分两条独立的轴：
  轴 A（是不是中国地址）= RIR 登记表 cc=CN
                          ∪ ip.cn/参考库判定为境内
                          ∪ 无任何登记信息但由可信国内骨干 ASN 宣告（仅 IPv4）
                          ∪ 手工补充 - 手工剔除
                        （WHOIS country:CN 可选并入，默认关闭：那是注册机构所在国，不是 IP 使用地）
  轴 B（属于哪个运营商）  = 同一地址段有多条证据时按"证据等级"消解，
                          手工(1) > WHOIS/IRR 注册(2) > ip.cn 或参考库(3)
                          > BGP origin(4) > BGP 转接回溯(5)；同级按更长前缀优先。
这样"教育网经电信线路转接"仍然是教育网，"电信登记、由联通承载"按登记归电信。
"""
from __future__ import annotations

import argparse
import datetime
import ipaddress
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "lib"))
import lib_net as L                                     # noqa: E402
import lib_sources as S                                 # noqa: E402
from lib_classify import Classifier                     # noqa: E402
import lib_output as O                                  # noqa: E402

RANK_MANUAL = 1        # operators.json 里显式 prefix / ASN、manual_include
RANK_REG = 2           # WHOIS inetnum、IRR route、aut-num
RANK_GEODB = 3         # ip.cn、参考库（merge 模式）
RANK_BGP_ORIGIN = 4    # BGP origin ASN
RANK_BGP_TRANSIT = 5   # BGP AS_PATH 第一跳可信国内运营商
RANK_BARE = 9          # 只有登记事实，判不出运营商

EVIDENCE_NAME = {RANK_MANUAL: "手工规则", RANK_REG: "WHOIS/IRR 注册",
                 RANK_GEODB: "ip.cn/参考库", RANK_BGP_ORIGIN: "BGP origin",
                 RANK_BGP_TRANSIT: "BGP 转接回溯"}


def log(msg: str = "") -> None:
    print(msg, flush=True)
    sys.stdout.flush()


class Builder:
    def __init__(self, ops_cfg: dict, src_cfg: dict, args) -> None:
        self.args = args
        self.ops_cfg = ops_cfg
        self.src_cfg = src_cfg
        self.clf = Classifier(ops_cfg)
        self.china_cfg = ops_cfg.get("china", {})
        self.max_hops = int(ops_cfg.get("max_hops", 2))
        self.cn_cc = {c.upper() for c in self.ops_cfg.get("cn_country_codes", ["CN"])}
        cache = args.cache or src_cfg.get("cache_dir", ".cache")
        self.ft = S.Fetcher(cache, offline=args.offline, log=log)
        self.trusted = {int(a) for a in self.china_cfg.get("trusted_backbone_asn", [])}
        self.exclude_asn = {int(a) for a in self.china_cfg.get("exclude_asn", [])}
        self.t_start = time.time()
        self.source_status: list[dict] = []
        self.conflict_lines: list[str] = []
        self.audit_extra: dict[str, str] = {}
        self.other_v4 = 0
        self.multi_label_prefixes = 0
        self.china4 = L.IntervalSet(L.IPV4)
        self.china6 = L.IntervalSet(L.IPV6)
        self.lists: dict[str, tuple] = {}
        self.bgp_stats = {"records": 0, "used": 0, "prefixes": 0, "collectors": []}

        # 轴 A
        self.reg_any4 = L.IntervalSet(L.IPV4)       # 全球 IPv4 登记，用来找"无登记空间"
        self.reg_cn4 = L.IntervalSet(L.IPV4)
        self.reg_cn6 = L.IntervalSet(L.IPV6)
        self.geodb4 = L.IntervalSet(L.IPV4)         # ip.cn / 参考库判定境内
        self.geodb6 = L.IntervalSet(L.IPV6)
        self.unreg4 = L.IntervalSet(L.IPV4)         # 无登记但由国内骨干宣告
        # WHOIS 对象自带的 country:CN（RIR 统计表按分配块标 cc，转分配/legacy 常漏，这里补齐）
        self.whois_cc4 = L.IntervalSet(L.IPV4)
        self.whois_cc6 = L.IntervalSet(L.IPV6)
        # 轴 B
        self.labels: list[tuple] = []
        self.label_dropped = 0
        # ASN 知识
        self.cn_asns: set[int] = set()
        self.asn_owner: dict[int, tuple[str, str]] = {}
        self.asn_name: dict[int, str] = {}
        self.asn_prefixes: dict[int, int] = {}
        self.unmatched_cn_asn: dict[int, int] = {}
        # 参考库（只作旁证）
        self.ref_sets: dict[str, tuple[L.IntervalSet, L.IntervalSet]] = {}
        self.ref_mode = (src_cfg.get("reference", {}) or {}).get("mode", "audit")

        # paint 容器
        self.painted = {4: L.IntervalSet(L.IPV4), 6: L.IntervalSet(L.IPV6)}
        self.op_sets: dict[str, dict[int, L.IntervalSet]] = {
            o.key: {4: L.IntervalSet(L.IPV4), 6: L.IntervalSet(L.IPV6)}
            for o in self.clf.operators}
        self.priority = {o.key: o.priority for o in self.clf.operators}
        self.by_rank: dict[str, dict] = {}

    # ------------------------------------------------------------------
    # 采集：把每个数据源变成统一记录
    # ------------------------------------------------------------------
    def note_source(self, name: str, status: str, detail: str = "") -> None:
        self.source_status.append({"name": name, "status": status, "detail": detail})
        log("    %-28s %s %s" % (name[:28], status, detail))

    def add_label(self, rec: dict) -> None:
        """WHOIS / IRR / ip.cn / 参考库的 prefix 记录 -> 待刷漆标签。"""
        op = rec.get("op")
        if not op or rec.get("kind") != "prefix":
            self.label_dropped += 1
            return
        fam, s, e = L.net_to_range(rec["net"])
        rank = rec.get("rank", RANK_REG)
        self.labels.append((rank, rec["net"].prefixlen, self.priority.get(op, 0),
                            fam, s, e, op, rec.get("src", ""), rec.get("note", "")))

    def add_asn_label(self, rec: dict) -> None:
        asn = rec.get("asn")
        if not asn or rec.get("kind") != "asn":
            return
        cc = (rec.get("cc") or "").upper()
        if cc in self.cn_cc:
            self.cn_asns.add(asn)
        key = rec.get("op")
        if key and asn not in self.asn_owner:
            self.asn_owner[asn] = (key, rec.get("src", ""))

    def add_whois_file(self, name: str, cfg: dict, parser, extra=(),
                       collect_cc: bool = False) -> None:
        if not cfg.get("enabled", False) and not getattr(self.args, "all_whois", False):
            log("  跳过 %s（未启用）" % name)
            return
        url = cfg["url"]
        log("  下载 %s" % url)
        p = self.ft.get(url, max_age=cfg.get("max_age_hours", 24) * 3600.0, soft_fail=True)
        if p is None:
            self.note_source(name, "跳过", "下载失败")
            return
        n = 0
        for rec in parser(self.ft, p, self.clf, url, log, *extra):
            if rec["kind"] == "asn":
                self.add_asn_label(rec)
            elif rec.get("op"):
                self.add_label(rec)
            else:
                self.label_dropped += 1
            if collect_cc and rec["kind"] == "prefix" \
                    and (rec.get("cc") or "").upper() in self.cn_cc:
                fam, s, e = L.net_to_range(rec["net"])
                (self.whois_cc4 if fam == L.IPV4 else self.whois_cc6).add(s, e)
            n += 1
        self.note_source(name, "ok", "对象 %d" % n)

    def load_rir(self) -> None:
        cfg = self.src_cfg.get("rir_stats", {})
        log("[1/6] RIR 登记表（判断地址属于哪个国家/地区的权威依据）")
        if not cfg.get("enabled", True):
            self.note_source("rir_stats", "关闭")
            return
        n4 = n6 = nasn = 0
        for rec in S.iter_rir_stats(self.ft, cfg["urls"], log, tuple(sorted(self.cn_cc))):
            if rec["kind"] == "asn":
                self.cn_asns.add(rec["asn"])
                nasn += 1
                continue
            fam, s, e = L.net_to_range(rec["net"])
            if fam == L.IPV4:
                self.reg_any4.add(s, e)
                n4 += 1
                if rec["cc"] in self.cn_cc:
                    self.reg_cn4.add(s, e)
            elif rec["cc"] in self.cn_cc:
                self.reg_cn6.add(s, e)
                n6 += 1
        self.reg_any4.finalize()
        self.reg_cn4.finalize()
        self.reg_cn6.finalize()
        self.note_source("rir_stats", "ok", "CN IPv4 %s / IPv6 %d 段，CN ASN %d 个" % (
            O.human(self.reg_cn4.total()), self.reg_cn6.count(), nasn))

    def load_whois(self) -> None:
        log("[2/6] WHOIS / IRR 注册信息（地址段 -> 运营商最强的一手证据）")
        w = self.src_cfg.get("whois", {}) or {}
        # inetnum/inet6num 的 country: 是登记机构自己声明的所在国，可用来补 RIR 统计表的漏判
        for name, parser, ccc in (("apnic_inetnum", S.whois_inetnum_labels, True),
                                 ("apnic_inet6num", S.whois_inetnum_labels, True),
                                 ("apnic_route", S.whois_route_labels, False),
                                 ("apnic_route6", S.whois_route_labels, False),
                                 ("ripe_inetnum", S.whois_inetnum_labels, False)):
            if name in w:
                self.add_whois_file(name, w[name], parser, collect_cc=ccc)
        if "apnic_autnum" in w:
            self.add_whois_file("apnic_autnum", w["apnic_autnum"], S.whois_autnum_labels)
        asn_cfg = w.get("ripe_asn_names") or {}
        if asn_cfg.get("enabled", True) and asn_cfg.get("url"):
            p = self.ft.get(asn_cfg["url"], max_age=asn_cfg.get("max_age_hours", 24) * 3600.0,
                            soft_fail=True)
            if p is not None:
                names = S.parse_asn_names(self.ft, p)
                for asn, (text, cc) in names.items():
                    self.asn_name[asn] = text
                    if cc in self.cn_cc:
                        self.cn_asns.add(asn)
                        key = self.clf.match_fields([text])
                        if key and asn not in self.asn_owner:
                            self.asn_owner[asn] = (key, "ripe-asn.txt")
                self.note_source("ripe_asn_names", "ok", "ASN 名称 %d 条" % len(names))
            else:
                self.note_source("ripe_asn_names", "跳过", "下载失败")

    def load_ipcn(self) -> None:
        cfg = self.src_cfg.get("ipcn", {}) or {}
        log("[3/6] ip.cn（CERNET 维护的境内分配表，唯一直接给中文运营商名的公开源）")
        if not cfg.get("enabled", True):
            self.note_source("ipcn", "关闭")
            return
        total = 0
        for f in cfg.get("files", []):
            log("  下载 %s" % f["url"])
            p = self.ft.get(f["url"], name=f.get("name"), max_age=cfg.get("max_age_hours", 24) * 3600.0,
                            soft_fail=cfg.get("soft_fail", True), mirrors=cfg.get("mirrors"))
            if p is None:
                self.note_source(f.get("name", "ipcn"), "跳过", "境外网络常不可达，境内机器上可启用")
                continue
            n = 0
            for rec in S.ipcn_labels(self.ft, p, self.clf, f["url"], log):
                fam, s, e = L.net_to_range(rec["net"])
                (self.geodb4 if fam == L.IPV4 else self.geodb6).add(s, e)
                n += 1
                if rec.get("op"):
                    self.add_label(rec)
            total += n
            self.note_source(f.get("name", "ipcn"), "ok", "%d 条境内分配" % n)
        if total == 0:
            self.note_source("ipcn", "跳过", "无可用数据（境外访问受限）")

    def load_reference(self) -> None:
        cfg = self.src_cfg.get("reference", {}) or {}
        log("[4/6] 第三方参考列表（交叉校验覆盖率）")
        if not cfg.get("enabled", True):
            self.note_source("reference", "关闭")
            return
        base = cfg.get("base_url", "")
        self.ref_mode = cfg.get("mode", "audit") if not getattr(self.args, "ref_mode", None) \
            else self.args.ref_mode
        merge = self.ref_mode in ("merge", "china")
        n = 0
        for key, files in (cfg.get("files", {}) or {}).items():
            set4, set6 = L.IntervalSet(L.IPV4), L.IntervalSet(L.IPV6)
            for fn in files:
                url = base + fn
                p = self.ft.get(url, name="ref_" + fn, max_age=cfg.get("max_age_hours", 24) * 3600.0,
                                soft_fail=cfg.get("soft_fail", True))
                if p is None:
                    continue
                op_key = key if (key != "china" and self.ref_mode == "merge") else None
                for rec in S.reference_labels(self.ft, p, op_key, url, log):
                    fam, s, e = L.net_to_range(rec["net"])
                    (set4 if fam == L.IPV4 else set6).add(s, e)
                    if op_key:
                        self.add_label(rec)
                    elif merge:
                        (self.geodb4 if fam == L.IPV4 else self.geodb6).add(s, e)
                    n += 1
            self.ref_sets[key] = (set4.finalize(), set6.finalize())
        self.note_source("reference", "ok" if n else "跳过",
                         "%d 条，模式 %s%s" % (n, self.ref_mode,
                                              "（%s）" % cfg.get("attribution", "") if n else ""))

    # ------------------------------------------------------------------
    # BGP 全表
    # ------------------------------------------------------------------
    def owner_of_asn(self, asn: int) -> str | None:
        return self.clf.match_asn(asn) or (self.asn_owner.get(asn) or (None,))[0]

    def owner_of_path(self, aspath) -> tuple[str | None, int]:
        """从 origin 往上找第一个能定性的 ASN。

        遇到境外 ASN 立刻停止回溯：境内运营商只是它的转接方时，
        该前缀并不是中国运营商的地址，硬归会引入大量噪音。
        """
        limit = max(1, self.max_hops + 1)
        for i, asn in enumerate(list(aspath)[:limit]):
            key = self.owner_of_asn(asn)
            if key:
                return key, i
            if asn not in self.cn_asns:
                return None, i
        return None, min(len(list(aspath)), limit)

    def load_bgp(self) -> None:
        cfg = self.src_cfg.get("bgp", {}) or {}
        log("[5/6] BGP 全表（现实中的宣告关系，能补出登记信息之外的运营商归属）")
        if self.args.no_bgp:
            self.note_source("bgp", "关闭", "--no-bgp")
            return
        if not cfg.get("enabled", True):
            self.note_source("bgp", "关闭")
            return
        paths = []
        if getattr(self.args, "rib", None):
            paths = [(Path(self.args.rib), "local")]
        else:
            for c in cfg.get("collectors", [])[: int(cfg.get("max_collectors", 1))]:
                url = c.get("file") or S.discover_latest(
                    self.ft, c["base_url"], c["pattern"], int(c.get("months_back", 1)))
                if not url:
                    self.note_source("bgp:" + c["name"], "跳过", "找不到最新 RIB 文件")
                    continue
                log("  下载 %s" % url)
                p = self.ft.get(url, max_age=cfg.get("max_age_hours", 24) * 3600.0,
                                soft_fail=True)
                if p is not None:
                    paths.append((p, c["name"]))
        if not paths:
            self.note_source("bgp", "跳过", "无可用路由视图")
            return
        votes: dict[tuple, int] = {}
        for p, cname in paths:
            t0 = time.time()
            n = 0
            for net, origin, aspath, cnt in S.iter_mrib(self.ft, p, log):
                self.bgp_stats["records"] += 1
                fam, s, e = L.net_to_range(net)
                regcn = self.reg_cn4 if fam == L.IPV4 else self.reg_cn6
                in_cn_reg = regcn.overlaps(s, e)
                key, hop = self.owner_of_path(aspath)
                cn_origin = origin in self.cn_asns or origin in self.trusted
                if not (in_cn_reg or key or cn_origin):
                    continue                       # 与境内无关，直接丢弃，省内存
                n += 1
                self.asn_prefixes[origin] = self.asn_prefixes.get(origin, 0) + 1
                if not key and cn_origin:
                    self.unmatched_cn_asn[origin] = self.unmatched_cn_asn.get(origin, 0) + 1
                if key:
                    rank = RANK_BGP_ORIGIN if hop == 0 else RANK_BGP_TRANSIT
                    votes[(fam, s, e, key, rank)] = votes.get((fam, s, e, key, rank), 0) + cnt
                # 轴 A：没有任何 RIR 登记、但由境内 ASN 作为 origin 宣告 -> 认定在境内（仅 IPv4）。
                # 与"能不能判定运营商"无关，否则电信自己宣告的无登记空间会两边都不进、凭空消失。
                if fam == L.IPV4 and cn_origin and not in_cn_reg \
                        and not self.reg_any4.overlaps(s, e) and origin not in self.exclude_asn:
                    self.unreg4.add(s, e)
            self.bgp_stats["prefixes"] += n
            self.bgp_stats["collectors"].append(cname)
            self.note_source("bgp:" + cname, "ok", "与境内相关的前缀 %d 条，%.0f 秒" % (
                n, time.time() - t0))
        self.unreg4.finalize()
        for (fam, s, e, key, rank), cnt in votes.items():
            self.labels.append((rank, 0, self.priority.get(key, 0), fam, s, e, key,
                                "bgp", "votes=%d" % cnt))

    # ------------------------------------------------------------------
    # 刷漆式冲突消解
    # ------------------------------------------------------------------
    def paint(self) -> None:
        log("[6/6] 归类与冲突消解")
        # 手工指定的 CIDR 与 ASN 拥有最高优先级
        for op in self.clf.operators:
            for net in op.prefixes:
                self.labels.append((RANK_MANUAL, net.prefixlen, op.priority, net.version,
                                    *L.net_to_range(net)[1:], op.key, "config", "prefixes"))
        if getattr(self.args, "prefer_transit", False):
            for i, t in enumerate(self.labels):
                if t[0] == RANK_REG:
                    self.labels[i] = (RANK_BGP_ORIGIN + 2,) + t[1:]
                elif t[0] in (RANK_BGP_ORIGIN, RANK_BGP_TRANSIT):
                    self.labels[i] = (RANK_REG,) + t[1:]
        self.labels.sort(key=lambda t: (t[0], -t[1], -t[2]))
        multi = 0
        for rank, plen, prio, fam, s, e, op, src, note in self.labels:
            painted = self.painted[fam]
            free = painted.minus(s, e)
            if not free:
                multi += 1
                if len(self.conflict_lines) < 5000:
                    self.conflict_lines.append("%s\t%s\t被更早的证据覆盖 (rank %d, %s)" % (
                        self._cidr(fam, s, e), self.clf.title(op), rank, src))
                continue
            if len(free) > 1 or free[0] != (s, e):
                multi += 1
                if len(self.conflict_lines) < 5000:
                    self.conflict_lines.append("%s\t%s\t部分覆盖：%s -> %s (%s)" % (
                        self._cidr(fam, s, e), self.clf.title(op),
                        self.covered_by(fam, s, e), rank, src))
            for a, b in free:
                painted.insert(a, b)
                self.op_sets[op][fam].insert(a, b)
            st = self.by_rank.setdefault(str(rank), {"prefixes": 0, "v4": 0, "v6": 0})
            st["prefixes"] += 1
            st["v4" if fam == L.IPV4 else "v6"] += e - s
        self.multi_label_prefixes = multi

    @staticmethod
    def _cidr(fam: int, s: int, e: int) -> str:
        return ", ".join(n.with_prefixlen for n in L.range_to_nets(fam, s, e))

    def covered_by(self, fam: int, s: int, e: int) -> str:
        """区间已被哪个运营商涂掉，用于审计。"""
        q = L.IntervalSet(fam)
        q.add(s, e)
        q.finalize()
        best, best_n = "?", 0
        for key, sets in self.op_sets.items():
            n = sets[fam].intersect(q).total()
            if n > best_n:
                best, best_n = key, n
        return self.clf.title(best)

    # ------------------------------------------------------------------
    # 汇总：中国列表 + 各运营商列表
    # ------------------------------------------------------------------
    def build_china(self) -> None:
        cc = self.china_cfg
        inc4, exc4 = self._manual(cc.get("manual_include_v4"), cc.get("manual_exclude_v4"), L.IPV4)
        inc6, exc6 = self._manual(cc.get("manual_include_v6"), cc.get("manual_exclude_v6"), L.IPV6)
        base4: list = [self.reg_cn4, self.geodb4, self.unreg4, inc4]
        base6: list = [self.reg_cn6, self.geodb6, inc6]
        if cc.get("include_whois_country_cc", False):
            base4.append(self.whois_cc4)
            base6.append(self.whois_cc6)
        china4 = self._union_all(base4).subtract(exc4)
        china6 = self._union_all(base6).subtract(exc6)
        log("    境内依据：RIR %s / ip.cn·参考 %s / 无登记宣告 %s / WHOIS country:CN %s%s" % (
            O.human(self.reg_cn4.total()), O.human(self.geodb4.total()),
            O.human(self.unreg4.total()), O.human(self.whois_cc4.total()),
            "" if cc.get("include_whois_country_cc", False) else "（默认不采用，见 README）"))
        self.china4, self.china6 = china4.finalize(), china6.finalize()
        require_cn = bool(cc.get("operators_require_china", True))
        self.lists: dict[str, tuple[L.IntervalSet, L.IntervalSet]] = {"china": (china4, china6)}
        for key, sets in self.op_sets.items():
            s4, s6 = sets[L.IPV4].subtract(exc4), sets[L.IPV6].subtract(exc6)
            if require_cn:
                s4, s6 = s4.intersect(china4), s6.intersect(china6)
            self.op_sets[key] = {L.IPV4: s4.finalize(), L.IPV6: s6.finalize()}
            self.lists[key] = (self.op_sets[key][L.IPV4], self.op_sets[key][L.IPV6])

    @staticmethod
    def _union_all(sets) -> "L.IntervalSet":
        out = L.IntervalSet(sets[0].family)
        for st in sets:
            for s, e in st:
                out.add(s, e)
        return out.finalize()

    @staticmethod
    def _manual(include, exclude, fam: int) -> tuple[L.IntervalSet, L.IntervalSet]:
        out = []
        for group in (include, exclude):
            st = L.IntervalSet(fam)
            for tok in group or []:
                for net in L.parse_cidrs(str(tok)):
                    if net.version == fam:
                        st.add_net(net)
            out.append(st.finalize())
        return out[0], out[1]

    # ------------------------------------------------------------------
    # 审计输出
    # ------------------------------------------------------------------
    def other_operator_audit(self) -> int:
        covered = L.IntervalSet(L.IPV4)
        for key, sets in self.op_sets.items():
            covered = covered.union(sets[L.IPV4])
        rest = self.china4.subtract(covered)
        lines = ["# 判定为中国但无法确定运营商的 IPv4 段（多为中小 ISP / 数据中心 / 政企自建 AS）"]
        for n in rest.to_networks():
            lines.append(n.with_prefixlen)
        self.other_v4 = rest.total()
        self.other_lines = lines
        self.audit_extra["china-other-operator.txt"] = "\n".join(lines[:40000]) + "\n"
        return self.other_v4

    def reference_stats(self) -> dict:
        out: dict[str, dict] = {}
        for key, (r4, r6) in self.ref_sets.items():
            ours = self.lists.get(key)
            if not ours or r4.total() == 0:
                continue
            cov = r4.intersect(ours[0]).total()
            mine = ours[0].intersect(r4).total()
            out[key] = {"ref_prefixes": r4.count() + r6.count(), "ref_addresses_v4": r4.total(),
                        "covered_by_us_pct": 100.0 * cov / max(1, r4.total()),
                        "us_covered_by_ref_pct": 100.0 * mine / max(1, ours[0].total()),
                        "ref_v6_prefixes": r6.count()}
        return out

    def unmatched_audit(self) -> list:
        rows = sorted(self.unmatched_cn_asn.items(), key=lambda kv: -kv[1])
        self.audit_extra["cn-asn-unmatched.txt"] = "\n".join(
            ["# 注册在中国、被 BGP 宣告，但当前规则没覆盖的 ASN（补规则看这里）",
             "# ASN\t宣告前缀数\t名称"] +
            ["AS%d\t%d\t%s" % (a, c, self.asn_name.get(a, "")) for a, c in rows]
        ) + "\n"
        return [[a, c, self.asn_name.get(a, "")] for a, c in rows[:60]]

    def asn_owner_audit(self) -> None:
        rows = []
        for asn in sorted(set(self.asn_owner) | {a for a in self.clf._asn_map if a in self.cn_asns}):
            key = self.owner_of_asn(asn)
            if not key:
                continue
            src = self.asn_owner.get(asn, ("", "operators.json"))[1]
            name = self.asn_name.get(asn, "")
            rows.append("AS%d\t%s\t%s\t%d\t%s" % (asn, key, src, self.asn_prefixes.get(asn, 0), name))
        self.audit_extra["asn-owner.txt"] = "\n".join(
            ["# ASN\t运营商\t判定来源\t宣告前缀数\t名称"] + rows) + "\n"

    def other_audits(self) -> None:
        self.audit_extra["conflicts.txt"] = "\n".join(
            ["# 同一地址段出现多条证据时的消解过程（按“注册优先 + 更具体优先”）"] +
            self.conflict_lines) + "\n"
        self.audit_extra["announced-not-registered.txt"] = "\n".join(
            ["# 没有任何 RIR 登记、但由中国 ASN 宣告的 IPv4（已并入中国列表）"] +
            [n.with_prefixlen for n in self.unreg4.to_networks()[:4000]]) + "\n"
        self.audit_extra["sources.json"] = json.dumps(self.source_status, indent=1,
                                                      ensure_ascii=False) + "\n"

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    def run(self) -> int:
        self.audit_extra: dict[str, str] = {}
        self.other_v4 = 0
        t0 = time.time()
        self.load_rir()
        self.load_whois()
        self.load_ipcn()
        self.load_reference()
        self.load_bgp()
        self.paint()
        self.build_china()
        other = self.other_operator_audit()
        self.asn_owner_audit()
        unmatched = self.unmatched_audit()
        self.other_audits()
        ref = self.reference_stats()

        out_dir = self.args.out or self.src_cfg.get("out_dir", "data")
        fmts = (self.src_cfg.get("output", {}) or {}).get("formats", ["txt", "csv", "rsc", "ipset", "nft"])
        if getattr(self.args, "formats", None):
            fmts = self.args.formats.split(",")
        writer = O.Writer(out_dir, formats=tuple(fmts), log=log)
        date_str = self.args.date or datetime.date.today().isoformat()
        lists_stat: dict[str, dict] = {}
        for key in sorted(self.lists, key=lambda k: (k != "china", k)):
            s4, s6 = self.lists[key]
            title = "中国（全部）" if key == "china" else self.clf.title(key)
            n4, n6 = s4.to_networks(), s6.to_networks()
            info = writer.write_list(key, title, n4, n6, date_str)
            info["title"] = title
            info["file"] = key
            lists_stat[key] = info
            log("  %-16s IPv4 %-6d 前缀 / %-12s 地址    IPv6 %d 前缀" % (
                title, info["v4_prefixes"], O.human(info["v4_addresses"]), info["v6_prefixes"]))
        for name, text in self.audit_extra.items():
            writer.write_audit(name, text)

        stat = {
            "generated": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "date": date_str,
            "elapsed_sec": time.time() - t0,
            "argv": sys.argv[1:],
            "lists": lists_stat,
            "sources": self.source_status,
            "conflicts": {"by_rank": {EVIDENCE_NAME.get(int(k), k): v for k, v in self.by_rank.items()},
                          "multi_label_prefixes": self.multi_label_prefixes,
                          "china_other_addresses_v4": other},
            "reference": ref,
            "bgp": self.bgp_stats,
            "unmatched_asn": unmatched,
            "counts": {"labels": len(self.labels), "labels_unusable": self.label_dropped,
                       "cn_asn": len(self.cn_asns),
                       "unregistered_v4": self.unreg4.total(),
                       "whois_country_cc_v4": self.whois_cc4.total(),
                       "whois_country_cc_v6_prefixes": self.whois_cc6.count()},
        }
        checks = self.verify(stat, lists_stat, out_dir)
        stat["checks"] = checks
        writer.write_stat(stat)
        log("")
        log("输出目录：%s   （report.md / stat.json / <列表>/ipv4.txt …）" % out_dir)
        bad = [c for c in checks if not c["ok"]]
        for c in checks:
            log("  %s %s：%s" % ("OK  " if c["ok"] else "FAIL", c["name"], c["detail"]))
        return 1 if bad else 0

    def verify(self, stat: dict, lists: dict, out_dir: str) -> list:
        v = self.src_cfg.get("verify", {}) or {}
        checks: list[dict] = []

        def chk(name: str, ok, detail: str) -> None:
            checks.append({"name": name, "ok": bool(ok), "detail": detail})

        china = lists.get("china", {})
        c4 = china.get("v4_addresses", 0)
        chk("中国 IPv4 地址总数", c4 >= v.get("min_china_v4_addresses", 0),
            "%s（阈值 %s）" % (O.human(c4), O.human(v.get("min_china_v4_addresses", 0))))
        c6 = china.get("v6_prefixes", 0)
        chk("中国 IPv6 前缀数", c6 >= v.get("min_china_v6_prefixes", 0),
            "%d（阈值 %d）" % (c6, v.get("min_china_v6_prefixes", 0)))
        for key, info in lists.items():
            if key == "china":
                continue
            floor = (v.get("min_operator_v4_addresses", {}) or {}).get(key, 0)
            chk("%s IPv4 规模" % info["title"], info["v4_addresses"] >= floor,
                "%s（阈值 %s）" % (O.human(info["v4_addresses"]), O.human(floor)))
        require_cn = bool(self.china_cfg.get("operators_require_china", True))
        if require_cn and self.lists:
            viol = 0
            for key, sets in self.op_sets.items():
                viol += sets[L.IPV4].subtract(self.china4).count()
                viol += sets[L.IPV6].subtract(self.china6).count()
            chk("运营商列表互相且对china的包含关系", viol == 0,
                "%d 个前缀不在中国列表内（应为 0，互斥性由刷漆算法保证）" % viol)
        other = self.other_v4 or (stat.get("conflicts", {}) or {}).get(
            "china_other_addresses_v4", 0)
        other_pct = 100.0 * other / max(1, c4)
        ceil = v.get("max_unclassified_pct_of_china", 100.0)
        chk("中国列表中未能判定运营商的比例", other_pct <= ceil,
            "%.1f%%（上限 %.1f%%）" % (other_pct, ceil))
        prev = Path(out_dir) / "stat.json"
        if prev.exists():
            try:
                old = json.loads(prev.read_text(encoding="utf-8"))
                o4 = old.get("lists", {}).get("china", {}).get("v4_addresses", c4) or c4
                drop = 100.0 * (o4 - c4) / max(1, o4)
                chk("与中国列表上次构建相比的跌幅", drop <= v.get("max_drop_pct", 100.0),
                    "%.1f%%（上限 %.1f%%，上次 %s）" % (
                        drop, v.get("max_drop_pct", 100.0), O.human(o4)))
            except Exception as exc:                                   # noqa: BLE001
                chk("读取上次 stat.json", False, exc.__class__.__name__)
        if not any(s["status"] == "ok" for s in self.source_status):
            chk("至少有一个数据源可用", False, "全部数据源都失败了")
        return checks


# ------------------------------------------------------------------------------
# 命令行
# ------------------------------------------------------------------------------
def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def cmd_query(args) -> int:
    out = Path(args.out or "data")
    tok = args.target.strip()
    if re_match_asn(tok):
        return query_asn(out, tok)
    ip = ipaddress.ip_address(tok)
    hits = []
    for d in sorted(out.iterdir()) if out.is_dir() else []:
        f = d / ("ipv6.txt" if ip.version == 6 else "ipv4.txt")
        if not f.is_file():
            continue
        st = L.IntervalSet(L.IPV6 if ip.version == 6 else L.IPV4)
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.startswith("#"):
                continue
            for net in L.parse_cidrs(line):
                st.add_net(net)
        st.finalize()
        if st.contains(int(ip), int(ip) + 1):
            hits.append(d.name)
    if not hits:
        print("%s 不在任何已生成列表里（%s）" % (ip, out))
        return 1
    names = []
    for key in hits:
        if key == "china":
            names.append("中国（全部）")
        else:
            ops = load_json(HERE / "config" / "operators.json")
            names.append(next((o.get("name", key) for o in ops["operators"] if o["key"] == key), key))
    print("%s ∈ %s" % (ip, "、".join(names)))
    if "china" not in hits:
        print("  注意：该地址未出现在中国总表中，可能总表规则需要补充")
    return 0


def re_match_asn(tok: str) -> bool:
    return bool(re.fullmatch(r"(?i)(?:as)?\d+", tok))


def query_asn(out: Path, tok: str) -> int:
    asn = int(re.sub(r"(?i)^as", "", tok))
    found = False
    for name in ("asn-owner.txt", "cn-asn-unmatched.txt"):
        f = out / "audit" / name
        if not f.is_file():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.startswith("#"):
                continue
            cells = line.split("\t")
            if cells and re.sub(r"(?i)^as", "", cells[0]) == str(asn):
                print("AS%d\t%s" % (asn, "\t".join(cells[1:])))
                found = True
    if not found:
        print("AS%d 未在审计文件里（可能是境外 ASN，或从未被 BGP 宣告）" % asn)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="chinaip.py", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="update",
                    choices=["update", "fetch", "build", "verify", "report", "query"],
                    help="update 下载并重建（默认）/ build 用缓存重建 / fetch 只下载 / "
                         "verify 只校验 / report 重渲染报告 / query 查询 IP 或 ASN")
    ap.add_argument("target", nargs="?", help="query 的 IP 或 ASN")
    ap.add_argument("--config", default=str(HERE / "config" / "sources.json"))
    ap.add_argument("--operators", default=str(HERE / "config" / "operators.json"))
    ap.add_argument("--cache", help="缓存目录（默认取 config 里的 cache_dir）")
    ap.add_argument("--out", help="输出目录（默认取 config 里的 out_dir）")
    ap.add_argument("--date", help="写进文件头的日期，默认今天")
    ap.add_argument("--formats", help="逗号分隔：txt,csv,rsc,ipset,nft")
    ap.add_argument("--offline", action="store_true", help="完全不联网（等价于 build）")
    ap.add_argument("--no-bgp", action="store_true", help="不解析 BGP 全表")
    ap.add_argument("--no-whois", action="store_true", help="不解析 WHOIS/IRR 转储（快很多）")
    ap.add_argument("--all-whois", action="store_true", help="连 RIPE whois（223MB，CN 记录很少）也拉")
    ap.add_argument("--prefer-transit", action="store_true",
                    help="BGP 宣告优先于注册信息（默认注册优先，教育网转接不会被抢走）")
    ap.add_argument("--ref-mode", choices=["audit", "china", "merge"],
                    help="第三方参考列表：audit 只校验 / china 只用于判定境内 / merge 也参与运营商归类")
    ap.add_argument("--rib", help="用本地 MRT 文件代替下载 BGP 全表")
    ap.add_argument("--timeout", type=int, default=1800, help="单个下载超时（秒）")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    src_cfg = load_json(Path(args.config))
    ops_cfg = load_json(Path(args.operators))
    if args.command == "query":
        if not args.target:
            print("query 需要一个 IP 或 ASN 参数")
            return 2
        return cmd_query(args)
    if args.command == "report":
        stat = json.loads((Path(args.out or src_cfg.get("out_dir", "data")) / "stat.json")
                          .read_text(encoding="utf-8"))
        (Path(args.out or src_cfg.get("out_dir", "data")) / "report.md").write_text(
            O.render_report(stat), encoding="utf-8")
        print("已重新生成 report.md")
        return 0
    if args.command == "verify":
        b = Builder(ops_cfg, src_cfg, argparse.Namespace(
            offline=True, no_bgp=True, no_whois=True, all_whois=False, prefer_transit=False,
            ref_mode="audit", rib=None, out=args.out, cache=args.cache, date=None,
            formats=args.formats, timeout=args.timeout))
        b.audit_extra = {}
        b.other_v4 = 0
        b.multi_label_prefixes = 0
        stat = json.loads((Path(args.out or src_cfg.get("out_dir", "data")) / "stat.json")
                          .read_text(encoding="utf-8"))
        checks = b.verify(stat, stat.get("lists", {}), args.out or src_cfg.get("out_dir", "data"))
        for c in checks:
            print("%s %s：%s" % ("OK  " if c["ok"] else "FAIL", c["name"], c["detail"]))
        return 0 if all(c["ok"] for c in checks) else 1

    if args.command == "build":
        args.offline = True
    if args.command == "fetch":
        args.no_bgp = True                       # 只下载列表类源，BGP 留给 build 现场解析
    b = Builder(ops_cfg, src_cfg, args)
    b.ft.timeout = args.timeout or 120
    b.multi_label_prefixes = 0
    if args.no_whois:
        for k, v in (src_cfg.setdefault("whois", {}) or {}).items():
            if isinstance(v, dict):
                v["enabled"] = False
    if args.command == "fetch":
        b.load_rir()
        b.load_whois()
        b.load_ipcn()
        b.load_reference()
        cfg = src_cfg.get("bgp", {}) or {}
        for c in cfg.get("collectors", [])[: int(cfg.get("max_collectors", 1))]:
            url = c.get("file") or S.discover_latest(
                b.ft, c["base_url"], c["pattern"], int(c.get("months_back", 1)))
            if url:
                b.ft.get(url, soft_fail=True)
                print("已缓存 %s" % url)
        return 0
    return b.run()


if __name__ == "__main__":
    sys.exit(main())
