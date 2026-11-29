"""数据源下载与解析（只用标准库：urllib / gzip / bz2 / struct / re）。

每个源解析成统一的"标签"记录 Label（dict）：
    kind   'prefix' | 'asn'
    fam    4 | 6 | 0（kind=asn 时）
    net    ip_network（kind=prefix 时）
    asn    int（kind=asn 时）
    cc     该记录自带的注册国别（两字母，可能为 None）
    op     运营商 key；None 表示"只说明有登记/有宣告，但判不出运营商"
    rank   证据强度：1 手工 / 2 WHOIS·IRR 注册 / 3 ip.cn 或参考库 / 4 BGP origin / 5 BGP 转接跳 / 9 仅登记
    src    源 key（审计用）
    note   审计说明（命中的字段值等）

设计原则：解析器只负责"取证"，冲突消解与归类顺序全部放在 chinaip.py 里，方便单测。
"""
from __future__ import annotations

import bz2
import gzip
import hashlib
import io
import ipaddress
import json
import os
import re
import struct
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lib_net

UA = "chinaip/1.0 (+https://github.com/  china operator ip lists; auto-generated)"


# --------------------------------------------------------------------------
# 下载与缓存
# --------------------------------------------------------------------------
class Fetcher:
    """带缓存、镜像、软失败处理的下载器。缓存目录里再记一份 index.json 便于审计。"""

    def __init__(self, cache_dir: str, offline: bool = False, log=print, timeout: int = 120,
                 retries: int = 2):
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.offline = offline
        self.log = log
        self.timeout = timeout
        self.retries = max(1, retries)
        self.index_file = self.cache / "index.json"
        self.index = {}
        if self.index_file.exists():
            try:
                self.index = json.loads(self.index_file.read_text(encoding="utf-8"))
            except Exception:
                self.index = {}

    def _commit(self, name: str, size: int, sha: str, url: str) -> Path:
        self.index[name] = {
            "url": url, "size": size, "sha256": sha[:16],
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self.index_file.write_text(json.dumps(self.index, indent=1, ensure_ascii=False),
                                   encoding="utf-8")
        return self.cache / name

    @staticmethod
    def _default_name(url: str) -> str:
        """默认缓存文件名：优先用 URL 的 basename（和手工 curl 下来的缓存对得上）。"""
        tail = url.rstrip("/").split("/")[-1]
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tail or ""):
            return tail
        return re.sub(r"[^A-Za-z0-9._-]+", "_", url.rstrip("/").split("://", 1)[-1])

    def path_for(self, url: str, name: str | None = None) -> Path:
        return self.cache / (name or self._default_name(url))

    def get(self, url: str, name: str | None = None, max_age: float | None = None,
            soft_fail: bool = False, mirrors: list[str] | None = None) -> Path | None:
        """下载 url 到 cache/name 并返回本地路径；失败时（soft_fail）回退旧缓存或返回 None。"""
        name = name or self._default_name(url)
        path = self.cache / name
        if max_age is not None and path.exists():
            age = time.time() - path.stat().st_mtime
            if age < max_age:
                self.log("  = %-52s 缓存 %5.1f h，跳过下载" % (name[:52], age / 3600))
                return path
        if self.offline:
            if path.exists():
                return path
            if soft_fail:
                self.log("  - %-52s offline 且无缓存，跳过" % name[:52])
                return None
            raise IOError("offline and no cache for %s" % url)
        last_exc: Exception | None = None
        for u in [url] + list(mirrors or []):
            for attempt in range(1, self.retries + 1):
                try:
                    req = urllib.request.Request(u, headers={"User-Agent": UA, "Accept": "*/*"})
                    h = hashlib.sha256()
                    tmp = self.cache / (name + ".part")
                    got = 0
                    with urllib.request.urlopen(req, timeout=self.timeout) as r, \
                            open(tmp, "wb") as out:
                        while True:                       # 流式落盘，RIB 几百 MB 也不占内存
                            chunk = r.read(1 << 20)
                            if not chunk:
                                break
                            got += len(chunk)
                            h.update(chunk)
                            out.write(chunk)
                    if not got:
                        tmp.unlink(missing_ok=True)
                        raise IOError("empty body")
                    os.replace(tmp, self.cache / name)
                    self.log("  + %-52s %8.2f MB" % (u[:52], got / 1e6))
                    return self._commit(name, got, h.hexdigest(), u)
                except Exception as exc:                                   # noqa: BLE001
                    last_exc = exc
                    if attempt < self.retries:
                        time.sleep(1.5 * attempt)
        msg = "失败(%s)" % (last_exc.__class__.__name__ if last_exc else "?")
        if path.exists():
            self.log("  ! %-52s %s，使用上次缓存" % (name[:52], msg))
            return path
        if soft_fail:
            self.log("  ! %-52s %s，跳过该源" % (name[:52], msg))
            return None
        raise IOError("download failed: %s (%s)" % (url, last_exc))

    def open_text(self, path):
        """按魔数自动解压，返回文本 StringIO（小文件用；RIB 请用 open_stream）。"""
        raw = Path(path).read_bytes()
        if raw[:2] == b"\x1f\x8b":
            data = gzip.decompress(raw)
        elif raw[:3] == b"BZh":
            data = bz2.decompress(raw)
        else:
            data = raw
        return io.StringIO(data.decode("utf-8", errors="replace"))

    def open_stream(self, path):
        """返回二进制流（惰性解压，适合大文件）。"""
        path = Path(path)
        with open(path, "rb") as fh:
            magic = fh.read(3)
        if magic[:2] == b"\x1f\x8b":
            return gzip.open(path, "rb")
        if magic == b"BZh":
            return bz2.open(path, "rb")
        return open(path, "rb")


