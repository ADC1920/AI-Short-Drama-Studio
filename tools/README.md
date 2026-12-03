# tools/ · 生产实践沉淀的工具集

本目录与 `scripts/` **不是同一套东西**，两者并存但职责不同：

| | `scripts/` | `tools/`（本目录） |
|---|---|---|
| 来源 | 技能本体，随 SKILL.md 发布 | 真实生产线上沉淀的工具 |
| 定位 | 通用能力，覆盖十段路由 | 具体工艺线的机检与生成 |
| 形态 | 34 个脚本，`--json` + 退出码契约 | 26 个脚本，`--selftest` + 干跑默认 |
| 集成 | `studio.py check` 串联 | 独立调用，不依赖技能本体 |

## 命名规则（重要）

`tools/biz_*.py` 的 **`biz_` 前缀不是装饰**：它与 `scripts/` 下同名脚本是**不同实现**，不是版本差异。

最有代表性的是 `check_script.py`：

- `scripts/check_script.py` — **剧本台机检**：集号一致、模板占位、@引用清单、钩子收尾、场次编号、台词时长预算
- `tools/biz_check_script.py` — **走秀分镜脚本句法机检**：素材绑定、机位、时序、色调、画幅、@图编号

两者都叫 check_script，但一个查剧本、一个查分镜，**一个文件名装不下两个工具**。这正是 `biz_` 前缀存在的理由。

其余同名脚本同理：`biz_manifest.py` 记生成清单（含场景 state），`scripts/manifest.py` 是技能侧清单；`biz_lint_prompt.py` 带走秀线专属的步态锁与运镜三参数检查，`scripts/lint_prompt.py` 是通用词层检查。

## 三个工具族

### 一、视频反推（`rv_*`，6 个，2026-11-30 新增）

把一条已有视频反向拆成「分镜表 + 可复制提示词」。四段流水线，每段可单独进入：

| 脚本 | 段 | 做什么 |
|---|---|---|
| `rv_split.py` | 01 切分 | 双引擎切点检测（默认 PySceneDetect，`--engine ffmpeg` 零依赖退路） |
| `rv_evidence.py` | 02 取证 | 每镜三帧、接触表、音轨、字幕、黑场与静音 |
| `rv_spec.py` | 03 任务单 | 生成看图任务单与 spec 骨架（语义字段留 null 待填） |
| `rv_compile.py` | 04 契约 | 校验 spec 并编译分镜表与提示词包 |
| `rv_pipeline.py` | 串联 | 一键跑四段，默认停在 03 |
| `rv_common.py` | 底座 | ffprobe 封装、时间码、sha256、统一输出 |

**分工铁律**：确定性归脚本（切点/时码/像素/哈希），感知归 agent（景别/运镜/光线/动作）。脚本从不猜语义——留空 04 段会拦，猜错会一路流到成片。

```bash
python tools/rv_pipeline.py <视频>                    # 跑到 03 停，交任务单
# agent 看证据帧填 spec.json
python tools/rv_compile.py <产物目录> --check         # 校验
python tools/rv_compile.py <产物目录> --apply         # 编译
```

依赖：`ffmpeg`/`ffprobe`；`pip install scenedetect` 启用默认切点引擎（未装时可用 `--engine ffmpeg`）。

### 二、视频复刻（`rc_*`，7 个 · 2026-11-30 新增）

把一条视频按段**重新生成**（换人/换风格）再拼回成片。与 `rv_*` 的区别：反推的终点是文本，复刻的终点是视频；但两者共用同一套切分与 ffprobe 底座。

| 脚本 | 段 | 做什么 |
|---|---|---|
| `rc_init.py` | 01 建项目 | 任意视频自动切段、算 H3 帧数档位、建目录骨架、写 `replica.json` |
| `rc_plan.py` | 02 出任务单 | 按段抽首/中/尾三帧、写六段式提示词骨架、分批交 agent 填写 |
| `rc_check.py` | 03 机检 | 六段齐全与段序/Subject 与 Picture 绑定/外观 5~11 项/Shot 与时间/禁用串，`errors 0` 才放行 |
| `rc_submit.py` | 04 提交 | 五后端统一调度：RunningHub / 晨羽 / ZZAI / 本地 ComfyUI / **viggle（换人主线）** |
| `rc_assemble.py` | 05 组装 | 裁补帧尾巴 → 统一尺寸 → 拼接 → 重计时 → 换原音轨 → 出对比片 |
| `rc_common.py` | 底座 | 配置加载、帧数补齐规则、路径解析 |
| `replica.example.json` | 模板 | 配置全字段说明；复制成 `replica.json` 后按项目改 |

