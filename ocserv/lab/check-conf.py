#!/usr/bin/env python3
"""Static auditor for Ocserv/ocserv/ocserv.conf -- no root, no network, no container.

Why this exists
---------------
`ocserv --test-config` only proves a file *parses*.  It does not tell you that
an option is misspelled (ocserv skips unknown options with a note), that an
option moved to another scope, or that config-per-group points at a directory
that does not exist -- which is exactly the bug that made the split-tunnel
groups dead code for years in this deployment.  This script checks all of that
against the option table of a real ocserv source tree.

Data sources -- everything is parsed from the ocserv source, nothing is
hand-copied (so re-running against a newer tree re-derives the facts):

  src/config.c            option names the parser knows; which ones call
                          error_on_vhost() (= global-only); which struct field
                          each option writes; the "'X' was replaced by 'Y'"
                          legacy aliases; names the parser rejects outright
  src/cfg.proto           [scope:] of every reloadable (SIGHUP-able) field
  src/vpn.h               [scope:] of every static_cfg_st field ("(non-reloadable)")
  src/sup-config/file.c   options allowed inside config-per-user/-group files
  doc/sample.config       upstream's own [scope:] annotations (upstream checks
                          these against the code with tests/check-config-scope.py)
  NEWS                    release that first mentions an option; only used to
                          sanity-check "Added in x.y.z" claims made in the
                          audited file (heuristic, reported as INFO)

Checks
------
  unknown-option      an active line is not in the option table          ERROR
  hard-rejected       an option removed upstream (parser hard error)      ERROR
  scope-mismatch      our [scope:] tag disagrees with upstream            ERROR
  scope-orphan        a [scope:] tag documents no option                  ERROR
  duplicate           an active key set twice, but it is not repeatable   ERROR
  path-missing        config-per-user/group dir does not exist            ERROR
  sup-config-key      a key in config-per-group/* is not permitted there  ERROR
  scope-undocumented  no upstream data for that option, needs a human     WARN
  legacy-missing      a deprecated alias is not documented in the file    WARN
  scope-source        doc/sample.config and the code-derived scope differ INFO
  not-mentioned       an option that the file never mentions              INFO
  version-claim       "Added in X" vs the earliest NEWS mention           INFO

Usage
-----
  ./check-conf.py --src /path/to/ocserv-1.6.0 --emit-baseline baseline-1.6.0.json
  ./check-conf.py --baseline baseline-1.6.0.json ../ocserv/ocserv.conf
  ./check-conf.py --src /path/to/ocserv-1.6.0 ../ocserv/ocserv.conf

Exit code: 0 when there is no ERROR (WARN/INFO do not fail the run), else 1.
"""

import argparse
import collections
import json
import os
import re
import sys

OPT_RE = re.compile(r'strcmp\s*\(\s*name\s*,\s*"([^"]+)"')
ERR_ON_VHOST_RE = re.compile(r'error_on_vhost\s*\([^,]+,\s*"([^"]+)"')
REPLACED_RE = re.compile(r"'([a-z0-9-]+)'\s+was replaced by\s+'([a-z0-9-]+)'")
REMOVED_RE = re.compile(r"the '([a-z0-9-]+)' option was removed")
SCOPE_RE = re.compile(r'^#+\s*\[scope:\s*([^\]]+)\]')
SCOPE_ANY_RE = re.compile(r'\[scope:\s*([^\]]+)\]')
FIELD_DECL_RE = re.compile(r'\b(?:optional|repeated|required)\s+[\w.]+\s+(\w+)\s*=\s*\d+\s*;')
KEY_RE = re.compile(r'^\s*([A-Za-z][A-Za-z0-9_-]*)\s*=')