# --------------------------------------------------------------------------
# RIR delegated extended statistics（登记国别的权威来源）
# --------------------------------------------------------------------------
def ip_net(start: str, fam: int, size: str):
    """RIR 统计行 -> CIDR。ipv4 的 size 是地址数量，ipv6 的 size 是前缀长度。"""
    if fam == 4:
        cnt = int(size)
        if cnt <= 0 or (cnt & (cnt - 1)) != 0:
            return None
        return ipaddress.ip_network("%s/%d" % (start, 32 - (cnt.bit_length() - 1)), strict=False)
    return ipaddress.ip_network("%s/%s" % (start, size), strict=False)


def iter_rir_stats(ft: Fetcher, urls: list[str], log=print, cn_cc=("CN",)):
    """解析 delegated-*-extended-latest。

    产出所有 IPv4 登记段（不限国别，用来识别"无登记空间"）+ CN 的 IPv6 段，
    以及 CN 的 ASN 注册记录。调用方按 cc 字段分别建集合。
    """
    for url in urls:
        p = ft.get(url, soft_fail=True)
        if p is None:
            continue
        rir = re.sub(r"^delegated-|-extended-latest$", "", p.name)
        n4 = n6 = n_asn = 0
        with ft.open_text(p) as fh:
            for line in fh:
                if line.startswith("#") or not line.strip():
                    continue
                f = line.rstrip("\n").split("|")
                if len(f) < 7:
                    continue
                reg, cc, typ, start, size, date, status = f[:7]
                cc = cc.strip().upper()
                if typ in ("ipv4", "ipv6"):
                    fam = 4 if typ == "ipv4" else 6
                    if cc not in cn_cc and fam == 6:
                        continue                                  # 境外 IPv6 用不上，省内存
                    try:
                        net = ip_net(start, fam, size)
                    except (ValueError, TypeError):
                        continue
                    if net is None or status.strip().lower() == "available":
                        continue
                    if fam == 4:
                        n4 += 1
                    else:
                        n6 += 1
                    yield {"kind": "prefix", "fam": fam, "net": net, "asn": None, "cc": cc,
                           "op": None, "rank": 9, "src": "rir-" + rir,
                           "note": "%s|%s|%s" % (reg, date, status)}
                elif typ == "asn" and cc in cn_cc:
                    m = re.match(r"(?i)^(?:as)?(\d+)$", start.strip())
                    if not m:
                        continue
                    n_asn += 1
                    yield {"kind": "asn", "fam": 0, "net": None, "asn": int(m.group(1)), "cc": cc,
                           "op": None, "rank": 9, "src": "rir-" + rir,
                           "note": "%s|%s|%s|%s" % (reg, date, status, "|".join(f[7:]))}
        log("    %-28s CN/全部 IPv4 %-7d IPv6 %-6d ASN %d" % (p.name[:28], n4, n6, n_asn))


