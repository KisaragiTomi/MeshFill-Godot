# TargetSV 生成计划：阶段一，无监督无约束生成

本文回答「怎么生成 `TargetSV`」。阶段一只做**无监督、无条件**的生成：从现有画布学出它的分布，
采样出同一框架的新画布，写成 `TargetSVLoader` 能直接读的四个文件，再用编辑器闭环验收。地形
条件、笔刷局部编辑、`SceneSV → TargetSV` 退化算子与置信通道都是后续阶段，本文只给它们预留
接口。定位承接 [`voxel-asset-matching-scaling-plan.md`](voxel-asset-matching-scaling-plan.md)
的「`TargetSV` 的定位：条件而非目标」一节；画布契约见
[`doc/target-scene-voxel-projection.md`](doc/target-scene-voxel-projection.md) 与
[`doc/target-sv-point-cloud-conversion.md`](doc/target-sv-point-cloud-conversion.md)。本文是
plan 文档，按既有惯例存仓库根目录。

## 结论

- **画布是地形相对带里的自由 3D 体**：工作区当前的 `TargetSV`（2026-08-25 由
  `H_TargetSceneVoxel.hip` 经 `pointsfromvolume` 体积采样重导，尚未提交）是实心岩体加分层
  植被——岩体从地表一路填到带底、内部多孔、有悬挑与封闭空腔。生成器要学的是 3D 体的局部
  统计，不是一张带高度的布局图。没变的只有**框架**：`256×256×24`、Y 自地形表面起算、地表恒
  在 slice 12。
- **推荐表示**：五通道画布编码成 K=5 类的离散场，张量 `(K, 24, 256, 256)`；主线是 **3D UNet
  加切片坐标通道**——XZ 与 Y 上都平移等变以学体的局部结构，坐标通道补回「地表在 12、树冠在
  14–19」这类绝对位置。「Y 作通道的 2D 图」降为便宜的消融变体。
- **推荐路线**：G0 编解码与体检 → G1 无训练 3D patch 最近邻基线（先跑通闭环）→ G2 3D 扩散
  模型 → G3 编辑器闭环验收。全部离线 Python（本机 `torch 2.7.0+cu128`、RTX 5070 12 GB 足够），
  不启动任何 Godot 运行时；行为验收只走 `-e` 编辑器 + 桥。
- **数据处境是单样本**：只有一张 `256×256×24` 画布。单样本生成靠 XZ 裁剪 + 八重二面体对称；
  `H_TargetSceneVoxel.hip` 换种子多导几份是唯一能改变这个处境的杠杆。用户已授权按该 hip 与类似的
  地形生成机制批量产样本（见「后续阶段」的数据扩充行）：多样本是正式路线而非备选，但不是 G0–G1
  的前提。
- **与「先验」的关系**：无条件画布采样器就是一个**画布层面的先验**——空画布时先采一张再照常
  放置，即满足「空画布应出默认填充」；它与扩展方案里的打分层先验（S0+）互补，不互相替代。
- **与 SPADE 的关系**：画布的 K 类 one-hot 场就是 SPADE 的分割图；`TargetSV` 对执行器是条件图、
  对本文是输出图，整体等于 Semantic Bottleneck GAN 把第二段换成非学习执行器。对照与可搬项见
  「与 SPADE 的对照」。

## 定位：与 ControlNet 式分工的关系

| ControlNet 里的角色 | 本仓对应物 | 阶段一 | 后续阶段 |
| --- | --- | --- | --- |
| 基础生成器（先验） | 执行器（粗筛 → 细筛 → NMS → stamp） | 不动 | S0+ 打分层先验另行落地 |
| 条件图 | `TargetSV` / `TargetSV_B` | **本文的生成对象** | 同 |
| 注释器（从别处产条件图） | Houdini 体积采样、`BrushSV` | 新增：从噪声采样画布 | 从地形 / 笔刷 / 已有场景产画布 |
| 控制强度 | 无 | 无关 | 条件 dropout 训练后的 CFG 尺度 |

执行器那边不按「先基础模型再 ControlNet」的顺序（原因见扩展方案），但**画布生成器这边恰好
该按这个顺序**：无条件模型就是基础模型；条件从输入拼接进网络并按比例 dropout，同一套权重
既能无条件采样也能条件采样，CFG 尺度就是缺的那只「控制强度」旋钮。所以阶段一的无条件模型
不是练手作，它是阶段二直接续训的底座。

## 与 SPADE 的对照：参考输入与 `TargetSV` 的角色

SPADE（Park 等，CVPR 2019）有三路输入：逐像素 one-hot 的语义分割图是空间条件，一张可选的
参考照片经编码器变成全局风格向量，再加噪声；输出是 RGB 图。本文把画布编成 K 类 one-hot 3D 场
（见「表示」一节），数据结构上就是 SPADE 的分割图，所以对照是精确的，不是比喻。最贴近的亲戚
不是 SPADE 本身，而是 Semantic Bottleneck GAN：先无条件生成分割图，再用 SPADE 把它画成图；
本仓把第二段换成了非学习的执行器。

