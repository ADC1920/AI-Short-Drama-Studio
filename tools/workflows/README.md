# workflows/ · 实测可用的 ComfyUI 工作流

本目录收**已在本机实跑出片**的 ComfyUI 工作流（UI 格式 `.json`），配 `rc_submit.py` 的 `backend.kind = local` 使用。

`rc_submit` 能直喂 UI 格式——它内置转换层（Reroute / GetNode / SetNode 回溯、mode=4 旁路直通、PASSTHRU 穿透、`%date%` 令牌清理、按 `/object_info` 签名过滤前端 widget）。不需要先用 ComfyUI 导出 API 格式。

## 工作流

| 文件 | 名称 | 形态 | 输入 | 输出 | 实测耗时 |
|---|---|---|---|---|---|
| `h3-text-to-video.json` | 图生视频工作流 H3 | 图生视频 | 参考图（3 张）+ 提示词 + 时长（秒） | 新生成的视频（含音轨） | 277 帧约 8 分钟 |
| `h3-character-replace.json` | 海螺 H3 人物替换专用流 v2.51 | 视频换人（ref2va） | 参考图（角色卡）+ 参考视频 + 提示词 + 时长（秒） | 换人后的视频（背景/动作/构图沿用参考视频，含音轨） | 见下 |

基于 MiniMax H3 双阶段采样（低分辨率 → SelfLift 1.7× 拉升 → 高分辨率），产出带 AAC 音轨。

`h3-character-replace.json` 是 ref2va 换人流：拿参考视频当运动/构图骨架，用角色卡图替换画面里的人。
它与已删除的 `h3-generic-video-replica.json` 的区别：参考视频以 `ref_videos` 条件注入（整段作为运动参考），
不是纯文本驱动的重新生成。

> **通用视频复刻工作流（`h3-generic-video-replica.json`）已于 2026-12-02 移除**：
> 它是 reference-to-video 模型，整段重新生成而不保留原片，换人成功但背景/动作/构图全部重绘，
> 实测达不到复刻要求。本机 ComfyUI 里对应的 5 个模型（约 75.7 GB）同时删除。

## 配置样例

见 `replica.local.example.json`。实测过的关键项：

### 图生视频（h3-text-to-video）

```json
"backend": {
  "kind": "local",
  "workflow": "tools/workflows/h3-text-to-video.json",
  "nodes": {"prompt": "263", "frames": "259", "refs": ["49", "50", "51"]},
  "frames_unit": "seconds",
  "enum_fallback": {}
}
```

这个工作流的节点号要显式写：提示词不在 `MiniMaxH3ReferenceToVideo` 的 `prompt` 字段上（那里被上游 `Text` 节点连线覆盖，改了不生效），真正落点是 `263`；帧数由 `259`（PrimitiveFloat，单位**秒**）经 `ComfyMathExpression` 自动凑到 `17n+5` 档位。

`frames_unit: "seconds"` 必须写——填成帧数会让时长差 fps 倍。

### 视频换人（h3-character-replace）

```json
"backend": {
  "kind": "local",
  "workflow": "tools/workflows/h3-character-replace.json",
  "nodes": {"prompt": "248", "frames": "247", "video": "286", "refs": ["215"]},
  "frames_unit": "seconds",
  "enum_fallback": {}
}
```

节点号全部要显式写，这个工作流不能靠自动推断：

| 角色 | 节点 | 类型 | 说明 |
|---|---|---|---|
| 提示词 | `248` | PrimitiveStringMultiline | 换人描述，用 `<Picture 1>` / `<Video 1>` 引用素材 |
| 时长 | `247` | PrimitiveFloat | 单位**秒**，经 `193` 换算成 `17n+5` 帧 |
| 参考视频 | `286` | VHS_LoadVideoFFmpeg | 被换人的原片；链路 `286 → 294 缩放 → 642 扩帧 → 208.ref_videos` |
| 参考图 | `215` | LoadImage | 角色卡；链路 `215 → 214 ResizeImagesByShorterEdge(928) → 208.ref_images_0` |

参考视频同时驱动画面和音轨（`ref_video_audios`），所以成片自带原片音轨，不需要额外配音。

**每段时长上限 7 秒**：这是工作流作者写进说明节点的硬约束，超过要按分镜切开或改用长视频接续模块。
`rc_init` 产出的 `padded_frames` 会自动落在 `22+17n` 档位。

**分辨率与速度**（节点 `209` ResolutionSelector，`multiple=32`）：`megapixels` 0.3 适合 8G 卡、0.4 适合 16G、0.8 是 24G 卡跑 5 秒片段的档位。
二采目标尺寸在 `636`（`MiniMaxH3LatentUpscaleWithModel`），参数名是 `width` / `height`，工作流默认 2560×1440。

> **必须按源片画幅改 `209.aspect_ratio`**：工作流默认 `9:16 (Portrait Widescreen)`。
> 横屏源片不改会出竖屏窄条画面（实测第一次跑：1920×1072 里有效画面只有中间约 40%）。
> 正确做法是覆盖 `209.aspect_ratio`：
> `"node_values": {"209": {"aspect_ratio": "16:9 (Widescreen)", "megapixels": 0.4}}`。
> 实测第二次跑（同样 1920×1072 容器）画面变为满幅 16:9，只剩 32 像素对齐余量（1072 vs 1080）。
> 覆盖必须通过 `node_values` 走 `submit()` 那条路径——`rc_submit` 会把 `209` 的输出解析成
> `208.width/height` 的连线引用，改 `208` 的字面量无效，要改 `209`（或 `636` 二采尺寸）。