# --------------------------------------------------------------------------
# WHOIS / IRR 转储
# --------------------------------------------------------------------------
def iter_whois_objects(ft: Fetcher, path: Path):
    """按空行切分 WHOIS 对象 -> dict(field -> [values])，支持续行。"""
    with ft.open_stream(path) as fh:
        buf: dict[str, list[str]] = {}
        tkey = None
        for chunk in fh:
            line = chunk.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line.strip():
                if buf:
                    yield buf
                    buf, tkey = {}, None
                continue
            if line[0] in "%#":
                continue
            if ":" not in line or re.match(r"^[A-Za-z0-9_-]+\s*\{", line):
                if tkey and line.startswith((" ", "\t")):          # 属性的续行
                    buf[tkey].append(line.strip())
                continue
            k, v = line.split(":", 1)
            k = k.strip().lower()
            if v.startswith(" "):
                v = v[1:]
            buf.setdefault(k, []).append(v)
            tkey = k
        if buf:
            yield buf


def _origin_asn_in_remarks(obj: dict, clf) -> tuple[str | None, str]:
    """APNIC 常见写法 remarks: ... origin AS4538 ...，这是很强的归属信号。"""
    for remark in obj.get("remarks", []):
        m = re.search(r"(?i)\borigin\s*(?:asn)?\s*(\d{1,6})\b", remark)
        if m:
            return clf.match_asn(int(m.group(1))), "origin-as=%s" % m.group(1)
    return None, ""


def whois_inetnum_labels(ft: Fetcher, path: Path, clf, url: str, log=print,
                         cn_cc=("CN",)):
    """inetnum / inet6num -> 前缀运营商标签。

    判定顺序：remarks 里的 origin AS -> netname/descr/org 文本 -> mnt-by 维护者。
    只有 country==CN 的对象才允许靠文本/维护者归类（境外同名网络交给 BGP 视图判断）。
    """
    n = lab = 0
    for obj in iter_whois_objects(ft, path):
        rng = obj.get("inetnum") or obj.get("inet6num")
        if not rng:
            continue
        n += 1
        cc = (obj.get("country") or [""])[0].strip().upper()[:2]
        nets: list = []
        for r in rng:
            nets.extend(lib_net.parse_cidrs(r))
        if not nets:
            continue
        in_cn = cc in cn_cc
        key, note = _origin_asn_in_remarks(obj, clf)
        if key is None:
            key = clf.match_fields(obj.get("netname", []) + obj.get("descr", [])
                                   + obj.get("org", []))
            note = "whois-text"
        if key is None:
            key = clf.match_mntainer(obj.get("mnt-by", []) + obj.get("mnt-lower", []))
            note = "mnt-by"
        # 境外登记对象只认 remarks 里的 origin AS；文本/维护者容易误伤（境外同名网络）
        if key is not None and not in_cn and not note.startswith("origin-as"):
            key = None

        for net in nets:
            yield {"kind": "prefix", "fam": net.version, "net": net, "asn": None, "cc": cc or None,
                   "op": key, "rank": 2 if key else 9, "src": url.split("/")[2],
                   "note": note or "cc=%s" % (cc or "?")}
        if key:
            lab += 1
    log("    %-28s inetnum 对象 %-8d 可归类 %d" % (path.name[:28], n, lab))


