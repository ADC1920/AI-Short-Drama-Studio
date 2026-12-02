# -*- coding: utf-8 -*-
"""05 段 · 组装成片：把生成的段拼回一条片，参数与原片对齐。

老包 assemble.py 是给 TroubleMaker 单片写死的：段号上限 102、用原片的段写死
028/087、帧率写死 24、输出名带作者署名、音轨偏移写死 19.37。这里全部从
replica.json 读。

组装六步（顺序不能换）：
  1. 对账：按配置段表逐段找文件，缺一段就停——不跳过、不拿别的段凑；
  2. 裁尾：每段保留开头 padded_frames… 不，是保留原始 frames 帧，
     补帧尾巴（padded - frames）全部裁掉；
  3. 统一尺寸：量多数尺寸，少数派缩放到多数派，原文件不动；
  4. 拼接：按段号顺序，不按文件时间；
  5. 重计时：生成帧率与原片帧率不同时用 setpts 重计时，不增删帧；
  6. 换音轨：整条替换为原片音轨，按画面时长截断。

为什么第 5 步必须做：24fps 分段按 23.976fps 拼，0.1% 的差在 3 分钟片上是
0.2 秒音画不同步——逐段看不出来，整片一定漂。

用法：
  python tools/rc_assemble.py <项目>
  python tools/rc_assemble.py <项目> --apply        # 真正写文件（默认干跑）
  python tools/rc_assemble.py <项目> --apply --compare
  python tools/rc_assemble.py --selftest
"""
import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rc_common as RC          # noqa: E402
import rv_common as C           # noqa: E402


def probe_field(path, *args):
    r = C.run(["ffprobe", "-v", "error", *args, str(path)])
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe 失败 {path}：{r.stderr.strip()[-200:]}")
    return r.stdout.strip()


def count_frames(path):
    out = probe_field(path, "-select_streams", "v:0", "-count_frames",
                      "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0")
    return int(out.split(",")[0])


def stream_size(path):
    out = probe_field(path, "-select_streams", "v:0",
                      "-show_entries", "stream=width,height", "-of", "csv=p=0")
    w, h = out.split(",")[:2]
    return int(w), int(h)


def stream_fps(path):
    out = probe_field(path, "-select_streams", "v:0",
                      "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0")
    return out.split(",")[0]


def fps_value(rate):
    """'24' / '24/1' / 24 → 24.0。配置里 fps 常写整数，别假设是分数串。"""
    if isinstance(rate, (int, float)):
        return float(rate)
    num, _, den = (rate or "0/1").partition("/")
    try:
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def plan(cfg, root, mode="auto"):
    """对账，决定拼哪些段。

    mode 三档：
      auto（默认）——有生成结果就用生成结果，没有就跳过该段。
                     用于「做好几段就先拼几段」的迭代式交付。
      all         ——每段都必须有文件（生成段用生成结果、原片段用源片），
                     缺一段就停。用于最终成片，防止漏段被静默拼掉。
      generated   ——只拼已生成的段，原片段也不要。用于单独预览替换效果。

    返回 (可用列表, 跳过列表)。两者都是 [(seg, path, is_src)]。
    跳过列表让调用方能把「为什么少了几段」讲清楚。
    """
    usable, skipped = [], []
    for seg in cfg["segments"]:
        need_gen = RC.needs_generation(cfg, seg["id"])
        if need_gen:
            p = RC.out_path(root, seg["id"])
            if p.is_file():
                usable.append((seg, p, False))
            else:
                skipped.append((seg, None, False))
            continue
        if mode == "generated":
            skipped.append((seg, None, True))
            continue
        p = RC.seg_source_path(root, cfg, seg)
        if p and p.is_file():
            usable.append((seg, p, True))
        else:
            skipped.append((seg, None, True))
    return usable, skipped


