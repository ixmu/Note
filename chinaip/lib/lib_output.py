"""输出生成：CIDR 列表 + 各种设备格式 + stat.json + report.md。

所有函数都是纯写出，不做判定，方便单独测试或被别的项目复用。
"""
from __future__ import annotations

import ipaddress
import json
import time
from pathlib import Path

GENERATOR = "chinaip"


def sort_nets(nets) -> list:
    return sorted(nets, key=lambda n: (n.version, int(n.network_address), n.prefixlen))


def txt_block(nets, comment=None) -> str:
    out = []
    if comment:
        out.extend("# " + ln for ln in comment.splitlines())
    out.extend(n.with_prefixlen for n in sort_nets(nets))
    return "".join(ln + "\n" for ln in out)


def csv_block(nets) -> str:
    lines = ["cidr,start_ip,end_ip,addresses,version"]
    for n in sort_nets(nets):
        cnt = n.num_addresses
        lines.append("%s,%s,%s,%d,%d" % (n.with_prefixlen, n.network_address,
                                         n.broadcast_address, cnt, n.version))
    return "".join(ln + "\n" for ln in lines)


def routeros_lines(list_name: str, nets) -> list[str]:
    """/ip firewall address-list 的 add 行（v4 与 v6 用不同 list 名，避免混族）。"""
    return ["add list=%s address=%s" % (list_name, n.with_prefixlen) for n in sort_nets(nets)]


def ipset_block(set_name: str, nets4, nets6, maxelem_margin: float = 1.35) -> str:
    """ipset restore 用的文本（hash:net 支持 CIDR）。"""
    out = []
    for name, nets in ((set_name, sort_nets(nets4)), (set_name + "6", sort_nets(nets6))):
        fam = "inet6" if name.endswith("6") else "inet"
        if not nets:
            continue
        out.append("create %s hash:net family %s maxelem %d" % (
            name, fam, int(len(nets) * maxelem_margin) + 64))
        out.append("flush %s" % name)
        for n in nets:
            out.append("add %s %s" % (name, n.with_prefixlen))
        out.append("commit %s" % name)
        out.append("")
    return "".join(ln + "\n" for ln in out)


def nft_block(table: str, set_name: str, nets4, nets6, comment: str = "") -> str:
    """一个 table 内放 v4 / v6 两个 interval set，可直接加进 nftables 配置。"""
    body = []
    for name, fam, nets in ((set_name, "ipv4_addr", sort_nets(nets4)),
                            (set_name + "6", "ipv6_addr", sort_nets(nets6))):
        nets = list(nets)
        if not nets:
            continue
        out = ["\tset %s {" % name, "\t\ttype %s" % fam, "\t\tflags interval"]
        if comment:
            out.append("\t\tcomment %s" % json.dumps(comment, ensure_ascii=False))
        out.append("\t\telements = {")
        line = "\t\t\t"
        for it in [n.with_prefixlen for n in nets]:
            if len(line) + len(it) + 2 > 78 and line.strip(", \t"):
                out.append(line.rstrip(", "))
                line = "\t\t\t"
            line += it + ", "
        if line.strip(", \t"):
            out.append(line.rstrip(", "))
        out += ["\t\t}", "\t}"]
        body.append("\n".join(out))
    if not body:
        return ""
    return "table %s {\n%s\n}\n" % (table, "\n\n".join(body))


def human(n: int) -> str:
    """把地址数量写成人类可读的形式。"""
    for unit, div in (("亿", 1e8), ("万", 1e4), ("", 1)):
        if n >= div:
            v = n / div
            return ("%.2f%s" % (v, unit)) if unit else ("%d" % n)
    return "%d" % n