def whois_route_labels(ft: Fetcher, path: Path, clf, url: str, log=print, cn_cc=("CN",)):
    """route / route6（IRR）-> 前缀运营商标签。route 对象的 origin AS + descr 通常最贴近现实。"""
    n = lab = 0
    for obj in iter_whois_objects(ft, path):
        rng = obj.get("route") or obj.get("route6")
        if not rng:
            continue
        n += 1
        cc = (obj.get("country") or [""])[0].strip().upper()[:2]
        nets: list = []
        for r in rng:
            nets.extend(lib_net.parse_cidrs(r))
        if not nets:
            continue
        asn = None
        m = re.match(r"(?i)^(?:AS)?(\d+)$", (obj.get("origin") or [""])[0].strip())
        if m:
            asn = int(m.group(1))
        key = clf.match_asn(asn) if asn else None
        note = "route-origin=%s" % asn if key else ""
        if key is None:
            key = clf.match_fields(obj.get("descr", []) + obj.get("org", []))
            if key:
                note = "route-descr"
        if key is None:
            key = clf.match_mntainer(obj.get("mnt-by", []) + obj.get("mnt-lower", []))
            if key:
                note = "route-mnt-by"
        if key and cc and cc not in cn_cc and note != ("route-origin=%s" % asn):
            key = None
        for net in nets:
            yield {"kind": "prefix", "fam": net.version, "net": net, "asn": asn, "cc": cc or None,
                   "op": key, "rank": 2 if key else 9, "src": url.split("/")[2],
                   "note": note or "route cc=%s" % (cc or "?")}
        if key:
            lab += 1
    log("    %-28s route 对象 %-8d 可归类 %d" % (path.name[:28], n, lab))


def whois_autnum_labels(ft: Fetcher, path: Path, clf, url: str, log=print, cn_cc=("CN",)):
    """aut-num -> ASN 运营商标签（显式白名单 / 名称文本 / 维护者）。"""
    n = lab = 0
    for obj in iter_whois_objects(ft, path):
        a = (obj.get("aut-num") or [""])[0]
        m = re.match(r"(?i)^(?:AS)?(\d+)$", a.strip())
        if not m:
            continue
        n += 1
        asn = int(m.group(1))
        cc = (obj.get("country") or [""])[0].strip().upper()[:2]
        key = clf.match_asn(asn)
        note = "explicit-asn"
        if key is None:
            key = clf.match_fields(obj.get("as-name", []) + obj.get("descr", []) + obj.get("org", []))
            note = "whois-text"
        if key is None:
            key = clf.match_mntainer(obj.get("mnt-by", []))
            note = "mnt-by"
        if key and note != "explicit-asn" and cc and cc not in cn_cc:
            key = None
        yield {"kind": "asn", "fam": 0, "net": None, "asn": asn, "cc": cc or None, "op": key,
               "rank": 2, "src": url.split("/")[2],
               "note": (note + ("/cc=" + cc if cc else ""))}
        if key:
            lab += 1
    log("    %-28s aut-num %-9d 可归类 %d" % (path.name[:28], n, lab))


def parse_asn_names(ft: Fetcher, path: Path) -> dict[int, tuple[str, str]]:
    """RIPE asn.txt: `<asn> <as-name> - <descr>, <CC>`。

    返回 asn -> (名称文本, 国别)。国别取自行尾的两字母码，用来给 BGP 里
    未识别的 ASN 判断"是不是中国 ASN"，避免把境外同名网络误判成国内运营商。
    """
    out: dict[int, tuple[str, str]] = {}
    with ft.open_text(path) as fh:
        for line in fh:
            m = re.match(r"\s*(\d+)\s+(.*)$", line)
            if not m:
                continue
            text = m.group(2).strip()
            cc = ""
            mc = re.search(r",\s*([A-Za-z]{2})\s*$", text)
            if mc:
                cc = mc.group(1).upper()
            out[int(m.group(1))] = (text, cc)
    return out


# --------------------------------------------------------------------------
# BGP 全表（MRT TABLE_DUMP_V2）
# --------------------------------------------------------------------------
MRT_TYPE_TABLE_DUMP_V2 = 13
MRT_TYPE_TABLE_DUMP = 12

# TABLE_DUMP_V2 子类型（RFC 6396 §4.3）：1=PEER_INDEX_TABLE 2/3=IPv4 4/5=IPv6 6=RIB_GENERIC
_RIB_FAM = {2: 4, 3: 4, 4: 6, 5: 6}
_ATTR_AS_PATH = 2


