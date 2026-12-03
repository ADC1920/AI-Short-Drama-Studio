# -*- coding: utf-8 -*-
"""01 段 · 建复刻项目：任意视频 → 可复刻的段表与目录骨架。

与 rv_split 分工：rv_split 只输出镜头区间（给「反推」看），本脚本在其上
补三件复刻必需的东西——按生成窗口切段的段表、H3 帧数档位、replica.json。

切段策略（三条都执行）：
  1. 原生镜头边界（场景检测）优先，这是唯一「不是猜的」边界；
  2. 短于 --min-sec（默认 4 秒）的镜头向后合并到相邻段——4 秒下限是硬约束；
  3. 超过 --max-frames 的镜头在内部均分，标 split=True 并且不当作切点；
     若按 --max-frames 均分会让每段短于 4 秒，则放宽到 H3 硬上限 345 帧整段保留。

帧率口径（两个量，绝不能混用）：
  · 生成帧率 = replica.json 的 fps，默认 24（H3 工作流原生帧率），--fps 改它；
  · 源片帧率 = 只记在 source.fps，用来判断要不要转中间片。
  源片不是 24fps（含 VFR / 23.976）时先转 24fps 中间片再切段：高帧率源片
  按源片帧率换算 4 秒会超 345 帧上限（120fps → 480 帧），按 24fps 只有 96 帧。
  生成帧率超过 345/4 = 86.25fps 时数学上无解，直接报错早退。

为什么要有均分：H3 单段上限 345 帧（约 14.4s @24fps），长镜头不切根本提交不了。
均分是明确的取舍——报告里必须写出哪些段是均分的，不能让下游以为都是原生切点。

为什么下限是 4 秒：实测一条 MV 有 120/214 段短于 22 帧，每段补到下限再在组装
时裁回去，生成量翻倍、内容还是模型编的。4 秒是「一段里能装下一个完整动作」的
经验下界；低于它的段在复刻里只有成本没有还原度。

用法：
  python tools/rc_init.py <视频>                       # 建 <视频目录>/<视频名>复刻包/
  python tools/rc_init.py <视频> --out <项目目录>
  python tools/rc_init.py <视频> --max-frames 141 --fps 24
  python tools/rc_init.py <项目目录> --reindex          # 只重算帧数表
  python tools/rc_init.py --selftest

产物：
  <项目>/replica.json                配置（段表/帧率/角色/后端）
  <项目>/原片音轨.m4a                原片音轨（包根，与参考包一致）
  <项目>/复刻包说明.md               包内人读入口：启动流程 + 目录 + 帧数规则
  <项目>/分段生成用/NNN <帧数>.mp4    按段切出的源片
  <项目>/分段生成用/NNN.txt           源片中文看片记录（占位，待 agent 看片填）
  <项目>/分段生成用/段表.csv          段号/起止帧/时长/补齐帧/是否均分
  <项目>/分段生成用/原始帧数.txt       NNN.mp4 <组装保留帧数>
  <项目>/分段生成用/补齐后帧数.txt     NNN.mp4 <提交生成帧数> <出镜角色>
  <项目>/提示词/                      生成提示词（中文单段，rc_plan 出骨架）
  <项目>/角色替换参考图/              角色图 + 人物四视图提示词.txt
  <项目>/参考图提示词/                角色四视图提示词，一个角色一份
  <项目>/review/                      rc_plan 出的任务单与证据帧
  <项目>/完成分段/{对比,最终组装}/     生成结果与成片
"""
import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rc_common as RC          # noqa: E402
import rc_plan                  # noqa: E402
import rv_common as C           # noqa: E402

TAG = "rc_init"
PROMPT_SHEET = "人物四视图提示词.txt"

# 换人/复刻的主干工作流（viggle 一采）。建项目时写进 replica.json。
# 技能不在时退化成空串，由 rc_submit 在提交前报明确的缺件，而不是在这里炸。
VIGGLE_WORKFLOW = (Path.home() / ".agents/skills/viggle-first-pass-automation"
                   / "assets/first-pass.api.json")
DEFAULT_MAX_ATTEMPTS = 3


def plan_split(frames, max_frames, min_frames):
    """一段该切成几段，返回 (段数, 实际采用的上限)。

    切分窗口是 [min_frames, max_frames]：每段不得低于 4 秒下限，也不宜超过
    --max-frames。两个窗口打架时分两种情况：

      · 上限能装下整段但切分会跌破下限（如 190 帧 / 上限 141 / 下限 96）：
        切 2 段各 95 帧 = 3.96s，违规；所以整段保留，返回 1 段。
        它的 7.92s 没超 H3 硬上限，可以提交。
      · 上限偏小、整段装不下又切不动：放宽到 H3 硬上限再算一次。

    返回的段数永远 >= 1，调用方按它均分即可。
    """
    for cap in (max_frames, RC.FRAME_MAX):
        if cap < min_frames:
            continue
        n_lo = max(1, -(-frames // cap))        # 每段不超上限
        n_hi = frames // min_frames             # 每段不低于下限
        if n_lo <= n_hi:
            return n_lo, cap
    # 只有 min_frames > FRAME_MAX 才会走到这里（build_segments 已提前报错）
    return max(1, -(-frames // RC.FRAME_MAX)), RC.FRAME_MAX


def build_segments(shots, fps, max_frames, min_frames=None):
    """镜头区间 → 复刻段表。

    三条边界都必须处理：
      · 太短的镜头**向后合并**到相邻段（下限 4 秒，见 RC.MIN_SEG_SEC）。
        不合并的代价是实打实的：实测一条 MV 有 120/214 段短于 22 帧，
        每段都要补帧再在组装时裁回去，生成量翻倍、内容还是编的。
      · 太长的镜头按 --max-frames 均分（H3 单段上限 345 帧）。
      · 均分同样受 4 秒下限约束：宁可整段保留 6~8 秒，也不切出 3 秒的碎段。
    合并/均分出来的段边界不是原生切点，报告里必须写明。

    返回 (segments, notes)。notes 逐条说明某段为什么被均分或合并。
    """
    if min_frames is None:
        min_frames = RC.min_seg_frames(fps)
    if min_frames > RC.FRAME_MAX:
        raise ValueError(
            f"{fps}fps 下 4 秒是 {min_frames} 帧，超过 H3 单段硬上限 "
            f"{RC.FRAME_MAX} 帧——这个帧率做不出 4 秒段，请降低生成帧率")
    notes = []

    def _emit(src, f0, f1, split=True, merged=False):
        """按帧号整数切出一段：用帧号而不是秒，保证总和严格守恒。

        秒换算回去取整会让相邻段边界各漂 1 帧，段长在 4 秒附近抖动，
        会切出 3.99s 的段——下限就形同虚设。
        """
        st = src["start"] + f0 / fps
        en = src["start"] + f1 / fps
        return {"start": round(st, 3), "end": round(en, 3),
                "frames": f1 - f0, "split": split, "merged": merged,
                "from_shot": src["from_shot"], "sf": src["sf"] + f0,
                "merged_shots": list(src["merged_shots"])}

    # 第一遍：超过上限的镜头按上限均分，得到候选段
    raw = []
    for sh in shots:
        frames = int(sh["end_frame"]) - int(sh["start_frame"])
        if frames < 1:
            continue
        base = {"start": sh["start"], "end": sh["end"], "frames": frames,
                "split": bool(sh.get("split", False)), "from_shot": sh["id"],
                "sf": int(sh["start_frame"]), "merged_shots": [sh["id"]]}
        if frames <= max_frames:
            raw.append(base)
            continue
        n, cap = plan_split(frames, max_frames, min_frames)
        if n == 1:
            notes.append(
                f"{sh['id']}: {frames} 帧（{frames / fps:.2f}s）超过上限 "
                f"{max_frames} 帧，但切开会跌破 {RC.MIN_SEG_SEC:g}s 下限，整段保留")
            raw.append(base)
            continue
        notes.append(
            f"{sh['id']}: {frames} 帧（{frames / fps:.2f}s）超过单段上限 "
            f"{cap} 帧，均分 {n} 段（边界非画面切点）")
        for i in range(n):
            f0 = int(round(frames / n * i))
            f1 = frames if i == n - 1 else int(round(frames / n * (i + 1)))
            seg = _emit(base, f0, f1, split=True)
            seg["merged_shots"] = [f"{sh['id']}.{i + 1}"]
            raw.append(seg)

    # 第二遍：把短于 min_frames 的段合并到邻居
    # 策略：优先并入后一段（保持时间顺序连续）；末段则并入前一段。
    # 合并后若仍不足下限，继续尝试——直到只剩一段（整片都短于下限）。
    i = 0
    while i < len(raw) and len(raw) > 1:
        cur = raw[i]
        if cur["frames"] >= min_frames:
            i += 1
            continue
        if i + 1 < len(raw):
            nxt = raw[i + 1]
            merged_from = cur["merged_shots"] + nxt["merged_shots"]
            notes.append(
                f"{cur['from_shot']}: {cur['frames']} 帧（{cur['frames'] / fps:.2f}s）"
                f"短于 {RC.MIN_SEG_SEC:g}s 下限，"
                f"并入后一段 {nxt['from_shot']}（{cur['frames']}+{nxt['frames']} 帧）")
            raw[i:i + 2] = [{
                "start": cur["start"], "end": nxt["end"],
                "frames": cur["frames"] + nxt["frames"],
                "split": False, "merged": True,
                "from_shot": cur["from_shot"], "sf": cur["sf"],
                "merged_shots": merged_from,
            }]
        else:
            # 末段：并入前一段
            prev = raw[i - 1]
            merged_from = prev["merged_shots"] + cur["merged_shots"]
            notes.append(
                f"{cur['from_shot']}: {cur['frames']} 帧（{cur['frames'] / fps:.2f}s）"
                f"短于 {RC.MIN_SEG_SEC:g}s 下限，"
                f"并入前一段 {prev['from_shot']}（{prev['frames']}+{cur['frames']} 帧）")
            raw[i - 1:i + 1] = [{
                "start": prev["start"], "end": cur["end"],
                "frames": prev["frames"] + cur["frames"],
                "split": False, "merged": True,
                "from_shot": prev["from_shot"], "sf": prev["sf"],
                "merged_shots": merged_from,
            }]
            i = max(0, i - 1)

    # 第三遍：合并出来的段可能又超上限，再按同一套下限规则拆开。
    # 只处理第二遍合并产生的新段——第一遍的段（含刚判定「整段保留」的）
    # 已经过一遍上下限判定，再判一次会在报告里重复点名同一段。
    final = []
    for s in raw:
        if not s.get("merged") or s["frames"] <= max_frames:
            final.append(s)
            continue
        n, cap = plan_split(s["frames"], max_frames, min_frames)
        if n == 1:
            notes.append(
                f"{s['from_shot']}: 合并后 {s['frames']} 帧，切开会跌破 "
                f"{RC.MIN_SEG_SEC:g}s 下限，整段保留")
            final.append(dict(s, split=False, merged=True))
            continue
        notes.append(
            f"{s['from_shot']}: 合并后 {s['frames']} 帧超过上限 {cap}，再拆 {n} 段")
        for k in range(n):
            f0 = int(round(s["frames"] / n * k))
            f1 = (s["frames"] if k == n - 1
                  else int(round(s["frames"] / n * (k + 1))))
            final.append(_emit(s, f0, f1, split=True, merged=True))

    for i, s in enumerate(final, 1):
        s["id"] = f"{i:0{RC.SEG_DIGITS}d}"
        s.setdefault("merged", False)
    return final, notes


def cut_segments(src, segments, src_dir, dry_run, fps=None, keep_audio=True):
    """按段表切出源片。命名 `NNN <frames>.mp4`，与老复刻包一致。

    必须用帧号裁剪（trim=start_frame/end_frame），不能用秒：
    `trim=start=50.767:end=51.7` 这种写法里，浮点秒落在两帧之间，
    ffmpeg 取整方向不定，实测 128 段里有 13 段少出 1–2 帧。少一帧就会在
    组装阶段撞上「实际帧数少于原始帧数」而整条停下。

    段表里的 start/end 只用于人读与报告；真正的边界是 start_frame/end_frame。

    音轨默认保留：H3 是音视频模型，工作流的 VHS_LoadVideo 会读源片音轨；
    丢成纯视频会让它在读音频时报 "Output file does not contain any stream"
    并卡住整条链。确实要无音轨的场合用 keep_audio=False。
    """
    written = []
    for s in segments:
        dest = src_dir / f"{s['id']} {s['frames']}.mp4"
        if dry_run:
            written.append((dest, False))
            continue
        sf, ef = int(s["sf"]), int(s["sf"]) + int(s["frames"])
        vf = f"trim=start_frame={sf}:end_frame={ef},setpts=PTS-STARTPTS"
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src),
               "-vf", vf, "-c:v", "libx264", "-crf", "12",
               "-pix_fmt", "yuv420p"]
        if keep_audio:
            # 音轨按同样的时间窗裁；setpts 让音频从 0 起
            cmd += ["-af", f"atrim=start={s['start']:.3f}:end={s['end']:.3f},"
                           f"asetpts=PTS-STARTPTS",
                    "-c:a", "aac", "-b:a", "160k"]
        else:
            cmd += ["-an"]
        if fps:
            # 传原始分数串（'30/1' / '30000/1001'），不要传浮点：
            # 29.97 被写成 29.97 会变成 2997/100，与源时间基不一致
            rate = fps if isinstance(fps, str) else f"{float(fps):.6f}".rstrip("0").rstrip(".")
            cmd += ["-r", str(rate)]
        cmd.append(str(dest))
        r = C.run(cmd)
        if r.returncode != 0:
            raise RuntimeError(f"切段失败 {s['id']}：{r.stderr.strip()[-400:]}")
        # 切完立刻核对帧数：这里少一帧，组装阶段就会整条停下，要尽早暴露
        try:
            got = int(C.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                             "-count_frames", "-show_entries", "stream=nb_read_frames",
                             "-of", "csv=p=0", str(dest)]).stdout.split(",")[0])
        except (ValueError, IndexError):
            got = -1
        if got != s["frames"]:
            raise RuntimeError(
                f"切段帧数不符 {s['id']}：期望 {s['frames']}，实得 {got}"
                f"（帧号 {sf}–{ef}）。源片可能不是恒定帧率，"
                f"或有损坏帧——用 ffprobe -count_frames 核对源片总帧数")
        written.append((dest, True))
    return written


