# AI 短剧/短视频工作室

[![selftest](https://github.com/ADC1920/AI-Short-Drama-Studio/actions/workflows/selftest.yml/badge.svg)](https://github.com/ADC1920/AI-Short-Drama-Studio/actions/workflows/selftest.yml)

**从零生产**与**逆向拆解**，两条链路一套工具。

- **正着做**：一句话想法、一段梗概、一个完整剧本，或一部长篇小说 → 分镜 → 出片。按 Agent Skill 组织，骨架是**十段弹性路由**，可以从任意一段进入。
- **反着拆**：给你一条别人的视频 → 逐镜规格 → 可复制的生成提示词。四段流水线（切分 / 取证 / 理解 / 契约），确定性归脚本，感知归 agent。

两条链路在同一个仓库里互补：看到一条想学的片子，用反推拆出规格；有了规格，用十段路由把它做成自己的片。

默认出片平台是即梦 Seedance。

---

# 第一部分 · 正着做（技能）

## 解决什么问题

AI 短剧的难点很少在单个镜头，多在镜头之间和阶段之间。

**镜头之间**的问题是画面不一致：角色每镜换脸、画风逐镜漂移、转场生硬跳帧、参考图过不了人脸审核。这类问题一旦出现，返工成本远高于前期把分镜做扎实。

**阶段之间**的问题是入口不弹与改稿失控：手上有最终剧本却被要求先写概念稿；只想改第 8 场，却不知道哪些镜头要重出、生成的积分白花了多少。

这个技能把这两类问题都变成结构：

- **分镜先行**。镜号、时长、转场代码、声音设计一次规划清楚，再进入生成环节。
- **素材锚定**。人物和场景各有一套参考图，所有镜头必须通过 `@素材名` 关联，避免纯文字描述带来的漂移。
- **关键帧前置**。每镜先在静态图上解决构图，再让视频模型做运动，把昂贵的视频生成次数压到最低。
- **入口弹性**。十段各有最小输入，缺什么只问什么，不强迫补齐整条流水线。
- **结果可机检**。剧本结构、分镜 JSON、引用关系、提示词血缘、接缝质量、成本账、改稿影响面都有对应脚本量化，不靠肉眼猜。

## 十段弹性路由

| # | 阶段 | 做什么 | 产物 | 门禁 |
|---|---|---|---|---|
| 01 | 概念锚定 | 路径判定（爆款 / 长片 / 艺术片），定引擎、反转链、一句话故事 | `01_story/synopsis.md` | 一句话故事可复述且带得出代价；无下游产物 |
| 02 | 角色圣经 | 三维表、声音可辨测试、反派的刀、对立统一的绑定物 | `01_story/characters.md` | 三维表齐；没有两个同型人物 |
| 03 | 世界观（可选） | 规则四问、知识层级表、道具 setup-payoff、禁对白倒设定 | `01_story/worldbuilding.md` | 「不能做」的限制真拦住过主角；代价在多场累积 |
| 04 | 分场大纲 | 场景数估算、逐场四问、六个审计标签 | `01_story/第N集/treatment.md` | 每场价值有转折；无纯解说场 |
| 05 | 剧本融合 | 资产扫描单、密度分流、@引用名清单 | `02_script/第N集/剧本.md` | `check_script.py` 无错误；有钩子与收尾 |
| 06 | 资产与场景板 | 角色锚点法、场景板、人脸审核规避五法 | `03_assets/`、`场景板/` | `check_refs.py` 无断链 |
| 07 | 表演层（可选） | 五支柱、主档案、倾听与反应、眼神细节 | `04_performance/第N集/acting-vNN.md` | 五支柱自检过；表演段落 4 分以上 |
| 08 | 分镜与提示词 | 工程级分镜（技法 A）或宫格直生（技法 B），逐镜先出关键帧 | 分镜 JSON + 定稿图 + `06_prompts/` | `validate_storyboard.py` PASS；`lint_prompt.py` 无空词 |
| 09 | 出片与台账 | 按素材形态选档逐镜出片，登记同源 | `05_shots/第N集/视频段/*.mp4` | `manifest.py verify` 同源；重生率 ≤10% |
| 10 | 后期与发布 | 拼接、配音、接缝量化、验收、封面文案 | `05_shots/第N集/成片/*.mp4` | `qa_batch.py` 通过；视觉验收真看过 |

**03 与 07 是可选段**。现实题材可跳过 03；表演层未写时，表演要求直接并入 08 段的提示词。可选段未写时 `studio.py status` 显示「可跳过」，不计入未完成。

### 四种入口

| 模式 | 用户怎么说 | 行为 |
|---|---|---|
| 全流程 | 「从零开始：我要做一部 60 秒竖屏悬疑短片」 | 01 → 10 依次推进，**每段完成停下等确认** |
| 单阶段 | 「只做分镜」「只写这三条的提示词」 | 直接进该段，不补无关前序，不生成其他段产物 |
| 接力 | 「以我上传的最终剧本和角色卡为准」 | 登记权威输入，从资料能支持的那段进入 |
| 修订 | 「回到剧本段修第 8 场，先别重做下游」 | 旧版移 `00_project/history/` → 切回 → 只标下游过期 |

判定顺序：先看是否点名阶段（单阶段 / 修订优先）→ 再看是否指定权威输入（接力）→ 都不是才走全流程。

**核心边界**：一次只执行一个阶段；未经用户明确要求与确认，不改其他阶段已定内容；缺资料只问最小项，不补造整套上游。

### 常用命令

```bash
# 建项目：七目录 + 三份控制文件 + 各集集级子目录
python scripts/studio.py init "SD-001_剧名" --episodes 3 --title "剧名"

# 长篇改编：建项目并顺带切分原著章节索引
python scripts/studio.py init "长篇改编" --episodes 24 --novel 原著.txt

python scripts/studio.py status "SD-001_剧名"                  # 十段进度 + 当前焦点段 + 改稿提示 + 成本视图
python scripts/studio.py check  "SD-001_剧名"                  # 串起六类机检
python scripts/studio.py board  "SD-001_剧名"                  # 出单文件 HTML 看板
python scripts/studio.py status "SD-001_剧名" --impact "@顾寒"  # 改了某素材，哪些镜头和成片要重做
python scripts/short_plan.py --script 02_script/脚本.md        # 口播时长预算（短视频形态）
```

段定义、四种入口、阶段间最小输入、回退与下游过期标记见 [`references/stage-router.md`](references/stage-router.md)；数据契约、改稿回流表、单集推进命令见 [`references/studio-workflow.md`](references/studio-workflow.md)。

### 旧项目不必迁移

`studio.py` 会读 `studio.json` 的 `schema` / `layout` 字段与磁盘特征判断布局。v2 项目（根下 `第X集/{剧本.md,分镜/,成片/}` + `素材/`）继续按旧布局跑，上游四段与表演层显示「可跳过」，五个旧工位照常工作。`examples/demo-multi-ep/` 就是这样一个 v2 布局项目，用作兼容回归夹具。

## 两种形态

|  | 短剧形态（默认） | 短视频形态 |
|---|---|---|
| 建项目 | `studio.py init <目录>` | `studio.py init <目录> --form short --target 60` |
| 推进单位 | 每集一个 | 整个项目一条 |
| 脚本 | `02_script/第N集/剧本.md` | `02_script/脚本.md` |
| 末段 | 后期与发布 | 发布台（成片 + 发布包） |
| 特有工艺 | 多集连续性、集间衔接、场景 state 同源 | 口播时长预算、三档节奏、Hook 六分类、发布包四件 |

短视频的口播时长按中文 4.0-4.6 字/秒折算，60 秒只能装 240-276 字；三档节奏（hook 型 0.8-2s/镜、教程型 2-5s/镜、纪录型 3-8s/镜）决定镜头数；单镜不得短于 1.5 秒。发布台要求成片与发布包（封面文案、多平台发布文案、话题标签、评论区引导）双齐。详见 [`references/short-video-studio.md`](references/short-video-studio.md)。

判形态的口径：**一次交付一条、总时长 ≤60 秒、以抓停和发布为导向** → 短视频；**多集、有角色延续、有集间衔接** → 短剧。两者目录兼容，短片起手后续扩成系列不用搬家。

## 门禁、成本与影响面

提示词工艺解决「怎么拍」，这一层解决「做了什么、花了多少、改了之后要重做什么」。判断全部落成脚本：

- **门禁串联**：`studio.py check` 一次跑六类机检——剧本结构（`check_script`）、分镜 JSON（`validate_storyboard`）、@引用断链（`check_refs`）、生成清单同源（`manifest verify`，含提示词 SHA-256 血缘：版号没升但正文改了，报「同名不同内容」）、场景板（`check_scene_plates`）、成品提示词稿（`lint_prompt --line general`）。词层另有单独调用查空词、运镜三参数缺失与否定约束过量。
- **成本三步账**：批量生成前 `estimate_cost.py` 按「镜数 × 实测单价 + 重试余量」估算；生成中 `task_ledger.py` 记 submit / result / cancel 事件（`_tasks.jsonl` 事件溯源），`recover` 只查未回执任务、不重生成；事后 `report` 汇总已花与失败浪费，`studio.py status` 的成本视图在浪费超 10% 时告警。
- **改稿影响面**：`impact_graph.py` 从分镜的 @引用与 S-* 引用建「素材→镜→段」索引，`query` 直接给出要重出哪些段、哪些集的成片要重剪；索引是派生文件，随时可重建。
- **成片量化验收**：`check_seams.py` 对相邻分镜算 SSIM、亮度、色相、饱和、运动持续性五维分；`qa_batch.py` 一键出验收底账；审片标准见 [`references/review-rubric.md`](references/review-rubric.md)（五范围 27 条、四档结论），`review_check.py` 机检审查记录本身是否空壳。
- **对标与原著**：`measure_ref.py` 用 ffmpeg 场景检测，把参考视频与自家成片放同一把尺下测时长、切点、镜长；长篇改编入口是 `novel_index.py`（章节切分、情节点带原文位置可回查、分集区间建议），职责边界见 [`references/novel-adaptation.md`](references/novel-adaptation.md)。

## 给 agent 调用

这套脚本从一开始就是给 agent 用的，不是给人点按钮的。调用面有三条硬约定，全部写成契约：[`references/cli-contract.md`](references/cli-contract.md)。

**一、退出码含义固定**，agent 按码分支而不是只判 `== 0`：

| 码 | 含义 | agent 该做什么 |
|---|---|---|
| 0 | 通过 | 继续 |
| 1 | 检查不通过 | 读 findings 改产物 |
| 2 | 用法/路径错，**没检查成** | 别改产物，先查参数 |
| 3 | 前置条件不满足 | 别原样重试（`task_ledger` 那处重试会重复计费） |
| 4 | 环境或输入损坏 | 需人工介入 |

**二、所有门禁都有 `--json`**，输出统一结构，agent 直接读字段不必解析中文散文：

```json
{
  "ok": false,
  "findings": [
    {"level": "FAIL", "rule": "C11", "file": "sb.json", "line": 0,
     "msg": "分镜漏场：剧本有 3 场，以下场景没有任何镜头覆盖：S3",
     "fix": "为缺的场景补镜头，或确认该场是有意删减并同步改剧本"}
  ],
  "summary": {"total": 1, "fail": 1, "warn": 0}
}
```

`studio.py check --json` 会把各子脚本的 findings 汇总上来，一次拿到全部问题。

**三、分镜必须写 `scene_id`**。剧本有 10 场而分镜只做了 6 场，过去所有机检照样全绿——现在 C11 会判 FAIL 并列出漏了哪几场。老分镜用 [`scripts/migrate_storyboard.py`](scripts/migrate_storyboard.py) 补（默认干跑、`--apply` 自动备份）。

技能自身也有体检：`check_skill.py` 查 front-matter 是否合规、references 有无孤儿与死链、脚本是否都进了索引、长文有无目录；`run_trigger_eval.py` 查 description 与触发话术表是否自洽。两者都在 CI 里跑。

## 安装

克隆到 Agent 的技能目录，目录名保持 `ai-short-drama-studio`（技能 `name` 字段必须与目录同名）：

```bash
# Linux / macOS / Git Bash
git clone https://github.com/ADC1920/AI-Short-Drama-Studio.git ~/.agents/skills/ai-short-drama-studio

# Windows PowerShell
git clone https://github.com/ADC1920/AI-Short-Drama-Studio.git "$env:USERPROFILE\.agents\skills\ai-short-drama-studio"
```

也可以先克隆到任意位置，再把整个目录复制进技能扫描路径（`~/.agents/skills/`、`~/.claude/skills/`，或其他平台的对应目录）。技能本体没有运行时依赖，装好即可使用；脚本按需另装。

## 第一次使用

按手头材料选入口，把对应的话术发给 AI 助手。完整触发示例写在 `SKILL.md` 的「触发示例」一节，共 72 类场景。

1. **从零开始**：说「从零开始：我要做一部 XX」，走 01 → 10，每段完成停下等确认。
2. **只有一句想法**：从 01 起，读 [`references/concept-anchor.md`](references/concept-anchor.md) 选路径（短剧与短视频默认走 C 爆款路径）。
3. **有完整剧本**：说「帮我把这个剧本做成漫剧分镜」，先进 06 备资产，再到 08 读 [`references/agent-prompt.md`](references/agent-prompt.md)（技法 A），把系统提示词贴进新对话再输入剧本。
4. **只有梗概**：到 08 按 [`references/grid-storyboard.md`](references/grid-storyboard.md)（技法 B）生成宫格分镜 JSON，用 `validate_storyboard.py` 机检，再用 `make_grid.py` 拼图。
5. **只做某一段**：直接说「只做分镜」「只写这三条的提示词」，技能不会强迫补齐前序。
6. **参考图被拦**：读 [`references/face-workarounds.md`](references/face-workarounds.md)（06 段技法），从五种规避法里选一种重做素材。

写提示词之前建议先过一遍 `SKILL.md` 的「铁律与核心公式」。生成或拼接出问题时，先查「排障速查」表。

---

# 第二部分 · 反着拆（工具）

## 为什么有这一套

生成端的工艺已经足够细，但**看到一条好片子想学它**时，手上只有「感觉」没有规格。人工拉片能看出用了什么景别、怎么运镜，但写不成可复制的提示词，也没法量化。

`tools/rv_*` 解决这件事：把一条已有视频拆成逐镜规格，再编译成能直接粘进即梦的提示词。

## 四段流水线

```
01 切分 ──→ 02 取证 ──→ 03 理解 ──→ 04 契约
切点/时码    帧/接触表    景别/运镜    分镜表
           音轨/字幕    光线/动作    提示词包
```

| 段 | 脚本 | 做什么 | 产物 |
|---|---|---|---|
| 01 | `rv_split.py` | 双引擎切点检测 | `shots.json`、`shots/` |
| 02 | `rv_evidence.py` | 每镜三帧、接触表、音轨、字幕、黑场静音 | `frames/`、`contact_sheet.png`、`evidence.json` |
| 03 | `rv_spec.py` | 生成看图任务单与 spec 骨架 | `review/review_plan.md`、`spec.json` |
| 04 | `rv_compile.py` | 校验并编译 | `storyboard.md`、`prompts/`、`reproducibility.json` |
| — | `rv_pipeline.py` | 串联四段，默认停在 03 | — |

### 01 切分：双引擎

| 引擎 | 依赖 | 硬切 | dissolve | fade-to-black |
|---|---|---|---|---|
| `scenedetect`（默认） | `pip install scenedetect` | ✓ | ✓ 中点 | ✓ 起点 + 中点配对 |
| `ffmpeg` | 无 | ✓ | 按峰宽估计 | 估计值 |

默认引擎合并三个检测器：**Content + Adaptive** 给硬切与 dissolve 中点，**Threshold** 专给 fade-to-black 起点。实测同一条 fade-to-black 素材，Threshold 报 2.56s、Content 报 3.04s，相距 0.48s——**单用任一个都会偏**。

指定 `--engine scenedetect` 但未安装时 exit 1 并明示缺什么，不静默换引擎。

### 02 取证：只产出能被核对的东西

每镜首/中/尾三帧、全片接触表、16kHz 单声道原轨、内嵌与外挂字幕、黑场与静音区间——每件都带 sha256。

`evidence.json` 里有 **`not_done` 字段**，列出本流程明确没做的事（人声分离、说话人分离、语音转写、运镜判定，均需外部模型）。这一字段防止下游把「没做」当成「做了且没问题」。

### 03 理解：agent 当 VLM

脚本不调任何视觉模型。它只做三件机器能做的事：按批切镜、列证据帧、生成 spec 骨架（语义字段留 `null`）。然后由会看图的 agent 填。

**分工铁律**：确定性归脚本（切点/时码/像素/哈希），感知归 agent（景别/运镜/光线/动作）。脚本从不猜语义——留空 04 段会拦，猜错会一路流到成片。

任务单里写死五条硬规则，其中最重要的两条：

- **单帧看不出运镜**。只能靠首/中/尾三帧对比推断，三帧差异不明显时必须填「固定」并在 `uncertain` 里说明。
- **只写看见的**。焦段、灯位、画外动作、台词——单帧里看不出来的，一律进 `uncertain`，不要编一个像样的答案。

### 04 契约：校验不过不编译

13 条机检规则，`--check` 与 `--apply` 分离，**有 ERROR 时拒绝编译**——半成品不流到下游。

关键几条：

| 规则 | 级别 | 判据 |
|---|---|---|
| 运镜三参数 | ERROR | 运镜非「固定」时，起点景别/终点景别/耗时缺一不可 |
| 空词 | ERROR | 命中 `biz_lint_prompt` 的词库（「电影感」「高级感」这类） |
| 走秀步态锁 | WARN | 走秀镜缺「脚跟先落地、左右脚严格交替」时自动补 |
| 全局画风 | ERROR | 为空则拦；短于 8 字报「疑似只有名字没有层描述」 |
| 禁止声称原提示词 | ERROR | 出现「原提示词」等措辞即拦 |

**负向词按目标模型能力给**：Seedance 无独立负向输入 → 折进正向可见描述，`negative` 置 `null` 并写明原因；generic 有独立负向则正常给。

### 用法

```bash
# 一次跑到 03 停，拿到看图任务单
python tools/rv_pipeline.py <视频>

# agent 看证据帧填 spec.json（observed.* 的 null 换成答案）

# 校验 → 编译
python tools/rv_compile.py <产物目录> --check
python tools/rv_compile.py <产物目录> --apply
```

产物默认落 `<视频目录>/_反推/<片名>/`。

依赖：`ffmpeg`/`ffprobe`；`pip install scenedetect` 启用默认切点引擎。

完整规范见 [`docs/视频反推流程-01到04.md`](docs/视频反推流程-01到04.md)。

---

# 第三部分 · 仓库

## 目录结构

```
.
├── SKILL.md                 主入口：十段路由、铁律、平台约束、排障、索引（触发示例 72 类）
├── references/              28 篇工艺文档，按场景加载
├── scripts/                 34 个工程脚本，全部带 selftest（技能本体）
├── tools/                   20 个工艺工具，全部带 selftest（实战沉淀，不参与技能安装）
├── examples/demo-multi-ep/  最小多集样例（v2 布局，同时用于兼容回归）
├── docs/                    22 份开发导航、工艺规范与调研档
└── .github/workflows/       CI：34 脚本自检 + 技能体检 + 触发评测 + CLI 契约 + 端到端 + 迁移往返
```

## `scripts/` 与 `tools/` 的分工

两套东西并存，职责不同：

| | `scripts/` | `tools/` |
|---|---|---|
| 来源 | 技能本体，随 `SKILL.md` 发布 | 真实生产线上沉淀的工艺 |
| 定位 | 通用能力，覆盖十段路由 | 具体工艺线的机检与生成 |
| 集成 | `studio.py check` 串联 | 独立调用，不依赖技能本体 |
| 同步 | `sync_entity.py` 会同步到技能实体 | **不在同步范围** |

**`biz_` 前缀不是装饰**：与 `scripts/` 同名的工具一律加该前缀，因为它们是**不同实现**而非版本差异。最典型的是 `check_script`——

- `scripts/check_script.py` 查**剧本**：集号、模板占位、@引用、钩子、台词预算
- `tools/biz_check_script.py` 查**分镜脚本**：素材绑定、机位、时序、画幅、@图编号

一个文件名装不下两个工具。完整说明见 [`tools/README.md`](tools/README.md)。

## 安装后的项目目录

```
<项目>/
├── studio.json              配置：form / title / aspect / model / episodes / layout
├── 00_project/              brief.md · project-status.md · routing.md · history/
├── 00_inbox/                用户上传资料登记
├── 01_story/                synopsis.md · characters.md · worldbuilding.md · 第N集/treatment.md
├── 02_script/第N集/剧本.md
├── 03_assets/               角色与场景参考图（文件名 = @引用名，根级全剧共用）
├── 04_performance/第N集/    acting-vNN.md
├── 05_shots/第N集/          sb.json · 定稿帧 · _manifest.json · 视频段/ · 成片/ · 尾帧.md
├── 06_prompts/第N集/        cinedance-vNN.md
└── 场景板/                  场景单数据（跨集共用）
```

三份控制文件里不写故事内容——它们是控制面（`brief.md` 项目常量、`project-status.md` 状态与过期标记、`routing.md` 本轮路由），创作产物在 01-06 各目录。

## scripts/ 脚本清单

| 脚本 | 用途 | 额外依赖 |
|---|---|---|
| `validate_storyboard.py` | 分镜 JSON 机检：数量、词数、字符上限、排除词、编号重复、词层告警，以及 **C11 场景覆盖对账**（剧本有场次而分镜漏场即 FAIL）；`--script` 传剧本启用对账 | 无 |
| `check_refs.py` | @引用与素材文件核对：断链、待补、闲置素材（v3 找 `03_assets/`，v2 回退 `素材/`） | 无 |
| `check_script.py` | 剧本机检：集号一致、模板占位、@清单、钩子与收尾、场次编号、台词时长预算 | 无 |
| `make_grid.py` | 本地拼宫格，支持 4/6/9/25 | Pillow |
| `init_project.py` | 多集项目脚手架：七目录骨架 + 集级子目录，幂等扩容 | 无 |
| `archive_old_docx.py` | 交付文档旧版归档 | 无 |
| `sync_entity.py` | 技能实体同步：备份、差异扫描、md5 复核 | 无 |
| `check_double_root.py` | 双根部署核对与补链 | 无 |
| `check_seams.py` | 接缝质量量化：SSIM、亮度、色相、饱和、运动持续性 | numpy、Pillow，抽帧需 ffmpeg |
| `qa_batch.py` | 一键验收：接缝检测加清单同源核对，输出底账 | numpy、Pillow，可选 ffmpeg |
| `manifest.py` | 分镜生成清单：提示词版本、参考图、场景 state、定稿状态；verify 含提示词 SHA-256 血缘比对 | 无 |
| `studio.py` | 工作室总控：建项目（七目录 + 三份控制文件，双形态，可带原著索引）、十段进度、门禁串联、改稿影响查询、成本视图、HTML 看板；新旧布局自动判别 | 无 |
| `short_plan.py` | 短视频脚本机检：口播字数区间、单镜下限、时间轴断档、钩子、发布包；`--target` 预算反推 | 无 |
| `check_scene_plates.py` | 场景板机检：字段、ID/state、政策冲突、光线、字数、敏感词、跨文件引用 | 无 |
| `lint_prompt.py` | 提示词词层机检：空词、运镜歧义、运镜三参数缺失、一镜多运镜、步态物理锁、完成态、负面词过量 | 无 |
| `gen_scene_sheet.py` | 场景单生成：数据单源渲染 md，可选调 article-format 出 docx | python-docx（出 docx 时） |
| `trim_clips.py` | 分镜统一裁切到整拍时长，帧精确 | ffmpeg |
| `concat_clips.py` | 分镜段拼接成片：参数一致性核对、流复制拼接、切点列表导出 | ffmpeg |
| `gen_script.py` | 脚本或文档的版本生成引擎，带命中数校验与回放 | 无 |
| `fix_table_pagination.py` | docx 分页修复：表格不跨页、表头重复、防孤行 | python-docx |
| `style_code_blocks.py` | docx 代码块后处理：底纹、左边框、防跨页拆断 | python-docx |
| `tts_voice.py` | 配音合成：按【角色｜profile_id】标注稿调本地 VoiceStudio 逐段出 mp3，读 studio.json 音色表 | 本地 VoiceStudio 服务（可选） |
| `task_ledger.py` | 生成任务台账与成本记账：submit/result/cancel 事件、recover 只查不重生成、report 汇总已花与浪费 | 无 |
| `impact_graph.py` | 改稿影响面依赖图：建「素材→镜→段」索引，query 直接给重出清单并推出成片需重剪 | 无 |
| `estimate_cost.py` | 成本前置估算：镜数 × 实测单价 + 重试余量，未知档位报错不猜 | 无 |
| `measure_ref.py` | 对标测量器：probe 测时长/切点/镜长，diff 与自家成片同一把尺对照 | ffmpeg、ffprobe、numpy、Pillow |
| `review_check.py` | 审查记录格式机检：结论四档自洽、每条有证据、PROVISIONAL 须写明缺什么 | 无 |
| `review_ledger.py` | **视觉验收账本**：每镜登记一次审阅（看了哪个文件、结论、问题），未审阅或判定 fail 未复检的镜不予通过；`gate` 子命令做定稿门禁 | 无 |
| `novel_index.py` | 原著结构索引：章节切分、情节点带 quote+offset 可回查、分集区间建议 | 无 |
| `check_skill.py` | **技能自身体检**（其余脚本查项目产物，它查技能本体）：front-matter 白名单、孤儿引用、脚本索引覆盖、死链、长文 TOC、CI YAML 合法性 | 无（YAML 校验需 PyYAML，缺失则跳过） |
| `check_contract.py` | **CLI 契约机检**：关键脚本无参必须 exit 2、exit 0/1 时 `--json` 必须可解析 | 无 |
| `migrate_storyboard.py` | 老分镜补 `scene_id`（C11 对账前置）：显式 `--segments` 或 `--infer` 均分（标注为猜测）、默认干跑、`--apply` 自动备份 | 无 |
| `run_trigger_eval.py` | 触发评测：description 与触发话术表自洽（落点非空、文件真实存在、关键词覆盖）；`--live` 需 claude CLI | 无（`--live` 需 claude CLI） |
| `add_toc.py` | 维护脚本：给 >100 行 reference 批量补目录（幂等） | 无 |

## tools/ 工具清单

| 脚本 | 用途 |
|---|---|
| `rv_split.py` | 视频反推 01 切分：双引擎切点检测（默认 PySceneDetect，`--engine ffmpeg` 零依赖退路） |
| `rv_evidence.py` | 视频反推 02 取证：每镜三帧、接触表、音轨、字幕、黑场静音 |
| `rv_spec.py` | 视频反推 03 任务单：看图任务单与 spec 骨架 |
| `rv_compile.py` | 视频反推 04 契约：13 条校验 + 编译分镜表与提示词包 |
| `rv_pipeline.py` | 视频反推串联：四段一键跑，默认停在 03 |
| `rv_common.py` | 视频反推共享底座：ffprobe 封装、时间码、sha256 |
| `biz_check_script.py` | 走秀分镜脚本句法机检 |
| `biz_lint_prompt.py` | 提示词词层机检（带走秀线专属步态锁与运镜三参数） |
| `biz_check_seams.py` | 成片接缝六指标量化 |
| `biz_qa_batch.py` | 一键验收：接缝量化 + 清单同源 |
| `biz_manifest.py` | 生成清单（含场景 state） |
| `biz_check_scene_plates.py` | 场景板机检 |
| `biz_gen_scene_sheet.py` | 场景单生成 |
| `biz_gen_script.py` | 脚本版本生成引擎 |
| `biz_trim_clips.py` | 分镜统一裁切到整拍时长 |
| `biz_archive_old_docx.py` | docx 旧版归档 |
| `biz_fix_table_pagination.py` | docx 表格分页修复 |
| `biz_style_code_blocks.py` | docx 代码块底纹与防跨页 |
| `fit_table_columns.py` | docx 表格列宽按内容重排 |
| `biz_check_double_root.py` | 技能双根核对与补链 |

## 依赖

```bash
pip install pillow numpy python-docx
```

ffmpeg 仅 `check_seams.py`、`qa_batch.py`、`trim_clips.py`、`concat_clips.py`、`measure_ref.py` 的实拍部分与全部 `rv_*` 需要，缺失时相关检查会自动跳过。

视频反推的默认切点引擎另需：

```bash
pip install scenedetect
```

## 示例项目

`examples/demo-multi-ep/` 是一套能直接跑通的最小多集项目，包含占位素材、剧本和分镜 JSON。它同时也是 v2 布局的兼容夹具：

```bash
python scripts/validate_storyboard.py "examples/demo-multi-ep/第1集/分镜/sb.json"
python scripts/check_refs.py examples/demo-multi-ep
python scripts/check_script.py examples/demo-multi-ep
python scripts/studio.py status examples/demo-multi-ep     # 应显示「布局 旧多集布局」且上游四段可跳过
python scripts/studio.py check  examples/demo-multi-ep     # 应全部 PASS
```

## 自检

每个脚本都带 `--selftest`，改动后逐个跑一遍（与 CI 同一清单）：

```bash
# 技能本体：34 个
for s in validate_storyboard check_refs check_script init_project make_grid \
         archive_old_docx sync_entity check_double_root check_seams \
         fix_table_pagination qa_batch manifest trim_clips concat_clips \
         gen_script check_scene_plates gen_scene_sheet style_code_blocks \
         lint_prompt studio short_plan tts_voice estimate_cost task_ledger \
         impact_graph measure_ref review_check review_ledger novel_index \
         check_skill check_contract migrate_storyboard add_toc run_trigger_eval; do
  python "scripts/$s.py" --selftest || echo "FAIL $s"
done

# 工艺工具：20 个
for f in tools/*.py; do
  python "$f" --selftest || echo "FAIL $f"
done
```

CI 在推送到 main 和 PR 时跑六步：

| 步骤 | 检查什么 |
|---|---|
| 34 脚本 selftest | 每个脚本的内置断言 |
| `check_skill.py` | 技能本体：front-matter 白名单、孤儿引用、脚本索引覆盖、死链、长文 TOC、CI YAML 合法性 |
| `run_trigger_eval.py` | description 与 72 条触发话术自洽（落点非空、文件真实存在、关键词覆盖） |
| `check_contract.py` | CLI 契约：关键脚本无参必须 exit 2、exit 0/1 时 `--json` 必须可解析 |
| demo 端到端 | 样例项目跑通全部门禁（含 `status --json`） |
| 分镜迁移往返 | C11 漏场检出 → 迁移 → 零告警的完整闭环 |

## 环境要求

Python 3.9 及以上，Windows、macOS、Linux 均可。技能本体是纯 Markdown，任何支持 Agent Skill 机制的工具都能加载，包括 Claude Code、ZCode、Codex 等。生成环节需要即梦（Seedance）平台账号，具体积分消耗与平台限制见 [`references/jimeng-seedance-2.5.md`](references/jimeng-seedance-2.5.md)。

## 许可证

MIT，详见 [LICENSE](LICENSE)。
