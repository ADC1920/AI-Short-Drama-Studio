# 集级账本 `_ledger.json` 字段设计（阶段一产出）

> 来源：2026-12-05 用「街区滑板」短片 + 本地 `R2-H3-文武双全v2` 工作流实测，把复刻流 `project.json` 的审计骨架搬进短剧创作。
> 位置：`05_shots/第N集/_ledger.json`（集级，不是项目级——24 集 × 20 镜会到 3MB+，单文件必炸）。
> 本文件管「这镜怎么生成的」，不管「这镜内容对不对」（后者归 `review-rubric.md`）。

## 目录

- [零、提示词按流水线选技能（强制分工）](#零提示词按流水线选技能强制分工)
- [一、为什么需要它](#一为什么需要它)
- [二、顶层结构](#二顶层结构)
- [三、frame_policy：最容易踩的两个坑](#三frame_policy最容易踩的两个坑)
- [四、镜头字段](#四镜头字段episodesshots)
- [五、三项不搬](#五三项不搬)
- [六、backend.profile 契约](#六backendprofile-契约本地文武双全实测值)
- [七、验收判据](#七验收判据四条全部机检可判)
- [八、阶段一验收](#八阶段一验收已完成项)
- [九、下一步](#九下一步阶段二需改代码)

## 零、提示词按流水线选技能（强制分工）

| 流水线 | 提示词技能 | 格式 |
|---|---|---|
| AI 短视频 / 短剧（H3 生成） | **`h3-prompt-writing`** | Ref2VA 六段式（`references/ref-en.txt`）或 T2VA/I2VA/FL2VA/L2VA（`base-en.txt`） |
| 复刻流（人物替换） | **`viggle-remake-prompt`** | `<Video 1>` 源片定义 + `[video editing + character replacement]` |

**不要靠「照已跑通成品反推格式」偷懒**——2026-12-05 实测教训：照复刻流成品反推写出的四份短剧提示词，漏了四个规范强制项（任务前缀枚举、`<Subject N>` 定义层、`[Shot 1]` 不带时间戳、对白 `<d>` 与 `(Sx)`）。正确做法是加载对应技能、读它的 reference 文件逐条对照。

### Ref2VA 八项验收（机检可判）

| # | 判据 | 判定方式 |
|---|---|---|
| 1 | 六段顺序正确 | `subject_definitions` → `summary` → `retention_analysis` → `detailed_description` → `overall_soundscape` → `non_diegetic_music` |
| 2 | `summary` 前缀是枚举值 | `[reference generation]` / `[keyframe completion]` / `[video editing]` / `[video continuation]` / `[audio reuse]` / `[audio reference]`，可 ` + ` 组合 |
| 3 | `<Subject N>` 已定义 | 每个角色一行 `is ...` |
| 4 | `[Shot 1]` 不带时间戳 | 后续 `[Shot N] At MM:SS.mmm,` |
| 5 | `detailed_description` 开头 1–2 句风格 | `[Shot 1]` 之前 |
| 6 | 每条对白同时含 `<d>[English]` 与 `(Sx)` | 逐行比对数量 |
| 7 | `<Picture N>: reference` 降级 | 素材只供外观时不得作帧锚点 |
| 8 | 时长覆盖 ≥ 90% | 末 `At` 时间点 ÷ `actual_duration` |

## 一、为什么需要它

现状三个文件各管一段、都不完整：

| 现有文件 | 有什么 | 缺什么 |
|---|---|---|
| `_manifest.json` | shot / file / status / script_version / scene_state / prompt_sha256 | 版本链、重抽次数、每版首帧、失败原因 |
| `_tasks.jsonl` | submit/result 事件流 | 状态快照（要自己重放才知道当前态） |
| `studio.json` | 项目配置 8 字段 | 一切执行层信息 |

结果：问「这镜重抽过几次、每版用的哪张首帧、哪版被否」，三个文件都答不全。

## 二、顶层结构

```jsonc
{
  "schema": 1,
  "kind": "episode_ledger",
  "frame_policy": { ... },    // 帧率与对齐规则，见第三节（必读）
  "project": { title, form, aspect, target_seconds, style },
  "backend": { id, workflow_path, workflow_sha256, profile },  // 工作流契约
  "cast":   [ { id, name, anchor_image, anchor_sha256, identity_lock, voice, reference_index } ],
  "scenes": [ { id, name, plate_image, plate_sha256, reference_index, light_lock, motif } ],
  "episodes": [ { episode, shots: [ ... ] } ],
  "uploads": { "<sha256>": { name, sha256, comfyui_address } },
  "stage_gates": [ { stage, decision, note, at } ]
}
```

## 三、`frame_policy`：最容易踩的两个坑

实测自 `R2-H3-文武双全v2.json` 的 `ComfyMathExpression` 节点：

```
max(5, round(a * 24)) + (5 - (max(5, round(a * 24)) % 17)) % 17
```

**坑一：duration 不等于实际时长。** `a`（意图秒数）→ 帧数 → 按 17 向上对齐。实测偏差：

| 意图时长 | 对齐帧 | 实际秒 | 偏差 |
|---|---|---|---|
| 5.0 | 124 | 5.167 | +0.167 |
| 6.0 | 158 | 6.583 | **+0.583** |
| 7.0 | 175 | 7.292 | +0.292 |
| 8.0 | 192 | 8.000 | +0.000 |
| 15.0 | 362 | 15.083 | +0.083 |

**结论**：成片时长、台词字数预算、拼接切点一律用 `actual_frames / 24` 算，不能用 `intent_duration`。

**坑二：15 秒上限实际是 14.375 秒。** 用户模板写「H3 最高支持 15 秒」，但 17 对齐后：

- 345 帧 = 14.375 秒（安全上限）
- 362 帧 = 15.083 秒（**已超限**，且是 345 之后的下一档）

`intent_duration` 一旦超过 14.375，必然跳到 15.083 并超限。**校验必须判 `actual_frames <= 345`，不能判 `intent <= 15`。**

## 四、镜头字段（`episodes[].shots[]`）

```jsonc
{
  "shot_number": "1",
  "scene_id": "S-01@scooter-park-day",     // 场次覆盖对账的锚点
  "intent_duration": 8.0,                   // 设计意图
  "actual_frames": 192,                     // 工作流实际产出（账本必须存）
  "actual_duration": 8.0,                   // = actual_frames / 24
  "chain": { "type": "none|keyframe|video_extend", "from": "1" },
  "first_frame": "首帧/1.png",              // 定稿首帧路径
  "first_frame_candidates": 4,              // 出过几张候选
  "first_frame_review": { "picked": 2, "note": "..." },
  "prompt": {
    "path": "02_提示词/1.txt",
    "version_path": "02_提示词/历史/1/v001.txt",
    "sha256": "...",
    "revision": 1,
    "reference_indices": [1, 2, 3],         // 必须与提示词里 <Picture N> 一致
    "semantics_checked": true,
    "semantic_notes": "看片后的语义核对说明"
  },
  "versions": [ { version, path, sha256, prompt_sha256, technical_verified, visual_review, media } ],
  "attempts": [ { version, body: { request_id, workflow_id, expected_revision }, job } ],
  "gate": { "decision": "pending|approve|revise", "note": "...", "at": "..." },
  "stale_from": null                        // 上游改动导致本镜过期时填来源
}
```

### 三个必须改写的语义（相对复刻流）

| 复刻流 | 短剧 | 原因 |
|---|---|---|
| `owner_start/end` `context_frames`（帧锚定） | `intent_duration` + `actual_frames` | 短剧无源片，帧数由工作流对齐规则决定 |
| `parent`（单一含义） | `chain.type` 三值 | 短剧有两条物理机制不同的接力：首尾帧接力 vs 视频延长，混用会查不出错 |
| `mapping.bindings`（换谁） | `cast[]` + `scenes[]` 双表 | 身份/音色/场景 state 生命周期不同，塞一起会改场景误伤角色 |

## 五、三项不搬

1. **单文件聚合**（复刻流 23 段 156KB）→ 短剧改集级文件
2. **二采**（原片+一采双输入精修）→ 短剧无原片，无对应物
3. **全量版本留档**（复刻流每段 2–3 版）→ 短剧一镜抽 4–8 次，改为「定稿 + 最近一次失败」，其余写摘要进 `attempts[]`

## 六、`backend.profile` 契约（本地文武双全实测值）

| 字段 | 值 | 说明 |
|---|---|---|
| `prompt_source_node` | `263` | `Text` 节点，写六段式提示词 |
| `prompt_node` | `267` | `GetNode`，被 `MiniMaxH3ReferenceToVideo` 消费 |
| `resolution_node` | `252` | `ResolutionSelector`，`["16:9", 1.5MP, 32]` |
| `length_node` | `250` | `ComfyMathExpression`，见第三节公式 |
| `sampler_node` | `397` | `SelfLiftH3Sampler` |
| `output_node` | `364` | `VHS_VideoCombine`，`h264-mp4 / crf19 / 24fps` |
| `reference_image_nodes` | 9 槽（`241,239,240,238,237,236,235,234,233`） | 比 viggle 的 6 槽多 3 |
| `reference_video_nodes` | 3 槽（`231,228,227`） | 续跑/延长用 |
| `reference_audio_nodes` | 3 槽（`229,230,232`） | — |

**与 viggle profile 不可混用**：viggle 的 `source/prompt/conditioner/sampler/output` 是 `16/21/38/47/63`，两者节点 ID 完全不同，套错必报错。

## 七、验收判据（四条，全部机检可判）

| # | 判据 | 判定方式 | 实测结果 |
|---|---|---|---|
| 1 | `<Picture N>` 与 `reference_indices` 一致 | 正则抽 Picture 编号 vs 账本数组 | 通过（四镜全 1,2,3） |
| 2 | 六段式齐全 | 六个段名独占行存在 | 通过 |
| 3 | **有显式结束声明且指向 actual_duration** | 抽 `runs continuously to m:ss.mmm`，与 `actual_duration` 差 < 0.01s | 通过（补写后） |
| 4 | `actual_frames <= 345` | 账本字段直接判 | 通过 |

### 判据 3 为什么重要（本次实测发现）

**初始版本四镜全缺这句**，`detailed_description` 的最后一个 `At` 时间点也明显短于实际生成时长：

| 镜 | 原末时点 | 实际时长 | 覆盖率 |
|---|---|---|---|
| 1 | 7.00s | 8.000s | 88% |
| 2 | 6.00s | 8.000s | 75% |
| 3 | 5.50s | 7.292s | 75% |
| 4 | 4.50s | 6.583s | 68% |

**后果**：提示词描述到 6 秒结束，但模型要生成 8 秒——末尾 2 秒模型自由发挥，常见结果是人物突然停住、镜头莫名漂移、或多出未设计的动作。这段自由发挥直接造成与下一镜首帧对不上，是拼接跳帧的结构性来源，且事后查不出（提示词「看起来没问题」）。

**修法（两件事一起做）**：

1. 时间戳按 `actual_duration` 均分重算，不沿用设计时的整秒估值；
2. 在 `detailed_description` 末尾补一句显式结束声明：
   `The clip runs continuously to 0:08.000 and holds to the final frame without additional cuts.`

第 2 句直接抄自复刻流已跑通的提示词（`爱的魔法/02_提示词/1.txt` 的 `The clip runs continuously to 00:05.458 without additional cuts.`）——它原本是用来锁住「整段连续到最终帧」的，短剧侧同样适用。

**判定陷阱**：不能用「最后一个 `At` 起点 ≥ 时长 × 0.95」判——均分后最后一个 shot 起点天然在 75% 处，但它的内容持续到末尾。必须判那句显式结束声明。

## 八、阶段一验收（已完成项）

- [x] 样板账本能被 `json.load` 解析
- [x] 四镜字段齐全（`intent_duration` / `actual_frames` / `actual_duration` / `scene_id` / `chain` / `first_frame` / `versions` / `attempts` / `gate` / `prompt`）
- [x] 四条判据全过（Picture 一致 / 六段式齐 / 结束声明准确 / 帧数不超限）
- [x] `prompt.sha256` 已回填、`semantics_checked` 已置 true
- [x] 发现并记录三个设计缺陷：17 对齐偏差、15 秒安全上限实为 14.375 秒、缺显式结束声明
- [ ] **待用户确认**：4 镜切分是否合理（脚本原文有 8 个叙事节拍，当前按 4 镜切）

## 九、下一步（阶段二，需改代码）

`studio.py` 加 `--ledger` 只读子命令：聚合 `_manifest.json` + `_tasks.jsonl` 输出账本视图，老项目不改文件即可看。同时把第七节四条判据做成机检。届时本文件的字段定义即为实现契约。
