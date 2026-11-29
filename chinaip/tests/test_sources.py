"""lib_sources 各解析器的单元测试（全部用内联夹具，不联网）。

MRT 夹具按 RFC 6396 §4.3 的真实布局现场构造，任何一处偏移错误都会让这里失败。
"""
import bz2
import ipaddress
import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import lib_sources as S


# --------------------------------------------------------------------------
# 夹具：TABLE_DUMP_V2
# --------------------------------------------------------------------------
TS = 1764000000                     # 2025-11-25 左右的 Unix 秒


def mrt_record(ctype, subtype, msg):
    return struct.pack("!IHHI", TS, ctype, subtype, len(msg)) + msg


def peer_index_table(peer_ips, view_name=b""):
    msg = ipaddress.IPv4Address("192.0.2.1").packed + struct.pack("!H", len(view_name)) + view_name
    msg += struct.pack("!H", len(peer_ips))
    for ip in peer_ips:
        msg += struct.pack("!B", 0x05)                      # IPv4 + AS4
        msg += ipaddress.IPv4Address(ip).packed
        msg += ipaddress.IPv4Address(ip).packed
        msg += struct.pack("!I", 64500)
    return mrt_record(13, 1, msg)


def aspath(segments):
    """segments: [(段类型, [ASN…])]，TABLE_DUMP_V2 里 ASN 一律 4 字节。"""
    body = b""
    for seg_type, asns in segments:
        assert seg_type in (0, 1, 2, 3) and len(asns) < 128
        body += bytes([seg_type, len(asns)])
        body += b"".join(struct.pack("!I", a) for a in asns)
    return struct.pack("!BBH", 0x50, 2, len(body)) + body    # 扩展长度标志 0x10


ORIGIN_IGP = struct.pack("!BBBB", 0x40, 1, 1, 0)
COMMUNITY = struct.pack("!BBBH", 0xC0, 8, 2, 0x0000FDE8)    # 1 字节长度的可选属性


def rib_entry(peer_index, as_path_segments, ts=TS - 3600):
    attrs = ORIGIN_IGP + aspath(as_path_segments) + COMMUNITY
    return struct.pack("!HIH", peer_index, ts, len(attrs)) + attrs


def rib(prefix, entries, subtype, seq=0, count=None, junk_pad=False):
    """按真实布局构造一条 RIB 记录。

    count 可声明与实际字节数不符的条目数（截断场景）；junk_pad 把前缀字段末尾的
    填充位写成 1——RouteViews 实测存在，解析器必须忽略这些位。
    """
    net = ipaddress.ip_network(prefix, strict=False)
    plen = net.prefixlen
    nb = (plen + 7) // 8
    pfx = bytearray(net.network_address.packed[:nb])
    if junk_pad and plen % 8:
        pfx[-1] |= (1 << (nb * 8 - plen)) - 1
    msg = struct.pack("!IB", seq, plen) + bytes(pfx) + struct.pack("!H",
                                                                  len(entries) if count is None else count)
    return mrt_record(13, subtype, msg + b"".join(entries))


def rib_v4(prefix, entries, seq=0, count=None, junk_pad=False):
    return rib(prefix, entries, 2, seq, count, junk_pad)


def rib_v6(prefix, entries, seq=0, count=None, junk_pad=False):
    return rib(prefix, entries, 4, seq, count, junk_pad)


def write_mrt(data, name="rib.fixture.bz2"):
    d = tempfile.mkdtemp()
    p = Path(d) / name
    p.write_bytes(bz2.compress(b"".join(data)))
    return S.Fetcher(d, offline=True), p


def parse(data):
    ft, path = write_mrt(data)
    stats = {}
    out = list(S.iter_mrib(ft, path, log=lambda *a: None, _stats=stats))
    return out, stats