def render_report(stat: dict) -> str:
    """把 stat.json 渲染成中文 Markdown 报告。"""
    L = []
    L.append("# 中国 IP 列表构建报告")
    L.append("")
    L.append("- 生成时间：%s" % stat.get("generated", "?"))
    L.append("- 耗时：%.1f 秒" % stat.get("elapsed_sec", 0))
    L.append("- 参数：`%s`" % " ".join(stat.get("argv", [])))
    L.append("")
    L.append("## 各列表规模")
    L.append("")
    L.append("| 列表 | 名称 | IPv4 前缀 | IPv4 地址数 | 占中国列表 | IPv6 前缀 |")
    L.append("|---|---|---:|---:|---:|---:|")
    china_v4 = stat.get("lists", {}).get("china", {}).get("v4_addresses", 0) or 1
    for key, s in sorted(stat.get("lists", {}).items(), key=lambda kv: -kv[1].get("v4_addresses", 0)):
        share = "%.1f%%" % (100.0 * s.get("v4_addresses", 0) / china_v4) if key != "china" else "—"
        L.append("| [%s](%s/ipv4.txt) | %s | %d | %s | %s | %d |" % (
            key, key, s.get("title", key), s.get("v4_prefixes", 0), human(s.get("v4_addresses", 0)),
            share, s.get("v6_prefixes", 0)))
    L.append("")
    L.append("## 数据源")
    L.append("")
    L.append("| 源 | 状态 | 说明 |")
    L.append("|---|---|---|")
    for s in stat.get("sources", []):
        L.append("| %s | %s | %s |" % (s.get("name"), s.get("status"), s.get("detail", "")))
    L.append("")
    cf = stat.get("conflicts", {})
    if cf:
        L.append("## 归类证据")
        L.append("")
        L.append("| 证据等级 | 生效前缀数 |  IPv4 地址数 |")
        L.append("|---|---:|---:|")
        for k, v in sorted(cf.get("by_rank", {}).items()):
            if isinstance(v, dict):
                L.append("| %s | %d | %s |" % (k, v.get("prefixes", 0), human(v.get("v4", 0))))
            else:
                L.append("| %s | %d | - |" % (k, v))
        L.append("")
        L.append("- 多标签冲突前缀：%d 个（按“注册优先 + 细前缀覆盖粗前缀”消解，明细见 audit/conflicts.txt）"
                 % cf.get("multi_label_prefixes", 0))
        L.append("- 中国列表里未能判定运营商的地址：%s（占 %.1f%%，明细见 audit/china-other-operator.txt）" % (
            human(cf.get("china_other_addresses_v4", 0)),
            100.0 * cf.get("china_other_addresses_v4", 0) / china_v4))
        L.append("")
    ref = stat.get("reference", {})
    if ref:
        L.append("## 与参考库交叉校验（仅旁证，不参与归类）")
        L.append("")
        L.append("| 列表 | 参考库前缀 | 我们覆盖参考库 | 参考库覆盖我们 |")
        L.append("|---|---:|---:|---:|")
        for key, r in ref.items():
            L.append("| %s | %d | %.2f%% | %.2f%% |" % (      # 百分比已是百分数，勿再乘 100
                key, r.get("ref_prefixes", 0), r.get("covered_by_us_pct", 0),
                r.get("us_covered_by_ref_pct", 0)))
        L.append("")
    ck = stat.get("checks", [])
    if ck:
        L.append("## 校验结果")
        L.append("")
        for c in ck:
            L.append("- %s %s：%s" % ("✅" if c.get("ok") else "❌", c.get("name"), c.get("detail")))
        L.append("")
    ua = stat.get("unmatched_asn", [])
    if ua:
        L.append("## 待补充 ASN（中国境内注册但规则未覆盖，按宣告前缀数排序）")
        L.append("")
        L.append("| ASN | 名称 | 前缀数 |")
        L.append("|---|---|---:|")
        for row in ua[:40]:
            L.append("| AS%d | %s | %d |" % (row[0], row[2][:70], row[1]))
        L.append("")
    return "".join(ln + "\n" for ln in L)


class Writer:
    def __init__(self, out_dir, formats=("txt", "rsc", "ipset", "nft", "csv"), log=print):
        self.out = Path(out_dir)
        self.formats = set(formats)
        self.log = log

    def _mkdir(self, *parts) -> Path:
        p = self.out.joinpath(*parts)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def write_list(self, key: str, title: str, nets4, nets6, date_str="") -> dict:
        d = self._mkdir(key)
        n4, n6 = sort_nets(nets4), sort_nets(nets6)
        head = "%s (%s)\n由 chinaip 自动生成 %s\n数据来自 RIR 登记 / WHOIS / IRR / BGP 全表，仅供参考" % (
            title, key, date_str)
        if "txt" in self.formats:
            (d / "ipv4.txt").write_text(txt_block(n4, head), encoding="utf-8")
            (d / "ipv6.txt").write_text(txt_block(n6, head), encoding="utf-8")
            (d / "ipv46.txt").write_text(txt_block(n4 + n6, head), encoding="utf-8")
        if "csv" in self.formats:
            (d / "ipv4.csv").write_text(csv_block(n4), encoding="utf-8")
            (d / "ipv6.csv").write_text(csv_block(n6), encoding="utf-8")
        if "rsc" in self.formats:
            rd = self._mkdir("formats", "routeros")
            lines = ["# %s (%s) %s" % (title, key, date_str), "/ip firewall address-list",
                     "remove [/ip firewall address-list find where list=%s]" % key,
                     "remove [/ip firewall address-list find where list=%s-ipv6]" % key]
            lines += routeros_lines(key, n4) + routeros_lines(key + "-ipv6", n6)
            (rd / (key + ".rsc")).write_text("".join(ln + "\n" for ln in lines), encoding="utf-8")
        if "ipset" in self.formats:
            nd = self._mkdir("formats", "ipset")
            (nd / (key + ".set")).write_text(
                "# ipset restore -file 本文件   (%s)\n%s" % (key, ipset_block(
                    key.replace("-", "_"), n4, n6)), encoding="utf-8")
        if "nft" in self.formats:
            fd = self._mkdir("formats", "nft")
            (fd / (key + ".conf")).write_text(
                "# %s\n%s" % (key, nft_block("chinaip", key.replace("-", "_"), n4, n6, title)),
                encoding="utf-8")
        return {"v4_prefixes": len(n4), "v6_prefixes": len(n6),
                "v4_addresses": sum(n.num_addresses for n in n4),
                "v6_addresses": sum(n.num_addresses for n in n6)}

    def write_audit(self, name: str, text: str) -> None:
        d = self._mkdir("audit")
        (d / name).write_text(text, encoding="utf-8")

    def write_stat(self, stat: dict) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "stat.json").write_text(
            json.dumps(stat, indent=1, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
        (self.out / "report.md").write_text(render_report(stat), encoding="utf-8")
        (self.out / "last-build.txt").write_text(
            time.strftime("%Y-%m-%dT%H:%M:%S") + "\n", encoding="utf-8")
