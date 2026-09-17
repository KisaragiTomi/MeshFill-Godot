#!/usr/bin/env python
r"""TargetSV 四件套 <-> 体素类别场 的编解码器（G0）。

只做离线 Python，不启动任何 Godot 运行时。字节口径与消费端逐字节一致：

- visual rgba8：每格一个小端 u32，规范字 = r<<24 | g<<16 | b<<8 | complexity，
  落盘字节序为 [complexity, b, g, r]（BufferUtils.pack_shader_rgba8_word 经 encode_u32；
  消费端 SceneVoxelTileCodec.decode_u32 / 着色器 `target_field_rgba8[i] & 0xFFu` 解的就是这个字）。
- collision r8：每格 1 字节。
- 扁平下标 = slice * ts² + z * ts + x（target_sv_fbx_import_service.gd 的落格式），
  三维数组约定为 grid[y][z][x]。
- 占用 = max(complexity, collision) > 0；只写颜色不写这两项的体素会静默消失。
- 尺寸一律从 json 的 texture_size / slice_count 读，不写死 256 / 24。

两层表示：

- palette 层：数据里出现过的全部 (r, g, b, complexity, collision) 五元组，0 号恒为空，其余按
  体素数降序编号。palette 编码无损，往返逐字节相等，是 G0 的硬门。
- class 层：训练用的 K = 5 粗类 empty / rock / grass_low / grass_mid / veg_solid，由
  (collision, complexity, rgb) 判定，解码到每类的代表五元组（veg_solid 解到质心色）。
  类编码有损，只在 veg_solid 的 rgb 上；未命中精确规则的五元组按就近规则归类并计数。

用法：
  python tools/targetsv_gen/tsv_codec.py roundtrip [--dir assets/target_sv] [--out _runs/targetsv_gen/g0]
  python tools/targetsv_gen/tsv_codec.py palette   [--dir assets/target_sv]
  python tools/targetsv_gen/tsv_codec.py export --classes <ids.npy> --template <json> --out <dir> --generator <str>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
import zlib
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]

# 与 scripts/target_sv_loader.gd 的 DATASET_FRAME_KEYS / DATASET_PATH_KEYS 同一份清单。
FRAME_KEYS = ["texture_size", "slice_count", "voxel_count", "capture_size", "vertical_span", "max_height"]
PATH_KEYS = ["visual_path", "collision_path", "preview_path"]
VISUAL_NAME = "target_sv_point_cloud_visual.rgba8"
COLLISION_NAME = "target_sv_point_cloud_collision.r8"
PREVIEW_NAME = "target_sv_point_cloud_preview.png"
META_NAME = "target_sv_point_cloud.json"

CLASS_NAMES = ["empty", "rock", "grass_low", "grass_mid", "veg_solid"]
# 类 id -> (r, g, b, complexity, collision)；veg_solid 的 rgb 是 G0 实测 4036 格的均值。
CLASS_DECODE = np.array([
    [0x00, 0x00, 0x00, 0, 0],      # empty
    [0x54, 0x54, 0x54, 255, 255],  # rock
    [0x00, 0xff, 0x00, 77, 0],     # grass_low
    [0x00, 0xff, 0x00, 153, 0],    # grass_mid
    [0x3a, 0x80, 0x31, 255, 255],  # veg_solid
], dtype=np.uint8)
ROCK_RGB = (0x54, 0x54, 0x54)
GRASS_SPLIT_COMPLEXITY = 115       # 就近规则：col == 0 且 complexity 非 77/153 时，<= 115 归 grass_low
GREY_VOXEL_BYTES = [255, 84, 84, 84]   # 灰岩体素落盘四字节（两代数据实测同值）


# ---------------------------------------------------------------------------
# 元数据与缓冲
# ---------------------------------------------------------------------------

def resolve_dataset_path(value: str, base_dir: Path) -> Path:
    """与 TargetSVLoader._resolve_dataset_path 同口径：res:// 按仓库根解析，其余按 json 所在目录。"""
    if value.startswith("res://"):
        return REPO_ROOT / value[len("res://"):]
    if value.startswith("user://"):
        raise ValueError("user:// 路径在离线工具里无法解析: %s" % value)
    p = Path(value)
    return p if p.is_absolute() else base_dir / p


