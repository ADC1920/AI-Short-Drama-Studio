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

# 六段结构。顺序固定——rc_check 会核对顺序，模型也按这个顺序读。
SECTIONS = [
    ("subject_definitions", "角色定义：每人一行 <Subject N>，写全外貌并绑定 <Picture N>"),
    ("summary", "一句话任务说明，以 [video editing + reference generation] 开头"),
    ("retention_analysis", "保留与不保留：fully_preserved / partially_preserved / 不保留项"),
    ("detailed_description", "逐拍动作与镜头，带 HH:MM.mmm 时间戳"),
    ("overall_soundscape", "环境声与同期声"),
    ("non_diegetic_music", "配乐说明"),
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

1. **外貌必须按参考图重写。** 参考图在 `替换用参考图/`，文件名就是角色名。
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


def skeleton_text(cfg, seg, roles):
    """六段骨架。语义处写 TODO，结构处写死——agent 只需填空不必背结构。

    骨架里不写角色名：rc_check 的 R05 禁止正文出现角色名，骨架若带名字，
    填充前就先报一条假错，掩盖真正的问题。
    """
    subj_lines = []
    for i in range(1, len(roles) + 1):
        subj_lines.append(
            f"<Subject {i}> is the person in <Picture {i}>, preserving identity exactly: "
            f"TODO（按第 {i} 张参考图写全：脸、头发、服装、鞋、可见配饰）")
    if not subj_lines:
        subj_lines.append("TODO（本段不需要生成；如需生成请先在 replica.json 填 role）")
    return "\n".join([
        "subject_definitions:",
        "<Video 1> is the source clip this segment is edited from.",
        *subj_lines,
        "",
        "summary:",
        "[video editing + reference generation] The target video is an edited version of <Video 1>.",
        f"TODO（一句话说明 {seg['id']} 这一段要做什么；换脸段补 This is a face swap, not a preservation.）",
        "",
        "retention_analysis:",
        "fully_preserved: TODO（原片里必须原样保留的：背景、灯光、机位、动作节奏）",
        "partially_preserved: TODO（保留但换人/换风格的部分）",
        "TODO（不保留项：原片服装、字幕、歌词、台标、水印）",
        "",
        "detailed_description:",
        "TODO（逐拍写动作与镜头，每拍带 HH:MM.mmm 时间戳；"
        f"本段 {seg['frames']} 帧，按视频帧率换算）",
        "",
        "overall_soundscape:",
        "TODO（环境声与同期声；本段音轨是否保留原声）",
        "",
        "non_diegetic_music:",
        "TODO（配乐；没有就写 no non-diegetic music）",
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

    todo, skipped, existing = [], [], []
    for seg in cfg["segments"]:
        if only and seg["id"] not in only:
            continue
        if not RC.needs_generation(cfg, seg["id"]):
            skipped.append(seg["id"])
            continue
        todo.append(seg)

    if not all_roles:
        print("[提示] replica.json 里所有段的 role 都是空的——"
              "没有任何段需要生成。先填 role 再来。")

    # 参考图检查：缺图必须在写提示词之前暴露，不能等到提交才失败
    missing_refs = [r for r in all_roles if RC.ref_path(root, r) is None]
    if missing_refs:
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
                pp.write_text(skeleton_text(cfg, seg, roles), encoding="utf-8")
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
        (root / "补齐生成用").mkdir(parents=True)
        (root / "替换用参考图").mkdir(parents=True)
        (root / "提示词").mkdir(parents=True)
        # 造两段：001 需生成（角色 甲），002 用原片
        for sid in ("001", "002"):
            (root / "补齐生成用" / f"{sid} 24.mp4").write_bytes(b"")
        (root / "替换用参考图" / "甲.png").write_bytes(b"")
        cfg = {
            "schema": "replica/1", "title": "st", "fps": 24, "audio_offset": 0,
            "segments": [
                {"id": "001", "frames": 24, "padded_frames": 39, "role": "甲",
                 "source": "补齐生成用/001 24.mp4", "split": False},
                {"id": "002", "frames": 24, "padded_frames": 39, "role": "",
                 "source": "补齐生成用/002 24.mp4", "split": False},
            ],
            "backend": {}, "output": {},
        }
        (root / "replica.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                           encoding="utf-8")
        # 用例 1：骨架结构完整且语义处留 TODO
        seg = cfg["segments"][0]
        sk = skeleton_text(cfg, seg, ["甲"])
        for key, _ in SECTIONS:
            assert f"{key}:" in sk, f"骨架缺段 {key}"
        # 顺序必须与 SECTIONS 一致
        pos = [sk.index(f"{k}:") for k, _ in SECTIONS]
        assert pos == sorted(pos), "骨架段序不对"
        assert "TODO" in sk, "语义处应留 TODO"
        assert "<Subject 1>" in sk and "<Picture 1>" in sk, "应含角色绑定占位"
        # 骨架不得出现角色名——否则 rc_check 的 R05 会在填充前先报假错
        assert "甲" not in sk, "骨架里出现了角色名，会触发 R05 误报"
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
        print("selftest PASS（骨架六段齐+段序 / TODO 占位 / 无角色段说明 / 缺参考图拦截）")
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
