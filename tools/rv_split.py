# -*- coding: utf-8 -*-
"""01 段 · 切分：把视频切成镜头，产出 shots.json 契约。

只做确定性的事：切点从像素算，不从语义猜。感知（这一镜是什么内容）留给
03/04 段的 agent。吸收的调研要点：

  · PySceneDetect 的「内容检测」思路用 ffmpeg 内建 scene score 复现，零新依赖；
  · OmniShotCut 提醒我们转场不止硬切——渐变转场靠 scene score 的宽峰识别，
    并据此判「是否有转场被漏检」（不静默）；
  · deepscene 的「在视觉切点取帧而非均匀采样」在这一段定案；
  · comfyui_extractstoryboards 的「按下游生成窗口反推切分」→ --max-shot-sec
    过长镜头强制拆分（本项目 5 秒档的下游约束），并标注是拆分而非原生切点。

自适应阈值（实测依据，2026-11-30）：
  切点 score 明显高于邻域中位数（纹理片切点 0.74/0.84，平帧 0.003；
  纯色片切换仅 0.40 但仍远高于 0.000）。因此用
      cut if score >= max(abs_min, median + k * MAD)
  而非固定阈值——固定阈值在低对比素材上会全漏，在高运动素材上会全报。

双引擎：
  --engine scenedetect（默认）：PySceneDetect 0.7.3，Content+Adaptive+Threshold 三检测器
      合并。Threshold 专门测 fade-to-black，能给出渐变**起点**；Content/Adaptive 给
      渐变中点。两者互补，合并后渐变边界更准（2026-11-30 实测：fade-to-black 素材
      Threshold 报 2.56s、Content 报 3.04s，真实边界在 2.5s 附近）。
  --engine ffmpeg：只用 ffmpeg 内建 scene score，零依赖。渐变靠峰宽判断，边界是估计值。
  两引擎产出的契约格式完全相同，下游无感。

用法：
  python tools/rv_split.py <视频>                      # 干跑，只报切点
  python tools/rv_split.py <视频> --apply              # 写 shots.json + 裁切片段
  python tools/rv_split.py <视频> --apply --out D:/x   # 指定产物目录
  python tools/rv_split.py <视频> --engine ffmpeg      # 零依赖引擎
  python tools/rv_split.py --selftest

产物（--apply）：
  <out>/shots.json          契约文件（四段共用，后续段只读不改）
  <out>/shots/shot_001.mp4  逐镜片（流复制优先，失败退重编码）
"""
import argparse
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rv_common as C  # noqa: E402

# 切点判定参数。k=6 与 abs_min=0.08 来自 2026-11-30 合成素材与真实走秀片段实测：
# MAD 口径下 6 倍离散度能把硬切与「镜头内大幅动作」分开，abs_min 防平坦素材上
# 的数值噪声被当成切点。
K_MAD = 6.0
ABS_MIN = 0.08
# 渐变转场识别：切点邻域（±GRAD_WIN 帧）内若有多个次高峰且峰宽 >1 帧，
# 判为渐变，报告里提示「该切点可能是 dissolve/fade，请目检」。
GRAD_WIN = 3
# 低于此秒数的镜头视作闪帧，合并进前一镜（不丢弃、不静默）
MIN_SHOT_SEC = 0.25


# ---------------- PySceneDetect 引擎 ----------------

def has_scenedetect():
    """scenedetect 是否可导入。缺了不报错——调用方决定用哪个引擎。"""
    try:
        import scenedetect  # noqa: F401
        return True
    except ImportError:
        return False


def _sd_scenes(src, detector):
    """跑一个检测器，返回 [(start_sec, end_sec, start_frame, end_frame)]。"""
    import warnings
    from scenedetect import open_video, SceneManager
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")      # 0.7.3 的 get_seconds 弃用告警
        video = open_video(str(src))
        sm = SceneManager()
        sm.add_detector(detector)
        sm.detect_scenes(video)
        scenes = sm.get_scene_list()
    return [(float(a.seconds), float(b.seconds),
             int(getattr(a, "frame_num", 0)), int(getattr(b, "frame_num", 0)))
            for a, b in scenes]