class Frame:
    """网格框架：只读 json 的框架键，不写死尺寸。"""

    def __init__(self, meta: dict):
        missing = [k for k in FRAME_KEYS + PATH_KEYS if k not in meta]
        if missing:
            raise KeyError("json 缺少必需键: %s" % missing)
        self.texture_size = int(meta["texture_size"])
        self.slice_count = int(meta["slice_count"])
        self.voxel_count = int(meta["voxel_count"])
        if self.voxel_count != self.texture_size * self.texture_size * self.slice_count:
            raise ValueError("voxel_count %d != ts²×slices %d" % (
                self.voxel_count, self.texture_size ** 2 * self.slice_count))

    @property
    def shape(self):
        return (self.slice_count, self.texture_size, self.texture_size)  # [y][z][x]

    @property
    def pixel_count(self):
        return self.texture_size * self.texture_size


def load_meta(json_path: Path) -> dict:
    return json.loads(Path(json_path).read_text(encoding="utf-8"))


def dataset_buffer_paths(meta: dict, json_path: Path, prefer_sibling: bool = True) -> dict:
    """三个缓冲的实际路径。离线工具的数据集目录是自包含的：json 同目录下若存在同名文件，优先取它
    （从 git 历史导出的旧数据集 json 里写的仍是 res://，不这样做会读回仓库里的现行文件）；
    否则按 loader 口径解析。"""
    base = Path(json_path).resolve().parent
    out = {}
    for key in PATH_KEYS:
        value = str(meta[key])
        sibling = base / Path(value).name
        out[key] = sibling if (prefer_sibling and sibling.exists()) else resolve_dataset_path(value, base)
    return out


def read_buffers(meta: dict, json_path: Path):
    """返回 (frame, words uint32[N], collision uint8[N])，尺寸按 json 校验。"""
    frame = Frame(meta)
    paths = dataset_buffer_paths(meta, json_path)
    raw = np.fromfile(paths["visual_path"], dtype=np.uint8)
    col = np.fromfile(paths["collision_path"], dtype=np.uint8)
    if raw.size != frame.voxel_count * 4:
        raise ValueError("visual 字节数 %d != voxel_count*4 %d" % (raw.size, frame.voxel_count * 4))
    if col.size != frame.voxel_count:
        raise ValueError("collision 字节数 %d != voxel_count %d" % (col.size, frame.voxel_count))
    words = raw.view("<u4")
    return frame, words, col


def unpack_words(words: np.ndarray):
    """规范字 -> (r, g, b, complexity)，各为 uint8。"""
    w = words.astype(np.uint32, copy=False)
    return ((w >> 24) & 255).astype(np.uint8), ((w >> 16) & 255).astype(np.uint8), \
        ((w >> 8) & 255).astype(np.uint8), (w & 255).astype(np.uint8)


def pack_words(r, g, b, cx) -> np.ndarray:
    return (r.astype(np.uint32) << 24) | (g.astype(np.uint32) << 16) \
        | (b.astype(np.uint32) << 8) | cx.astype(np.uint32)


def occupancy(cx, col) -> np.ndarray:
    return np.maximum(cx, col) > 0


def tuple_keys(words: np.ndarray, col: np.ndarray) -> np.ndarray:
    """(r,g,b,cx,col) 五元组的唯一整数键：word<<8 | col。"""
    return (words.astype(np.int64) << 8) | col.astype(np.int64)


# ---------------------------------------------------------------------------
# palette 层（无损）
# ---------------------------------------------------------------------------