配套资源：

| 路径 | 内容 |
|---|---|
| `workflows/` | 图生视频工作流 + 本地后端配置样例；换人工作流已迁至技能内置（见下） |
| `workflows/replica.local.example.json` | 三份可直接复制的 `local` 后端配置（含换人工作流的完整节点映射） |
| `人物四视图提示词.txt` | 建包时复制进 `角色替换参考图/` 的四视图生图模板 |

**`提示词/NNN.txt` 的写法以 viggle-remake-prompt 技能为准**（六段式英文）：

- 技能落点：全局技能根 `~/.agents/skills/viggle-remake-prompt`
- 依据：新一采工作流条件节点 `QiuRemakeConditioning6Refs.prompt` 的 tooltip 明确写
  「The six-section prompt, used verbatim」——模型原样吃这六段
- 六段顺序固定：`subject_definitions` → `summary` → `retention_analysis` →
  `detailed_description` → `overall_soundscape` → `non_diegetic_music`，段名独占一行
- `subject_definitions`：首句定义 `<Video 1>`；每个替换目标一句
  `<Subject N> replaces … using <Picture M>: 外观1, 外观2, …`（5~11 项）
- `summary`：必须以 `[video editing + character replacement]` 开头
- `retention_analysis`：每张图 `reference`；`<Video 1>` 用 `partially_preserved`；
  每个 `<Subject N>` 用 `fully_preserved`
- `detailed_description`：按真实镜头顺序写 `[Shot N]`，时间从 `00:00.000` 起
- `overall_soundscape` / `non_diegetic_music`：交代源音轨与配乐的处理

**两条硬规则**（`rc_check` 会拦）：外观清单必须 5~11 项，每项「名词 + 主色」；分辨率/帧率/时长/帧数/否定句一律不写，模型看得到 `<Video 1>` 本身（时间戳例外——`detailed_description` 要求按 `00:00.000` 标时间）。

**视频换人/复刻一律走 `backend.kind = "viggle"`（2026-12-03 起）**：

```json
"backend": {
  "kind": "viggle",
  "workflow": "C:/Users/ADC/.agents/skills/viggle-first-pass-automation/assets/first-pass.api.json"
}
```

工作流与 `workflow-profile.json` 都在技能 `assets/` 下，不需写 `nodes`/`frames_unit`/`refs`，
节点号从 profile 读。旧的 `h3-character-replace*.json`（YCNodes 体系）已归档到
`workflows/归档-ycnodes-20261203/`，不再使用。帧数档位同时由 `22+17n`(≤362) 改为
`5+17n` 且 90~345，与 `QiuRemakeConditioning6Refs.frames` 签名一致。

> **已废弃**：中文单段 · 分号串联（角色卡句 → 替换句 → 叠加层句 → 音频句）自 2026-12-03 起不再接受。它与新工作流 `prompt` 字段要求的六段式正好相反，`rc_check` 会判缺段并打回。同一批素材只保留一条写提示词的路。

```bash
python tools/rc_init.py <视频>                  # 建项目：切段 + 骨架
# 填 replica.json 的 segments[].role（谁出镜），把参考图放进 角色替换参考图/
python tools/rc_plan.py <项目>                  # 出任务单与提示词骨架
# agent 看证据帧填 提示词/NNN.txt
python tools/rc_check.py <项目>                 # 必须 errors 0
python tools/rc_submit.py <项目> submit 001 002 # 生成指定段（--all 全量）
python tools/rc_assemble.py <项目> --apply      # 组装成片（默认 dry-run）
```

**组装三档**（迭代交付用 auto，最终成片用 require-all）：

| 选项 | 行为 |
|---|---|
| 默认（auto） | 有哪段拼哪段，跳过的段在输出里列出；文件名带 `_partial<已拼>of<总数>` |
| `--require-all` | 每段都必须有文件，缺一段即停——防止漏段被静默拼掉 |
| `--only-generated` | 只拼已生成的段，不含原片段——预览替换效果用 |

**三条硬约束**（写进代码，不是建议）：

