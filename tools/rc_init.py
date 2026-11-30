# -*- coding: utf-8 -*-
"""01 段 · 建复刻项目：任意视频 → 可复刻的段表与目录骨架。

与 rv_split 分工：rv_split 只输出镜头区间（给「反推」看），本脚本在其上
补三件复刻必需的东西——按生成窗口切段的段表、H3 帧数档位、replica.json。

切段策略（两条都执行）：
  1. 原生镜头边界（场景检测）优先，这是唯一「不是猜的」边界；
  2. 超过 --max-frames 的镜头在内部均分，标 split=True 并且不当作切点。

为什么要有均分：H3 单段上限 362 帧（约 15 s @24fps），长镜头不切根本提交不了。
均分是明确的取舍——报告里必须写出哪些段是均分的，不能让下游以为都是原生切点。

用法：
  python tools/rc_init.py <视频>                       # 在当前目录建项目
  python tools/rc_init.py <视频> --out <项目目录>
  python tools/rc_init.py <视频> --max-frames 141 --fps 24
  python tools/rc_init.py <项目目录> --reindex          # 只重算帧数表
  python tools/rc_init.py --selftest

产物：
  <项目>/replica.json            配置（段表/帧率/角色/后端）
  <项目>/补齐生成用/NNN.mp4       按段切出的源片（--apply 才写）
  <项目>/补齐生成用/段表.csv      段号/起止帧/时长/补齐帧/是否均分
  <项目>/提示词/  替换用参考图/  完成分段/   （空目录 + .gitkeep）
"""
import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rc_common as RC          # noqa: E402
import rv_common as C           # noqa: E402

TAG = "rc_init"


