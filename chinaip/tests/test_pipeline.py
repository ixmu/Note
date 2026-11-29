"""端到端：mini 数据源 -> chinaip.py build -> data/ 产出。

只跑夹具、不联网。覆盖两条判定轴（是不是中国 / 属于哪个运营商）、转接不抢归属、
无登记宣告、互斥性、手工补充与剔除、配置显式 CIDR、审计文件、query 回读。
"""
import bz2
import ipaddress
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import chinaip                                                      # noqa: E402
from test_sources import peer_index_table, rib_entry, rib_v4, rib_v6   # noqa: E402


OPS = {
    "_comment": "端到端夹具：只留两个运营商，够验证两条轴、互斥与审计",
    "cn_country_codes": ["CN"],
    "max_hops": 2,
    "china": {
        "operators_require_china": True,
        "include_whois_country_cc": False,
        "trusted_backbone_asn": [4134, 4837],
        "exclude_asn": [45102],
        "manual_include_v4": ["198.51.100.0/24"],
        "manual_exclude_v4": ["192.0.2.200/29"],
        "manual_include_v6": [],
        "manual_exclude_v6": [],
    },
    "operators": [
        {
            "key": "china-cernet",
            "name": "中国教育网",
            "priority": 90,
            "in_china": True,
            "asn": [4538],
            "asn_exclude": [],
            "patterns": ["(?i)\\bcernet\\b|\\bedu\\b"],
            "anti": [],
            "mntainers": ["MAINT-CERNET"],
            "prefixes": [],
            "note": "",
        },
        {
            "key": "china-telecom",
            "name": "中国电信",
            "priority": 60,
            "in_china": True,
            "asn": [4134],
            "asn_exclude": [],
            "patterns": ["(?i)\\bchinanet\\b|\\btelecom\\b"],
            "anti": ["(?i)telecom\\s+egypt"],
            "mntainers": ["MAINT-CNCGROUP-CT"],
            # 用独立文档段验证"配置里显式点名的 CIDR 无条件归属"，
            # 不与 192.0.2.0/24（manual_exclude 的样本）搅在一起，切分结果才好断言。
            "prefixes": ["203.0.113.0/28"],
            "note": "",
        },
    ],
}


SOURCES = {
    "cache_dir": "CACHE",
    "out_dir": "OUT",
    "rir_stats": {
        "enabled": True,
        "urls": ["http://fixture.invalid/delegated-apnic-extended-latest"],
        "max_age_hours": 0,
    },
    "whois": {"ripe_asn_names": {"enabled": False, "url": "http://fixture.invalid/asn.txt"}},
    "bgp": {"enabled": True, "collectors": [], "max_age_hours": 0},
    "ipcn": {"enabled": False, "files": []},
    "reference": {"enabled": False, "mode": "audit", "files": {}},
    "output": {"formats": ["txt"]},
    "verify": {
        "min_china_v4_addresses": 1,
        "min_china_v6_prefixes": 1,
        "min_operator_v4_addresses": {"china-telecom": 1, "china-cernet": 1},
        "max_unclassified_pct_of_china": 90,
        "max_drop_pct": 100,
    },
}


# 4.4.4.0/24 故意完全不在登记表里出现：它只被国内骨干宣告，用来测轴 A 的第三条依据。
RIR = """apnic|CN|summary|20260101|1
apnic|CN|ipv4|1.1.1.0|256|20200101|assigned|R1|中国电信
apnic|CN|ipv4|2.2.2.0|256|20200101|assigned|R2|教育网
apnic|CN|ipv4|5.5.5.0|256|20200101|assigned|R5|境内无人宣告
apnic|CN|ipv4|6.6.6.0|256|20200101|assigned|R6|境外ASN宣告
apnic|CN|ipv4|192.0.2.0|256|20200101|assigned|R9|手工挖洞样本
apnic|CN|ipv4|203.0.113.0|256|20200101|assigned|R10|电信点名段
apnic|CN|ipv4|7.7.7.0|256|20200101|assigned|R11|境内ASN宣告但夹具无规则
apnic|SG|ipv4|3.3.3.0|256|20200101|assigned|R3|境外
apnic|CN|ipv6|240e:100::|40|20200101|assigned|R7|电信v6
apnic|SG|ipv6|240f::|32|20200101|assigned|R8|境外v6
apnic|CN|asn|AS4134|1|20200101|assigned|中国电信
apnic|CN|asn|AS4538|1|20200101|assigned|教育网
apnic|CN|asn|AS4837|1|20200101|assigned|联通骨干（夹具里没有联通规则，应进未匹配审计）
"""

