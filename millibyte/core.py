"""Find resource quantities that mean something other than what the author wrote."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, asdict
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .yamlite import Node, load_documents

MIB = Decimal(1024) ** 2
KIB = Decimal(1024)

K8S_SUFFIX = {
    "n": Decimal("1e-9"), "u": Decimal("1e-6"), "m": Decimal("1e-3"),
    "k": Decimal(1000), "M": Decimal(10) ** 6, "G": Decimal(10) ** 9,
    "T": Decimal(10) ** 12, "P": Decimal(10) ** 15, "E": Decimal(10) ** 18,
    "Ki": KIB, "Mi": MIB, "Gi": KIB ** 3, "Ti": KIB ** 4, "Pi": KIB ** 5, "Ei": KIB ** 6,
}

_K8S_RE = re.compile(
    r"^([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))(?:([eE][+-]?[0-9]+)|([numkMGTPE]|[KMGTPE]i))?$"
)

BYTE_KEYS = {"memory", "ephemeral-storage", "storage"}
COMPOSE_MEM_KEYS = ("mem_limit", "memswap_limit", "mem_reservation", "shm_size")

_COMPOSE_RE = re.compile(r"^([+-]?[0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]*)$")
COMPOSE_UNITS = {
    "": Decimal(1), "b": Decimal(1),
    "k": KIB, "kb": KIB,
    "m": MIB, "mb": MIB,
    "g": KIB ** 3, "gb": KIB ** 3,
}


@dataclass
class Finding:
    path: str
    line: int
    severity: str  # error | warn
    rule: str
    message: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def parse_k8s_quantity(s: str) -> Optional[Decimal]:
    s = s.strip()
    m = _K8S_RE.match(s)
    if not m:
        return None
    try:
        num = Decimal(m.group(1))
        if m.group(2):
            num *= Decimal(10) ** int(m.group(2)[1:])
    except (InvalidOperation, ValueError):
        return None
    suf = m.group(3)
    if suf:
        num *= K8S_SUFFIX[suf]
    return num


def k8s_suffix(s: str) -> str:
    m = _K8S_RE.match(s.strip())
    return (m.group(3) or "") if m else ""


def parse_compose_bytes(s: str) -> Tuple[Optional[Decimal], str]:
    """Return (bytes, unit). bytes is None when the value or unit is not valid for Compose."""
    m = _COMPOSE_RE.match(s.strip())
    if not m:
        return None, ""
    unit = m.group(2).lower()
    if unit not in COMPOSE_UNITS:
        return None, m.group(2)
    return Decimal(m.group(1)) * COMPOSE_UNITS[unit], m.group(2)


def _trim(d: Decimal, places: int = 2) -> str:
    q = d.quantize(Decimal(1).scaleb(-places))
    s = format(q, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def human_bytes(n: Decimal) -> str:
    a = abs(n)
    sign = "-" if n < 0 else ""
    if a == 0:
        return "0 bytes"
    for name, size in (("EiB", KIB ** 6), ("PiB", KIB ** 5), ("TiB", KIB ** 4),
                       ("GiB", KIB ** 3), ("MiB", MIB), ("KiB", KIB)):
        if a >= size:
            return sign + _trim(a / size) + " " + name
    if a >= 1:
        return sign + (_trim(a, 3) + " bytes")
    return sign + _trim(a, 6) + " bytes"


def human_cores(n: Decimal) -> str:
    if abs(n) < 1:
        return _trim(n * 1000, 3) + " millicores"
    return _trim(n, 3) + " cores"


def _is_template(s: str) -> bool:
    return "{{" in s or "${" in s


def _scalar(n: Optional[Node]) -> Optional[str]:
    if n is None or n.value is None or isinstance(n.value, (dict, list)):
        return None
    return str(n.value)


def _leading_number(raw: str) -> str:
    m = re.match(r"^[+-]?[0-9.]+", raw.strip())
    return m.group(0) if m else raw.strip()


class Checker:
    def __init__(self, path: str, tiny: Decimal = MIB, cpu_cores: Decimal = Decimal(64)):
        self.path = path
        self.tiny = tiny
        self.cpu_cores = cpu_cores
        self.findings: List[Finding] = []

    def add(self, line, severity, rule, message):
        self.findings.append(Finding(self.path, line, severity, rule, message))

    # ---------------- Kubernetes ----------------
    def k8s_value(self, where: str, key: str, node: Node) -> Optional[Decimal]:
        raw = _scalar(node)
        if raw is None or _is_template(raw):
            return None
        val = parse_k8s_quantity(raw)
        if val is None:
            self.add(node.line, "error", "invalid-quantity",
                     f"{where}{"." if where else ""}{key} is {raw!r}, which is not a valid Kubernetes quantity")
            return None
        if val < 0:
            self.add(node.line, "error", "negative", f"{where}{"." if where else ""}{key} is {raw!r}, a negative quantity")
            return val
        is_bytes = key in BYTE_KEYS or key.startswith("hugepages-")
        suf = k8s_suffix(raw)
        numtxt = _leading_number(raw)
        if is_bytes:
            if suf == "m":
                try:
                    base = Decimal(numtxt)
                except InvalidOperation:
                    base = Decimal(0)
                self.add(node.line, "error", "millibyte",
                         f"{where}{"." if where else ""}{key} is {raw!r} = {human_bytes(val)}; lowercase m means milli (1/1000) "
                         f"in Kubernetes, not mega. Did you mean {numtxt}Mi ({human_bytes(base * MIB)}) "
                         f"or {numtxt}M ({human_bytes(base * 10 ** 6)})?")
            elif suf in ("n", "u"):
                self.add(node.line, "error", "tiny-suffix",
                         f"{where}{"." if where else ""}{key} is {raw!r} = {human_bytes(val)}; suffix {suf!r} means "
                         f"{'nano' if suf == 'n' else 'micro'}. Did you mean {numtxt}Mi?")
            elif 0 < val < self.tiny:
                hint = f" Did you mean {numtxt}Mi?" if suf == "" else ""
                bare = " A bare number is bytes." if suf == "" else ""
                self.add(node.line, "warn", "tiny-bytes",
                         f"{where}{"." if where else ""}{key} is {raw!r} = {human_bytes(val)}, under {human_bytes(self.tiny)}.{bare}{hint}")
        elif key == "cpu" and val >= self.cpu_cores:
            hint = f" Did you mean {numtxt}m ({numtxt} millicores)?" if suf == "" else ""
            self.add(node.line, "warn", "huge-cpu",
                     f"{where}{"." if where else ""}{key} is {raw!r} = {human_cores(val)}.{hint}")
        return val

    def k8s_pair(self, where: str, low: Dict[str, Node], high: Dict[str, Node],
                 low_name: str, high_name: str):
        for key, rn in low.items():
            ln = high.get(key)
            if ln is None:
                continue
            rs, ls = _scalar(rn), _scalar(ln)
            if rs is None or ls is None or _is_template(rs) or _is_template(ls):
                continue
            rv, lv = parse_k8s_quantity(rs), parse_k8s_quantity(ls)
            if rv is None or lv is None:
                continue
            if rv > lv >= 0:
                self.add(rn.line, "error", "request-over-limit",
                         f"{where} {low_name}.{key} {rs!r} is larger than {high_name}.{key} {ls!r} "
                         f"(line {ln.line}); Kubernetes rejects this")

    def k8s_resources(self, where: str, res: Node):
        req = res.value.get("requests")
        lim = res.value.get("limits")
        maps = {}
        for name, sec in (("requests", req), ("limits", lim)):
            if sec is not None and isinstance(sec.value, dict):
                maps[name] = sec.value
                for key, vnode in sec.value.items():
                    self.k8s_value(f"{where}.{name}", key, vnode)
        if "requests" in maps and "limits" in maps:
            self.k8s_pair(where, maps["requests"], maps["limits"], "requests", "limits")

    def walk_k8s(self, node: Node, label: str = ""):
        v = node.value
        if isinstance(v, dict):
            kind = _scalar(v.get("kind")) or ""
            for key, child in v.items():
                if key == "resources" and isinstance(child.value, dict) and \
                        any(s in child.value for s in ("requests", "limits")):
                    self.k8s_resources(label or "resources", child)
                    continue
                if key in ("containers", "initContainers", "ephemeralContainers") and isinstance(child.value, list):
                    for c in child.value:
                        cname = _scalar(c.value.get("name")) if isinstance(c.value, dict) else None
                        self.walk_k8s_container(c, f"{key[:-1]} {cname!r}" if cname else key)
                    continue
                if kind == "LimitRange" and key == "spec" and isinstance(child.value, dict):
                    self.limit_range(child)
                    continue
                if kind == "ResourceQuota" and key == "spec" and isinstance(child.value, dict):
                    self.resource_quota(child)
                    continue
                self.walk_k8s(child, label)
        elif isinstance(v, list):
            for item in v:
                self.walk_k8s(item, label)

    def walk_k8s_container(self, c: Node, label: str):
        if not isinstance(c.value, dict):
            return
        res = c.value.get("resources")
        if res is not None and isinstance(res.value, dict):
            self.k8s_resources(label, res)

    def limit_range(self, spec: Node):
        lims = spec.value.get("limits")
        if lims is None or not isinstance(lims.value, list):
            return
        for entry in lims.value:
            if not isinstance(entry.value, dict):
                continue
            t = _scalar(entry.value.get("type")) or "?"
            maps = {}
            for k in ("default", "defaultRequest", "min", "max"):
                sub = entry.value.get(k)
                if sub is not None and isinstance(sub.value, dict):
                    maps[k] = sub.value
                    for rk, rn in sub.value.items():
                        self.k8s_value(f"LimitRange[{t}].{k}", rk, rn)
            if "defaultRequest" in maps and "default" in maps:
                self.k8s_pair(f"LimitRange[{t}]", maps["defaultRequest"], maps["default"], "defaultRequest", "default")
            if "min" in maps and "max" in maps:
                self.k8s_pair(f"LimitRange[{t}]", maps["min"], maps["max"], "min", "max")

    def resource_quota(self, spec: Node):
        hard = spec.value.get("hard")
        if hard is None or not isinstance(hard.value, dict):
            return
        for rk, rn in hard.value.items():
            base = rk.split(".")[-1]
            if base in BYTE_KEYS or base == "cpu" or base.startswith("hugepages-"):
                self.k8s_value("ResourceQuota.hard", base, rn)

    # ---------------- Compose ----------------
    def compose_value(self, where: str, node: Node) -> Optional[Decimal]:
        raw = _scalar(node)
        if raw is None or _is_template(raw):
            return None
        val, unit = parse_compose_bytes(raw)
        if val is None:
            u = unit.lower()
            if unit and "i" in u and re.fullmatch(r"[kmgtp]ib?", u):
                numtxt = _leading_number(raw)
                self.add(node.line, "error", "compose-k8s-unit",
                         f"{where} is {raw!r}; Compose does not accept the Kubernetes binary unit {unit!r}. "
                         f"Use {numtxt}{u[0]} instead")
            else:
                self.add(node.line, "error", "invalid-quantity",
                         f"{where} is {raw!r}, which is not a valid Compose byte value")
            return None
        if val < 0:
            self.add(node.line, "error", "negative", f"{where} is {raw!r}, a negative size")
        elif unit == "" and 0 < val < self.tiny and not where.endswith("shm_size"):
            numtxt = _leading_number(raw)
            self.add(node.line, "warn", "tiny-bytes",
                     f"{where} is {raw!r} = {human_bytes(val)}; in Compose a bare number is bytes. "
                     f"Did you mean {numtxt}m?")
        return val

    def _compose_order(self, label: str, small_name: str, small, big_name: str, big):
        if small is None or big is None:
            return
        (rv, rn), (lv, ln) = small, big
        if rv > lv > 0:
            self.add(rn.line, "error", "request-over-limit",
                     f"{label} {small_name} {_scalar(rn)!r} is larger than {big_name} {_scalar(ln)!r} (line {ln.line})")

    def walk_compose(self, doc: Node):
        if not isinstance(doc.value, dict):
            return
        services = doc.value.get("services")
        if services is None or not isinstance(services.value, dict):
            return
        for sname, svc in services.value.items():
            if not isinstance(svc.value, dict):
                continue
            label = f"service {sname!r}"
            vals = {}
            for key in COMPOSE_MEM_KEYS:
                if key in svc.value:
                    v = self.compose_value(f"{label} {key}", svc.value[key])
                    if v is not None:
                        vals[key] = (v, svc.value[key])
            self._compose_order(label, "mem_reservation", vals.get("mem_reservation"), "mem_limit", vals.get("mem_limit"))
            deploy = svc.value.get("deploy")
            if deploy is not None and isinstance(deploy.value, dict):
                res = deploy.value.get("resources")
                if res is not None and isinstance(res.value, dict):
                    got = {}
                    for section in ("limits", "reservations"):
                        sec = res.value.get(section)
                        if sec is not None and isinstance(sec.value, dict) and "memory" in sec.value:
                            v = self.compose_value(f"{label} deploy.resources.{section}.memory", sec.value["memory"])
                            if v is not None:
                                got[section] = (v, sec.value["memory"])
                    self._compose_order(label, "deploy reservation", got.get("reservations"),
                                        "deploy limit", got.get("limits"))


def detect_format(docs: List[Node], path: str) -> str:
    for d in docs:
        if isinstance(d.value, dict):
            if "services" in d.value and "kind" not in d.value:
                return "compose"
            if "kind" in d.value or "apiVersion" in d.value:
                return "k8s"
    base = os.path.basename(path).lower()
    if "compose" in base:
        return "compose"
    return "k8s"


def _json_to_node(obj: Any) -> Node:
    if isinstance(obj, dict):
        return Node({k: _json_to_node(v) for k, v in obj.items()}, 1)
    if isinstance(obj, list):
        return Node([_json_to_node(v) for v in obj], 1)
    if isinstance(obj, bool) or obj is None:
        return Node(None if obj is None else str(obj).lower(), 1)
    return Node(str(obj), 1)


def _assign_json_lines(text: str, docs: List[Node]):
    lines = text.splitlines()
    used = set()

    def find(key: str) -> int:
        pat = re.compile(r'"' + re.escape(key) + r'"\s*:')
        for i, l in enumerate(lines, 1):
            if i in used:
                continue
            if pat.search(l):
                used.add(i)
                return i
        for i, l in enumerate(lines, 1):
            if pat.search(l):
                return i
        return 1

    def walk(n: Node):
        if isinstance(n.value, dict):
            for k, c in n.value.items():
                if not isinstance(c.value, (dict, list)):
                    c.line = find(k)
                else:
                    walk(c)
        elif isinstance(n.value, list):
            for c in n.value:
                walk(c)

    for d in docs:
        walk(d)


def check_text(text: str, path: str = "<input>", fmt: str = "auto", tiny: Decimal = MIB,
               cpu_cores: Decimal = Decimal(64)) -> Tuple[List[Finding], str]:
    checker = Checker(path, tiny, cpu_cores)
    stripped = text.lstrip()
    if path.endswith(".json") or stripped.startswith(("{", "[")):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            return [Finding(path, e.lineno, "error", "parse-error", f"invalid JSON: {e.msg}")], fmt
        docs = [_json_to_node(d) for d in (data if isinstance(data, list) else [data])]
        _assign_json_lines(text, docs)
    else:
        docs = load_documents(text)
    whole = fmt if fmt != "auto" else detect_format(docs, path)
    kinds = []
    for d in docs:
        if not isinstance(d.value, dict):
            continue
        kind = whole if fmt != "auto" else detect_format([d], path)
        if kind == "k8s" and whole == "compose" and fmt == "auto":
            kind = "compose"
        kinds.append(kind)
        if kind == "compose":
            checker.walk_compose(d)
        else:
            checker.walk_k8s(d)
    checker.findings.sort(key=lambda f: (f.line, f.rule, f.message))
    summary = "+".join(sorted(set(kinds))) if kinds else whole
    return checker.findings, summary


YAML_EXT = (".yaml", ".yml", ".json")


def iter_files(paths: Iterable[str]) -> List[str]:
    out: List[str] = []
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if d not in (".git", "node_modules", ".venv"))
                for f in sorted(files):
                    if f.endswith(YAML_EXT):
                        out.append(os.path.join(root, f))
        else:
            out.append(p)
    return out