def detect_with_scenedetect(src, content_threshold=27.0, min_scene_sec=MIN_SHOT_SEC):
    """三检测器合并找切点。

    为什么合并：
      · Content / Adaptive —— 硬切与 dissolve 的主力，切点落在渐变中点；
      · Threshold —— 只认 fade-to-black，但能给出渐变**起点**。
    2026-11-30 实测 fade-to-black 素材：Threshold 报 2.56s（fade 起点，真实边界
    附近），Content 报 3.04s（渐变中点）。单用任一个都会偏，合并后两处都留痕。

    返回 (cut_times, diagnostics)。cut_times 是去重排序后的切点秒数。
    """
    from scenedetect import AdaptiveDetector, ContentDetector, ThresholdDetector
    # ContentDetector 的 threshold 默认 27（0-255 尺度），AdaptiveDetector 沿用同尺度
    content = _sd_scenes(src, ContentDetector(threshold=content_threshold))
    adaptive = _sd_scenes(src, AdaptiveDetector())
    threshold = _sd_scenes(src, ThresholdDetector())

    def cuts_of(scenes):
        """场景列表 → 内部切点（去首 0 与末尾）。"""
        return [s for s, _, _, _ in scenes[1:]]

    c_cut, a_cut, t_cut = cuts_of(content), cuts_of(adaptive), cuts_of(threshold)
    # Content 与 Adaptive 高度重合，取并集后按 MIN_SHOT_SEC 去重
    base = []
    for t in sorted(set(c_cut) | set(a_cut)):
        if base and t - base[-1] < min_scene_sec:
            continue
        base.append(t)
    # Threshold 的点若与 base 相距 < 0.5s 视为同一处（它给的是 fade 起点，
    # 与前者的中点天然相邻），不重复计；相距够远则作为独立切点保留。
    fade_marks = []
    for t in t_cut:
        if base and min(abs(t - b) for b in base) < 0.5:
            fade_marks.append({"time": round(t, 3), "kind": "fade_start",
                               "paired_with_content_cut": True})
            continue
        base.append(t)
    base = sorted(base)
    return base, {
        "engine": "scenedetect",
        "scenedetect_version": _sd_version(),
        "detectors": {"content": len(content), "adaptive": len(adaptive),
                      "threshold": len(threshold)},
        "content_cuts": [round(t, 3) for t in c_cut],
        "adaptive_cuts": [round(t, 3) for t in a_cut],
        "threshold_cuts": [round(t, 3) for t in t_cut],
        "fade_marks": fade_marks,
        "content_threshold": content_threshold,
    }


def _sd_version():
    try:
        import scenedetect
        return getattr(scenedetect, "__version__", "?")
    except ImportError:
        return None


# ---------------- ffmpeg 引擎 ----------------


def scan_scores(src, scale_height=180, timeout=3600):
    """逐帧 scene score。降分辨率不影响判据（实测 160 高与原始分辨率同分）。

    返回 (scores, times)。scores[i] 是第 i 帧相对前一帧的差异（0-1）。
    """
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-loglevel", "error",
           "-i", str(src),
           "-vf", f"scale=-2:{scale_height},select='gte(scene,0)',"
                  "metadata=print:file=-",
           "-an", "-f", "null", "-"]
    r = C.run(cmd, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"场景扫描失败：{src}\n{r.stderr.strip()[-400:]}")
    scores, times = [], []
    cur_t = None
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.startswith("frame:"):
            # frame:12   pts:...   pts_time:0.48
            for tok in line.split():
                if tok.startswith("pts_time:"):
                    cur_t = float(tok.split(":", 1)[1])
                    break
        elif line.startswith("lavfi.scene_score="):
            scores.append(float(line.split("=", 1)[1]))
            times.append(cur_t if cur_t is not None else 0.0)
    if not scores:
        raise RuntimeError(f"未取到任何帧得分（视频可能无视频流）：{src}")
    return scores, times


