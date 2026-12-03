# -*- coding: utf-8 -*-
"""02 段 · 出活任务单：把「看片写提示词」这件事拆成 agent 能分批吃下的任务。

分工（与 rv_spec 同一个判断）：脚本只准备确定性材料，语义交给 agent。
  · 脚本做：按段抽首/中/尾三帧、写六段骨架、分批列清单、标出哪些段用原片；
  · agent 做：看帧、按骨架逐段填写 Subject 定义与动作描述；
  · 脚本不猜：骨架里的语义位置一律写 TODO，rc_check 会拦住没填的。

为什么骨架不直接生成提示词：外貌必须按使用者自己的参考图写，且必须逐段
重写（老包里 100 份现成提示词被明令禁止照搬）。自动拼出来的提示词看似
省事，实际是把「换个坑踩」当成了自动化。

用法：
  python tools/rc_plan.py <项目目录>
  python tools/rc_plan.py <项目目录> --batch-size 5
  python tools/rc_plan.py <项目目录> --only 003 004
  python tools/rc_plan.py --selftest

产物：
  <项目>/review/review_plan.md   分批任务单（人读，喂给 agent）
  <项目>/review/frames/NNN_*.jpg  每段三帧证据
  <项目>/提示词/NNN.txt           六段骨架（已有内容时不覆盖）
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rc_common as RC          # noqa: E402
import rv_common as C           # noqa: E402

DEFAULT_BATCH = 5
FRAME_POINTS = (("first", 0.06), ("mid", 0.5), ("last", 0.94))

# 提示词契约：六段式英文（viggle-remake-prompt 定版格式）。
# 依据：新一采工作流条件节点 QiuRemakeConditioning6Refs.prompt 的 tooltip
# 明确写「The six-section prompt, used verbatim」——模型原样吃这六段。
# 中文单段契约已于 2026-12-03 作废。
#
# 骨架里的字面串就是 rc_check 的判定依据，两处必须一致。
SUBJECT_TPL = ("<Subject {n}> replaces [TODO the identifiable source character "
               "(clothing-based), using <Picture {n}>: TODO 5~11 项外观，逗号分隔，"
               "每项「名词 + 主色」].")
SUMMARY_TPL = ("[video editing + character replacement] Replace [TODO confirmed targets] "
               "with [TODO assigned subjects]. Preserve [TODO verified performance, "
               "framing, cuts, setting, and source audio]. Remove source watermarks, "
               "channel handles, and account overlays.")
RETENTION_TPL = ("<Video 1> (source video editing): partially_preserved - "
                 "preserve [TODO specific source elements]; replace [TODO confirmed "
                 "appearances]; remove [TODO source overlays].\n"
                 "{pics}"
                 "<Subject 1>: fully_preserved - [TODO consistent target identity "
                 "and clothing-state continuity].")
PIC_RETENTION_TPL = ("<Picture {n}>: reference - [TODO assigned appearance or actual "
                     "target-frame function].\n")
DESCRIPTION_TPL = ("[Shot 1] At 00:00.000, [TODO 构图：景别 / 人物位置 / 朝向 / 姿态动作 / "
                   "占画面比例]。\n[TODO 后续动作与真实切点；连续镜头只设一个 Shot]")
SOUND_TPL = ("Retain the source audio from <Video 1>, synchronized with the original "
             "action.")
MUSIC_TPL = "Retain any music present in the source soundtrack."

# 骨架固定段（顺序即 rc_check 的 R20 检查顺序）
SECTIONS = [
    ("subject_definitions", "首句定义 <Video 1>；每个替换目标一句 "
                            "<Subject N> replaces … using <Picture M>: 外观清单"),
    ("summary", "以 [video editing + character replacement] 开头，写清替换与保留项"),
    ("retention_analysis", "每张图画 reference；<Video 1> 用 partially_preserved；"
                          "每个 <Subject N> 用 fully_preserved"),
    ("detailed_description", "按真实镜头顺序写 [Shot N]，时间从 00:00.000 起"),
    ("overall_soundscape", "交代沿用源音轨"),
    ("non_diegetic_music", "交代源片配乐如何处理"),
]

QUESTIONS = [
    ("段内动作", "这一段里谁做了什么，按时间顺序写，只写看得见的"),
    ("镜头", "机位（平/俯/仰）、景别、是否移动；移动要写起点与终点景别"),
    ("朝向与左右", "每个人面朝哪、在画面哪一侧、谁在前谁在后"),
    ("服装与配饰可见性", "这一拍实际看得见哪些部位，只写看得见的"),
    ("画面文字", "字幕/歌词/台标位置；没有就写没有"),
]

PLAN_TEMPLATE = """\
# 复刻任务单 · {title}

## 你的角色

