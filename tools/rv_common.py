# -*- coding: utf-8 -*-
"""视频反推流程的共享底座（01–04 段共用）。

只放真被两段以上用到的东西：ffmpeg/ffprobe 调用、媒体探测、时间码、
sha256、统一 JSON 输出与退出码。四段各自的判定逻辑不放在这里。

退出码（对齐技能 references/cli-contract.md 的 0/1/2 口径）：
  0  通过
  1  有 finding 但不阻断（如漏检提示、WARN）
  2  调用错误 / 缺参数 / 依赖缺失

设计口径（来自 2026-11-30 调研的三条纪律）：
  · 可测量的用代码算死，不可测量的交 agent——脚本从不猜语义。
  · 不确定项显式标注，不虚构焦段、灯位、画外动作、台词。
  · 降级必须写进报告，不静默通过。
"""
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_USAGE = 2
EXIT_APPLY_FAILED = 3

# ffmpeg 日志里出现但不算失败的行（缺字库、字体回退等）
_BENIGN = ("deprecated", "not found", "No such filter", "fontconfig")


def missing_tools(tools=("ffmpeg", "ffprobe")):
    """检查外部命令。缺任何一个返回名字列表——调用方负责 exit 2，不降级。"""
    return [t for t in tools if not shutil.which(t)]


def run(cmd, timeout=1800):
    """跑外部命令，统一 UTF-8 解码（中文 Windows 默认 GBK 会崩）。"""
    return subprocess.run(
        [str(x) for x in cmd],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout,
    )


def probe(src):
    """ffprobe 原始 JSON。失败抛 RuntimeError，调用方决定退出码。"""
    r = run(["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(src)])
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe 失败：{src}\n{r.stderr.strip()[-400:]}")
    return json.loads(r.stdout)


def _rate(s):
    """'30000/1001' → 29.97；'0/0' → 0.0。"""
    try:
        num, den = s.split("/")
        num, den = float(num), float(den)
        return round(num / den, 6) if den else 0.0
    except (ValueError, AttributeError):
        return 0.0


def video_meta(src):
    """把 ffprobe 结构压成反推流程需要的几项。

    vfr 判定：r_frame_rate（容器声明）与 avg_frame_rate（实测均值）不一致且
    偏差 >1% 时标 vfr。VFR 源的时码是近似的，报告里必须说明。
    """
    info = probe(src)
    fmt = info.get("format", {})
    vs = next((s for s in info.get("streams", [])
               if s.get("codec_type") == "video"), None)
    if vs is None:
        raise RuntimeError(f"没有视频流：{src}")
    as_ = next((s for s in info.get("streams", [])
                if s.get("codec_type") == "audio"), None)
    r_fps, a_fps = _rate(vs.get("r_frame_rate")), _rate(vs.get("avg_frame_rate"))
    fps = r_fps or a_fps
    vfr = bool(r_fps and a_fps and abs(r_fps - a_fps) / max(r_fps, 1e-9) > 0.01)
    return {
        "path": str(Path(src).resolve()),
        "name": Path(src).name,
        "duration": round(float(fmt.get("duration") or vs.get("duration") or 0), 3),
        "fps": fps,
        "fps_declared": r_fps,
        "fps_average": a_fps,
        "vfr": vfr,
        "width": int(vs.get("width") or 0),
        "height": int(vs.get("height") or 0),
        "video_codec": vs.get("codec_name", ""),
        "pix_fmt": vs.get("pix_fmt", ""),
        "has_audio": as_ is not None,
        "audio_codec": (as_ or {}).get("codec_name", ""),
        "audio_rate": int((as_ or {}).get("sample_rate") or 0),
        "audio_channels": int((as_ or {}).get("channels") or 0),
        "sha256": sha256_file(src),
    }


def sha256_file(p, chunk=1 << 20):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for blk in iter(lambda: f.read(chunk), b""):
            h.update(blk)
    return h.hexdigest()


def fmt_tc(sec):
    """秒 → 'MM:SS.mmm'。接触表标注与报告用；超过 1 小时加 HH:。"""
    sec = max(0.0, float(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h >= 1:
        return f"{int(h):d}:{int(m):02d}:{s:06.3f}"
    return f"{int(m):02d}:{s:06.3f}"


def parse_tc(text):
    """'MM:SS.mmm' / 'HH:MM:SS.mmm' / 裸秒数 → 秒。非法抛 ValueError。"""
    t = str(text).strip()
    if re.fullmatch(r"\d+(\.\d+)?", t):
        return float(t)
    parts = t.split(":")
    if not 1 < len(parts) <= 3:
        raise ValueError(f"时间码无法解析：{text}")
    try:
        vals = [float(p) for p in parts]
    except ValueError:
        raise ValueError(f"时间码无法解析：{text}")
    total = 0.0
    for v in vals:
        total = total * 60 + v
    return total


def finding(level, rule, msg, fix="", shot="", **extra):
    """一条机检发现。level: ERROR / WARN / INFO。"""
    d = {"level": level, "rule": rule, "msg": msg, "fix": fix}
    if shot:
        d["shot"] = shot
    d.update(extra)
    return d


def sort_findings(items):
    order = {"ERROR": 0, "WARN": 1, "INFO": 2}
    return sorted(items, key=lambda f: (order.get(f.get("level"), 9),
                                        str(f.get("shot", ""))))


def emit(payload, as_json, human):
    """统一输出。--json → {ok, findings[], summary}；否则打人读段落。"""
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    print("\n".join(human))


def result(findings, summary, extra=None):
    """按 findings 里最高级别定 ok。"""
    errs = sum(1 for f in findings if f.get("level") == "ERROR")
    out = {"ok": errs == 0, "findings": sort_findings(findings), "summary": summary}
    if extra:
        out.update(extra)
    return out


def exit_for(payload):
    """只有 ERROR 算失败。WARN 是提示——它不阻断流程，不该让调用方
    把一次合格运行判成失败（那会训练出「有 WARN 也别看退出码」的坏习惯）。"""
    if not payload.get("ok"):
        return EXIT_FINDINGS
    return EXIT_OK


def default_out(src, sub="反推"):
    """默认产物目录：<视频父目录>/_<sub>/<片名>/。不落承载根。"""
    p = Path(src).resolve()
    return p.parent / f"_{sub}" / p.stem


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def rel(path, base):
    """报告里显示用：相对 base 的路径，跨盘时退回绝对路径。"""
    try:
        return str(Path(path).resolve().relative_to(Path(base).resolve()))
    except ValueError:
        return str(Path(path).resolve())


def utf8_stdout():
    """Windows 控制台默认 GBK，打中文会崩。每个入口调一次。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
