"""Pull recordings made by GitHub Actions (.github/workflows/collect.yml) from the private
data repository and merge them back into the layout the backtests read.

    python -m fa.cloud_data owner/futures-arbitrage-data      # clone or pull, then merge
    python -m fa.cloud_data --no-pull                         # merge an existing clone only

The data repository holds one gzip part per run (`<name>.r<run>.csv.gz`, see
scripts/gha_push_data.sh). Runs overlap by design so that a late-starting run does not
leave a gap. Parts are ordered by their first timestamp, and each later part only
contributes rows newer than everything already taken, so the overlap is not counted twice.
An existing local file (e.g. recorded on your own machine) is merged as one more part.

Output: data/live/<date>/{mis,polls}_<session>.csv, data/md/shioaji/<date>/<session>.csv,
data/raw/taifex_ticks/*.zip. Then run `fa-collector mis-to-md` for the MIS books.
Cloning needs access to the private repository (`gh auth login` or a git credential).
"""

from __future__ import annotations

import argparse
import gzip
import io
import re
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PART = re.compile(r"^(?P<base>.+)\.r(?P<run>[\w-]+)\.csv\.gz(?:\.part\d+)?$")


def pull(repo: str, dest: Path) -> None:
    if (dest / ".git").exists():
        subprocess.run(["git", "-C", str(dest), "pull", "-q", "--ff-only"], check=True)
    else:
        url = repo if "://" in repo or repo.startswith("/") else f"https://github.com/{repo}.git"
        subprocess.run(["git", "clone", "-q", url, str(dest)], check=True)


def read_part(paths: list[Path]) -> list[str]:
    raw = b"".join(p.read_bytes() for p in sorted(paths))  # split parts are byte chunks
    with gzip.open(io.BytesIO(raw), "rt") as f:
        return f.read().splitlines()


def first_ts(line: str) -> int:
    return int(line.split(",", 1)[0])


def merge_group(parts: list[list[str]]) -> tuple[str, list[str]]:
    parts = [p for p in parts if len(p) > 1]
    parts.sort(key=lambda p: first_ts(p[1]))
    header, rows, last = parts[0][0], [], None
    for p in parts:
        body = p[1:]
        if last is not None:
            body = [r for r in body if first_ts(r) > last]
        if body:
            rows.extend(body)
            last = max(last or 0, max(first_ts(r) for r in body))
    return header, rows


def merge(src: Path, data: Path) -> None:
    groups: dict[Path, list[list[Path]]] = defaultdict(lambda: defaultdict(list))
    for f in sorted(src.glob("live/*/*.gz*")) + sorted(src.glob("md/shioaji/*/*.gz*")):
        m = PART.match(f.name)
        if m:
            target = data / f.parent.relative_to(src) / f"{m['base']}.csv"
            groups[target][m["run"]].append(f)
    for target, runs in sorted(groups.items()):
        parts = [read_part(ps) for ps in runs.values()]
        if target.exists():
            parts.append(target.read_text().splitlines())
        parts = [p for p in parts if len(p) > 1]
        if not parts:
            continue
        header, rows = merge_group(parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_text("\n".join([header, *rows]) + "\n")
        tmp.replace(target)
        print(f"{target.relative_to(data)}: {len(rows):,} rows from {len(parts)} part(s)")
    ticks = data / "raw" / "taifex_ticks"
    new = 0
    for z in sorted(src.glob("raw/taifex_ticks/*.zip")):
        if not (ticks / z.name).exists():
            ticks.mkdir(parents=True, exist_ok=True)
            shutil.copy2(z, ticks / z.name)
            new += 1
    print(f"tick archives: {new} new")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo", nargs="?", help="owner/name of the private data repository (or a git URL)")
    ap.add_argument("--clone", type=Path, default=ROOT / "data" / "cloud", help="local clone directory")
    ap.add_argument("--data", type=Path, default=ROOT / "data")
    ap.add_argument("--no-pull", action="store_true")
    a = ap.parse_args()
    if not a.no_pull:
        if not a.repo and not (a.clone / ".git").exists():
            ap.error("give the data repository (owner/name) for the first clone")
        pull(a.repo or "", a.clone)
    merge(a.clone, a.data)


if __name__ == "__main__":
    main()