def detect_cuts(scores, times, k=K_MAD, abs_min=ABS_MIN):
    """自适应阈值找切点。返回 (cut_indices, threshold, diagnostics)。"""
    if len(scores) < 3:
        return [], 0.0, {"reason": "帧数过少"}
    med = statistics.median(scores)
    mad = statistics.median([abs(s - med) for s in scores])
    # mad≈0 时「med + k*mad」会把阈值压到略高于全部得分，导致等值序列全漏。
    # 显式退化成绝对阈值，并在 diagnostics 里留痕——不静默换标尺。
    flat = mad < 1e-4
    thr = max(abs_min, med) if flat else max(abs_min, med + k * mad)
    cuts = [i for i, s in enumerate(scores) if s >= thr and i > 0]
    # 闪帧合并：两个切点间隔小于 MIN_SHOT_SEC 的，后者视为误报（并入前一镜）
    merged, dropped = [], []
    for i in cuts:
        if merged and times[i] - times[merged[-1]] < MIN_SHOT_SEC:
            dropped.append({"frame": i, "time": times[i],
                            "score": scores[i], "why": "闪帧合并"})
            continue
        merged.append(i)
    return merged, thr, {
        "median": round(med, 6), "mad": round(mad, 6),
        "threshold": round(thr, 6) if thr is not None else None, "raw_cuts": len(cuts),
        "flat_series": flat,
        "merged_flashes": dropped,
    }


def classify_transition(scores, idx, win=GRAD_WIN):
    """区分硬切与渐变。渐变占多帧，硬切只占一帧。

    判据：邻域内达到主峰一半的帧数 ≥3 → 渐变（dissolve/fade/wipe）。
    """
    lo, hi = max(1, idx - win), min(len(scores), idx + win + 1)
    peak = scores[idx]
    if peak <= 0:
        return "hard"
    wide = sum(1 for i in range(lo, hi) if scores[i] >= peak * 0.5)
    return "gradual" if wide >= 3 else "hard"


def build_shots(times, cuts, duration, fps, max_shot_sec=None, scores=None,
                fps_for_frames=None):
    """把切点切成镜头区间。首帧从 0 开始，末镜到 duration。

    max_shot_sec 给定时，超过的镜头按该长度均分并标 split=True——
    这是下游生成窗口的约束，不是原生切点，报告里必须区分。
    score 直接在构造时带出，避免回查浮点相等的脆弱写法。
    """
    # 帧号换算用哪一档帧率：VFR 源必须用实测均值（avg_frame_rate），
    # 用容器声明帧率（r_frame_rate）会把 8.1 秒算成 486 帧，而实际只有 193 帧。
    # 2026-11-30 真实素材 展示9.mp4 实测：声明 60fps / 实测 24.07fps / 真实 193 帧。
    fr = fps_for_frames if fps_for_frames else fps
    starts = [0.0] + [times[i] for i in cuts]
    shots = []
    for n, st in enumerate(starts):
        en = times[cuts[n]] if n < len(cuts) else duration
        if en <= st:
            continue
        cut_score = (scores[cuts[n]] if (scores and n < len(cuts)) else 0.0)
        pieces = [(st, en, False)]
        if max_shot_sec and (en - st) > max_shot_sec * 1.01:
            pieces, cur = [], st
            while cur < en - 1e-6:
                nxt = min(cur + max_shot_sec, en)
                pieces.append((cur, nxt, True))
                cur = nxt
        for ps, pe, split in pieces:
            shots.append({
                "id": f"S{len(shots) + 1:03d}",
                "start": round(ps, 3),
                "end": round(pe, 3),
                "dur": round(pe - ps, 3),
                "start_frame": int(round(ps * fr)) if fr else 0,
                "end_frame": int(round(pe * fr)) if fr else 0,
                "split": split,
                "transition": "split" if split else "cut",
                "_score": 0.0 if split else round(cut_score, 6),
            })
    return shots


