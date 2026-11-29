"""lib_classify 规则引擎的单测（含对 shipped config/operators.json 的一致性检查）。"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import lib_classify                                   # noqa: E402

CONFIG = os.path.join(HERE, "..", "config", "operators.json")

MINI = {
    "cn_country_codes": ["CN"],
    "max_hops": 2,
    "operators": [
        {"key": "a-high", "name": "A", "priority": 90, "in_china": True,
         "asn": [100], "patterns": ["\\bedu\\b"], "anti_patterns": ["\\bedu\\s+mall\\b"]},
        {"key": "b-low", "name": "B", "priority": 10, "in_china": True,
         "asn": [200, 201], "asn_exclude": [201], "patterns": ["\\bunicom\\b"],
          "mntainers": ["MAINT-B"]},
        {"key": "c-off", "name": "C", "priority": 80, "enabled": False, "in_china": False,
         "asn": [300], "patterns": ["\\bcnc\\b"]},
    ],
}


def mini():
    return lib_classify.Classifier(json.loads(json.dumps(MINI)))     # 深拷贝，避免用例互污


class TestClassifier(unittest.TestCase):
    def setUp(self):
        self.clf = mini()

    def test_priority_order(self):
        """两个运营商的关键词同时出现时，priority 大者胜。"""
        both = lib_classify.Classifier({
            "operators": [
                {"key": "low", "priority": 10, "patterns": ["unicom"]},
                {"key": "high", "priority": 90, "patterns": ["cernet", "unicom"]},
            ]})
        self.assertEqual(both.match_fields(["China Unicom CERNET backbone"]), "high")
        self.assertEqual(self.clf.match_fields(["nothing here", "CHINA UNICOM GPU"]), "b-low")

    def test_bare_word_gets_boundaries(self):
        """裸词自动加词边界：不能让 cnc 命中 ACNC / CNCN 之类。"""
        op = lib_classify.Operator({"key": "u", "patterns": ["cnc"]})
        self.assertTrue(op.match_text("CNC Group Ltd"))
        self.assertTrue(op.match_text("Tianjin CNC, No.1"))
        self.assertFalse(op.match_text("ACNC Limited"))
        self.assertFalse(op.match_text("CNCNNet"))

    def test_anti_pattern_wins(self):
        self.assertIsNone(self.clf.match_fields(["EDU MALL Shopping Centre"]))
        self.assertEqual(self.clf.match_fields(["CERNET edu"]), "a-high")

    def test_match_fields_is_per_field(self):
        """逐字段匹配：脏字段不应把干净字段带偏。"""
        self.assertEqual(self.clf.match_fields(["乱码", "China Unicom"]), "b-low")
        self.assertIsNone(self.clf.match_fields([]))
        self.assertIsNone(self.clf.match_fields(["", None]))

    def test_asn_map_and_exclude(self):
        self.assertEqual(self.clf.match_asn(100), "a-high")
        self.assertEqual(self.clf.match_asn(200), "b-low")
        self.assertIsNone(self.clf.match_asn(201))          # asn_exclude
        self.assertIsNone(self.clf.match_asn(300))          # 运营商已禁用
        self.assertIsNone(self.clf.match_asn(None))
        self.assertIsNone(self.clf.match_asn(999999))

    def test_first_wins_on_duplicate_asn(self):
        """同一 ASN 出现在多个运营商：按 priority 先注册者胜（operators.json 靠这个兜歧义）。"""
        clf = lib_classify.Classifier({"operators": [
            {"key": "big", "priority": 80, "asn": [4808]},
            {"key": "small", "priority": 20, "asn": [4808]}]})
        self.assertEqual(clf.match_asn(4808), "big")

    def test_mntainer(self):
        op = lib_classify.Operator({"key": "ct", "mntainers": ["(?i)MAINT-CHINANET"]})
        self.assertTrue(op.match_mntainer("MAINT-CHINANET331-AP"))
        self.assertFalse(op.match_mntainer("MAINT-CNNIC-AP"))
        self.assertFalse(op.match_mntainer(""))
        self.assertEqual(self.clf.match_mntainer(["X", "MAINT-B-AP"]), "b-low")

    def test_match_as_name_country_guard(self):
        self.assertEqual(self.clf.match_as_name(5, "EDU-AS", country="CN"), "a-high")
        self.assertIsNone(self.clf.match_as_name(5, "EDU-AS", country="US"))
        self.assertEqual(self.clf.match_as_name(5, "EDU-AS"), "a-high")       # 无国别时不拦

    def test_match_path_stops_at_unknown(self):
        """origin 未知就停：不能跨过境外 transit 把客户网络算给上游。"""
        key, hop = self.clf.match_path([701, 100])          # 701 未知
        self.assertIsNone(key)
        self.assertEqual(hop, 0)
        self.assertIn(701, self.clf.unmatched_asn)
        key, hop = self.clf.match_path([100, 200])
        self.assertEqual((key, hop), ("a-high", 0))
        key, hop = self.clf.match_path([])
        self.assertEqual((key, hop), (None, -1))

    def test_match_path_via_as_names(self):
        """origin ASN 不在白名单，但名称可归类（asn.txt 兜底）。"""
        key, hop = self.clf.match_path([65000, 200], {65000: "Some UNICOM Regional Network"})
        self.assertEqual((key, hop), ("b-low", 0))
        key, hop = self.clf.match_path([65000], {65000: "Random Hosting"})
        self.assertIsNone(key)

    def test_is_cn_operator_and_title(self):
        self.assertTrue(self.clf.is_cn_operator("a-high"))
        self.assertFalse(self.clf.is_cn_operator("c-off"))   # 禁用
        self.assertFalse(self.clf.is_cn_operator(None))
        op = lib_classify.Classifier({"operators": [
            {"key": "x", "priority": 1, "in_china": False, "patterns": []}]})
        self.assertFalse(op.is_cn_operator("x"))
        self.assertEqual(self.clf.title("a-high"), "A")
        self.assertEqual(self.clf.title("nope"), "nope")


class TestShippedConfig(unittest.TestCase):
    """config/operators.json 必须自洽：它才是真正跑在生产上的规则。"""

    @classmethod
    def setUpClass(cls):
        with open(CONFIG, encoding="utf-8") as fh:
            cls.cfg = json.load(fh)
        cls.clf = lib_classify.Classifier(cls.cfg)

    def test_keys_and_priorities(self):
        keys = [o.key for o in self.clf.operators]
        self.assertEqual(sorted(keys), ["china-broadcast", "china-cernet", "china-cstnet",
                                        "china-mobile", "china-telecom", "china-unicom"])
        self.assertEqual(len(set(keys)), len(keys))
        self.assertEqual([o.priority for o in self.clf.operators],
                         sorted((o.priority for o in self.clf.operators), reverse=True))
        self.assertTrue(all(o.in_china for o in self.clf.operators))

    def test_asn_not_shared_across_operators(self):
        """同一 ASN 只允许出现在一个运营商的白名单里（跨运营商重叠靠 priority 隐式消解，容易踩坑）。"""
        seen = {}
        for op in self.clf.operators:
            for asn in op.asns:
                self.assertNotIn(asn, seen, "AS%d 同时属于 %s 和 %s" % (asn, seen.get(asn), op.key))
                seen[asn] = op.key

    def test_all_regexes_compile(self):
        for op in self.clf.operators:
            for rx in op._patterns + op._anti + op._mnt:
                self.assertTrue(hasattr(rx, "search"))

    def test_known_backbones(self):
        want = {4134: "china-telecom", 4809: "china-telecom", 4837: "china-unicom",
                4808: "china-unicom", 9808: "china-mobile", 9394: "china-mobile",
                4538: "china-cernet", 23910: "china-cernet", 7641: "china-broadcast",
                17775: "china-cstnet"}
        for asn, key in want.items():
            self.assertEqual(self.clf.match_asn(asn), key, "AS%d 归类错误" % asn)

    def test_tricky_names(self):
        cases = {
            "CHINA169 Backbone of China": "china-unicom",
            "China Telecom Global Limited": "china-telecom",
            "CERNET2 CORE": "china-cernet",
            "Huashu media&Network Limited": None,          # 华数：不在白名单，交给文本兜底/不判
            "Telecom Malaysia Berhad": None,
        }
        for text, key in cases.items():
            self.assertEqual(self.clf.match_fields([text]), key, text)

    def test_cn_country_codes_present(self):
        self.assertIn("CN", self.cfg["cn_country_codes"])
        self.assertTrue(self.cfg["china"]["trusted_backbone_asn"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