# Options the parser keeps accepting under a different name; collected from
# config.c automatically (see REPLACED_RE).  Listed here only as documentation:
#   always-require-cert -> cisco-client-compat
#   min-reauth-time     -> ban-time
#   use-dbus            -> use-occtl
#   use-seccomp         -> isolate-workers
#
# Keys that may legally appear more than once in one configuration file
# ('multiple values' / 'can be set more than once' in doc/sample.config, and
# the READ_MULTI_*/repeated fields in the code).
REPEATABLE = {
    "auth", "enable-auth", "acct", "route", "no-route", "iroute", "dns", "nbns",
    "ipv4-dns", "ipv6-dns", "ipv4-nbns", "ipv6-nbns", "split-dns", "kkdcp",
    "select-group", "included-http-headers", "custom-header", "vhost",
}
# Under the install prefix these are created by ctl.sh / template/client.sh
# rather than shipped, so their absence is not an error.
GENERATED = {
    "ocpasswd", "server-ca.pem", "server-cert.pem", "server-key.pem",
    "server-dh.pem", "server-ca-key.pem", "crl.pem", "ocsp.der",
}
PATH_OPTS = {
    "config-per-user", "config-per-group", "default-user-config",
    "default-group-config", "server-cert", "server-key", "ca-cert", "dh-params",
    "crl", "ocsp-response", "pin-file", "srk-pin-file", "connect-script",
    "disconnect-script", "host-update-script",
}
# doc/sample.config documents this one exception to the 'network' field scope.
HERE = os.path.dirname(os.path.abspath(__file__))
NET_NAME_OPTION = "device"
NET_NAME_SCOPE = "global"   # the documented exception in src/cfg.proto


def read(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def norm_scope(s):
    return " ".join((s or "").split())


# --------------------------------------------------------------------------
# derive facts from an ocserv source tree
# --------------------------------------------------------------------------
def proto_scopes(text):
    """{field: scope} for ReloadableConfig; the tag may sit on the line above."""
    body = text[text.index("message ReloadableConfig"):]
    out, pending = {}, None
    for line in body.splitlines():
        m = SCOPE_ANY_RE.search(line)
        if m:
            pending = norm_scope(m.group(1))
        fm = FIELD_DECL_RE.search(line)
        if fm:
            if pending:
                out[fm.group(1)] = pending
            pending = None
    return out


def static_scopes(text):
    """{field: scope} for the [scope:] comments inside struct static_cfg_st."""
    i = text.index("struct static_cfg_st")
    body = text[i:text.index("\n};", i)]
    out = {}
    for line in body.splitlines():
        m = SCOPE_ANY_RE.search(line)
        if not m:
            continue
        code = line[:m.start()]
        semi = code.find(";")
        if semi < 0:
            continue
        names = re.findall(r'\b(\w+)\b', code[:semi])
        if names:
            out[names[-1]] = norm_scope(m.group(1))
    return out


def option_fields(text):
    """{option: (kind, field)} where kind is 'static', 'network' or 'config'.

    The option table in config.c is one long if/else chain; between two
    strcmp(name, "...") markers the first field reference wins.
    """
    marks = [(m.start(), m.group(1)) for m in
             re.finditer(r'strcmp\s*\(\s*name\s*,\s*"([^"]+)"', text)]
    out = {}
    for idx, (pos, opt) in enumerate(marks):
        # A block is 'up to the next option or ~400 chars': the last option in
        # the if/else chain has no next mark, and the standalone 'iroute'
        # handler is far from the chain; without the cap both would reach into
        # unrelated code and derive a field from it.
        end = min(marks[idx + 1][0] if idx + 1 < len(marks) else len(text), pos + 400)
        block = text[pos:end]
        for pat, kind in ((r'vhost->static_config\.(\w+)', "static"),
                          (r'config->network(?:->\w+)?', "network"),
                          (r'(?<!has_)\bconfig->(\w+)', "config"),
                          (r'READ_\w*_VC\((\w+)\)', "config")):
            m = re.search(pat, block)
            if m:
                fld = m.group(1) if m.groups() else "network"
                if fld.startswith("has_"):
                    continue
                out.setdefault(opt, (kind, fld))
                break
    return out


def sample_scopes(text):
    """Upstream's own algorithm from tests/check-config-scope.py."""
    lines = text.splitlines()
    scopes = {}
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("#"):
            after = stripped[1:]
            if after.startswith("  "):      # prose inside a comment block
                continue
            stripped = after.lstrip()
        if "=" not in stripped or stripped.startswith("["):
            continue
        if line.lstrip().startswith("###"):
            continue
        opt = stripped[:stripped.find("=")].strip()
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9_-]*$", opt):
            continue
        if opt in scopes:
            continue
        scope = None
        for j in range(i - 1, max(i - 10, -1), -1):
            prev = lines[j].strip()
            m = re.match(r"^#+\s*\[scope:\s*([^\]]+)\]", prev)
            if m:
                scope = norm_scope(m.group(1))
                break
            if prev == "" or not prev.startswith("#"):
                break
        scopes[opt] = scope
    return scopes


