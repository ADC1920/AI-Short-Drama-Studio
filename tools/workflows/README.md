# workflows/ · 实测可用的 ComfyUI 工作流

本目录收两个**已在本机实跑出片**的 ComfyUI 工作流（UI 格式 `.json`），配 `rc_submit.py` 的 `backend.kind = local` 使用。

`rc_submit` 能直喂 UI 格式——它内置转换层（Reroute / GetNode / SetNode 回溯、mode=4 旁路直通、PASSTHRU 穿透、`%date%` 令牌清理、按 `/object_info` 签名过滤前端 widget）。不需要先用 ComfyUI 导出 API 格式。

## 两个工作流

| 文件 | 名称 | 形态 | 输入 | 输出 | 实测耗时 |
|---|---|---|---|---|---|
| `h3-generic-video-replica.json` | 通用视频复刻工作流 H3 | 视频替换 | 源视频 + 参考图（1–2 张）+ 提示词 + 帧数 | 换人后的同动作视频 | 39 帧约 2 分钟 |
| `h3-text-to-video.json` | 图生视频工作流 H3 | 图生视频 | 参考图（3 张）+ 提示词 + 时长（秒） | 新生成的视频（含音轨） | 277 帧约 8 分钟 |

两者都基于 MiniMax H3 双阶段采样（低分辨率 → SelfLift 1.7× 拉升 → 高分辨率），产出带 AAC 音轨。

## 配置样例

见 `replica.local.example.json`。实测过的关键项：

### 通用视频复刻（h3-generic-video-replica）

**自包含**：文件里已把本机不可用的节点提前换好，配 `backend.kind = local` 后：

- ComfyUI 界面直接打开无红色缺失节点
- 界面手动跑不会因缺库报错
- `rc_submit` 跑不需要配 `node_subst` / `enum_fallback`

```json
"backend": {
  "kind": "local",
  "workflow": "tools/workflows/h3-generic-video-replica.json",
  "concurrency": 1,
  "max_attempts": 1
}
```

文件内已做的四类替换（相对原始工作流）：

| 原节点 | 处置 | 原因 |
|---|---|---|
| `ResizeShortestToNode` ×9（2 启用 + 7 旁路） | → `ResizeImagesByShorterEdge`，输入名 `image`→`images`、`size`→`shorter_edge` | 依赖 `ComfyUI-LogicUtils`，本机未装 |
| `ReservedVRAMSetter` ×2 | 删除并直连上下游 | 纯显存控制，不影响正确性 |
| `UniBlockSwap` / `UniBlockSwapTE` ×3（旁路） | 删除并直连上下游 | 插件不在本机 |
| `upscale_method: nvidia_rtx_vsr` | → `lanczos` | 该值在签名里列着但运行时要 `nvvfx` 库 |

实测：39 帧段出片 1056×608 / 24fps / 1.625s / AAC，与未做替换时一致。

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

## 本机环境差异（跑之前先确认）

| 项 | 值 |
|---|---|
| ComfyUI | `0.46.4`，默认 `http://127.0.0.1:8188` |
| 缺插件 | `ComfyUI-LogicUtils`（已用 node_subst 绕过） |
| 缺库 | `nvvfx`（已用 enum_fallback 绕过） |
| 模型 | `dmad_minimax_h3_4step_full_critic_comfyui.safetensors` 需在 `models/loras/` 根下；工作流里写成 `h3\...` 会被自动纠错 |

换机器时先跑一次静态体检：

```bash
python tools/rc_submit.py <项目> status   # 会先报缺节点/缺密钥
```

## 技术说明

工作流内的采样、调度与节点结构未改；本项目只做了两件事：把它接入 `rc_submit.py` 的本地后端、记录适配参数（`node_subst` / `enum_fallback` / `frames_unit`）。

## 变更记录

| 日期 | 改动 |
|---|---|
| 2026-11-30 | 初版入仓，清掉 6 处 `fullpath`（本机路径与会话 ID） |
| 2026-11-30 | 移除邀请码、用户 ID、示例素材名；改名「通用视频复刻工作流 H3」 |
| 2026-11-30 | 移除标注节点与输出前缀中的署名（152→145 节点） |