你是这条片的复刻提示词写手。脚本已经把片子切成段、抽好证据帧、写好六段骨架。
**不要重新切段，不要改段号和帧数**——那些是提交给生成模型的硬参数。

## 硬规则（违反任一条，rc_check 会拦住）

1. **外貌必须按参考图重写。** 参考图在 `角色替换参考图/`，文件名就是角色名。
   不许照搬任何现成提示词，即使参考图与样例一模一样也要逐段重写。
2. **只写看得见的。** 焦段、灯位高度、画外动作、台词——单帧看不出的进 `uncertain`。
3. **不写空词。** 「电影感」「高级感」「大片感」不产生画面信息，直接判 FAIL。
4. **不写角色文件名。** 正文只用 `<Subject N>` / `<Picture N>` / `<Video 1>`。
5. **角色绑定固定：** 第 N 个角色用 `<Subject N>` + `<Picture N>`。
   单人段只有一张图，仍写 `<Picture 1>` 和 `<Subject 1>`。
6. **画风跟参考图，场景跟原片。** 只换人物，不把背景一起换画风。

## 六段结构（顺序不可变）

{section_table}

## 本项目的角色

{role_table}

## 分批清单

{batches}

## 填写方法

1. 每段打开 `提示词/NNN.txt`，把 TODO 换成你的内容；
2. 六段都在，顺序不变，`<Picture N>` 只在对应 Subject 里出现一次；
3. 改完跑 `python tools/rc_check.py <项目目录>`，必须 `errors 0`；
4. 全部通过再 `python tools/rc_submit.py <项目目录> submit`。
"""

SEG_BLOCK = """\
### {id}　{dur:.3f}s　{frames} 帧（补齐 {padded}）　角色：{role}