def extract_audio(src, dest, offset, dry_run):
    """抽原片音轨。offset 是「原片开头到段表起点」的秒数，供组装对齐。

    dest 已经是完整目标路径（…/原片音轨.m4a），它的父目录就是要写入的目录——
    不要再经 RC.dirs() 推导一次，否则会多建一层同名嵌套目录。
    """
    if dry_run:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn"]
    if offset and offset > 0:
        cmd += ["-ss", f"{offset:.3f}"]
    cmd += ["-c:a", "aac", "-b:a", "192k", str(dest)]
    r = C.run(cmd)
    if r.returncode != 0:
        raise RuntimeError(f"抽音轨失败：{r.stderr.strip()[-300:]}")
    return dest


def write_table(src_dir, segments, dry_run):
    """段表 csv：人读与机读共用，不含补齐后帧数（那是生成时才要的）。"""
    p = src_dir / "段表.csv"
    if dry_run:
        return p
    with open(p, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["段号", "起始秒", "结束秒", "原始帧数", "补齐帧数",
                    "是否均分", "是否合并", "来源镜头"])
        for s in segments:
            w.writerow([s["id"], s["start"], s["end"], s["frames"],
                        RC.pad_frames(s["frames"]) if s["frames"] <= RC.FRAME_MAX else "",
                        "是" if s["split"] else "否",
                        "是" if s.get("merged") else "否", s["from_shot"]])
    return p


def write_frame_tables(src_dir, segments, cfg, dry_run):
    """写参考包格式的两张帧数表（tab 分隔，人读与脚本都能用）。

    原始帧数.txt   NNN.mp4 <组装保留帧数>
    补齐后帧数.txt NNN.mp4 <提交生成帧数> <出镜角色>

    组装时「保留多少帧」和提交时「生成多少帧」是两个不同的数
    （后者必须落在 5+17n 档位且 ≥90），分开列出来才能一眼核对。
    第三列角色为空 = 该段用原片，不生成。
    """
    p1 = src_dir / "原始帧数.txt"
    p2 = src_dir / "补齐后帧数.txt"
    if dry_run:
        return p1, p2
    roles = {s["id"]: (s.get("role") or "").replace(",", "")
             for s in cfg["segments"]}
    with open(p1, "w", encoding="utf-8", newline="") as f:
        for s in segments:
            f.write(f"{s['id']}.mp4\t{s['frames']}\n")
    with open(p2, "w", encoding="utf-8", newline="") as f:
        for s in segments:
            f.write(f"{s['id']}.mp4\t{RC.pad_frames(s['frames'])}"
                    f"\t{roles.get(s['id'], '')}\n")
    return p1, p2


def write_src_descriptions(segments, src_dir, dry_run):
    """给每段写源片描述占位（分段生成用/NNN.txt）。

    这是「看片记录」，不是生成提示词：中文、按秒描述画面里有什么。
    给写生成提示词的人读，让人不用反复拉片。生成提示词在 提示词/NNN.txt。
    已存在的文件不覆盖——看片结果比占位值钱。
    """
    written = []
    for s in segments:
        p = src_dir / f"{s['id']}.txt"
        if p.exists():
            continue
        written.append(p)
        if dry_run:
            continue
        p.write_text(
            f"【源片描述 · {s['id']}】{s['start']:.3f}s – {s['end']:.3f}s"
            f"（{s['frames']} 帧）\n"
            f"TODO（看片后按秒写：画面里有谁、穿什么、在做什么、镜头怎么动、"
            f"背景与灯光、有没有字幕/台标/水印。只写看得见的，不猜画外。）\n",
            encoding="utf-8")
    return written


