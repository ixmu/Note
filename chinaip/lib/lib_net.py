"""CIDR / 地址区间工具（仅用标准库）。

设计要点：
- 用整数区间 [start, end) 表示地址段：并集/差集/包含判断比直接操作 CIDR 更快更准；
- 输出前再分解为 CIDR，并用 ipaddress.collapse_addresses 做最优聚合；
- IPv4 / IPv6 分别维护，避免整数空间混淆。
"""
from __future__ import annotations

import bisect
import ipaddress
from typing import Iterable, Iterator

IPV4 = 4
IPV6 = 6
_MAXBITS = {IPV4: 32, IPV6: 128}
_ADDRCLS = {IPV4: ipaddress.IPv4Address, IPV6: ipaddress.IPv6Address}


def net_to_range(net) -> tuple[int, int, int]:
    """CIDR/网络对象 -> (family, start, end)，end 为开区间。"""
    if isinstance(net, str):
        net = ipaddress.ip_network(net.strip(), strict=False)
    return net.version, int(net.network_address), int(net.broadcast_address) + 1


def range_to_nets(family: int, start: int, end: int) -> list:
    """任意整数区间 -> 覆盖它的最小 CIDR 集合（贪心按前缀对齐切分）。"""
    max_bits = _MAXBITS[family]
    cls = _ADDRCLS[family]
    nets = []
    cur = start
    while cur < end:
        remaining = end - cur
        if cur == 0:
            host_bits = max_bits
        else:
            host_bits = (cur & -cur).bit_length() - 1
        while host_bits > 0 and (1 << host_bits) > remaining:
            host_bits -= 1
        nets.append(ipaddress.ip_network("%s/%d" % (cls(cur).compressed, max_bits - host_bits), strict=True))
        cur += 1 << host_bits
    return nets


