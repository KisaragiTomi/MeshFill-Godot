@tool
extends MeshInstance3D
## TargetSV 评估场景的地形：按当前 TargetSV 元数据记录的高度图（`source_height`）重建地形网格，
## 让被测画布显示并放置在它自己的地形上。
##
## 只挂在 scenes/targetsv-eval/targetsv-eval.tscn 的 DemoSetup/Terrain 上；该场景继承
## placement-score-3d，只覆盖本节点。placement-score-3d 本身不变，仍是固定的样本地形。
##
## ⚠ 重建必须发生在 _enter_tree。Godot 先对整棵子树做完 enter_tree 再逐个 _ready，而 SPA 在
## _ready → initialize_runtime 里经 TerrainInitializer.terrain_height_field_from_mesh 从本节点的
## 网格反算高度场：地形碰撞底噪与地形相对 TargetSV 的世界 Y 都来自它。放到 _ready 里做，
## SPA 若在树里排在前面就会读到旧网格。
##
## 网格拓扑沿用基准网格（样本地形），只替换顶点高度并重算法线。顶点到像素的映射与
## terrain_height_field_from_mesh 互逆：px = round((x / capture + 0.5) * (res - 1))，pz 同理，
## 高度 = png[pz][px] * max_height，即 PNG 行号 = 缓冲 z，与 TargetSVFbxImportService 同口径。
##
## 生成的网格不落盘：编辑器保存前换回基准网格、保存后再换回来，.tscn 里只有对基准网格的引用。
## 换画布后要重开场景（评估闭环每次都是全新编辑器），本节点不监听 TargetSV 的重导入。

const TargetSVLoaderScript := preload("res://scripts/target_sv_loader.gd")
const TerrainConfigScript := preload("res://scripts/terrain_config.gd")

@export var reference_mesh: Mesh                              # 基准网格（样本地形）：提供拓扑，也是回退
@export var max_height := TerrainConfigScript.MAX_HEIGHT      # 高度图 1.0 对应的世界高度，与烘焙口径一致

var _built_key := ""                  # 已建网格对应的「高度图路径 | 修改时间」
var _built_mesh: ArrayMesh = null     # 由高度图生成的网格；回退时为 null
var _report: Dictionary = {}          # 最近一次重建的结果，经 terrain_report() 读出


func _enter_tree() -> void:
	rebuild_from_target_sv()


func _notification(what: int) -> void:
	if what == NOTIFICATION_EDITOR_PRE_SAVE:
		if reference_mesh != null:
			mesh = reference_mesh
	elif what == NOTIFICATION_EDITOR_POST_SAVE:
		if _built_mesh != null:
			mesh = _built_mesh


## 读当前 TargetSV 元数据的 `source_height` 并重建地形；同一高度图只建一次。
func rebuild_from_target_sv() -> Dictionary:
	TargetSVLoaderScript.ensure_fresh()
	var meta: Dictionary = TargetSVLoaderScript.metadata()
	return rebuild_from_height_map(str(meta.get("source_height", "")))