def write_pack_readme(root, cfg, meta, split_n):
    """写 复刻包说明.md：包内唯一的人读入口。

    写法对齐参考包：先讲这个包是什么、哪些段例外，再给 agent 一份
    「读到本文件后按顺序执行」的启动流程，最后是目录清单与硬规则。
    已存在不覆盖——用户或 agent 可能已经在上面记了东西。
    """
    p = root / "复刻包说明.md"
    if p.exists():
        return p
    segs = cfg["segments"]
    total = len(segs)
    split_ids = [s["id"] for s in segs if s["split"]]
    merged_ids = [s["id"] for s in segs if s.get("merged")]
    src_name = Path(meta["path"]).name
    first, last = segs[0]["id"], segs[-1]["id"]
    total_frames = sum(s["frames"] for s in segs)

    lines = [
        f"# 复刻包说明 · {cfg['title']}",
        "",
        f"这个包只包含 **{first}–{last} 段**、从头复刻 `{src_name}` 所需的素材与配置。",
        "",
        f"源片：`{src_name}`　{meta['width']}×{meta['height']}　"
        f"{meta['duration']:.3f}s　{meta['fps']}fps",
        "",
        f"切成 **{total} 段**，段帧数合计 **{total_frames}** 帧"
        f"（与源片总帧数一致）。",
        "",
    ]
    if merged_ids:
        lines.append(
            f"- 其中 **{len(merged_ids)} 段是短镜头合并/受下限约束保留**："
            f"切段下限 {cfg.get('min_seg_sec', RC.MIN_SEG_SEC):g}s，"
            f"短于它的相邻镜头并入后一段（末段并入前一段）；按上限均分会跌破下限的"
            f"镜头整段保留。这些段在 `replica.json` 标 `merged: true`，"
            f"边界不是原生切点，`段表.csv` 有明细。")
    if split_n:
        lines += [
            f"- 其中 **{len(split_ids)} 段是长镜头均分**：边界不是画面切点，"
            f"仅因单段上限 345 帧（约 14.4s@24fps）而切开。"
            f"均分段在 `replica.json` 标 `split: true`，明细见 `分段生成用/段表.csv`。",
            "- 其余段为原生镜头边界（场景检测切点）。",
        ]
    else:
        lines.append("- 没有均分段；除上面列出的合并段外，都是原生镜头边界（场景检测切点）。")
    lines += [
        "- `role` 留空的段直接用原片、不生成（背景/黑场/无人物出镜的段）。",
        "",
        "## 给 agent 的启动流程（读到本文件后按顺序执行）",
        "",
        "**先做这几件事，再动脚本。**",
        "",
        "1. **检查参考图**：问 `角色替换参考图/` 里是不是用户自己的图。"
        "如果不是（或用户还没给），请用户提供，并说明规则："
        "**文件名就是角色名**，一个角色一份（如 `主角.png`）。"
        "多角色时编号只看文件名，不按外貌、性别印象反推。"
        "`角色替换参考图/人物四视图提示词.txt` 是生成四视图设定图的提示词模板，"
        "需要补参考图时把角色图喂给它。",
        "",
        "2. **检查提交方式**：问用户走本地 ComfyUI、RunningHub、晨羽还是 ZZAI。"
        "配置都写在 `replica.json` 的 `backend` 段（`kind` 字段）：",
        "   - `local`：`endpoint` 填 ComfyUI 地址（默认 `http://127.0.0.1:8188`），"
        "`workflow` 填工作流 json 路径；单卡 `concurrency` 设 1，设 2 以上会抢显存 OOM。",
        "   - `runninghub`：需要密钥文件（默认 `api_key.txt`）、`mode`（ai/cn）、"
        "`instance`、`megapixels`、`apps.single` / `apps.dual`。",
        "   - `chenyu` / `zzai`：需要对应密钥文件；`ratio` 或 `model`/`resolution` 按需改。",
        "   **密钥只从文件或环境变量读，绝不写进 `replica.json`。**",
        "",
        "3. **看片写简介（必做，不能跳）**：逐段看 `分段生成用/NNN <帧数>.mp4`，"
        "在 `分段生成用/NNN.txt` 里写中文看片记录——画面里有谁、穿什么、在做什么、"
        "镜头怎么动、背景与灯光、有没有字幕/台标/水印。**只写看得见的，不猜画外。**"
        "这是后面写生成提示词的**唯一依据**；`rc_check` 的 R14 会拦住"
        "「简介还是 TODO 占位」的段。",
        "",
        "4. **定角色**：填 `replica.json` 的 `segments[].role`（逗号分隔多个角色）。"
        "**留空 = 该段直接用原片、不生成**。"
        "角色名必须与 `角色替换参考图/` 下的文件名一致（不含扩展名）。"
        "填完后 `补齐后帧数.txt` 第三列应与之一致。",
        "",
        "5. **写生成提示词**：跑 `python tools/rc_plan.py <项目>` 出骨架与任务单，"
        "再按 `提示词/NNN.txt` 填中文单段（格式以 h3-ref2va-subject-replace 技能为准）：",
        "   - 角色卡句：`<Picture N> 是同一个角色的…四视图角色卡，角色卡——5~11 项外观锚点`",
        "   - 替换句：`用 <Picture N> 替换参考视频里那个{源片角色可辨识特征}`",
        "   - 收尾句：场景定性 + 叠加层处理 + `音频整轨 1:1 保留`",
        "   - 有背景图时另加场景锚点句与机位跟随句",
        "   **外貌必须按自己的参考图写**，不许照搬任何现成提示词，"
        "即使参考图与样例一模一样也要逐段重写。",
        "",
        "6. **机检**：`python tools/rc_check.py <项目>` 必须 `errors 0` 才允许提交。"
        "WARN 可以不修，但要读一遍确认是有意为之。",
        "",
        "7. **提交生成**：",
        "   - 全部需生成段：`python tools/rc_submit.py <项目> submit --all`",
        "   - 指定段：`python tools/rc_submit.py <项目> submit 001 002 005`",
        "   - 本地 ComfyUI：`python tools/rc_submit.py <项目> local`",
        "   - 查状态并下载：`python tools/rc_submit.py <项目> status`",
        "   成功的段自动下载到 `完成分段/NNN.mp4`，**永不重复提交**；"
        "同一段连续失败 3 次放弃。覆盖旧文件前先归档到 `完成分段/废弃/`。",
        "",
        "8. **组装成片**：`python tools/rc_assemble.py <项目> --apply`。"
        "要逐段对比片加 `--compare`。成片在 `完成分段/最终组装/`。",
        "",
        "9. **返工**：用户指出哪几段有问题，只改对应简介/提示词，只重跑那几段"
        "（`rc_submit.py <项目> submit 003 007`），再重新组装。"
        "没问题的段不要重跑，省时省钱。",
        "",
        "**如果一进来就发现参考图已经放好、`backend` 也已配好，跳过第 1–2 步，"
        "直接从还缺的那一步开始。**",
        "",
        "## 目录",
        "",
        "| 目录 / 文件 | 内容 |",
        "|---|---|",
        f"| `分段生成用/` | {first}–{last} 的源片（文件名带原始帧数）、"
        "同名 `NNN.txt` 中文看片记录、`原始帧数.txt`（组装时每段保留的帧数）、"
        "`补齐后帧数.txt`（第三列出镜角色；空 = 用原片）、`段表.csv`"
        "（含「是否均分」「是否合并」两列） |",
        "| `提示词/` | `NNN.txt` 中文单段生成提示词（需生成的段都要有） |",
        "| `角色替换参考图/` | 角色图（文件名即角色名）+ `人物四视图提示词.txt` 模板 |",
        "| `参考图提示词/` | 角色四视图提示词，一个角色一份；`说明.txt` 讲写法 |",
        "| `review/` | `rc_plan.py` 出的分批任务单 `review_plan.md` + 证据帧 `frames/` |",
        "| `完成分段/` | 逐段生成结果 `NNN.mp4`；`对比/` 逐段对比片；"
        "`最终组装/` 成片；`废弃/` 被覆盖的旧版本 |",
        "| `原片音轨.m4a` | 从原片抽出的 AAC 音轨，组装时整条替换 |",
        "| `replica.json` | 段表 / 帧率 / 角色 / 后端配置的唯一真相 |",
        "| `rc_state_<backend>.json` | 提交状态（首次提交时自动创建，断点续跑靠它） |",
        "",
        "## 帧数规则（硬约束，不是设计选择）",
        "",
        f"**每段不得短于 {cfg.get('min_seg_sec', RC.MIN_SEG_SEC):g} 秒**"
        "（分段时长下限，`replica.json` 的 `min_seg_sec`）。"
        "切段时短于它的相邻镜头已并入相邻段，按上限均分会跌破下限的镜头整段保留。"
        "`rc_check` 的 R19 会逐段核对——不要手工把段改短。",
        "",
        f"**`fps` 是生成帧率 {cfg.get('fps', RC.GEN_FPS):g}，不是源片帧率**"
        f"（源片真实帧率 {meta['fps']}，见 `source.fps`）。"
        + ("源片帧率与生成帧率不同，建包时已自动转出"
           f"`_源片{cfg.get('fps', RC.GEN_FPS):g}fps中间片.mp4` 再切段，"
           "段源片本身就是生成帧率，不要再拿原片重切。"
           if RC.needs_resample(meta["fps"], cfg.get("fps"), meta.get("vfr")) else
           "两者一致，直接按源片切段。")
        + "",
        "",
        "提交给生成模型的帧数必须落在 `5+17n` 且 ≥90（90 / 107 / 124 / … / 345）。",
        "",
        "每段两个帧数是不同的量：",
        "- `原始帧数.txt` 第二个数 = 成片里**保留**的帧数（裁掉补帧尾巴后）",
        "- `补齐后帧数.txt` 第二个数 = 提交给模型的**生成**帧数（落在档位上）",
        "",
        "生成片比保留值多出来的尾巴，`rc_assemble` 会在组装时裁掉。"
        "某段实际帧数少于原始帧数就停下报错，不补帧——那说明模型没出满。",
        "",
        "## 组装规则（`rc_assemble.py` 执行的六步，顺序不能换）",
        "",
        "1. **对账**：按段表逐段找文件，缺一段就停——不跳过、不拿别的段凑。"
        "`role` 为空的段用 `分段生成用/` 的源片。",
        "2. **裁尾**：每段保留开头 `frames` 帧，"
        "补帧尾巴（`padded_frames - frames`）全部裁掉。",
        "3. **统一尺寸**：量多数尺寸，少数派缩放到多数派，原文件不动。",
        f"4. **拼接**：按段号顺序 `{first}→{last}`，不按文件修改时间。",
        "5. **重计时**：生成帧率与目标帧率不同时用 `setpts` 重计时，不增删帧。",
        "   24fps 分段按 23.976fps 拼，0.1% 的差在 3 分钟片上是 0.2 秒交错，"
        "逐段看不出来、整片一定漂。",
        "6. **换音轨**：整条替换为 `原片音轨.m4a`，按画面时长截断。",
        "",
        "视频 h264，`crf` 取 `replica.json` 的 `output.crf`（默认 10）。",
        "",
        "## 说明",
        "",
        "- `完成分段/` 生成前是空的；提交成功后自动下载写入。",
        "- 缺一段时 `rc_assemble` 会停下并列出缺哪些段，不会静默拼出半成品"
        "（`--require-all` 适合最终成片；默认 auto 模式允许跳过并在报告里写明）。",
        "- 对比片：`完成分段/对比/NNN.mp4`，源片在上、生成在下，画面裁到原始帧数。",
        "- 多数字段由 `rc_init` 自动生成，手填的主要是 `backend` 与 `segments[].role`。",
        "- 参考图只读：不改、不裁、不覆盖；换图只替换文件本身，再改 Subject 定义。",
        "",
    ]
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def make_config(segments, meta, args, gen_fps=None):
    """生成 replica.json。角色留空 = 该段用原片，需要用户/agent 后填。

    `fps` 是**生成帧率**（rc_assemble 按它重计时、rc_check 按它换算秒数），
    不是源片帧率。源片帧率另存 `source.fps`——两者混用是高帧率源片建包
    失败与组装漂移的共同根因。
    """
    if gen_fps is None:
        gen_fps = getattr(args, "fps", None) or RC.GEN_FPS
    return {
        "schema": "replica/1",
        "title": args.title or Path(meta["path"]).stem,
        "source": {"path": meta["path"], "sha256": meta["sha256"],
                   "duration": meta["duration"], "width": meta["width"],
                   "height": meta["height"], "fps": meta["fps"]},
        "fps": float(gen_fps),
        # 分段时间口径：rc_check 据此机检每段不短于该秒数。老包接管不写这项，
        # 校验自动跳过——老包本来就可能有大量短段，不能假装查过也不能硬拦。
        "min_seg_sec": getattr(args, "min_sec", None) or RC.MIN_SEG_SEC,
        "audio_offset": args.audio_offset,
        "audio_source": "原片音轨.m4a",
        "segments": [
            {"id": s["id"], "frames": s["frames"],
             "padded_frames": RC.pad_frames(s["frames"]),
             "role": "", "source": f"分段生成用/{s['id']} {s['frames']}.mp4",
             "split": s["split"], "merged": s.get("merged", False),
             "from_shot": s["from_shot"], "merged_shots": s.get("merged_shots", []),
             "start": s["start"], "end": s["end"]}
            for s in segments
        ],
        # 换人/复刻主干默认走 viggle 一采（技能内置工作流，本地 ComfyUI）。
        # 用户要云端时用 rc_submit 的 cloud-config 或手改 kind 切走，但默认值
        # 必须是新主干——否则新建的项目会静默跑旧路由。
        "backend": {
            "kind": "viggle",
            "endpoint": "http://127.0.0.1:8188",
            "workflow": str(VIGGLE_WORKFLOW),
            "concurrency": 1, "max_attempts": DEFAULT_MAX_ATTEMPTS,
            "roles": {},
        },
        "output": {
            "filename": "{title}_final.mp4",
            "crf": 10,
            "metadata": {},
        },
    }