def build_segments(shots, fps, max_frames, min_frames=RC.FRAME_BASE):
    """镜头区间 → 复刻段表。

    两条边界都必须处理，只是方向相反：
      · 太长的镜头按 --max-frames 均分（H3 单段上限）；
      · 太短的镜头**向后合并**到相邻段（H3 单段下限 22 帧）。
        不合并的代价是实打实的：实测一条 MV 有 120/214 段短于 22 帧，
        每段都要补到 22 帧再在组装时裁回去，生成量翻倍、内容还是编的。
    合并后的段标 merged=True，边界不是原生切点，报告里必须写明。

    返回 (segments, notes)。notes 逐条说明某段为什么被均分或合并。
    """
    segments, notes = [], []
    max_sec = max_frames / fps if fps else 0

    # 第一遍：按上限均分长镜头，得到候选段
    raw = []
    for sh in shots:
        dur = sh["end"] - sh["start"]
        frames = int(sh["end_frame"]) - int(sh["start_frame"])
        if frames < 1:
            continue
        if not max_sec or dur <= max_sec * 1.01:
            raw.append({"start": sh["start"], "end": sh["end"], "frames": frames,
                        "split": bool(sh.get("split", False)), "from_shot": sh["id"],
                        "sf": int(sh["start_frame"]), "merged_shots": [sh["id"]]})
            continue
        n = int(-(-dur // max_sec))
        step = dur / n
        notes.append(
            f"{sh['id']}: {dur:.3f}s / {frames} 帧超过单段上限 {max_frames} 帧，均分 {n} 段"
            f"（边界非画面切点）")
        for i in range(n):
            st = sh["start"] + step * i
            en = sh["end"] if i == n - 1 else sh["start"] + step * (i + 1)
            sf = int(sh["start_frame"] + round((st - sh["start"]) * fps))
            ef = int(sh["start_frame"] + round((en - sh["start"]) * fps))
            raw.append({"start": round(st, 3), "end": round(en, 3),
                        "frames": max(1, ef - sf), "split": True,
                        "from_shot": sh["id"], "sf": sf,
                        "merged_shots": [f"{sh['id']}.{i + 1}"]})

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
                f"{cur['from_shot']}: {cur['frames']} 帧短于下限 {min_frames}，"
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
                f"{cur['from_shot']}: {cur['frames']} 帧短于下限 {min_frames}，"
                f"并入前一段 {prev['from_shot']}（{prev['frames']}+{cur['frames']} 帧）")
            raw[i - 1:i + 1] = [{
                "start": prev["start"], "end": cur["end"],
                "frames": prev["frames"] + cur["frames"],
                "split": False, "merged": True,
                "from_shot": prev["from_shot"], "sf": prev["sf"],
                "merged_shots": merged_from,
            }]
            i = max(0, i - 1)

    # 第三遍：合并后可能又超上限，再按上限拆开
    final = []
    for s in raw:
        if s["frames"] <= max_frames:
            final.append(s)
            continue
        dur = s["end"] - s["start"]
        n = int(-(-dur // max_sec)) if max_sec else 1
        step = dur / n
        notes.append(
            f"{s['from_shot']}: 合并后 {s['frames']} 帧超过上限 {max_frames}，再拆 {n} 段")
        for k in range(n):
            st = s["start"] + step * k
            en = s["end"] if k == n - 1 else s["start"] + step * (k + 1)
            sf = s["sf"] + int(round((st - s["start"]) * fps))
            ef = s["sf"] + int(round((en - s["start"]) * fps))
            final.append({"start": round(st, 3), "end": round(en, 3),
                          "frames": max(1, ef - sf), "split": True, "merged": True,
                          "from_shot": s["from_shot"], "sf": sf,
                          "merged_shots": s["merged_shots"]})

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
    """抽原片音轨。offset 是「原片开头到段表起点」的秒数，供组装对齐。"""
    if dry_run:
        return None
    d = RC.dirs(dest.parent)["src"]
    d.mkdir(parents=True, exist_ok=True)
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
        w.writerow(["段号", "起始秒", "结束秒", "原始帧数", "补齐帧数", "是否均分", "来源镜头"])
        for s in segments:
            w.writerow([s["id"], s["start"], s["end"], s["frames"],
                        RC.pad_frames(s["frames"]) if s["frames"] <= RC.FRAME_MAX else "",
                        "是" if s["split"] else "否", s["from_shot"]])
    return p


def make_config(segments, meta, args):
    """生成 replica.json。角色留空 = 该段用原片，需要用户/agent 后填。"""
    return {
        "schema": "replica/1",
        "title": args.title or Path(meta["path"]).stem,
        "source": {"path": meta["path"], "sha256": meta["sha256"],
                   "duration": meta["duration"], "width": meta["width"],
                   "height": meta["height"], "fps": meta["fps"]},
        "fps": args.fps or meta["fps"],
        "audio_offset": args.audio_offset,
        "audio_source": "补齐生成用/原片音轨.m4a",
        "segments": [
            {"id": s["id"], "frames": s["frames"],
             "padded_frames": RC.pad_frames(s["frames"]),
             "role": "", "source": f"补齐生成用/{s['id']} {s['frames']}.mp4",
             "split": s["split"], "merged": s.get("merged", False),
             "from_shot": s["from_shot"], "merged_shots": s.get("merged_shots", []),
             "start": s["start"], "end": s["end"]}
            for s in segments
        ],
        "backend": {
            "kind": "runninghub",
            "mode": "ai", "instance": "plus", "megapixels": "2",
            "concurrency": 3, "max_attempts": 3,
            "prompt_style": "r2va",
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
    for key in ("src", "prompt", "ref", "out", "compare", "final"):
        p = d[key]
        if not p.is_dir():
            made.append(p)
            if not dry_run:
                p.mkdir(parents=True, exist_ok=True)
                (p / ".gitkeep").touch()
    if not dry_run and not (root / ".gitignore").exists():
        (root / ".gitignore").write_text(
            "# 复刻项目：素材与产物不入库\n"
            "补齐生成用/*.mp4\n完成分段/**/*.mp4\n完成分段/**​/*.m4a\n"
            "rc_state_*.json\n", encoding="utf-8")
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
    """从老复刻包原地接管：读两张表 + 已有源片，写 replica.json。"""
    root = Path(args.out).resolve() if args.out else Path.cwd()
    src_dir = RC.dirs(root)["src"]
    if not src_dir.is_dir():
        print(f"[错误] 这里不是老复刻包（缺 {src_dir.name}/）")
        return 2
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

    # 帧率：优先从第一段源片读，读不到用 24（老包全部按 24fps 生成）
    fps = args.fps
    if not fps:
        try:
            fps = C.video_meta(RC.seg_source_path(root, {"segments": segs}, segs[0]))["fps"]
        except Exception:                    # noqa: BLE001
            fps = 24.0
    audio = src_dir / "原片音轨.m4a"
    cfg = {
        "schema": "replica/1",
        "title": args.title or root.name,
        "source": {"path": "", "sha256": "", "duration": 0.0,
                   "width": 0, "height": 0, "fps": fps},
        "fps": fps,
        "audio_offset": args.audio_offset,
        "audio_source": (f"{src_dir.name}/{audio.name}" if audio.is_file() else ""),
        "segments": segs,
        "backend": {"kind": "runninghub", "mode": "ai", "instance": "plus",
                    "megapixels": "2", "concurrency": 3, "max_attempts": 3,
                    "apps": {"single": "", "dual": ""}, "roles": {}},
        "output": {"filename": "{title}_final.mp4", "crf": 10, "metadata": {}},
    }
    (root / "replica.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"配置 → {root / 'replica.json'}（帧率 {fps}）")
    print("下一步：核对 backend.apps 的应用 ID、按需改 role 名，"
          "再跑 tools/rc_check.py 或 tools/rc_submit.py")
    return 0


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


def run(args):
    root = Path(args.out).resolve() if args.out else Path.cwd()

    # 只重算：读现有配置，把帧数补齐档位刷新（改了 max_frames 后常用）
    if args.reindex:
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
    fps = args.fps or meta["fps"]
    if not fps:
        print("[错误] 读不到帧率，请用 --fps 指定")
        return 2
    max_frames = args.max_frames
    if not RC.is_valid_frames(RC.pad_frames(max_frames)) and max_frames > RC.FRAME_MAX:
        print(f"[错误] --max-frames 不能超过 {RC.FRAME_MAX}")
        return 2

    shots, cut_diag = scan_cuts(src, max_frames, fps, args)
    min_frames = max(1, getattr(args, "min_frames", RC.FRAME_BASE))
    segments, notes = build_segments(shots, fps, max_frames, min_frames)
    if not segments:
        print("[错误] 没有切出任何段")
        return 2
    over = [s["id"] for s in segments if s["frames"] > RC.FRAME_MAX]
    if over:
        print(f"[错误] 这些段仍超过 {RC.FRAME_MAX} 帧，减小 --max-frames：{', '.join(over)}")
        return 2

    print(f"源片: {meta['name']}  {meta['width']}x{meta['height']}  "
          f"{meta['duration']:.3f}s  {fps}fps"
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
    cut_segments(src, segments, src_dir, dry_run=False, fps=fps)
    audio = RC.dirs(root)["src"] / "原片音轨.m4a"
    if meta["has_audio"]:
        extract_audio(src, audio, args.audio_offset, dry_run=False)
    write_table(src_dir, segments, dry_run=False)

    cfg = make_config(segments, meta, args)
    cfg["fps"] = fps
    (root / "replica.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"写入 {len(segments)} 段源片 → {src_dir}")
    print(f"配置 → {root / 'replica.json'}")
    split_n = sum(1 for s in segments if s["split"])
    if split_n:
        print(f"[提示] {split_n} 段是均分产生（边界非画面切点），见上方明细")
    print("下一步：填 replica.json 的 role（谁出镜），放参考图到 替换用参考图/，"
          "再跑 tools/rc_plan.py")
    return 0


def make_test_video(dest, dur=6.0, fps=24):
    """造两段明显不同的画面拼接片做回归夹具。"""
    cmd = ["ffmpeg", "-y", "-v", "error",
           "-f", "lavfi", "-i", f"testsrc2=s=320x240:d={dur / 2}:r={fps}",
           "-f", "lavfi", "-i", f"smptebars=s=320x240:d={dur / 2}:r={fps}",
           "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
           "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(dest)]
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
        # 用例 1：段表构造——短镜头不拆、长镜头均分、帧数正确
        fps = 24.0
        shots = [
            {"id": "S001", "start": 0.0, "end": 1.0, "dur": 1.0,
             "start_frame": 0, "end_frame": 24, "split": False},
            {"id": "S002", "start": 1.0, "end": 20.0, "dur": 19.0,
             "start_frame": 24, "end_frame": 480, "split": False},
        ]
        segs, notes = build_segments(shots, fps, max_frames=141, min_frames=22)
        # 141 帧 @24fps = 5.875s；19s ÷ 5.875 = 3.23 → 向上取整 4 段，加首段共 5 段
        assert len(segs) == 5, f"应为 1 + 4 段，实得 {len(segs)}"
        assert segs[0]["frames"] == 24 and not segs[0]["split"]
        assert all(s["split"] for s in segs[1:]), "长镜头均分的段必须标 split"
        assert sum(s["frames"] for s in segs) == 480, \
            f"帧数总和应守恒 480，实得 {sum(s['frames'] for s in segs)}"
        assert all(s["frames"] <= 141 for s in segs), "均分后仍超上限"
        assert any("均分" in n for n in notes)

        # 用例 1b：碎段必须合并——这是实测 120/214 段短于 22 帧的回归用例。
        # MV 快切素材里 9 帧（0.3s）镜头成片出现，不合并会让生成量翻倍
        # （每段补到 22 帧再在组装时裁回 9 帧，内容还是模型编的）。
        tiny = [{"id": f"S{i:03d}", "start": i * 0.3, "end": (i + 1) * 0.3,
                 "dur": 0.3, "start_frame": i * 9, "end_frame": (i + 1) * 9,
                 "split": False} for i in range(10)]
        msegs, mnotes = build_segments(tiny, fps, max_frames=141, min_frames=22)
        assert sum(s["frames"] for s in msegs) == 90, \
            f"合并后帧数应守恒 90，实得 {sum(s['frames'] for s in msegs)}"
        # 22 帧下限：9×3=27 够，9×2=18 不够 → 每 3 个 9 帧镜头并成 27 帧
        assert all(s["frames"] >= 22 for s in msegs), \
            f"合并后不应有短于 22 帧的段：{[s['frames'] for s in msegs]}"
        assert all(s["merged"] for s in msegs), "合并出来的段必须标 merged"
        assert any("并入" in n for n in mnotes), "notes 应写明合并动作"
        # 合并不能改变总时长
        assert abs(sum(s["end"] - s["start"] for s in msegs) - 3.0) < 1e-6, \
            "合并后总时长应守恒 3.0s"

        # 用例 1c：整片只有一段且短于下限时不能死循环
        one = [{"id": "S001", "start": 0.0, "end": 0.2, "dur": 0.2,
                "start_frame": 0, "end_frame": 5, "split": False}]
        osegs, _ = build_segments(one, fps, max_frames=141, min_frames=22)
        assert len(osegs) == 1 and osegs[0]["frames"] == 5, "单段时原样返回"
        # 用例 2：帧数补齐档位——所有段都落在 H3 档位上
        for s in segs:
            assert RC.is_valid_frames(RC.pad_frames(s["frames"]))
        # 用例 3：真实视频端到端——切段产物存在且帧数对得上
        vid = tmp / "t.mp4"
        make_test_video(vid)
        proj = tmp / "proj"
        rc = run(argparse.Namespace(
            video=str(vid), out=str(proj), fps=24.0, max_frames=141,
            audio_offset=0.0, title="st", reindex=False, dry_run=False))
        assert rc == 0, f"run 应返回 0，实得 {rc}"
        cfg = json.loads((proj / "replica.json").read_text(encoding="utf-8"))
        assert cfg["schema"] == "replica/1"
        assert len(cfg["segments"]) >= 2, "两段拼接片至少切出 2 段"
        for s in cfg["segments"]:
            p = proj / s["source"]
            assert p.is_file(), f"缺源片 {p}"
            assert s["padded_frames"] >= s["frames"], "补齐帧数不应小于原始帧数"
            assert RC.is_valid_frames(s["padded_frames"]), "补齐帧数不在档位上"
            # 规则：切出的源片帧数必须与段表声明一致。
            # 秒级 trim 的浮点边界会少出 1–2 帧，实测 128 段里 13 段不符。
            got = int(C.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                             "-count_frames", "-show_entries",
                             "stream=nb_read_frames", "-of", "csv=p=0",
                             str(p)]).stdout.split(",")[0])
            assert got == s["frames"], \
                f"{s['id']} 切出 {got} 帧，段表声明 {s['frames']} 帧"
        assert (proj / "补齐生成用" / "段表.csv").is_file()
        assert RC.load_config(proj)["segments"][0]["role"] == "", "角色默认应为空"
        # 用例 4：--reindex 幂等且能刷新档位
        before = [s["padded_frames"] for s in cfg["segments"]]
        assert run(argparse.Namespace(
            video=None, out=str(proj), fps=24.0, max_frames=141,
            audio_offset=0.0, title=None, reindex=True, dry_run=False)) == 0
        after = [s["padded_frames"] for s in
                 json.loads((proj / "replica.json").read_text(encoding="utf-8"))["segments"]]
        assert before == after, f"reindex 应幂等：{before} != {after}"
        print("selftest PASS（段表守恒+均分标记 / 档位校验 / 真实视频端到端 / reindex 幂等）")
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
    ap.add_argument("--fps", type=float, help="生成帧率（默认取源片）")
    ap.add_argument("--max-frames", type=int, default=141,
                    help="单段最大帧数（默认 141 = 22+17×7，约 5.9s@24fps）")
    ap.add_argument("--min-frames", type=int, default=RC.FRAME_BASE,
                    help=f"单段最小帧数（默认 {RC.FRAME_BASE} = H3 下限）。"
                         "过短的相邻镜头会合并——不合并会让生成量翻倍")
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