class Palette:
    def __init__(self, entries: np.ndarray, counts: np.ndarray):
        assert entries.shape[1] == 5 and entries.dtype == np.uint8
        assert not entries[0].any(), "0 号必须是空五元组"
        self.entries = entries
        self.counts = counts
        self._keys = tuple_keys(pack_words(*[entries[:, i] for i in range(4)]), entries[:, 4])
        order = np.argsort(self._keys)
        self._sorted_keys = self._keys[order]
        self._sorted_ids = order.astype(np.int32)

    @classmethod
    def from_buffers(cls, words: np.ndarray, col: np.ndarray) -> "Palette":
        keys = tuple_keys(words, col)
        uniq, counts = np.unique(keys, return_counts=True)
        if uniq[0] != 0:  # 数据里没有空格（不太可能），仍强制 0 号为空
            uniq = np.concatenate([[0], uniq])
            counts = np.concatenate([[0], counts])
        nonzero = uniq != 0
        order = np.argsort(-counts[nonzero], kind="stable")
        ordered_keys = np.concatenate([[0], uniq[nonzero][order]])
        empty_count = int(counts[~nonzero][0]) if (~nonzero).any() else 0
        ordered_counts = np.concatenate([[empty_count], counts[nonzero][order]])
        w = (ordered_keys >> 8).astype(np.uint32)
        c = (ordered_keys & 255).astype(np.uint8)
        r, g, b, cx = unpack_words(w)
        entries = np.stack([r, g, b, cx, c], axis=1).astype(np.uint8)
        return cls(entries, ordered_counts.astype(np.int64))

    def encode(self, words: np.ndarray, col: np.ndarray) -> np.ndarray:
        keys = tuple_keys(words, col)
        pos = np.searchsorted(self._sorted_keys, keys)
        pos = np.clip(pos, 0, self._sorted_keys.size - 1)
        hit = self._sorted_keys[pos] == keys
        if not hit.all():
            raise ValueError("%d 个体素的五元组不在 palette 里" % int((~hit).sum()))
        return self._sorted_ids[pos]

    def decode(self, ids: np.ndarray):
        e = self.entries[ids]
        return pack_words(e[..., 0], e[..., 1], e[..., 2], e[..., 3]), e[..., 4].astype(np.uint8)

    def to_json(self) -> dict:
        return {
            "format": "targetsv_palette_v1",
            "columns": ["r", "g", "b", "complexity", "collision", "count"],
            "entries": [[int(v) for v in row] + [int(n)] for row, n in zip(self.entries, self.counts)],
        }

    @classmethod
    def from_json(cls, d: dict) -> "Palette":
        arr = np.array(d["entries"], dtype=np.int64)
        return cls(arr[:, :5].astype(np.uint8), arr[:, 5])

    def digest(self) -> str:
        return hashlib.md5(self.entries.tobytes()).hexdigest()[:12]


# ---------------------------------------------------------------------------
# class 层（K = 5，有损）
# ---------------------------------------------------------------------------

def classify(words: np.ndarray, col: np.ndarray):
    """五元组 -> 类 id（int8）。返回 (ids, fallback_mask)：fallback 是未命中精确规则、按就近规则归类的体素。"""
    r, g, b, cx = unpack_words(words)
    occ = occupancy(cx, col)
    ids = np.zeros(words.shape, dtype=np.int8)
    solid = occ & (col > 0)
    soft = occ & (col == 0)
    is_rock_rgb = (r == ROCK_RGB[0]) & (g == ROCK_RGB[1]) & (b == ROCK_RGB[2])
    # 精确规则
    ids[solid & is_rock_rgb] = 1
    ids[solid & ~is_rock_rgb] = 4
    ids[soft & (cx == 77)] = 2
    ids[soft & (cx == 153)] = 3
    exact = (solid & (cx == 255) & (col == 255)) | (soft & ((cx == 77) | (cx == 153)))
    fallback = occ & ~exact
    # 就近规则：有碰撞按 rgb 分岩 / 植被（上面已按 rgb 分好）；无碰撞按 complexity 分高低密草
    soft_other = soft & ~((cx == 77) | (cx == 153))
    ids[soft_other & (cx <= GRASS_SPLIT_COMPLEXITY)] = 2
    ids[soft_other & (cx > GRASS_SPLIT_COMPLEXITY)] = 3
    return ids, fallback


def decode_classes(ids: np.ndarray):
    e = CLASS_DECODE[ids]
    return pack_words(e[..., 0], e[..., 1], e[..., 2], e[..., 3]), e[..., 4].astype(np.uint8)


# ---------------------------------------------------------------------------
# preview.png：与 TargetSVFbxImportService 的峰值投影同口径
# ---------------------------------------------------------------------------