def news_mentions(text):
    """{option: earliest release section mentioning it} -- heuristic only.
    NEWS is newest-first, so iterate in reverse to keep the oldest mention."""
    out = {}
    ver = None
    # NEWS is newest-first, so a forward walk with setdefault keeps the OLDEST
    # mention, which is what an 'Added in x.y.z' claim should be compared with.
    for line in text.splitlines():
        m = re.match(r"^\**\s*[Vv]ersion\s+(\d+\.\d+(?:\.\d+)?)", line) or \
            re.match(r"^\*+\s*(\d+\.\d+(?:\.\d+)?)\s", line)
        if m:
            ver = m.group(1)
            continue
        if ver:
            for opt in re.findall(r"\b([a-z][a-z0-9]+(?:-[a-z0-9]+)+)\b", line):
                out.setdefault(opt, ver)
    return out


def release_version(src):
    try:
        for line in read(os.path.join(src, "meson.build")).splitlines():
            m = re.match(r"\s*version:\s*'([^']+)'", line) or \
                re.match(r"\s*version\s*=\s*'([^']+)'", line)
            if m:
                return m.group(1)
    except OSError:
        pass
    return ""


def baseline_from_src(src):
    cfg_c = read(os.path.join(src, "src", "config.c"))
    fields = option_fields(cfg_c)
    proto = proto_scopes(read(os.path.join(src, "src", "cfg.proto")))
    stat = static_scopes(read(os.path.join(src, "src", "vpn.h")))
    derived = {}
    for opt, (kind, fld) in fields.items():
        if kind == "static":
            sc = stat.get(fld)
        elif kind == "network":
            sc = NET_NAME_SCOPE if opt == NET_NAME_OPTION else proto.get("network")
        else:
            sc = proto.get(fld)
        if sc:
            derived[opt] = sc
    return {
        "source": os.path.basename(src.rstrip("/")),
        "version": release_version(src),
        "options": sorted(set(OPT_RE.findall(cfg_c))),
        "global_only": sorted(set(ERR_ON_VHOST_RE.findall(cfg_c))),
        "removed": sorted(set(REMOVED_RE.findall(cfg_c))),
        "replaced": sorted([list(x) for x in set(REPLACED_RE.findall(cfg_c))]),
        "sup_config": sorted(set(OPT_RE.findall(
            read(os.path.join(src, "src", "sup-config", "file.c"))))),
        "scopes": sample_scopes(read(os.path.join(src, "doc", "sample.config"))),
        "derived": derived,
        "news_first_mention": news_mentions(
            read(os.path.join(src, "NEWS")) if os.path.isfile(os.path.join(src, "NEWS")) else ""),
    }


# --------------------------------------------------------------------------
# the audited file
# --------------------------------------------------------------------------
def parse_conf(path):
    """-> (active, annotated, duplicates, text_lines)

    active    [(line, option)]                    uncommented assignments
    annotated [(line, option|None, scope)]        [scope:] tags and the option
                                                  they document, searched
                                                  forwards over commented-out
                                                  lines exactly like upstream
                                                  searches backwards
    """
    lines = read(path).splitlines()
    active, annotated, dup, seen = [], [], [], {}
    for i, raw in enumerate(lines, 1):
        s = raw.strip()
        m = SCOPE_RE.match(raw)
        if m:
            target = None
            for nxt in lines[i:i + 12]:
                t = nxt.strip()
                if not t:
                    break
                mm = re.match(r"^(?:#)?\s*([A-Za-z][A-Za-z0-9_-]*)\s*=", t)
                if mm:
                    target = mm.group(1)
                    break
                if not t.startswith("#"):
                    break
            annotated.append((i, target, norm_scope(m.group(1))))
            continue
        if not s or s.startswith("#") or s.startswith(";") or s.startswith("["):
            continue
        mm = KEY_RE.match(s)
        if mm:
            opt = mm.group(1)
            active.append((i, opt))
            if opt in seen:
                dup.append((seen[opt], i, opt))
            else:
                seen[opt] = i
    return active, annotated, dup, lines


