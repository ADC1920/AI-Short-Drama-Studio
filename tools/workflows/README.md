# workflows/ · 实测可用的 ComfyUI 工作流

本目录只放本机自有工作流。**视频换人/复刻的主干工作流不在本目录**，在技能里（见下）。

## 工作流

| 文件 | 名称 | 形态 | 输入 | 输出 |
|---|---|---|---|---|
| （技能内置） | viggle 一采 · 六图人物替换 | 视频换人 / 复刻 | 参考图 1–6 张 + 参考视频 + 提示词 | 换人后视频（960×544，含音轨） |
| `h3-text-to-video.json` | 图生视频工作流 H3 | 图生视频 | 参考图 3 张 + 提示词 + 时长（秒） | 新生成的视频（含音轨） |

`h3-text-to-video.json` 走 `backend.kind = "local"`，UI 格式直喂——`rc_submit` 内置转换层
（Reroute / GetNode / SetNode 回溯、mode=4 旁路直通、PASSTHRU 穿透、`%date%` 令牌清理、
按 `/object_info` 签名过滤前端 widget），不需要先导出 API 格式。

## 新主干：viggle 一采（视频换人/复刻唯一入口）

2026-12-03 起，**视频换人与复刻一律走这条路**。

| 项 | 值 |
|---|---|
| 工作流文件 | `~/.agents/skills/viggle-first-pass-automation/assets/first-pass.api.json` |
| 配套 profile | 同目录 `workflow-profile.json`（记录节点号，二者必须同目录） |
| 后端 | `backend.kind = "viggle"` |
| 实测定档 | 960×544 / 24fps / 帧数与源片一致 / 0.5MP |

```json
"backend": {
  "kind": "viggle",
  "workflow": "C:/Users/ADC/.agents/skills/viggle-first-pass-automation/assets/first-pass.api.json"
}
```

**不需要写 `nodes` / `frames_unit` / `refs`**——节点号从 workflow-profile 读，参考图槽按本段实际张数自动挂。

### 为什么必须用独立后端，不能用 `local`

`local` 后端的 `find_node` 推断顺序是 `INTConstant → PrimitiveFloat → PrimitiveInt`。
viggle 模板里没有 `INTConstant`，只有 19 号 `PrimitiveFloat`（**输出帧率 24**）。
推断会命中它，把帧数（如 124）写进帧率位，最终产出 **124fps** 的视频——**静默错误，不报错**。

`viggle` 后端按 profile 的节点号直接注入，不走推断。`rc_submit.py` 的 selftest 里有一条
对着真实模板跑的断言专门守这件事。

### 帧数：由源片驱动，不注入参数

模板 29 号 `ComfyMathExpression` 用 `max(90, ceil((a-5)/17)*17+5)` 从 16 号 `VHS_LoadVideo`
的实际帧数算，78 号补齐、61 号裁掉补帧尾巴。实测 **120 帧源片产出 120 帧成片**。

段表里的 `frames` / `padded_frames` 仍参与 `rc_check` 与 `rc_assemble` 的裁切判定，只是不写进工作流。

**档位：`5+17n` 且 90 ≤ frames ≤ 345**（90 / 107 / 124 / … / 345）。
来自条件节点签名 `QiuRemakeConditioning6Refs.frames = INT(default 124, min 90, max 345, step 17)`。

### 续跑

段配置了父段（`backend.nodes.prev` 或段表 parent）时，后端自动补链：

```
41 VHS_LoadVideo(上一段成片) → 42 ImageScale(适配本段画布) → 44 RemakePrefix(锁末尾17帧) → 47 采样
输出经 62 ImageFromBatch 裁掉开头 17 帧；60 TrimAudioDuration 同步裁音轨
```

输入含 17 帧上下文，计入 8 秒上限。**未验证**：续跑链只验证到编译层（45 节点结构正确），
真实续跑生成没跑过。

### 输出文件名

模板前缀是 `__OUTPUT_PREFIX_REQUIRED__` 占位符，不替换会产出该字面文件名（实测首轮撞见）。
`rc_submit` 用 `output_prefix(title, seg_id)` 替换为 `rc_<片名>_<段号>`。

## 本机环境

| 项 | 值 |
|---|---|
| ComfyUI | `0.46.4`，`http://127.0.0.1:8188` |
| 换人节点包 | `ComfyUI-Qiu-Remake-6Refs`（`QiuRemakeConditioning6Refs`）+ `ComfyUI-Viggle-Remake`（`RemakeNoise` / `RemakePrefix` / `RemakeKeyframeUntil`）+ `ComfyUI-ReservedVRAM`（`ReservedVRAMSetter`） |
| 图生视频节点包 | `ComfyUI-YCNodes-MiniMax-H3`（提供 `H3SigmaRefiner`） |

### viggle 一采的模型依赖

| 文件 | 目录 | 大小 |
|---|---|---|
| `minimax_h3_hybrid_fl2va_ref2va_b25-49-int8.safetensors` | `diffusion_models/` | 21.0 GB |
| `qwen3vl_32b_minimax_h3_int8_convrot.safetensors` | `text_encoders/` | 25.3 GB |
| `minimax_h3_video_vae_fp16.safetensors` | `vae/` | — |
| `minimax_h3_audio_vae_fp32.safetensors` | `vae/` | 0.6 GB |
| `h3_character_swap_v1.5.safetensors` | `loras/` | 155 MB |
| `minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors` | `loras/` | 1.96 GB |
| `taeh3.safetensors` | `vae_approx/` | — |

LoRA 版本不能混用：`ref2v_turbo_4step` 的 v0.1 与 v1.0 是同名不同权重，工作流按 v0.1 配置。

## 配置样例

见 `replica.local.example.json`（仅 `h3-text-to-video` 用）。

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

节点号要显式写：提示词不在 `MiniMaxH3ReferenceToVideo` 的 `prompt` 字段上（那里被上游 `Text`
节点连线覆盖，改了不生效），真正落点是 `263`；帧数由 `259`（PrimitiveFloat，单位**秒**）
经 `ComfyMathExpression` 自动凑到 `17n+5` 档位。

`frames_unit: "seconds"` 必须写——填成帧数会让时长差 fps 倍。

## 归档：旧 YCNodes 体系

`h3-character-replace.json` / `-2p` / `-cont` 与 `人物替换提示词-案例实操规范.md`
已移入 `归档-ycnodes-20261203/`。保留它们只为回滚，**不再维护、不再提交生成**。

`backend.kind = "local"` 的转换层没动，理论上仍能吃任意 UI 格式工作流；保留 `local`
是为了 `h3-text-to-video` 这类其它形态，不是给换人流程留退路。

## 变更记录

| 日期 | 改动 |
|---|---|
| 2026-11-30 | 初版入仓，清掉 6 处 `fullpath`（本机路径与会话 ID） |
| 2026-11-30 | 移除邀请码、用户 ID、示例素材名；改名「通用视频复刻工作流 H3」 |
| 2026-11-30 | 移除标注节点与输出前缀中的署名（152→145 节点） |
| 2026-12-02 | 移除 `h3-generic-video-replica.json`（换人后背景/动作/构图全被重绘，达不到复刻要求） |
| 2026-12-02 | 新增 `h3-character-replace.json`（海螺 H3 人物替换专用流 v2.51） |
| 2026-12-03 | **换人主干切到 viggle 一采**（`backend.kind = "viggle"`）；旧 YCNodes 三件套 + 提示词案例文档归档；帧档改 `5+17n`（90–345）；本文件删掉旧工作流的配置/依赖/实测基线各节 |