# 宣告关系：
#   1.1.1.0/24   电信直连            -> 中国 + 电信
#   2.2.2.0/24   教育网经电信转接     -> 中国 + 教育网（转接不得抢走归属）
#   3.3.3.0/24   电信宣告但登记在 SG  -> 不进中国表（轴 A 优先于轴 B）
#   4.4.4.0/24   无 CN 登记、电信宣告 -> 中国 + 电信（轴 A 第三条依据）
#   5.5.5.0/24   境内登记、无人宣告   -> 中国 + 无运营商
#   6.6.6.0/24   境内登记、境外 AS 宣告-> 中国 + 无运营商
#   7.7.7.0/24   境内登记、境内 AS 宣告但该 ASN 无规则 -> 中国 + 无运营商 + 未匹配 ASN 审计
# 每项 = (前缀, AS_PATH 段列表)，段列表就是 [(段类型, [ASN…])]，每个前缀一条宣告。
RIB = [
    ("1.1.1.0/24", [(2, [4134])]),
    ("2.2.2.0/24", [(2, [4538, 4134])]),
    ("3.3.3.0/24", [(2, [4134])]),
    ("4.4.4.0/24", [(2, [4134])]),
    ("6.6.6.0/24", [(2, [3356])]),
    ("7.7.7.0/24", [(2, [4837])]),
    ("240e:100::/40", [(2, [4134])]),
]


def mrt_bytes():
    out = [peer_index_table(["192.168.1.1", "192.168.1.2"])]
    for i, (pfx, segments) in enumerate(RIB):
        net = ipaddress.ip_network(pfx)
        ents = [rib_entry(0, segments)]
        maker = rib_v6 if net.version == 6 else rib_v4
        out.append(maker(pfx, ents, seq=i))
    return b"".join(out)


class TestPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="chinaip-e2e-")
        cls.cache = os.path.join(cls.root, "cache")
        cls.out = os.path.join(cls.root, "data")
        os.makedirs(cls.cache)
        with open(os.path.join(cls.cache, "delegated-apnic-extended-latest"), "w",
                  encoding="utf-8") as fh:
            fh.write(RIR)
        cls.rib = os.path.join(cls.root, "rib.fixture.bz2")
        with open(cls.rib, "wb") as fh:
            fh.write(bz2.compress(mrt_bytes()))
        cls.ops_path = os.path.join(cls.root, "operators.json")
        cls.src_path = os.path.join(cls.root, "sources.json")
        with open(cls.ops_path, "w", encoding="utf-8") as fh:
            json.dump(OPS, fh, ensure_ascii=False)
        with open(cls.src_path, "w", encoding="utf-8") as fh:
            json.dump(dict(SOURCES, cache_dir=cls.cache, out_dir=cls.out),
                      fh, ensure_ascii=False)
        cls.rc = chinaip.main(["build", "--config", cls.src_path, "--operators", cls.ops_path,
                               "--cache", cls.cache, "--out", cls.out, "--rib", cls.rib])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    # ------------------------------------------------------------- 工具 ----
    def read(self, key, fam="ipv4"):
        path = os.path.join(self.out, key, fam + ".txt")
        if not os.path.isfile(path):
            return set()
        with open(path, encoding="utf-8") as fh:
            return {ln.strip() for ln in fh if ln.strip() and not ln.startswith("#")}

    def stat(self):
        with open(os.path.join(self.out, "stat.json"), encoding="utf-8") as fh:
            return json.load(fh)

    # ------------------------------------------------------------ 断言 ----
    def test_exit_zero_and_all_checks_pass(self):
        self.assertEqual(self.rc, 0, "verify 未通过")
        bad = [c for c in self.stat()["checks"] if not c["ok"]]
        self.assertFalse(bad, bad)

    def test_axis_a_china_membership(self):
        china = self.read("china")
        for pfx in ("1.1.1.0/24", "2.2.2.0/24", "4.4.4.0/24", "5.5.5.0/24",
                    "6.6.6.0/24", "7.7.7.0/24", "203.0.113.0/24", "198.51.100.0/24"):
            self.assertIn(pfx, china, pfx)
        self.assertNotIn("3.3.3.0/24", china, "登记在 SG 的段不得进中国表")
        # 192.0.2.0/24 挖掉 manual_exclude 的 .200/29 之后应精确剩下 5 段
        self.assertEqual({c for c in china if c.startswith("192.0.2.")},
                         {"192.0.2.0/25", "192.0.2.128/26", "192.0.2.192/29",
                          "192.0.2.208/28", "192.0.2.224/27"})

    def test_axis_b_operators(self):
        tele, edu = self.read("china-telecom"), self.read("china-cernet")
        self.assertEqual(tele, {"1.1.1.0/24", "4.4.4.0/24", "203.0.113.0/28"}, tele)
        self.assertEqual(edu, {"2.2.2.0/24"}, edu)
        self.assertNotIn("7.7.7.0/24", tele, "无规则的境内 ASN 不该被硬塞进某个运营商")
        self.assertNotIn("2.2.2.0/24", tele, "教育网经电信转接必须仍是教育网")
        self.assertNotIn("3.3.3.0/24", tele, "境外登记的段不得进运营商列表")

    def test_lists_are_disjoint_and_covered_by_china(self):
        tele, edu, china = self.read("china-telecom"), self.read("china-cernet"), self.read("china")
        self.assertTrue(tele.isdisjoint(edu), "运营商列表必须互斥")
        nets = [ipaddress.ip_network(c)
                for fam in ("ipv4", "ipv6") for c in self.read("china", fam)]
        for key in ("china-telecom", "china-cernet"):
            for fam in ("ipv4", "ipv6"):
                for c in self.read(key, fam):
                    net = ipaddress.ip_network(c)
                    # 注意：ipaddress 的 <= 是排序语义，包含关系要用 subnet_of()
                    self.assertTrue(any(net.subnet_of(w) for w in nets
                                        if w.version == net.version),
                                    "%s %s 不在中国表内" % (key, c))

    def test_ipv6(self):
        self.assertIn("240e:100::/40", self.read("china", "ipv6"))
        self.assertIn("240e:100::/40", self.read("china-telecom", "ipv6"))
        self.assertNotIn("240f::/32", self.read("china", "ipv6"))

    def test_manual_include_has_no_operator(self):
        self.assertIn("198.51.100.0/24", self.read("china"))
        self.assertNotIn("198.51.100.0/24", self.read("china-telecom"))
        self.assertNotIn("198.51.100.0/24", self.read("china-cernet"))

    def test_audit_files(self):
        for name in ("sources.json", "asn-owner.txt", "conflicts.txt",
                     "china-other-operator.txt", "cn-asn-unmatched.txt",
                     "announced-not-registered.txt"):
            self.assertTrue(os.path.isfile(os.path.join(self.out, "audit", name)), name)
        with open(os.path.join(self.out, "audit", "china-other-operator.txt"),
                  encoding="utf-8") as fh:
            other = fh.read()
        self.assertIn("5.5.5.0/24", other, "境内登记但判不出运营商的段应进审计")
        self.assertIn("6.6.6.0/24", other, "境外 ASN 宣告的境内段应进审计")
        self.assertIn("7.7.7.0/24", other, "判不出运营商的境内段应进审计")
        with open(os.path.join(self.out, "audit", "announced-not-registered.txt"),
                  encoding="utf-8") as fh:
            unreg = fh.read()
        self.assertIn("4.4.4.0/24", unreg, "无登记但由境内骨干宣告的段应进审计")
        with open(os.path.join(self.out, "audit", "cn-asn-unmatched.txt"),
                  encoding="utf-8") as fh:
            self.assertIn("AS4837", fh.read(), "境内 ASN 无规则匹配应进待补充审计")

    def test_evidence_ranks_recorded(self):
        ranks = self.stat()["conflicts"]["by_rank"]
        self.assertIn("BGP origin", ranks)
        self.assertGreater(ranks["BGP origin"]["v4"], 0)

    def test_query_roundtrip(self):
        argv = sys.argv
        try:
            self.assertEqual(chinaip.main(["query", "1.1.1.1", "--out", self.out]), 0)
            self.assertEqual(chinaip.main(["query", "3.3.3.3", "--out", self.out]), 1)
        finally:
            sys.argv = argv


if __name__ == "__main__":
    unittest.main(verbosity=2)