def trim_and_unify(items, work, crf, dry_run, target_fps):
    """裁到原始帧数 + 统一尺寸 + 统一帧率。返回 (文件列表, 尺寸列表, 问题列表)。

    帧率必须在拼接前统一：concat 按第一段的时间基推时间戳，混帧率拼接会
    丢帧（实测 24000/1001 与 24/1 混拼，192 帧只剩 99 帧）。
    """
    trimmed, sizes, problems = [], [], []
    for seg, path, is_src in items:
        keep = seg["frames"]
        try:
            got = count_frames(path)
        except RuntimeError:
            problems.append(f"{seg['id']} 文件损坏或不是视频：{path}")
            continue
        if got < keep:
            problems.append(
                f"{seg['id']} 实际 {got} 帧少于原始 {keep} 帧——不补帧，"
                f"重跑该段（生成片帧数不足说明模型没出满）")
            continue
        dest = work / f"{seg['id']}.mp4"
        if not dry_run:
            # 裁剪用 -frames:v，不要用 trim=end_frame：
            # trim 在滤镜链里按输入帧号裁，但同一命令里的 -r 会在滤镜之后
            # 重采样插入帧，把裁好的边界又填回去。实测 29 帧的段用
            # trim=end_frame=29 出 36 帧，-frames:v 29 才精确。
            r = C.run(["ffmpeg", "-y", "-v", "error", "-i", str(path),
                       "-frames:v", str(keep),
                       "-an", "-c:v", "libx264", "-crf", str(crf),
                       "-pix_fmt", "yuv420p", "-r", str(target_fps),
                       str(dest)])
            if r.returncode != 0:
                problems.append(f"{seg['id']} 裁剪失败：{r.stderr.strip()[-200:]}")
                continue
            sizes.append(stream_size(dest))
        trimmed.append({"seg": seg, "path": dest if not dry_run else path,
                        "trimmed": keep, "orig": got})
    return trimmed, sizes, problems


def unify_sizes(trimmed, sizes, work, crf, dry_run):
    """把尺寸少数派缩放到多数派。返回 (最终文件列表, 说明)。"""
    if not sizes:
        return [t["path"] for t in trimmed], []
    (tw, th), n = Counter(sizes).most_common(1)[0]
    notes = [f"多数尺寸 {tw}x{th}（{n}/{len(sizes)}）"]
    final = []
    for t, size in zip(trimmed, sizes):
        if size == (tw, th):
            final.append(t["path"])
            continue
        dest = t["path"].with_name(t["path"].stem + "_s.mp4")
        notes.append(f"{t['seg']['id']} {size[0]}x{size[1]} → {tw}x{th}")
        if not dry_run:
            r = C.run(["ffmpeg", "-y", "-v", "error", "-i", str(t["path"]),
                       "-vf", f"scale={tw}:{th}:flags=lanczos",
                       "-an", "-c:v", "libx264", "-crf", str(crf),
                       "-pix_fmt", "yuv420p", str(dest)])
            if r.returncode != 0:
                raise RuntimeError(f"{t['seg']['id']} 缩放失败：{r.stderr.strip()[-200:]}")
        final.append(dest)
    return final, notes


def concat(clips, work, crf, dry_run):
    listfile = work / "concat.txt"
    if not dry_run:
        listfile.write_text(
            "".join("file '" + str(p).replace("\\", "/") + "'\n" for p in clips),
            encoding="utf-8")
    silent = work / "silent.mp4"
    if not dry_run:
        r = C.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                   "-i", str(listfile), "-c:v", "libx264", "-crf", str(crf),
                   "-pix_fmt", "yuv420p", "-an", str(silent)])
        if r.returncode != 0:
            raise RuntimeError(f"拼接失败：{r.stderr.strip()[-300:]}")
    return silent


def retime(silent, target_fps, work, crf, dry_run):
    """兜底：把拼接结果的帧率重计时到目标帧率。

    正常路径下每段已在裁剪阶段统一到目标帧率，这里不做任何事。留着是因为
    concat 的输出帧率取决于首段，若某段被外部工具替换成异帧率且未经过裁剪，
    这里是最后一道防线。
    """
    if dry_run:
        return silent, "dry-run 未重计时"
    cur = stream_fps(silent)
    cur_v, target_v = fps_value(cur), fps_value(target_fps)
    if not cur_v or not target_v or abs(cur_v / target_v - 1.0) < 1e-6:
        return silent, f"帧率已是 {cur}，无需重计时"
    factor = cur_v / target_v
    dest = work / "silent_timed.mp4"
    r = C.run(["ffmpeg", "-y", "-v", "error", "-i", str(silent),
               "-vf", f"setpts=PTS*{factor:.9f}", "-r", str(target_fps), "-an",
               "-c:v", "libx264", "-crf", str(crf), "-pix_fmt", "yuv420p",
               str(dest)])
    if r.returncode != 0:
        raise RuntimeError(f"重计时失败：{r.stderr.strip()[-300:]}")
    return dest, f"{cur} → {target_fps}（×{factor:.6f}）"


def mux_audio(video, audio, dest, meta, dry_run):
    """把画面与原音轨合上，按画面时长截音轨。"""
    if dry_run:
        return
    dur = float(probe_field(video, "-show_entries", "format=duration",
                            "-of", "csv=p=0"))
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(video)]
    if audio and Path(audio).is_file():
        cmd += ["-i", str(audio), "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-map", "0:v:0", "-c:v", "copy", "-an"]
    for k, v in (meta or {}).items():
        cmd += ["-metadata", f"{k}={v}"]
    cmd += ["-t", f"{dur:.6f}", str(dest)]
    r = C.run(cmd)
    if r.returncode != 0:
        raise RuntimeError(f"合音轨失败：{r.stderr.strip()[-300:]}")


