#!/usr/bin/env python
r"""G1：无训练的 3D patch 最近邻画布合成（GPNN 式，由粗到细，金字塔只在 XZ 降采样）。

把样本画布编成 K 类 one-hot 场 F[K, Y, Z, X]，在 XZ 上做 32→64→128→256 的金字塔（Y 恒 24 不动）。
最粗一级用「样本 + 高斯噪声」起步，之后每级用上一级结果上采样起步；每级迭代若干轮
「取生成场的全部 3D patch → 在样本 patch 里找最近邻 → 把命中的样本 patch 投票回生成场」。

三条与图像 GPNN 不同的处理，都来自画布是「地形相对带里的 3D 体」这一事实：
- 匹配按 patch 的 Y 窗口分组锁定（可放宽 ±tol 层）：框架里地表恒在 slice 12，绝对高度有意义，
  不锁定时天空带的空 patch 会匹配到岩体 patch，岩体长上天、草长进地下（第一版实测）。
- 最后一轮只用 patch 的中心子块投票：整块平均再 argmax 会把多孔岩体抹成实心、把少数类投掉。
- 键按 (变换, Y 组) 抽样、只存 PCA 描述子，命中的值 patch 按需从样本场回取，显存与 patch 数解耦。

最近邻用 GPNN 的归一化距离 d(q,k) / (alpha + min_q' d(q',k)) 逼迫覆盖样本全部模式；
每级第一轮的匹配键用「上一级样本上采样」的模糊版（与查询同一模糊度），取值仍用本级清晰样本。
键集合默认加 XZ 二面体八重增广。距离在 PCA 降维空间里算，GPU 上分块矩阵乘。

输出：类别场 (Y, Z, X) int8 的 npy，以及经 tsv_codec.export_dataset 写出的数据集目录。

用法：
  python tools/targetsv_gen/synth_patchnn.py --seed 1 --out _runs/targetsv_gen/g1/seed1
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as Fnn

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tsv_codec as C  # noqa: E402

K = len(C.CLASS_NAMES)


def git_short_hash() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=C.REPO_ROOT, text=True).strip()
    except Exception:
        return "nogit"


# ---------------------------------------------------------------------------
# 场的表示与金字塔
# ---------------------------------------------------------------------------

def to_onehot(grid: np.ndarray, device) -> torch.Tensor:
    t = torch.from_numpy(grid.astype(np.int64)).to(device)
    return Fnn.one_hot(t, K).permute(3, 0, 1, 2).float()  # (K, Y, Z, X)


def downsample_xz(f: torch.Tensor, size: int) -> torch.Tensor:
    """XZ 面积平均到 size×size，Y 不动。f: (K, Y, Z, X)"""
    Kc, Y, Z, X = f.shape
    if Z == size and X == size:
        return f
    g = f.reshape(Kc * Y, 1, Z, X)
    g = Fnn.interpolate(g, size=(size, size), mode="area")
    return g.reshape(Kc, Y, size, size)


def upsample_xz(f: torch.Tensor, size: int) -> torch.Tensor:
    Kc, Y, Z, X = f.shape
    if Z == size and X == size:
        return f
    g = f.reshape(Kc * Y, 1, Z, X)
    g = Fnn.interpolate(g, size=(size, size), mode="bilinear", align_corners=False)
    return g.reshape(Kc, Y, size, size)


def quilt_init(ks: torch.Tensor, block: int, variants: list, gen: torch.Generator) -> torch.Tensor:
    """最粗一级的随机拼布起步：XZ 按 block 分块，每块从样本的随机二面体变换里随机裁一块整列
    （Y 全带）拷进去。布局因此是新的，竖直结构与局部统计仍是样本的；接缝交给后面的 PNN 迭代。
    「样本 + 噪声」起步在 Y 锁定下会退化成原位抄样本（第一版实测逐格一致率 98%）。"""
    _, Y, Z, X = ks.shape
    out = torch.empty_like(ks)
    for z0 in range(0, Z, block):
        for x0 in range(0, X, block):
            v = variants[int(torch.randint(len(variants), (1,), generator=gen))]
            h, w = min(block, Z - z0), min(block, X - x0)
            oz = int(torch.randint(0, Z - h + 1, (1,), generator=gen))
            ox = int(torch.randint(0, X - w + 1, (1,), generator=gen))
            out[:, :, z0:z0 + h, x0:x0 + w] = v[:, :, oz:oz + h, ox:ox + w]
    return out


def dihedral_variants(f: torch.Tensor, enabled: bool) -> list:
    """XZ 平面的 8 个二面体变换（旋转 × 翻转），Y 不动。"""
    if not enabled:
        return [f]
    out = []
    for flip in (False, True):
        g = torch.flip(f, dims=[3]) if flip else f
        for r in range(4):
            out.append(torch.rot90(g, r, dims=[2, 3]).contiguous())
    return out


# ---------------------------------------------------------------------------
# patch 抽取与投票
# ---------------------------------------------------------------------------

def window_starts(n: int, p: int, stride: int) -> np.ndarray:
    s = list(range(0, n - p + 1, stride))
    if s[-1] != n - p:
        s.append(n - p)
    return np.array(s, dtype=np.int64)


class PatchLayout:
    """一个尺度上的窗口布局：Y 上步幅 1，XZ 上按 stride 并补齐末端。行序 = (y 窗, z 窗, x 窗)。"""

    def __init__(self, shape, patch, stride_xz: int, device):
        self.shape = shape
        self.patch = patch
        Y, Z, X = shape
        py, pz, px = patch
        self.ys = window_starts(Y, py, 1)
        zs = window_starts(Z, pz, stride_xz)
        xs = window_starts(X, px, stride_xz)
        self.n_y = len(self.ys)
        self.per_y = len(zs) * len(xs)
        y0, z0, x0 = np.meshgrid(self.ys, zs, xs, indexing="ij")
        base = (y0 * Z + z0) * X + x0
        dy, dz, dx = np.meshgrid(np.arange(py), np.arange(pz), np.arange(px), indexing="ij")
        off = (dy * Z + dz) * X + dx
        self.idx = torch.from_numpy((base.reshape(-1, 1) + off.reshape(1, -1)).astype(np.int64)).to(device)
        # 中心子块在 patch 内的列下标（最后一轮投票只用它）
        self.center_cols = None

    def rows_of_y(self, yi: int) -> slice:
        return slice(yi * self.per_y, (yi + 1) * self.per_y)

    def center_columns(self, center) -> torch.Tensor:
        py, pz, px = self.patch
        cy, cz, cx = center
        oy, oz, ox = (py - cy) // 2, (pz - cz) // 2, (px - cx) // 2
        cols = []
        for dy in range(oy, oy + cy):
            for dz in range(oz, oz + cz):
                for dx in range(ox, ox + cx):
                    cols.append((dy * pz + dz) * px + dx)
        return torch.tensor(cols, dtype=torch.int64, device=self.idx.device)


def gather_patches(f: torch.Tensor, idx_rows: torch.Tensor) -> torch.Tensor:
    """f: (K, Y, Z, X)，idx_rows: (P, V) -> (P, K*V)。"""
    Kc = f.shape[0]
    P, V = idx_rows.shape
    g = f.reshape(Kc, -1).index_select(1, idx_rows.reshape(-1)).reshape(Kc, P, V)
    return g.permute(1, 0, 2).reshape(P, Kc * V)


class VoteAccumulator:
    def __init__(self, shape, device):
        Y, Z, X = shape
        self.shape = shape
        self.acc = torch.zeros(K, Y * Z * X, device=device, dtype=torch.float32)
        self.cnt = torch.zeros(Y * Z * X, device=device, dtype=torch.float32)

    def add(self, values: torch.Tensor, idx_rows: torch.Tensor, cols: torch.Tensor | None = None, chunk: int = 32768):
        """values: (P, K*V) 命中的样本 patch；idx_rows: (P, V)；cols 给定时只投这些 patch 列。"""
        P, V = idx_rows.shape
        if cols is not None:
            idx_rows = idx_rows[:, cols]
            values = values.reshape(P, K, V)[:, :, cols].reshape(P, -1)
            V = cols.numel()
        for s in range(0, P, chunk):
            i = idx_rows[s:s + chunk].reshape(-1)
            v = values[s:s + chunk].reshape(-1, K, V).permute(1, 0, 2).reshape(K, -1).float()
            self.acc.index_add_(1, i, v)
            self.cnt.index_add_(0, i, torch.ones_like(i, dtype=torch.float32))

    def result(self, fallback: torch.Tensor) -> torch.Tensor:
        """未被任何投票覆盖的格保留 fallback 的值。"""
        Y, Z, X = self.shape
        covered = self.cnt > 0
        out = fallback.reshape(K, -1).clone()
        out[:, covered] = self.acc[:, covered] / self.cnt[covered]
        return out.reshape(K, Y, Z, X)


# ---------------------------------------------------------------------------
# 最近邻
# ---------------------------------------------------------------------------

def fit_pca(x: torch.Tensor, dims: int) -> tuple[torch.Tensor, torch.Tensor]:
    x = x.float()
    mean = x.mean(0, keepdim=True)
    xc = x - mean
    cov = xc.T @ xc / max(xc.shape[0] - 1, 1)
    evals, evecs = torch.linalg.eigh(cov)
    basis = evecs[:, -dims:].flip(1).contiguous()  # (D, dims)，按方差降序
    return mean, basis


def project(x: torch.Tensor, mean: torch.Tensor, basis: torch.Tensor) -> torch.Tensor:
    return ((x.float() - mean) @ basis).half()


def pnn_match(q: torch.Tensor, k: torch.Tensor, alpha: float, chunk: int = 4096) -> torch.Tensor:
    """GPNN 归一化最近邻。q: (Q, D)，k: (N, D)，返回每个查询命中的键下标 (Q,)。"""
    qn = (q.float() ** 2).sum(1)
    kn = (k.float() ** 2).sum(1)
    kt = k.T.contiguous()
    kmin = torch.full((k.shape[0],), float("inf"), device=k.device)
    for s in range(0, q.shape[0], chunk):
        d = qn[s:s + chunk, None] + kn[None, :] - 2.0 * (q[s:s + chunk] @ kt).float()
        kmin = torch.minimum(kmin, d.min(0).values)
    kmin = kmin.clamp_min(0.0)
    denom = alpha * float(kmin.mean().clamp_min(1e-6)) + kmin
    out = torch.empty(q.shape[0], dtype=torch.int64, device=q.device)
    for s in range(0, q.shape[0], chunk):
        d = qn[s:s + chunk, None] + kn[None, :] - 2.0 * (q[s:s + chunk] @ kt).float()
        out[s:s + chunk] = (d.clamp_min(0.0) / denom[None, :]).argmin(1)
    return out


# ---------------------------------------------------------------------------
# 键库：按 (变换, Y 组) 抽样，只存描述子与回取坐标
# ---------------------------------------------------------------------------

class KeyBank:
    def __init__(self, sharp_variants: list, blur_variants: list | None, layout: PatchLayout,
                 y_tol: int, key_per_group: int, pca_dims: int, seed: int):
        self.layout = layout
        self.sharp_variants = sharp_variants
        n_var = len(sharp_variants)
        g = torch.Generator(device="cpu").manual_seed(seed)
        # 全局 PCA：从各变换、各 Y 组随机抽 patch 拟合
        n_fit = min(40000, n_var * layout.idx.shape[0])
        fit_rows = torch.randperm(layout.idx.shape[0], generator=g)[:max(n_fit // n_var, 1)].to(layout.idx.device)
        fit = torch.cat([gather_patches(v, layout.idx[fit_rows]) for v in sharp_variants], 0)
        self.mean, self.basis = fit_pca(fit, min(pca_dims, fit.shape[1]))
        del fit
        # 每个 Y 组：候选行 = 同组（±tol 组）的窗口，每个变换各抽 key_per_group / n_var 行
        self.groups = []
        per_var = max(key_per_group // n_var, 1)
        for yi in range(layout.n_y):
            ys = [y for y in range(max(0, yi - y_tol), min(layout.n_y, yi + y_tol + 1))]
            cand = torch.cat([torch.arange(layout.rows_of_y(y).start, layout.rows_of_y(y).stop) for y in ys])
            var_ids, rows, sharp_d, blur_d = [], [], [], []
            for vi in range(n_var):
                sel = cand[torch.randperm(cand.numel(), generator=g)[:per_var]].to(layout.idx.device)
                var_ids.append(torch.full((sel.numel(),), vi, dtype=torch.int64, device=layout.idx.device))
                rows.append(sel)
                sharp_d.append(project(gather_patches(sharp_variants[vi], layout.idx[sel]), self.mean, self.basis))
                if blur_variants is not None:
                    blur_d.append(project(gather_patches(blur_variants[vi], layout.idx[sel]), self.mean, self.basis))
            self.groups.append({
                "var": torch.cat(var_ids), "row": torch.cat(rows),
                "sharp": torch.cat(sharp_d), "blur": torch.cat(blur_d) if blur_d else None,
            })

    def values_for(self, group: dict, match: torch.Tensor) -> torch.Tensor:
        """命中键的完整值 patch，按查询顺序排列。"""
        var = group["var"][match]
        row = group["row"][match]
        out = torch.empty((match.numel(), K * self.layout.idx.shape[1]), dtype=torch.float16, device=match.device)
        for vi in range(len(self.sharp_variants)):
            m = var == vi
            if m.any():
                out[m] = gather_patches(self.sharp_variants[vi], self.layout.idx[row[m]]).half()
        return out


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def synthesize(sample: np.ndarray, args, device) -> tuple[np.ndarray, dict]:
    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    F = to_onehot(sample, device)  # (K, Y, Z, X)
    Y, Z, X = sample.shape
    assert Z == X, "只支持方形 XZ"
    scales = [int(s) for s in args.scales.split(",")]
    assert scales[-1] == Z, "最细一级必须等于样本尺寸 %d" % Z
    patch = tuple(int(v) for v in args.patch.split(","))
    center = tuple(int(v) for v in args.center_vote.split(","))
    iters = [int(v) for v in args.iters.split(",")]
    assert len(iters) == len(scales)
    pyramid = [downsample_xz(F, s) for s in scales]
    log = {"scales": scales, "patch": patch, "iters": iters, "y_tolerance": args.y_tolerance,
           "center_vote": center, "init": args.init, "quilt_block": args.quilt_block, "levels": []}
    G = None
    t_all = time.time()
    for li, (size, ks) in enumerate(zip(scales, pyramid)):
        t0 = time.time()
        stride = 1 if size <= args.stride1_max else args.stride_xz
        layout = PatchLayout((Y, size, size), patch, stride, device)
        if li == 0:
            if args.init == "quilt":
                gen_cpu = torch.Generator(device="cpu").manual_seed(args.seed * 7919 + 13)
                G = quilt_init(ks, args.quilt_block, dihedral_variants(ks, args.dihedral), gen_cpu)
            else:
                G = ks.clone()
            G = G + args.noise_std * torch.randn_like(ks)
        else:
            G = upsample_xz(G, size)
        blurred = upsample_xz(pyramid[li - 1], size) if li > 0 else None
        bank = KeyBank(dihedral_variants(ks, args.dihedral),
                       dihedral_variants(blurred, args.dihedral) if blurred is not None else None,
                       layout, args.y_tolerance, args.key_per_group, args.pca, args.seed + li)
        center_cols = layout.center_columns(center)
        last_level = li == len(scales) - 1
        for it in range(iters[li]):
            use_center = last_level and it >= iters[li] - args.center_vote_iters
            votes = VoteAccumulator(layout.shape, device)
            used = 0
            for yi in range(layout.n_y):
                rows = layout.rows_of_y(yi)
                grp = bank.groups[yi]
                q = project(gather_patches(G, layout.idx[rows]), bank.mean, bank.basis)
                keys = grp["blur"] if (it == 0 and grp["blur"] is not None) else grp["sharp"]
                match = pnn_match(q, keys, args.alpha)
                used += int(torch.unique(match).numel())
                votes.add(bank.values_for(grp, match), layout.idx[rows], center_cols if use_center else None)
            G = votes.result(G)
            log["levels"].append({"size": size, "iter": it, "queries": int(layout.idx.shape[0]),
                                  "keys_per_group": int(bank.groups[0]["sharp"].shape[0]),
                                  "key_usage": round(used / sum(g["sharp"].shape[0] for g in bank.groups), 4),
                                  "stride": stride, "center_vote": use_center})
        if device.type == "cuda":
            torch.cuda.synchronize()
        log["levels"][-1]["level_seconds"] = round(time.time() - t0, 2)
        print("level %d size %d done in %.1fs (queries %d, keys/group %d, key usage %.3f)" % (
            li, size, time.time() - t0, log["levels"][-1]["queries"], log["levels"][-1]["keys_per_group"],
            log["levels"][-1]["key_usage"]))
        del bank
    log["total_seconds"] = round(time.time() - t_all, 2)
    ids = G.argmax(0).to(torch.int8).cpu().numpy()
    return ids, log


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default=str(C.REPO_ROOT / "assets" / "target_sv"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--scales", default="32,64,128,256")
    ap.add_argument("--iters", default="6,4,3,2")
    ap.add_argument("--patch", default="5,7,7", help="Y,Z,X")
    ap.add_argument("--y-tolerance", type=int, default=0, help="匹配时允许的 Y 窗口偏差（组）")
    ap.add_argument("--center-vote", default="3,3,3", help="最后几轮只用 patch 中心子块投票的尺寸 Y,Z,X")
    ap.add_argument("--center-vote-iters", type=int, default=1, help="最细一级最后几轮用中心投票")
    ap.add_argument("--init", choices=["quilt", "noise"], default="quilt",
                    help="最粗一级起步：quilt = 随机拼布（默认）；noise = 样本加噪声（会退化成抄样本）")
    ap.add_argument("--quilt-block", type=int, default=8, help="拼布块边长，按最粗一级的格数")
    ap.add_argument("--noise-std", type=float, default=0.5)
    ap.add_argument("--alpha", type=float, default=0.005, help="GPNN 完整性归一化，相对 mean(min_q d)")
    ap.add_argument("--pca", type=int, default=64)
    ap.add_argument("--key-per-group", type=int, default=65536, help="每个 Y 组的键数上限（各变换均分）")
    ap.add_argument("--stride-xz", type=int, default=2, help="细尺度上查询 / 键窗口在 XZ 的步幅")
    ap.add_argument("--stride1-max", type=int, default=64, help="尺寸 <= 此值的级用步幅 1")
    ap.add_argument("--no-dihedral", dest="dihedral", action="store_false")
    ap.add_argument("--cpu", action="store_true")
    args = ap.parse_args(argv)

    device = torch.device("cpu" if args.cpu or not torch.cuda.is_available() else "cuda")
    json_path = Path(args.dataset) / C.META_NAME
    meta = C.load_meta(json_path)
    frame, words, col = C.read_buffers(meta, json_path)
    ids, _ = C.classify(words, col)
    sample = ids.reshape(frame.shape)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    gen, log = synthesize(sample, args, device)
    np.save(out_dir / "classes.npy", gen)
    generator = "targetsv_gen/synth_patchnn@%s seed=%d init=%s/%d scales=%s iters=%s patch=%s ytol=%d center=%s noise=%.2f alpha=%.4f" % (
        git_short_hash(), args.seed, args.init, args.quilt_block, args.scales, args.iters, args.patch,
        args.y_tolerance, args.center_vote, args.noise_std, args.alpha)
    # 常驻抄袭指标：与样本的逐格一致率（随机布局的期望值 = Σ p_k²）与占用 IoU；8 个二面体变换里取最大
    p = np.bincount(sample.ravel(), minlength=K) / sample.size
    best = 0.0
    for flip in (False, True):
        t = sample[:, :, ::-1] if flip else sample
        for r in range(4):
            best = max(best, float((gen == np.rot90(t, r, axes=(1, 2))).mean()))
    occ_g, occ_s = gen > 0, sample > 0
    log["copy_check"] = {"positional_agreement": float((gen == sample).mean()), "chance_agreement": float((p ** 2).sum()),
                         "best_dihedral_agreement": best,
                         "occupancy_iou": float((occ_g & occ_s).sum() / max((occ_g | occ_s).sum(), 1))}
    w, c = C.decode_classes(gen.reshape(-1))
    md5s = C.export_dataset(w, c, frame, meta, out_dir / "dataset", generator,
                            extra_meta={"source_sample_md5": C.md5_file(C.dataset_buffer_paths(meta, json_path)["visual_path"])})
    log.update({"generator": generator, "dataset": str(out_dir / "dataset"), "md5": md5s,
                "class_counts": {n: int((gen == k).sum()) for k, n in enumerate(C.CLASS_NAMES)}, "device": str(device)})
    (out_dir / "synth_log.json").write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: log[k] for k in ("generator", "total_seconds", "class_counts", "copy_check", "dataset")}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
