#!/usr/bin/env python
r"""一份画布的 Y 对齐自检：岩体在天空带的占比、草 / 植被出现的最低与最高切片。

用来抓「按错误高度图减地形」这类静默错位（2026-09-18 实发：3/8 份变体岩体 24% 在天空带、草长到
地下，成因是编辑器仍在后台重导 FBX 时就 bake 了，读到旧几何配新高度图）。判据：天空带（slice 16
及以上）岩体占比 > 10%，或草的最低切片 < 10，即判 misaligned。

用法：
  python tools/targetsv_gen/align_check.py <数据集目录>            # 打印 json，misaligned 时退出码 2
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tsv_codec as C  # noqa: E402

SKY_FROM = 16
SKY_ROCK_MAX = 0.10
GRASS_MIN_SLICE = 10


def check(dataset: str) -> dict:
    p = Path(dataset)
    jp = p if p.suffix == ".json" else p / C.META_NAME
    meta = C.load_meta(jp)
    frame, words, col = C.read_buffers(meta, jp)
    ids, _ = C.classify(words, col)
    g = ids.reshape(frame.shape)
    rock = (g == 1).sum(axis=(1, 2))
    grass = ((g == 2) | (g == 3)).sum(axis=(1, 2))
    veg = (g == 4).sum(axis=(1, 2))
    sky_rock = float(rock[SKY_FROM:].sum() / max(rock.sum(), 1))
    grass_slices = [int(y) for y in np.flatnonzero(grass > 0)]
    veg_slices = [int(y) for y in np.flatnonzero(veg > 0)]
    misaligned = sky_rock > SKY_ROCK_MAX or (bool(grass_slices) and min(grass_slices) < GRASS_MIN_SLICE)
    return {"dataset": str(jp.parent), "occupied": int((g > 0).sum()), "sky_rock_fraction": round(sky_rock, 4),
            "grass_slices": grass_slices, "veg_slices": veg_slices, "rock_per_slice": rock.tolist(),
            "misaligned": misaligned}


def main(argv=None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        raise SystemExit(__doc__)
    r = check(args[0])
    print(json.dumps(r))
    return 2 if r["misaligned"] else 0


if __name__ == "__main__":
    sys.exit(main())
