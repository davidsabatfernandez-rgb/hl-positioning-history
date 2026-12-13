"""Lectura de las instantáneas guardadas (rama ``data``). Uso: ``python -m collector.read RUTA/data/snapshots``."""
from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path


def iter_snapshots(root: Path):
    for p in sorted(Path(root).rglob("*.json.gz")):
        try:
            with gzip.open(p, "rt") as fh:
                yield json.load(fh)
        except (OSError, EOFError, json.JSONDecodeError):
            print(f"aviso: fichero ilegible {p}", file=sys.stderr)


def summary(root: Path) -> dict:
    ts, last = [], None
    for s in iter_snapshots(root):
        ts.append(s["t"])
        last = s
    if not ts:
        return {"snapshots": 0}
    gaps = [(a, b) for a, b in zip(ts, ts[1:]) if b - a > 45 * 60_000]
    return {"snapshots": len(ts), "first_ms": ts[0], "last_ms": ts[-1], "gaps_over_45min": len(gaps),
            "last_coverage": last["coverage"]}


if __name__ == "__main__":
    print(json.dumps(summary(Path(sys.argv[1] if len(sys.argv) > 1 else "data/snapshots")), indent=2, ensure_ascii=False))
