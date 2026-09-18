#!/usr/bin/env python
r"""用 hython 批量从 H_TargetSceneVoxel.hip 导出 TargetSV 变体 FBX（数据扩充，已授权）。

hip 的结构（2026-09-17 体检）：地形来自 `attribfrommap2` 读 scene_height_0_1.png，岩体是
`file1`（geo/cliff_01.FBX）拷到 `scatter3` 的散布点上再经 `pointsfromvolume1` 体积采样，树 / 草是
`scatter1` / `scatter2` 的密度散布；`rop_fbx1` 导出 `attribwrangle7` 的输出。三个 scatter 的 seed
现值都是 0，`npts` 分别 291 / 74438 / 100。

⚠ 只换 scatter 种子不产生新样本（与样本逐格一致率 0.98）：岩体主体由地形陡坡决定。正式用法是
`--terrain`（换成 gen_terrains.py 写的 height_<name>.png）加 `--regions`（重摆四个树草区域球），
导入时用同一张变体高度图减地形。

每份变体写到 `assets/target_sv/samples/<name>/targetsv_<name>.fbx`（gitignore 的暂存区，必须在
res:// 下，编辑器启动扫描时才会导入它），并更新 manifest.json 的该条目（种子、npts、hip 哈希、
导出耗时、所用高度图）；gen_terrains.py 写的 `terrain` 溯源字典保持不动。

用法：
  python tools/targetsv_gen/export_samples.py --seeds 1-8 --terrain --regions
  python tools/targetsv_gen/export_samples.py --seeds 9,10 --terrain --regions --rocks 60-140
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HIP = REPO_ROOT / "H_TargetSceneVoxel.hip"
STAGING = REPO_ROOT / "assets" / "target_sv" / "samples"
HYTHON_CANDIDATES = sorted((Path("C:/Program Files/Side Effects Software")).glob("Houdini */bin/hython.exe"))


def parse_seeds(spec: str) -> list[int]:
    out = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-")
            out.extend(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


def parse_range(spec: str | None) -> tuple[int, int] | None:
    if not spec:
        return None
    a, b = spec.split("-")
    return int(a), int(b)


HYTHON_SCRIPT = r'''
import hou, json, os, sys, time, random
jobs = json.loads(sys.argv[1])
hou.hipFile.load(jobs["hip"], suppress_save_prompt=True, ignore_load_warnings=True)
g = hou.node("/obj/geo1")
rop = g.node("rop_fbx1")
results = []
amap = g.node("attribfrommap2")
default_map = amap.parm("filename").eval()
for job in jobs["variants"]:
    # 地形：有变体高度图就换上（岩体主体由地形陡坡决定，换地形才有新布局）
    amap.parm("filename").set(job.get("terrain_png") or default_map)
    amap.parm("reload").pressButton()
    # 树 / 草区域：四个手摆球的中心随种子重摆（网格 1024 m 以原点为中心）
    if job.get("regions"):
        rr = random.Random(job["seed"] * 7919 + 3)
        for node in ("transform1", "transform2", "transform3", "transform4"):
            g.node(node).parm("tx").set(rr.uniform(-440.0, 440.0))
            g.node(node).parm("tz").set(rr.uniform(-440.0, 440.0))
    for node, seed in (("scatter1", job["seed"]), ("scatter2", job["seed"]), ("scatter3", job["seed"])):
        g.node(node).parm("seed").set(seed)
    if job.get("jitter"):
        g.node("pointsfromvolume1").parm("jitterseed").set(job["seed"])
    for node, key in (("scatter1", "trees"), ("scatter2", "grass"), ("scatter3", "rocks")):
        if job.get(key) is not None:
            g.node(node).parm("npts").set(int(job[key]))
    os.makedirs(os.path.dirname(job["out"]), exist_ok=True)
    rop.parm("sopoutput").set(job["out"])
    t0 = time.time()
    rop.render()
    results.append({"name": job["name"], "seconds": round(time.time() - t0, 2),
                    "bytes": os.path.getsize(job["out"]) if os.path.exists(job["out"]) else -1})
    print("exported", job["name"], results[-1])
print("RESULTS_JSON " + json.dumps(results))
'''


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", required=True, help="如 1-8 或 1,3,5")
    ap.add_argument("--rocks", default=None, help="scatter3 npts 随机范围，如 60-140；缺省用 hip 现值 100")
    ap.add_argument("--trees", default=None, help="scatter1 npts 随机范围；缺省 291")
    ap.add_argument("--grass", default=None, help="scatter2 npts 随机范围；缺省 74438")
    ap.add_argument("--jitter", action="store_true", help="pointsfromvolume1.jitterseed 也跟种子")
    ap.add_argument("--terrain", action="store_true", help="用 gen_terrains.py 写在暂存区的 height_<name>.png 换地形")
    ap.add_argument("--regions", action="store_true", help="树 / 草区域球的中心随种子重摆")
    ap.add_argument("--hython", default=str(HYTHON_CANDIDATES[-1]) if HYTHON_CANDIDATES else None)
    ap.add_argument("--staging", default=str(STAGING))
    args = ap.parse_args(argv)
    if not args.hython or not Path(args.hython).exists():
        raise SystemExit("hython not found; pass --hython")
    import random
    variants = []
    for seed in parse_seeds(args.seeds):
        rng = random.Random(seed * 1000003 + 7)
        name = "seed%d" % seed
        job = {"name": name, "seed": seed, "jitter": args.jitter, "regions": args.regions,
               "out": str(Path(args.staging) / name / ("targetsv_%s.fbx" % name)).replace("\\", "/")}
        terrain_png = Path(args.staging) / name / ("height_%s.png" % name)
        if args.terrain:
            if not terrain_png.exists():
                raise SystemExit("--terrain 但缺少 %s（先跑 gen_terrains.py）" % terrain_png)
            job["terrain_png"] = str(terrain_png).replace("\\", "/")   # 键名不能叫 terrain：manifest 里 terrain 是 gen_terrains 写的地形溯源字典，会被覆盖
        for key, spec in (("rocks", args.rocks), ("trees", args.trees), ("grass", args.grass)):
            r = parse_range(spec)
            job[key] = rng.randint(*r) if r else None
        variants.append(job)
    payload = json.dumps({"hip": str(HIP).replace("\\", "/"), "variants": variants})
    t0 = time.time()
    proc = subprocess.run([args.hython, "-c", HYTHON_SCRIPT, payload], capture_output=True, text=True)
    sys.stdout.write(proc.stdout[-4000:])
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr[-4000:])
        raise SystemExit("hython failed (%d)" % proc.returncode)
    results = {}
    for line in proc.stdout.splitlines():
        if line.startswith("RESULTS_JSON "):
            results = {r["name"]: r for r in json.loads(line[len("RESULTS_JSON "):])}
    manifest_path = Path(args.staging) / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {"samples": {}}
    hip_hash = hashlib.md5(HIP.read_bytes()).hexdigest()[:12]
    for job in variants:
        entry = manifest["samples"].setdefault(job["name"], {})
        entry.update({**job, "hip_md5": hip_hash, "export": results.get(job["name"]),
                      "height_texture": ("res://assets/target_sv/samples/%s/height_%s.png" % (job["name"], job["name"]))
                      if job.get("terrain_png") else "res://assets/target_sv/scene_height_0_1.png"})
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"variants": len(variants), "seconds": round(time.time() - t0, 1), "manifest": str(manifest_path)}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