def ensure_dirs(root, dry_run):
    d = RC.dirs(root)
    made = []
    # 建包即建齐全部目录：分段生成用/ 提示词/ 角色替换参考图/ 参考图提示词/
    # review/ 完成分段/ 完成分段/对比/ 完成分段/最终组装/
    targets = [d[k] for k in ("src", "prompt", "ref", "refprompt",
                              "out", "compare", "final")] + [root / "review"]
    for p in targets:
        if not p.is_dir():
            made.append(p)
            if not dry_run:
                p.mkdir(parents=True, exist_ok=True)
                (p / ".gitkeep").touch()
    if not dry_run:
        # 角色替换参考图/人物四视图提示词.txt：模板，已存在则保留用户改过的版本
        sheet = Path(__file__).resolve().parent / PROMPT_SHEET
        if sheet.is_file():
            dest = d["ref"] / PROMPT_SHEET
            if not dest.exists():
                dest.write_bytes(sheet.read_bytes())
        # 参考图提示词/说明.txt：告诉使用者这里放什么，一个角色一份
        note = d["refprompt"] / "说明.txt"
        if not note.exists():
            note.write_text(
                "参考图提示词放这里，一个角色一份，例如 主角.txt。\n\n"
                "只写人物本身：脸型、发型、眼睛、配饰、服装、鞋、画风；"
                "不用写多视图布局，脚本会自动补上。\n"
                "生图是可选步骤，不生成也能直接按现有参考图写生成提示词。\n",
                encoding="utf-8")
    if not dry_run and not (root / ".gitignore").exists():
        (root / ".gitignore").write_text(
            "# 复刻项目：素材与产物不入库\n"
            "分段生成用/*.mp4\n完成分段/**/*.mp4\n完成分段/**​/*.m4a\n"
            "_源片*fps中间片.mp4\nrc_state_*.json\n", encoding="utf-8")
    return made


def scan_cuts(src, max_frames, fps, args):
    """用 rv_split 的检测器拿原生镜头。失败时退到「整片一段」。

    时长口径：用 total_frames / fps 而不是容器 duration。两者能差一帧
    （实测 218.337s 的片，duration×fps=6550 而真实 6549 帧），差这一帧
    就会让末段帧号越界、切出来少一帧。
    """
    try:
        import rv_split as S
        n_frames = total_frames(src)
        scores, times = S.scan_scores(src)
        # scan_scores 的时间戳条数就是解码出的真实帧数，比容器声明更可信。
        # 两者不一致时以解码结果为准——容器头可以写错，解出来的帧不会。
        if times and len(times) > 0:
            n_frames = min(n_frames, len(times))
        duration = n_frames / float(fps)
        cuts, thr, diag = S.detect_cuts(scores, times)
        shots = S.build_shots(times, cuts, duration, fps,
                              max_shot_sec=None,
                              scores=scores,
                              fps_for_frames=fps)
        # 夹紧末镜：场景检测给的末镜帧号可能按容器时长算，越过真实总帧数
        if shots:
            shots[-1]["end_frame"] = min(int(shots[-1]["end_frame"]), n_frames)
            shots[-1]["end"] = round(shots[-1]["end_frame"] / float(fps), 3)
        return shots, {"engine": "scene-detect", "cuts": len(cuts),
                       "threshold": round(thr, 4), "diag": diag,
                       "total_frames": n_frames}
    except Exception as e:               # noqa: BLE001 — 检测失败必须显式降级并留痕
        meta = C.video_meta(src)
        try:
            frames = total_frames(src)
        except RuntimeError:
            frames = int(round(meta["duration"] * fps))
        return [{"id": "S001", "start": 0.0, "end": frames / float(fps),
                 "dur": frames / float(fps), "start_frame": 0,
                 "end_frame": frames, "split": False}], \
               {"engine": "whole-video-fallback", "error": str(e)[:300],
                "total_frames": frames}


def read_legacy_tables(src_dir):
    """老复刻包的两张表 → 段表。

    老包用 `原始帧数.txt`（组装保留帧数）与 `补齐后帧数.txt`（第三列出镜角色）
    两个文件描述同一批段，且 `补齐生成用/NNN <帧数>.mp4` 已经切好。迁移时
    不再重新切段，只把这两张表翻译成本项目的段表。

    老包的「角色」写法是固定的 一号/二号/一号二号/原片，迁移时原样保留为
    角色名——用户可随后在 replica.json 里改成自己的角色名。
    """
    orig_p = src_dir / "原始帧数.txt"
    pad_p = src_dir / "补齐后帧数.txt"
    if not orig_p.is_file():
        return None, f"缺 {orig_p}"
    orig = {}
    for line in orig_p.read_text(encoding="utf-8-sig").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(".mp4"):
            try:
                orig[parts[0][:RC.SEG_DIGITS]] = int(parts[1])
            except ValueError:
                continue
    if not orig:
        return None, f"{orig_p} 没解析出任何段"
    pad = {}
    if pad_p.is_file():
        for line in pad_p.read_text(encoding="utf-8-sig").splitlines():
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 3 and parts[0].endswith(".mp4"):
                try:
                    pad[parts[0][:RC.SEG_DIGITS]] = (int(parts[1]), parts[2].strip())
                except ValueError:
                    continue
    segs = []
    for sid in sorted(orig):
        frames = orig[sid]
        padded, role = pad.get(sid, (RC.pad_frames(frames), ""))
        if role == "原片":
            role = ""
        segs.append({
            "id": sid, "frames": frames, "padded_frames": padded,
            "role": role, "source": "",
            "split": False, "from_shot": "",
            "start": 0.0, "end": 0.0,
        })
    return segs, ""