def _mrt_records(stream, log=print):
    """产出 (type, subtype, payload)。自动识别 12 字节头（普通）与 16 字节头（扩展时间戳）。"""
    read = stream.read
    hdr = read(2)
    if len(hdr) < 2:
        return
    first = struct.unpack("!H", hdr)[0]
    # 扩展时间戳的 8 字节毫秒时间戳高 16 位在可见的未来恒为 0；普通头的秒级时间戳高 16 位非 0。
    if first == 0:
        v6hdr = True
        more = read(14)
        if len(more) < 14:
            return
        t, st, ln = struct.unpack("!HHI", more[6:14])
    else:
        v6hdr = False
        more = read(10)        # 12 字节头 = 时间戳4 + 类型2 + 子类型2 + 长度4
        if len(more) < 10:
            return
        t, st, ln = struct.unpack("!HHI", more[2:10])
    if t > 32 or ln > 64 * 1024 * 1024:
        raise IOError("unrecognised MRT header (type=%d len=%d)" % (t, ln))
    while True:
        payload = read(ln)
        if len(payload) < ln:
            return
        yield t, st, payload
        hdr = read(16 if v6hdr else 12)
        if len(hdr) < (16 if v6hdr else 12):
            return
        if v6hdr:
            t, st, ln = struct.unpack("!HHI", hdr[8:16])
        else:
            t, st, ln = struct.unpack("!HHI", hdr[4:12])


def _aspath_count(payload, off):
    """AS_PATH 段计数：最高位为 1 表示用两字节计数（段数 >= 128）。"""
    b = payload[off]
    off += 1
    if b & 0x80:
        return ((b & 0x7F) << 8) | payload[off], off + 1
    return b, off


def _bgp_attrs(payload, start, end):
    """遍历一段 BGP 路径属性，产出 (属性类型, 值起始, 值结束)。"""
    off = start
    while off + 2 <= end:
        flag = payload[off]
        atype = payload[off + 1]
        off += 2
        # RFC 4271 §4.3：标志位 0x80=Optional 0x40=Transitive 0x20=Partial
        # 0x10=ExtendedLength。well-known 属性（ORIGIN/AS_PATH）实际编码就是 0x40，
        # 扩展长度时是 0x50，所以只能按 0x10 判断长度字段宽度，不能要求 0x80。
        if flag & 0x10:                                   # 扩展长度（2 字节）
            if off + 2 > end:
                return
            alen = struct.unpack_from("!H", payload, off)[0]
            off += 2
        else:                                             # 常规长度（1 字节）
            if off + 1 > end:
                return
            alen = payload[off]
            off += 1
        if alen > end - off:
            return
        yield atype, off, off + alen
        off += alen


def _as_path_asns(payload, v0, v1, out):
    """按序收集 AS_PATH 里的 ASN。RFC 6396：TABLE_DUMP_V2 中 AS 号一律 4 字节编码。"""
    off = v0
    while off + 4 <= v1:
        seg_type = payload[off]
        seg_count, off = _aspath_count(payload, off + 1)   # 段类型 1 字节，其后才是段计数
        if seg_type not in (0, 1, 2, 3):
            break
        need = seg_count * 4
        if need > v1 - off:
            break
        if seg_type != 1:                                   # AS_SET 里的 ASN 无序，不作 origin 依据
            for i in range(off, off + need, 4):
                v = int.from_bytes(payload[i:i + 4], "big")
                if v:
                    out.append(v)
        off += need


def _peer_index_count(payload):
    """PEER_INDEX_TABLE 里的对等体数量（仅用于日志核对）。"""
    try:
        vlen = struct.unpack_from("!H", payload, 4)[0]
        return struct.unpack_from("!H", payload, 6 + vlen)[0]
    except Exception:                                     # noqa: BLE001
        return 0