### 角色映射

| SPADE 的角色 | SPADE 里 | 画布生成器（阶段一 / 二） | 执行器（扩展方案 B） |
| --- | --- | --- | --- |
| 空间条件 | 分割图 one-hot，每层注入 | 阶段一无；阶段二地形高度 / 坡度 / 曲率沿 Y 广播 | `TargetSV_B` 五通道 |
| 参考输入 | 参考照片经编码器出全局风格向量，KL 正则；测试时可采样也可编码 | 无独立入口：单样本画布既是训练集又是唯一范例，G1 的 patch 最近邻是纯范例驱动 | 无：风格由资产库与评分配置决定；扩展方案讨论过的评分侧风格通道就是这个空位 |
| 噪声 | 随机向量 `z` | 扩散的噪声体 | 无；只有无序 atomicAdd 带来的不受控随机 |
| 输出 | RGB 像素 | K 类离散 3D 场，即 `TargetSV` | 资产实例与 `SceneSV` |
| 条件注入 | 归一化后逐像素 γ / β 调制，条件本身不经过归一化 | 输入拼接 + 条件 dropout + CFG | 锚点塔输入位（局部 MLP，无跨空间归一化） |
| 训练对 | 分割图与照片成对；Flickr Landscapes 的分割图是 DeepLabV2 打的伪标签 | 单样本无监督；阶段四用退化算子造对 | 细筛蒸馏标签 + 随机采样盖章的自监督对 |
| 条件遵从度 | 分割器回评生成图的 mIoU | 阶段二看坡度与岩带的相关系数 | 反馈分（`SceneSV` 对 `TargetSV`） |
| 真实感信号 | 多尺度判别器 + VGG 感知损失 | 扩散去噪损失 | 物理硬门 + 残差匹配，无对抗项 |

### `TargetSV` 的三重角色

- **对执行器，它就是 SPADE 的分割图**：结构相同、功能相同，告诉合成器每个位置该是什么。差别在
  SPADE 的分割图不带强度，本仓的 `complexity` 与 `collision` 多了「多密」「多硬」两个连续量。
- **对画布生成器，它是 SPADE 的输出图**：本文学的是「分割图的分布」，这一段在 SPADE 里不存在，
  是 Semantic Bottleneck GAN 补上的那半。
- **在 GauGAN 的交互里，它是用户画的那张图**：`BrushSV` 覆盖到画布，与 GauGAN 里用户涂类别再
  合成是同一个用户体验。

分歧只有一处，也是本仓的立足点：SPADE 的第二段是学出来的 GAN，真实感靠判别器；本仓的第二段
是精确匹配加硬门，合法性由构造保证，代价是没有学到的视觉先验。

### 可搬的五件事

| 项 | SPADE 的做法 | 本文的落点 |
| --- | --- | --- |
| 注入方式 | 分段常数的 one-hot 条件从输入拼接进网络，会在大片同类区域被归一化洗掉，所以改为逐层调制 | 阶段二的地形条件连续且缓变，输入拼接作 v0；阶段三的 `BrushSV` 硬掩码与将来任何类别状条件正是分段常数，SDM 已证明经空间自适应归一化送进解码器优于拼接。留作拼接失效时的替换项，判据是大片均匀区内条件是否被遵从 |
| 伪标签即注释器 | Flickr Landscapes 用分割网络给照片打标签造对 | 阶段四退化算子与之相同：先有注释器再有配对数据是成熟路线 |
| 遵从度指标 | 分割器回评输出，与输入图算 mIoU | 对应物是反馈分；它的角色是验收指标，不是损失 |
| 参考输入的位置 | 参考照片只管风格，不碰布局 | 若加参考输入，位置在画布生成器：编码一张参考画布或盖章后退化的场景为全局 / 分区风格码（SEAN 的分区风格码是现成形式）；`TargetSV` 是布局，不承载风格 |
| 同画布多结果 | 固定分割图换 `z` 即换风格 | 执行器给定画布是确定的，多样性只来自画布生成器；若需要「同画布不同放置」，执行器要一个受控噪声入口（如先验分上的带种子抖动），而不是来自原子序的随机 |