def run_legacy(args):
    """从老复刻包原地接管：读两张表 + 已有源片，写 replica.json。

    老包目录名是「补齐生成用」，2026-12-01 起新包用「分段生成用」；
    接管时两个都认，优先新名。
    """
    root = Path(args.out).resolve() if args.out else Path.cwd()
    src_dir = RC.dirs(root)["src"]
    if not src_dir.is_dir():
        legacy = root / "补齐生成用"
        if not legacy.is_dir():
            print(f"[错误] 这里不是老复刻包（缺 {src_dir.name}/ 或 补齐生成用/）")
            return 2
        src_dir = legacy
    segs, err = read_legacy_tables(src_dir)
    if segs is None:
        print(f"[错误] {err}")
        return 2
    missing = []
    for s in segs:
        hits = (sorted(src_dir.glob(f"{s['id']} *.mp4"))
                + sorted(src_dir.glob(f"{s['id']}.mp4")))
        if not hits:
            missing.append(s["id"])
        else:
            s["source"] = f"{src_dir.name}/{hits[0].name}"
    print(f"读到 {len(segs)} 段；需生成 "
          f"{sum(1 for s in segs if s['role'])}，用原片 "
          f"{sum(1 for s in segs if not s['role'])}")
    if missing:
        print(f"[错误] {len(missing)} 段没有源片：{', '.join(missing[:15])}")
        return 1
    if args.dry_run:
        for s in segs[:8]:
            print(f"  {s['id']} {s['frames']}→{s['padded_frames']} 角色={s['role'] or '（原片）'}")
        print("dry-run：未写入 replica.json。")
        return 0

    # 帧率：老包都是按 H3 原生帧率生成的，所以 fps 取生成帧率而非段源片帧率。
    # 段源片本身的帧率只用来在下面提示哪些段短于下限。
    fps = float(args.fps or RC.GEN_FPS)
    seg_src_fps = None
    try:
        seg_src_fps = C.video_meta(
            RC.seg_source_path(root, {"segments": segs}, segs[0]))["fps"]
    except Exception:                        # noqa: BLE001
        seg_src_fps = fps
    if seg_src_fps and abs(seg_src_fps - fps) > RC.SRC_FPS_TOL:
        print(f"[警告] 段源片是 {seg_src_fps}fps，配置按生成帧率 {fps:g}fps 记。"
              f"若这些段确实按 {seg_src_fps}fps 生成，请用 --fps {seg_src_fps:g} 重跑")
    audio = src_dir / "原片音轨.m4a"
    cfg = {
        "schema": "replica/1",
        "title": args.title or root.name,
        "source": {"path": "", "sha256": "", "duration": 0.0,
                   "width": 0, "height": 0, "fps": seg_src_fps},
        "fps": fps,
        "audio_offset": args.audio_offset,
        "audio_source": (audio.name if audio.is_file() else ""),
        "segments": segs,
        "backend": {"kind": "viggle", "endpoint": "http://127.0.0.1:8188",
                    "workflow": str(VIGGLE_WORKFLOW),
                    "concurrency": 1, "max_attempts": DEFAULT_MAX_ATTEMPTS,
                    "roles": {}},
        "output": {"filename": "{title}_final.mp4", "crf": 10, "metadata": {}},
    }
    (root / "replica.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"配置 → {root / 'replica.json'}（帧率 {fps}）")
    # 老包不写 min_seg_sec：它本来就可能有大量短段，硬拦等于拒收整个包。
    # 但要明说 R19 因此跳过，不能让人以为已经查过 4 秒下限。
    short = [s["id"] for s in segs
             if fps and s["frames"] / float(fps) < RC.MIN_SEG_SEC]
    if short:
        print(f"[提示] {len(short)} 段短于 {RC.MIN_SEG_SEC:g}s 下限"
              f"（{', '.join(short[:10])}{' …' if len(short) > 10 else ''}），"
              f"老包原样保留。本次未写 min_seg_sec，rc_check 的 R19 会跳过这项检查；"
              f"要按新规则重切请对源片重跑 rc_init")
    print("下一步：核对 backend.apps 的应用 ID、按需改 role 名，"
          "再跑 tools/rc_check.py 或 tools/rc_submit.py")
    return 0


def rescale_shots(shots, src_fps, gen_fps):
    """把按源片帧率扫出的镜头区间按秒换算到生成帧率。

    只在 dry-run 用得到：非干跑已经拿中间片重新扫过，帧号本来就是生成帧率。
    干跑不写盘，但报告里的帧数必须与正式跑一致，否则 dry-run 看着合规、
    实跑超上限——探针和产物的判据必须是同一套。

    切点按秒守恒（shot 的 start/end 是秒），帧号按生成帧率重算。
    """
    if abs(float(src_fps) - float(gen_fps)) < 1e-9:
        return shots
    out = []
    for sh in shots:
        sf = int(round(sh["start"] * gen_fps))
        ef = int(round(sh["end"] * gen_fps))
        out.append({"id": sh["id"], "start": sh["start"], "end": sh["end"],
                    "dur": sh["end"] - sh["start"],
                    "start_frame": sf, "end_frame": ef,
                    "split": sh.get("split", False)})
    return out


def ensure_gen_fps_source(src, meta, gen_fps, work_dir):
    """源片帧率与生成帧率不符时，转一条生成帧率的中间片再切段。

    为什么必须转而不是「切完让工作流自己重采样」：H3 工作流的
    VHS_LoadVideoFFmpeg.force_rate 写死 24，段源片进去会被二次重采样。
    段表里的帧号是按源片帧率算的，帧率一变就与生成内容错位；更糟的是
    4 秒下限按源片帧率换算（120fps → 480 帧），而工作流实际只有 96 帧，
    判据和产物说的不是同一件事。

    转换只重采样，不缩放、不重编码音频（音频由 extract_audio 另走原片）：
      · 时长必须守恒（±1 帧），否则段表末端会越界；
      · 中间片放包根，不在 分段生成用/ 里，避免被当成段源片扫进去。
    """
    if not RC.needs_resample(meta["fps"], gen_fps, meta.get("vfr")):
        return src, None
    work_dir.mkdir(parents=True, exist_ok=True)
    dest = work_dir / f"_源片{gen_fps:g}fps中间片.mp4"
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src),
           "-vf", f"fps={gen_fps:g}", "-c:v", "libx264", "-crf", "12",
           "-pix_fmt", "yuv420p", "-an", str(dest)]
    r = C.run(cmd)
    if r.returncode != 0:
        raise RuntimeError(f"生成帧率中间片失败：{r.stderr.strip()[-400:]}")
    # 时长守恒核对。期望帧数不能从容器 duration 算：容器时长取的是 format
    # duration，音轨比视频长时它是音轨的长度（实测 12s 视频 + 15s 音轨报 15s），
    # 算出来必然对不上。用视频流解码出的真实总帧数 ÷ 源片帧率才是视频时长。
    src_frames = total_frames(src)
    src_sec = src_frames / float(meta["fps"])
    want = int(round(src_sec * float(gen_fps)))
    got = total_frames(dest)
    if abs(got - want) > 1:
        raise RuntimeError(
            f"中间片时长不守恒：源片视频流 {src_frames} 帧 = {src_sec:.3f}s，"
            f"按 {gen_fps:g}fps 应得约 {want} 帧，实得 {got} 帧。"
            f"源片可能是 VFR 或含损坏帧，请先用 ffmpeg -vf fps={gen_fps:g} "
            f"手工转一条中间片核验")
    note = (f"源片 {meta['fps']}fps → 生成帧率 {gen_fps:g}fps 中间片"
            f"（{got} 帧 / {got / float(gen_fps):.3f}s）")
    return dest, note


def total_frames(src):
    """源片真实总帧数。必须用 nb_frames/nb_read_frames，不能用 duration×fps。

    实测：一条 218.337s / 30fps 的片，duration×fps = 6550，真实只有 6549 帧。
    用时长算会让末段帧号越界一帧，切出来少一帧，组装阶段整条停下。
    """
    r = C.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
               "-count_frames", "-show_entries", "stream=nb_read_frames",
               "-of", "csv=p=0", str(src)])
    try:
        n = int(r.stdout.split(",")[0].strip())
        if n > 0:
            return n
    except (ValueError, IndexError):
        pass
    # 退路：容器声明的 nb_frames（不解码，快，但个别容器没有）
    r = C.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
               "-show_entries", "stream=nb_frames", "-of", "csv=p=0", str(src)])
    try:
        n = int(r.stdout.split(",")[0].strip())
        if n > 0:
            return n
    except (ValueError, IndexError):
        pass
    raise RuntimeError(f"读不到源片总帧数：{src}")


def default_project_root(video):
    """默认项目根：<视频所在目录>/<视频名>复刻包/。

    复刻包与源视频放在一起——用户指定视频路径时，包就建在它旁边，
    不落到仓库的 out/ 里（那里用户找不到）。
    同名已存在则追加 -2、-3，绝不覆盖旧项目。
    """
    base = video.parent
    stem = video.stem
    root = base / f"{stem}复刻包"
    n = 2
    while root.exists():
        root = base / f"{stem}复刻包-{n}"
        n += 1
    return root