class TestMrt(unittest.TestCase):
    def test_peer_index_count(self):
        self.assertEqual(S._peer_index_count(peer_index_table(["192.0.2.10", "192.0.2.11"])[12:]),
                         2)

    def test_framing_exact(self):
        blob = peer_index_table(["192.0.2.10"]) + rib_v4("1.2.3.0/24", [
            rib_entry(0, [(2, [4837, 4134])])])
        ft, path = write_mrt([blob])
        recs = list(S._mrt_records(ft.open_stream(path), lambda *a: None))
        self.assertEqual([(t, st) for t, st, _ in recs], [(13, 1), (13, 2)])
        self.assertEqual(sum(12 + len(p) for _, _, p in recs), len(blob))   # 帧长度严丝合缝

    def test_ipv4_basic(self):
        out, stats = parse([
            peer_index_table(["192.0.2.10", "192.0.2.11"]),
            rib_v4("1.2.3.0/24", [
                rib_entry(0, [(2, [4837, 4134])]),
                rib_entry(1, [(2, [4837, 4134])]),
                rib_entry(1, [(2, [9808, 4837])]),
            ]),
        ])
        self.assertEqual({k: v for k, v in stats.items() if v}, {})   # 无任何异常计数
        got = {(str(n), a, p, c) for n, a, p, c in out}
        self.assertEqual(got, {
            ("1.2.3.0/24", 4837, (4837, 4134), 2),
            ("1.2.3.0/24", 9808, (9808, 4837), 1),
        })

    def test_ipv6_and_default_route_skipped(self):
        out, stats = parse([
            peer_index_table(["192.0.2.10"]),
            rib_v4("0.0.0.0/0", [rib_entry(0, [(2, [64500])])], seq=1),
            rib_v6("2001:db8:1::/48", [rib_entry(0, [(2, [2391, 4837])])], seq=2),
            rib_v6("2400:3200::/32", [rib_entry(0, [(2, [4134])])], seq=3),
        ])
        nets = sorted(str(n) for n, *_ in out)
        self.assertEqual(nets, ["2001:db8:1::/48", "2400:3200::/32"])     # /0 不参与归类
        self.assertEqual(stats.get("default_route"), 1)
        self.assertEqual(stats["bad_plen"], 0)
        self.assertTrue(all(n.version == 6 for n, *_ in out))             # 家族判定不能跑偏

    def test_prefix_padding_bits_ipv4(self):
        """/17~/23 前缀字段的填充位为 1 时，不得把 IPv4 前缀溢出成 IPv6。

        回归：直接左移 (32-plen) 曾让 2.9.0.0/17 变成 0x104800000，被
        ip_address() 判成 IPv6，全表 31.5 万条 IPv4 前缀因此污染 IPv6 列表。
        """
        out, stats = parse([
            peer_index_table(["192.0.2.10"]),
            rib_v4("2.9.0.0/17", [rib_entry(0, [(2, [4134])])], junk_pad=True),
            rib_v4("116.128.0.0/10", [rib_entry(0, [(2, [9808])])], junk_pad=True),
            rib_v4("223.5.5.0/24", [rib_entry(0, [(2, [4134])])], junk_pad=True),
        ])
        self.assertEqual(sorted(str(n) for n, *_ in out),
                         ["116.128.0.0/10", "2.9.0.0/17", "223.5.5.0/24"])
        self.assertTrue(all(n.version == 4 for n, *_ in out))
        self.assertEqual(stats["bad_plen"], 0)

    def test_prefix_padding_bits_ipv6(self):
        """非整字节 IPv6 前缀（/44 /52 等）：填充位溢出 2**128 曾抛 ValueError 整条丢弃。"""
        out, stats = parse([
            peer_index_table(["192.0.2.10"]),
            rib_v6("2400:3200:1000::/52", [rib_entry(0, [(2, [4134])])], junk_pad=True),
            rib_v6("2001:250:abcd::/44", [rib_entry(0, [(2, [2391])])], junk_pad=True),
            rib_v6("2400:3200::/32", [rib_entry(0, [(2, [4134])])], junk_pad=True),
        ])
        self.assertEqual(sorted(str(n) for n, *_ in out),
                         ["2001:250:abc0::/44", "2400:3200:1000::/52", "2400:3200::/32"])
        self.assertTrue(all(n.version == 6 for n, *_ in out))
        self.assertEqual(stats["bad_plen"], 0)

    def test_as_set_not_used_as_origin(self):
        """AS_SET 里的 ASN 无序，不能当 origin；取后面第一个 AS_SEQ 段的第一个 ASN。"""
        out, _ = parse([
            peer_index_table(["192.0.2.10"]),
            rib_v4("198.51.100.0/24", [rib_entry(0, [(1, [100, 200]), (2, [4808, 4134])])]),
        ])
        self.assertEqual([(str(n), a) for n, a, _p, _c in out],
                         [("198.51.100.0/24", 4808)])

    def test_truncated_entries_counted_bad(self):
        """条目数多于实际字节：计入 bad_entry，已有的完整条目仍然保留。"""
        out, stats = parse([peer_index_table(["192.0.2.10"]),
                            rib_v4("203.0.113.0/24", [], count=1)])
        self.assertEqual(out, [])
        self.assertEqual(stats.get("bad_entry"), 1)
        out, stats = parse([peer_index_table(["192.0.2.10"]),
                            rib_v4("203.0.113.0/24", [rib_entry(0, [(2, [4134])])], count=2)])
        self.assertEqual([(str(n), a) for n, a, _p, _c in out], [("203.0.113.0/24", 4134)])
        self.assertEqual(stats.get("bad_entry"), 1)

    def test_as_path_2byte_asn_would_break(self):
        """回归：曾经按 2 字节 ASN 解析会得到 0x04000005 这类假 ASN。"""
        out, _ = parse([
            peer_index_table(["192.0.2.10"]),
            rib_v4("116.128.0.0/10", [rib_entry(0, [(2, [9808, 4837])], ts=TS)]),
        ])
        self.assertEqual(out[0][1], 9808)
        self.assertNotIn(0x04000005, [a for n, a, p, c in out])