def cut_segment(src, out, start, end, fast=True):
    """切一段。fast 走流复制（无损但有 keyframe 对齐误差），失败退重编码。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    base = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}",
            "-to", f"{end:.3f}", "-i", str(src)]
    if fast:
        r = C.run(base + ["-c", "copy", "-avoid_negative_ts", "make_zero", str(out)])
        if r.returncode == 0:
            return True, "copy"
    r = C.run(base + ["-c:v", "libx264", "-crf", "17", "-preset", "fast",
                      "-pix_fmt", "yuv420p", "-an", str(out)])
    if r.returncode != 0:
        return False, r.stderr.strip()[-300:]
    return True, "reencode"


def run(args):
    src = Path(args.video)
    out = Path(args.out) if args.out else C.default_out(src)
    meta = C.video_meta(src)

    engine = args.engine
    if engine == "scenedetect" and not has_scenedetect():
        # 不静默换引擎——用户点名要 scenedetect 就得说清为什么没用上
        findings_pre = [C.finding(
            "ERROR", "SPLIT-NO-SD",
            "指定了 --engine scenedetect 但未安装 PySceneDetect",
            "python -m pip install scenedetect，或改 --engine ffmpeg")]
        payload = C.result(findings_pre, {"video": meta["name"]})
        C.emit(payload, args.json, ["缺少 scenedetect，未降级执行"])
        return C.exit_for(payload)

    if engine == "scenedetect":
        cuts_sec, diag = detect_with_scenedetect(
            src, args.content_threshold, MIN_SHOT_SEC)
        # 统一成「帧索引 + 时码」口径：scenedetect 直接给秒数，这里按
        # 实际帧率反推最近帧号，只为与 ffmpeg 引擎的 diag 结构对齐
        scores, times = scan_scores(src, args.scale_height)
        idx = []
        for t in cuts_sec:
            j = min(range(len(times)), key=lambda k: abs(times[k] - t))
            idx.append(j)
        cuts, thr = idx, None
        for i in cuts:
            diag.setdefault("transitions", []).append({
                "time": round(times[i], 3), "score": round(scores[i], 6),
                "kind": classify_transition(scores, i),
            })
    else:
        scores, times = scan_scores(src, args.scale_height)
        cuts, thr, diag = detect_cuts(scores, times, args.k_mad, args.abs_min)
        diag["engine"] = "ffmpeg"
        for i in cuts:
            diag.setdefault("transitions", []).append({
                "time": round(times[i], 3), "score": round(scores[i], 6),
                "kind": classify_transition(scores, i),
            })

    # VFR 时用实测均值帧率换算帧号；CFR 时两者相同
    fr = meta["fps_average"] if (meta["vfr"] and meta["fps_average"])         else meta["fps"]
    shots = build_shots(times, cuts, meta["duration"], meta["fps"],
                        args.max_shot_sec, scores, fps_for_frames=fr)

    findings = []
    gradual = [t for t in diag.get("transitions", []) if t["kind"] == "gradual"]
    for g in gradual:
        findings.append(C.finding(
            "WARN", "SPLIT-GRADUAL",
            f"{g['time']:.3f}s 处 score 呈多帧宽峰，可能是 dissolve/fade/wipe 渐变转场",
            "渐变转场的边界是估计值，请目检该处；需要精确边界时改用 --abs-min 下调细分",
            time=g["time"]))
    # scenedetect 专有：Threshold 检测器给的 fade 起点（与内容检测器的中点配对）
    for fm in diag.get("fade_marks", []):
        findings.append(C.finding(
            "WARN", "SPLIT-FADE-START",
            f"{fm['time']:.3f}s 处 Threshold 检出 fade-to-black 起点，"
            f"内容检测器在同一处的切点为渐变中点",
            "渐变真实边界在起点与中点之间；做帧级对齐时以起点为准，"
            "做镜头统计时以中点为界更稳",
            time=fm["time"]))
    if meta["vfr"]:
        findings.append(C.finding(
            "WARN", "SPLIT-VFR",
            f"声明帧率 {meta['fps_declared']} 与实测均值 {meta['fps_average']} 不一致（VFR 源）",
            "VFR 源的时码与帧号是近似值，帧级对齐前需先转 CFR"))
    if not cuts:
        thr_txt = f"阈值 {thr:.4f}" if thr is not None else "三检测器均未报切点"
        findings.append(C.finding(
            "WARN", "SPLIT-NOCUT",
            f"全片未检出切点（{thr_txt}），按单镜处理",
            "确认素材是否确为单镜到底；若确实有切点，ffmpeg 引擎下调 --k-mad，"
            "scenedetect 引擎下调 --content-threshold"))
    if diag.get("merged_flashes"):
        findings.append(C.finding(
            "INFO", "SPLIT-FLASH",
            f"合并 {len(diag['merged_flashes'])} 处闪帧（间隔 < {MIN_SHOT_SEC}s）",
            ""))
    splits = [s for s in shots if s["split"]]
    if splits:
        findings.append(C.finding(
            "INFO", "SPLIT-MAXLEN",
            f"{len(splits)} 个镜头因超过 {args.max_shot_sec}s 被均分（非原生切点）",
            "这些分段的边界是时长约束产生的，不是画面切点"))

    contract = {
        "contract": "rv-shots/1",
        "source": meta,
        "params": {"engine": engine,
                   "k_mad": args.k_mad, "abs_min": args.abs_min,
                   "content_threshold": (args.content_threshold
                                        if engine == "scenedetect" else None),
                   "scale_height": args.scale_height,
                   "max_shot_sec": args.max_shot_sec,
                   "min_shot_sec": MIN_SHOT_SEC,
                   "fps_for_frames": round(fr, 6),
                   "fps_for_frames_note": (
                       "VFR 源用实测均值帧率换算帧号，与容器声明帧率不同"
                       if meta["vfr"] else "CFR 源，等于声明帧率")},
        "detection": diag,
        "shots": [{k: v for k, v in s.items() if not k.startswith("_")}
                  for s in shots],
        "findings": findings,
        "note": ("切点是像素判据的结果，不含语义；镜头内容须由 agent 逐镜看图补充。"
                 + ("渐变转场由 Threshold 检测器给起点、Content/Adaptive 给中点，"
                    "真实边界在两者之间。" if engine == "scenedetect"
                    else "渐变转场边界为按峰宽估计的近似值。")),
    }

    lines = [
        f"视频: {meta['name']}  {meta['duration']:.3f}s  "
        f"{meta['width']}x{meta['height']}  {meta['fps']:.3f}fps"
        + (f"  VFR" if meta["vfr"] else ""),
        f"切分: {len(shots)} 镜  引擎 {engine}"
        + (f"  SD {diag.get('scenedetect_version')}（Content "
           f"{diag.get('detectors', {}).get('content', '?')} / Adaptive "
           f"{diag.get('detectors', {}).get('adaptive', '?')} / Threshold "
           f"{diag.get('detectors', {}).get('threshold', '?')} 段）"
           if engine == "scenedetect"
           else f"  阈值 {thr:.4f}（中位 {diag.get('median')} MAD {diag.get('mad')}）"),
        f"{'#':<5}{'区间':<22}{'时长':>8}  类型",
    ]
    for s in shots:
        tag = "原生切点" if s["transition"] == "cut" else "均分（非切点）"
        lines.append(f"{s['id']:<5}{C.fmt_tc(s['start'])} → {C.fmt_tc(s['end']):<10}"
                     f"{s['dur']:>8.3f}  {tag}")
    if findings:
        lines.append("")
        lines.append("发现:")
        for f in findings:
            lines.append(f"  [{f['level']}] {f['rule']}: {f['msg']}")
            if f["fix"]:
                lines.append(f"          → {f['fix']}")

    if args.apply:
        out.mkdir(parents=True, exist_ok=True)
        segdir = out / "shots"
        okn, failed = 0, []
        for s in shots:
            dst = segdir / f"shot_{s['id'][1:]}.mp4"
            ok, how = cut_segment(src, dst, s["start"], s["end"], fast=args.fast)
            if ok:
                s["file"] = C.rel(dst, out)
                s["cut_mode"] = how
                okn += 1
            else:
                failed.append((s["id"], how))
        for sid, err in failed:
            findings.append(C.finding(
                "ERROR", "SPLIT-CUT-FAIL", f"{sid} 切片失败：{err}",
                "检查 ffmpeg 能否解码该文件"))
        contract["findings"] = findings
        contract["shots"] = [{k: v for k, v in s.items() if not k.startswith("_")}
                             for s in shots]
        p = C.write_json(out / "shots.json", contract)
        lines.append("")
        lines.append(f"已写: {p}  切片 {okn}/{len(shots)} → {segdir}")
        if failed:
            lines.append(f"切片失败 {len(failed)} 段，见 findings")

    payload = C.result(findings, {
        "video": meta["name"], "shots": len(shots),
        "native_cuts": sum(1 for s in shots if s["transition"] == "cut"),
        "threshold": round(thr, 6) if thr is not None else None,
    }, extra={"contract": contract if args.apply else None})
    C.emit(payload, args.json, lines)
    return C.exit_for(payload)


def selftest():
    """造 3 段纯色 + 3 段纹理拼接片，验证切点数与边界。"""
    miss = C.missing_tools()
    if miss:
        print(f"selftest SKIP（缺 {', '.join(miss)}）")
        return 0
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="rv_split_st_"))
    try:
        # 用例 1：三段纹理拼接，切点应在 1.0s 与 2.0s
        src = tmp / "t.mp4"
        r = C.run(["ffmpeg", "-y", "-v", "error",
                   "-f", "lavfi", "-i", "testsrc2=s=320x240:d=1:r=25",
                   "-f", "lavfi", "-i", "smptebars=s=320x240:d=1:r=25",
                   "-f", "lavfi", "-i", "testsrc=s=320x240:d=1:r=25",
                   "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
                   "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                   "-crf", "18", str(src)])
        assert r.returncode == 0, r.stderr[-300:]
        scores, times = scan_scores(src)
        cuts, thr, _ = detect_cuts(scores, times)
        assert len(cuts) == 2, f"应检出 2 个切点，实得 {len(cuts)}（阈值 {thr:.4f}）"
        t1, t2 = times[cuts[0]], times[cuts[1]]
        assert abs(t1 - 1.0) <= 0.06, f"切点1 应≈1.00s，实得 {t1}"
        assert abs(t2 - 2.0) <= 0.06, f"切点2 应≈2.00s，实得 {t2}"
        print(f"用例1 PASS  切点 {t1:.3f}s / {t2:.3f}s  阈值 {thr:.4f}")

        # 用例 2：单镜到底，不应有切点
        single = tmp / "s.mp4"
        r = C.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                   "-i", "testsrc2=s=320x240:d=2:r=25", "-c:v", "libx264",
                   "-pix_fmt", "yuv420p", "-crf", "18", str(single)])
        assert r.returncode == 0, r.stderr[-300:]
        sc2, tm2 = scan_scores(single)
        c2, _, _ = detect_cuts(sc2, tm2)
        assert c2 == [], f"单镜片不应有切点，实得 {len(c2)}"
        print("用例2 PASS  单镜片 0 切点")

        # 用例 3：切点分类——硬切不应判成渐变
        assert classify_transition(scores, cuts[0]) == "hard", "硬切被判成渐变"
        print("用例3 PASS  硬切分类正确")

        # 用例 4：max_shot_sec 拆分标注
        shots = build_shots(times, [], 10.0, 25.0, max_shot_sec=5.0)
        assert len(shots) == 2, f"10s 按 5s 应拆 2 段，实得 {len(shots)}"
        assert all(s["split"] for s in shots), "拆分段未标 split"
        shots2 = build_shots(times, [], 10.0, 25.0, max_shot_sec=None)
        assert len(shots2) == 1 and not shots2[0]["split"], "无约束时不应拆分"
        print("用例4 PASS  长镜拆分标注正确")

        # 用例 5：闪帧合并
        fake_t = [0, 1.0, 1.1, 2.0]
        fake_s = [0, 0.9, 0.9, 0.9]
        merged, _, diag = detect_cuts(fake_s, fake_t)
        assert len(merged) == 2, f"闪帧应合并，实得 {len(merged)} 切点"
        assert len(diag["merged_flashes"]) == 1, "闪帧未记录"
        print("用例5 PASS  闪帧合并并留痕")

        # 用例 6【回归】VFR 帧号必须用实测均值帧率，不能用声明帧率
        # 真实素材 2026-11-30：声明 60fps / 实测 24.07fps / 真实 193 帧，
        # 用 60fps 会算成 486 帧——下游按帧号取帧会全错
        vfr_shots = build_shots(times, [], 8.096, 60.0, None, None,
                               fps_for_frames=24.074844)
        assert len(vfr_shots) == 1
        assert vfr_shots[0]["end_frame"] == 195,             f"VFR 帧号应用实测帧率，实得 {vfr_shots[0]['end_frame']}（应≈195）"
        cfr_shots = build_shots(times, [], 8.096, 60.0, None, None)
        assert cfr_shots[0]["end_frame"] == 486,             f"不给 fps_for_frames 时应退回声明帧率，实得 {cfr_shots[0]['end_frame']}"
        print("用例6 PASS  VFR 帧号用实测帧率（195），CFR 用声明帧率（486）")

        # 用例 7【引擎】scenedetect 引擎：硬切必须与 ffmpeg 引擎同切点
        if not has_scenedetect():
            print("用例7 SKIP  未安装 scenedetect（pip install scenedetect 后重跑）")
        else:
            cuts_sd, diag_sd = detect_with_scenedetect(src)
            assert len(cuts_sd) == 2,                 f"scenedetect 应检出 2 个切点，实得 {len(cuts_sd)}"
            assert abs(cuts_sd[0] - 1.0) <= 0.06,                 f"切点1 应≈1.00s，实得 {cuts_sd[0]}"
            assert abs(cuts_sd[1] - 2.0) <= 0.06,                 f"切点2 应≈2.00s，实得 {cuts_sd[1]}"
            assert diag_sd["engine"] == "scenedetect"
            print(f"用例7 PASS  scenedetect 引擎切点 {cuts_sd[0]:.3f}s / "
                  f"{cuts_sd[1]:.3f}s（与 ffmpeg 引擎一致）")

            # 用例 8【引擎】fade-to-black：Threshold 必须报出 fade 起点，
            # 且该点与内容检测器的中点不同——这是双引擎相对单引擎的独有价值
            fb = tmp / "fb.mp4"
            r = C.run(["ffmpeg", "-y", "-v", "error",
                       "-f", "lavfi", "-i", "testsrc2=s=320x240:d=2:r=25",
                       "-f", "lavfi", "-i", "color=c=black:s=320x240:d=1:r=25",
                       "-f", "lavfi", "-i", "smptebars=s=320x240:d=2:r=25",
                       "-filter_complex",
                       "[0:v]fade=t=out:st=1.5:d=0.5[v0];[1:v]null[v1];"
                       "[2:v]fade=t=in:st=0:d=0.5[v2];[v0][v1][v2]concat=n=3:v=1:a=0[v]",
                       "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                       "-crf", "18", str(fb)])
            assert r.returncode == 0, r.stderr[-300:]
            _, diag_fb = detect_with_scenedetect(fb)
            assert diag_fb["threshold_cuts"], "Threshold 应检出 fade-to-black"
            assert diag_fb["fade_marks"], "应产出 fade_marks 配对记录"
            fm = diag_fb["fade_marks"][0]
            assert fm["paired_with_content_cut"], "fade 起点应与内容切点配对"
            assert abs(fm["time"] - 2.56) <= 0.15,                 f"fade 起点应≈2.56s，实得 {fm['time']}"
            print(f"用例8 PASS  fade-to-black：Threshold 起点 {fm['time']:.3f}s "
                  f"与内容中点配对（双引擎独有价值）")

        print("selftest PASS（8 用例，scenedetect 缺席时 6 用例）")
        return 0
    finally:
        import shutil as sh
        sh.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="01 段 · 视频切分为镜头（默认干跑）")
    ap.add_argument("video", nargs="?")
    ap.add_argument("--out", default=None, help="产物目录（默认 <视频目录>/_反推/<片名>）")
    ap.add_argument("--apply", action="store_true", help="写 shots.json 并切片")
    ap.add_argument("--fast", action="store_true", default=True,
                    help="切片走流复制（默认开；无损但有 keyframe 对齐误差）")
    ap.add_argument("--engine", default="scenedetect",
                    choices=["scenedetect", "ffmpeg"],
                    help="切点检测引擎（scenedetect 需 pip install scenedetect）")
    ap.add_argument("--content-threshold", type=float, default=27.0,
                    help="scenedetect 引擎的 ContentDetector 阈值（0-255 尺度）")
    ap.add_argument("--k-mad", type=float, default=K_MAD,
                    help="ffmpeg 引擎的阈值得分系数")
    ap.add_argument("--abs-min", type=float, default=ABS_MIN,
                    help="ffmpeg 引擎的绝对阈值下限")
    ap.add_argument("--scale-height", type=int, default=180)
    ap.add_argument("--max-shot-sec", type=float, default=None,
                    help="超过该秒数的镜头均分（下游生成窗口约束，非原生切点）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    C.utf8_stdout()
    if args.selftest:
        sys.exit(selftest())
    if not args.video:
        ap.print_help()
        sys.exit(C.EXIT_USAGE)
    miss = C.missing_tools()
    if miss:
        print(f"缺少依赖：{', '.join(miss)}——装好后重跑，不降级", file=sys.stderr)
        sys.exit(C.EXIT_USAGE)
    sys.exit(run(args))


if __name__ == "__main__":
    main()