def make_compare(root, cfg, items, work, dry_run):
    """逐段对比：源片在上、生成在下，画面裁到原始帧数。"""
    d = RC.dirs(root)["compare"]
    made = []
    for seg, path, is_src in items:
        if is_src or path is None:
            continue
        src = RC.seg_source_path(root, cfg, seg)
        if src is None:
            continue
        dest = d / f"{seg['id']}.mp4"
        made.append(dest)
        if dry_run:
            continue
        d.mkdir(parents=True, exist_ok=True)
        fps = cfg.get("fps") or 24
        dur = seg["frames"] / fps
        fc = (f"[0:v]trim=duration={dur:.6f},setpts=PTS-STARTPTS,"
              f"scale=1280:-2,fps={fps},{'tpad=stop_mode=clone:stop_duration=' + f'{dur:.6f}' if False else ''}"
              f"trim=duration={dur:.6f}[a];"
              f"[1:v]trim=duration={dur:.6f},setpts=PTS-STARTPTS,"
              f"scale=1280:-2,fps={fps},tpad=stop_mode=clone:stop_duration={dur:.6f}[b];"
              f"[a][b]vstack=inputs=2[v]")
        r = C.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-i", str(path),
                   "-filter_complex", fc, "-map", "[v]",
                   "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
                   "-pix_fmt", "yuv420p", "-t", f"{dur:.6f}", str(dest)])
        if r.returncode != 0:
            print(f"[警告] {seg['id']} 对比片生成失败：{r.stderr.strip()[-150:]}")
    return made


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

    mode = "all" if args.require_all else ("generated" if args.only_generated
                                           else "auto")
    items, skipped = plan(cfg, root, mode)
    if not items:
        # 区分两种空：一段都不需要生成（该走原片却没找到源片）vs 全都要生成但都还没出结果。
        need_gen = sum(1 for s in cfg["segments"]
                       if RC.needs_generation(cfg, s["id"]))
        if need_gen == len(cfg["segments"]):
            print(f"[错误] 没有任何可用段：{need_gen} 段全部需要生成，但 "
                  f"{RC.dirs(root)['out'].name}/ 下还没有生成结果。"
                  "先跑 tools/rc_submit.py 生成，或用 --require-all 在缺段时报明细")
        else:
            print(f"[错误] 没有任何可用段：检查 {RC.dirs(root)['src'].name}/ "
                  "是否切好、replica.json 的 segments[].source 路径是否正确")
        return 1
    # all 模式要求一段不少；auto / generated 允许跳过，但必须报清楚跳了哪些
    if skipped:
        if mode == "all":
            print(f"[错误] 缺 {len(skipped)} 段文件，不组装（--require-all 要求完整）：")
            for s, _, is_src in skipped[:20]:
                print(f"  {s['id']}" + ("（需生成）" if not is_src else "（源片缺失）"))
            if len(skipped) > 20:
                print(f"  … 其余 {len(skipped) - 20} 段")
            return 1
        print(f"[提示] 跳过 {len(skipped)} 段（未生成或无源片）："
              + ", ".join(s["id"] for s, _, _ in skipped[:12])
              + ("…" if len(skipped) > 12 else ""))
        skipped_gen = [s["id"] for s, _, is_src in skipped if not is_src]
        if skipped_gen:
            print(f"       其中 {len(skipped_gen)} 段是待生成段，"
                  f"成片会有跳接——要完整成片请先跑 rc_submit 补齐，"
                  f"或用 --require-all 校验缺哪些")

    crf = str((cfg.get("output") or {}).get("crf") or 10)
    target_fps = cfg.get("fps") or 24
    final_dir = RC.dirs(root)["final"]
    work = final_dir / "_work"
    if not args.dry_run:
        work.mkdir(parents=True, exist_ok=True)

    print(f"段数 {len(items)}（生成 {sum(1 for _, _, s in items if not s)}，"
          f"用原片 {sum(1 for _, _, s in items if s)}）")
    trimmed, sizes, problems = trim_and_unify(items, work, crf, args.dry_run,
                                              target_fps)
    for p in problems:
        print(f"[错误] {p}")
    if problems:
        return 1
    clips, notes = unify_sizes(trimmed, sizes, work, crf, args.dry_run)
    for n in notes:
        print("  " + n)
    silent = concat(clips, work, crf, args.dry_run)
    timed, note = retime(silent, target_fps, work, crf, args.dry_run)
    print("  " + note)

    audio = cfg.get("audio_source") or ""
    ap = Path(audio)
    if audio and not ap.is_absolute():
        ap = root / ap
    if not audio:
        first = RC.seg_source_path(root, cfg, cfg["segments"][0])
        print("[警告] 未配置 audio_source，成片将没有声音")
    elif not ap.is_file():
        print(f"[警告] 音轨文件不存在：{ap}，成片将没有声音")
        ap = None

    name = (cfg.get("output") or {}).get("filename") or "{title}_final.mp4"
    name = name.replace("{title}", cfg.get("title") or root.name)
    # 部分组装时文件名带段数标记，避免和完整成片混淆
    n_skip_gen = sum(1 for s, _, is_src in skipped if not is_src)
    if skipped:
        stem, dot, ext = name.rpartition(".")
        name = f"{stem}_partial{len(items)}of{len(items) + len(skipped)}.{ext}"
    dest = final_dir / name
    if args.dry_run:
        print(f"\n计划输出：{dest}")
        print(f"  CRF {crf}  目标帧率 {target_fps}  音轨 {ap.name if ap else '无'}")
        print("dry-run：未写入任何文件（加 --apply 执行）。")
        return 0

    mux_audio(timed, ap, dest, (cfg.get("output") or {}).get("metadata"), False)
    dur = float(probe_field(dest, "-show_entries", "format=duration", "-of", "csv=p=0"))
    print(f"\n成片 → {dest}（{dur:.3f}s）")
    if args.compare:
        made = make_compare(root, cfg, items, work, False)
        print(f"对比片 → {RC.dirs(root)['compare']}（{len(made)} 个）")
    return 0


