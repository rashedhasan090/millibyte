"""Command line interface for millibyte."""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal, InvalidOperation
from typing import List, Optional

from . import __version__
from .core import MIB, Finding, check_text, iter_files

SEV_RANK = {"warn": 1, "error": 2}


def _size(text: str) -> Decimal:
    t = text.strip()
    units = {"Ki": 1024, "Mi": 1024 ** 2, "Gi": 1024 ** 3, "K": 1000, "M": 1000 ** 2}
    for suf, mult in units.items():
        if t.endswith(suf):
            return Decimal(t[: -len(suf)]) * mult
    try:
        return Decimal(t)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"bad size {text!r}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="millibyte",
        description="Find Kubernetes and Compose memory quantities that silently mean something else, "
                    "such as '512m' in Kubernetes, which is 0.512 bytes.",
    )
    p.add_argument("paths", nargs="+", help="YAML/JSON files or directories")
    p.add_argument("--format", choices=("auto", "k8s", "compose"), default="auto",
                   help="force the file format (default: detect per document)")
    p.add_argument("--json", action="store_true", help="emit JSON")
    p.add_argument("--fail-on", choices=("error", "warn", "none"), default="error",
                   help="exit 1 when a finding of this severity or higher exists (default: error)")
    p.add_argument("--tiny", type=_size, default=MIB,
                   help="flag byte quantities below this size as tiny (default 1Mi)")
    p.add_argument("--cpu-cores", type=Decimal, default=Decimal(64),
                   help="warn when a CPU quantity is at least this many cores (default 64)")
    p.add_argument("--ignore", action="append", default=[], metavar="RULE",
                   help="hide a rule (repeatable)")
    p.add_argument("--version", action="version", version=f"millibyte {__version__}")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    files = iter_files(args.paths)
    findings: List[Finding] = []
    formats = {}
    for path in files:
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError as e:
            print(f"millibyte: cannot read {path}: {e.strerror}", file=sys.stderr)
            return 2
        except UnicodeDecodeError:
            print(f"millibyte: {path} is not UTF-8 text", file=sys.stderr)
            return 2
        fs, kind = check_text(text, path, args.format, args.tiny, args.cpu_cores)
        formats[path] = kind
        findings.extend(fs)
    ignore = set(args.ignore)
    findings = [f for f in findings if f.rule not in ignore]
    if args.json:
        counts = {s: sum(1 for f in findings if f.severity == s) for s in ("error", "warn")}
        json.dump({"files": formats, "findings": [f.to_dict() for f in findings], "counts": counts},
                  sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        for f in findings:
            print(f"{f.path}:{f.line}: {f.severity} {f.rule} {f.message}")
        ne = sum(1 for f in findings if f.severity == "error")
        nw = sum(1 for f in findings if f.severity == "warn")
        n = len(files)
        print(f"{n} file{'s' if n != 1 else ''}: {ne} error, {nw} warn")
    if args.fail_on == "none":
        return 0
    threshold = SEV_RANK[args.fail_on]
    if any(SEV_RANK[f.severity] >= threshold for f in findings):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
