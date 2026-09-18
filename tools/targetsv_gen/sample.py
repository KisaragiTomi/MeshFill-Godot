#!/usr/bin/env python
r"""G2 采样：从 train_diffusion.py 的 ckpt（EMA 权重）用 EDM Heun 采样器生成整张画布。

全卷积直出 (Y, size, size)，默认 size = 训练框架的 XZ 尺寸（256）；坐标通道随尺寸重建。
逐体素 argmax → 类 id → tsv_codec.export_dataset 写出四件套；同时对每个训练样本算 copy_check
（逐格一致率、8 个二面体变换里的最大值、占用 IoU），生成物不得是任何一个样本的逐格复制。

地形（阶段二条件模型）：`--terrain <高度图>` 按这张地形生成，`--cfg w` 做无分类器引导
（w = 1 即纯条件，> 1 加强地形的作用）。输出 json 的 `source_height` 写成这张地形，
评估场景 scenes/targetsv-eval 会据此重建地形；并记下岩列与这张地形坡度的相关系数。
无条件生成（阶段一模型，或条件模型不给 --terrain）时 `source_height` 为空、`terrain_condition` = none：
这种画布不对应任何地形，评估场景会回退到样本地形并在报告里写明。

用法：
  python tools/targetsv_gen/sample.py --ckpt _runs/targetsv_gen/g2/run3/ckpt_last.pt --seed 1 --out _runs/targetsv_gen/g2/run3/seed1
  python tools/targetsv_gen/sample.py --ckpt _runs/targetsv_gen/g2/cond1/ckpt_last.pt --seed 1 \
      --terrain res://assets/target_sv/samples/test1/height_test1.png --cfg 1.5 --out _runs/targetsv_gen/g2/cond1/test1
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tsv_codec as C  # noqa: E402
import train_diffusion as T  # noqa: E402


def edm_sigmas(n: int, sigma_min: float, sigma_max: float, rho: float, device) -> torch.Tensor:
    i = torch.arange(n, device=device, dtype=torch.float64)
    s = (sigma_max ** (1 / rho) + i / (n - 1) * (sigma_min ** (1 / rho) - sigma_max ** (1 / rho))) ** rho
    return torch.cat([s, torch.zeros(1, device=device, dtype=torch.float64)]).float()


@torch.no_grad()
def heun_sample(model, shape, coord, steps, sigma_min, sigma_max, rho, gen, device, amp=True, cond=None, cfg=1.0):
    """cond 为 None 时无条件；cfg != 1 时每步同时算有条件与无条件去噪，D = D_u + cfg · (D_c − D_u)。"""
    sig = edm_sigmas(steps, sigma_min, sigma_max, rho, device)
    x = torch.randn(shape, generator=gen, device=device) * sig[0]
    dtype = torch.bfloat16 if (amp and device.type == "cuda") else torch.float32

    def denoise(xt, s):
        with torch.autocast(device_type="cuda", dtype=dtype, enabled=(dtype != torch.float32)):
            if cond is None:
                return model(xt, s.expand(shape[0]), coord).float()
            d_c = model(xt, s.expand(shape[0]), coord, cond).float()
            if cfg == 1.0:
                return d_c
            d_u = model(xt, s.expand(shape[0]), coord, None).float()
        return d_u + cfg * (d_c - d_u)

    for i in range(steps):
        s, s_next = sig[i], sig[i + 1]
        d = (x - denoise(x, s)) / s
        x_next = x + (s_next - s) * d
        if s_next > 0:
            d2 = (x_next - denoise(x_next, s_next)) / s_next
            x_next = x + (s_next - s) * 0.5 * (d + d2)
        x = x_next
    return x


def copy_check(gen: np.ndarray, sample: np.ndarray) -> dict:
    p = np.bincount(sample.ravel(), minlength=T.K) / sample.size
    best = 0.0
    for flip in (False, True):
        t = sample[:, :, ::-1] if flip else sample
        for r in range(4):
            best = max(best, float((gen == np.rot90(t, r, axes=(1, 2))).mean()))
    occ_g, occ_s = gen > 0, sample > 0
    return {"positional_agreement": float((gen == sample).mean()), "chance_agreement": float((p ** 2).sum()),
            "best_dihedral_agreement": best, "occupancy_iou": float((occ_g & occ_s).sum() / max((occ_g | occ_s).sum(), 1))}


def resolve_terrain(spec: str) -> tuple[Path, str]:
    """返回 (文件路径, 写进 json 的 source_height)。仓库内的文件写成 res://，其余写绝对路径。"""
    path = C.resolve_dataset_path(spec, C.REPO_ROOT) if spec.startswith("res://") else Path(spec).resolve()
    if not path.exists():
        raise SystemExit("地形文件不存在: %s" % path)
    try:
        rel = path.resolve().relative_to(C.REPO_ROOT.resolve())
        return path, "res://" + rel.as_posix()
    except ValueError:
        return path, str(path).replace("\\", "/")