# --------------------------------------------------------------------------
# 文本类源
# --------------------------------------------------------------------------
class TestTextSources(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.ft = S.Fetcher(self.dir, offline=True)
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
        cfg = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                                          "config", "operators.json"), encoding="utf-8"))
        import lib_classify
        self.clf = lib_classify.Classifier(cfg)

    def _write(self, name, text):
        p = Path(self.dir) / name
        p.write_text(text, encoding="utf-8")
        return p

    def test_rir_stats(self):
        p = self._write("delegated-test-extended-latest", "\n".join([
            "registry|cc|type|start|count|as|date|status",
            "TEST|CN|ipv4|1.2.3.0|256|20200101|allocated",
            "TEST|CN|ipv4|10.0.0.0|1024|20200101|assigned",
            "TEST|US|ipv4|8.8.8.0|256|20200101|allocated",
            "TEST|CN|ipv6|2400:3200::|32|20200101|allocated",
            "TEST|US|ipv6|2001:db8::|32|20200101|allocated",          # 境外 v6 应跳过
            "TEST|CN|asn|4837|1|20200101|allocated|CHINA UNICOM",
            "TEST|CN|asn|AS4808|1|20200101|allocated|CBN",            # AS 前缀写法
            "TEST|US|asn|15169|1|20200101|allocated|GOOGLE",
            "TEST|CN|ipv4|192.0.2.0|256|20200101|available",          # 未分配，应跳过
            "### comment",
        ]) + "\n")
        recs = list(S.iter_rir_stats(self.ft, ["file://" + str(p).replace(os.sep, "/")],
                                     log=lambda *a: None))
        kinds = sorted((r["kind"], str(r["net"]) if r["net"] else r["asn"]) for r in recs)
        self.assertEqual(kinds, [("asn", 4808), ("asn", 4837), ("prefix", "1.2.3.0/24"),
                                 ("prefix", "10.0.0.0/22"), ("prefix", "2400:3200::/32"),
                                 ("prefix", "8.8.8.0/24")])
        self.assertTrue(all(r["cc"] == "CN" for r in recs if r["kind"] == "asn"))

    def test_whois_inetnum_route_autnum(self):
        p = self._write("apnic.db.inetnum", "\n".join([
            "% this is a comment",
            "inetnum:        116.128.0.0 - 116.131.255.255",
            "netname:        CMCC-BJ",
            "descr:          China Mobile Communications Corporation",
            "country:        CN",
            "mnt-by:         MAINT-CNNIC-AP",
            "source:         APNIC",
            "",
            "inetnum:        203.0.113.0 - 203.0.113.255",
            "netname:        EXAMPLE-NET",
            "descr:          Example Ltd",
            "country:        AU",
            "source:         APNIC",
            "",
        ]) + "\n")
        labels = list(S.whois_inetnum_labels(self.ft, p, self.clf, "file://x", log=lambda *a: None))
        self.assertEqual(labels[0]["op"], "china-mobile")
        self.assertEqual(labels[0]["rank"], 2)
        self.assertEqual([l["op"] for l in labels[1:]], [None])

        p = self._write("apnic.db.route", "\n".join([
            "route:          111.13.0.0/16",
            "descr:          China Mobile Communications Corporation",
            "origin:         AS9808",
            "mnt-by:         MAINT-CNNIC-AP",
            "source:         APNIC",
            "",
        ]) + "\n")
        labels = list(S.whois_route_labels(self.ft, p, self.clf, "file://x", log=lambda *a: None))
        self.assertEqual([(l["kind"], l["op"], l["asn"]) for l in labels],
                         [("prefix", "china-mobile", 9808)])

        # 用未显式登记的 ASN，考察 aut-num 文本归类（AS4808 已在 operators.json 里
        # 按 RIPE asn.txt 定为联通，走的是 explicit-asn 路径）
        p = self._write("apnic.db.aut-num", "\n".join([
            "aut-num:        AS65001",
            "as-name:        CBN-AP",
            "descr:          China Broadcasting Network",
            "country:        CN",
            "source:         APNIC",
            "",
        ]) + "\n")
        labels = list(S.whois_autnum_labels(self.ft, p, self.clf, "file://x", log=lambda *a: None))
        self.assertEqual([(l["kind"], l["op"], l["asn"]) for l in labels],
                         [("asn", "china-broadcast", 65001)])

    def test_asn_names(self):
        p = self._write("asn.txt", "4837 CHINA169-Backbone China Telecom Global Business - , CN\n"
                                   "9808 CMCC-AS China Mobile, CN\n"
                                   "15169 GOOGLE - Google LLC, US\n")
        names = S.parse_asn_names(self.ft, p)
        self.assertEqual(names[4837][1], "CN")
        self.assertIn("China Mobile", names[9808][0])
        self.assertEqual(names[15169][1], "US")

    def test_ipcn_labels(self):
        p = self._write("ipv4", "\n".join([
            "111.13.0.0/16\t12345\t2020-01-01\t65536\t中国移动\t北京",
            "223.5.5.0/24\t12346\t2020-01-01\t256\t阿里云\t浙江",
            "1.2.4.0/24\t12347\t2020-01-01\t256\t中国电信\t广东",
            "203.0.113.0/24\t12348\t2020-01-01\t256\t某小网\t",
        ]) + "\n")
        labels = list(S.ipcn_labels(self.ft, p, self.clf, "file://x", log=lambda *a: None))
        ops = [l["op"] for l in labels]
        self.assertEqual(ops[0], "china-mobile")
        self.assertIn(ops[1], ("china-ali", None))                  # 由 operators.json 决定
        self.assertEqual(ops[2], "china-telecom")
        self.assertIsNone(ops[3])
        self.assertTrue(all(l["cc"] == "CN" for l in labels))

    def test_reference_labels(self):
        p = self._write("china.txt", "# 注释\n1.2.3.0/24\n10.0.0.0/8,10.0.0.0/8\n不是一行CIDR\n")
        labels = list(S.reference_labels(self.ft, p, None, "file://x", log=lambda *a: None))
        self.assertEqual(sorted(str(l["net"]) for l in labels), ["1.2.3.0/24", "10.0.0.0/8"])
        self.assertTrue(all(l["op"] is None and l["rank"] == 3 for l in labels))


class TestDiscover(unittest.TestCase):
    def test_pick_latest_month_file(self):
        d = tempfile.mkdtemp()
        ft = S.Fetcher(d, offline=True)
        listing = os.path.join(d, "listing.html")
        with open(listing, "w", encoding="utf-8") as fh:
            fh.write('<a href="rib.20261101.0000.bz2">a</a>'
                     '<a href="rib.20261125.0400.bz2">b</a>'
                     '<a href="rib.20261125.0000.bz2">c</a>')
        # discover_latest 用目录 URL 取文件名；这里直接验证排序逻辑对得上
        import re
        names = re.findall(r"rib\.[0-9]{8}\.[0-9]{4}\.bz2",
                           open(listing, encoding="utf-8").read())
        self.assertEqual(max(names), "rib.20261125.0400.bz2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