def _parse_rib_payload(payload, fam, stats):
    """TABLE_DUMP_V2 的一条 RIB 记录 -> (network, {origin_asn: [出现次数, AS_PATH]})

    消息布局（RFC 6396 §4.3.2 图8 / §4.3.4 图10，已用 RouteViews
    rib.20261125.0000.bz2 全量逐记录校验）::

        序号(4) 前缀长度(1) 前缀(ceil(长度/8)) 条目数(2)
        条目 = 对等体索引(2) 生效时间(4) 属性长度(2) BGP属性(属性长度)

    注意序号是 4 字节（旧版 TABLE_DUMP 的 2 字节写法会整体错位 2 字节），并且
    前缀字段末尾带 0~7 位填充，解析时必须先抹掉填充位再补齐到本族宽度。
    """
    bits = 32 if fam == 4 else 128
    if len(payload) < 8:
        stats["too_short"] += 1
        return None
    plen = payload[4]
    if plen == 0:                         # 缺省路由不参与归类
        stats["default_route"] += 1
        return None
    if plen > bits:
        stats["bad_plen"] += 1
        return None
    nb = (plen + 7) // 8
    if len(payload) < 7 + nb:
        stats["too_short"] += 1
        return None
    # 前缀字段只占 ceil(plen/8) 字节，末尾带 0~7 位填充，必须先抹掉填充再按 bits
    # 展开。直接左移 (bits-plen) 会让数值溢出本族宽度：实测 /17~/23 且首字节 >= 2
    # 的 IPv4 前缀被 ip_address() 认成 IPv6（丢 31.5 万条，全折叠成 ::/17 之类），
    # 非整字节的 IPv6 前缀（/44 /52 等）则超出 2**128 抛 ValueError（丢 7.4 万条）。
    keep = int.from_bytes(payload[5:5 + nb], "big") >> (nb * 8 - plen)
    try:
        cls = ipaddress.IPv4Network if fam == 4 else ipaddress.IPv6Network
        net = cls((keep << (bits - plen), plen), strict=False)
    except ValueError:
        stats["bad_plen"] += 1
        return None
    count = struct.unpack_from("!H", payload, 5 + nb)[0]
    off = 7 + nb
    end = len(payload)
    origins: dict[int, list] = {}
    for _ in range(count):
        if off + 8 > end:
            stats["bad_entry"] += 1
            break
        alen = struct.unpack_from("!H", payload, off + 6)[0]
        off += 8
        aend = off + alen
        if alen < 4 or aend > end:
            stats["bad_entry"] += 1
            break
        path: list[int] = []
        for atype, v0, v1 in _bgp_attrs(payload, off, aend):
            if atype == _ATTR_AS_PATH:
                _as_path_asns(payload, v0, v1, path)
                break
        off = aend
        if not path:
            stats["no_path"] += 1
            continue
        rec = origins.get(path[0])
        if rec is None:
            origins[path[0]] = [1, tuple(path[:8])]
        else:
            rec[0] += 1
    if not origins:
        return None
    return net, origins


def iter_mrib(ft: Fetcher, path: Path, log=print, want_cc_prefixes=None, _stats=None):
    """解析 MRT TABLE_DUMP_V2，产出 (network, origin_asn, as_path_tuple, times)。

    times 是该 origin AS 宣告该前缀的路径条数（同一前缀可被多个对等体以不同
    origin 宣告，条数用于挑选最可信的归属）。
    """
    stream = ft.open_stream(path)
    buf = io.BufferedReader(stream, 1 << 20)
    stats = _stats if _stats is not None else {}
    for _k in ("bad_plen", "bad_entry", "too_short", "no_path", "other_subtype", "default_route"):
        stats.setdefault(_k, 0)          # 允许调用方传入普通 dict / Counter
    seen = n4 = n6 = peers = 0
    for t, st, payload in _mrt_records(buf, log):
        if t != MRT_TYPE_TABLE_DUMP_V2:
            continue
        if st == 1:
            peers = _peer_index_count(payload)
            continue
        fam = _RIB_FAM.get(st)
        if fam is None:                                   # 6=RIB_GENERIC 等
            stats["other_subtype"] += 1
            continue
        try:
            got = _parse_rib_payload(payload, fam, stats)
        except Exception:                                 # noqa: BLE001
            stats["bad_entry"] += 1
            continue
        if got is None:
            continue
        net, origins = got
        seen += 1
        if net.version == 4:
            n4 += 1
        else:
            n6 += 1
        for asn, (cnt, apath) in origins.items():
            yield net, asn, apath, cnt
    buf.close()
    log("    %-28s RIB 前缀 %-9d (IPv4 %d / IPv6 %d, 对等体 %d) 异常 %s"
        % (path.name[:28], seen, n4, n6, peers, stats))