**实测基线（2026-12-02，141 帧 / 4.667s，两次独立重跑）**：

| 阶段 | 第一次（9:16 默认） | 第二次（16:9 覆盖） |
|---|---|---|
| 一采（0.4 MP，6 步 + H3SigmaRefiner 1 步） | 138 s（23 s/it） | 137 s（23 s/it） |
| 二采（1920×1080，4 步） | 345 s（86 s/it，含 ~86 s 模型初始化） | 345 s（86 s/it） |
| VAEDecode + 编码 | 25 s | 25 s |
| **端到端** | **570.5 s ≈ 9.5 分钟** | **555.1 s ≈ 9.3 分钟** |

两次输出的 MD5 不同（`966ca769…` vs `f3b156e8…`），确认是真实重跑而非缓存复用。

环境：RTX 5070 Ti 16GB / ComfyUI 0.46.4 / 20GB UNET 分阶段载入。16GB 卡跑这个工作流显存峰值约 14.8 GB，
`concurrency` 只能设 1。

**输出画幅**：一采按 `209` 出 864×480，二采按 `636` 放大到 1920×1080，容器高度对齐 32 后为 **1920×1072**
（32 像素对齐余量，不是内容缺失）。音轨由 `ref_video_audios` 直通，AAC 长度与视频一致。

用 `node_values` 覆盖画质参数：

```json
"node_values": {"209": {"megapixels": 0.4}, "636": {"width": 1920, "height": 1080}}
```

## 本机环境差异（跑之前先确认）

| 项 | 值 |
|---|---|
| ComfyUI | `0.46.4`，默认 `http://127.0.0.1:8188` |
| 缺库 | `nvvfx`（已用 enum_fallback 绕过） |
| 换人节点包 | `ComfyUI-YCNodes-MiniMax-H3`（提供 `H3SigmaRefiner`，本机核心无此节点） |

### h3-character-replace 的完整依赖

模型（`<ComfyUI>/models/` 下）：

| 文件 | 目录 | 大小 | 来源 |
|---|---|---|---|
| `minimax/minimax_h3_hybrid_fl2va_ref2va_b25-49-int8.safetensors` | `diffusion_models/` | 21.0 GB | Comfy-Org/MiniMax-H3 |
| `minimax/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors` | `text_encoders/` | 15.7 GB | Comfy-Org/MiniMax-H3 |
| `minimax_h3_video_vae_int8_convrot.safetensors` | `vae/` | 3.2 GB | Comfy-Org/MiniMax-H3 |
| `minimax_h3_audio_vae_fp32.safetensors` | `vae/` | 0.6 GB | Comfy-Org/MiniMax-H3 |
| `minimax_h3_latent_upscaler_3d_fp16.safetensors` | `latent_upscale_models/` | 0.7 GB | Comfy-Org/MiniMax-H3 |
| `minimaxh3/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors` | `loras/` | 1.96 GB | Comfy-Org/MiniMax-H3 |
| `minimaxh3/h3_character_swap_v1.5.safetensors` | `loras/` | 155 MB | akatz-ai/MiniMax-H3-Character-Swap-LoRA |

工作流里写的是带子目录的路径（`minimax\` / `minimaxh3\`）。同盘可用硬链避免重复占盘：

```powershell
# 同盘硬链（不占额外空间）
New-Item -ItemType HardLink -Path "models\diffusion_models\minimax\x.safetensors" -Target "models\diffusion_models\x.safetensors"
```

LoRA 版本不能混用：`ref2v_turbo_4step` 的 v0.1 与 v1.0 是同名不同权重（张量数 624 vs 416），
工作流按 v0.1 的采样节奏配置（`H3SigmaRefiner` extra_steps=1 + ManualSigmas 4 档），换版本要重调。

节点包：

```bash
cd <ComfyUI>/custom_nodes
git clone https://github.com/yichengup/ComfyUI-YCNodes-MiniMax-H3.git
```

代码说明：缺少的三类节点（`H3SigmaRefiner` / `MiniMaxH3ReferenceToVideo` / `MiniMaxH3AddGuide` 等）里，
只有 `H3SigmaRefiner` 需要外部包，其余都在 ComfyUI 0.46.4 核心的 `comfy_extras/nodes_minimax_h3.py` 里。
`MarkdownNote` 与 `Fast Groups Bypasser (rgthree)` 是纯前端节点，不在 `/object_info` 里，
`rc_submit` 的 `VIRTUAL` 集合会自动跳过——缺它们不影响后端执行。

换机器时先跑一次静态体检：

```bash
python tools/rc_submit.py <项目> status   # 会先报缺节点/缺密钥
```

## 技术说明

工作流内的采样、调度与节点结构未改；本项目只做了两件事：把它接入 `rc_submit.py` 的本地后端、记录适配参数（`enum_fallback` / `frames_unit`）。

## 变更记录

| 日期 | 改动 |
|---|---|
| 2026-11-30 | 初版入仓，清掉 6 处 `fullpath`（本机路径与会话 ID） |
| 2026-11-30 | 移除邀请码、用户 ID、示例素材名；改名「通用视频复刻工作流 H3」 |
| 2026-11-30 | 移除标注节点与输出前缀中的署名（152→145 节点） |
| 2026-12-02 | **移除 `h3-generic-video-replica.json`**（换人后背景/动作/构图全被重绘，达不到复刻要求）；本目录只剩图生视频工作流 |
| 2026-12-02 | 新增 `h3-character-replace.json`（海螺 H3 人物替换专用流 v2.51），清掉 6 处云端预览元数据（TOS 签名 URL / 存储桶 / 本机路径），节点与连线未动（164 节点 / 253 连线） |
