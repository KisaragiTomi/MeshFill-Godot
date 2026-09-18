#!/usr/bin/env python
r"""多份画布之间的两两逐格一致率与占用 IoU（验「是不是新样本」）。

随机布局的一致率期望 = Σ p_k²（按第一份的类占比算，约 0.62）；接近 1 就是同一张画布。
用法：
  python tools/targetsv_gen/diversity_check.py assets/target_sv _runs/targetsv_gen/samples/seed*
"""
from __future__ import annotations

import argparse
import glob
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tsv_codec as C  # noqa: E402


def load(d: str) -> np.ndarray:
    p = Path(d)
    jp = p if p.suffix == ".json" else p / C.META_NAME
    meta = C.load_meta(jp)
    frame, words, col = C.read_buffers(meta, jp)
    ids, _ = C.classify(words, col)
    return ids.reshape(frame.shape)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("datasets", nargs="+")
    args = ap.parse_args(argv)
    paths = []
    for d in args.datasets:
        paths.extend(sorted(glob.glob(d)) or [d])
    paths = [p for p in paths if (Path(p) / C.META_NAME).exists() or Path(p).suffix == ".json"]
    def label(p: str) -> str:
        q = Path(p) if Path(p).suffix != ".json" else Path(p).parent
        return q.parent.name if q.name == "dataset" else q.name   # 生成目录的叶子都叫 dataset，取上一级名
    grids = {label(p): load(p) for p in paths}
    names = list(grids)
    first = grids[names[0]]
    p = np.bincount(first.ravel(), minlength=C.CLASS_DECODE.shape[0]) / first.size
    print("chance agreement (from %s): %.3f" % (names[0], float((p ** 2).sum())))
    print("%-12s occupied  " % "name" + " ".join("%8s" % n[:8] for n in names))
    for a in names:
        row = []
        for b in names:
            row.append("%8.3f" % float((grids[a] == grids[b]).mean()))
        print("%-12s %8d  " % (a[:12], int((grids[a] > 0).sum())) + " ".join(row))
    print("occupancy IoU vs %s: " % names[0] + ", ".join(
        "%s=%.3f" % (n, float(((grids[n] > 0) & (first > 0)).sum() / max(((grids[n] > 0) | (first > 0)).sum(), 1))) for n in names[1:]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
