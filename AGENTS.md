# 项目级 Agent 规则 · AI-Short-Drama-Studio

> 本文件是项目级注入（每会话自动进入）：只管「本项目特有信息 + 承载指针」，通用义务不复述（单一权威=注入核心）。由工作流「项目承载检查」创建（2026-10-12）。

## 回指（强制字段）
- 完整纪律（判级/红线/必问/开工四步/GATE/检索端口）权威=注入核心与 SKILL.md；按需以 Skill 工具加载「shisan-xinuo-workflow」（注册名），本文件在场但 Skill 未在场 → 先加载再继续。
- 会话末：更新 `memory/agent-log.md`（流水区+状态段）后离开——不更新=交接断链。

## 迷你流程骨架（注入核心缺席时的最小执行序）
- 开工四步：复述 → 承载检查 → 记忆对齐（读 agent-log 状态段一屏）→ 判级（L1 直做 / L2 记录做 / L3 先问）。
- 每轮首产物=复述（新任务全量三行；追加/继续一行）；状态行 `Context: state=… L=… confirm=…`。
- 收尾：GATE 单行 12 字段**只写入 `memory/agent-log.md` 流水区**，不进面向用户回复（用户当次点名索要才贴）；agent-log 流水一行+状态段刷新。
- 红线三条：密钥绝不落盘｜重大改动先回滚点｜不假实现（未验证显式标注）。