class IntervalSet:
    """单地址族的整数区间集合，支持增、并、差、包含、容量统计。

    两种用法：
    - 批量构建：反复 add()/add_net()，最后 finalize() 归并；
    - 增量刷漆（冲突消解时用）：insert() + minus()，二者都保持内部有序，无需再排序。
    """

    def __init__(self, family: int = IPV4):
        if family not in (IPV4, IPV6):
            raise ValueError("family must be 4 or 6")
        self.family = family
        self._raw: list[tuple[int, int]] = []
        self._starts: list[int] = []
        self._ends: list[int] = []
        self._finalized = False

    # ---------- 构建 ----------
    def add(self, start: int, end: int) -> None:
        if end > start:
            self._raw.append((start, end))
            self._finalized = False

    def add_net(self, net) -> None:
        f, s, e = net_to_range(net)
        if f != self.family:
            raise ValueError("family mismatch: %r vs %r" % (f, self.family))
        self.add(s, e)

    def update(self, nets: Iterable) -> "IntervalSet":
        for n in nets:
            self.add_net(n)
        return self

    def finalize(self) -> "IntervalSet":
        """把 add() 暂存的区间并入内部有序结构（幂等，不清空已有内容）。"""
        if not self._raw:
            self._finalized = True
            return self
        items = sorted(self._raw)
        self._raw = []
        if not self._starts:                                  # 快路径：一次线性归并
            for s, e in items:
                if self._ends and s <= self._ends[-1]:        # 重叠或相邻都合并，结果更紧凑
                    if e > self._ends[-1]:
                        self._ends[-1] = e
                    continue
                self._starts.append(s)
                self._ends.append(e)
        else:                                                 # 与 insert() 混用时的慢路径
            for s, e in items:
                self.insert(s, e)
        self._finalized = True
        return self

    def insert(self, start: int, end: int) -> None:
        """增量插入 [start,end) 并就地归并（O(log n) 定位 + 局部挪动）。"""
        if end <= start:
            return
        if self._raw:
            self.finalize()
        S, E = self._starts, self._ends
        i = bisect.bisect_left(S, start)
        if i > 0 and E[i - 1] >= start:                       # 左邻已 overlapping/adjacent，并入左邻
            i -= 1
            start = S[i]
        e = end
        j = i
        while j < len(S) and S[j] <= e:                       # 吸收右侧所有被接住的区间
            if E[j] > e:
                e = E[j]
            j += 1
        S[i:j] = [start]
        E[i:j] = [e]

    def minus(self, start: int, end: int) -> list[tuple[int, int]]:
        """[start,end) 中尚未被本集合覆盖的部分（升序、不相交）。"""
        self._check()
        S, E = self._starts, self._ends
        out: list[tuple[int, int]] = []
        i = bisect.bisect_right(S, start) - 1
        if i < 0 or E[i] <= start:
            i += 1
        cur = start
        while i < len(S) and S[i] < end:
            s, e = S[i], E[i]
            if s > cur:
                out.append((cur, min(s, end)))
            if e > cur:
                cur = e
            if cur >= end:
                break
            i += 1
        if cur < end:
            out.append((cur, end))
        return out

    def _check(self) -> None:
        if not self._finalized:
            self.finalize()

    # ---------- 查询 ----------
    def contains(self, start: int, end: int) -> bool:
        """[start, end) 是否被完整覆盖。"""
        self._check()
        i = bisect.bisect_right(self._starts, start) - 1
        return i >= 0 and self._ends[i] >= end

    def contains_net(self, net) -> bool:
        f, s, e = net_to_range(net)
        return f == self.family and self.contains(s, e)

    def overlaps(self, start: int, end: int) -> bool:
        self._check()
        i = bisect.bisect_right(self._starts, start) - 1
        if i >= 0 and self._ends[i] > start:
            return True
        j = bisect.bisect_left(self._starts, end - 1)
        return j < len(self._starts) and self._starts[j] < end

    def covering(self, start: int) -> int | None:
        """包含 start 的区间右端，用于调试/审计。"""
        self._check()
        i = bisect.bisect_right(self._starts, start) - 1
        if i >= 0 and self._ends[i] > start:
            return self._ends[i]
        return None

    def total(self) -> int:
        self._check()
        return sum(e - s for s, e in zip(self._starts, self._ends))

    def count(self) -> int:
        self._check()
        return len(self._starts)

    def __len__(self) -> int:
        return self.count()

    def __iter__(self) -> Iterator[tuple[int, int]]:
        self._check()
        return iter(list(zip(self._starts, self._ends)))

    # ---------- 集合运算 ----------
    def union(self, other: "IntervalSet") -> "IntervalSet":
        out = IntervalSet(self.family)
        for s, e in self:
            out.add(s, e)
        for s, e in other:
            out.add(s, e)
        return out.finalize()

    def intersect(self, other: "IntervalSet") -> "IntervalSet":
        """self ∩ other（两个集合都已排好序，线性扫描）。"""
        if other.family != self.family:
            raise ValueError("family mismatch")
        self._check()
        other._check()
        a = list(zip(self._starts, self._ends))
        b = list(zip(other._starts, other._ends))
        out = IntervalSet(self.family)
        i = j = 0
        while i < len(a) and j < len(b):
            s = a[i][0] if a[i][0] > b[j][0] else b[j][0]
            e = a[i][1] if a[i][1] < b[j][1] else b[j][1]
            if s < e:
                out.add(s, e)
            if a[i][1] < b[j][1]:
                i += 1
            else:
                j += 1
        return out.finalize()

    def subtract(self, other: "IntervalSet") -> "IntervalSet":
        """self - other。"""
        out = IntervalSet(self.family)
        for s, e in self:
            for a, b in self.minus_ranges(s, e, other):
                out.add(a, b)
        return out.finalize()

    @staticmethod
    def minus_ranges(start: int, end: int, other: "IntervalSet") -> list[tuple[int, int]]:
        other._check()
        return other.minus(start, end)

    # ---------- 输出 ----------
    def to_networks(self, prefer: Iterable | None = None) -> list:
        """区间 -> CIDR 列表（已聚合）。

        prefer: 该集合的原始 CIDR。给定时直接用原始 CIDR + collapse_addresses，
        这样输出仍是合法前缀且与真实分配粒度一致；否则按整数区间贪心分解。
        """
        if prefer is not None:
            nets = [n for n in prefer if n.version == self.family]
        else:
            nets = []
            for s, e in self:
                nets.extend(range_to_nets(self.family, s, e))
        return list(ipaddress.collapse_addresses(nets))

    def to_cidrs(self, prefer: Iterable | None = None) -> list[str]:
        return sorted(n.with_prefixlen for n in self.to_networks(prefer))


def collapse(nets: Iterable, family: int) -> list:
    return list(ipaddress.collapse_addresses([n for n in nets if n.version == family]))


def parse_cidrs(token: str) -> list:
    """宽松解析 `1.2.3.0/24`、`1.2.3.4/29`（非对齐自动拆）、`10.0.0.0 - 10.0.0.255`、单 IP。"""
    token = token.strip().rstrip(";,")
    if not token:
        return []
    if " - " in token or "-" == token[:1]:
        parts = token.split("-")
        if len(parts) == 2:
            try:
                return list(ipaddress.summarize_address_range(
                    ipaddress.ip_address(parts[0].strip()), ipaddress.ip_address(parts[1].strip())))
            except ValueError:
                return []
        return []
    try:
        return [ipaddress.ip_network(token, strict=False)]
    except ValueError:
        return []
