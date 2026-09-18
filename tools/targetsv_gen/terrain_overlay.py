#!/usr/bin/env python
r"""俯视对照图：地形晕渲（与场景同一太阳方向）叠上画布的岩体与植被，用来肉眼判断画布与地形是否对得上。

编辑器截图受固定机位与低角度阳光影响，难以判断整张图的对应关系；这张图直接在网格坐标里叠加，
行 = 缓冲 z（与高度图行号同口径），列 = x。岩体（实心体，collision > 0 的 rock 类）画成红色，
草（低密 / 中密）画成绿色，有碰撞植被画成黄色；底图是高度图的 Lambert 晕渲。标题栏写出岩列与坡度的相关系数。

用法：
  python tools/targetsv_gen/terrain_overlay.py <数据集目录> [--height <png>] --out <png>
  不给 --height 时按 json 的 source_height 取地形；生成画布没有地形时必须显式给。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tsv_codec as C  # noqa: E402

HEIGHT_SCALE = 120.0
METERS_PER_PIXEL = 1024.0 / 255.0
SUN_TO = np.array([-0.433013, 0.5, 0.75])   # placement-score-3d 的 SunLight 朝向（指向太阳）


def hillshade(h: np.ndarray) -> np.ndarray:
    world = ndimage.gaussian_filter(h, 0.7) * HEIGHT_SCALE
    gz, gx = np.gradient(world, METERS_PER_PIXEL)
    n = np.stack([-gx, np.ones_like(gx), -gz], axis=-1)
    n /= np.linalg.norm(n, axis=-1, keepdims=True)
    s = SUN_TO / np.linalg.norm(SUN_TO)
    return np.clip(0.35 + 0.65 * (n @ s), 0.0, 1.0)


def slope_rock_corr(h: np.ndarray, grid: np.ndarray) -> float:
    gz, gx = np.gradient(ndimage.gaussian_filter(h, 1.0))
    s = np.hypot(gx, gz)
    rock = (grid == 1).any(axis=0).astype(np.float64)
    return float(np.corrcoef(s.ravel(), rock.ravel())[0, 1])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dataset")
    ap.add_argument("--height", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--title", default="")
    ap.add_argument("--scale", type=int, default=3)
    args = ap.parse_args(argv)

    jp = Path(args.dataset) / C.META_NAME
    meta = C.load_meta(jp)
    frame, words, col = C.read_buffers(meta, jp)
    ids, _ = C.classify(words, col)
    grid = ids.reshape(frame.shape)
    height_path = args.height or str(meta.get("source_height", ""))
    if not height_path:
        raise SystemExit("画布没有记录 source_height，需要 --height")
    hp = C.resolve_dataset_path(height_path, jp.resolve().parent) if height_path.startswith("res://") else Path(height_path)
    h = np.asarray(Image.open(hp).convert("L"), dtype=np.float64) / 255.0

    base = hillshade(h)
    rgb = np.stack([base, base, base], axis=-1)
    rock = (grid == 1).any(axis=0)
    grass = ((grid == 2) | (grid == 3)).any(axis=0)
    veg = (grid == 4).any(axis=0)
    for mask, color, alpha in ((grass, (0.1, 0.8, 0.1), 0.45), (rock, (0.9, 0.15, 0.1), 0.55), (veg, (0.95, 0.85, 0.1), 0.8)):
        rgb[mask] = rgb[mask] * (1 - alpha) + np.array(color) * alpha
    img = Image.fromarray((rgb * 255).astype(np.uint8)).resize((h.shape[1] * args.scale, h.shape[0] * args.scale), Image.NEAREST)
    corr = slope_rock_corr(h, grid)
    canvas = Image.new("RGB", (img.width, img.height + 28), (20, 22, 26))
    canvas.paste(img, (0, 28))
    ImageDraw.Draw(canvas).text((8, 7), "%s  terrain=%s  corr(slope, rock)=%.2f" % (args.title, Path(str(hp)).name, corr), fill=(230, 230, 230))
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    canvas.save(args.out)
    print("%s corr=%.3f -> %s" % (args.title, corr, args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