def run(args):
    root = Path(args.out).resolve() if args.out else None

    # 只重算：读现有配置，把帧数补齐档位刷新（改了 max_frames 后常用）
    if args.reindex:
        root = root or Path.cwd()
        try:
            cfg = RC.load_config(root)
        except RC.ConfigError as e:
            print(f"[错误] {e}")
            return 2
        for s in cfg["segments"]:
            s["padded_frames"] = RC.pad_frames(s["frames"])
        (root / "replica.json").write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        bad = [s["id"] for s in cfg["segments"] if s["frames"] > RC.FRAME_MAX]
        print(f"已刷新 {len(cfg['segments'])} 段帧数档位")
        if bad:
            print(f"[警告] 这些段超过单段上限 {RC.FRAME_MAX} 帧，需拆段：{', '.join(bad)}")
        return 0

    if not args.video:
        print("[错误] 需要给出视频路径，或使用 --reindex")
        return 2
    src = Path(args.video).resolve()
    if not src.is_file():
        print(f"[错误] 视频不存在：{src}")
        return 2
    miss = RC.require_tools()
    if miss:
        print(f"[错误] 缺少外部命令：{', '.join(miss)}")
        return 2

    meta = C.video_meta(src)
    if root is None:
        root = default_project_root(src)
        print(f"项目根 → {root}")

    # 生成帧率与源片帧率是两个量，不能混用（混用是高帧率源片建包失败的根因）：
    #   · 源片帧率决定「按什么时间轴切」——不能直接用，高帧率下 4 秒会超 345 帧；
    #   · 生成帧率决定「按什么档位提交」——H3 工作流写死 24，默认也取 24。
    # 源片帧率不符时先转一条生成帧率的中间片，段表与产物才说同一件事。
    gen_fps = float(args.fps or RC.GEN_FPS)
    src_fps = float(meta["fps"] or 0)
    if gen_fps <= 0:
        print(f"[错误] 生成帧率必须为正，实得 {gen_fps}")
        return 2
    min_sec = getattr(args, "min_sec", RC.MIN_SEG_SEC) or RC.MIN_SEG_SEC
    if min_sec < RC.MIN_SEG_SEC:
        print(f"[错误] --min-sec {min_sec:g} 低于硬下限 {RC.MIN_SEG_SEC:g}s，"
              f"不允许调低；请去掉该参数或调高")
        return 2
    max_fps = RC.max_gen_fps()
    if gen_fps > max_fps + 1e-9:
        print(f"[错误] 生成帧率 {gen_fps:g}fps 不可能合规："
              f"{min_sec:g}s × {gen_fps:g}fps = "
              f"{int(RC.min_seg_frames(gen_fps, min_sec))} 帧，"
              f"超过 H3 单段硬上限 {RC.FRAME_MAX} 帧。"
              f"生成帧率最高取 {max_fps:.2f}fps（默认 {RC.GEN_FPS}）")
        return 2
    if abs(gen_fps - RC.GEN_FPS) > 1e-9:
        print(f"[警告] 生成帧率 {gen_fps:g}fps 与 H3 工作流原生 {RC.GEN_FPS}fps 不同，"
              f"工作流的 VHS_LoadVideoFFmpeg.force_rate 与 VHS_VideoCombine.frame_rate "
              f"需同步改成 {gen_fps:g}，否则生成片会被二次重采样")

    max_frames = args.max_frames
    if not RC.is_valid_frames(RC.pad_frames(max_frames)) and max_frames > RC.FRAME_MAX:
        print(f"[错误] --max-frames 不能超过 {RC.FRAME_MAX}")
        return 2

    # 源片帧率不符 → 先转中间片，后续扫描/切段全用它。
    # 顺序不能反：用 24fps 的参数去扫 120fps 源片会算出错误帧号。
    # 干跑不写盘，改为扫源片后按秒换算帧号（报告帧数与正式跑一致）。
    cut_src, scan_fps = src, src_fps
    do_resample = RC.needs_resample(src_fps, gen_fps, meta.get("vfr"))
    if do_resample:
        if args.dry_run:
            print(f"[提示] dry-run 估算：源片 {src_fps}fps 需先转 "
                  f"{gen_fps:g}fps 中间片再切段（不写盘，帧号按秒换算）")
        else:
            try:
                cut_src, resample_note = ensure_gen_fps_source(
                    src, meta, gen_fps, root)
            except RuntimeError as e:
                print(f"[错误] {e}")
                return 2
            print(f"[提示] {resample_note}")
            scan_fps = gen_fps          # 中间片本身就是生成帧率

    shots, cut_diag = scan_cuts(cut_src, max_frames, scan_fps, args)
    if scan_fps != gen_fps:
        shots = rescale_shots(shots, scan_fps, gen_fps)
    min_frames = RC.min_seg_frames(gen_fps, min_sec)
    if max_frames < min_frames:
        print(f"[警告] --max-frames {max_frames} 小于 {min_sec:g}s 下限 "
              f"{min_frames} 帧，超过上限的段整段保留（不再均分）")
    segments, notes = build_segments(shots, gen_fps, max_frames, min_frames)
    if not segments:
        print("[错误] 没有切出任何段")
        return 2
    over = [s["id"] for s in segments if s["frames"] > RC.FRAME_MAX]
    if over:
        print(f"[错误] 这些段仍超过 {RC.FRAME_MAX} 帧，减小 --max-frames：{', '.join(over)}")
        return 2

    print(f"源片: {meta['name']}  {meta['width']}x{meta['height']}  "
          f"{meta['duration']:.3f}s  {src_fps}fps"
          f"  → 生成 {gen_fps:g}fps"
          + ("  [VFR 源，时码为近似值]" if meta["vfr"] else ""))
    print(f"切分: {len(shots)} 镜 → {len(segments)} 段  "
          f"引擎 {cut_diag['engine']}"
          + (f" 切点 {cut_diag['cuts']}" if cut_diag.get("cuts") is not None else ""))
    for n in notes:
        print(f"  · {n}")

    made = ensure_dirs(root, args.dry_run)
    if made:
        print("建目录: " + ", ".join(p.name for p in made))

    if args.dry_run:
        for s in segments:
            print(f"  {s['id']}  {s['start']:>8.3f}→{s['end']:<8.3f}  "
                  f"{s['frames']:>4} 帧 → 补齐 {RC.pad_frames(s['frames'])}"
                  + ("  [均分]" if s["split"] else ""))
        print("dry-run：未写入任何文件。")
        return 0

    src_dir = RC.dirs(root)["src"]
    cut_segments(cut_src, segments, src_dir, dry_run=False, fps=gen_fps)
    # 音轨一律从原片抽：中间片是 -an 转出来的，没有音轨
    audio = root / "原片音轨.m4a"
    if meta["has_audio"]:
        extract_audio(src, audio, args.audio_offset, dry_run=False)
    write_table(src_dir, segments, dry_run=False)
    # 源片描述占位与段源片并排：这是看片记录（中文），不是生成提示词
    write_src_descriptions(segments, src_dir, dry_run=False)

    cfg = make_config(segments, meta, args, gen_fps)
    # 两张帧数表要在 cfg 之后写：补齐后帧数表第三列取自 config 的 role
    write_frame_tables(src_dir, segments, cfg, dry_run=False)
    (root / "replica.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"写入 {len(segments)} 段源片 + 源片描述 + 两张帧数表 → {src_dir}")
    print(f"配置 → {root / 'replica.json'}")
    split_n = sum(1 for s in segments if s["split"])
    if split_n:
        print(f"[提示] {split_n} 段是均分产生（边界非画面切点），见上方明细")

    write_pack_readme(root, cfg, meta, split_n)

    # 建包收尾自动出生成提示词骨架：--all-segments 让全部段都有 提示词/NNN.txt。
    # 此刻 role 还没填，正常模式会一段都不建；骨架先备好，填 role 后直接往里写。
    print("--- 生成提示词骨架（rc_plan --all-segments） ---")
    rc = C.run([sys.executable, str(Path(__file__).parent / "rc_plan.py"),
                str(root), "--all-segments"])
    if rc.returncode != 0:
        print("[警告] 骨架生成失败，请手动跑 tools/rc_plan.py "
              f"（exit {rc.returncode}）")

    print("下一步：")
    print("  1. 看片填 分段生成用/NNN.txt（源片中文描述，只写看得见的）")
    print("  2. 填 replica.json 的 role，放角色图到 角色替换参考图/，"
          "角色四视图提示词写进 参考图提示词/")
    print("  3. 按 review/review_plan.md 填 提示词/NNN.txt，"
          "跑 tools/rc_check.py 机检")
    return 0


def make_test_video(dest, dur=6.0, fps=24, with_audio=False):
    """造两段明显不同的画面拼接片做回归夹具。

    with_audio=True 时带一条正弦音轨——音轨抽取路径只在这种夹具下才会跑到，
    无音轨夹具会让 extract_audio 整段跳过，掩盖目录推导错误。
    """
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-f", "lavfi", "-i", f"testsrc2=s=320x240:d={dur / 2}:r={fps}",
           "-f", "lavfi", "-i", f"smptebars=s=320x240:d={dur / 2}:r={fps}"]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}"]
    cmd += ["-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map", "[v]"]
    if with_audio:
        cmd += ["-map", "2:a", "-c:a", "aac"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(dest)]
    r = C.run(cmd)
    assert r.returncode == 0, r.stderr[-300:]


