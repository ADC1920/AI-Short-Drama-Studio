# -*- coding: utf-8 -*-
"""02 段 · 取证：为每一镜产出可核验的画面与声音证据。

只产出「能被核对的东西」：帧、接触表、音轨、字幕、黑场与静音区间，
每件都带 sha256。语义描述不在这里——那是 03 段 agent 看图后填的。

吸收的调研要点：
  · LunarXuan/probe_video：证据帧带哈希、接触表带时间戳；不确定项显式标注；
  · deepscene：接触表让「只能读文字的模型」也能看结构，但必须在报告里写清
    它看不到运动——本段把这条写成 CONTRACT-NOTE 常量；
  · rea-video：可以不接付费 VLM，让多模态 agent 自己看图（03 段实现）；
  · rea-video：音效/人声分轨依赖模型（UVR / BandIt），本机没有 —— 因此
    本段只提取原轨，并显式报告「人声分离未做」，绝不假装做过。

用法：
  python tools/rv_evidence.py <视频>                       # 干跑，报计划
  python tools/rv_evidence.py <视频> --apply               # 产出证据包
  python tools/rv_evidence.py <视频> --apply --out D:/x
  python tools/rv_evidence.py --selftest

产物（--apply）：
  <out>/frames/S001_first.jpg|mid|last.jpg   每镜三帧（首/中/尾）
  <out>/contact_sheet.png                    全片接触表（带时间码）
  <out>/audio/original.wav                   原音轨（若存在）
  <out>/subs/embedded.srt                    内嵌字幕流（若存在）
  <out>/evidence.json                        证据清单（01 段 shots.json 的补充）
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rv_common as C  # noqa: E402

# 接触表的格数与单格宽度：9 扇区（3x3）在 640px 宽下每格约 210px，
# agent 看图足够辨认景别与构图，又不至于 token 爆掉。
SHEET_COLS, SHEET_ROWS = 3, 3
SHEET_TILE_W = 320

# 本段明确不做的事，写进产物，避免下游误以为有
NOT_DONE = [
    ("人声分离", "需要外部模型（UVR MDX-Net / BandIt），本机未装；只提取原轨"),
    ("说话人分离", "需要 pyannote + CAM++ 等模型，本机未装"),
    ("语音转写", "需要 Whisper 等引擎，本机未装；字幕只做已存在字幕流的提取"),
    ("运镜判定", "单帧看不出运动方向与速度，须 03 段 agent 连帧或看片段"),
]

# 接触表能看到什么、看不到什么——写进 evidence.json 供下游引用
SHEET_LIMITS = ["每格是独立单帧，看不到镜头内运动与运镜",
                "格序为时间顺序，非镜头顺序；跨镜边界可能落在格内"]


# 尾部越界时的回退步长（秒）。VFR 源的容器时长常略大于实际可解码末尾，
# 2026-11-30 实测：展示9.mp4 声明 8.096s，t=8.056 抽帧失败、t=8.0 成功。
BACKOFF_STEPS = (0.0, 0.05, 0.15, 0.3, 0.5, 1.0)


def extract_frame(src, out, t, quality=3):
    """抽单帧，尾部越界时按 BACKOFF_STEPS 回退重试。

    回退是真实存在的需求，不是防御性编程：容器时长与最后可解码帧不一致在
    手机拍摄与 AI 生成素材上都常见。回退成功时在文件名旁留 plate_note，
    调用方据此记录「该帧实际取的是 t=x」而不是请求的 t。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    last_err = ""
    for back in BACKOFF_STEPS:
        tt = max(0.0, t - back)
        if out.exists():
            out.unlink()
        r = C.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{tt:.3f}", "-i", str(src),
                   "-frames:v", "1", "-q:v", str(quality),
                   "-pix_fmt", "yuvj420p",
                   "-vf", "scale='min(1280,iw)':-2", str(out)])
        if r.returncode == 0 and out.exists() and out.stat().st_size > 200:
            return True, ("ok" if back == 0 else f"回退 {back:.2f}s"), tt
        last_err = r.stderr.strip()[-200:]
    return False, last_err, t