## 项目纪律（本项目特有）
- **仓库定位**：公开技能仓库——发布物=技能本体（`SKILL.md` / `references/` / `scripts/` / `README.md` / `LICENSE`），另含 `tools/`（26 个生产线沉淀工具，`biz_*` 前缀表示与 `scripts/` 同名但不同实现，非技能本体能力，`SKILL.md` 不引用）；`memory/` 为本地承载（已从版本控制排除），`docs/` 为开发导航（含 8 份工艺文档）。
- **版本与提交**：版本号以 `SKILL.md` front-matter `version` 为准（历史变更记 `SKILL.md` 的「更新记录」节，不再单独维护 CHANGELOG 文件）；提交遵守仓库惯例 `<类型>(<范围>):〈动词开头描述〉`（如 `feat(skill): v1.6.0 …`，类型前缀跟随历史 feat/fix/docs/refactor/chore）；push=对外发布（L3，须用户确认）。
- **验证基线**：改动技能后跑三十四脚本自检 `python scripts/validate_storyboard.py --selftest`（另三十三件 check_refs/check_script/init_project/make_grid/archive_old_docx/sync_entity/check_double_root/check_seams/fix_table_pagination/style_code_blocks/qa_batch/manifest/trim_clips/concat_clips/gen_script/check_scene_plates/gen_scene_sheet/lint_prompt/studio/short_plan/tts_voice/estimate_cost/task_ledger/impact_graph/measure_ref/review_check/review_ledger/novel_index/check_skill/check_contract/migrate_storyboard/add_toc/run_trigger_eval 同法）全过再提交；`make_grid.py` 需 Pillow，`check_seams.py`/`measure_ref.py` 需 numpy/Pillow（实景抽帧另需 ffmpeg，无则跳过），`style_code_blocks.py` 需 python-docx。CI（`.github/workflows/selftest.yml`）在 push 时自动跑同样三十四件 + `examples/demo-multi-ep/` 端到端回归（qa_batch/trim_clips/concat_clips/measure_ref 在无 ffmpeg 环境自动跳过实拍部分；tts_voice 的 selftest 不联网，只有实跑合成才需要本地 VoiceStudio）。`tools/` 是生产线沉淀，不属技能本体自检基线，单独跑 `for f in tools/*.py; do python "$f" --selftest; done`：25 PASS + `biz_check_script.py` 因依赖未入库的 `源稿/` 生产样本而报「未找到分镜脚本」（上游 PR #11 已声明的已知行为）；`rv_*` 需 `scenedetect`（`pip install scenedetect`）与 ffmpeg，`rc_*` 只需 ffmpeg。
- **技能实体同步面**：本工作区=开发源；本机技能实体 `<SKILL_ROOT>/ai-short-drama-studio` 为静态复制（非 git）。发版后同步用 `python scripts/sync_entity.py <实体目录>` 一键完成——自动备份（回滚点落本机备份目录，可用 `--backup-dir` 指定）→ 差异扫描 → 同步 → md5 复核；`--dry-run` 预演。排除项=承载与仓库级资产（AGENTS.md/docs/memory/.github/examples/.git/__pycache__，列表维护在脚本顶部 EXCLUDE 常量），不入实体。**已于 2026-11-30 同步至 `6df281b`**（v3.1.0 之上并入上游 4 提交：tools/ 工具集 20 脚本 + `scripts/review_ledger.py` + `check_seams` 转场判定 + `measure_ref spec` 子命令；技能面 87 件 md5 全等，新增 22 / 更新 4；实体侧 34 脚本 selftest 34/34 PASS、tools 19/20 PASS（`biz_check_script` 缺 `源稿/` 样本属已知）；备份 `~\.agents\skill-backups\20261130-180439-ai-short-drama-studio-pre-sync`。上一版记录：2026-11-26 同步至 v3.1.0，技能面 65 件，备份 `20261126-193641`）。**当前为单根部署**：实体只在 `.agents/skills/ai-short-drama-studio`，`.zcode/skills` 下没有该技能，故 `check_double_root.py` 不适用。历史上曾为双根（硬链同源），若日后恢复双根，注意 sync_entity 对新增文件会在两侧各自复制而断链——同步后跑 `python scripts/check_double_root.py <左根> <右根> --fix` 补齐（只修内容相同非硬链；内容不一致只报告）。
- **v2.0.0 工作室化重构（2026-10-27）**：骨架由「三路线」改为「五工位流水线」，新增 `references/studio-workflow.md` 与 `scripts/studio.py`（init/status/check/board）；视觉规格留档 `docs/design-specs/studio-board.md`。
- **v2.1.0 双形态（2026-10-27）**：新增短视频形态（`studio.py init --form short`）、`scripts/short_plan.py` 口播时长预算机检、`references/short-video-studio.md` 短片工艺；通用机制四条（单镜 1.5s 下限 / 否定配正向清单 / 追问四失效防御 / 发布包装属交付）进铁律，两种形态共用。
- **v3.0.0 十段弹性路由（2026-11-16）**：骨架由「五工位顺序流水线」扩为「十段弹性路由」（01 概念 / 02 角色 / 03 世界观〔可选〕/ 04 分场 / 05 剧本融合 / 06 资产 / 07 表演〔可选〕/ 08 分镜提示词 / 09 出片 / 10 后期发布），四种入口模式（全流程 / 单阶段 / 接力 / 修订）；目录改七目录 + 集级子目录（`00_project/ 00_inbox/ 01_story/ 02_script/ 03_assets/ 04_performance/ 05_shots/ 06_prompts/` + `场景板/`）；新增五篇 references（stage-router / concept-anchor / worldbuilding-rules / treatment-audit / performance-craft）；`studio.py` 加布局解析层（新旧布局自动判别，v2 项目不迁移）；`init_project.py` 改七目录；`impact_graph`/`concat_clips`/`check_script`/`check_refs` 加双布局兼容。方案档 `docs/refactor-ten-stage.md`；吸收来源为 AI STUDIO 洋子课程包（其九个 film-* 技能不搬入，只取方法与模板；品牌词与空词按本项目口径改写）。
- **v2.8.0 七项能力补齐（2026-11-12）**：按 `docs/implementation-plan-p0-p2.md` 三批实施——新增六个脚本（`task_ledger.py` 任务台账与成本记账 / `impact_graph.py` 改稿影响面依赖图 / `estimate_cost.py` 成本前置估算 / `measure_ref.py` 对标测量器 / `review_check.py` 审查记录格式机检 / `novel_index.py` 原著结构索引）+ 两篇 references（`review-rubric.md` 27 条审查规则 / `novel-adaptation.md` 原著改编职责切分）；`manifest.py` 加 `prompt_sha256` 提示词血缘（原先唯一能被「忘升版号」绕过的门禁）；`studio.py` 增成本视图、`--impact` 查询、`init --novel`、审查与原著软提示。脚本 22→28。**未实施**：P0-3 第二阶段的质量评估门禁（`quality_gate.py`），需真实多版本产出校准。
- **v2.7.0 剧本台机检（2026-11-09）**：新增 `scripts/check_script.py`——S1 可解析（UTF-8/GBK 自动识别）、S2 集号与目录一致、S3 模板占位残留、S4 @引用清单、S5/S6 钩子与收尾是否敷衍、S7 场次编号连续、S8 台词时长预算（4.3 字/秒折算）、S9 空场；`studio.py check` 串入剧本台（短剧形态逐集跑，短视频形态仍走 short_plan），check 项 3→4 类。补齐五工位里最后一个没有脚本落点的工位。
- **v2.5.0 工艺词典层（2026-11-01）**：资源包（31 份漫剧提示词资料）深读后补四篇 references——`camera-grammar.md`（运镜三参数：起点景别/终点景别/耗时，模型用值与设计自用值分离，情绪化运镜十式、视角层级、九类特殊场景）、`visual-lexicon.md`（画风三层：线条/上色/色板，十种画风写法、画风词转写对照、光影三件套与六种情绪光、背景六段式）、`character-design.md`（设定卡七段、跨镜五维审查）、`publish-ops.md`（三平台差异、字幕封面参数、情绪调色、发布前六查、发布后三指标与归因顺序）。`lint_prompt.py` 新增运镜三参数缺失告警（selftest 加一项）。**吸收原则**：资源包通篇堆 8K/电影感/超精细，与本项目空词 FAIL 判定正面冲突，故只取其结构与参数、弃其空词；已有更严格规定处（分镜组、镜头连续性、否定三改法、三层工艺分离）只补强不替换。
- **人物替换提示词写手（2026-12-02 装）**：`h3-ref2va-subject-replace`，落全局技能根 `~/.agents/skills/`（3 件 / 36K，**非本仓发布物**，`sync_entity.py` 不同步它）。触发＝参考图 + 源视频 + 换人/换背景；产出**中文单段 · 分号串联**（Ref2VA 定版格式，见其 `references/format-spec.md`）。两条硬约束：**确认「哪张图换画面里谁」之前不许动笔**；`<Picture N>` 按工作流「加载图像」节点的实际排列定，不是附件上传先后。**单一写手（硬）**：本技能是全项目唯一的人物替换提示词写手——手动粘贴与 `rc_*` 流水线的 `提示词/NNN.txt` 都用它的中文单段格式；早期英文六段（`subject_definitions`/`summary`/`retention_analysis`/`detailed_description`/`overall_soundscape`/`non_diegetic_music`）已于 2026-12-02 废弃，`tools/rc_check.py` 会把六段稿判为缺角色卡句并打回。帧数口径两边一致（技能 `17n+5` ≡ `rc_common.FRAME_BASE=22 / STEP=17`）。上游 `h3-video-edit-analysis`（切点、人声进入点、分段、AddGuide 接续）本机未装，单段成稿不需要，拆长镜头时再补。
- 权威源顺序：注入核心 → shisan-xinuo-workflow SKILL.md → 本文件 → `docs/project-info.md`。

## 项目承载（已就绪）
- `memory/agent-log.md`：一档制四区（状态段/教训区/偏好段/流水区；本地留档，不入库）。
- `docs/project-info.md`：六节索引（模块表带关键词锚定列，细则 #275）。
