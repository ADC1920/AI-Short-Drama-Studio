# ai-short-play-video-creation 适配核验

> 建档 2026-10-10 12:32:38 ｜ 修订 2026-10-10 12:34:36（技能不入工作区）；2026-10-10 15:55:53（技能版本更至 v1.6.0：即梦 2.5 实查知识回流推送 GitHub）；2026-10-15（技能版本更至 v1.9.2：从上游仓拉取 9 提交同步，新增 FACS 微表情/情绪节拍/打戏预演三档与 sync_entity 工具）；2026-10-15（v1.9.3：双根核对工具 check_double_root 回流上游仓并推送 commit 5f2aa12，双根实体同步至 26 件全硬链）；2026-10-15（v1.10.0：参考四个开源项目的六项更新——对标参考流程/成片机检三查/发布包装/词锚定迭代/预算三步账/代码渲染指针，推送 commit ae0e7c9，经独立 critic 复检修复后落地）｜ 技能版本 v1.10.0 ｜ 回指项目规则 AGENTS.md「AI 视频技能与适配」节

## 1 技能位置与加载

- 技能保持用户级全局安装，不纳入工作区（2026-10-10 用户明确，工作区副本已移除）：
  - `C:\Users\21940\.zcode\skills\ai-short-play-video-creation`（平台实际加载）
  - `C:\Users\21940\.agents\skills\ai-short-play-video-creation`（跨工具共享副本）
- 两份内容完全一致（v1.10.0，26 文件）；经核验两副本文件为硬链接同源（同一物理文件，编辑工具改写可能断链，编辑后应复核）；技能修改与升级在用户级进行
- 参考：ZCode 技能发现顺序为用户级 `.zcode` → 用户级 `.agents` → 工作区级，同名技能只加载第一顺位；本技能为全局技能，不绑定本工作区

## 2 适配核验结果（全部实测）

| 核验项 | 结果 | 证据 |
|---|---|---|
| 副本完整性 | 通过 | 26/26 文件两份一致，无缺文件（v1.10.0 复核，2026-10-15） |
| 路径独立性 | 通过 | 全文件无绝对路径与用户名硬编码，可随用户环境迁移 |
| 脚本自测 | 7/7 通过 | validate_storyboard / make_grid / check_refs / init_project / archive_old_docx / sync_entity / check_double_root `--selftest` 全部 PASS，exit=0（Python 3.14.7，2026-10-15 v1.10.0 复跑） |
| 中文空格路径 | 通过 | make_grid 拼接 `_render` 九张图（路径含中文与空格）输出 3×3 拼图 1.99 MB |
| 图像依赖 | 就绪 | Pillow 12.3.0 |
| 视频依赖 | 就绪 | ffmpeg 6.1.1，transition-editing「本机落地命令」可用 |
| 音频依赖 | 缺 | edge-tts 未安装；声音模块 TTS 落地需 `python -m pip install edge-tts`；当前项目无配音需求，按需再装 |
| 中文输出编码 | 已定位并解决 | 脚本 stdout 为 UTF-8，pwsh 控制台按 GBK（gb2312）捕获导致乱码；跑脚本前设 `$env:PYTHONIOENCODING="gbk"` 全链正常（实测）；不影响任何生成文件 |

## 3 项目工序 × 技能模块对照

| 项目工序（AGENTS.md 产出流程） | 技能模块 | 用法 |
|---|---|---|
| 剧本先行 | 策划层用 `onlyshot-drama` 技能，本技能管素材与出片 | 剧本 → 分镜 → 出片链条 |
| 素材换背景（统一秀场） | `references/asset-workflow.md`（锚点法、ref 数量红线）、`references/frame-industrial.md`（三层工艺分离） | 先换背景后生成，花型对照「图1」验收 |
| 图生视频（5 秒档） | SKILL.md 铁律（清单式提示词、@引用锁定）、排障速查 | 按项目提示词脚本 v2 口径 + 技能排障表 |
| 人脸与内容审核拦截 | `references/face-workarounds.md`（路线 C 五法） | 素材被拦时套用 |
| 剪映剪辑 | `references/transition-editing.md`（抽帧、掐头去尾、拼接本机命令）、`references/audio-voice.md`（四轨与 BGM 参考） | 拼接跳帧等问题的帧精确处理 |
| 成片归档 | `references/continuity-log.md`（台账轻量使用） | 可选 |

