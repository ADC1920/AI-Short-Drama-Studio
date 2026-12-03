# workflows/ · 当前为空，复刻工作流已迁至技能

**2026-12-03 起本目录不再存放任何工作流文件。** 视频复刻/人物替换的主干工作流在全局技能里，不属本仓发布物。

## 为什么清空

本目录原有三件：

| 文件 | 原用途 | 处理 |
|---|---|---|
| `replica.local.example.json` | `rc_*` 管线的后端配置样例 | 已删（管线整体移除） |
| `h3-text-to-video.json` | 图生视频工作流（UI 格式） | 已删（唯一执行器是 `rc_submit`，无执行器后为死文件） |
| `归档-ycnodes-20261203/` | 旧 YCNodes 换人流三件套 + 提示词案例文档 | 已移出隔离区 |

用户要求「本次必须全面排查干净，避免下次再出现历史产物而导致新工作流失效」——保留一个无执行器的 `h3-text-to-video.json` 会在下次开工时重新形成「到底该走哪条」的歧义，故一并清掉。

回滚点：`git tag pre-rc-purge-20261203`。

## 新工作流在哪里

| 环节 | 技能 | 关键资产 |
|---|---|---|
| 切镜 | `~/.agents/skills/shot-cut-calibrator/` | `scripts/shot_cut.py`（analyze / regroup / calibrate / sheet） |
| 一采生成 | `~/.agents/skills/viggle-first-pass-automation/` | `assets/first-pass.api.json` + `assets/workflow-profile.json` |
| 提示词 | `~/.agents/skills/viggle-remake-prompt/` | 六段式英文模板 |

一采工作流的节点号由 `workflow-profile.json` 提供（`source_node` / `prompt_node` / `conditioner_node` / `sampler_node` / `output_node` / `resolution_node` / `reference_nodes[]` / `reference_resize_nodes[]` / `continuation_nodes`），调用方不得自行推断节点号。

## 本机环境（一采所需）

| 项 | 值 |
|---|---|
| ComfyUI | `0.46.4`，`http://127.0.0.1:8188` |
| 换人节点包 | `ComfyUI-Qiu-Remake-6Refs`（`QiuRemakeConditioning6Refs`）+ `ComfyUI-Viggle-Remake`（`RemakeNoise` / `RemakePrefix` / `RemakeKeyframeUntil`）+ `ComfyUI-ReservedVRAM`（`ReservedVRAMSetter`） |

### 模型依赖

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

## 关键约束（技能口径，不要沿用旧管线的数）

| 项 | 值 |
|---|---|
| 模型输入上限 | **192 帧 / 8 秒**（旧管线的 345 帧 / 4 秒下限口径已作废） |
| 续跑上下文 | 17 帧，后段输入含前段末尾 17 帧，成片所有权从第 18 帧起 |
| 帧数来源 | 由源片实际帧数驱动，不注入参数 |
| 输出 | 0.5MP / 32 对齐 / 24fps（16:9 为 960×544） |
| 同场景合并 | 同场景同动作的相邻镜头优先合并在一个 ≤8 秒输入里，内部真实切镜保留、提示词逐 Shot 描述 |
| 并发 | 本地单卡 `concurrency = 1` |

## 变更记录

| 日期 | 改动 |
|---|---|
| 2026-11-30 | 初版入仓，清掉 6 处 `fullpath`（本机路径与会话 ID） |
| 2026-11-30 | 移除邀请码、用户 ID、示例素材名；改名「通用视频复刻工作流 H3」 |
| 2026-11-30 | 移除标注节点与输出前缀中的署名（152→145 节点） |
| 2026-12-02 | 移除 `h3-generic-video-replica.json`（换人后背景/动作/构图全被重绘，达不到复刻要求） |
| 2026-12-02 | 新增 `h3-character-replace.json`（海螺 H3 人物替换专用流 v2.51） |
| 2026-12-03 | 换人主干切到 viggle 一采；旧 YCNodes 三件套 + 提示词案例文档归档 |
| 2026-12-03 | **本目录清空**：`replica.local.example.json`、`h3-text-to-video.json`、归档目录全部移出；本文件改写为「新工作流在哪 + 本机环境 + 技能口径约束」 |
