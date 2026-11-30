# -*- coding: utf-8 -*-
"""分镜接缝质量量化检测（衔接机制验收的自动化辅助）。

对相邻分镜的「上一段尾帧 vs 下一段首帧」计算量化指标，输出每缝分数
并按综合偏差排序，标出最需关注的缝：

  ssim  灰度结构相似度（0-1，越高越接近——同类机位组合下用于横向比较）
  dlum  平均亮度差（0-1，越低越一致）
  dhue  色相圆均值差（0-1，越低越一致）
  dsat  饱和度均值差（0-1，越低越一致）
  flow  运动持续性（0-1，越低越连贯）：切点两侧各取「接缝帧与前 tail 秒帧」
        的帧间运动量（帧间差分），比值的 log10 偏差归一化——正常运动节奏下
        两侧运动量相近（≈0.3-0.6），一侧骤停或骤起（镜尾大幅动作接下一镜
        静帧起幅等）时升高。该列为参考判据：真实场景的单帧运动幅度会超出
        固定搜索范围（块匹配残差法在本项目实测覆盖率不足、已弃用），且该
        指标不区分「平滑变化」与「突变」——>阈 标记时先目检再处置。
        低值不判定为异常（两侧本就静止属正常形态）。

指标用于「缝与缝之间」横向比较定位问题缝（不同机位硬切的结构相似度天然偏低，
ssim 不作绝对阈值判定；亮度/色相/饱和差作一致性判定；运动持续性见上）。

用法：
  # 模式 A：一组分镜片段（按文件名排序，两两成缝）
  python tools/check_seams.py <目录> [--pattern "LOOK*.mp4"]
  # 模式 B：拼接成片 + 切点列表（秒，逗号分隔）
  python tools/check_seams.py --video 成片.mp4 --cuts 5.088,10.176,15.264
  # 选项
  --json      输出 JSON（机读，含两侧运动量原始值 me_tail/me_head）
  --tail 0.12 / --head 0.12   抽帧位置（默认：段尾 -0.12s / 段头 +0.12s）
  --no-flow   关闭运动持续性指标（只算四维色差/结构指标）
  --selftest  自检（合成帧 + 合成视频抽帧）

抽帧依赖本机 ffmpeg；指标计算仅用 numpy + Pillow。
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image
from numpy.lib.stride_tricks import sliding_window_view

SSIM_WIN = 11          # SSIM 滑窗
WORK_WIDTH = 360       # 指标计算前的缩放宽度（提速并聚焦整体结构）
C1 = (0.01 * 255) ** 2
C2 = (0.03 * 255) ** 2

# 运动持续性参数与阈值（2026-10-17 全批 20 缝真实样本校准：正常镜头的两侧
# 运动量比值 log10 偏差有 0.013-0.45 的自然分布（镜尾转身动作量与下一镜起幅
# 的活动差），开场末段缓停接正片行进的极大差异达 0.64——取 0.55 为标记阈值：
# 只捕捉极端差异（极大/渐停的镜尾接充分运动的起幅），自然节奏差全部放行）
FLOW_EPS = 0.5         # 运动量下限（防静止除零；灰度级）
TH_FLOW = 0.55

# 色调一致性绝对阈值（2026-10-15 用历史 6 段样本 5 个缝校准：
# 人工判定「顺」的缝 1/2/3：dlum ≤0.016、dhue ≤0.052、dsat ≤0.006；
# 人工判定「跳」的缝 4/5：dhue 0.162（色相跳）或 dlum 0.070+dsat 0.036（亮度跳））。
# 超过阈值即打 ⚠（该维度出现肉眼可见的不一致）。
TH_DLUM = 0.03
TH_DHUE = 0.06
TH_DSAT = 0.01


# ---------------- 指标 ----------------

def _to_gray_hsv(img: Image.Image, width: int = WORK_WIDTH):
    """返回 (灰度 float 数组, HSV float 数组)，统一缩放到指定宽度。"""
    h = max(1, round(img.height * width / img.width))
    img = img.resize((width, h), Image.LANCZOS)
    gray = np.asarray(img.convert("L"), dtype=np.float64)
    hsv = np.asarray(img.convert("HSV"), dtype=np.float64)
    return gray, hsv


def ssim_gray(a: np.ndarray, b: np.ndarray, win: int = SSIM_WIN) -> float:
    """灰度 SSIM（uniform 窗口，valid 区域均值）。"""
    if a.shape != b.shape:
        s = min(a.shape[0], b.shape[0]), min(a.shape[1], b.shape[1])
        a, b = a[:s[0], :s[1]], b[:s[0], :s[1]]
    if a.shape[0] < win or a.shape[1] < win:
        win = max(3, min(a.shape) // 2 * 2 + 1)
    wa = sliding_window_view(a, (win, win))
    wb = sliding_window_view(b, (win, win))
    mu_a, mu_b = wa.mean(axis=(-2, -1)), wb.mean(axis=(-2, -1))
    va = (wa * wa).mean(axis=(-2, -1)) - mu_a * mu_a
    vb = (wb * wb).mean(axis=(-2, -1)) - mu_b * mu_b
    cov = (wa * wb).mean(axis=(-2, -1)) - mu_a * mu_b
    s = ((2 * mu_a * mu_b + C1) * (2 * cov + C2)) / ((mu_a ** 2 + mu_b ** 2 + C1) * (va + vb + C2))
    return float(np.clip(s.mean(), 0.0, 1.0))


def hue_circular_diff(hsv_a: np.ndarray, hsv_b: np.ndarray) -> float:
    """色相圆均值差：0（同相）~ 0.5（反相），归一化到 0-1。"""
    ang_a = hsv_a[..., 0] / 255.0 * 2 * np.pi
    ang_b = hsv_b[..., 0] / 255.0 * 2 * np.pi
    va = np.array([np.mean(np.cos(ang_a)), np.mean(np.sin(ang_a))])
    vb = np.array([np.mean(np.cos(ang_b)), np.mean(np.sin(ang_b))])
    return float(min(1.0, np.linalg.norm(va - vb) / 2.0))


def seam_metrics(img_a: Image.Image, img_b: Image.Image) -> dict:
    """两帧（上一段尾帧 / 下一段首帧）的接缝指标。"""
    ga, ha = _to_gray_hsv(img_a)
    gb, hb = _to_gray_hsv(img_b)
    return {
        "ssim": round(ssim_gray(ga, gb), 4),
        "dlum": round(abs(ga.mean() - gb.mean()) / 255.0, 4),
        "dhue": round(hue_circular_diff(ha, hb), 4),
        "dsat": round(abs(ha[..., 1].mean() - hb[..., 1].mean()) / 255.0, 4),
    }


# ---------------- 转场类型判定 ----------------
#
# 为什么要有这一维：本项目的缝是「逐镜生成后按顺序硬切拼接」，理论上全是硬切。
# 但实际会出现两类意外：①某镜生成时模型自作主张加了淡入淡出；②拼接时误用了
# 带转场的效果。这两种在纯指标表里看不出来——SSIM 低、色差大，与「正常换机位」
# 长得一样。判定转场类型能把「结构性异常」从「风格性差异」里分出来。
#
# 判据来源：2026-11-30 调研的 OmniShotCut（NeurIPS 2026，能区分 Sudden Jump 与
# dissolve/fade/wipe）。但它需要 GPU + 模型权重，本项目全部素材都是硬切，
# 引入成本远超收益。因此这里用帧差曲线做轻量判定，不引入外部模型：
#
#   硬切（cut）       ：相邻两帧差异是单帧突变，前后帧内差异都很小
#   渐变（gradual）   ：跨缝前后多帧呈单调过渡——本项目的异常信号
#   伪硬切（suspect） ：缝两侧差异极大且伴随亮度塌陷，可能是黑场过渡或串段
#
# 局限（写进输出，不让下游误当精确分类）：只用跨缝前后各 GRAD_SPAN 帧，
# 能识别「有没有过渡」，不能像 OmniShotCut 那样细分 dissolve/fade/wipe 子类。

GRAD_SPAN = 3          # 跨缝两侧各取几帧看趋势
TH_GRADUAL = 0.45      # 过渡平滑度阈值：低于此值判渐变
TH_DROP = 0.55         # 亮度塌陷阈值：亮度降到两侧均值此比例以下判黑场过渡


def _gray_arr(img: Image.Image):
    h = max(1, round(img.height * WORK_WIDTH / img.width))
    return np.asarray(img.convert("L").resize((WORK_WIDTH, h), Image.LANCZOS),
                      dtype=np.float64)


def classify_transition(frames_a, frames_b) -> dict:
    """判定缝的转场类型。

    frames_a: A 段最后几帧（时间顺序，末帧 = 缝前最后一帧）
    frames_b: B 段最前几帧（时间顺序，首帧 = 缝后第一帧）
    返回 {"type", "smoothness", "note"}，type ∈ {cut, gradual, suspect, unknown}

    判据顺序（先判结构异常，再判是否平滑）：
      1. 黑场塌陷：缝两侧端帧亮度正常，但靠近缝的中间帧明显更暗
         —— fade-through-black 或串段，这是**结构性异常**，优先报
      2. 渐变：跨缝差异与帧内差异同量级（过渡是平滑多帧完成的）
      3. 硬切：跨缝差异远大于帧内差异（正常形态）
    """
    if not frames_a or not frames_b:
        return {"type": "unknown", "smoothness": None,
                "note": "缺帧，无法判定"}

    ga = [_gray_arr(f) for f in frames_a]
    gb = [_gray_arr(f) for f in frames_b]

    def inner_diffs(frames):
        return [float(np.mean(np.abs(frames[i] - frames[i - 1])))
                for i in range(1, len(frames))]

    diffs_a, diffs_b = inner_diffs(ga), inner_diffs(gb)
    cross = float(np.mean(np.abs(ga[-1] - gb[0])))
    inner = diffs_a + diffs_b
    base = float(np.mean(inner)) if inner else 0.0
    if base < 1e-6:
        smoothness = 1.0 if cross > 1.0 else 0.0
    else:
        smoothness = min(1.0, base / max(cross, 1e-6))

    # 1) 黑场过渡（fade-through-black）：缝两侧靠近切点的帧很暗，
    #    而两侧远端帧正常亮——说明中间经过了一段黑。
    #    注意与硬切区分：硬切是「亮→暗一次跳变」后就此停在暗画面，
    #    远端帧也会暗；黑场过渡是「暗→…→亮」两侧远端都亮。
    #    2026-11-30 selftest 抓出两版错误判据：①用全局最小值会把正常硬切
    #    误报；②把「中间帧」当最暗会把黑场判成渐变。正确取法是「靠近缝的
    #    帧最暗、远端帧最亮」。
    if len(ga) >= 2 and len(gb) >= 2:
        far_a, far_b = float(ga[0].mean()), float(gb[-1].mean())
        near_a, near_b = float(ga[-1].mean()), float(gb[0].mean())
        far_min = min(far_a, far_b)
        near_max = max(near_a, near_b)
        # 两侧远端都亮（>40），但靠近缝的帧暗到远端的 TH_DROP 以下。
        # 这里不能要求 cross 大：fade-through-black 的缝两侧**都是黑**，
        # 跨缝差异接近 0，用 cross 作条件会把黑场漏成「渐进」（第三版教训）。
        if far_min > 40.0 and near_max < far_min * TH_DROP:
            return {"type": "suspect", "smoothness": round(smoothness, 4),
                    "note": f"缝处亮度 {near_max:.0f} 降至两侧远端 "
                            f"{far_min:.0f} 的 {near_max / far_min:.0%}，"
                            f"疑似 fade-through-black 或串段"}

    # 2) 渐变 vs 硬切
    if smoothness > TH_GRADUAL:
        return {"type": "gradual", "smoothness": round(smoothness, 4),
                "note": f"平滑度 {smoothness:.2f} > {TH_GRADUAL}，"
                        f"疑似渐变转场（本项目应为硬切，需目检）"}
    return {"type": "cut", "smoothness": round(smoothness, 4),
            "note": f"平滑度 {smoothness:.2f}，符合硬切"}


def motion_flow_metrics(fa_prev: Image.Image, fa_mid: Image.Image,
                        fb_mid: Image.Image, fb_prev: Image.Image) -> dict:
    """切点前后运动持续性指标。

    输入（按时间顺序）：A 段 tail 前参考帧、A 段尾帧、B 段首帧、B 段 head 后参考帧。
    - flow：两侧帧间运动量比值的 log10 偏差（0=两侧运动量相近；越大差异越明显）。
      正常运动节奏下两侧相近（值小）；一侧骤停/骤起（镜尾缓停接下一镜行进、
      硬跳等）时升高。参考判据，>阈 标记时先目检复核。
    - me_tail / me_head：两侧帧间平均绝对差（灰度级，JSON 输出，供对账）。
    """
    def gray(img):
        h = max(1, round(img.height * WORK_WIDTH / img.width))
        return np.asarray(img.convert("L").resize((WORK_WIDTH, h), Image.LANCZOS),
                          dtype=np.float64)

    me_tail = float(np.mean(np.abs(gray(fa_mid) - gray(fa_prev))))
    me_head = float(np.mean(np.abs(gray(fb_prev) - gray(fb_mid))))
    r = (max(me_tail, FLOW_EPS) / max(me_head, FLOW_EPS))
    flow_val = round(min(1.0, abs(float(np.log10(r)))), 4)
    return {"flow": flow_val,
            "me_tail": round(me_tail, 2), "me_head": round(me_head, 2)}


def composite_score(m: dict) -> float:
    """综合偏差分（0 越好）。权重按 2026-10-15 样本校准：SSIM 对「换人缝」天然
    偏低、不判别顺/跳，故仅保留低权重作参考；三项色差承担主要判别。
    2026-10-17 并入运动连续性（flow）：与色差并列的第 5 维，缺测时自动退回四维。"""
    base = 0.10 * (1 - m["ssim"]) + 0.35 * m["dlum"] + 0.35 * m["dhue"] + 0.20 * m["dsat"]
    if m.get("flow") is None:
        return round(base, 4)
    return round((base * 0.8) + 0.20 * m["flow"], 4)


# ---------------- 视频抽帧 ----------------

def probe_duration(video: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError(f"ffprobe 失败: {video}\n{out.stderr}")
    return float(out.stdout.strip())


def grab_frame(video: Path, t: float, out_png: Path) -> Image.Image:
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-ss", f"{max(0.0, t):.3f}", "-i", str(video),
         "-frames:v", "1", str(out_png)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode != 0 or not out_png.exists():
        raise RuntimeError(f"ffmpeg 抽帧失败: {video} @ {t}s\n{out.stderr}")
    return Image.open(out_png).convert("RGB")


# ---------------- 主流程 ----------------

def check_pairs(pairs, tmp: Path, tail: float, head: float, flow: bool = True) -> list:
    """pairs: [(名称A, 视频A, 名称B, 视频B)] → 每缝指标（近似运动帧对）。"""
    rows = []
    for i, (na, va, nb, vb) in enumerate(pairs, 1):
        dur_a = probe_duration(va)
        fa = grab_frame(va, dur_a - tail, tmp / f"s{i:02d}_a.png")
        fb = grab_frame(vb, head, tmp / f"s{i:02d}_b.png")
        m = seam_metrics(fa, fb)
        # 转场类型：跨缝两侧各取 GRAD_SPAN 帧看趋势（轻量，不引入外部模型）
        frames_a, frames_b = [fa], [fb]
        try:
            for k in range(1, GRAD_SPAN + 1):
                t = dur_a - tail - k * tail
                if t > 0:
                    frames_a.insert(0, grab_frame(
                        va, t, tmp / f"s{i:02d}_a_g{k}.png"))
            dur_b = probe_duration(vb)
            for k in range(1, GRAD_SPAN + 1):
                t = head + k * tail
                if t < dur_b:
                    frames_b.append(grab_frame(
                        vb, t, tmp / f"s{i:02d}_b_g{k}.png"))
        except (RuntimeError, OSError):
            pass          # 抽帧失败时只用现有帧判，不中断整批
        m["transition"] = classify_transition(frames_a, frames_b)
        if flow:
            # 运动连续性：各侧取「接缝帧」与「同侧更早/更晚 tail 秒」的帧对
            # （≈间隔 tail 秒的运动采样；tail 默认 0.12s ≈ 7 帧 @60fps）
            fa_prev = grab_frame(va, dur_a - 2 * tail, tmp / f"s{i:02d}_a0.png")
            fb_prev = grab_frame(vb, 2 * head, tmp / f"s{i:02d}_b1.png")
            m.update(motion_flow_metrics(fa_prev, fa, fb, fb_prev))
        m.update({"seam": i, "from": na, "to": nb, "score": composite_score(m)})
        rows.append(m)
    return rows


def fmt_table(rows: list, flow: bool = True) -> str:
    def mark(v, th):
        return f"{v:.3f}{'⚠' if v > th else ' '}"

    def tlabel(r):
        t = (r.get("transition") or {}).get("type", "")
        return {"cut": "硬切", "gradual": "渐变⚠", "suspect": "异常⚠",
                "unknown": "未知"}.get(t, "—")

    if flow:
        lines = [
            "缝  | 上一段 → 下一段                        | SSIM  | Δ亮度 | Δ色相 | Δ饱和 | 运动 | 转场 | 综合偏差",
            "----+----------------------------------------+-------+-------+-------+-------+------+------+---------",
        ]
        for r in rows:
            pair = f"{r['from']} → {r['to']}"
            fl = r.get("flow")
            fl_s = "  --  " if fl is None else f"{mark(fl, TH_FLOW)}"
            lines.append(f"{r['seam']:>3} | {pair:<38} | {r['ssim']:.3f} | {mark(r['dlum'], TH_DLUM)} | "
                         f"{mark(r['dhue'], TH_DHUE)} | {mark(r['dsat'], TH_DSAT)} | {fl_s} | "
                         f"{tlabel(r):<6} | {r['score']:.3f}")
        lines.append(f"阈值（⚠ 标记）：Δ亮度 >{TH_DLUM}、Δ色相 >{TH_DHUE}、Δ饱和 >{TH_DSAT}、"
                     f"运动 >{TH_FLOW}（运动=切点两侧运动量的 log10 偏差，参照项）")
    else:
        lines = [
            "缝  | 上一段 → 下一段                        | SSIM  | Δ亮度 | Δ色相 | Δ饱和 | 综合偏差",
            "----+----------------------------------------+-------+-------+-------+-------+---------",
        ]
        for r in rows:
            pair = f"{r['from']} → {r['to']}"
            lines.append(f"{r['seam']:>3} | {pair:<38} | {r['ssim']:.3f} | {mark(r['dlum'], TH_DLUM)} | "
                         f"{mark(r['dhue'], TH_DHUE)} | {mark(r['dsat'], TH_DSAT)} | {r['score']:.3f}")
        lines.append(f"阈值（⚠ 标记）：Δ亮度 >{TH_DLUM}、Δ色相 >{TH_DHUE}、Δ饱和 >{TH_DSAT}")
    odd = [r for r in rows
           if (r.get("transition") or {}).get("type") in ("gradual", "suspect")]
    if odd:
        lines.append("转场异常（本项目缝应全为硬切）：")
        for r in odd:
            tr = r["transition"]
            lines.append(f"  缝{r['seam']}（{r['from']}→{r['to']}）"
                         f"{tr['type']}：{tr.get('note', '')}")
    worst = sorted(rows, key=lambda r: -r["score"])[:3]
    lines.append("最需关注（综合偏差 Top3）：" + "；".join(
        f"缝{r['seam']}（{r['from']}→{r['to']}，偏差 {r['score']:.3f}）" for r in worst))
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="分镜接缝质量量化检测")
    ap.add_argument("dir", nargs="?", help="模式 A：分镜视频目录")
    ap.add_argument("--pattern", default="*.mp4", help="模式 A 匹配式（默认 *.mp4）")
    ap.add_argument("--video", help="模式 B：拼接成片")
    ap.add_argument("--cuts", help="模式 B：切点秒列表（逗号分隔）")
    ap.add_argument("--tail", type=float, default=0.12, help="上一段抽帧离片尾秒数")
    ap.add_argument("--head", type=float, default=0.12, help="下一段抽帧离片头秒数")
    ap.add_argument("--no-flow", action="store_true", help="关闭运动连续性指标（只算四维）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--selftest", action="store_true", help="自检")
    args = ap.parse_args()
    flow = not args.no_flow

    if args.selftest:
        return selftest()

    with tempfile.TemporaryDirectory(prefix="seams_") as td:
        tmp = Path(td)
        if args.video:
            if not args.cuts:
                print("模式 B 需提供 --cuts"); sys.exit(2)
            video = Path(args.video)
            cuts = [float(x) for x in args.cuts.split(",") if x.strip()]
            pairs = []
            # 用同一成片：缝 i 的 A 端 = 前一切点前、B 端 = 切点后——A 端直接用同一文件
            # （抽帧点在切点两侧，等效于看相邻两段）
            for i, c in enumerate(cuts, 1):
                pairs.append((f"{video.name}@{c - args.tail:.3f}s", video,
                              f"{video.name}@{c + args.head:.3f}s", video))
            # 模式 B 的抽帧点与模式 A 不同（都在切点附近），单独处理
            rows = []
            for i, (na, va, nb, vb) in enumerate(pairs, 1):
                c = cuts[i - 1]
                fa = grab_frame(va, c - args.tail, tmp / f"s{i:02d}_a.png")
                fb = grab_frame(vb, c + args.head, tmp / f"s{i:02d}_b.png")
                m = seam_metrics(fa, fb)
                if flow:
                    fa_prev = grab_frame(va, c - 2 * args.tail, tmp / f"s{i:02d}_a0.png")
                    fb_prev = grab_frame(vb, c + 2 * args.head, tmp / f"s{i:02d}_b1.png")
                    m.update(motion_flow_metrics(fa_prev, fa, fb, fb_prev))
                m.update({"seam": i, "from": na, "to": nb, "score": composite_score(m)})
                rows.append(m)
        elif args.dir:
            d = Path(args.dir)
            vids = sorted(p for p in d.glob(args.pattern) if p.is_file())
            if len(vids) < 2:
                if args.json:
                    print(json.dumps({"ok": False, "findings": [
                        {"level": "FAIL", "rule": "SEAM0", "file": str(d), "line": 0,
                         "msg": f"目录中匹配到 {len(vids)} 个视频（至少 2 个）",
                         "fix": "接缝检测需要相邻两段；先出片到 05_shots/第N集/视频段/，或用 --pattern 指定文件名模式"}],
                        "summary": {"total": 1, "fail": 1, "warn": 0}},
                        ensure_ascii=False, indent=2))
                else:
                    print(f"目录中匹配到 {len(vids)} 个视频（至少 2 个）")
                sys.exit(2)
            pairs = [(vids[i - 1].stem, vids[i - 1], vids[i].stem, vids[i])
                     for i in range(1, len(vids))]
            rows = check_pairs(pairs, tmp, args.tail, args.head, flow)
        else:
            ap.print_help(); sys.exit(2)

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    else:
        print(fmt_table(rows, flow))
    return 0


# ---------------- 自检 ----------------

def _solid(w, h, rgb):
    return Image.new("RGB", (w, h), rgb)


def selftest() -> int:
    ok = True

    def expect(name, cond, extra=""):
        nonlocal ok
        print(("PASS" if cond else "FAIL"), name, extra)
        if not cond:
            ok = False

    a = _solid(240, 320, (180, 170, 160))
    b_same = _solid(240, 320, (180, 170, 160))
    b_dark = _solid(240, 320, (130, 122, 115))     # 亮度低一档
    b_hue = _solid(240, 320, (170, 180, 160))      # 色相偏绿
    m_same = seam_metrics(a, b_same)
    m_dark = seam_metrics(a, b_dark)
    m_hue = seam_metrics(a, b_hue)
    expect("同帧：ssim≈1", m_same["ssim"] > 0.98, str(m_same))
    expect("同帧：偏差全近 0", m_same["dlum"] < 0.01 and m_same["dhue"] < 0.02, str(m_same))
    expect("亮度差可测", m_dark["dlum"] > 0.10, str(m_dark))
    expect("色相差可测", m_hue["dhue"] >= m_same["dhue"], str(m_hue))
    expect("综合分排序正确", composite_score(m_dark) > composite_score(m_same))

    # 运动持续性（合成对照；非周期噪声纹理，帧间隔固定 0.1 秒）
    def _pattern(w=240, h=320):
        rng = np.random.default_rng(42)
        low = rng.normal(0, 60, (h // 16, w // 16))            # 低频结构
        low = np.asarray(Image.fromarray(low.astype(np.float32), mode="F")
                         .resize((w, h), Image.BICUBIC), dtype=np.float64)
        fine = rng.normal(0, 12, (h, w))                       # 高频细节
        base = 128 + low + fine
        return Image.fromarray(np.clip(base, 0, 255).astype(np.uint8)).convert("RGB")

    def _shift(img, px):
        return Image.fromarray(np.roll(np.asarray(img), px, axis=1))

    p0 = _pattern()
    p6 = _shift(p0, 6)
    p12 = _shift(p0, 12)
    p48 = _shift(p0, 48)
    p54 = _shift(p0, 54)
    mov = motion_flow_metrics(p0, p0, p0, p0)              # 全静止：两侧运动量同为 0
    same = motion_flow_metrics(p0, p6, p6, p12)            # 两侧同速同向（6px/帧）
    jump = motion_flow_metrics(p0, p0, p48, p54)           # A 侧静止 → B 侧剧烈运动
    expect("运动：静止缝低值", mov["flow"] is not None and mov["flow"] < TH_FLOW, str(mov))
    expect("运动：同速连续低值", same["flow"] is not None and same["flow"] < TH_FLOW, str(same))
    expect("运动：运动量突变被标记（>阈）", jump["flow"] is not None and jump["flow"] > TH_FLOW,
           str(jump))
    expect("运动：突变值显著高于连续", (jump["flow"] or 0) > 4 * (same["flow"] or 0.01),
           f"jump={jump} same={same}")

    # 实景抽帧链路验证（可选）：环境变量 SEAM_SAMPLE_DIR 指向含 mp4 的目录时启用
    real = None
    sample_dir = os.environ.get("SEAM_SAMPLE_DIR", "").strip()
    if sample_dir:
        d = Path(sample_dir)
        if d.is_dir():
            cands = sorted(d.glob("*.mp4"))
            if cands:
                real = cands[0]
    if real is not None:
        with tempfile.TemporaryDirectory(prefix="seams_st_") as td:
            f = grab_frame(real, 0.5, Path(td) / "t.png")
            expect("ffmpeg 抽帧链路", f.width > 0 and f.height > 0, f"{f.width}x{f.height}")
    else:
        print("SKIP 实景抽帧（未设置 SEAM_SAMPLE_DIR 或无可用 mp4）")

    # ---- 转场类型判定（2026-11-30 新增）----
    def mk(v):
        return Image.new("L", (64, 48), v)

    r = classify_transition([mk(20), mk(21), mk(22), mk(23)],
                            [mk(200), mk(201), mk(202), mk(203)])
    expect("转场：硬切判 cut（两侧亮度差异大也不误报塌陷）",
           r["type"] == "cut", r)

    r = classify_transition([mk(60), mk(70), mk(80), mk(90)],
                            [mk(100), mk(110), mk(120), mk(130)])
    expect("转场：渐变判 gradual", r["type"] == "gradual", r)

    # fade-through-black 的真实形态：A 侧渐暗、靠近缝的中间帧近黑、B 侧渐亮
    r = classify_transition([mk(150), mk(80), mk(10)],
                            [mk(10), mk(80), mk(150)])
    expect("转场：黑场过渡判 suspect", r["type"] == "suspect", r)

    r = classify_transition([], [mk(50)])
    expect("转场：缺帧判 unknown 不崩", r["type"] == "unknown", r)

    r = classify_transition([mk(30)], [mk(200)])
    expect("转场：单帧输入不崩", r["type"] in ("cut", "gradual", "suspect"), r)

    print("SELFTEST", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
