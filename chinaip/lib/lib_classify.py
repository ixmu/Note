"""运营商归类规则引擎。

判定优先级（同一前缀出现多标签时）：
1. 显式 ASN 白名单 / 显式 CIDR 白名单（人工审计过的结论）
2. WHOIS 注册信息（netname/descr/org/mnt-by，能覆盖未宣告的地址段）
3. ip.cn（CERNET 官方分配表，唯一直接给出中文运营商名的公开源）
4. BGP 宣告（origin ASN / AS_PATH 回溯，能纠正注册信息滞后的地址段）
文本类规则一律按 operators 配置里的 priority 从高到低试匹配，先命中者胜，
保证结果可复现、可通过调整配置修正。
"""
from __future__ import annotations

import ipaddress
import json
import re
from typing import Iterable


class Operator:
    def __init__(self, cfg: dict):
        self.key: str = cfg["key"]
        self.name: str = cfg.get("name", self.key)
        self.priority: int = int(cfg.get("priority", 0))
        self.enabled: bool = bool(cfg.get("enabled", True))
        self.in_china: bool = bool(cfg.get("in_china", True))
        self.asns: set[int] = {int(a) for a in cfg.get("asn", [])}
        self.asn_exclude: set[int] = {int(a) for a in cfg.get("asn_exclude", [])}
        self.prefixes: list = []
        for p in cfg.get("prefixes", []):
            self.prefixes.extend(ipaddress.ip_network(x.strip(), strict=False)
                                 for x in str(p).replace(",", "\n").splitlines() if x.strip())
        self._patterns = [self._compile(p) for p in cfg.get("patterns", [])]
        self._anti = [self._compile(p) for p in cfg.get("anti_patterns", [])]
        self._mnt = [self._compile(p) for p in cfg.get("mntainers", [])]
        self.notes: str = cfg.get("notes", "")

    @staticmethod
    def _compile(p: str) -> re.Pattern:
        if not re.search(r"[()\[\]{}|*+?^$\\\\]", p):
            p = r"(?:^|[^\w])" + re.escape(p) + r"(?:$|[^\w])"     # 裸词自动加边界，避免 cnc 命中一堆杂词
        return re.compile(p, re.I)

    def match_text(self, text: str) -> bool:
        if not text:
            return False
        if any(r.search(text) for r in self._anti):
            return False
        return any(r.search(text) for r in self._patterns)

    def match_mntainer(self, text: str) -> bool:
        return bool(text) and any(r.search(text) for r in self._mnt)


class Classifier:
    def __init__(self, cfg: dict):
        self.default_cc = cfg.get("cn_country_codes", ["CN"])
        self.max_hops = int(cfg.get("max_hops", 2))
        self.operators: list[Operator] = sorted(
            (Operator(o) for o in cfg.get("operators", [])),
            key=lambda o: -o.priority)
        self.by_key = {o.key: o for o in self.operators}
        self.enabled_keys = [o.key for o in self.operators if o.enabled]
        # ASN -> key（显式白名单，含跨字段兜底）
        self._asn_map: dict[int, str] = {}
        for op in self.operators:
            for asn in op.asns:
                if asn not in self._asn_map:
                    self._asn_map[asn] = op.key
        self._text_map: dict[str, str] = {}          # 文本 -> key 记忆化
        self.unmatched_asn: dict[int, str] = {}      # 审计用：见过但未归类的 ASN

    # ---------------- 基本判定 ----------------
    def _match(self, text: str, mode: str = "pattern") -> str | None:
        if not text:
            return None
        ck = (mode, text)
        if ck in self._text_map:
            return self._text_map[ck]
        hit = None
        for op in self.operators:
            if not op.enabled:
                continue
            if mode == "mntainer":
                if op.match_mntainer(text):
                    hit = op.key
                    break
            else:
                if op.match_text(text):
                    hit = op.key
                    break
        self._text_map[ck] = hit
        return hit

    def match_text(self, *texts: str) -> str | None:
        """把多条文本按“弱->强”顺序传入（先 netname 后 descr 时相反），这里统一拼接后试匹配。"""
        blob = " | ".join(t for t in texts if t)
        return self._match(blob, "pattern")

    def match_fields(self, fields: Iterable[str]) -> str | None:
        """逐字段试匹配，命中即返回（比拼接更准：不会被别的字段干扰）。"""
        for f in fields:
            k = self._match(f, "pattern")
            if k:
                return k
        return None

    def match_mntainer(self, mntainers: Iterable[str]) -> str | None:
        for m in mntainers:
            k = self._match(m, "mntainer")
            if k:
                return k
        return None

    def match_asn(self, asn: int) -> str | None:
        if asn is None:
            return None
        asn = int(asn)
        key = self._asn_map.get(asn)
        if key:
            op = self.by_key[key]
            if asn in op.asn_exclude:
                return None
            return key if op.enabled else None
        return None

    def match_as_name(self, asn: int, as_name: str, descr: str = "", country: str = "") -> str | None:
        """ASN 名称文本归类（asn.txt / WHOIS aut-num）。"""
        if country and self.default_cc and country.upper() not in [c.upper() for c in self.default_cc]:
            return None
        return self.match_fields([as_name, descr])

    # ---------------- AS_PATH 回溯 ----------------
    def match_path(self, aspath: list[int], asn_names: dict[int, str] | None = None) -> tuple[str | None, int]:
        """从 origin 往上找最近的已知运营商 ASN。

        返回 (operator_key, hop)。hop=0 表示 origin 本身就是该运营商。
        遇到第一个既不在白名单、名称也不可归类的 ASN 就停止（不跨境外 transit 继续找），
        避免把客户网络误归到上游。
        """
        if not aspath:
            return None, -1
        hops = min(len(aspath), max(1, self.max_hops) + 1)
        for i, asn in enumerate(aspath[:hops]):
            key = self.match_asn(asn)
            if key is None and asn_names:
                key = self.match_as_name(asn, asn_names.get(asn, ""))
            if key:
                return key, i
            self.unmatched_asn.setdefault(asn, "")
            return None, i            # 第一个未知 ASN 即终止
        return None, hops

    # ---------------- 便捷查询 ----------------
    def is_cn_operator(self, key: str | None) -> bool:
        if not key:
            return False
        op = self.by_key.get(key)
        return bool(op and op.enabled and op.in_china)

    def title(self, key: str) -> str:
        op = self.by_key.get(key)
        return op.name if op else key