## 按指定高度图重建；路径为空或文件不存在时回退到基准网格并在报告里写明原因。
func rebuild_from_height_map(res_path: String) -> Dictionary:
	if reference_mesh == null and _built_mesh == null and mesh != null:
		reference_mesh = mesh
	if reference_mesh == null:
		return _finish({"ok": false, "reason": "no_reference_mesh", "source": res_path})
	if res_path.is_empty():
		return _fallback("targetsv_has_no_source_height", res_path)
	var abs_path := ProjectSettings.globalize_path(res_path)
	if not FileAccess.file_exists(abs_path):
		return _fallback("height_map_missing", res_path)
	var key := "%s|%d" % [res_path, FileAccess.get_modified_time(abs_path)]
	if key == _built_key and _built_mesh != null:
		mesh = _built_mesh
		return _report

	var started := Time.get_ticks_usec()
	var heights := _load_height_map(abs_path)
	if heights.is_empty():
		return _fallback("height_map_unreadable", res_path)
	var res := _resolution()
	var capture := _capture_size()
	var built := ArrayMesh.new()
	var height_min := INF
	var height_max := -INF
	var vertex_total := 0
	var normal_sign_used := 0
	for surface in range(reference_mesh.get_surface_count()):
		var arrays := reference_mesh.surface_get_arrays(surface)
		var reference_vertices: PackedVector3Array = arrays[Mesh.ARRAY_VERTEX]
		var vertices := reference_vertices.duplicate()
		for i in range(vertices.size()):
			var v := vertices[i]
			var h := heights[_pixel_index(v, capture, res)]
			vertices[i] = Vector3(v.x, h, v.z)
			height_min = minf(height_min, h)
			height_max = maxf(height_max, h)
		vertex_total += vertices.size()
		# 法线方向跟随基准网格自带法线的约定，不能按「多数朝上」猜：地形材质关了背面剔除，
		# Godot 会把背向相机的面法线取反；基准网格从上方看是背面，存的法线本来就朝下。
		normal_sign_used = _normal_sign(reference_vertices, arrays[Mesh.ARRAY_INDEX], arrays[Mesh.ARRAY_NORMAL])
		arrays[Mesh.ARRAY_VERTEX] = vertices
		arrays[Mesh.ARRAY_NORMAL] = _compute_normals(vertices, arrays[Mesh.ARRAY_INDEX], normal_sign_used)
		arrays[Mesh.ARRAY_TANGENT] = null
		built.add_surface_from_arrays(Mesh.PRIMITIVE_TRIANGLES, arrays)
		var material := reference_mesh.surface_get_material(surface)
		if material != null:
			built.surface_set_material(surface, material)

	_built_mesh = built
	_built_key = key
	mesh = built
	return _finish({
		"ok": true,
		"reason": "rebuilt_from_height_map",
		"source": res_path,
		"fallback": false,
		"resolution": res,
		"vertex_count": vertex_total,
		"height_min": height_min,
		"height_max": height_max,
		"normal_sign": normal_sign_used,     # +1 / -1 = 相对叉积方向的约定（取自基准网格），0 = 基准无法线、按多数朝上
		"build_ms": float(Time.get_ticks_usec() - started) / 1000.0,
	})


## 最近一次重建的来源与统计（供编辑器桥读取）。
func terrain_report() -> Dictionary:
	var out := _report.duplicate()
	out["mesh_is_reference"] = mesh == reference_mesh
	return out


## 朝向自检：用给定高度图按「PNG 行号 = 网格 z」与「z 翻转」两种口径算顶点高度，
## 各自与基准网格的顶点高度比较。以样本高度图调用时，正确的口径误差应在 8 bit 量化级别内。
func compare_with_reference(res_path: String) -> Dictionary:
	if reference_mesh == null:
		return {"ok": false, "reason": "no_reference_mesh"}
	var heights := _load_height_map(ProjectSettings.globalize_path(res_path))
	if heights.is_empty():
		return {"ok": false, "reason": "height_map_unreadable", "source": res_path}
	var res := _resolution()
	var capture := _capture_size()
	var direct_sum := 0.0
	var direct_max := 0.0
	var flipped_sum := 0.0
	var flipped_max := 0.0
	var count := 0
	for surface in range(reference_mesh.get_surface_count()):
		var vertices: PackedVector3Array = reference_mesh.surface_get_arrays(surface)[Mesh.ARRAY_VERTEX]
		for v in vertices:
			var idx := _pixel_index(v, capture, res)
			var px := idx % res
			@warning_ignore("integer_division")
			var pz := idx / res
			var d := absf(heights[idx] - v.y)
			var f := absf(heights[(res - 1 - pz) * res + px] - v.y)
			direct_sum += d
			flipped_sum += f
			direct_max = maxf(direct_max, d)
			flipped_max = maxf(flipped_max, f)
			count += 1
	return {
		"ok": true,
		"source": res_path,
		"vertices": count,
		"direct_mean_abs": direct_sum / maxf(float(count), 1.0),
		"direct_max_abs": direct_max,
		"flipped_z_mean_abs": flipped_sum / maxf(float(count), 1.0),
		"flipped_z_max_abs": flipped_max,
		"quantization_step": max_height / 255.0,
	}