1. **帧数档位**：提交给生成模型的帧数必须落在 `5+17n` 且 ≥90（90/107/124/…/345）。源码每段保留原始帧数，多出的补帧尾巴在组装时裁掉。超出 345 帧的长镜头在 `rc_init` 阶段按 `--max-frames` 均分，均分段标 `split=true`——报告里会写明哪些边界不是画面切点。
2. **分段不短于 4 秒**：`rc_init` 把短于 4 秒（`RC.MIN_SEG_SEC`，按 `ceil(4×fps)` 换算成帧）的镜头向后并入相邻段；按 `--max-frames` 均分会跌破 4 秒的镜头**整段保留**（如 6~7.9 秒镜头不做 3+3 切）。`--min-sec` 只能上调不能下调；`replica.json` 写入 `min_seg_sec`，`rc_check` 的 R19 按它逐段机检，未声明时只 WARN 不假装查过。
3. **生成帧率与源片帧率分离**：`replica.json` 的 `fps` 是**生成帧率**（默认 `RC.GEN_FPS = 24`，即 H3 工作流 `VHS_LoadVideoFFmpeg.force_rate` / `VHS_VideoCombine.frame_rate` 的原生值），源片真实帧率只记在 `source.fps`。源片不是 24fps（含 VFR、23.976）时 `rc_init` **自动转一条 24fps 中间片**再切段，中间片帧数守恒 ±1 帧。这是 4 秒下限在高帧率源片下仍能成立的前提：120fps 源片按源片帧率换算 4 秒是 480 帧（超 345 上限），按 24fps 只有 96 帧。生成帧率超过 `RC.max_gen_fps()`（= 345/4 = 86.25fps）时数学上无解，`rc_init` 直接 exit 2。
4. **缺段即停**：组装时不跳过、不拿别的段凑；某段帧数少于原始帧数直接报错（不补帧）。
5. **密钥不进配置**：只从 `api_key*.txt` 或环境变量读，`replica.json` 里只写文件名。

依赖：`ffmpeg`/`ffprobe`。`rc_init` 的自动切段复用 `rv_split`，`pip install scenedetect` 效果更好（未装时自动退到整片一段并留痕）。

### 三、工艺线工具（`biz_*` + `fit_table_columns`，14 个）

| 脚本 | 用途 |
|---|---|
| `biz_check_script.py` | 走秀分镜脚本句法机检（`--latest`／`--max-chars`） |
| `biz_lint_prompt.py` | 提示词词层机检：空词、运镜歧义、步态锁、完成态、运镜三参数 |
| `biz_check_seams.py` | 成片接缝六指标量化（SSIM／Δ亮度／Δ色相／Δ饱和／运动持续性） |
| `biz_qa_batch.py` | 一键验收：接缝量化 + 清单同源核对 → 底账 Markdown |
| `biz_manifest.py` | 生成清单：每段视频的提示词版本／参考图／场景 state |
| `biz_check_scene_plates.py` | 场景板机检：字段完整、ID/state 合法、光线三件套、敏感词 |
| `biz_gen_scene_sheet.py` | 场景单生成：数据文件 → md → 可选 docx |
| `biz_gen_script.py` | 脚本版本生成引擎：数据驱动替换，`--verify` 回放 |
| `biz_trim_clips.py` | 分镜统一裁切到整拍时长（默认 5.000s，帧精确） |
| `biz_archive_old_docx.py` | docx 旧版归档到 `_旧版归档/` |
| `biz_fix_table_pagination.py` | docx 表格分页修复：行不跨页、表头重复、小表整表不拆 |
| `biz_style_code_blocks.py` | docx 代码块底纹／左边框／防跨页 |
| `fit_table_columns.py` | docx 表格列宽按内容重排 |
| `biz_check_double_root.py` | 技能双根核对与补链 |

## 通用约定

- **默认干跑**：写盘类工具不加 `--apply` 只打印计划
- **`--selftest`**：每个工具自带，走真实素材或合成素材验证
- **UTF-8 强制**：中文 Windows 默认 GBK，所有 subprocess 与文件读写都显式指定
- **不静默降级**：缺依赖、缺上游契约、解码失败都 exit 非 0 并说明原因

## 自检

```bash
for f in tools/*.py; do python "$f" --selftest; done
```

2026-11-30 实测：26 个工具中 25 个 PASS。`biz_check_script.py --selftest` 依赖特定分镜脚本样本，在无样本环境下报「未找到分镜脚本」属已知行为，非缺陷。新增的 6 个 `rc_*` 全部通过；`replica.example.json` 是配置模板不是脚本，不参与自检。

## 与技能本体的关系

本目录工具**不参与**技能安装。`sync_entity.py` 只同步 `SKILL.md`／`references/`／`scripts/`／`examples/` 等技能面文件，`tools/` 不在同步范围。

若要复用某个工具到技能里，需按 `scripts/` 的接口约定改造（`--json` 输出 `{ok, findings[], summary}`、退出码 0-4 语义），不能直接搬——两边的契约不同。
