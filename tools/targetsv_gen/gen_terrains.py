#!/usr/bin/env python
r"""为 TargetSV 变体生成新地形高度图（数据扩充的「类似地形生成机制」）。

hip 里岩体主体 = 地形陡坡（法线 N.y 小于约 0.9 的区域），树草只在平地；散布种子只动树草与
100 块崖石拷贝。所以换种子几乎不改画布（实测与样本逐格一致率 0.98），真正的多样性来自换地形。
本脚本按样本高度图 scene_height_0_1.png 的统计造新高度图：

- `spectral`：频谱合成，幅度按 k^(-beta/2)（样本实测 beta ≈ 3.2），随机相位；再对样本做直方图
  匹配，值域 / 分布与样本一致。FFT 合成天然周期，训练裁剪无缝。
- `warp`：对样本高度图做随机域扭曲（低频位移场，幅度按像素给）加随机二面体变换，保留真实
  地形的形态，布局是新的。

每份写到 `assets/target_sv/samples/<name>/height_<name>.png`（8 bit L，必须在 res:// 下，编辑器
导入服务按 Texture2D 加载它）并附带 `.import` 旁车（无损、无 mipmap，与样本高度图同参数），
同时把陡坡占比、坡度分位数写进 manifest。陡坡占比偏离样本超过 [0.5×, 2×] 的地形会被重采。

用法：
  python tools/targetsv_gen/gen_terrains.py --names seed1-8 --mode mixed
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image
from scipy import ndimage

REPO_ROOT = Path(__file__).resolve().parents[2]
SAMPLE_HEIGHT = REPO_ROOT / "assets" / "target_sv" / "scene_height_0_1.png"
STAGING = REPO_ROOT / "assets" / "target_sv" / "samples"
HEIGHT_SCALE = 120.0     # hip attribwrangle1: P.y += Cd.x * 120
METERS_PER_PIXEL = 4.0   # 1024 m / 256 px
STEEP_NY = 0.9           # hip 的 dot 样条在 N.y ≈ 0.87–0.92 之间从「岩」过渡到「非岩」


def parse_names(spec: str) -> list[str]:
    out = []
    for part in spec.split(","):
        part = part.strip()
        if part.startswith("seed") and "-" in part[4:]:
            a, b = part[4:].split("-")
            out.extend("seed%d" % i for i in range(int(a), int(b) + 1))
        elif part:
            out.append(part)
    return out


def load_sample() -> np.ndarray:
    return np.asarray(Image.open(SAMPLE_HEIGHT).convert("L"), dtype=np.float64) / 255.0


def slope_stats(h: np.ndarray) -> dict:
    gz, gx = np.gradient(ndimage.gaussian_filter(h, 1.0))
    world = np.hypot(gx, gz) * HEIGHT_SCALE / METERS_PER_PIXEL
    ny = 1.0 / np.sqrt(1.0 + world ** 2)
    return {"steep_fraction": float((ny < STEEP_NY).mean()), "slope_p50": float(np.percentile(world, 50)),
            "slope_p90": float(np.percentile(world, 90)), "mean": float(h.mean()), "std": float(h.std())}


def histogram_match(src: np.ndarray, ref: np.ndarray) -> np.ndarray:
    flat = src.ravel()
    order = np.argsort(flat, kind="stable")
    out = np.empty_like(flat)
    out[order] = np.sort(ref.ravel())
    return out.reshape(src.shape)


def spectral(size: int, beta: float, rng: np.random.Generator) -> np.ndarray:
    ky = np.fft.fftfreq(size)[:, None]
    kx = np.fft.rfftfreq(size)[None, :]
    k = np.hypot(ky, kx)
    with np.errstate(divide="ignore"):
        amp = np.where(k > 0, k ** (-beta / 2.0), 0.0)
    phase = rng.uniform(0, 2 * np.pi, amp.shape)
    spec = amp * np.exp(1j * phase)
    field = np.fft.irfft2(spec, s=(size, size))
    return field


def warp(h: np.ndarray, rng: np.random.Generator, amp_px: float, scale_px: float) -> np.ndarray:
    size = h.shape[0]
    dz = ndimage.gaussian_filter(rng.standard_normal((size, size)), scale_px, mode="wrap")
    dx = ndimage.gaussian_filter(rng.standard_normal((size, size)), scale_px, mode="wrap")
    for d in (dz, dx):
        d /= max(d.std(), 1e-9)
    zz, xx = np.indices((size, size), dtype=np.float64)
    coords = np.array([zz + dz * amp_px, xx + dx * amp_px])
    out = ndimage.map_coordinates(h, coords, order=3, mode="reflect")
    k = int(rng.integers(8))
    if k >= 4:
        out = out[:, ::-1]
    return np.ascontiguousarray(np.rot90(out, k % 4))


def write_png_with_sidecar(path: Path, h: np.ndarray) -> None:
    img = (np.clip(h, 0, 1) * 255.0 + 0.5).astype(np.uint8)
    Image.fromarray(img, mode="L").save(path)
    sidecar_src = SAMPLE_HEIGHT.with_suffix(".png.import")
    params = ""
    if sidecar_src.exists():
        text = sidecar_src.read_text(encoding="utf-8")
        i = text.find("[params]")
        params = text[i:] if i >= 0 else ""
    (path.with_suffix(".png.import")).write_text('[remap]\n\nimporter="texture"\ntype="CompressedTexture2D"\n\n' + params, encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--names", required=True, help="如 seed1-8 或 seed3,seed5")
    ap.add_argument("--mode", choices=["spectral", "warp", "mixed"], default="mixed", help="mixed = 偶数号 spectral、奇数号 warp")
    ap.add_argument("--beta", type=float, default=3.2)
    ap.add_argument("--warp-amp", type=float, default=28.0, help="域扭曲位移幅度，像素")
    ap.add_argument("--warp-scale", type=float, default=48.0, help="位移场的高斯尺度，像素")
    ap.add_argument("--staging", default=str(STAGING))
    ap.add_argument("--seed-offset", type=int, default=0)
    args = ap.parse_args(argv)

    sample = load_sample()
    ref = slope_stats(sample)
    print("sample:", json.dumps(ref))
    manifest_path = Path(args.staging) / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {"samples": {}}
    for idx, name in enumerate(parse_names(args.names)):
        seed = int("".join(ch for ch in name if ch.isdigit()) or idx) + args.seed_offset
        mode = args.mode if args.mode != "mixed" else ("spectral" if seed % 2 == 0 else "warp")
        rng = np.random.default_rng(seed * 7919 + 101)
        beta = args.beta
        for attempt in range(24):
            if mode == "spectral":
                h = histogram_match(spectral(sample.shape[0], beta, rng), sample)
            else:
                h = warp(sample, rng, args.warp_amp, args.warp_scale)
            st = slope_stats(h)
            ratio = st["steep_fraction"] / max(ref["steep_fraction"], 1e-9)
            if 0.7 <= ratio <= 1.4:
                break
            # 频谱模式按陡坡占比自适应：太陡就把高频压下去（beta 增大），太平则反之
            if mode == "spectral":
                beta += 0.25 if ratio > 1.4 else -0.25
        else:
            raise SystemExit("%s: 24 次仍未落进样本陡坡占比的 [0.7, 1.4] 倍区间（最后 %.3f 对 %.3f）" % (name, st["steep_fraction"], ref["steep_fraction"]))
        out_dir = Path(args.staging) / name
        out_dir.mkdir(parents=True, exist_ok=True)
        png = out_dir / ("height_%s.png" % name)
        write_png_with_sidecar(png, h)
        entry = manifest["samples"].setdefault(name, {"name": name})
        entry["terrain"] = {"mode": mode, "seed": seed, "beta": beta if mode == "spectral" else None, "png": str(png).replace("\\", "/"),
                            "res_path": "res://assets/target_sv/samples/%s/height_%s.png" % (name, name),
                            "attempts": attempt + 1, **st}
        print("%s %s steep=%.3f (sample %.3f) slope_p90=%.2f attempts=%d" % (name, mode, st["steep_fraction"], ref["steep_fraction"], st["slope_p90"], attempt + 1))
    manifest["sample_terrain"] = {"png": str(SAMPLE_HEIGHT).replace("\\", "/"), **ref}
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