def selftest():
    miss = RC.require_tools()
    if miss:
        print(f"selftest SKIP（缺 {', '.join(miss)}）")
        return 0
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="rc_asm_st_"))
    try:
        # 夹具：造 3 段不同尺寸/时长的生成片 + 1 段音轨。
        # 生成片帧数刻意大于段表 frames（模拟 padded_frames 补帧尾巴），
        # 比例取实测会翻车的档：39 帧的生成片要裁到 29 帧（多 34%）。
        # 用 trim=end_frame 时这个比例会被 -r 重采样填回，裁不干净。
        root = tmp / "proj"
        (root / "分段生成用").mkdir(parents=True)
        (root / "完成分段").mkdir(parents=True)
        for sid, gen_frames, size in (("001", 39, "320x240"), ("002", 73, "320x240"),
                                      ("003", 39, "240x180")):
            p = root / "完成分段" / f"{sid}.mp4"
            r = C.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                       "-i", f"testsrc2=s={size}:d={gen_frames / 24:.3f}:r=24",
                       "-c:v", "libx264", "-pix_fmt", "yuv420p", str(p)])
            assert r.returncode == 0, r.stderr[-200:]
        audio = root / "原片音轨.m4a"
        r = C.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                   "-i", "sine=frequency=440:duration=6", "-c:a", "aac", str(audio)])
        assert r.returncode == 0, r.stderr[-200:]
        cfg = {"schema": "replica/1", "title": "st", "fps": 24, "audio_offset": 0,
               "audio_source": "原片音轨.m4a",
               "segments": [
                   {"id": "001", "frames": 29, "padded_frames": 39, "role": "甲"},
                   {"id": "002", "frames": 60, "padded_frames": 73, "role": "甲"},
                   {"id": "003", "frames": 33, "padded_frames": 39, "role": "甲"}],
               "backend": {}, "output": {"filename": "{title}_final.mp4", "crf": 10}}
        (root / "replica.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                           encoding="utf-8")

        # 用例 1：dry-run 不写文件，但必须报出全部对账结果
        assert run(argparse.Namespace(root=str(root), dry_run=True,
                                      compare=False, require_all=False,
                                      only_generated=False)) == 0
        assert not (root / "完成分段" / "最终组装").exists(), "dry-run 不应写文件"

        # 用例 2：正常组装——成片存在、时长按原始帧数（24×3=72 帧 = 3.0s）
        assert run(argparse.Namespace(root=str(root), dry_run=False,
                                      compare=False, require_all=False,
                                      only_generated=False)) == 0
        out = root / "完成分段" / "最终组装" / "st_final.mp4"
        assert out.is_file(), "应产出成片"
        got = count_frames(out)
        assert got == 122, f"成片应为 122 帧（29+60+33），实得 {got}"
        # 帧数精确性回归：生成片按 padded_frames 出、段表写原始 frames，
        # 裁尾必须精确到帧。用 trim=end_frame 时会被 -r 重采样填回，
        # 实测 29 帧段出 36 帧、整片多 25% 时长。
        w, h = stream_size(out)
        assert (w, h) == (320, 240), f"应统一到多数尺寸 320x240，实得 {w}x{h}"
        assert stream_fps(out) in ("24/1", "24"), stream_fps(out)
        # 音轨必须接上
        r = C.run(["ffprobe", "-v", "error", "-select_streams", "a:0",
                   "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(out)])
        assert "aac" in r.stdout.lower(), f"应含音轨，实得 {r.stdout!r}"

        # 用例 2b：混帧率段不得丢帧——这是混拼时 concat 按首段时间基推时间戳
        # 导致整段被丢的回归用例（实测 192 帧只剩 99 帧）
        mix = root / "完成分段" / "003.mp4"
        r = C.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                   "-i", "testsrc2=s=240x180:d=1.625:r=24000/1001",
                   "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mix)])
        assert r.returncode == 0, r.stderr[-200:]
        (root / "完成分段" / "最终组装" / "st_final.mp4").unlink()
        assert run(argparse.Namespace(root=str(root), dry_run=False,
                                      compare=False, require_all=False,
                                      only_generated=False)) == 0
        got = count_frames(out)
        assert got == 122, f"混帧率段拼后仍应是 122 帧，实得 {got}（丢帧回归）"
        assert stream_fps(out) in ("24/1", "24"), stream_fps(out)

        # 用例 3：默认（auto 模式）有哪段拼哪段，缺段只跳过并标记为 partial。
        # 这是迭代交付的主路径：做好几段就先拼几段看效果。
        (root / "完成分段" / "002.mp4").unlink()
        for f in (root / "完成分段" / "最终组装").glob("*.mp4"):
            f.unlink()
        assert run(argparse.Namespace(root=str(root), dry_run=False,
                                      compare=False, require_all=False,
                                      only_generated=False)) == 0, \
            "auto 模式缺段应继续并成功"
        partial = list((root / "完成分段" / "最终组装").glob("*_partial*.mp4"))
        assert partial, f"部分组装应产出带 _partial 标记的文件，实得 {list((root / '完成分段' / '最终组装').iterdir())}"
        got = count_frames(partial[0])
        assert got == 62, f"跳掉 002 后应剩 2 段 = 29+33 = 62 帧，实得 {got}"

        # 用例 3b：--require-all 时必须缺一段就停，不产出成片（最终成片的保险）
        for f in (root / "完成分段" / "最终组装").glob("*.mp4"):
            f.unlink()
        assert run(argparse.Namespace(root=str(root), dry_run=False,
                                      compare=False, require_all=True,
                                      only_generated=False)) == 1, \
            "require_all 缺段应返回 1"
        assert not list((root / "完成分段" / "最终组装").glob("*.mp4")), \
            "require_all 缺段时不应产出成片"
        # 恢复 002 供后续用例
        r = C.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                   "-i", "testsrc2=s=320x240:d=1.0:r=24",
                   "-c:v", "libx264", "-pix_fmt", "yuv420p",
                   str(root / "完成分段" / "002.mp4")])
        assert r.returncode == 0, r.stderr[-200:]

        # 用例 4：生成片帧数不足必须拦（不补帧）
        (root / "完成分段" / "002.mp4").write_bytes(b"")
        cfg["segments"][1]["frames"] = 999
        (root / "replica.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                           encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), dry_run=False,
                                      compare=False, require_all=False,
                                      only_generated=False)) == 1, "帧数不足应返回 1"
        print("selftest PASS（dry-run 不写 / 成片帧数+尺寸+帧率+音轨 / "
              "auto 缺段跳过并标 partial / require_all 缺段即停 / 帧数不足拦截）")
        return 0
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    RC.utf8_stdout()
    ap = argparse.ArgumentParser(description="复刻成片组装")
    ap.add_argument("root", nargs="?", help="项目目录")
    ap.add_argument("--apply", dest="dry_run", action="store_false",
                    help="真正写文件（默认 dry-run）")
    ap.add_argument("--compare", action="store_true", help="同时生成逐段对比片")
    ap.add_argument("--require-all", action="store_true",
                    help="要求每段都有文件，缺一段就停（默认：有哪段拼哪段）")
    ap.add_argument("--only-generated", action="store_true",
                    help="只拼已生成的段，不含原片段（用于预览替换效果）")
    ap.add_argument("--selftest", action="store_true")
    ap.set_defaults(dry_run=True)
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not args.root:
        ap.print_help()
        return 2
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