def make_contact_sheet(src, out, duration, cols=SHEET_COLS, rows=SHEET_ROWS,
                       tile_w=SHEET_TILE_W):
    """全片接触表：把 duration 均分成 cols*rows 格，每格取该段中点帧并压时间码。

    不用 fps=1（长片会炸内存），直接按目标格数算采样间隔。
    """
    n = cols * rows
    step = max(duration / n, 0.04)
    out.parent.mkdir(parents=True, exist_ok=True)
    vf = (f"fps={1.0 / step:.6f},"
          f"scale={tile_w}:-2,"
          f"drawtext=text='%{{pts\\:hms}}':x=6:y=6:fontsize=16:"
          f"fontcolor=white:box=1:boxcolor=black@0.6:boxborderw=3,"
          f"tile={cols}x{rows}:padding=4:margin=4:color=0x101010")
    r = C.run(["ffmpeg", "-y", "-v", "error", "-i", str(src),
               "-vf", vf, "-frames:v", "1", str(out)], timeout=600)
    if r.returncode != 0 or not out.exists():
        # 缺字库时 drawtext 会失败——退到无时间码版本，并如实报告降级
        vf2 = (f"fps={1.0 / step:.6f},scale={tile_w}:-2,"
               f"tile={cols}x{rows}:padding=4:margin=4:color=0x101010")
        r2 = C.run(["ffmpeg", "-y", "-v", "error", "-i", str(src),
                    "-vf", vf2, "-frames:v", "1", str(out)], timeout=600)
        if r2.returncode != 0 or not out.exists():
            return False, "接触表生成失败", ""
        return True, "无时间码（drawtext 不可用，可能是字库缺失）", "degraded"
    return True, "", "timecoded"