## 4 口径差异清单（技能默认 vs 本项目）

| 项 | 技能默认 | 项目口径 | 处置 |
|---|---|---|---|
| 视频平台 | Seedance 2.0 / 2.5 实测口径 | **本机以即梦 Seedance 2.0 Fast（VIP 档）为主、2.5 备用**（2026-10-11 用户明确）；2.5 规则档 `docs/即梦Seedance2.5-规则与限制.md` 保留备用 | 平台硬约束表作参考；2.0 Fast 口径以本机 CLI 实查为准（时长 4–15s、720p、提示词 ≤4000 字符、参考图 ≤9；2.5 规格备用：4–30s、提示词 ≤15000） |
| 生成时长 | 4–15 秒档位说明 | 统一 5 秒档 | 只用 5 秒档（2.0 Fast 支持 4–15s，按项目锁定 5s） |
| 提示词长度经验 | 1300–1500 字符上限（更早平台口径） | 2.0 Fast 上限 4000 字符（2.5 备用上限 15000） | 以精确不堆砌为原则，不受旧上限约束 |
| 画幅 | 主流 9:16，横屏备用 | 按批次定：10.08 批次 16:9 横版；10.15 批次 9:16 竖版/720p（2026-10-14 更新） | 按当前批次口径执行 |
| 项目结构 | 根 `素材/` + 每集三件目录 | 承载根与交付目录分离，用户自建视频项目文件夹 | 多集结构不套用，`init_project.py` 不用 |
| 画面文字 | 允许显式声明生成必要文字 | 红线：画面不出现文字，字幕一律后期 | 项目优先 |
| 交付形态 | 输出提示词与脚本等通用 | 只交付 docx（P-04） | 技能输出物一律并入 docx 脚本 |
| 真实人脸 | 拦截规避 | 素材为真人模特图、成片主体为 AI 虚拟形象，不使用真实第三方人脸 | 路线 C 过审与项目红线并行遵守 |

## 5 调用的正确姿势

- 脚本调用（中文输出正确姿势，实测有效）：
  `$env:PYTHONIOENCODING="gbk"; python <技能目录>\scripts\<脚本>; Remove-Item Env:PYTHONIOENCODING`
- 常用入口：旧版归档 `archive_old_docx.py`（交付固定流程）、宫格 JSON 机检 `validate_storyboard.py`、拼图 `make_grid.py`、@引用核对 `check_refs.py`、双根核对 `check_double_root.py`（技能维护用）（多集脚手架 `init_project.py` 本项目不用）
- 技能升级同步姿势（2026-10-15 固化，v1.7.2→v1.9.2 与 v1.9.3 两轮实战走通）：①拉取克隆 `git -C C:\Users\21940\.zcode\tmp\manju-push pull origin main`（直连有效，勿经 127.0.0.1:443 反代）②`python scripts\sync_entity.py <技能实体根>` 对 `.zcode` 与 `.agents` 两个根各跑一次（自动 pre-sync 备份 + md5 复核）③补新增文件硬链——脚本已随技能面部署到实体、可自动推导双根：`python "C:\Users\21940\.zcode\skills\ai-short-play-video-creation\scripts\check_double_root.py" --fix`（sync_entity 新增文件在两根会各自复制、断链；工作区 `tools/` 同源副本需显式传左右根）④对实体复跑七脚本 `--selftest` 基线
- 依赖缺失时的补装：`python -m pip install edge-tts`（仅配音需求时）