# --------------------------------------------------------------------------
# 目录发现：取当月（必要时回溯上月）最新的 RIB 文件名
# --------------------------------------------------------------------------
def discover_latest(ft: Fetcher, base_url: str, pattern: str, months_back: int = 1) -> str | None:
    now = time.gmtime()
    y, mo = now.tm_year, now.tm_mon
    for _ in range(months_back + 1):
        listing = "%s%d.%02d/" % (base_url, y, mo)
        p = ft.get(listing, name="listing_%s_%d_%02d.html" % (
            re.sub(r"[^A-Za-z0-9]+", "_", base_url)[-40:], y, mo), soft_fail=True)
        if p is not None:
            text = p.read_text(encoding="utf-8", errors="replace")
            names = re.findall(pattern, text)
            if names:
                return listing + max(names)
        mo -= 1
        if mo == 0:
            mo, y = 12, y - 1
    return None


# --------------------------------------------------------------------------
# ip.cn（CERNET 维护的中国地址分配表，唯一直接给中文运营商名的公开源）
# --------------------------------------------------------------------------
IPCN_ISP_ALIAS = {
    "china-cernet": ["教育网", "cernet", "教科网", "科研网"],
    "china-cstnet": ["科技网", "cstnet"],
    "china-broadcast": ["广电", "广播电视", "有线", "中国广电", "cbn"],
    "china-mobile": ["移动", "cmcc", "铁通", "cmnet", "中国移动"],
    "china-telecom": ["电信", "chinanet", "中国电信", "天翼"],
    "china-unicom": ["联通", "unicom", "网通", "中国联通", "cnc"],
}


def ipcn_labels(ft: Fetcher, path: Path, clf, url: str, log=print):
    """ip.cn 每行是 tab 分隔的 `CIDR  编号  日期  数量  运营商  省份`（字段顺序会变，按内容识别）。"""
    n = lab = 0
    for line in ft.open_text(path):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        cells = [c.strip() for c in re.split(r"[\t,;| ]+", line) if c.strip()]
        net = None
        rest: list[str] = []
        for c in cells:
            if net is None:
                got = lib_net.parse_cidrs(c)
                if got:
                    net = got[0]
                    continue
            rest.append(c)
        if net is None:
            continue
        n += 1
        blob = " ".join(rest)
        key = None
        low = blob.lower()
        for opk, aliases in IPCN_ISP_ALIAS.items():
            if any(a.lower() in low for a in aliases):
                key = opk
                break
        if key is None:
            key = clf.match_text(blob)
        yield {"kind": "prefix", "fam": net.version, "net": net, "asn": None, "cc": "CN",
               "op": key, "rank": 3 if key else 9, "src": "ip.cn", "note": blob[:60]}
        if key:
            lab += 1
    log("    %-28s 行 %-9d 可归类 %d" % (path.name[:28], n, lab))


# --------------------------------------------------------------------------
# 参考库交叉校验（gaoyifan/china-operator-ip 等，仅作旁证）
# --------------------------------------------------------------------------
def reference_labels(ft: Fetcher, path: Path, op_key: str | None, url: str, log=print,
                     rank: int = 3):
    """一行一个 CIDR 的参考列表。op_key=None 表示"只证明是中国 IP，不判运营商"。"""
    n = bad = 0
    for line in ft.open_text(path):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        nets = lib_net.parse_cidrs(line.split(",")[0])
        if not nets:
            bad += 1
            continue
        for net in nets:
            n += 1
            yield {"kind": "prefix", "fam": net.version, "net": net, "asn": None, "cc": "CN",
                   "op": op_key, "rank": rank, "src": url.split("/")[2] + ":" + path.name,
                   "note": "reference"}
    log("    %-28s 参考条目 %-9d 无法解析 %d" % (path.name[:28], n, bad))
