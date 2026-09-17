#!/usr/bin/env python
r"""把一个生成的数据集目录切换进 assets/target_sv/，或从备份还原（G3 闭环的磁盘侧）。

镜像 TargetSVLoader.import_dataset 的校验：九个键齐全、voxel_count = ts²×slices、两个缓冲字节数
吻合；然后把四个文件按规范文件名复制进 assets/target_sv/，json 的三个路径键改写成 res:// 规范路径
（与 loader 落地后的写法一致）。覆盖前先把当前四件套备份到 _runs/targetsv_gen/backup/<时间戳>/。
FBX 源文件不动。编辑器侧之后按 CLAUDE.md 的方式全新启动，让 TargetSVLoader 重新读盘。

用法：
  python tools/targetsv_gen/switch_dataset.py <数据集目录或 json>
  python tools/targetsv_gen/switch_dataset.py --restore [_runs/targetsv_gen/baseline]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tsv_codec as C  # noqa: E402

SHARED_DIR = C.REPO_ROOT / "assets" / "target_sv"
BACKUP_ROOT = C.REPO_ROOT / "_runs" / "targetsv_gen" / "backup"
FOUR = [C.META_NAME, C.VISUAL_NAME, C.COLLISION_NAME, C.PREVIEW_NAME]


def validate(json_path: Path) -> tuple[dict, C.Frame, dict]:
    meta = C.load_meta(json_path)
    frame = C.Frame(meta)  # 九个键 + voxel_count 自洽
    paths = C.dataset_buffer_paths(meta, json_path)
    expected = {"visual_path": frame.voxel_count * 4, "collision_path": frame.voxel_count, "preview_path": -1}
    for key, want in expected.items():
        p = paths[key]
        if not p.exists():
            raise SystemExit("source_buffer_missing: %s -> %s" % (key, p))
        if want >= 0 and p.stat().st_size != want:
            raise SystemExit("source_buffer_size_mismatch: %s %d != %d" % (p, p.stat().st_size, want))
    return meta, frame, paths


def backup_current(tag: str) -> Path:
    dst = BACKUP_ROOT / ("%s_%s" % (dt.datetime.now().strftime("%Y%m%d_%H%M%S"), tag))
    dst.mkdir(parents=True, exist_ok=True)
    for name in FOUR:
        src = SHARED_DIR / name
        if src.exists():
            shutil.copy2(src, dst / name)
    (dst / "MD5SUMS").write_text("".join("%s  %s\n" % (C.md5_file(dst / n), n) for n in FOUR if (dst / n).exists()), encoding="utf-8")
    return dst


def install(json_path: Path) -> dict:
    meta, frame, paths = validate(json_path)
    backup = backup_current("before_switch")
    out = {}
    for key, name in (("visual_path", C.VISUAL_NAME), ("collision_path", C.COLLISION_NAME), ("preview_path", C.PREVIEW_NAME)):
        shutil.copy2(paths[key], SHARED_DIR / name)
        meta[key] = "res://assets/target_sv/" + name
        out[name] = C.md5_file(SHARED_DIR / name)
    (SHARED_DIR / C.META_NAME).write_text(json.dumps(meta, ensure_ascii=False, indent="\t") + "\n", encoding="utf-8")
    out[C.META_NAME] = C.md5_file(SHARED_DIR / C.META_NAME)
    return {"installed_from": str(json_path), "backup": str(backup), "md5": out,
            "generator": meta.get("generator"), "non_empty_voxel_count": meta.get("non_empty_voxel_count")}


def restore(src_dir: Path) -> dict:
    for name in FOUR:
        if not (src_dir / name).exists():
            raise SystemExit("restore source missing %s" % (src_dir / name))
    backup = backup_current("before_restore")
    for name in FOUR:
        shutil.copy2(src_dir / name, SHARED_DIR / name)
    return {"restored_from": str(src_dir), "backup": str(backup),
            "md5": {n: C.md5_file(SHARED_DIR / n) for n in FOUR}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dataset", nargs="?", help="数据集目录或其 json")
    ap.add_argument("--restore", nargs="?", const=str(C.REPO_ROOT / "_runs" / "targetsv_gen" / "baseline"), default=None)
    args = ap.parse_args(argv)
    if args.restore:
        result = restore(Path(args.restore))
    else:
        if not args.dataset:
            ap.error("需要数据集路径或 --restore")
        p = Path(args.dataset)
        result = install(p if p.suffix == ".json" else p / C.META_NAME)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
