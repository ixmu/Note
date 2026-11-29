"""lib_net 单元测试（不依赖网络）。"""
import ipaddress
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import lib_net as L


def nets(*cidrs):
    return [ipaddress.ip_network(c, strict=False) for c in cidrs]


class TestRangeToNets(unittest.TestCase):
    def test_aligned(self):
        self.assertEqual([n.with_prefixlen for n in L.range_to_nets(4, *L.net_to_range("1.0.0.0/24")[1:])],
                         ["1.0.0.0/24"])

    def test_unaligned(self):
        f, s, e = L.net_to_range("10.0.0.5")            # 单地址
        self.assertEqual([n.with_prefixlen for n in L.range_to_nets(f, s, e)], ["10.0.0.5/32"])

    def test_partial_range(self):
        f, s, e = L.net_to_range("192.168.0.0/24")
        got = [n.with_prefixlen for n in L.range_to_nets(f, s + 1, e)]
        self.assertEqual(got, ["192.168.0.1/32", "192.168.0.2/31", "192.168.0.4/30",
                               "192.168.0.8/29", "192.168.0.16/28", "192.168.0.32/27",
                               "192.168.0.64/26", "192.168.0.128/25"])

    def test_v6(self):
        f, s, e = L.net_to_range("2001:db8::/32")
        self.assertEqual([n.with_prefixlen for n in L.range_to_nets(f, s, e)], ["2001:db8::/32"])


class TestIntervalSet(unittest.TestCase):
    def test_finalize_merges_adjacent_and_overlap(self):
        iv = L.IntervalSet(4)
        iv.update(nets("10.0.0.0/24", "10.0.1.0/24", "10.0.2.0/25", "10.0.0.128/25"))
        iv.finalize()
        self.assertEqual(list(iv), [(167772160, 167772160 + 640)])
        self.assertEqual(iv.count(), 1)
        self.assertEqual(iv.total(), 640)

    def test_insert_incremental(self):
        iv = L.IntervalSet(4)
        for c in ["10.0.5.0/24", "10.0.0.0/24", "10.0.1.0/24", "10.0.3.0/24",
                  "10.0.2.128/25", "10.0.6.0/24", "10.0.2.0/25"]:
            f, s, e = L.net_to_range(c)
            iv.insert(s, e)
        self.assertEqual([n.with_prefixlen for n in iv.to_networks()],
                         ["10.0.0.0/22", "10.0.5.0/24", "10.0.6.0/24"])  # 5.0/24+6.0/24 无法合成单一前缀
        # 覆盖式插入不应改变总量
        before = iv.total()
        iv.insert(*L.net_to_range("10.0.0.0/23")[1:])
        self.assertEqual(iv.total(), before)

    def test_insert_random_matches_finalize(self):
        import random
        rnd = random.Random(20261125)
        ref = L.IntervalSet(4)
        inc = L.IntervalSet(4)
        for _ in range(4000):
            base = rnd.randrange(0, 1 << 24) << 8
            size = 2 ** rnd.randrange(0, 9) * 256
            ref.add(base, base + size)
            inc.insert(base, base + size)
        ref.finalize()
        self.assertEqual(list(ref), list(inc))

    def test_minus(self):
        iv = L.IntervalSet(4)
        iv.update(nets("10.0.0.0/24", "10.0.2.0/24"))
        f, s, e = L.net_to_range("10.0.0.0/16")
        got = iv.minus(s, e)
        self.assertEqual([L._ADDRCLS[4](a).compressed + "-" + L._ADDRCLS[4](b - 1).compressed
                          for a, b in got],
                         ["10.0.1.0-10.0.1.255", "10.0.3.0-10.0.255.255"])

    def test_minus_covered(self):
        iv = L.IntervalSet(4)
        iv.update(nets("10.0.0.0/8"))
        self.assertEqual(iv.minus(*L.net_to_range("10.1.2.0/24")[1:]), [])

    def test_minus_partial_both_sides(self):
        iv = L.IntervalSet(4)
        iv.update(nets("10.0.0.64/26"))
        f, s, e = L.net_to_range("10.0.0.0/26")
        got = iv.minus(s, e)
        self.assertEqual([(L._ADDRCLS[4](a).compressed, L._ADDRCLS[4](b - 1).compressed) for a, b in got],
                         [("10.0.0.0", "10.0.0.63")])

    def test_family_isolation(self):
        v6 = L.IntervalSet(6)
        v6.update(nets("2001:db8::/32"))
        self.assertEqual(v6.total(), 1 << 96)
        self.assertFalse(v6.contains_net("2001:db9::/32"))

    def test_overlaps(self):
        iv = L.IntervalSet(4)
        iv.update(nets("10.0.0.0/24"))
        self.assertTrue(iv.overlaps(*L.net_to_range("10.0.0.128/25")[1:]))
        self.assertFalse(iv.overlaps(*L.net_to_range("10.0.1.0/24")[1:]))
        self.assertFalse(iv.overlaps(*L.net_to_range("9.255.255.0/24")[1:]))

    def test_subtract(self):
        a = L.IntervalSet(4).update(nets("10.0.0.0/8"))
        b = L.IntervalSet(4).update(nets("10.1.0.0/16"))
        out = a.subtract(b)
        self.assertEqual(out.total(), (1 << 24) - (1 << 16))

    def test_parse_cidrs(self):
        self.assertEqual([str(x) for x in L.parse_cidrs("1.2.3.0/24")], ["1.2.3.0/24"])
        self.assertEqual([str(x) for x in L.parse_cidrs("1.2.3.4")], ["1.2.3.4/32"])
        self.assertEqual([str(x) for x in L.parse_cidrs("10.0.0.0 - 10.0.0.255")], ["10.0.0.0/24"])
        self.assertEqual(L.parse_cidrs("not-an-ip"), [])
        self.assertEqual(L.parse_cidrs(""), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
