#!/usr/bin/env python
r"""TargetSV 画布体检与评估指标（G0 体检、G1 / G2 评估共用）。

读一个数据集目录（含 target_sv_point_cloud.json），经 tsv_codec 解成 K 类体素场 grid[y][z][x]，
算出计划「评估」一节的指标，落 json 报告与投影 / 剖面图；可同时读第二个数据集做逐指标对照，
也可给 --terrain 高度图算坡度相关。所有指标都是样本对照量：单样本没有验证集，噪声底用「样本沿 x
对半切」的两半之差校准（half_split 段）。

用法：
  python tools/targetsv_gen/tsv_stats.py assets/target_sv --label solid \
      --compare _runs/targetsv_gen/baseline_shell --compare-label shell \
      --terrain assets/target_sv/scene_height_0_1.png --out _runs/targetsv_gen/g0/stats
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from scipy import ndimage

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tsv_codec as C  # noqa: E402

K = len(C.CLASS_NAMES)
STRUCT26 = np.ones((3, 3, 3), dtype=bool)
STRUCT8 = np.ones((3, 3), dtype=bool)


# ---------------------------------------------------------------------------
# 装载
# ---------------------------------------------------------------------------

def load_dataset(path: str | Path) -> dict:
    p = Path(path)
    json_path = p if p.suffix == ".json" else p / C.META_NAME
    meta = C.load_meta(json_path)
    frame, words, col = C.read_buffers(meta, json_path)
    ids, fallback = C.classify(words, col)
    grid = ids.reshape(frame.shape)
    surface = surface_slice(meta, frame)
    paths = C.dataset_buffer_paths(meta, json_path)
    return {"path": str(json_path), "meta": meta, "frame": frame, "grid": grid,
            "fallback": int(fallback.sum()), "surface": surface,
            "buffer_paths": {k: str(v) for k, v in paths.items()},
            "md5": {C.VISUAL_NAME: C.md5_file(paths["visual_path"]), C.COLLISION_NAME: C.md5_file(paths["collision_path"])}}


def surface_slice(meta: dict, frame: C.Frame) -> int:
    """地表切片 = -vertical_floor / 层高；缺键时按计划文档的 12。"""
    floor = float(meta.get("vertical_floor", -36.0))
    span = float(meta.get("vertical_span", 36.0))
    layer = (span - floor) / frame.slice_count if span > floor else 3.0
    return int(round(-floor / layer))


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def shift_y(m: np.ndarray, dy: int) -> np.ndarray:
    """沿 y 平移：out[y] = m[y - dy]，越界补 False。"""
    out = np.zeros_like(m)
    if dy > 0:
        out[dy:] = m[:-dy]
    elif dy < 0:
        out[:dy] = m[-dy:]
    else:
        out[...] = m
    return out


def neighbors6_all(m: np.ndarray) -> np.ndarray:
    """六邻域全为 True（越界算 False）。"""
    out = np.ones_like(m)
    for axis in range(3):
        for d in (1, -1):
            s = np.zeros_like(m)
            src = [slice(None)] * 3
            dst = [slice(None)] * 3
            if d > 0:
                src[axis] = slice(0, -1); dst[axis] = slice(1, None)
            else:
                src[axis] = slice(1, None); dst[axis] = slice(0, -1)
            s[tuple(dst)] = m[tuple(src)]
            out &= s
    return out


def vertical_runs(m: np.ndarray) -> np.ndarray:
    """每列沿 y 的 True 游程长度（全部列拼成一维）。"""
    mt = np.moveaxis(m, 0, -1)  # (z, x, y)
    pad = np.zeros(mt.shape[:2] + (1,), dtype=bool)
    ext = np.concatenate([pad, mt, pad], axis=-1)
    starts = np.argwhere(ext[..., 1:] & ~ext[..., :-1])
    ends = np.argwhere(ext[..., :-1] & ~ext[..., 1:])
    return (ends[:, 2] - starts[:, 2]).astype(np.int64)  # ends 索引已是 exclusive - 1 的位置差 => 长度


def acf_half_width(mask2d: np.ndarray) -> dict:
    """二值投影的归一化自相关沿 x / z 轴的半宽（首次跌破 0.5 的 lag）。"""
    f = mask2d.astype(np.float64)
    f -= f.mean()
    if not f.any():
        return {"x": None, "z": None}
    F = np.fft.rfft2(f)
    acf = np.fft.irfft2(F * np.conj(F), s=f.shape)
    acf /= acf[0, 0]
    def first_below(profile):
        idx = np.flatnonzero(profile < 0.5)
        return int(idx[0]) if idx.size else None
    return {"x": first_below(acf[0, :f.shape[1] // 2]), "z": first_below(acf[:f.shape[0] // 2, 0])}


def percentiles(a: np.ndarray, ps=(50, 90)) -> dict:
    if a.size == 0:
        return {("p%d" % p): None for p in ps} | {"max": None, "n": 0}
    d = {("p%d" % p): float(np.percentile(a, p)) for p in ps}
    d["max"] = int(a.max()); d["n"] = int(a.size)
    return d


# ---------------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------------

def class_stats(grid: np.ndarray) -> dict:
    occ = grid > 0
    n_occ = int(occ.sum())
    counts = {name: int((grid == k).sum()) for k, name in enumerate(C.CLASS_NAMES)}
    frac_occ = {name: (counts[name] / n_occ if n_occ and k > 0 else None) for k, name in enumerate(C.CLASS_NAMES)}
    return {"voxels": int(grid.size), "occupied": n_occ, "occupied_fraction": n_occ / grid.size,
            "counts": counts, "fraction_of_occupied": frac_occ}


def slice_stats(grid: np.ndarray) -> dict:
    per = np.stack([(grid == k).sum(axis=(1, 2)) for k in range(K)], axis=1)  # (Y, K)
    def slices_of(cols):
        return [int(y) for y in np.flatnonzero(per[:, cols].sum(axis=1) > 0)]
    return {"per_slice_counts": per.tolist(), "class_names": C.CLASS_NAMES,
            "veg_slices": slices_of([2, 3, 4]), "grass_slices": slices_of([2, 3]),
            "veg_solid_slices": slices_of([4]), "rock_slices": slices_of([1])}


def column_stats(grid: np.ndarray, surface: int) -> dict:
    Y = grid.shape[0]
    occ = grid > 0
    rock = grid == 1
    solid = (grid == 1) | (grid == 4)
    ys = np.arange(Y)[:, None, None]
    occ_col = occ.any(axis=0)
    n_cols = int(occ_col.sum())
    top = np.where(occ_col, (occ * (ys + 1)).max(axis=0) - 1, -1)
    layers = occ.sum(axis=0)
    seg_starts = occ & ~shift_y(occ, 1)
    segments = seg_starts.sum(axis=0)
    top_hist = np.bincount(top[occ_col], minlength=Y).tolist() if n_cols else [0] * Y
    rock_col = rock.any(axis=0)
    solid_col = solid.any(axis=0)
    n_rock_cols = int(rock_col.sum())
    # 「岩顶」按实心体（collision > 0，含 veg_solid）取列内最高格；孔洞率分三种口径：
    # 非岩 / 非实心 / 空格（草算填充）。计划文档「数据现状」引用的是空格口径。
    solid_top = np.where(solid_col, (solid * (ys + 1)).max(axis=0) - 1, -1)
    below_top = (ys < solid_top[None]) & solid_col[None]
    below_cells = int(below_top.sum())
    return {
        "columns_total": int(occ_col.size), "columns_occupied": n_cols,
        "columns_occupied_fraction": n_cols / occ_col.size,
        "layers_per_occupied_column_mean": float(layers[occ_col].mean()) if n_cols else None,
        "column_top_hist": top_hist,
        "multi_segment_columns": int((segments > 1).sum()),
        "multi_segment_fraction": float((segments > 1).sum() / n_cols) if n_cols else None,
        "rock_columns": n_rock_cols,
        "solid_columns": int(solid_col.sum()),
        "solid_columns_touching_floor": int((solid[0] & solid_col).sum()),
        "hole_rate_below_solid_top_nonrock": float((below_top & ~rock).sum() / below_cells) if below_cells else None,
        "hole_rate_below_solid_top_nonsolid": float((below_top & ~solid).sum() / below_cells) if below_cells else None,
        "hole_rate_below_solid_top_empty": float((below_top & ~occ).sum() / below_cells) if below_cells else None,
        "occupied_below_surface_fraction": float(occ[:surface].sum() / occ.sum()) if occ.any() else None,
        "surface_slice": surface,
    }


def _mass_stats(mask: np.ndarray) -> dict:
    """一团体的统计：内部实心比、竖直游程、26 连通块。"""
    n = int(mask.sum())
    interior = mask & neighbors6_all(mask)
    runs = vertical_runs(mask)
    labels, n_comp = ndimage.label(mask, structure=STRUCT26)
    sizes = np.bincount(labels.ravel())[1:] if n_comp else np.zeros(0, dtype=np.int64)
    largest = int(sizes.max()) if sizes.size else 0
    return {
        "voxels": n,
        "interior_fraction": float(interior.sum() / n) if n else None,
        "vertical_runs": percentiles(runs) | {"len1_fraction": float((runs == 1).mean()) if runs.size else None},
        "components_26": {"count": int(n_comp), "largest": largest,
                          "largest_fraction": float(largest / n) if n else None},
    }


def body_stats(grid: np.ndarray) -> dict:
    """3D 体统计。「实心体」= collision > 0 = rock ∪ veg_solid，是计划文档「数据现状」的口径；
    rock 单独一份作参考。"""
    occ = grid > 0
    rock = grid == 1
    solid = (grid == 1) | (grid == 4)
    n_occ = int(occ.sum())
    cavity = ~occ & neighbors6_all(occ)
    occ_below = shift_y(occ, 1)                       # 正下方
    further = shift_y(np.cumsum(occ, axis=0) > 0, 2)  # 更下方（y-2 及以下）有占用
    overhang = occ & ~occ_below & further
    return {
        "solid": _mass_stats(solid),
        "rock": _mass_stats(rock),
        "enclosed_cavities": int(cavity.sum()),
        "overhang_fraction_of_occupied": float(overhang.sum() / n_occ) if n_occ else None,
    }


def xz_stats(grid: np.ndarray) -> dict:
    rock_proj = (grid == 1).any(axis=0)
    grass_proj = ((grid == 2) | (grid == 3)).any(axis=0)
    veg_proj = (grid == 4).any(axis=0)
    edt = ndimage.distance_transform_edt(rock_proj)
    widths = 2.0 * edt[rock_proj]
    labels, n = ndimage.label(rock_proj, structure=STRUCT8)
    sizes = np.bincount(labels.ravel())[1:] if n else np.zeros(0, dtype=np.int64)
    return {
        "rock_projection_pixels": int(rock_proj.sum()), "grass_projection_pixels": int(grass_proj.sum()),
        "veg_solid_projection_pixels": int(veg_proj.sum()),
        "acf_half_width_rock": acf_half_width(rock_proj), "acf_half_width_grass": acf_half_width(grass_proj),
        "rock_band_width_2edt": percentiles(widths) if widths.size else None,
        "rock_projection_components_8": {"count": int(n), "largest": int(sizes.max()) if sizes.size else 0},
    }


def terrain_stats(grid: np.ndarray, terrain_png: Path) -> dict:
    from PIL import Image
    img = np.asarray(Image.open(terrain_png).convert("L"), dtype=np.float64) / 255.0
    ts = grid.shape[1]
    if img.shape != (ts, ts):
        return {"skipped": "height map %s != grid %s" % (img.shape, (ts, ts))}
    smooth = ndimage.gaussian_filter(img, 1.0)
    gz, gx = np.gradient(smooth)
    slope = np.hypot(gx, gz)
    occ = grid > 0
    has_rock = (grid == 1).any(axis=0).astype(np.float64)
    has_grass = ((grid == 2) | (grid == 3)).any(axis=0).astype(np.float64)
    ys = np.arange(grid.shape[0])[:, None, None]
    occ_col = occ.any(axis=0)
    top = (occ * (ys + 1)).max(axis=0) - 1
    def corr(a, b):
        a = a.ravel(); b = b.ravel()
        if a.std() == 0 or b.std() == 0:
            return None
        return float(np.corrcoef(a, b)[0, 1])
    out = {"orientation": "png_row == buffer_z", "slope_vs_has_rock": corr(slope, has_rock),
           "slope_vs_has_grass": corr(slope, has_grass),
           "height_vs_column_top": corr(img[occ_col], top[occ_col].astype(np.float64)) if occ_col.any() else None}
    # 取向自检：翻转 / 转置后的相关都应明显更低
    out["slope_vs_has_rock_flipped_z"] = corr(slope[::-1], has_rock)
    out["slope_vs_has_rock_transposed"] = corr(slope.T, has_rock)
    return out


def summary_metrics(grid: np.ndarray, surface: int) -> dict:
    """对半校准与对照表用的紧凑标量集。"""
    cs = class_stats(grid); cols = column_stats(grid, surface); body = body_stats(grid); xz = xz_stats(grid)
    return {
        "occupied_fraction": cs["occupied_fraction"],
        **{("frac_" + n): cs["fraction_of_occupied"][n] for n in C.CLASS_NAMES[1:]},
        "occupied_below_surface_fraction": cols["occupied_below_surface_fraction"],
        "columns_occupied_fraction": cols["columns_occupied_fraction"],
        "layers_per_occupied_column_mean": cols["layers_per_occupied_column_mean"],
        "multi_segment_fraction": cols["multi_segment_fraction"],
        "solid_columns_touching_floor_fraction": (cols["solid_columns_touching_floor"] / cols["solid_columns"]) if cols["solid_columns"] else None,
        "hole_rate_below_solid_top_empty": cols["hole_rate_below_solid_top_empty"],
        "hole_rate_below_solid_top_nonsolid": cols["hole_rate_below_solid_top_nonsolid"],
        "solid_interior_fraction": body["solid"]["interior_fraction"],
        "overhang_fraction_of_occupied": body["overhang_fraction_of_occupied"],
        "enclosed_cavities": body["enclosed_cavities"],
        "solid_runs_p50": body["solid"]["vertical_runs"]["p50"], "solid_runs_p90": body["solid"]["vertical_runs"]["p90"],
        "solid_runs_max": body["solid"]["vertical_runs"]["max"],
        "solid_runs_len1_fraction": body["solid"]["vertical_runs"]["len1_fraction"],
        "solid_components_26": body["solid"]["components_26"]["count"],
        "solid_largest_component": body["solid"]["components_26"]["largest"],
        "solid_largest_component_fraction": body["solid"]["components_26"]["largest_fraction"],
        "acf_half_width_rock_x": xz["acf_half_width_rock"]["x"], "acf_half_width_grass_x": xz["acf_half_width_grass"]["x"],
        "rock_band_width_p50": (xz["rock_band_width_2edt"] or {}).get("p50"),
    }


def half_split(grid: np.ndarray, surface: int) -> dict:
    X = grid.shape[2]
    a = summary_metrics(grid[:, :, :X // 2], surface)
    b = summary_metrics(grid[:, :, X // 2:], surface)
    rel = {}
    for k in a:
        va, vb = a[k], b[k]
        if va is None or vb is None:
            rel[k] = None
        else:
            m = (abs(va) + abs(vb)) / 2.0
            rel[k] = float(abs(va - vb) / m) if m else 0.0
    return {"left": a, "right": b, "relative_difference": rel}


def full_report(ds: dict, terrain: Path | None) -> dict:
    grid, surface = ds["grid"], ds["surface"]
    rep = {"path": ds["path"], "buffer_paths": ds["buffer_paths"], "md5": ds["md5"], "fallback_voxels": ds["fallback"],
           "frame": {"texture_size": ds["frame"].texture_size, "slice_count": ds["frame"].slice_count,
                     "surface_slice": surface},
           "classes": class_stats(grid), "slices": slice_stats(grid), "columns": column_stats(grid, surface),
           "body": body_stats(grid), "xz": xz_stats(grid), "summary": summary_metrics(grid, surface),
           "half_split": half_split(grid, surface)}
    if terrain is not None and Path(terrain).exists():
        rep["terrain"] = terrain_stats(grid, Path(terrain))
    return rep


# ---------------------------------------------------------------------------
# 图
# ---------------------------------------------------------------------------

def save_images(ds: dict, out_dir: Path, label: str) -> list:
    from PIL import Image
    grid = ds["grid"]
    Y, Z, X = grid.shape
    rgb = C.CLASS_DECODE[:, :3]
    ys = np.arange(Y)[:, None, None]
    occ = grid > 0
    top = (occ * (ys + 1)).max(axis=0) - 1
    top_cls = np.where(top >= 0, np.take_along_axis(grid, np.clip(top, 0, Y - 1)[None], axis=0)[0], 0)
    files = []
    img = rgb[top_cls]                       # 俯视：每列最高占用体素的类色，row = z
    p = out_dir / ("%s_top_class.png" % label); Image.fromarray(img.astype(np.uint8)).save(p); files.append(p)
    for k, name in enumerate(C.CLASS_NAMES[1:], start=1):
        dens = (grid == k).sum(axis=0).astype(np.float64)
        dens = (255 * dens / max(dens.max(), 1)).astype(np.uint8)
        p = out_dir / ("%s_density_%s.png" % (label, name)); Image.fromarray(dens).save(p); files.append(p)
    for name, sec in (("xsec_z%d" % (Z // 2), grid[:, Z // 2, :]), ("zsec_x%d" % (X // 2), grid[:, :, X // 2])):
        img = rgb[sec[::-1]]                 # 剖面：y 向上
        img = np.repeat(np.repeat(img, 4, axis=0), 1, axis=1)
        p = out_dir / ("%s_%s.png" % (label, name)); Image.fromarray(img.astype(np.uint8)).save(p); files.append(p)
    return [str(f) for f in files]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def fmt(v):
    if v is None:
        return "-"
    if isinstance(v, float):
        return "%.4g" % v
    return str(v)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dataset")
    ap.add_argument("--label", default="sample")
    ap.add_argument("--compare", default=None)
    ap.add_argument("--compare-label", default="compare")
    ap.add_argument("--terrain", default=None)
    ap.add_argument("--out", default=str(C.REPO_ROOT / "_runs" / "targetsv_gen" / "g0" / "stats"))
    ap.add_argument("--no-images", action="store_true")
    args = ap.parse_args(argv)
    out_dir = Path(args.out); out_dir.mkdir(parents=True, exist_ok=True)
    terrain = Path(args.terrain) if args.terrain else None

    ds = load_dataset(args.dataset)
    rep = full_report(ds, terrain)
    if not args.no_images:
        rep["images"] = save_images(ds, out_dir, args.label)
    (out_dir / ("%s_report.json" % args.label)).write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    reports = {args.label: rep}

    if args.compare:
        ds2 = load_dataset(args.compare)
        rep2 = full_report(ds2, terrain)
        if not args.no_images:
            rep2["images"] = save_images(ds2, out_dir, args.compare_label)
        (out_dir / ("%s_report.json" % args.compare_label)).write_text(json.dumps(rep2, ensure_ascii=False, indent=1), encoding="utf-8")
        reports[args.compare_label] = rep2

    labels = list(reports)
    # 控制台只出 ASCII（Windows 管道下默认 GBK，中文会成乱码）；中文只进 json。
    print("| metric | " + " | ".join(labels) + " | half_split_rel(%s) |" % labels[0])
    print("| --- |" + " --- |" * (len(labels) + 1))
    for key in reports[labels[0]]["summary"]:
        row = [fmt(reports[l]["summary"].get(key)) for l in labels]
        print("| %s | %s | %s |" % (key, " | ".join(row), fmt(reports[labels[0]]["half_split"]["relative_difference"].get(key))))
    for l in labels:
        r = reports[l]
        print("\n[%s] visual=%s" % (l, r["buffer_paths"]["visual_path"]))
        print("  occupied=%d fallback=%d grass_slices=%s veg_solid_slices=%s" % (
            r["classes"]["occupied"], r["fallback_voxels"], r["slices"]["grass_slices"], r["slices"]["veg_solid_slices"]))
        print("  rock_per_slice=%s" % [row[1] for row in r["slices"]["per_slice_counts"]])
        print("  column_top_hist=%s" % r["columns"]["column_top_hist"])
        print("  solid_columns=%d touching_floor=%d cavities=%d comps=%d largest=%d" % (
            r["columns"]["solid_columns"], r["columns"]["solid_columns_touching_floor"], r["body"]["enclosed_cavities"],
            r["body"]["solid"]["components_26"]["count"], r["body"]["solid"]["components_26"]["largest"]))
        if "terrain" in r:
            print("  terrain=%s" % json.dumps(r["terrain"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