def selftest():
    miss = RC.require_tools()
    if miss:
        print(f"selftest SKIP（缺 {', '.join(miss)}）")
        return 0
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="rc_init_st_"))
    try:
        # 用例 1：段表构造——够长的镜头不拆、长镜头均分、每段不短于 4 秒
        fps = 24.0
        minf = RC.min_seg_frames(fps)          # 24fps → 96 帧 = 4.0s
        assert minf == 96, f"24fps 的 4s 下限应为 96 帧，实得 {minf}"
        shots = [
            {"id": "S001", "start": 0.0, "end": 5.0, "dur": 5.0,
             "start_frame": 0, "end_frame": 120, "split": False},
            {"id": "S002", "start": 5.0, "end": 24.0, "dur": 19.0,
             "start_frame": 120, "end_frame": 576, "split": False},
        ]
        segs, notes = build_segments(shots, fps, max_frames=141, min_frames=minf)
        # 456 帧 ÷ 141 = 3.23 → 4 段（每段 114 帧 = 4.75s），加首段共 5 段
        assert len(segs) == 5, f"应为 1 + 4 段，实得 {len(segs)}"
        assert segs[0]["frames"] == 120 and not segs[0]["split"]
        assert all(s["split"] for s in segs[1:]), "长镜头均分的段必须标 split"
        assert sum(s["frames"] for s in segs) == 576, \
            f"帧数总和应守恒 576，实得 {sum(s['frames'] for s in segs)}"
        assert all(s["frames"] <= 141 for s in segs), "均分后仍超上限"
        assert all(s["frames"] >= minf for s in segs), \
            f"均分段不得短于 4s：{[s['frames'] for s in segs]}"
        assert any("均分" in n for n in notes)

        # 用例 1b：4s 下限——3s 镜头必须并入后一段，再按上限切成两段 4s
        short = [
            {"id": "S001", "start": 0.0, "end": 3.0, "dur": 3.0,
             "start_frame": 0, "end_frame": 72, "split": False},
            {"id": "S002", "start": 3.0, "end": 8.0, "dur": 5.0,
             "start_frame": 72, "end_frame": 192, "split": False},
        ]
        bsegs, bnotes = build_segments(short, fps, max_frames=141, min_frames=minf)
        assert sum(s["frames"] for s in bsegs) == 192, "合并后帧数应守恒 192"
        assert all(s["frames"] >= minf for s in bsegs), \
            f"合并后不得有短于 4s 的段：{[s['frames'] for s in bsegs]}"
        assert all(s["frames"] <= 141 for s in bsegs), \
            f"合并后仍超上限：{[s['frames'] for s in bsegs]}"
        assert any("短于 4s 下限" in n for n in bnotes), "notes 应写明 4s 下限"
        # 3s 镜头单独成段是违规的——先并入再切，切点总数必须是 2 不是 3
        assert len(bsegs) == 2, f"192 帧应切成 2 段，实得 {len(bsegs)}"

        # 用例 1c：上限与下限打架时整段保留（190 帧切两段各 95 帧 = 3.96s 违规）
        longish = [{"id": "S001", "start": 0.0, "end": 190 / fps, "dur": 190 / fps,
                    "start_frame": 0, "end_frame": 190, "split": False}]
        csegs, cnotes = build_segments(longish, fps, max_frames=141, min_frames=minf)
        assert len(csegs) == 1 and csegs[0]["frames"] == 190, \
            f"190 帧应整段保留，实得 {[(s['frames']) for s in csegs]}"
        assert not csegs[0]["split"], "整段保留不是均分段"
        assert any("整段保留" in n for n in cnotes), "notes 应写明整段保留"

        # 用例 1d：碎段必须合并——这是实测 120/214 段短于下限的回归用例。
        # 10 个 0.375s 镜头（90 帧）后接一个 6s 镜头，必须并到 234 帧再切两段。
        tiny = [{"id": f"S{i:03d}", "start": i * 9 / fps, "end": (i + 1) * 9 / fps,
                 "dur": 9 / fps, "start_frame": i * 9, "end_frame": (i + 1) * 9,
                 "split": False} for i in range(10)]
        tiny.append({"id": "S099", "start": 90 / fps, "end": 234 / fps,
                     "dur": 144 / fps, "start_frame": 90, "end_frame": 234,
                     "split": False})
        msegs, mnotes = build_segments(tiny, fps, max_frames=141, min_frames=minf)
        assert sum(s["frames"] for s in msegs) == 234, \
            f"合并后帧数应守恒 234，实得 {sum(s['frames'] for s in msegs)}"
        assert all(s["frames"] >= minf for s in msegs), \
            f"合并后不应有短于 4s 的段：{[s['frames'] for s in msegs]}"
        assert len(msegs) == 2, f"234 帧应切成 2 段，实得 {len(msegs)}"
        assert all(s["merged"] for s in msegs), "合并出来的段必须标 merged"
        assert any("并入" in n for n in mnotes), "notes 应写明合并动作"
        # 合并不能改变总时长
        assert abs(sum(s["end"] - s["start"] for s in msegs) - 234 / fps) < 1e-6, \
            "合并后总时长应守恒 234 帧"

        # 用例 1e：整片本身短于 4s 时不能死循环，也不能凭空拉长
        one = [{"id": "S001", "start": 0.0, "end": 5 / fps, "dur": 5 / fps,
                "start_frame": 0, "end_frame": 5, "split": False}]
        osegs, _ = build_segments(one, fps, max_frames=141, min_frames=minf)
        assert len(osegs) == 1 and osegs[0]["frames"] == 5, "单段时原样返回"

        # 用例 1f：4s 下限超过 H3 单段硬上限时必须报错而不是静默出短段
        # 120fps 的 4s = 480 帧 > 345，这个帧率做不出合规的 4 秒段
        assert RC.min_seg_frames(120) == 480, RC.min_seg_frames(120)
        try:
            build_segments(one, fps=120.0, max_frames=141,
                           min_frames=RC.min_seg_frames(120))
        except ValueError as e:
            assert "硬上限" in str(e), f"错误信息应说明硬上限：{e}"
        else:
            raise AssertionError("4s 下限超过 345 帧应抛 ValueError")
        # 用例 2：帧数补齐档位——所有段都落在 H3 档位上
        for s in segs:
            assert RC.is_valid_frames(RC.pad_frames(s["frames"]))
        # 用例 3：真实视频端到端——切段产物存在且帧数对得上
        vid = tmp / "t.mp4"
        # 夹具必须带音轨：无音轨时 extract_audio 整段跳过，测不到音轨落点。
        # 12 秒片 = 两个 6 秒镜头：短于 4 秒的下限会被合并，夹具必须够长才能
        # 验到「多段」路径，否则测试会因为 4s 合并退化成单段而假绿。
        make_test_video(vid, dur=12.0, with_audio=True)
        proj = tmp / "proj"
        rc = run(argparse.Namespace(
            video=str(vid), out=str(proj), fps=24.0, max_frames=141,
            audio_offset=0.0, title="st", reindex=False, dry_run=False))
        assert rc == 0, f"run 应返回 0，实得 {rc}"
        cfg = json.loads((proj / "replica.json").read_text(encoding="utf-8"))
        assert cfg["schema"] == "replica/1"
        assert len(cfg["segments"]) >= 2, "两个 6 秒镜头应切出 2 段"
        for s in cfg["segments"]:
            p = proj / s["source"]
            assert p.is_file(), f"缺源片 {p}"
            assert s["padded_frames"] >= s["frames"], "补齐帧数不应小于原始帧数"
            assert RC.is_valid_frames(s["padded_frames"]), "补齐帧数不在档位上"
            # 硬规则：每段不得短于 4 秒（24fps 下 96 帧）
            assert s["frames"] >= 96, \
                f"{s['id']} 只有 {s['frames']} 帧（{s['frames'] / 24:.2f}s），短于 4s 下限"
            # 规则：切出的源片帧数必须与段表声明一致。
            # 秒级 trim 的浮点边界会少出 1–2 帧，实测 128 段里 13 段不符。
            got = int(C.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                             "-count_frames", "-show_entries",
                             "stream=nb_read_frames", "-of", "csv=p=0",
                             str(p)]).stdout.split(",")[0])
            assert got == s["frames"], \
                f"{s['id']} 切出 {got} 帧，段表声明 {s['frames']} 帧"
        assert (proj / "分段生成用" / "段表.csv").is_file()
        # 规则：音轨必须落在包根，不能再套一层同名目录
        assert (proj / "原片音轨.m4a").is_file(), "音轨未抽到包根"
        assert not (proj / "分段生成用" / "分段生成用").exists(), \
            "多建了一层 分段生成用/分段生成用/（extract_audio 重复推导目录）"
        # 规则：建包即建齐全部目录，下游只往里写文件
        for want in ("分段生成用", "提示词", "角色替换参考图", "参考图提示词",
                     "review", "完成分段", "完成分段/对比", "完成分段/最终组装"):
            assert (proj / want).is_dir(), f"建包缺目录：{want}"
        # 规则：角色替换参考图/ 只放角色图与四视图提示词，不建子目录
        assert not (proj / "角色替换参考图" / "资产").exists(), \
            "角色替换参考图/ 不应有 资产/ 子目录"
        assert (proj / "角色替换参考图" / PROMPT_SHEET).is_file(), \
            "角色替换参考图/ 缺人物四视图提示词.txt"
        # 规则：包内说明书必须有内容
        assert (proj / "复刻包说明.md").is_file(), "缺 复刻包说明.md"
        assert (proj / "复刻包说明.md").stat().st_size > 0, "复刻包说明.md 不应为空"
        # 硬规则：说明书与 replica.json 都必须写明 4s 下限，否则使用者
        # 不知道短段是违规的，手工改短再重跑也没人拦
        readme = (proj / "复刻包说明.md").read_text(encoding="utf-8")
        assert "不得短于 4 秒" in readme, "复刻包说明.md 应写明 4s 分段下限"
        out_cfg = json.loads((proj / "replica.json").read_text(encoding="utf-8"))
        assert out_cfg.get("min_seg_sec") == 4.0, \
            f"replica.json 应写 min_seg_sec=4.0，实得 {out_cfg.get('min_seg_sec')}"
        # 段表.csv 必须带「是否合并」列，否则分不清原生切点与下限合并
        rows = (proj / "分段生成用" / "段表.csv").read_text(
            encoding="utf-8").splitlines()
        assert "是否合并" in rows[0], f"段表.csv 应含「是否合并」列：{rows[0]}"
        # 规则：两张帧数表——行数等于段数，补齐值落在 5+17n 档位且 ≥90，三列齐全
        p1 = proj / "分段生成用" / "原始帧数.txt"
        p2 = proj / "分段生成用" / "补齐后帧数.txt"
        rows1 = [ln for ln in p1.read_text(encoding="utf-8").splitlines() if ln.strip()]
        rows2 = [ln for ln in p2.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows1) == len(cfg["segments"]), "原始帧数.txt 行数应等于段数"
        assert len(rows2) == len(cfg["segments"]), "补齐后帧数.txt 行数应等于段数"
        for ln in rows2:
            cols = ln.split("\t")
            assert len(cols) == 3, f"补齐后帧数.txt 应为三列：{ln}"
            assert RC.is_valid_frames(int(cols[1])), f"补齐帧数不在档位：{ln}"
        # 规则：source 描述与源片并排；生成提示词在独立 提示词/，建包时就出齐骨架
        for s in cfg["segments"]:
            desc = proj / "分段生成用" / f"{s['id']}.txt"
            assert desc.is_file(), f"缺源片描述：{desc}"
            assert "源片描述" in desc.read_text(encoding="utf-8"), \
                "分段生成用/NNN.txt 应是源片描述，不是生成提示词"
            pp = RC.prompt_path(proj, s["id"])
            assert pp.parent.name == "提示词", \
                "生成提示词应落在独立的 提示词/ 目录"
            assert pp.is_file(), f"建包应自动出生成提示词骨架，缺：{pp}"
            body = pp.read_text(encoding="utf-8")
            # 建包时 role 为空 → 骨架走 pending 分支，只有一句 TODO 待定；
            # 定了角色后 rc_plan 才会展开成完整中文单段结构。两种形态都要认。
            if "role 未填" in body:
                assert "TODO" in body, f"{pp.name}：pending 骨架应写明待定"
            else:
                for sec in (rc_plan.ROLE_CARD_MARK_FOR_TEST,
                            rc_plan.REPLACE_TPL_PREFIX,
                            rc_plan.AUDIO_LINE_FOR_TEST):
                    assert sec in body, f"{pp.name} 缺中文单段结构：{sec}"
        assert RC.load_config(proj)["segments"][0]["role"] == "", "角色默认应为空"
        # 规则：fps 字段必须是生成帧率，源片帧率只记在 source.fps（两者不可混用）
        assert out_cfg["fps"] == 24.0, f"fps 应为生成帧率 24，实得 {out_cfg['fps']}"
        assert out_cfg["source"]["fps"] == 24.0, "source.fps 应记源片帧率"
        assert not (proj / "_源片24fps中间片.mp4").exists(), \
            "源片本来就是 24fps，不应生成中间片"

        # 用例 3b：120fps 源片——这是「高帧率源片任何切法都不合规」的回归用例。
        # 直接按源片帧率换算 4 秒得 480 帧 > 345，必然失败；正确做法是先把源片
        # 重采样到生成帧率 24，此时 4 秒只有 96 帧，完全合规。
        vid120 = tmp / "hi.mp4"
        make_test_video(vid120, dur=12.0, fps=120, with_audio=True)
        proj120 = tmp / "proj120"
        rc120 = run(argparse.Namespace(
            video=str(vid120), out=str(proj120), fps=None, max_frames=141,
            audio_offset=0.0, title="hi", reindex=False, dry_run=False))
        assert rc120 == 0, f"120fps 源片应能建包，实得 exit {rc120}"
        cfg120 = json.loads((proj120 / "replica.json").read_text(encoding="utf-8"))
        assert cfg120["fps"] == 24.0, f"120fps 源片的生成帧率应为 24，实得 {cfg120['fps']}"
        assert cfg120["source"]["fps"] == 120.0, \
            f"source.fps 应保留源片真实帧率 120，实得 {cfg120['source']['fps']}"
        mid = proj120 / "_源片24fps中间片.mp4"
        assert mid.is_file(), "120fps 源片应生成 24fps 中间片"
        # 中间片时长守恒：12s × 24fps = 288 帧
        mid_frames = total_frames(mid)
        assert abs(mid_frames - 288) <= 1, \
            f"中间片应约 288 帧（12s×24fps），实得 {mid_frames}"
        # 每段都必须满足 4s 下限与 345 帧上限——这正是原方案做不到的
        for s in cfg120["segments"]:
            sec = s["frames"] / cfg120["fps"]
            assert sec >= 4.0 - 1e-9, \
                f"{s['id']} 只有 {sec:.2f}s，短于 4s 下限"
            assert s["frames"] <= RC.FRAME_MAX, \
                f"{s['id']} {s['frames']} 帧超过 H3 单段硬上限"
            assert s["padded_frames"] <= RC.FRAME_MAX, \
                f"{s['id']} 补齐后 {s['padded_frames']} 帧超过硬上限"
        # 段源片必须是从中间片切的 24fps，帧数对得上
        for s in cfg120["segments"]:
            p = proj120 / s["source"]
            assert p.is_file(), f"缺段源片 {p}"
            assert abs(C.video_meta(p)["fps"] - 24) < 0.01, \
                f"{s['id']} 段源片应为 24fps，实得 {C.video_meta(p)['fps']}"

        # 用例 3c：生成帧率调到数学上无解时必须早退报错（不是静默出短段）
        assert run(argparse.Namespace(
            video=str(vid120), out=str(tmp / "bad"), fps=120.0, max_frames=141,
            audio_offset=0.0, title="bad", reindex=False, dry_run=False)) == 2, \
            "--fps 120 应直接 exit 2（4s×120fps=480 帧 > 345）"
        assert not (tmp / "bad").exists() or \
            not (tmp / "bad" / "replica.json").exists(), \
            "无解时不应写出任何配置"
        # 用例 4：--reindex 幂等且能刷新档位
        before = [s["padded_frames"] for s in cfg["segments"]]
        assert run(argparse.Namespace(
            video=None, out=str(proj), fps=24.0, max_frames=141,
            audio_offset=0.0, title=None, reindex=True, dry_run=False)) == 0
        after = [s["padded_frames"] for s in
                 json.loads((proj / "replica.json").read_text(encoding="utf-8"))["segments"]]
        assert before == after, f"reindex 应幂等：{before} != {after}"
        print("selftest PASS（4s 下限：合并/上限冲突整段保留/守恒 / 120fps 源片"
              "自动转 24fps 中间片 / 无解帧率早退 / 均分标记 / 档位校验 / "
              "真实视频端到端 / reindex 幂等）")
        return 0
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    RC.utf8_stdout()
    ap = argparse.ArgumentParser(
        description="建复刻项目：任意视频 → 段表 + 目录骨架 + replica.json")
    ap.add_argument("video", nargs="?", help="源视频路径")
    ap.add_argument("--out", help="项目目录（默认当前目录）")
    ap.add_argument("--fps", type=float, default=None,
                    help=f"生成帧率（默认 {RC.GEN_FPS}，即 H3 工作流原生帧率）。"
                         f"不是源片帧率——源片不是这个帧率时会自动转中间片。"
                         f"可调到 {RC.max_gen_fps():.1f}fps 以下，超过则 4s 段必然"
                         f"超出单段硬上限 {RC.FRAME_MAX} 帧")
    ap.add_argument("--max-frames", type=int, default=141,
                    help="单段最大帧数（默认 141 = 5+17×8，约 5.9s@24fps）。"
                         "按上限均分会跌破 4s 下限的镜头整段保留")
    ap.add_argument("--min-sec", type=float, default=RC.MIN_SEG_SEC,
                    help=f"单段最小秒数（默认 {RC.MIN_SEG_SEC:g}，不可调低）。"
                         "更短的相邻镜头会合并——4s 是硬下限，低于它的段"
                         "只有成本没有还原度；调高（如 6）可让节奏更缓")
    ap.add_argument("--audio-offset", type=float, default=0.0,
                    help="原片音轨裁掉的开头秒数（默认 0）")
    ap.add_argument("--title", help="项目标题（默认取视频文件名）")
    ap.add_argument("--reindex", action="store_true", help="只重算帧数档位，不重新切段")
    ap.add_argument("--from-legacy", action="store_true",
                    help="从老复刻包接管：读 原始帧数.txt / 补齐后帧数.txt 生成配置")
    ap.add_argument("--dry-run", action="store_true", help="只列计划，不写文件")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if args.from_legacy:
        return run_legacy(args)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
