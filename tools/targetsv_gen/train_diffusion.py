#!/usr/bin/env python
r"""G2：TargetSV 画布的 3D 扩散模型（EDM 预条件的去噪器，3D UNet + 切片坐标通道）。

数据：一个或多个数据集目录（样本画布与 hython 变体），经 tsv_codec 解成 K 类场 grid[y][z][x]，
训练时在 XZ 上随机裁 64×64、全 Y 带、二面体八重增广；one-hot 缩放到 [-1, 1] 作扩散变量，
另拼一条不加噪的切片坐标通道 y/(Y-1)*2-1 补回绝对高度（地表恒在 slice 12）。
目标：EDM（Karras 2022）预条件 + λ(σ) 加权的 x0 回归，σ ~ lognormal(-1.2, 1.2)，σ_data = 0.5；
逐体素权重默认均匀。⚠ 按真值类反频率加权是在改训练分布（run1 实测画布占用 58% 对样本 24%），
`--class-weight-cap` 只为复现旧实验保留。
网络：3D UNet，base 32、mults [1, 2, 4]，三维同时 stride-2 下采样两次（Y 24→12→6），
GroupNorm + SiLU，时间嵌入经 scale/shift 注入，无全局 attention——全卷积才能在采样时铺 256²。

阶段二（`--cond terrain`）：每张画布配它自己的地形（数据集目录下的 height.png，否则 json 的 source_height），
算出高度 / 坡度 / 曲率三张 2D 特征，加一条「条件存在」标记，沿 Y 广播后拼进输入；训练时按 `--cond-drop`
整块丢弃条件，采样时既能按地形生成，也能做无分类器引导（CFG）。`--init-from` 用阶段一无条件模型热启动，
新增的条件输入通道零初始化，起点与无条件模型逐位相同。

用法：
  python tools/targetsv_gen/train_diffusion.py --datasets assets/target_sv _runs/targetsv_gen/samples/seed1 ... \
      --out _runs/targetsv_gen/g2/run3 --steps 40000 --batch 8
  python tools/targetsv_gen/train_diffusion.py --datasets ... --cond terrain \
      --init-from _runs/targetsv_gen/g2/run3/ckpt_last.pt --out _runs/targetsv_gen/g2/cond1 --steps 20000
  python tools/targetsv_gen/train_diffusion.py ... --steps 300 --smoke     # 烟测：走通训练 + 保存
采样见 sample.py（读同目录的 ckpt；条件模型用 --terrain 指定地形）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as Fnn

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tsv_codec as C  # noqa: E402

K = len(C.CLASS_NAMES)
SIGMA_DATA = 0.5


def git_short_hash() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=C.REPO_ROOT, text=True).strip()
    except Exception:
        return "nogit"


def class_table_hash() -> str:
    return hashlib.md5(C.CLASS_DECODE.tobytes()).hexdigest()[:8]


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------

def load_grids(dirs: list[str], with_terrain: bool = False):
    """返回 (grids, provenance, terrains)。with_terrain 时 terrains[i] 是该画布自己地形的 (3, Z, X) 特征。"""
    grids, provenance, terrains = [], [], []
    for d in dirs:
        p = Path(d)
        jp = p if p.suffix == ".json" else p / C.META_NAME
        meta = C.load_meta(jp)
        frame, words, col = C.read_buffers(meta, jp)
        ids, _ = C.classify(words, col)
        grids.append(ids.reshape(frame.shape))
        paths = C.dataset_buffer_paths(meta, jp)
        prov = {"path": str(jp), "generator": meta.get("generator"),
                "visual_md5": C.md5_file(paths["visual_path"]), "collision_md5": C.md5_file(paths["collision_path"])}
        if with_terrain:
            tp = dataset_terrain_path(jp, meta)
            if tp is None:
                raise SystemExit("数据集 %s 找不到自己的地形（height.png / source_height）" % jp)
            feats = terrain_features(load_height_png(tp))
            if feats.shape[1:] != frame.shape[1:]:
                raise SystemExit("地形 %s 尺寸 %s 与画布 XZ %s 不符" % (tp, feats.shape[1:], frame.shape[1:]))
            terrains.append(feats)
            prov["terrain"] = str(tp)
            prov["terrain_md5"] = C.md5_file(tp)
        provenance.append(prov)
    shapes = {g.shape for g in grids}
    assert len(shapes) == 1, "所有数据集框架必须一致: %s" % shapes
    return grids, provenance, terrains


def class_weights(grids: list[np.ndarray], cap: float) -> torch.Tensor:
    counts = np.zeros(K, dtype=np.float64)
    for g in grids:
        counts += np.bincount(g.ravel(), minlength=K)
    p = counts / counts.sum()
    w = np.clip(p.max() / np.maximum(p, 1e-9), 1.0, cap)
    return torch.tensor(w, dtype=torch.float32)


class CropSampler:
    """随机裁剪 + 二面体增广。给了 terrains 时，地形特征按同一窗口、同一变换裁出来，
    并按 cond_drop 的概率整块置零（含「条件存在」标记），供无条件分支与 CFG 使用。"""

    def __init__(self, grids: list[np.ndarray], crop: int, device, seed: int,
                 terrains: list[np.ndarray] | None = None, cond_drop: float = 0.0):
        self.grids = [torch.from_numpy(g.astype(np.int64)).to(device) for g in grids]
        self.terrains = [torch.from_numpy(t).to(device) for t in terrains] if terrains else None
        self.crop = crop
        self.device = device
        self.cond_drop = cond_drop
        self.gen = torch.Generator(device="cpu").manual_seed(seed)
        self.Y = grids[0].shape[0]

    def batch(self, n: int):
        """返回 (ids (B, Y, crop, crop) int64, cond (B, COND_CHANNELS, crop, crop) 或 None)。"""
        out, conds = [], []
        for _ in range(n):
            gi = int(torch.randint(len(self.grids), (1,), generator=self.gen))
            g = self.grids[gi]
            _, Z, X = g.shape
            z0 = int(torch.randint(0, Z - self.crop + 1, (1,), generator=self.gen))
            x0 = int(torch.randint(0, X - self.crop + 1, (1,), generator=self.gen))
            k = int(torch.randint(8, (1,), generator=self.gen))
            c = g[:, z0:z0 + self.crop, x0:x0 + self.crop]
            if k >= 4:
                c = torch.flip(c, dims=[2])
            c = torch.rot90(c, k % 4, dims=[1, 2])
            out.append(c)
            if self.terrains is not None:
                t = self.terrains[gi][:, z0:z0 + self.crop, x0:x0 + self.crop]
                if k >= 4:
                    t = torch.flip(t, dims=[2])
                t = torch.rot90(t, k % 4, dims=[1, 2])
                present = float(torch.rand(1, generator=self.gen)) >= self.cond_drop
                mask = torch.full((1,) + tuple(t.shape[1:]), 1.0 if present else 0.0, device=t.device)
                conds.append(torch.cat([t if present else torch.zeros_like(t), mask], 0))
        ids = torch.stack(out, 0)
        return ids, (torch.stack(conds, 0) if conds else None)


def to_x0(ids: torch.Tensor) -> torch.Tensor:
    """类 id (B, Y, Z, X) -> one-hot 缩放到 [-1, 1] 的 (B, K, Y, Z, X)。"""
    return Fnn.one_hot(ids, K).permute(0, 4, 1, 2, 3).float() * 2.0 - 1.0


def coord_channel(shape, device) -> torch.Tensor:
    """切片坐标通道 (1, 1, Y, Z, X)，取值 y/(Y-1)*2-1。"""
    Y, Z, X = shape
    y = torch.linspace(-1.0, 1.0, Y, device=device).view(1, 1, Y, 1, 1)
    return y.expand(1, 1, Y, Z, X)


# ---------------------------------------------------------------------------
# 地形条件（阶段二）：高度 / 坡度 / 曲率三张 2D 特征 + 1 条「条件存在」标记，沿 Y 广播后拼进输入
# ---------------------------------------------------------------------------

TERRAIN_FEATURES = 3
COND_CHANNELS = TERRAIN_FEATURES + 1
HEIGHT_SCALE = 120.0                 # 高度图 1.0 对应的世界高度（hip 与导入器同口径）
METERS_PER_PIXEL = 1024.0 / 255.0    # 地形网格顶点间距


def load_height_png(path) -> np.ndarray:
    from PIL import Image
    return np.asarray(Image.open(path).convert("L"), dtype=np.float64) / 255.0


def terrain_features(h: np.ndarray) -> np.ndarray:
    """高度图（0..1，行 = 缓冲 z）→ (3, Z, X) float32，都压到约 [-1, 1]：
    标准化高度（训练地形均值 0.54、标准差 0.26）、2·tanh(坡度) − 1、tanh(曲率 / 0.08)。
    坡度与曲率按世界单位算（高度 × 120 m、间距 4.0157 m），尺度取自 9 张训练地形的分位数。"""
    from scipy import ndimage
    world = h * HEIGHT_SCALE
    gz, gx = np.gradient(ndimage.gaussian_filter(world, 1.0), METERS_PER_PIXEL)
    slope = np.hypot(gx, gz)
    curvature = ndimage.laplace(ndimage.gaussian_filter(world, 1.5)) / METERS_PER_PIXEL ** 2
    feats = np.stack([(h - 0.54) / 0.26, 2.0 * np.tanh(slope) - 1.0, np.tanh(curvature / 0.08)])
    return feats.astype(np.float32)


def dataset_terrain_path(json_path: Path, meta: dict) -> Path | None:
    """画布自己的地形：数据集目录下的 height.png 优先，否则 json 的 source_height。"""
    base = Path(json_path).resolve().parent
    local = base / "height.png"
    if local.exists():
        return local
    src = str(meta.get("source_height", ""))
    if not src:
        return None
    p = C.resolve_dataset_path(src, base)
    return p if p.exists() else None


# ---------------------------------------------------------------------------
# 网络
# ---------------------------------------------------------------------------

class ResBlock3D(nn.Module):
    def __init__(self, cin: int, cout: int, emb_dim: int, groups: int = 8):
        super().__init__()
        self.norm1 = nn.GroupNorm(groups, cin)
        self.conv1 = nn.Conv3d(cin, cout, 3, padding=1)
        self.emb = nn.Linear(emb_dim, 2 * cout)
        self.norm2 = nn.GroupNorm(groups, cout)
        self.conv2 = nn.Conv3d(cout, cout, 3, padding=1)
        self.skip = nn.Conv3d(cin, cout, 1) if cin != cout else nn.Identity()
        nn.init.zeros_(self.conv2.weight)
        nn.init.zeros_(self.conv2.bias)

    def forward(self, x, emb):
        h = self.conv1(Fnn.silu(self.norm1(x)))
        scale, shift = self.emb(emb)[:, :, None, None, None].chunk(2, dim=1)
        h = self.norm2(h) * (1.0 + scale) + shift
        h = self.conv2(Fnn.silu(h))
        return h + self.skip(x)


class UNet3D(nn.Module):
    def __init__(self, in_ch: int = K + 1, out_ch: int = K, base: int = 32, mults=(1, 2, 4), blocks: int = 2):
        super().__init__()
        emb_dim = base * 4
        self.emb = nn.Sequential(nn.Linear(base, emb_dim), nn.SiLU(), nn.Linear(emb_dim, emb_dim))
        self.base = base
        self.in_conv = nn.Conv3d(in_ch, base, 3, padding=1)
        chs = [base * m for m in mults]
        self.down = nn.ModuleList()
        self.downsample = nn.ModuleList()
        c = base
        for li, ch in enumerate(chs):
            self.down.append(nn.ModuleList([ResBlock3D(c if b == 0 else ch, ch, emb_dim) for b in range(blocks)]))
            c = ch
            self.downsample.append(nn.Conv3d(ch, ch, 3, stride=2, padding=1) if li < len(chs) - 1 else nn.Identity())
        self.mid = nn.ModuleList([ResBlock3D(c, c, emb_dim), ResBlock3D(c, c, emb_dim)])
        self.up = nn.ModuleList()
        self.upsample = nn.ModuleList()
        for li, ch in reversed(list(enumerate(chs))):
            self.upsample.append(nn.Conv3d(c, ch, 3, padding=1) if li < len(chs) - 1 else nn.Identity())
            self.up.append(nn.ModuleList([ResBlock3D(ch * 2 if b == 0 else ch, ch, emb_dim) for b in range(blocks)]))
            c = ch
        self.out_norm = nn.GroupNorm(8, base)
        self.out_conv = nn.Conv3d(base, out_ch, 3, padding=1)
        nn.init.zeros_(self.out_conv.weight)
        nn.init.zeros_(self.out_conv.bias)

    def time_embedding(self, c_noise: torch.Tensor) -> torch.Tensor:
        half = self.base // 2
        freqs = torch.exp(-math.log(10000.0) * torch.arange(half, device=c_noise.device) / half)
        ang = c_noise[:, None] * 1000.0 * freqs[None]
        return self.emb(torch.cat([ang.sin(), ang.cos()], dim=1))

    def forward(self, x, c_noise):
        emb = self.time_embedding(c_noise)
        h = self.in_conv(x)
        skips = []
        for blocks, ds in zip(self.down, self.downsample):
            for b in blocks:
                h = b(h, emb)
            skips.append(h)
            h = ds(h)
        for b in self.mid:
            h = b(h, emb)
        for i, (blocks, us) in enumerate(zip(self.up, self.upsample)):
            skip = skips.pop()
            if i > 0:
                h = Fnn.interpolate(h, size=skip.shape[2:], mode="nearest")
                h = us(h)
            h = torch.cat([h, skip], dim=1)
            for b in blocks:
                h = b(h, emb)
        return self.out_conv(Fnn.silu(self.out_norm(h)))


class EDMDenoiser(nn.Module):
    """D(x; σ, c) = c_skip x + c_out F(c_in x ⊕ coord ⊕ cond, c_noise)。

    cond_channels > 0 时 cond 是 (B, cond_channels, Z, X) 的 2D 地形条件，沿 Y 广播后拼进输入；
    传 None 等于「无条件」（全零，含标记位 0），与训练时的条件丢弃同口径。"""

    def __init__(self, net: UNet3D, cond_channels: int = 0):
        super().__init__()
        self.net = net
        self.cond_channels = cond_channels

    def forward(self, x, sigma, coord, cond=None):
        sigma = sigma.view(-1, 1, 1, 1, 1)
        c_skip = SIGMA_DATA ** 2 / (sigma ** 2 + SIGMA_DATA ** 2)
        c_out = sigma * SIGMA_DATA / torch.sqrt(sigma ** 2 + SIGMA_DATA ** 2)
        c_in = 1.0 / torch.sqrt(sigma ** 2 + SIGMA_DATA ** 2)
        c_noise = torch.log(sigma.view(-1)) / 4.0
        parts = [c_in * x, coord.expand(x.shape[0], -1, -1, -1, -1)]
        if self.cond_channels:
            if cond is None:
                cond = torch.zeros((x.shape[0], self.cond_channels) + tuple(x.shape[3:]), device=x.device, dtype=x.dtype)
            parts.append(cond[:, :, None].expand(-1, -1, x.shape[2], -1, -1).to(x.dtype))
        inp = torch.cat(parts, dim=1)
        return c_skip * x + c_out * self.net(inp, c_noise)


def build_model(base: int, mults, blocks: int, cond_channels: int = 0) -> EDMDenoiser:
    net = UNet3D(in_ch=K + 1 + cond_channels, base=base, mults=tuple(mults), blocks=blocks)
    return EDMDenoiser(net, cond_channels)


def warm_start(model: EDMDenoiser, state: dict) -> dict:
    """用无条件模型的权重初始化条件模型：同形状的张量照抄；输入卷积多出来的条件通道从零开始，
    所以起点的输出与无条件模型逐位相同，条件的作用完全靠训练学出来。"""
    own = model.state_dict()
    copied, expanded = 0, []
    for k, v in state.items():
        if k not in own:
            continue
        if own[k].shape == v.shape:
            own[k] = v.clone()
            copied += 1
        elif k.endswith("in_conv.weight") and own[k].shape[1] > v.shape[1] and own[k].shape[2:] == v.shape[2:]:
            w = torch.zeros_like(own[k])
            w[:, :v.shape[1]] = v
            own[k] = w
            expanded.append(k)
        else:
            raise SystemExit("warm start 形状不兼容: %s %s vs %s" % (k, tuple(own[k].shape), tuple(v.shape)))
    model.load_state_dict(own)
    return {"copied_tensors": copied, "expanded": expanded}


# ---------------------------------------------------------------------------
# 训练
# ---------------------------------------------------------------------------

def edm_loss(model: EDMDenoiser, x0: torch.Tensor, coord: torch.Tensor, cw: torch.Tensor, ids: torch.Tensor,
             p_mean: float, p_std: float, cond: torch.Tensor | None = None) -> torch.Tensor:
    B = x0.shape[0]
    sigma = torch.exp(p_mean + p_std * torch.randn(B, device=x0.device))
    n = torch.randn_like(x0) * sigma.view(-1, 1, 1, 1, 1)
    d = model(x0 + n, sigma, coord, cond)
    lam = ((sigma ** 2 + SIGMA_DATA ** 2) / (sigma * SIGMA_DATA) ** 2).view(-1, 1, 1, 1, 1)
    per_voxel = ((d - x0) ** 2).sum(1, keepdim=True)          # (B, 1, Y, Z, X)
    w = cw[ids].unsqueeze(1)                                   # 按真值类加权
    return (lam * per_voxel * w).mean()


def save_ckpt(path: Path, model, ema, opt, step, args, provenance, cw):
    torch.save({"model": model.state_dict(), "ema": ema.state_dict(), "opt": opt.state_dict(), "step": step,
                "args": vars(args), "provenance": provenance, "class_weights": cw.cpu(),
                "class_table_hash": class_table_hash(), "git": git_short_hash(), "K": K,
                "cond_channels": model.cond_channels}, path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--datasets", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--steps", type=int, default=40000)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--crop", type=int, default=64)
    ap.add_argument("--lr", type=float, default=2e-4)
    ap.add_argument("--ema", type=float, default=0.999)
    ap.add_argument("--base", type=int, default=32)
    ap.add_argument("--mults", type=int, nargs="+", default=[1, 2, 4])
    ap.add_argument("--blocks", type=int, default=2)
    ap.add_argument("--p-mean", type=float, default=-1.2)
    ap.add_argument("--p-std", type=float, default=1.2)
    ap.add_argument("--class-weight-cap", type=float, default=1.0, help="1 = 均匀权重（默认）；>1 会改训练分布，只为复现旧实验")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--log-every", type=int, default=100)
    ap.add_argument("--ckpt-every", type=int, default=5000)
    ap.add_argument("--resume", default=None)
    ap.add_argument("--cond", choices=["none", "terrain"], default="none", help="terrain = 以画布自己的地形为条件（阶段二）")
    ap.add_argument("--cond-drop", type=float, default=0.15, help="训练时整块丢弃条件的概率（供无条件分支与 CFG）")
    ap.add_argument("--init-from", default=None, help="从无条件模型 ckpt 的 EMA 权重热启动；新增的条件输入通道零初始化")
    ap.add_argument("--no-amp", dest="amp", action="store_false")
    ap.add_argument("--smoke", action="store_true", help="只走通流程：少量步数后保存并退出")
    args = ap.parse_args(argv)

    torch.manual_seed(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    use_cond = args.cond == "terrain"
    cond_channels = COND_CHANNELS if use_cond else 0
    grids, provenance, terrains = load_grids(args.datasets, with_terrain=use_cond)
    Y = grids[0].shape[0]
    cw = class_weights(grids, args.class_weight_cap).to(device)
    sampler = CropSampler(grids, args.crop, device, args.seed, terrains if use_cond else None, args.cond_drop)
    coord = coord_channel((Y, args.crop, args.crop), device)
    model = build_model(args.base, args.mults, args.blocks, cond_channels).to(device)
    ema = build_model(args.base, args.mults, args.blocks, cond_channels).to(device)
    warm = None
    if args.init_from:
        src = torch.load(args.init_from, map_location=device, weights_only=False)
        sa = src["args"]
        if (sa["base"], list(sa["mults"]), sa["blocks"]) != (args.base, list(args.mults), args.blocks):
            raise SystemExit("init-from 的网络规格 %s 与本次 %s 不同" % ((sa["base"], sa["mults"], sa["blocks"]), (args.base, args.mults, args.blocks)))
        warm = warm_start(model, src["ema"])
        warm["from"] = str(args.init_from)
        warm["from_step"] = int(src.get("step", -1))
    ema.load_state_dict(model.state_dict())
    for p in ema.parameters():
        p.requires_grad_(False)
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, betas=(0.9, 0.99), weight_decay=0.0)
    n_params = sum(p.numel() for p in model.parameters())
    start = 0
    if args.resume:
        ck = torch.load(args.resume, map_location=device)
        model.load_state_dict(ck["model"]); ema.load_state_dict(ck["ema"]); opt.load_state_dict(ck["opt"]); start = ck["step"]
        # 续训换一条随机流：不重新播种的话，裁剪序列与噪声序列会从第 1 步起原样重放，
        # 续训段等于把前 N 步见过的样本按同样顺序再喂一遍。
        torch.manual_seed(args.seed + start)
        sampler.gen.manual_seed(args.seed + start)
    info = {"params": n_params, "datasets": provenance, "class_weights": cw.tolist(), "class_table_hash": class_table_hash(),
            "git": git_short_hash(), "device": str(device), "args": vars(args), "frame": list(grids[0].shape),
            "cond_channels": cond_channels, "warm_start": warm}
    (out / "train_info.json").write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
    print("params %.2fM  datasets %d  class_weights %s  device %s" % (n_params / 1e6, len(grids), [round(v, 2) for v in cw.tolist()], device))

    use_amp = args.amp and device.type == "cuda"
    dtype = torch.bfloat16 if use_amp else torch.float32
    log_path = out / "train_log.jsonl"
    t0 = time.time()
    running = 0.0
    model.train()
    for step in range(start + 1, args.steps + 1):
        ids, cond = sampler.batch(args.batch)
        x0 = to_x0(ids)
        with torch.autocast(device_type="cuda", dtype=dtype, enabled=use_amp):
            loss = edm_loss(model, x0, coord, cw, ids, args.p_mean, args.p_std, cond)
        opt.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        opt.step()
        with torch.no_grad():
            for pe, pm in zip(ema.parameters(), model.parameters()):
                pe.lerp_(pm, 1.0 - args.ema)
        running += float(loss)
        if step % args.log_every == 0 or step == args.steps:
            n = args.log_every if step % args.log_every == 0 else step % args.log_every
            rec = {"step": step, "loss": running / max(n, 1), "seconds": round(time.time() - t0, 1)}
            running = 0.0
            with log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
            print("step %d loss %.4f  %.1fs" % (rec["step"], rec["loss"], rec["seconds"]))
        if step % args.ckpt_every == 0 and step < args.steps:
            save_ckpt(out / ("ckpt_%06d.pt" % step), model, ema, opt, step, args, provenance, cw)
    save_ckpt(out / "ckpt_last.pt", model, ema, opt, args.steps, args, provenance, cw)
    print("saved", out / "ckpt_last.pt", "total %.1fs" % (time.time() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