- 首帧 `{first}`
- 中帧 `{mid}`
- 尾帧 `{last}`
{extra}
"""


def skeleton_text(cfg, seg, roles, pending=False):
    """六段式英文骨架。语义处写 TODO，结构处写死——agent 只需填空不必背结构。

    格式定版于 viggle-remake-prompt/SKILL.md：六段英文、段名独占一行。
    骨架里不写角色名——rc_check 的 R05 禁止正文出现角色名，骨架若带名字，
    填充前就先报假错。

    pending=True（建包时 --all-segments 预生成）：此时 role 还没填，不能断定
    「本段不需要生成」，只能写待定——否则填完 role 后骨架里那句断言会误导。
    """
    if not roles:
        return (f"TODO（{'建包时 role 未填；定下出镜角色后补六段式，' if pending else '本段不需要生成；如需生成请先在 replica.json 填 role，'}"
                f"格式见 viggle-remake-prompt 的 SKILL.md）\n")

    subjects = "\n".join(SUBJECT_TPL.format(n=i) for i in range(1, len(roles) + 1))
    pics = "".join(PIC_RETENTION_TPL.format(n=i) for i in range(1, len(roles) + 1))
    return "\n\n".join([
        "subject_definitions:",
        "<Video 1> is [TODO the verified source shot or sequence].",
        subjects,
        "",
        "summary:",
        SUMMARY_TPL,
        "",
        "retention_analysis:",
        RETENTION_TPL.format(pics=pics),
        "",
        "detailed_description:",
        DESCRIPTION_TPL,
        "",
        "overall_soundscape:",
        SOUND_TPL,
        "",
        "non_diegetic_music:",
        MUSIC_TPL,
        "",
    ])


def extract_three(src, out_dir, seg_id):
    """抽首/中/尾三帧。返回 {key: 相对路径或 None}。"""
    got = {}
    try:
        import rv_evidence as E
    except ImportError:
        return {k: None for k, _ in FRAME_POINTS}
    meta = C.video_meta(src)
    dur = meta["duration"]
    for key, ratio in FRAME_POINTS:
        dest = out_dir / f"{seg_id}_{key}.jpg"
        try:
            ok = E.extract_frame(src, dest, max(0.0, dur * ratio - 0.02))
        except Exception:                     # noqa: BLE001 — 抽帧失败不该炸整批
            ok = False
        if ok and dest.is_file():
            got[key] = dest
        else:
            got[key] = None
    return got


def seg_duration(root, cfg, seg):
    p = RC.seg_source_path(root, cfg, seg)
    if p and p.is_file():
        try:
            return C.video_meta(p)["duration"]
        except Exception:                    # noqa: BLE001
            pass
    fps = cfg.get("fps") or 24
    return seg["frames"] / fps


def run(args):
    root = Path(args.root).resolve()
    try:
        cfg = RC.load_config(root)
    except RC.ConfigError as e:
        print(f"[错误] {e}")
        return 2
    miss = RC.require_tools()
    if miss:
        print(f"[错误] 缺少外部命令：{', '.join(miss)}")
        return 2

    d = RC.dirs(root)
    review = root / "review"
    frames_dir = review / "frames"
    if not args.dry_run:
        d["prompt"].mkdir(parents=True, exist_ok=True)
        frames_dir.mkdir(parents=True, exist_ok=True)

    roles_cfg = RC.roles_of(cfg)
    all_roles = RC.role_names(cfg)
    only = set(args.only) if args.only else None
    all_segments = getattr(args, "all_segments", False)

    todo, skipped, existing = [], [], []
    for seg in cfg["segments"]:
        if only and seg["id"] not in only:
            continue
        # --all-segments：建包时 role 还没填，也要让每段都有骨架文件可写。
        # 正常模式只给需生成的段建，用原片的段不建。
        if not all_segments and not RC.needs_generation(cfg, seg["id"]):
            skipped.append(seg["id"])
            continue
        todo.append(seg)

    if not all_roles and not all_segments:
        print("[提示] replica.json 里所有段的 role 都是空的——"
              "没有任何段需要生成。先填 role 再来。")

    # 参考图检查：缺图必须在写提示词之前暴露，不能等到提交才失败。
    # --all-segments（建包预生成骨架）豁免：骨架里不写角色名，不需要图；
    # 真填提示词时要核对身份，那时缺图会在 rc_check 的 R10 报出来。
    missing_refs = [r for r in all_roles if RC.ref_path(root, r) is None]
    if missing_refs and not all_segments:
        print(f"[错误] 缺参考图：{', '.join(missing_refs)}"
              f"（放到 {d['ref']}，文件名就是角色名）")
        return 2

    blocks, made = [], []
    for seg in todo:
        src = RC.seg_source_path(root, cfg, seg)
        if src is None or not src.is_file():
            print(f"[错误] {seg['id']} 找不到源片；先跑 rc_init.py --reindex 或检查配置")
            return 2
        pp = RC.prompt_path(root, seg["id"])
        roles = roles_cfg.get(seg["id"], [])
        if pp.is_file() and not args.force:
            existing.append(seg["id"])
        else:
            made.append(seg["id"])
            if not args.dry_run:
                pp.write_text(skeleton_text(cfg, seg, roles, pending=all_segments),
                              encoding="utf-8")
        if args.dry_run:
            fr = {k: f"（dry-run 未抽帧）" for k, _ in FRAME_POINTS}
        else:
            fr = {k: (v.name if v else "抽取失败")
                  for k, v in extract_three(src, frames_dir, seg["id"]).items()}
        dur = seg_duration(root, cfg, seg)
        extra = "- 边界：**均分产生，不是画面切点**\n" if seg.get("split") else ""
        blocks.append(SEG_BLOCK.format(
            id=seg["id"], dur=dur, frames=seg["frames"],
            padded=seg.get("padded_frames") or RC.pad_frames(seg["frames"]),
            role="、".join(roles), extra=extra,
            first=fr.get("first"), mid=fr.get("mid"), last=fr.get("last")))

    bs = max(1, args.batch_size)
    batches = []
    for i in range(0, len(blocks), bs):
        batches.append(f"### 第 {i // bs + 1} 批\n\n" + "\n".join(blocks[i:i + bs]))
    if not batches:
        batches.append("（没有待写段）")

    section_table = "\n".join(f"| `{k}` | {v} |" for k, v in SECTIONS)
    role_table = ("\n".join(f"- `{r}` → 参考图 `{RC.ref_path(root, r).name if RC.ref_path(root, r) else '缺失'}`"
                           for r in all_roles) or "- （未配置任何角色）")

    plan = PLAN_TEMPLATE.format(
        title=cfg.get("title", root.name),
        section_table="| 段 | 写什么 |\n|---|---|\n" + section_table,
        role_table=role_table,
        batches="\n\n".join(batches))

    if args.dry_run:
        print(f"待写 {len(todo)} 段 / 跳过 {len(skipped)} 段（用原片）")
        print(plan[:1200])
        print("dry-run：未写入任何文件。")
        return 0

    (review / "review_plan.md").write_text(plan, encoding="utf-8")
    print(f"任务单 → {review / 'review_plan.md'}")
    print(f"证据帧 → {frames_dir}（{len(todo) * len(FRAME_POINTS)} 张）")
    print(f"骨架新建 {len(made)} 份，已存在跳过 {len(existing)} 份"
          + ("（要覆盖加 --force）" if existing else ""))
    print(f"用原片的段 {len(skipped)} 个" + (f"：{', '.join(skipped[:10])}" if skipped else ""))
    print("下一步：按任务单填写 提示词/NNN.txt，然后跑 tools/rc_check.py")
    return 0


def selftest():
    import json
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="rc_plan_st_"))
    try:
        root = tmp / "proj"
        (root / "分段生成用").mkdir(parents=True)
        (root / "提示词").mkdir(parents=True)
        (root / "角色替换参考图").mkdir(parents=True)
        # 造两段：001 需生成（角色 甲），002 用原片
        for sid in ("001", "002"):
            (root / "分段生成用" / f"{sid} 24.mp4").write_bytes(b"")
        (root / "角色替换参考图" / "甲.png").write_bytes(b"")
        cfg = {
            "schema": "replica/1", "title": "st", "fps": 24, "audio_offset": 0,
            "segments": [
                {"id": "001", "frames": 24, "padded_frames": 39, "role": "甲",
                 "source": "分段生成用/001 24.mp4", "split": False},
                {"id": "002", "frames": 24, "padded_frames": 39, "role": "",
                 "source": "分段生成用/002 24.mp4", "split": False},
            ],
            "backend": {}, "output": {},
        }
        (root / "replica.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                           encoding="utf-8")
        # 规则 1：骨架是六段式，段名齐全且顺序正确
        seg = cfg["segments"][0]
        sk = skeleton_text(cfg, seg, ["甲"])
        for name in ("subject_definitions:", "summary:", "retention_analysis:",
                     "detailed_description:", "overall_soundscape:",
                     "non_diegetic_music:"):
            assert name in sk, f"骨架缺段 {name}"
        pos = [sk.index(n) for n in ("subject_definitions:", "summary:",
                                     "retention_analysis:", "detailed_description:",
                                     "overall_soundscape:", "non_diegetic_music:")]
        assert pos == sorted(pos), "六段顺序不对"
        # 规则 2：每张图一句 <Subject N> … using <Picture N>
        assert sk.count("replaces ") == 1, "单人段应只有一处 Subject 定义"
        assert "using <Picture 1>" in sk, "缺 <Picture 1> 绑定"
        # 规则 3：summary 前缀与声音两段的结构写死
        assert "[video editing + character replacement]" in sk, "summary 缺固定前缀"
        assert "Retain the source audio from <Video 1>" in sk, "音轨段缺结构"
        # 规则 4：语义处必须留 TODO，且骨架不得出现角色名（会触发 R05 误报）
        assert "TODO" in sk, "语义处应留 TODO"
        assert "甲" not in sk, "骨架里出现了角色名，会触发 R05 误报"
        # 规则 5：双角色段应有两条 Subject 定义与两行 Picture reference
        sk_dual = skeleton_text(cfg, seg, ["甲", "乙"])
        assert sk_dual.count("replaces ") == 2, "双角色应有两处 Subject 定义"
        assert sk_dual.count(": reference - ") == 2, "双角色应有两行 Picture reference"
        # 规则 6：骨架不得残留中文单段契约的标记
        for dead in ("角色卡", "音频整轨 1:1 保留", "都参考自"):
            assert dead not in sk, f"骨架残留已废弃的中文单段标记 {dead}"
        # 用例 2：无角色段明确写出不需要生成，而不是静默产出空壳
        sk2 = skeleton_text(cfg, cfg["segments"][1], [])
        assert "不需要生成" in sk2, "无角色段应写明用原片"
        # 用例 3：角色解析——002 空角色不进待写清单
        assert RC.needs_generation(cfg, "001")
        assert not RC.needs_generation(cfg, "002")
        # 用例 4：缺参考图时必须报错而不是继续（用假 ffmpeg 探测绕过）
        cfg["segments"][0]["role"] = "乙"     # 乙 没有参考图
        (root / "replica.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                           encoding="utf-8")
        rc = run(argparse.Namespace(root=str(root), batch_size=5, only=None,
                                    force=False, dry_run=True))
        assert rc == 2, f"缺参考图应返回 2，实得 {rc}"
        print("selftest PASS（六段式骨架：六段齐全且有序 / Subject 与 Picture 绑定 / "
              "summary 前缀 / 音轨结构 / TODO 占位 / 无角色名 / 双角色两条定义 / "
              "无中文单段残留 / 无角色段说明 / 缺参考图拦截）")
        return 0
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    RC.utf8_stdout()
    ap = argparse.ArgumentParser(description="出复刻任务单与提示词骨架")
    ap.add_argument("root", nargs="?", help="项目目录（含 replica.json）")
    ap.add_argument("--batch-size", type=int, default=DEFAULT_BATCH, help="每批段数")
    ap.add_argument("--only", nargs="+", help="只处理这些段号")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的提示词")
    ap.add_argument("--all-segments", action="store_true",
                    help="给全部段建骨架（含用原片的段）；rc_init 建包后自动带此参数")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not args.root:
        ap.print_help()
        return 2
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