def extract_audio(src, out):
    """提原音轨为 16 kHz 单声道 wav。16k 是为了后续转写/声纹够用且体积小。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    r = C.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn",
               "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out)])
    if r.returncode != 0 or not out.exists():
        return False, r.stderr.strip()[-200:]
    return True, ""


def extract_subtitle_stream(src, out):
    """内嵌字幕流 → srt。没有字幕流时返回 (False, '无字幕流')。"""
    r = C.run(["ffprobe", "-v", "error", "-select_streams", "s",
               "-show_entries", "stream=index,codec_name", "-of", "csv=p=0",
               str(src)])
    if not r.stdout.strip():
        return False, "无内嵌字幕流"
    out.parent.mkdir(parents=True, exist_ok=True)
    r2 = C.run(["ffmpeg", "-y", "-v", "error", "-i", str(src),
                "-map", "0:s:0", "-c:s", "srt", str(out)])
    if r2.returncode != 0 or not out.exists():
        return False, f"字幕提取失败：{r2.stderr.strip()[-150:]}"
    return True, ""


def find_sidecar_subs(src):
    """找同目录外挂字幕（同名 .srt/.ass）。"""
    p = Path(src)
    found = []
    for ext in (".srt", ".ass", ".ssa", ".vtt"):
        cand = p.with_suffix(ext)
        if cand.exists():
            found.append(cand)
    return found


def detect_black(src, min_dur=0.15):
    """黑场区间。blackdetect 输出到 stderr，解析为区间列表。"""
    r = C.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(src),
               "-vf", f"blackdetect=d={min_dur}:pix_th=0.10",
               "-an", "-f", "null", "-"], timeout=1800)
    spans = []
    for line in (r.stderr or "").splitlines():
        if "black_start:" not in line:
            continue
        kv = {}
        for tok in line.split():
            if ":" in tok:
                k, v = tok.split(":", 1)
                kv[k] = v
        try:
            spans.append({"start": round(float(kv["black_start"]), 3),
                          "end": round(float(kv.get("black_end", 0)), 3)})
        except (KeyError, ValueError):
            continue
    return spans


def detect_silence(src, noise_db=-40, min_dur=0.4):
    """静音区间。silencedetect 同样解析 stderr。"""
    r = C.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(src),
               "-af", f"silencedetect=noise={noise_db}dB:d={min_dur}",
               "-vn", "-f", "null", "-"], timeout=1800)
    spans, cur = [], None
    for line in (r.stderr or "").splitlines():
        if "silence_start:" in line:
            try:
                cur = float(line.split("silence_start:")[1].split()[0])
            except (IndexError, ValueError):
                cur = None
        elif "silence_end:" in line and cur is not None:
            try:
                end = float(line.split("silence_end:")[1].split()[0])
                spans.append({"start": round(cur, 3), "end": round(end, 3)})
            except (IndexError, ValueError):
                pass
            cur = None
    return spans


def load_shots(out):
    """读 01 段契约。缺失时返回 None——调用方决定是报错还是按整片处理。"""
    p = Path(out) / "shots.json"
    if not p.exists():
        return None
    return C.read_json(p)


def run(args):
    src = Path(args.video)
    out = Path(args.out) if args.out else C.default_out(src)
    meta = C.video_meta(src)
    shots_doc = load_shots(out)
    findings = []

    if shots_doc is None:
        findings.append(C.finding(
            "ERROR", "EV-NO-SHOTS",
            f"未找到 {out / 'shots.json'}",
            "先跑 01 段：python tools/rv_split.py <视频> --apply --out <同一目录>"))
        payload = C.result(findings, {"video": meta["name"]})
        C.emit(payload, args.json, [f"缺少 01 段契约：{out / 'shots.json'}"])
        return C.exit_for(payload)

    shots = shots_doc.get("shots", [])
    if not shots:
        findings.append(C.finding("ERROR", "EV-EMPTY", "shots.json 里没有镜头",
                                  "重跑 01 段"))
        payload = C.result(findings, {"video": meta["name"]})
        C.emit(payload, args.json, ["shots.json 为空"])
        return C.exit_for(payload)

    plan = []
    for s in shots:
        mid = s["start"] + s["dur"] / 2
        last = max(s["start"], s["end"] - 0.04)   # 尾帧留 40ms，避开末帧解码问题
        plan.append((s["id"], s["start"], mid, last, s["dur"]))

    lines = [
        f"视频: {meta['name']}  {meta['duration']:.3f}s  {len(shots)} 镜",
        f"{'镜头':<7}{'首帧':>10}{'中帧':>10}{'尾帧':>10}{'时长':>8}",
    ]
    for sid, a, b, c, d in plan:
        lines.append(f"{sid:<7}{a:>10.3f}{b:>10.3f}{c:>10.3f}{d:>8.3f}")

    evidence = {
        "contract": "rv-evidence/1",
        "source": meta,
        "shots_ref": "shots.json",
        "not_done": [{"item": k, "why": v} for k, v in NOT_DONE],
        "contact_sheet_limits": SHEET_LIMITS,
        "frames": [],
        "contact_sheet": None,
        "audio": None,
        "subtitles": {"embedded": None, "sidecar": []},
        "black_spans": [],
        "silence_spans": [],
        "findings": findings,
    }

    if args.apply:
        out.mkdir(parents=True, exist_ok=True)
        frame_dir = out / "frames"

        # 每镜三帧
        okn, missn = 0, []
        for sid, first, mid, last in [(p[0], p[1], p[2], p[3]) for p in plan]:
            rec = {"shot": sid, "files": {}}
            for tag, t in (("first", first), ("mid", mid), ("last", last)):
                dst = frame_dir / f"{sid}_{tag}.jpg"
                ok, note, real_t = extract_frame(src, dst, t)
                if ok:
                    entry = {
                        "path": C.rel(dst, out), "t": round(real_t, 3),
                        "sha256": C.sha256_file(dst),
                        "bytes": dst.stat().st_size,
                    }
                    if abs(real_t - t) > 1e-6:
                        entry["requested_t"] = round(t, 3)
                        entry["backoff"] = note
                    rec["files"][tag] = entry
                    okn += 1
                else:
                    missn.append(f"{sid}/{tag}@{t:.3f}s: {note}")
            evidence["frames"].append(rec)
        if missn:
            findings.append(C.finding(
                "ERROR", "EV-FRAME-FAIL",
                f"{len(missn)} 张证据帧抽取失败", "; ".join(missn[:3]),
                count=len(missn)))

        # 接触表
        sheet = out / "contact_sheet.png"
        ok, note, mode = make_contact_sheet(src, sheet, meta["duration"])
        if ok:
            evidence["contact_sheet"] = {
                "path": C.rel(sheet, out), "grid": f"{SHEET_COLS}x{SHEET_ROWS}",
                "sampling": f"全片均分 {SHEET_COLS * SHEET_ROWS} 格，每格取段中点",
                "timecode": mode, "sha256": C.sha256_file(sheet),
                "bytes": sheet.stat().st_size,
            }
            if note:
                findings.append(C.finding("WARN", "EV-SHEET-TOOLESS",
                                          f"接触表降级：{note}",
                                          "装 fontconfig/中文字库后可恢复时间码"))
        else:
            findings.append(C.finding("ERROR", "EV-SHEET-FAIL", f"接触表失败：{note}",
                                      "检查 ffmpeg 是否含 tile 滤镜"))

        # 音轨
        if meta["has_audio"]:
            wav = out / "audio" / "original.wav"
            ok, err = extract_audio(src, wav)
            if ok:
                evidence["audio"] = {
                    "path": C.rel(wav, out), "rate": 16000, "channels": 1,
                    "sha256": C.sha256_file(wav), "bytes": wav.stat().st_size,
                    "src_codec": meta["audio_codec"],
                    "src_rate": meta["audio_rate"],
                    "src_channels": meta["audio_channels"],
                    "speech_separated": False,
                }
            else:
                findings.append(C.finding("ERROR", "EV-AUDIO-FAIL",
                                          f"音轨提取失败：{err}", ""))
        else:
            findings.append(C.finding("INFO", "EV-NO-AUDIO", "该视频无音轨",
                                      "无台词与音乐可分析；纯视觉片正常"))

        # 字幕
        srt = out / "subs" / "embedded.srt"
        ok, why = extract_subtitle_stream(src, srt)
        if ok:
            evidence["subtitles"]["embedded"] = {
                "path": C.rel(srt, out), "sha256": C.sha256_file(srt)}
        else:
            evidence["subtitles"]["embedded_note"] = why
        side = find_sidecar_subs(src)
        evidence["subtitles"]["sidecar"] = [str(p) for p in side]
        if not side and not ok:
            findings.append(C.finding(
                "INFO", "EV-NO-SUBS",
                "未发现内嵌或外挂字幕；台词需另做转写（本机无 ASR 引擎，未做）",
                "如需要逐字稿，先装 Whisper 或提供字幕文件"))

        # 黑场与静音（确定性事实，供 agent 复核与后期参考）
        evidence["black_spans"] = detect_black(src)
        if evidence["black_spans"]:
            findings.append(C.finding(
                "INFO", "EV-BLACK",
                f"检出 {len(evidence['black_spans'])} 段黑场",
                "如非有意设计，需在后期处理"))
        if meta["has_audio"]:
            evidence["silence_spans"] = detect_silence(src)

        evidence["findings"] = findings
        p = C.write_json(out / "evidence.json", evidence)
        lines.append("")
        lines.append(f"已写: {p}")
        lines.append(f"证据帧 {okn} 张 → {frame_dir}")
        if evidence["contact_sheet"]:
            lines.append(f"接触表: {evidence['contact_sheet']['path']} "
                         f"({evidence['contact_sheet']['timecode']})")
        lines.append(f"黑场 {len(evidence['black_spans'])} 段  "
                     f"静音 {len(evidence['silence_spans'])} 段")
        lines.append("")
        lines.append("本段未做（不假装做过）:")
        for k, v in NOT_DONE:
            lines.append(f"  · {k}：{v}")

    if findings:
        lines.append("")
        for f in findings:
            lines.append(f"  [{f['level']}] {f['rule']}: {f['msg']}")

    payload = C.result(findings, {
        "video": meta["name"], "shots": len(shots),
        "frames": len(evidence["frames"]) * 3,
        "contact_sheet": bool(evidence["contact_sheet"]),
        "audio": bool(evidence["audio"]),
        "has_subs": bool(evidence["subtitles"]["embedded"]
                         or evidence["subtitles"]["sidecar"]),
        "black_spans": len(evidence["black_spans"]),
        "silence_spans": len(evidence["silence_spans"]),
    }, extra={"evidence": evidence if args.apply else None})
    C.emit(payload, args.json, lines)
    return C.exit_for(payload)


def selftest():
    """造带音轨的拼接片，跑完整取证并核对产物。"""
    miss = C.missing_tools()
    if miss:
        print(f"selftest SKIP（缺 {', '.join(miss)}）")
        return 0
    import tempfile
    import shutil as sh
    tmp = Path(tempfile.mkdtemp(prefix="rv_ev_st_"))
    try:
        src = tmp / "t.mp4"
        r = C.run(["ffmpeg", "-y", "-v", "error",
                   "-f", "lavfi", "-i", "testsrc2=s=320x240:d=1:r=25",
                   "-f", "lavfi", "-i", "smptebars=s=320x240:d=1:r=25",
                   "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                   "-filter_complex",
                   "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                   "-map", "[v]", "-map", "2:a",
                   "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18",
                   "-c:a", "aac", "-shortest", str(src)])
        assert r.returncode == 0, r.stderr[-300:]

        # 先跑 01 段建契约
        out = tmp / "rev"
        import rv_split as SP
        m = C.video_meta(src)
        sc, tm = SP.scan_scores(src)
        cuts, _, _ = SP.detect_cuts(sc, tm)
        shots = SP.build_shots(tm, cuts, m["duration"], m["fps"], None, sc)
        C.write_json(out / "shots.json", {
            "contract": "rv-shots/1", "source": m,
            "shots": [{k: v for k, v in s.items() if not k.startswith("_")}
                      for s in shots]})

        # 用例 1：三帧抽取
        f = tmp / "f.jpg"
        ok, note, rt = extract_frame(src, f, 0.5)
        assert ok and f.exists(), f"抽帧失败: {note}"
        assert abs(rt - 0.5) < 1e-6, f"正常时间点不应回退，实得 {rt}"
        assert f.stat().st_size > 1000, "抽出的帧过小，可能是黑图"
        print(f"用例1 PASS  单帧 {f.stat().st_size} 字节")

        # 用例 2：接触表
        cs = tmp / "cs.png"
        ok, note, mode = make_contact_sheet(src, cs, 2.0, cols=2, rows=1)
        assert ok and cs.exists(), f"接触表失败: {note}"
        assert cs.stat().st_size > 3000, "接触表过小"
        print(f"用例2 PASS  接触表 {cs.stat().st_size} 字节  模式={mode}")

        # 用例 3：音轨提取——采样率必须是 16000、单声道
        w = tmp / "a.wav"
        ok, err = extract_audio(src, w)
        assert ok, f"音轨提取失败: {err}"
        am = C.video_meta(w) if False else None
        ai = C.probe(w)
        ast = next(s for s in ai["streams"] if s["codec_type"] == "audio")
        assert int(ast["sample_rate"]) == 16000, \
            f"采样率应 16000，实得 {ast['sample_rate']}"
        assert int(ast["channels"]) == 1, f"应单声道，实得 {ast['channels']}"
        print("用例3 PASS  音轨 16kHz 单声道")

        # 用例 4：无字幕流时应明确返回原因，不是静默
        got, why = extract_subtitle_stream(src, tmp / "s.srt")
        assert not got and "无" in why, f"无字幕时应返回原因，实得 {got}/{why}"
        print(f"用例4 PASS  无字幕流返回原因：{why}")

        # 用例 5：黑场检测能识别首尾纯黑
        blk = tmp / "b.mp4"
        r = C.run(["ffmpeg", "-y", "-v", "error",
                   "-f", "lavfi", "-i", "color=c=black:s=160x120:d=1:r=25",
                   "-f", "lavfi", "-i", "testsrc2=s=160x120:d=1:r=25",
                   "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                   "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(blk)])
        assert r.returncode == 0, r.stderr[-200:]
        spans = detect_black(blk)
        assert spans, "应检出 1 段黑场"
        assert spans[0]["start"] < 0.2, f"黑场起点应≈0，实得 {spans[0]['start']}"
        print(f"用例5 PASS  黑场 {spans}")

        # 用例 5b【回归】尾部越界回退：请求超出可解码末尾时须回退成功并记账
        # 真实素材 2026-11-30：展示9.mp4 声明 8.096s，t=8.056 抽帧失败
        okb, noteb, rtb = extract_frame(src, tmp / "tail.jpg", 1.999)
        assert okb, f"尾部应回退成功，实得 {noteb}"
        assert rtb < 1.999, f"回退后时间点应更小，实得 {rtb}"
        assert "回退" in noteb, f"应留回退痕迹，实得 {noteb}"
        print(f"用例5b PASS  尾部越界回退 {1.999:.3f}s → {rtb:.3f}s（{noteb}）")

        # 用例 6：完整跑一遍 run()，产物齐
        from types import SimpleNamespace
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = run(SimpleNamespace(video=str(src), out=str(out),
                                     apply=True, json=True))
        assert rc in (0, 1), f"run 退出码异常 {rc}"
        for rel in ("evidence.json", "contact_sheet.png", "audio/original.wav"):
            assert (out / rel).exists(), f"缺产物 {rel}"
        ev = C.read_json(out / "evidence.json")
        assert len(ev["frames"]) == len(shots), "帧记录数与镜头数不符"
        assert ev["audio"]["speech_separated"] is False, "必须标未做人声分离"
        assert len(ev["not_done"]) == 4, "未做清单应为 4 项"
        print(f"用例6 PASS  端到端 {len(shots)} 镜，产物齐，未做项已标注")

        print("selftest PASS（7 用例）")
        return 0
    finally:
        sh.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="02 段 · 取证（默认干跑）")
    ap.add_argument("video", nargs="?")
    ap.add_argument("--out", default=None)
    ap.add_argument("--apply", action="store_true")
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