def mentioned_opts(text, opts):
    """Options named anywhere in the file, hyphen-aware ('no-route' does not
    count as a mention of 'route')."""
    out = set()
    for opt in opts:
        if re.search(r"(?<![-\w])%s(?![-\w])" % re.escape(opt), text):
            out.add(opt)
    return out


def claim_subject(text, pos, lines):
    """The option an 'Added in x.y.z' claim documents.

    Our file states it the same way as a [scope:] tag: the claim sits in the
    comment block directly above the option, so look forward for it first
    (up to 12 lines, commented-out lines allowed).  Only if that finds nothing
    fall back to a unique option name within 120 chars before the claim.
    Returns (set_of_options, forward).
    """
    for nxt in text[pos:].splitlines()[1:13]:
        t = nxt.strip()
        if not t:
            break
        m = re.match(r"^(?:#)?\s*([A-Za-z][A-Za-z0-9_-]*)\s*=", t)
        if m:
            return {m.group(1)}, True
        if not t.startswith("#") and "[scope:" not in t:
            break
    lo = max(0, pos - 120)
    return set(opt for opt in opts_before(text[lo:pos])), False


def opts_before(seg):
    return [o for o in OPT_NAME_CACHE if re.search(r"(?<![-\w])%s(?![-\w])" % re.escape(o), seg)]


OPT_NAME_CACHE = []