func _fallback(reason: String, res_path: String) -> Dictionary:
	_built_mesh = null
	_built_key = ""
	mesh = reference_mesh
	push_warning("[TargetSVEvalTerrain] 地形回退到基准网格：%s（source_height=%s）" % [reason, res_path])
	return _finish({"ok": true, "reason": reason, "source": res_path, "fallback": true})


func _finish(report: Dictionary) -> Dictionary:
	_report = report
	return report


func _resolution() -> int:
	return int(get_meta("terrain_resolution", TerrainConfigScript.TEXTURE_SIZE))


func _capture_size() -> float:
	return float(get_meta("terrain_capture_size", TerrainConfigScript.CAPTURE_SIZE))


static func _pixel_index(v: Vector3, capture: float, res: int) -> int:
	var px := clampi(int(round((v.x / maxf(capture, 0.0001) + 0.5) * float(res - 1))), 0, res - 1)
	var pz := clampi(int(round((v.z / maxf(capture, 0.0001) + 0.5) * float(res - 1))), 0, res - 1)
	return pz * res + px


## 读高度图为 res × res 的世界高度（行主序，行号 = z）。尺寸不符时双线性缩放到网格分辨率。
## 走绝对路径读原始 PNG：变体高度图在 gitignore 的暂存区，不能依赖编辑器已完成导入。
func _load_height_map(abs_path: String) -> PackedFloat32Array:
	var image := Image.load_from_file(abs_path)
	if image == null or image.is_empty():
		return PackedFloat32Array()
	var res := _resolution()
	image.convert(Image.FORMAT_L8)
	if image.get_width() != res or image.get_height() != res:
		image.resize(res, res, Image.INTERPOLATE_BILINEAR)
	var data := image.get_data()
	var heights := PackedFloat32Array()
	heights.resize(res * res)
	var unit := max_height / 255.0
	for i in range(res * res):
		heights[i] = float(data[i]) * unit
	return heights


## 顶点法线 = 相邻三角面叉积之和，再乘 direction（+1 / -1，来自基准网格的约定）后归一化。
## direction 为 0（基准网格没存法线）时退回「按多数朝上统一方向」。
static func _compute_normals(vertices: PackedVector3Array, indices: Variant, direction: int) -> PackedVector3Array:
	var normals := _accumulate_face_normals(vertices, indices)
	var upward := 0
	for i in range(normals.size()):
		var n := normals[i] * float(direction if direction != 0 else 1)
		normals[i] = n.normalized() if n.length_squared() > 0.0 else Vector3.UP
		if normals[i].y >= 0.0:
			upward += 1
	if direction == 0 and upward * 2 < normals.size():
		for i in range(normals.size()):
			normals[i] = -normals[i]
	return normals


## 基准网格自带法线相对叉积方向的约定：多数同向为 +1，多数反向为 -1，没有法线为 0。
static func _normal_sign(reference_vertices: PackedVector3Array, indices: Variant, reference_normals: Variant) -> int:
	if not (reference_normals is PackedVector3Array) or (reference_normals as PackedVector3Array).size() != reference_vertices.size():
		return 0
	var stored := reference_normals as PackedVector3Array
	var computed := _accumulate_face_normals(reference_vertices, indices)
	var agree := 0
	var counted := 0
	for i in range(computed.size()):
		if computed[i].length_squared() == 0.0:
			continue
		counted += 1
		if computed[i].dot(stored[i]) > 0.0:
			agree += 1
	return 1 if agree * 2 >= counted else -1


static func _accumulate_face_normals(vertices: PackedVector3Array, indices: Variant) -> PackedVector3Array:
	var normals := PackedVector3Array()
	normals.resize(vertices.size())
	var tri_indices := PackedInt32Array()
	if indices is PackedInt32Array and (indices as PackedInt32Array).size() >= 3:
		tri_indices = indices
	else:
		tri_indices.resize(vertices.size() - vertices.size() % 3)
		for i in range(tri_indices.size()):
			tri_indices[i] = i
	for t in range(0, tri_indices.size() - 2, 3):
		var a := tri_indices[t]
		var b := tri_indices[t + 1]
		var c := tri_indices[t + 2]
		var n := (vertices[b] - vertices[a]).cross(vertices[c] - vertices[a])
		normals[a] += n
		normals[b] += n
		normals[c] += n
	return normals