def slope_rock_corr(heights: np.ndarray, ids: np.ndarray) -> float:
    from scipy import ndimage
    gz, gx = np.gradient(ndimage.gaussian_filter(heights, 1.0))
    rock = (ids == 1).any(axis=0).astype(np.float64)
    s = np.hypot(gx, gz)
    return float(np.corrcoef(s.ravel(), rock.ravel())[0, 1]) if rock.std() > 0 else 0.0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ckpt", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--size", type=int, default=0, help="XZ 尺寸，0 = 训练框架")
    ap.add_argument("--steps", type=int, default=48)
    ap.add_argument("--sigma-min", type=float, default=0.002)
    ap.add_argument("--sigma-max", type=float, default=80.0)
    ap.add_argument("--rho", type=float, default=7.0)
    ap.add_argument("--terrain", default=None, help="条件地形高度图（res:// 或文件路径）；只对条件模型有效")
    ap.add_argument("--cfg", type=float, default=1.0, help="无分类器引导强度；1 = 纯条件")
    ap.add_argument("--template", default=str(C.REPO_ROOT / "assets" / "target_sv" / C.META_NAME))
    ap.add_argument("--weights", choices=["ema", "model"], default="ema")
    ap.add_argument("--no-amp", dest="amp", action="store_false")
    args = ap.parse_args(argv)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    ck = torch.load(args.ckpt, map_location=device, weights_only=False)
    targs = ck["args"]
    cond_channels = int(ck.get("cond_channels", T.COND_CHANNELS if targs.get("cond") == "terrain" else 0))
    model = T.build_model(targs["base"], targs["mults"], targs["blocks"], cond_channels).to(device)
    model.load_state_dict(ck[args.weights])
    model.eval()
    template = C.load_meta(Path(args.template))
    frame = C.Frame(template)
    size = args.size or frame.texture_size
    Y = frame.slice_count
    coord = T.coord_channel((Y, size, size), device)

    cond = None
    heights = None
    source_height = ""
    terrain_condition: object = "none"
    if args.terrain:
        if not cond_channels:
            raise SystemExit("这个 ckpt 是无条件模型，不能用 --terrain")
        tpath, source_height = resolve_terrain(args.terrain)
        heights = T.load_height_png(tpath)
        if heights.shape != (size, size):
            raise SystemExit("地形尺寸 %s 与采样尺寸 %d 不符" % (heights.shape, size))
        feats = torch.from_numpy(T.terrain_features(heights)).to(device)
        cond = torch.cat([feats, torch.ones((1, size, size), device=device)], 0)[None]
        terrain_condition = {"png": source_height, "cfg": args.cfg, "md5": C.md5_file(tpath)}

    gen = torch.Generator(device=device).manual_seed(args.seed)
    t0 = time.time()
    x = heun_sample(model, (1, T.K, Y, size, size), coord, args.steps, args.sigma_min, args.sigma_max, args.rho,
                    gen, device, args.amp, cond, args.cfg)
    ids = x[0].argmax(0).to(torch.int8).cpu().numpy()
    seconds = time.time() - t0

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    np.save(out / "classes.npy", ids)
    ckpt_hash = hashlib.md5(Path(args.ckpt).read_bytes()).hexdigest()[:12]
    generator = "targetsv_gen/diffusion3d@%s ckpt=%s step=%d seed=%d steps=%d weights=%s cond=%s cfg=%.2f" % (
        ck.get("git", "?"), ckpt_hash, int(ck.get("step", -1)), args.seed, args.steps, args.weights,
        "terrain" if cond is not None else "none", args.cfg)
    report = {"generator": generator, "seconds": round(seconds, 1), "size": size, "terrain_condition": terrain_condition,
              "class_counts": {n: int((ids == k).sum()) for k, n in enumerate(C.CLASS_NAMES)}, "copy_check": {}}
    if heights is not None:
        report["slope_rock_corr_vs_condition"] = slope_rock_corr(heights, ids)
    if size == frame.texture_size:
        w, c = C.decode_classes(ids.reshape(-1))
        report["md5"] = C.export_dataset(w, c, frame, template, out / "dataset", generator,
                                         extra_meta={"ckpt_md5": ckpt_hash, "class_table_hash": ck.get("class_table_hash"),
                                                     "source_height": source_height, "terrain_condition": terrain_condition})
        report["dataset"] = str(out / "dataset")
        for prov in ck.get("provenance", []):
            try:
                jp = Path(prov["path"])
                meta = C.load_meta(jp)
                fr, words, col = C.read_buffers(meta, jp)
                sid, _ = C.classify(words, col)
                report["copy_check"][prov["path"]] = copy_check(ids, sid.reshape(fr.shape))
            except Exception as e:  # 训练样本可能已被移动；抄袭检查缺席要显式记下
                report["copy_check"][prov["path"]] = {"error": str(e)}
    (out / "sample_log.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "copy_check"}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
