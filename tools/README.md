# tools/ · 生产实践沉淀的工具集

本目录与 `scripts/` **不是同一套东西**，两者并存但职责不同：

| | `scripts/` | `tools/`（本目录） |
|---|---|---|
| 来源 | 技能本体，随 SKILL.md 发布 | 真实生产线上沉淀的工具 |
| 定位 | 通用能力，覆盖十段路由 | 具体工艺线的机检与生成 |
| 形态 | 33 个脚本，`--json` + 退出码契约 | 20 个脚本，`--selftest` + 干跑默认 |
| 集成 | `studio.py check` 串联 | 独立调用，不依赖技能本体 |

## 命名规则（重要）

`tools/biz_*.py` 的 **`biz_` 前缀不是装饰**：它与 `scripts/` 下同名脚本是**不同实现**，不是版本差异。

最有代表性的是 `check_script.py`：

- `scripts/check_script.py` — **剧本台机检**：集号一致、模板占位、@引用清单、钩子收尾、场次编号、台词时长预算
- `tools/biz_check_script.py` — **走秀分镜脚本句法机检**：素材绑定、机位、时序、色调、画幅、@图编号

两者都叫 check_script，但一个查剧本、一个查分镜，**一个文件名装不下两个工具**。这正是 `biz_` 前缀存在的理由。

其余同名脚本同理：`biz_manifest.py` 记生成清单（含场景 state），`scripts/manifest.py` 是技能侧清单；`biz_lint_prompt.py` 带走秀线专属的步态锁与运镜三参数检查，`scripts/lint_prompt.py` 是通用词层检查。

## 两个工具族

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

### 二、工艺线工具（`biz_*` + `fit_table_columns`，14 个）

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

2026-11-30 实测：20 个工具中 19 个 PASS。`biz_check_script.py --selftest` 依赖特定分镜脚本样本，在无样本环境下报「未找到分镜脚本」属已知行为，非缺陷。

## 与技能本体的关系

本目录工具**不参与**技能安装。`sync_entity.py` 只同步 `SKILL.md`／`references/`／`scripts/`／`examples/` 等技能面文件，`tools/` 不在同步范围。

若要复用某个工具到技能里，需按 `scripts/` 的接口约定改造（`--json` 输出 `{ok, findings[], summary}`、退出码 0-4 语义），不能直接搬——两边的契约不同。