def quantize_unorm8(v: np.ndarray) -> np.ndarray:
    """BufferUtils.quantize_unorm8：round(clamp(v)*255)。Godot 的 round 远离零，v >= 0 时等于 floor(x+0.5)。"""
    return np.clip(np.floor(np.clip(v, 0.0, 1.0) * 255.0 + 0.5), 0, 255).astype(np.uint8)


def make_preview_rgba(words: np.ndarray, col: np.ndarray, frame: Frame) -> bytes:
    r, g, b, cx = unpack_words(words)
    px = frame.pixel_count
    comp = (cx.astype(np.float64) / 255.0).reshape(frame.slice_count, px)
    colf = (col.astype(np.float64) / 255.0).reshape(frame.slice_count, px)
    rgb = np.stack([r, g, b], axis=1).astype(np.float64).reshape(frame.slice_count, px, 3) / 255.0
    peak_c = np.zeros(px)
    peak_col = np.zeros(px)
    peak_rgb = np.zeros((px, 3))
    for y in range(frame.slice_count):  # 与导入器一样按下标升序扫，严格大于才更新 => 最低切片的峰值胜出
        m = comp[y] > peak_c
        peak_c[m] = comp[y][m]
        peak_rgb[m] = rgb[y][m]
        peak_col = np.maximum(peak_col, colf[y])
    tint = 0.35 * peak_col
    sand = np.array([0.72, 0.68, 0.60])
    out = np.empty((px, 4), dtype=np.uint8)
    for i in range(3):
        out[:, i] = quantize_unorm8(peak_rgb[:, i] * (1.0 - tint) + sand[i] * tint)
    out[:, 3] = quantize_unorm8(np.maximum(peak_c, peak_col))
    return out.tobytes()  # pixel = z * ts + x，恰是 RGBA8 图像的行主序


def write_png_rgba(path: Path, rgba: bytes, width: int, height: int) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    stride = width * 4
    rows = b"".join(b"\x00" + rgba[y * stride:(y + 1) * stride] for y in range(height))
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b"")
    Path(path).write_bytes(png)


def read_png_rgba(path: Path):
    """只用于对照；没有 PIL 时返回 None。"""
    try:
        from PIL import Image
    except ImportError:
        return None
    img = Image.open(path).convert("RGBA")
    return np.asarray(img, dtype=np.uint8).reshape(-1, 4)


# ---------------------------------------------------------------------------
# 导出数据集目录（四件套）
# ---------------------------------------------------------------------------

def md5_file(path: Path) -> str:
    return hashlib.md5(Path(path).read_bytes()).hexdigest()