参考：[SPADE](https://arxiv.org/abs/1903.07291)、
[Semantic Bottleneck Scene Generation](https://arxiv.org/abs/1911.11357)、
[Semantic Image Synthesis via Diffusion Models](https://arxiv.org/abs/2207.00050)、
[SEAN](https://arxiv.org/abs/1911.12861)。

## 数据现状（G0 体检的初值）

以下数字按消费端字节序（`decode_u32`，低字节 = complexity）直接从
`assets/target_sv/target_sv_point_cloud_visual.rgba8` 与 `_collision.r8` 量出，元数据取自
`target_sv_point_cloud.json`。

**⚠ 工作区与 HEAD 是两代数据。** HEAD 那份（2026-08-17 提交，147426 个非空体素）是贴着
地表的壳；工作区这份（08-25 重导，380014 个）是体积采样的实心体。分布口径以工作区为准，
体检脚本要能同时读两份并报差异，别拿 HEAD 的统计当当前分布。

| 指标 | HEAD（壳） | 工作区（实心体） |
| --- | --- | --- |
| 非空体素 | 147426 | 380014 |
| 地表切片以下的占用占比 | 22.9% | 76.0% |
| 岩列的实心段触到带底（slice 0） | 5 / 22970 | 28754 / 33283 |
| 岩顶以下的孔洞率（列内、实心体顶之下的非实心格；空格口径 80.2% / 24.2%） | 80.7% | 24.7% |
| 悬挑体素（正下方为空、更下方仍有占用） | 3.1% | 16.8% |
| 封闭空腔（六邻域全占用的空格） | 318 | 10445 |
| 竖直不止一段的占用列 | 3012 / 45793 | 28000 / 49452 |

以上口径由 `tools/targetsv_gen/tsv_stats.py` 固定：「实心体」= `collision > 0`（rock ∪ veg_solid），
连通块按 26 邻域，孔洞率以实心体列顶为界，对半校准沿 x 切两半取相对差。报告与投影 / 剖面图落在
`_runs/targetsv_gen/g0/stats/`。

框架（改任一项都要连带重烘 `TargetSV` 与 SPA 网格，阶段一一律沿用；两代数据框架相同）：

```yaml
texture_size: 256          # XZ 格数
slice_count: 24            # Y 切片数
capture_size: 1024.0       # 世界 XZ 跨度 ⇒ 单格 4 u
vertical_floor: -36.0      # 地形相对量程下界
vertical_span: 36.0        # 上界 ⇒ 层高 3 u，地表恒为 slice 12
height_relative: true      # 世界 Y = 网格 Y + 该列地形高度（auto_volume_field.gd:123）
voxel_count: 1572864
non_empty_voxel_count: 380014   # 24.2%
```

联合调色板（`rgb, complexity, collision` 三元组，只数占用体素）：

| 类 | rgb | complexity | collision | 体素数 | 占比 | 阶段一处理 |
| --- | --- | --- | --- | --- | --- | --- |
| 岩体 `rock` | `#545454` | 255 | 255 | 345876 | 91.02% | 类 1 |
| 低密草 `grass_low` | `#00ff00` | 77 | 0 | 24646 | 6.49% | 类 2 |
| 中密草 `grass_mid` | `#00ff00` | 153 | 0 | 5456 | 1.44% | 类 3 |
| 有碰撞植被（83 种深绿 / 褐色） | 各异 | 255 | 255 | 4036 | 1.06% | 合并为类 4，解码为质心色 `#3a8031`（G0 实测均值） |
| 其余零散组合 | — | — | — | 0 | 0% | G0 实测不存在：占用体素只有 (255,255) / (77,0) / (153,0) 三种组合；codec 保留按 `(collision, complexity, rgb)` 就近归类的规则备用，命中计数入报告 |

3D 体的结构（岩体，26 连通）：

- 逐切片计数在 slice 0–13 近乎平坦（20.4k–28.8k），14 起衰减（15.9k、4.9k、1.5k、…、
  slice 23 只剩 7）。岩体是从带底填到地表附近的实心体，不是壳。
- 内部实心（六邻域全实心）占岩体 34.8%，其余 65.2% 是表面或孔壁；竖直实心游程 p50 = 2、
  p90 = 9、最长 20，**38% 的游程只有 1 格**——体内是多孔的，孔洞与悬挑是特征不是缺陷。
- 260 个连通块，最大一块 130147 格（占岩体 37.2%）；投影到 XZ 后岩带连成一张网。
- `collect_sv_anchors.glsl` 只在地表切片及其之上采样发锚，所以地下的体**从不发锚**，但细筛
  残差会读它（岩类资产的 profile 伸到地下）。

植被（分层，与 3D 岩体共存）：

- 只出现在两个带：slice 11–12 的草毯（10712 / 13934）与 slice 14–19 的树冠
  （721 / 1539 / 1563 / 1062 / 287 / 284）；**slice 13 恒空**（树干未采到）。
- 列顶直方图峰在 slice 12 / 13 / 14（13274 / 10838 / 10687）；75.5% 的列有占用，平均占
  7.68 层。

XZ 结构：

- 自相关半宽：岩投影 9 格、草投影 11 格（36–44 u）；岩带宽 10–14 格；草毯内部是 1 格
  尺度的抖动（密度变化而非实心）。
- 与地形的关系：列顶高度与高度图相关系数仅 0.05（地形已被相对框架减掉）；但**岩带落在陡坡
  上**：`scene_height_0_1.png` 的坡度与「该列有岩」相关 0.539，与「该列有草」相关 −0.358。
  该相关只在「PNG 行号 = 缓冲 z 下标」的取向下成立（翻转、转置后都掉到 0.12 以下），这就是
  阶段二条件栅格的取向契约。

消费端读什么（决定表示必须精确到哪一层）：

- 占用 = `max(complexity, collision) > 0`，只写颜色不写这两项的体素会静默消失。
- 细筛 `score_anchor_asset_residual.glsl` 读 `target_rgba`（rgb + complexity）与
  `target_collision` 五维残差——**类的解码颜色必须精确回到原值**，不能只对 complexity。

## 表示：五通道画布 ↔ K 类离散场

编码：`(rgb, complexity, collision)` → 类 id；解码：类 id → 查表回三元组。类别场张量形状
`(24, 256, 256)`，训练时展开成 `(K, 24, 256, 256)` 的 one-hot 3D 体，另拼一条切片坐标通道
`y / 23`。

```python
# tools/targetsv_gen/tsv_codec.py —— 与消费端逐字节同口径（类表之上另有无损 palette 层，见文件头）
words = np.fromfile(visual_path, dtype=np.uint8).view('<u4')   # 落盘字节 [a, b, g, r]
r, g, b, cx = (words >> 24) & 255, (words >> 16) & 255, (words >> 8) & 255, words & 255
col = np.fromfile(collision_path, dtype=np.uint8)               # 1 B / 体素
idx = (slice * 256 + z) * 256 + x                               # 扁平下标，三份缓冲共用；尺寸从 json 框架键读，不写死

DECODE = {                    # 类 id → (r, g, b, complexity, collision)
    0: (0, 0, 0, 0, 0),       # empty
    1: (0x54, 0x54, 0x54, 255, 255),   # rock
    2: (0x00, 0xff, 0x00, 77, 0),      # grass_low
    3: (0x00, 0xff, 0x00, 153, 0),     # grass_mid
    4: (0x3a, 0x80, 0x31, 255, 255),   # veg_solid，质心色（G0 实测 4036 格均值）
}
word = (r << 24) | (g << 16) | (b << 8) | cx                    # 写回：先组字再按小端落盘
```

- 往返测试是 G0 的硬门，分两层：palette 层（数据里出现过的全部五元组，按体素数编号）往返
  **逐字节相等、零例外**；类层（K = 5）往返只允许 veg_solid 的 rgb 变成质心色，complexity /
  collision 逐格相等。灰岩体素落盘必须是 `(255, 84, 84, 84)`（两代数据实测同值；早先文档里的
  85 是笔误）。同一套字节序自证不算数，对照物是磁盘上由修正后的导入器写出的现文件。
- **为什么 3D 卷积**：岩体的孔洞、悬挑、空腔统计在任何深度都一样，这是 Y 方向的平移等变；
  3D UNet 天然带这个偏置。地表在 12、草毯在 11–12、树冠在 14–19 这类绝对位置，靠一条切片
  坐标输入通道补回（CoordConv 做法），不必牺牲等变性。3D 卷积对 `slice_count` 也没有架构
  依赖——框架将来若改层数，模型不必重设计。
- **2D 变体只做消融**：把 24 层 × K 类摊成 `(24·K)` 通道的 2D 图，便宜 24 倍，但把「列」写死成
  建模单位、且通道数与 `slice_count` 绑定。它在 G2 里只作 A/B 对照点，不作主线结论。
- 分辨率沿用原生 256，全带 24 层照生成：草毯是 1 格抖动、岩体 38% 的竖直游程只有 1 格，
  降采样会把多孔结构抹成实心，改变细筛读到的密度与碰撞。模型只在 `24×64×64` 裁剪上训练，
  采样时在 XZ 上全卷积铺满 256×256。

## 方案对比

| 方案 | 训练 | 单样本适配 | 任意尺寸 | 后续加条件 | 成本 | 判定 |
| --- | --- | --- | --- | --- | --- | --- |
| A 非参数 3D patch 最近邻（GPNN 式由粗到细） | 无 | 天然 | XZ 可 | 只能加掩码约束 | 一天 | **G1 基线**：先把导出与闭环跑通 |
| B 3D 扩散 UNet + 切片坐标通道 | 2–6 h | 裁剪 + 八重对称 | XZ 全卷积 / MultiDiffusion | 输入拼接 + dropout，补全免训练 | 一周 | **主线（G2）** |
| C 2D 扩散，Y 作通道 | 1–3 h | 同 B | 同 B | 同 B | 便宜 24 倍 | 消融变体；列偏置与层数绑定 |
| D 离散 token（3D VQ + 掩码迭代解码） | 两段 | 同 B | 可 | 容易 | 一到两周 | 与扩展方案「联合生成」同族，B 证明不足后再议 |
| E SinGAN 类单样本 GAN | 数小时 | 天然 | 可 | 差 | 训练不稳 | 不选 |
| F 规则 / WFC | 无 | — | 可 | 规则即条件 | — | 不是学习分布；仓内已有坡度规则生成器 |

关于 F：仓内 `scripts/target_scene_voxel_generator.gd` + `shaders/target_scene_voxel.glsl`
就是一台按坡度阈值（`slope_start` / `slope_full`）从场景深度图写画布的规则生成器，目前只有
它的解码路径还在被 `target_sv_loader.gd` 调用。它不是无监督生成，也只会写壳不会写体，但它是
阶段二（地形条件）现成的规则基线。

## 里程碑

| 阶段 | 内容 | 产出 | 判据 |
| --- | --- | --- | --- |
| G0 编解码与体检（已落地） | `tsv_codec.py`、`tsv_stats.py`；类表与质心色已定稿；壳那代经 `git show eb91c1b:` 导出到 `_runs/targetsv_gen/baseline_shell/` 作对照；`_runs/` 已入 `.gitignore` | 往返测试；体检报告（json + 投影图 + 剖面图） | 已过：palette 层往返逐字节相等、导出 md5 与源同；报告数字即本文「数据现状」 |
| G1 无训练基线（已落地） | `synth_patchnn.py`：3D patch `5×7×7`（Y×Z×X）最近邻合成，XZ 金字塔 32→64→128→256。三条实测修正：匹配按 Y 窗口分组锁定绝对高度（不锁则岩体长上天、草长进地下）；最细一级最后一轮只用 3×3×3 中心块投票（整块平均再 argmax 把多孔岩体抹实、少数类投掉）；最粗一级用随机拼布起步（「样本 + 噪声」在 Y 锁定下退化成原位抄样本，逐格一致率 98%）。单卡 11 s 出一张 | `_runs/targetsv_gen/g1/seed1/`：`classes.npy`、`dataset/`、`synth_log.json`（含 `copy_check`：逐格一致率 0.69、随机期望 0.62、占用 IoU 0.25；体统计多数落在样本对半噪声底内，最大连通块占比 0.67 对 0.37、岩 / 草自相关半宽 7 对 9 / 11 是拼布块 8 的痕迹） | **已通过 G3 闭环**：锚点 38785、Place spawned 4005、36 批 converged、控制台零错误——首个「生成画布驱动 Place」里程碑 |
| G2 扩散 v0（脚本已落地，首轮训练进行中） | `train_diffusion.py`（EDM 预条件 3D UNet + 切片坐标通道，规格见下节）、`sample.py`（Heun 采样、整张 256² 直出、导出四件套、对每个训练样本算 copy_check）。烟测：7.5M 参数、batch 8 每步 0.135 s（40k 步 ≈ 1.5 h）、bf16；256² 采样 24 步 6.9 s。训练集 = 样本 + 8 份地形变体共 9 张，40k 步。run1（逐类加权）与 run2（训练集含 3 份 Y 错位变体）先后作废，run3 为干净数据从零训 | 三个 seed 的数据集目录 + 指标对照表 | 指标见「评估」；三份都过 G3；2D 变体的 A/B 留待 run1 结果后 |
| G3 编辑器闭环（已落地，每候选 ≈25 s 桥链 + 编辑器关开） | `tsv_codec.py export`、`switch_dataset.py`、`editor_gate.ps1` | 计数 + 截图 + 控制台快照 + `<label>.gate_report.json` | 样本基线（编辑器 @9d099bf）：锚点 36530、spawned 3879、36 批 converged；见「编辑器闭环」 |

## G2 模型与训练规格

```yaml
representation: class_onehot_3d      # (K + 1, 24, 64, 64)，K = 5 类 one-hot + 1 条切片坐标通道
train_crop: [24, 64, 64]             # 全 Y，XZ 裁剪 64 ≈ 2.5 倍自相关半宽
augment: dihedral8_xz + random_crop  # 只在 XZ 平面旋转 / 翻转，Y 不动
unet3d: base 32, mults [1, 2, 4], Y 降采样 24→12→6，GroupNorm + SiLU，无全局 attention   # 全卷积才能铺 256²
objective: EDM 预条件 + 加权 v 预测, sigma ~ lognormal(-1.2, 1.2)
loss_weight: 均匀                      # ⚠ 逐体素按类反频率加权（原计划上限 4×）已实测否决：对扩散回归它等价于把训练分布改成「岩 3.4×、草 4×」，run1 第 14k 步采样占用 58% 对样本 24%、岩 85 万格对 35 万格。少数类是否消失改用采样后类占比判，不靠加权
steps: 40k–80k, batch 8–16, AdamW 2e-4, EMA 0.999
sampling: Heun 40–64 步；先 XZ 全卷积直出 (24, 256, 256)，出现边缘或周期伪影再切 MultiDiffusion（XZ 窗 64、步幅 32）
decode: 逐体素 argmax → 类 id → 查表 → rgba8 / r8
provenance: json.generator = "targetsv_gen/<model>@<ckpt_hash> seed=<n>"
```

- 参数量约 10–20 M；`(6, 24, 64, 64)` 的 batch 16 在 12 GB 内，单卡训练两到六小时，
  `(24, 256, 256)` 采样以秒计。
- argmax 出椒盐噪声时**先怀疑训练步数与采样步数**，不要上中值或形态学滤波：草毯是 1 格抖动、岩体
  38% 的游程只有 1 格，滤波会把「像样本」滤成「不像样本」。判据是局部密度方差与样本对照。
- 类不平衡的另一头：树冠只有 5.5k 体素，模型可能干脆不生成；「slice 14–19 有无树冠」列为
  单独指标。

## 评估：没有标签时怎么判「像不像」

所有指标都与样本对照。单样本没有验证集，噪声底用**样本对半**校准：把样本沿 x 切成左右两半，
两半之间的指标差就是该指标的天然波动，生成结果与样本的差要落在这个底的约两倍之内。

| 指标 | 算什么 | 已知噪声底 / 判据 |
| --- | --- | --- |
| 类占比 | 五类体素占比 | 对半相对差（tsv_stats `half_split`）：占用 3%、岩 0.7%、低密草 26%、中密草 87%、有碰撞植被 20%——稀有类阈值必须逐类给 |
| 逐切片占用 | 24 × K 直方图，JS 散度 | 岩 0–13 平坦、14 起衰减；草只在 11–12 与 14–19；slice 13 空带复现 |
| 3D 体统计 | 悬挑体素占比；封闭空腔数；内部实心比；实心体顶以下孔洞率；竖直游程 p50 / p90 / max 与单格游程占比；最大 26 连通块占比 | 样本：16.8%；10445；34.8%；24.7%；2 / 9 / 20、38%；37.2%（对半相对差：6%、4%、6%、6%、0 / 11% / 0、2%、40%）。壳状输出（孔洞率 > 50%）直接判负 |
| 列结构 | 列顶直方图、每列占用层数、多段列占比 | 峰在 12–14；均值 ≈ 7.7 层；多段列 ≈ 57% |
| XZ 尺度 | 岩 / 草投影自相关半宽；岩带宽度（2 × 距离变换 p50）；连通块尺寸分布 | 半宽 9 / 11 格（对半相对差 35% / 12%）；岩带 p50 10 格；岩体应连成大网 |
| 多样性 / 抄袭 | 生成 3D patch → 样本最近邻距离；样本 patch → 生成最近邻距离 | 前者 p50 > 0（不逐字复制）、后者 p90 有界（覆盖样本模式） |
| 消费端等价 | 桥读 `live_anchor_count`；Place 首轮 `spawned` | 与**同一编辑器版本**下样本画布的读数同量级；先用样本画布跑一遍取基线，不背旧数字（编辑器 @9d099bf 实测：36530 / 3879；G1 seed1：38785 / 4005） |

## 编辑器闭环（G3）

规则边界：本仓禁止任何 Godot 运行时启动（`--headless` / `--script` / 场景路径），只允许
`-e` 编辑器与 `--check-only` 解析门；编辑器单实例，先关后开；同会话内连续 Place 互相污染、
Clear All 会清出腐坏态——**每个候选画布一台全新编辑器**。

1. 导出：`tsv_codec.py export`（`export_dataset()`，原计划的独立 `export_dataset.py` 并入 codec）把类别场写成数据集目录 `_runs/targetsv_gen/<run_id>/dataset/`。
   json 以样本的 `target_sv_point_cloud.json` 为模板，只改 `generator`、`source_*`、
   `non_empty_voxel_count`、`triangle_count`；路径键指向目录内同名文件。`TargetSVLoader`
   要求 `DATASET_FRAME_KEYS` 六键与 `DATASET_PATH_KEYS` 三键齐全，
   `TargetSVSetup._assert_target_frame_matches_bake` 再核一次框架与 SPA 网格一致。
2. 预览图按导入器同口径生成：各切片峰值投影，`pixel = z * 256 + x`，字节序 `[r, g, b, a]`
   （与体素缓冲相反），碰撞峰值按 `0.35` 权重向 `(0.72, 0.68, 0.60)` 调色，
   `alpha = max(peak_complexity, peak_collision)`。
3. 切换：`switch_dataset.py <run_id>` 先校验九个键，再把四个文件覆盖进 `assets/target_sv/`。
   FBX 源不动。⚠ 工作区那份实心体数据**尚未提交**，`git checkout -- assets/target_sv/` 还原
   的是 HEAD 的壳；切换前先把当前四件套备份到 `_runs/targetsv_gen/baseline/`，还原也从那里拷。
4. 门禁：按 `CLAUDE.md` 的方式关掉本项目的旧编辑器、清 `editor_instance.lock`、开一台新的。
   通过条件是控制台无脚本错误且桥答 ping。
5. 桥链（全部无实参或字符串实参，避开 `callv` 的向量封送限制）：

```bash
node tools/editor_bridge_probe.js ping
node tools/editor_bridge_probe.js call_method '{"path":"SPA","method":"_generate_anchors_from_inspector"}'
node tools/editor_bridge_probe.js call_method '{"path":"SPA","method":"_score_from_inspector"}'
node tools/editor_bridge_probe.js call_method '{"path":"SPA","method":"get_fine_score_handoff"}'
node tools/editor_bridge_probe.js call_method '{"path":"SPA","method":"_run_placement_step","args":["Place"]}'
node tools/editor_bridge_probe.js screenshot '{"path":"_runs/targetsv_gen/<run_id>/place.png"}'
```

   `editor_gate.ps1` 就是这条链的自动化：`call_method` 的返回是 `str(Dictionary)` 字符串，
   `live_anchor_count` 与 `spawned` 用正则从里面取；`_run_placement_step` 经桥传 `["Place"]`
   字符串可落成 `StringName`（已验证，`_place_from_inspector` 只作兜底）；Place 的返回串含
   `placed_object_ids` 全表（84 KB），报告里截到 1500 字符。实测时序：桥在启动后约 7 s 应答，
   再等 10 s 让场景与 SPA 就绪，Anchors / Score / Place 各 0.3 / 0.4 / 0.7 s。
   ⚠ PowerShell 5.1 传给 node 的 JSON 必须把双引号转义成 `\"`，否则 node 收到 `{path:SPA,...}`。
6. 通过：锚点数与 Place `spawned` 与样本画布基线同量级，六个资产都有 valid 候选，截图里能
   看到岩体与草毯的布局被放置结果跟随。阶段一**不**要求放置结果在场景意义上合理——无条件
   画布的岩体不会落在陡坡上，这是阶段二的事。

## 代码落点

```text
tools/targetsv_gen/
  tsv_codec.py        # rgba8 + r8 ↔ (24, 256, 256) 类别场；json / preview 写出；往返测试；尺寸取自 json
  tsv_stats.py        # 评估指标与报告（json + 投影图 + 剖面图），含样本对半校准与两代数据对照
  synth_patchnn.py    # G1 无训练基线（3D patch）
  train_diffusion.py  # G2 训练（3D UNet 主线，--variant 2d 作消融）
  sample.py           # G2 采样：seed、尺寸、MultiDiffusion 开关
  tsv_codec.py export # 类别场 → 数据集目录（四文件）：并入 codec 的子命令，无独立文件
  switch_dataset.py   # 数据集目录 → assets/target_sv/，覆盖前校验九个键并备份当前四件套
  editor_gate.ps1     # 关旧编辑器 → 开新编辑器 → 桥链 → 计数与截图
_runs/targetsv_gen/<run_id>/   # 权重、样本、报告、数据集；G0 时加入 .gitignore
```

- 只有 Python 与 PowerShell，不新增 GDScript；编辑器侧现有的 `reimport()` 与「Reload TargetSV」
  工具栏按钮已经够人工切换用。
- 每份生成数据集的 json 必带 `generator` 溯源（模型、权重哈希、seed），重烘或换类表即作废。

## 后续阶段（只定接口）

| 阶段 | 内容 | 接口预留 |
| --- | --- | --- |
| 二 地形条件 | 条件通道 = 归一化高度、坡度、曲率，沿 Y 广播后与 one-hot 体拼接进输入；训练时按 10–20% 概率整体置零 | 条件栅格取向：PNG 行号 = 缓冲 z，不再翻转（本文已量）；先把 8 bit 高度图平滑再求梯度；规则生成器 `target_scene_voxel.glsl` 作对照基线；注入方式 v0 为输入拼接，大片均匀区条件被洗掉时换 SPADE 式逐层调制（见「与 SPADE 的对照」） |
| 三 局部编辑 | `BrushSV` 作硬掩码：RePaint 式重采样，或掩码条件训练 | 这就是「置信通道硬 / 软」的生成侧实现；硬值区不改，软值区重采；掩码是分段常数条件，若走掩码条件训练，注入优先用逐层调制而非拼接 |
| 四 配对数据 | 定义 `SceneSV → TargetSV` 退化算子（降采样 + 量化 + 类表），Place 结果盖章后退化成画布 | 训练对（可实现的画布, 放置结果）；退化算子也回答「画布该多粗」 |
| 参考输入（风格） | 编码一张参考画布或盖章后退化的场景为全局 / 分区风格码，与噪声一起进生成器 | 只管风格不碰布局；多样本之后才有意义，单样本阶段「风格」与「样本」无从区分 |
| 受控噪声 | 执行器加带种子的抖动入口，使同画布可出不同放置 | 属扩展方案 S0+ 先验分的接法；本文只记接口，不实现 |
| 数据扩充（已落地） | `gen_terrains.py` 造高度图（warp = 样本域扭曲 + 二面体；spectral = 频谱合成 + 直方图匹配，beta 按陡坡占比自适应）→ `export_samples.py --terrain --regions`（hython 换 `attribfrommap2` 的高度图、重摆四个树草球、换 scatter 种子，导 FBX 到 `assets/target_sv/samples/<name>/`，gitignore）→ `import_samples.ps1`（一台新编辑器，桥调 `import_target_sv_from_fbx(fbx, {height_texture})`，四件套 + `height.png` 落 `_runs/targetsv_gen/samples/<name>/`，末尾还原样本画布） | ⚠ 只换 scatter 种子不是新样本：岩体主体 = 地形陡坡（hip 里 `dot = N·up` 过样条后 `> 0.5` 才生岩），树草由四个手摆球限定，实测种子变体与样本逐格一致率 0.98。多样性杠杆是换地形；hython 每份 2–7 s、编辑器 bake 每份 3–9 s。⚠ 覆盖过的 FBX 必须先删旧 `.fbx.import` 旁车再 bake，否则读到编辑器缓存的旧几何配新高度图（3/8 份曾错位）；每份 bake 后 `align_check.py` 自检天空带岩体占比与草的最低切片。多样本时训练配方不变，只是裁剪来源多了 |

## 风险与开放问题

- **单样本背模板**：模型必然复刻样本的局部母题，全局布局多样性一张图教不出来。缓解：裁剪
  ≤ 64、不加全局 attention、最近邻抄袭指标常驻；根治是多样本——数据扩充链已落地（见「后续阶段」），
  但生成的地形只是与样本同分布的替身（域扭曲或频谱合成），不是新的美术意图；地形变体的
  陡坡占比按样本的 [0.7, 1.4] 倍筛，超出即重采。
- **少数类**：1.06% 的有碰撞植被（4036 格、83 种色）合并成一类并解码为质心色，零散组合实测为 0。若细筛
  的颜色项对这些深绿 / 褐色敏感（例如树类资产靠它路由），要把它们拆回独立类——G0 用
  `debug_asset_survey` 在样本与「合并色样本」之间做一次 A/B 定夺。
- **框架若再改**：当前只有内容变成了自由 3D 体，框架仍是地形相对带。若将来把 Y 改成世界绝对、
  或改 `slice_count` / 量程，数据即换代、模型要重训；3D UNet 对层数无架构依赖，codec 从 json
  框架键取尺寸、不写死 24，把换代成本压到「重训」一项。
- **3D 训练迭代慢一档**：一次实验数小时，配方探索用 2D 变体先筛，主线结论只认 3D。
- **两代数据并存**：工作区的实心体数据未提交，HEAD 是壳；任何按 HEAD 读数据的脚本或记忆都会
  把靶描述成壳。G0 的报告显式打印数据文件哈希与非空数，避免拿错代。
- **训练数据先过 Y 对齐自检**：错位的画布（岩体逐切片平坦、草在地下）混进训练集后，生成物会把岩体
  抹匀到 24 层，症状像「坐标通道失效」；`align_check.py` 是训练前的硬门，见「后续阶段」数据扩充行。
- **评估阈值是暂定的**：对半校准只给噪声底，两倍是经验值，G2 三个 seed 出来后校准。
- **网格锁死**：生成器能在 XZ 上铺任意尺寸，但 `TargetSV` 与 SPA 的 `256×256×24` 框架改一项
  就要全套重烘。阶段一只出固定框架；更大画布是网格问题，不在本文范围。
- **闭环成本**：每候选一台新编辑器，几分钟一档；候选要攒批跑，不要逐个试。
- **与 S0+ 先验分的关系**：画布先验与打分先验同时存在时会重复计票；等 S0+ 落地时定加权，
  阶段一不处理。
- **`StringName` 实参**：已验证可行（G3 实测，见「编辑器闭环」）；未决的只剩 `capture_camera`
  位姿参数不生效（已知），截图只能是编辑器当前视角。
- **注入方式未验证**：阶段二拼接条件是否会在大片均匀区被 GroupNorm 洗掉，只有做出来才知道；
  判据与替换项见「与 SPADE 的对照」。
- **参考输入与单样本冲突**：只有一张画布时「参考」与「训练集」是同一样本，风格码学不出可分的
  东西；该接口等多样本再开。
