# AI 短剧 / 短视频工作室

[![selftest](https://github.com/ADC1920/AI-Short-Drama-Studio/actions/workflows/selftest.yml/badge.svg)](https://github.com/ADC1920/AI-Short-Drama-Studio/actions/workflows/selftest.yml)

一个 Agent Skill：把剧本做成片，也把别人的片拆成规格。

- **正着做** — 想法 / 梗概 / 剧本 / 小说 → 概念、剧本、资产、分镜、提示词、出片、发布。十个阶段各自独立，从任意一段进入。
- **反着拆** — 一条视频 → 逐镜规格 + 可复用提示词。四段流水线：切分 / 取证 / 理解 / 契约。

两条链路互补：拆出规格，再做成自己的片。

---

## 为什么用它

AI 短剧的难点不在单个镜头，在两处：

**镜头之间** 角色换脸、画风漂移、转场跳帧、参考图过审。返工成本远高于前期把分镜做扎实。

**阶段之间** 手上已有终稿却被要求先写概念；只想改第 8 场，却不知道哪些镜头要重出、积分花了多少。

对应五个设计：

| 做法 | 解决什么 |
|---|---|
| 分镜先行 | 镜号、时长、转场、声音一次规划，再进生成 |
| 素材锚定 | 角色/场景各一套参考图，镜头一律 `@素材名` 引用，不靠文字描述 |
| 关键帧前置 | 构图在静态图上解决，把昂贵视频生成压到最少 |
| 入口弹性 | 十段各有最小输入，缺什么只问什么 |
| 结果可机检 | 结构、引用、血缘、接缝、成本、改稿影响面都有脚本量化 |

## 十段路由

| # | 阶段 | 产物 | 门禁 |
|---|---|---|---|
| 01 | 概念锚定 | `01_story/synopsis.md` | 一句话故事能复述且带得出代价 |
| 02 | 角色圣经 | `01_story/characters.md` | 三维表齐，无同型人物 |
| 03 | 世界观（可选） | `01_story/worldbuilding.md` | 限制真拦住过主角 |
| 04 | 分场大纲 | `01_story/第N集/treatment.md` | 每场有转折，无纯解说场 |
| 05 | 剧本融合 | `02_script/第N集/剧本.md` | `check_script.py` 无错误 |
| 06 | 资产与场景板 | `03_资产/`、`07_场景板/` | `check_refs.py` 无断链 |
| 07 | 表演层（可选） | `04_表演/第N集/acting-vNN.md` | 五支柱自检 |
| 08 | 分镜与提示词 | `07_分镜/`、`08_提示词/` | `validate_storyboard.py` PASS |
| 09 | 出片与台账 | `07_分镜/*/视频段/` | `ledger_check.py` 通过 |
| 10 | 后期与发布 | 成片 + 发布包 | `qa_batch.py` 通过，真看过 |

04 分场、05 剧本、07 表演、08 分镜、09 出片按集分摊；其余全剧一份。

### 四种入口

| 模式 | 怎么说 | 行为 |
|---|---|---|
| 全流程 | 「从零做一部 60 秒竖屏悬疑」 | 01→10，每段停下等确认 |
| 单阶段 | 「只做分镜」 | 直接进，不补前序 |
| 接力 | 「以我上传的剧本为准」 | 登记权威输入，从资料能支持处进入 |
| 修订 | 「回到第 8 场改，别重做下游」 | 旧版进 `history/`，只标下游过期 |

## 常用命令

```bash
python scripts/studio.py init <目录> --episodes 24         # 建项目（七目录 + 控制文件）
python scripts/studio.py status <目录>                     # 扫盘出进度、焦点段、改稿提示
python scripts/studio.py check  <目录>                     # 跑全部门禁
python scripts/ledger_check.py  <目录>                     # 账本机检（段门禁/版本链/首帧）
python scripts/impact_graph.py  query <目录> --asset @顾寒   # 改这个角色要重出哪些段
python scripts/concat_clips.py  <视频段目录> --apply        # 拼接（只拼已审核采用的段）
```

完整命令见各脚本头部 docstring，全部支持 `--selftest`。

## 安装

目录名必须与技能 `name` 一致（`ai-short-drama-studio`）：

```bash
git clone https://github.com/ADC1920/AI-Short-Drama-Studio.git ~/.agents/skills/ai-short-drama-studio
```

Windows PowerShell 用 `$env:USERPROFILE\.agents\skills\ai-short-drama-studio`。也可克隆到任意位置再复制进技能扫描目录（`~/.agents/skills/`、`~/.claude/skills/`）。技能本体无运行时依赖；脚本按需另装（见「依赖」）。

装好后对助手说「从零开始做一部短剧」或「只做这三条的分镜」即可。

---

## 反着拆：四段流水线

把已有视频拆成可复用的分镜规格。**确定性归脚本，感知归 agent**——脚本从不猜语义。

| 段 | 脚本 | 做什么 |
|---|---|---|
| 01 切分 | `rv_split.py` | 双引擎切点检测（PySceneDetect / ffmpeg） |
| 02 取证 | `rv_evidence.py` | 每镜三帧、接触表、音轨、字幕、黑场静音 |
| 03 理解 | `rv_spec.py` | 生成看图任务单，语义字段留空待填 |
| 04 契约 | `rv_compile.py` | 校验 spec 后编译分镜表与提示词包 |

```bash
python tools/rv_pipeline.py <视频>          # 跑到 03 停，交任务单
# agent 看证据帧填 spec.json
python tools/rv_compile.py <产物目录> --check
```

留空的语义字段不填，04 段会拦——猜错会一路流到成片。

---

## 仓库结构

```
SKILL.md             技能本体（十段路由 + 触发示例）
references/          30 篇工艺文档（运镜、画风、表情、分镜图、审查规则…）
scripts/             37 个脚本，全部带 --selftest
tools/               20 个生产线工具（rv_* 反推 / biz_* 工艺线），非技能本体
examples/            示例项目
```

`scripts/` 与 `tools/` 是两套东西：前者随技能发布、覆盖十段；后者是真实产线沉淀，独立调用。同名脚本实现不同（如 `check_script.py` 查剧本、`biz_check_script.py` 查分镜脚本句法），`biz_` 前缀即此意。

### 依赖

脚本按需装，不是必需：

```bash
pip install pillow numpy python-docx    # make_grid / check_seams / measure_ref / style_code_blocks
pip install scenedetect                 # rv_* 默认切点引擎（未装可用 --engine ffmpeg）
```

`ffmpeg` / `ffprobe` 用于接缝量化、切分、拼接、反推取证。

## 自检

```bash
for s in scripts/*.py; do python "$s" --selftest || echo "FAIL $s"; done
```

CI 在推送到 main 和 PR 时跑六步：37 脚本 selftest / 技能体检 / 触发评测 / CLI 契约 / 示例端到端 / 分镜迁移往返。

## 许可证

MIT