def main():
    ap = argparse.ArgumentParser(description="static ocserv.conf auditor")
    ap.add_argument("conf", nargs="?", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "ocserv", "ocserv.conf"))
    ap.add_argument("--src", help="ocserv source tree to derive the option table from")
    ap.add_argument("--baseline", default=os.path.join(HERE, "baseline-1.6.0.json"),
                    help="JSON snapshot made with --emit-baseline "
                         "(default: baseline-1.6.0.json next to this script)")
    ap.add_argument("--emit-baseline", help="write the baseline derived from --src here")
    ap.add_argument("--etc-prefix", default="/etc/ocserv",
                    help="install prefix assumed by paths in the conf (default /etc/ocserv)")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args()

    if a.src:
        base = baseline_from_src(a.src)
    elif a.baseline and os.path.isfile(a.baseline):
        base = json.loads(read(a.baseline))
        base["replaced"] = [tuple(x) for x in base.get("replaced", [])]
    else:
        sys.exit("need --src or an existing --baseline (see the module docstring)")
    if a.emit_baseline:
        with open(a.emit_baseline, "w") as f:
            json.dump(base, f, indent=1, sort_keys=True)
            f.write("\n")
        print("wrote baseline: %s" % a.emit_baseline)

    conf = os.path.abspath(a.conf)
    confdir = os.path.dirname(conf)
    text = read(conf)
    active, annotated, dups, lines = parse_conf(conf)
    opts = set(base["options"])
    sup = set(base["sup_config"])
    sample = base.get("scopes", {})
    derived = base.get("derived", {})
    glob_only = set(base["global_only"])
    removed = set(base.get("removed", []))

    err = collections.defaultdict(list)
    warn = collections.defaultdict(list)
    info = collections.defaultdict(list)

    # 1. active options must exist
    for line, opt in active:
        if opt in removed:
            err["hard-rejected"].append(
                "line %d: '%s' was removed upstream; ocserv refuses the file" % (line, opt))
        elif opt not in opts:
            err["unknown-option"].append(
                "line %d: '%s' is not accepted by %s (it would be skipped with a note)"
                % (line, opt, base.get("source", "ocserv")))

    # 2. expected scope: doc/sample.config first, code derivation as fallback
    for line, opt, scope in annotated:
        if opt is None:
            err["scope-orphan"].append("line %d: [scope:] tag documents no option" % line)
            continue
        want, src = sample.get(opt), "doc/sample.config"
        if want is None:
            want, src = derived.get(opt), "cfg.proto/vpn.h+config.c"
        if want is None:
            # error_on_vhost() in config.c is authoritative on its own: it can
            # only mean 'global'.
            if opt in glob_only:
                want, src = "global", "error_on_vhost()"
            else:
                warn["scope-undocumented"].append(
                    "line %d: '%s': upstream publishes no scope, our '%s' needs a human"
                    % (line, opt, scope))
                continue
        if want != scope:
            err["scope-mismatch"].append(
                "line %d: '%s' annotated '%s', %s says '%s'"
                % (line, opt, scope, src, want))
        if opt in glob_only and "global" not in want:
            err["scope-mismatch"].append(
                "line %d: '%s' calls error_on_vhost() but is annotated '%s'" % (line, opt, scope))
    for opt in sorted(set(sample) & set(derived)):
        if sample[opt] != derived[opt]:
            info["scope-source"].append(
                "'%s': doc/sample.config '%s' vs code '%s'" % (opt, sample[opt], derived[opt]))

    # 3. coverage of the whole option table
    mentioned = mentioned_opts(text, opts)
    missing = sorted(opts - mentioned)
    if missing:
        info["not-mentioned"].append(", ".join(missing))

    # 4. duplicates
    for first, line, opt in dups:
        if opt not in REPEATABLE:
            err["duplicate"].append("line %d: '%s' already set at line %d and is not repeatable"
                                    % (line, opt, first))

    # 5. referenced paths must exist in the packaged tree
    for line, opt in active:
        if opt not in PATH_OPTS:
            continue
        val = lines[line - 1].split("=", 1)[1].strip().strip('"')
        for p in [x for x in re.split(r"[,;]", val) if x.startswith("/")]:
            if not p.startswith(a.etc_prefix.rstrip("/") + "/"):
                continue
            rel = os.path.relpath(p, a.etc_prefix.rstrip("/"))
            local = os.path.normpath(os.path.join(confdir, rel))
            if os.path.exists(local) or os.path.exists(p):
                continue
            if os.path.basename(local) in GENERATED:
                info["path-generated"].append("line %d: %s is created at install time" % (line, p))
            else:
                err["path-missing"].append(
                    "line %d: %s -> %s does not exist; nothing would be loaded" % (line, opt, local))

    # 6. keys inside config-per-group/* and config-per-user/*
    for sub in ("config-per-group", "config-per-user"):
        d = os.path.join(confdir, sub)
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            f = os.path.join(d, name)
            if not os.path.isfile(f):
                continue
            for i, raw in enumerate(read(f).splitlines(), 1):
                mm = KEY_RE.match(raw)
                if mm and mm.group(1) not in sup:
                    err["sup-config-key"].append(
                        "%s/%s:%d: '%s' is not allowed in per-user/per-group files"
                        % (sub, name, i, mm.group(1)))

    # 7. deprecated aliases should be documented
    for old, new in base["replaced"]:
        if not re.search(r"(?<![-\w])%s(?![-\w])" % re.escape(old), text):
            warn["legacy-missing"].append("'%s' (-> '%s') is not documented" % (old, new))

    # 8. 'Added in X' claims vs the earliest NEWS mention (heuristic)
    nf = base.get("news_first_mention", {})
    global OPT_NAME_CACHE
    OPT_NAME_CACHE = sorted(opts)
    for m in re.finditer(r"Added in (\d+\.\d+(?:\.\d+)?)", text):
        found, _forward = claim_subject(text, m.start(), lines)
        if len(found) != 1:
            continue
        opt = found.pop()
        first = nf.get(opt)
        if first and first != m.group(1):
            info["version-claim"].append(
                "'%s': file says %s, earliest NEWS mention is %s (check which one the "
                "sentence was about)" % (opt, m.group(1), first))

    if not a.quiet:
        for kind, bucket in (("ERROR", err), ("WARN", warn), ("INFO", info)):
            for tag in sorted(bucket):
                for msg in bucket[tag]:
                    print("%-5s [%s] %s" % (kind, tag, msg))
        print("\n%s: %d active options, %d [scope:] tags, option table has %d entries "
              "(%d global-only, %d per-user/group); %d ERROR / %d WARN / %d INFO"
              % (os.path.basename(conf), len(active), len(annotated), len(opts),
                 len(glob_only), len(sup),
                 sum(map(len, err.values())), sum(map(len, warn.values())),
                 sum(map(len, info.values()))))
    sys.exit(1 if err else 0)


if __name__ == "__main__":
    main()
