#!/usr/bin/env python
r"""G2 采样：从 train_diffusion.py 的 ckpt（EMA 权重）用 EDM Heun 采样器生成整张画布。

全卷积直出 (Y, size, size)，默认 size = 训练框架的 XZ 尺寸（256）；坐标通道随尺寸重建。
逐体素 argmax → 类 id → tsv_codec.export_dataset 写出四件套；同时对每个训练样本算 copy_check
（逐格一致率、8 个二面体变换里的最大值、占用 IoU），生成物不得是任何一个样本的逐格复制。

用法：
  python tools/targetsv_gen/sample.py --ckpt _runs/targetsv_gen/g2/run1/ckpt_last.pt --seed 1 --out _runs/targetsv_gen/g2/run1/seed1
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
def heun_sample(model, shape, coord, steps, sigma_min, sigma_max, rho, gen, device, amp=True):
    sig = edm_sigmas(steps, sigma_min, sigma_max, rho, device)
    x = torch.randn(shape, generator=gen, device=device) * sig[0]
    dtype = torch.bfloat16 if (amp and device.type == "cuda") else torch.float32
    for i in range(steps):
        s, s_next = sig[i], sig[i + 1]
        with torch.autocast(device_type="cuda", dtype=dtype, enabled=(dtype != torch.float32)):
            d = (x - model(x, s.expand(shape[0]), coord).float()) / s
        x_next = x + (s_next - s) * d
        if s_next > 0:
            with torch.autocast(device_type="cuda", dtype=dtype, enabled=(dtype != torch.float32)):
                d2 = (x_next - model(x_next, s_next.expand(shape[0]), coord).float()) / s_next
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
    ap.add_argument("--template", default=str(C.REPO_ROOT / "assets" / "target_sv" / C.META_NAME))
    ap.add_argument("--weights", choices=["ema", "model"], default="ema")
    ap.add_argument("--no-amp", dest="amp", action="store_false")
    args = ap.parse_args(argv)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    ck = torch.load(args.ckpt, map_location=device)
    targs = ck["args"]
    model = T.build_model(targs["base"], targs["mults"], targs["blocks"]).to(device)
    model.load_state_dict(ck[args.weights])
    model.eval()
    template = C.load_meta(Path(args.template))
    frame = C.Frame(template)
    size = args.size or frame.texture_size
    Y = frame.slice_count
    coord = T.coord_channel((Y, size, size), device)
    gen = torch.Generator(device=device).manual_seed(args.seed)
    t0 = time.time()
    x = heun_sample(model, (1, T.K, Y, size, size), coord, args.steps, args.sigma_min, args.sigma_max, args.rho, gen, device, args.amp)
    ids = x[0].argmax(0).to(torch.int8).cpu().numpy()
    seconds = time.time() - t0

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    np.save(out / "classes.npy", ids)
    ckpt_hash = hashlib.md5(Path(args.ckpt).read_bytes()).hexdigest()[:12]
    generator = "targetsv_gen/diffusion3d@%s ckpt=%s step=%d seed=%d steps=%d weights=%s" % (
        ck.get("git", "?"), ckpt_hash, int(ck.get("step", -1)), args.seed, args.steps, args.weights)
    report = {"generator": generator, "seconds": round(seconds, 1), "size": size,
              "class_counts": {n: int((ids == k).sum()) for k, n in enumerate(C.CLASS_NAMES)}, "copy_check": {}}
    if size == frame.texture_size:
        w, c = C.decode_classes(ids.reshape(-1))
        report["md5"] = C.export_dataset(w, c, frame, template, out / "dataset", generator,
                                         extra_meta={"ckpt_md5": ckpt_hash, "class_table_hash": ck.get("class_table_hash")})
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
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