def export_dataset(words: np.ndarray, col: np.ndarray, frame: Frame, template_meta: dict,
                   out_dir: Path, generator: str, extra_meta: dict | None = None) -> dict:
    """把一份 (words, collision) 写成 TargetSVLoader.import_dataset 能吃的目录：路径键是目录内相对文件名。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if words.size != frame.voxel_count or col.size != frame.voxel_count:
        raise ValueError("缓冲长度与框架不符")
    words = np.ascontiguousarray(words.astype("<u4"))
    col = np.ascontiguousarray(col.astype(np.uint8))
    (out_dir / VISUAL_NAME).write_bytes(words.tobytes())
    (out_dir / COLLISION_NAME).write_bytes(col.tobytes())
    write_png_rgba(out_dir / PREVIEW_NAME, make_preview_rgba(words, col, frame),
                   frame.texture_size, frame.texture_size)
    _, _, _, cx = unpack_words(words)
    meta = dict(template_meta)
    meta["generator"] = generator
    meta["visual_path"] = VISUAL_NAME
    meta["collision_path"] = COLLISION_NAME
    meta["preview_path"] = PREVIEW_NAME
    meta["non_empty_voxel_count"] = int(occupancy(cx, col).sum())
    meta["triangle_count"] = 0
    meta["source_fbx"] = ""
    if extra_meta:
        meta.update(extra_meta)
    for k in FRAME_KEYS:
        meta[k] = template_meta[k]  # 框架照抄模板，禁止改
    (out_dir / META_NAME).write_text(json.dumps(meta, ensure_ascii=False, indent="\t") + "\n", encoding="utf-8")
    return {name: md5_file(out_dir / name) for name in (VISUAL_NAME, COLLISION_NAME, PREVIEW_NAME, META_NAME)}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_palette(args) -> int:
    json_path = Path(args.dir) / META_NAME
    meta = load_meta(json_path)
    frame, words, col = read_buffers(meta, json_path)
    pal = Palette.from_buffers(words, col)
    ids, fallback = classify(words, col)
    print("frame ts=%d slices=%d voxels=%d occupied=%d palette_entries=%d digest=%s" % (
        frame.texture_size, frame.slice_count, frame.voxel_count,
        int(occupancy(unpack_words(words)[3], col).sum()), len(pal.entries), pal.digest()))
    for k, name in enumerate(CLASS_NAMES):
        print("  class %d %-9s n=%d" % (k, name, int((ids == k).sum())))
    print("  fallback (nearest-rule) voxels: %d" % int(fallback.sum()))
    for row, n in list(zip(pal.entries, pal.counts))[:args.top]:
        print("  #%02x%02x%02x cx=%3d col=%3d n=%d" % (row[0], row[1], row[2], row[3], row[4], n))
    return 0


def cmd_roundtrip(args) -> int:
    json_path = Path(args.dir) / META_NAME
    meta = load_meta(json_path)
    frame, words, col = read_buffers(meta, json_path)
    paths = dataset_buffer_paths(meta, json_path)
    out_root = Path(args.out)
    out_root.mkdir(parents=True, exist_ok=True)
    report = {"dir": str(Path(args.dir)), "texture_size": frame.texture_size, "slice_count": frame.slice_count,
              "source_paths": {k: str(v) for k, v in paths.items()},
              "source_md5": {VISUAL_NAME: md5_file(paths["visual_path"]),
                             COLLISION_NAME: md5_file(paths["collision_path"])}}
    failures = []

    # 1. 灰岩字节判据：任取一个 rock 体素，落盘四字节必须是 [255, 84, 84, 84]
    r, g, b, cx = unpack_words(words)
    rock = (r == 0x54) & (g == 0x54) & (b == 0x54) & (cx == 255) & (col == 255)
    if not rock.any():
        failures.append("no rock voxel found")
    else:
        idx = int(np.flatnonzero(rock)[0])
        raw = np.fromfile(paths["visual_path"], dtype=np.uint8)[idx * 4: idx * 4 + 4].tolist()
        report["grey_voxel_bytes"] = raw
        if raw != GREY_VOXEL_BYTES:
            failures.append("grey voxel bytes %s != %s" % (raw, GREY_VOXEL_BYTES))

    # 2. palette 层往返：逐字节相等
    pal = Palette.from_buffers(words, col)
    ids = pal.encode(words, col)
    w2, c2 = pal.decode(ids)
    pal_equal = bool(np.array_equal(w2.astype("<u4"), words.astype("<u4")) and np.array_equal(c2, col))
    report["palette"] = {"entries": int(len(pal.entries)), "digest": pal.digest(), "roundtrip_byte_equal": pal_equal}
    if not pal_equal:
        failures.append("palette roundtrip not byte-equal")

    # 3. class 层往返：只允许 veg_solid 的 rgb 变化，complexity / collision 逐格相等
    cids, fallback = classify(words, col)
    w3, c3 = decode_classes(cids)
    r3, g3, b3, cx3 = unpack_words(w3)
    rgb_diff = (r3 != r) | (g3 != g) | (b3 != b)
    cx_diff = cx3 != cx
    col_diff = c3 != col
    per_class = {}
    for k, name in enumerate(CLASS_NAMES):
        m = cids == k
        per_class[name] = {"count": int(m.sum()), "rgb_changed": int((rgb_diff & m).sum()),
                           "complexity_changed": int((cx_diff & m).sum()), "collision_changed": int((col_diff & m).sum())}
    report["classes"] = {"per_class": per_class, "fallback_voxels": int(fallback.sum()),
                         "rgb_changed_outside_veg_solid": int((rgb_diff & (cids != 4)).sum()),
                         "complexity_or_collision_changed": int((cx_diff | col_diff).sum())}
    if report["classes"]["rgb_changed_outside_veg_solid"] or report["classes"]["complexity_or_collision_changed"]:
        failures.append("class roundtrip changed something other than veg_solid rgb")

    # 4. 经 export 写回磁盘再比 md5（palette 路径必须与源文件同 md5；json 的九个键齐全且框架自洽）
    out_dir = out_root / "roundtrip_palette"
    md5s = export_dataset(w2, c2, frame, meta, out_dir, generator="tsv_codec roundtrip palette")
    report["export_palette_md5"] = md5s
    report["export_visual_matches_source"] = md5s[VISUAL_NAME] == report["source_md5"][VISUAL_NAME]
    report["export_collision_matches_source"] = md5s[COLLISION_NAME] == report["source_md5"][COLLISION_NAME]
    if not (report["export_visual_matches_source"] and report["export_collision_matches_source"]):
        failures.append("exported buffers md5 differ from source")
    exported_meta = load_meta(out_dir / META_NAME)
    missing = [k for k in FRAME_KEYS + PATH_KEYS if k not in exported_meta]
    if missing:
        failures.append("exported json missing keys %s" % missing)
    Frame(exported_meta)

    # 5. preview 软对照：与磁盘 png 逐像素比（导入器用的是量化前的浮点色，允许 ±1）
    png_on_disk = read_png_rgba(paths["preview_path"])
    if png_on_disk is None:
        report["preview_compare"] = "skipped (PIL unavailable)"
    else:
        mine = np.frombuffer(make_preview_rgba(words, col, frame), dtype=np.uint8).reshape(-1, 4)
        if mine.shape != png_on_disk.shape:
            report["preview_compare"] = "shape mismatch %s vs %s" % (mine.shape, png_on_disk.shape)
        else:
            d = np.abs(mine.astype(np.int16) - png_on_disk.astype(np.int16))
            report["preview_compare"] = {"max_abs_diff": int(d.max()),
                                         "pixels_diff_gt1": int((d.max(axis=1) > 1).sum()),
                                         "pixels_total": int(d.shape[0])}

    # 6. 类层的数据集也导出一份（G1 / G2 的产物走的就是这条路），palette 落盘供复用
    md5c = export_dataset(w3, c3, frame, meta, out_root / "roundtrip_classes", generator="tsv_codec roundtrip classes")
    report["export_classes_md5"] = md5c
    (out_root / "palette.json").write_text(json.dumps(pal.to_json(), indent=1), encoding="utf-8")

    report["failures"] = failures
    report["ok"] = not failures
    (out_root / "roundtrip_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0 if not failures else 1


def cmd_export(args) -> int:
    template = load_meta(Path(args.template))
    frame = Frame(template)
    ids = np.load(args.classes)
    if ids.shape != frame.shape and ids.size != frame.voxel_count:
        raise SystemExit("classes 形状 %s 与框架 %s 不符" % (ids.shape, frame.shape))
    ids = ids.reshape(-1).astype(np.int8)
    if ids.min() < 0 or ids.max() >= len(CLASS_NAMES):
        raise SystemExit("类 id 越界")
    words, col = decode_classes(ids)
    extra = json.loads(args.extra) if args.extra else None
    md5s = export_dataset(words, col, frame, template, Path(args.out), args.generator, extra)
    print(json.dumps({"out": str(args.out), "md5": md5s,
                      "non_empty": int(occupancy(unpack_words(words)[3], col).sum())}, indent=1))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("roundtrip")
    p.add_argument("--dir", default=str(REPO_ROOT / "assets" / "target_sv"))
    p.add_argument("--out", default=str(REPO_ROOT / "_runs" / "targetsv_gen" / "g0"))
    p.set_defaults(fn=cmd_roundtrip)
    p = sub.add_parser("palette")
    p.add_argument("--dir", default=str(REPO_ROOT / "assets" / "target_sv"))
    p.add_argument("--top", type=int, default=12)
    p.set_defaults(fn=cmd_palette)
    p = sub.add_parser("export")
    p.add_argument("--classes", required=True)
    p.add_argument("--template", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--generator", required=True)
    p.add_argument("--extra", default=None, help="额外写进 json 的键值，JSON 字符串")
    p.set_defaults(fn=cmd_export)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
