# -*- coding: utf-8 -*-
"""04 段 · 契约输出：校验 spec 并编译成可交付的分镜表与提示词包。

这是整套流程的出口。两件事分开：`--check` 只校验（agent 填完立刻能验），
`--apply` 才写文件。校验不过绝不编译——半成品不许流到下游。

吸收的调研要点（每条都有出处，改这里请同时改调研档）：

  · LunarXuan/validate_spec：编译前必须过校验；不确定项显式标注；
    **不得声称是源视频的原提示词**，产物里只能叫「反推生成规格」。
  · LunarXuan/model_profiles：Seedance 无独立负向词输入 → 负向约束必须
    折进正向可见描述，不能塞进 negative 字段后当成生效。
  · video-to-screenplay：台词逐字保真、结构上禁止改写（本项目字幕一律
    后期叠加，所以这里不做台词，只把「画面内文字」列为政策项）。
  · 本项目铁律：运镜三参数（起点景别/终点景别/耗时）必填；空词判 FAIL；
    走秀镜步态锁——这三条直接复用 tools/lint_prompt.py 的词库，不另立一套。

用法：
  python tools/rv_compile.py <产物目录> --check        # 只校验
  python tools/rv_compile.py <产物目录> --apply        # 校验通过则编译
  python tools/rv_compile.py <产物目录> --apply --target-model seedance2.5
  python tools/rv_compile.py --selftest

产物（--apply）：
  <out>/storyboard.md             分镜表（人读，含证据帧链接）
  <out>/prompts/S001.txt          每镜一条可直接复制的提示词
  <out>/prompts/S001.json         同镜机读版（含负向处置说明）
  <out>/reproducibility.json      复现信息（哈希、参数、未决项）
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rv_common as C  # noqa: E402
import biz_lint_prompt as LP  # noqa: E402  复用空词库与运镜标志，不另立口径

# 目标模型能力表。supports_negative=False 的，负向必须折进正向描述。
TARGETS = {
    "seedance2.0": {"supports_negative": False, "max_len": 1500,
                    "dur_range": (4, 15), "note": "即梦 Seedance 2.0 Fast"},
    "seedance2.5": {"supports_negative": False, "max_len": 15000,
                    "dur_range": (4, 30), "note": "即梦 Seedance 2.5"},
    "generic": {"supports_negative": True, "max_len": 4000,
                "dur_range": (1, 60), "note": "通用（有独立负向输入）"},
}

# 允许的枚举值：写错就是填错，不是「差不多」
SHOT_SIZES = ("大远景", "远景", "全景", "中全景", "中景", "中近景",
              "近景", "特写", "大特写")
ANGLES = ("平视", "俯拍", "仰拍", "过肩", "斜侧45", "斜侧 45°", "顶拍", "底拍")
MOVE_TYPES = ("固定", "推近", "拉远", "横摇", "纵摇", "横移", "升降",
              "环绕", "跟随", "变焦")

# 单帧看不出、agent 常编的东西——这些字段一旦是「猜的」必须进 uncertain
GUESS_PRONE = ("camera_move_dur", "lighting")

REQUIRED = ("shot_size", "angle", "subject_action", "camera_move_type",
            "lighting", "color", "uncertain")


def _norm(s):
    return (s or "").strip()


def check_shot(sh, target, global_style):
    """校验一镜。返回 findings 列表。"""
    sid = sh["id"]
    obs = sh.get("observed") or {}
    fs = []

    # 1) 必填项不能为 null / 空
    for key in REQUIRED:
        v = obs.get(key)
        if v is None or (isinstance(v, str) and not v.strip()):
            fs.append(C.finding(
                "ERROR", "C-EMPTY", f"{key} 未填", "按任务单回答该字段", shot=sid,
                field=key))

    # 2) 枚举值合法性
    ss = _norm(obs.get("shot_size"))
    if ss and ss not in SHOT_SIZES:
        fs.append(C.finding(
            "ERROR", "C-ENUM",
            f"景别「{ss}」不在允许值内（{'/'.join(SHOT_SIZES)}）",
            "改用标准景别名", shot=sid, field="shot_size"))
    ang = _norm(obs.get("angle"))
    if ang and ang not in ANGLES:
        fs.append(C.finding(
            "WARN", "C-ENUM-ANGLE",
            f"机位角度「{ang}」不是标准值", "建议改用标准写法（平视/俯拍/仰拍/过肩/斜侧 45°）",
            shot=sid, field="angle"))
    mt = _norm(obs.get("camera_move_type"))
    if mt and mt not in MOVE_TYPES:
        fs.append(C.finding(
            "ERROR", "C-ENUM",
            f"运镜类型「{mt}」不在允许值内（{'/'.join(MOVE_TYPES)}）",
            "改用标准运镜名；拿不准就填「固定」并写入 uncertain",
            shot=sid, field="camera_move_type"))

    # 3) 运镜三参数（本项目铁律）：非固定必填起点/终点/耗时
    if mt and mt != "固定":
        for key in ("camera_move_from", "camera_move_to", "camera_move_dur"):
            v = obs.get(key)
            empty = v is None or (isinstance(v, str) and not v.strip())
            if empty or (key == "camera_move_dur" and _num(v) is None):
                fs.append(C.finding(
                    "ERROR", "C-MOVE-TRIPLE",
                    f"运镜为「{mt}」但 {key} 缺失或非数字",
                    "运镜必须写清起点景别、终点景别、耗时三项；否则模型自己定速度与落点",
                    shot=sid, field=key))
        dur = _num(obs.get("camera_move_dur"))
        if dur is not None and dur > 0:
            lo, hi = TARGETS[target]["dur_range"]
            if sh["dur"] < lo - 0.01 or sh["dur"] > hi + 0.01:
                fs.append(C.finding(
                    "WARN", "C-DUR-RANGE",
                    f"镜长 {sh['dur']:.2f}s 超出 {target} 的 {lo}-{hi}s 档位",
                    f"按 {target} 档位重切或改用更长档；当前值会被平台截断或拒绝",
                    shot=sid))
            if dur > sh["dur"] + 0.05:
                fs.append(C.finding(
                    "ERROR", "C-MOVE-OVERRUN",
                    f"运镜耗时 {dur:.2f}s 超过镜长 {sh['dur']:.2f}s",
                    "运镜不可能在镜头结束后完成，改小耗时", shot=sid))

    # 4) 不确定项与「猜得很像真的」互斥
    unc = obs.get("uncertain")
    if unc is not None and not isinstance(unc, list):
        fs.append(C.finding(
            "ERROR", "C-UNCERTAIN-TYPE", "uncertain 必须是数组",
            "没有不确定项就写 []", shot=sid, field="uncertain"))
    if isinstance(unc, list) and not unc and mt and mt != "固定":
        # 非固定运镜却自称毫无不确定——单帧推运镜本身就有不确定性
        fs.append(C.finding(
            "WARN", "C-UNCERTAIN-SUSPECT",
            "运镜非固定但 uncertain 为空",
            "三帧推理运镜通常有残余不确定；如确实确定可保留空数组",
            shot=sid))

    # 4b) 走秀镜缺步态物理锁（同一个词库；编译会自动补一句，但要让人知道）
    action = _norm(obs.get("subject_action"))
    if any(t in action for t in LP.WALK_TRIGGERS) and             not any(g in action for g in LP.GAIT_WORDS):
        fs.append(C.finding(
            "WARN", "C-GAIT",
            "该镜写了走秀行进，但缺步态物理锁",
            "编译时会自动补「脚跟先落地、左右脚严格交替、始终有一只脚着地」；"
            "建议在 subject_action 里直接写清", shot=sid, field="subject_action"))

    # 5) 空词（复用 lint_prompt 的词库，不另立一套）
    blob = " ".join(_norm(v) for v in obs.values() if isinstance(v, str))
    for w, why in LP.EMPTY_WORDS.items():
        if w in blob.lower() or w in blob:
            fs.append(C.finding(
                "ERROR", "C-EMPTY-WORD", f"空词「{w}」：{why}",
                "改写成看得见的画面描述", shot=sid))

    # 6) 全局画风缺失由 check_spec 统一报一次（逐镜重复只是噪音）。此处只在
    #    已填时校验它是否具备可辨识的层描述——只有名字没有层 = 跨镜必漂。
    if _norm(global_style) and len(_norm(global_style)) < 8:
        fs.append(C.finding(
            "WARN", "C-STYLE-THIN",
            f"全局画风「{_norm(global_style)}」过短，可能只有名字没有层描述",
            "画风须写线条/上色/色板三层，只写名字跨镜必漂", shot=sid))
    return fs


def _num(v):
    try:
        f = float(str(v).strip())
        return f
    except (TypeError, ValueError):
        return None


def check_spec(spec, target):
    """整体校验。返回 findings。"""
    fs = []
    if spec.get("spec") != "rv-spec/1":
        fs.append(C.finding("ERROR", "C-VERSION",
                            f"spec 版本不认识：{spec.get('spec')}",
                            "用 rv_spec.py 重新生成骨架"))
    if target not in TARGETS:
        fs.append(C.finding("ERROR", "C-TARGET",
                            f"目标模型不认识：{target}",
                            f"可选：{'/'.join(TARGETS)}"))
        return fs

    g = spec.get("global") or {}
    style_ok = bool(_norm(g.get("style")))
    # 全局画风缺失是全片一个问题，不是每镜一个问题——只报一次
    if not style_ok:
        fs.append(C.finding(
            "ERROR", "C-NO-STYLE", "spec.global.style 为空",
            "画风须写线条/上色/色板三层；只写「韩漫风」这类名字跨镜必漂"))
    if not _norm(g.get("light_logic")):
        fs.append(C.finding(
            "WARN", "C-NO-LIGHTLOGIC", "spec.global.light_logic 为空",
            "全片光线口径缺失时，跨镜明暗容易跳"))
    if not _norm(g.get("text_policy")):
        fs.append(C.finding(
            "WARN", "C-NO-TEXTPOLICY", "spec.global.text_policy 为空",
            "画面文字政策缺失；本项目惯例是「画面内不出现任何文字」"))

    shots = spec.get("shots") or []
    if not shots:
        fs.append(C.finding("ERROR", "C-NO-SHOTS", "spec 里没有镜头", "重跑 03 段"))
        return fs
    for sh in shots:
        fs.extend(check_shot(sh, target, (_norm(g.get("style")))))

    ids = [s["id"] for s in shots]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        fs.append(C.finding("ERROR", "C-DUP-ID",
                            f"镜头 ID 重复：{', '.join(sorted(dup))}", "重跑 03 段"))

    if spec.get("status") != "FILLED":
        fs.append(C.finding(
            "INFO", "C-STATUS",
            f"spec.status = {spec.get('status')}",
            "填完后改为 FILLED；当前值不影响校验结果"))

    # 反推纪律：不得声称还原原提示词（扫描全 spec 文本）
    blob = str(spec)
    for bad, why in (("原提示词", "反推产物不能声称是源视频的原提示词"),
                     ("原始提示词", "反推产物不能声称是源视频的原提示词"),
                     ("还原原提示", "只能叫「反推生成规格」")):
        if bad in blob:
            fs.append(C.finding(
                "ERROR", "C-NO-CLAIM", f"出现「{bad}」：{why}",
                "改用「反推生成规格 / generation specification」"))
    return fs


def build_positive(sh, spec, target):
    """拼一镜的正向提示词。顺序：主体动作 → 景别角度 → 运镜三参数 →
    光线 → 色调 → 全局画风 → 稳定锁。负向若无独立输入则折进末尾。"""
    obs = sh["observed"]
    g = spec.get("global") or {}
    parts = []
    act = _norm(obs.get("subject_action"))
    if act:
        parts.append(act)
    view = "，".join(x for x in (_norm(obs.get("shot_size")),
                                 _norm(obs.get("angle"))) if x)
    if view:
        parts.append(view)
    mt = _norm(obs.get("camera_move_type"))
    if mt and mt != "固定":
        dur = _num(obs.get("camera_move_dur"))
        seg = f"{mt}，从{_norm(obs.get('camera_move_from'))}到{_norm(obs.get('camera_move_to'))}"
        if dur is not None:
            seg += f"，耗时{dur:g}秒"
        parts.append(f"运镜：{seg}")
    elif mt == "固定":
        parts.append("机位固定")
    if _norm(obs.get("lighting")):
        parts.append(_norm(obs.get("lighting")))
    if _norm(obs.get("color")):
        parts.append(_norm(obs.get("color")))
    if _norm(g.get("style")):
        parts.append(_norm(g.get("style")))
    if _norm(g.get("text_policy")):
        parts.append(_norm(g.get("text_policy")))

    # 走秀镜步态锁（本项目铁律，词库复用 lint_prompt —— 判定标准必须只有一份）
    if any(t in act for t in LP.WALK_TRIGGERS) and             not any(g in act for g in LP.GAIT_WORDS):
        parts.append("步态：脚跟先落地，左右脚严格交替，始终有一只脚着地")

    # 稳定锁：把最常见的三类崩坏压成正向可见描述，不写成「不要…」
    parts.append("人物身份、服装与道具位置全程不变，动作连续无跳变")

    pos = "；".join(p for p in parts if p)
    return pos


def build_negative(sh, target):
    """负向约束。目标不支持独立负向输入时返回 (None, 说明)。"""
    negs = ["画面内文字与字幕", "身份漂移与换脸", "肢体与手指畸变", "闪烁与跳帧"]
    unc = sh["observed"].get("uncertain") or []
    if isinstance(unc, list):
        for u in unc:
            if isinstance(u, str) and "运动" in u:
                negs.append("镜头内画面突然定格")
                break
    if TARGETS[target]["supports_negative"]:
        return "，".join(negs), ""
    return None, (f"{target} 无独立负向词输入，已把稳定锁折进正向可见描述；"
                  "本字段仅供留档，提交时不要粘贴")


def compile_storyboard(spec, target, out):
    """分镜表 markdown。人读用，每镜带证据帧与提示词文件链接。"""
    src = spec["source"]
    g = spec.get("global") or {}
    L = [f"# 反推分镜表 · {src.get('name')}", ""]
    L.append(f"> 本文件是**反推生成规格**，不是源视频的原提示词。")
    L.append(f"> 源文件：`{src.get('path')}`　时长 {src.get('duration')}s　"
             f"{src.get('width')}x{src.get('height')}　{src.get('fps')}fps")
    L.append(f"> sha256：`{src.get('sha256')}`")
    L.append("")
    L.append(f"- 目标模型：{TARGETS[target]['note']}（{target}）")
    L.append(f"- 画幅：{spec['intent'].get('aspect')}")
    L.append(f"- 全局画风：{g.get('style') or '（未填）'}")
    L.append(f"- 光线口径：{g.get('light_logic') or '（未填）'}")
    L.append(f"- 文字政策：{g.get('text_policy') or '（未填）'}")
    if src.get("vfr"):
        L.append("- ⚠ VFR 源：时码与帧号为近似值")
    L.append("")
    L.append("| # | 区间 | 时长 | 景别 | 角度 | 运镜 | 光线 |")
    L.append("|---|---|---|---|---|---|---|")
    for sh in spec["shots"]:
        o = sh["observed"]
        mv = _norm(o.get("camera_move_type")) or "—"
        if mv != "固定" and mv != "—":
            mv += (f"（{_norm(o.get('camera_move_from'))}→"
                   f"{_norm(o.get('camera_move_to'))}，"
                   f"{_num(o.get('camera_move_dur')) or '?'}s）")
        L.append(f"| {sh['id']} | {C.fmt_tc(sh['start'])}→{C.fmt_tc(sh['end'])} "
                 f"| {sh['dur']:.2f}s | {_norm(o.get('shot_size')) or '—'} "
                 f"| {_norm(o.get('angle')) or '—'} | {mv} "
                 f"| {_norm(o.get('lighting')) or '—'} |")
    L.append("")
    L.append("## 逐镜明细")
    for sh in spec["shots"]:
        o = sh["observed"]
        L.append("")
        L.append(f"### {sh['id']}　{C.fmt_tc(sh['start'])} → {C.fmt_tc(sh['end'])}"
                 f"（{sh['dur']:.3f}s）")
        fr = sh.get("evidence_frames") or {}
        if fr:
            L.append("证据帧："
                     + "　".join(f"[{k}]({v})" for k, v in fr.items()))
        L.append("")
        L.append(f"- 动作：{_norm(o.get('subject_action'))}")
        L.append(f"- 色调：{_norm(o.get('color'))}")
        txt = o.get("onscreen_text")
        L.append(f"- 画面内文字：{txt if txt else '无'}")
        unc = o.get("uncertain") or []
        if unc:
            L.append("- **不确定项**（填写者自述）：")
            for u in unc:
                L.append(f"  - {u}")
        else:
            L.append("- 不确定项：无")
        L.append(f"- 提示词：`prompts/{sh['id']}.txt`")
    nd = spec.get("findings_from_pipeline", {}).get("not_done", [])
    if nd:
        L.append("")
        L.append("## 本流程未做的取证")
        for x in nd:
            L.append(f"- **{x['item']}**：{x['why']}")
    L.append("")
    L.append("---")
    L.append(f"由 `tools/rv_compile.py` 生成 · 契约 rv-spec/1 · "
             f"{len(spec['shots'])} 镜")
    return "\n".join(L)


def run(args):
    out = Path(args.out)
    spec_p = out / "spec.json"
    if not spec_p.exists():
        msg = f"缺少 {spec_p}"
        payload = C.result([C.finding(
            "ERROR", "CMP-NO-SPEC", msg,
            "先跑 03 段 rv_spec.py 生成骨架并填完")], {"out": str(out)})
        C.emit(payload, args.json, [msg])
        return C.exit_for(payload)

    spec = C.read_json(spec_p)
    target = args.target_model or (spec.get("intent") or {}).get("target_model") \
        or "seedance2.0"
    findings = check_spec(spec, target)

    errs = [f for f in findings if f["level"] == "ERROR"]
    warns = [f for f in findings if f["level"] == "WARN"]

    lines = [
        f"产物目录: {out}",
        f"目标模型: {TARGETS[target]['note']}（{target}）"
        f"　负向独立输入: {'有' if TARGETS[target]['supports_negative'] else '无'}",
        f"校验: {len(spec.get('shots') or [])} 镜　ERROR {len(errs)}　WARN {len(warns)}",
    ]
    for f in C.sort_findings(findings):
        loc = f" [{f['shot']}]" if f.get("shot") else ""
        lines.append(f"  [{f['level']}] {f['rule']}{loc}: {f['msg']}")
        if f.get("fix"):
            lines.append(f"          → {f['fix']}")

    if errs and args.apply:
        lines.append("")
        lines.append("有 ERROR，拒绝编译——半成品不流到下游。修完再跑 --apply。")

    if args.apply and not errs:
        prompts_dir = out / "prompts"
        prompts_dir.mkdir(parents=True, exist_ok=True)
        for sh in spec["shots"]:
            pos = build_positive(sh, spec, target)
            neg, neg_note = build_negative(sh, target)
            # 超长截断前先报——不静默砍内容
            limit = TARGETS[target]["max_len"]
            if len(pos) > limit:
                findings.append(C.finding(
                    "WARN", "CMP-TRUNC",
                    f"{sh['id']} 提示词 {len(pos)} 字符超过 {target} 上限 {limit}",
                    "精简描述；当前已按上限截断", shot=sh["id"]))
                pos = pos[:limit]
            (prompts_dir / f"{sh['id']}.txt").write_text(pos + "\n", encoding="utf-8")
            C.write_json(prompts_dir / f"{sh['id']}.json", {
                "shot": sh["id"], "start": sh["start"], "end": sh["end"],
                "dur": sh["dur"], "target_model": target,
                "positive": pos,
                "negative": neg,
                "negative_note": neg_note,
                "chars": len(pos),
            })
            sh["prompt"] = {"positive": pos, "negative": neg,
                            "chars": len(pos)}

        sb = out / "storyboard.md"
        sb.write_text(compile_storyboard(spec, target, out), encoding="utf-8")
        C.write_json(out / "reproducibility.json", {
            "contract": "rv-repro/1",
            "source": spec["source"],
            "spec_version": spec.get("spec"),
            "spec_status": spec.get("status"),
            "target_model": target,
            "target_note": TARGETS[target]["note"],
            "aspect": spec["intent"].get("aspect"),
            "shots": len(spec["shots"]),
            "render": "rules-v1（纯规则拼接，无模型参与）",
            "unresolved": sorted({f["msg"] for f in findings
                                  if f["level"] in ("ERROR", "WARN")}),
            "not_done": [x["item"] for x in
                         spec.get("findings_from_pipeline", {}).get("not_done", [])],
            "disclaimer": ("本文件是反推生成规格，不是源视频的原提示词；"
                           "文字提示无法保证逐帧一致。"),
        })
        # 回写 spec，留编译痕迹
        C.write_json(spec_p, spec)
        lines.append("")
        lines.append(f"已写: {sb}")
        lines.append(f"已写: {prompts_dir}\\{'{'}镜头ID{'}'}.txt（{len(spec['shots'])} 条）")
        lines.append(f"已写: {out / 'reproducibility.json'}")
    elif not args.apply:
        lines.append("")
        lines.append("干跑：加 --apply 在无 ERROR 时编译。")

    payload = C.result(findings, {
        "out": str(out), "target_model": target,
        "shots": len(spec.get("shots") or []),
        "errors": len(errs), "warnings": len(warns),
        "compiled": bool(args.apply and not errs),
    })
    C.emit(payload, args.json, lines)
    return C.exit_for(payload)


# ---------------- selftest ----------------

def _good_spec(n=2, dur=5.0):
    """造合格 spec。默认镜长 5.0s——对齐本项目 5 秒档与 seedance2.0 的 4-15s，
    用 1s 镜当样例会让档位检查一直响，测不出真问题。"""
    shots = []
    for i in range(n):
        shots.append({
            "id": f"S{i + 1:03d}", "start": round(i * dur, 3),
            "end": round((i + 1) * dur, 3),
            "dur": dur, "native_cut": True,
            "evidence_frames": {"first": f"frames/S{i + 1:03d}_first.jpg"},
            "observed": {
                "shot_size": "中景", "angle": "平视",
                "subject_action": "穿米白针织衫的女性沿中轴向前走三步后停稳",
                "camera_move_type": "推近", "camera_move_from": "中景",
                "camera_move_to": "近景", "camera_move_dur": 3.0,
                "lighting": "右前方 45° 柔光箱打亮面部，背景压暗",
                "color": "低饱和中性色，肤色偏暖",
                "onscreen_text": None,
                "uncertain": ["仅凭三帧无法排除缓慢运镜"],
            },
            "notes": "", "prompt": {"positive": None, "negative": None},
        })
    return {
        "spec": "rv-spec/1", "status": "FILLED",
        "source": {"name": "t.mp4", "path": "t.mp4",
                   "duration": round(n * dur, 3),
                   "width": 320, "height": 240, "fps": 25.0, "vfr": False,
                   "sha256": "0" * 64},
        "intent": {"task_mode": "recreate", "target_model": "seedance2.0",
                   "aspect": "9:16", "fps_note": ""},
        "global": {"style": "平涂上色，冷灰主色，无描边",
                   "palette": "灰蓝", "light_logic": "单一主光，右前方 45°",
                   "text_policy": "画面内不出现任何文字"},
        "shots": shots,
        "findings_from_pipeline": {"split": [], "evidence": [],
                                   "not_done": [{"item": "语音转写", "why": "无引擎"}]},
    }


def selftest():
    import tempfile
    import shutil as sh
    tmp = Path(tempfile.mkdtemp(prefix="rv_cmp_st_"))
    try:
        from types import SimpleNamespace
        import io
        import contextlib

        def go(spec, apply=False, target="seedance2.0"):
            C.write_json(tmp / "spec.json", spec)
            a = SimpleNamespace(out=str(tmp), apply=apply, json=True,
                                target_model=target)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = run(a)
            import json as js
            return rc, js.loads(buf.getvalue())

        # 用例 1：合格 spec 通过校验，且不编译（干跑）
        spec = _good_spec()
        rc, p = go(spec, apply=False)
        assert p["ok"] and rc == 0, f"合格 spec 应通过，实得 {p['findings']}"
        assert not (tmp / "storyboard.md").exists(), "干跑不应写文件"
        print("用例1 PASS  合格 spec 通过，干跑不落文件")

        # 用例 2：运镜三参数缺一 → ERROR，且 --apply 拒绝编译
        bad = _good_spec()
        bad["shots"][0]["observed"]["camera_move_dur"] = None
        rc, p = go(bad, apply=True)
        assert not p["ok"], "缺运镜耗时应该不通过"
        assert any(f["rule"] == "C-MOVE-TRIPLE" for f in p["findings"]), \
            f"应报 C-MOVE-TRIPLE，实得 {[f['rule'] for f in p['findings']]}"
        assert not (tmp / "storyboard.md").exists(), "有 ERROR 时不应编译"
        print("用例2 PASS  运镜三参数缺失 → ERROR 并拒绝编译")

        # 用例 3：空词 → ERROR（复用 lint_prompt 词库）
        bad2 = _good_spec()
        bad2["shots"][0]["observed"]["subject_action"] = "身穿高级感针织衫的女性走来"
        _, p = go(bad2)
        assert any(f["rule"] == "C-EMPTY-WORD" for f in p["findings"]), \
            f"空词应被判，实得 {[f['rule'] for f in p['findings']]}"
        print("用例3 PASS  空词判 ERROR（复用 lint_prompt 词库）")

        # 用例 4：Seedance 负向折进正向，negative 为 None 且有说明
        spec = _good_spec()
        rc, p = go(spec, apply=True, target="seedance2.0")
        assert p["ok"] and (tmp / "storyboard.md").exists(), "应编译成功"
        import json as js
        j0 = js.loads((tmp / "prompts" / "S001.json").read_text(encoding="utf-8"))
        assert j0["negative"] is None, "Seedance 不应有独立负向字段内容"
        assert "无独立负向词输入" in j0["negative_note"], "缺负向折进说明"
        txt = (tmp / "prompts" / "S001.txt").read_text(encoding="utf-8")
        assert "身份" in txt and "全程不变" in txt, "正向未含稳定锁"
        assert "耗时3秒" in txt, f"运镜三参数未进提示词：{txt[:120]}"
        print("用例4 PASS  Seedance 负向折进正向，三参数入词")

        # 用例 5：generic 有独立负向
        spec = _good_spec()
        _, p = go(spec, apply=True, target="generic")
        j0 = js.loads((tmp / "prompts" / "S001.json").read_text(encoding="utf-8"))
        assert j0["negative"], "generic 应有独立负向内容"
        assert j0["negative_note"] == "", "generic 不应有折进说明"
        print("用例5 PASS  generic 独立负向词")

        # 用例 6：声称「原提示词」→ ERROR
        bad3 = _good_spec()
        bad3["global"]["style"] = "这是原提示词"
        _, p = go(bad3)
        assert any(f["rule"] == "C-NO-CLAIM" for f in p["findings"]), \
            "声称原提示词应被拦"
        print("用例6 PASS  禁止声称「原提示词」")

        # 用例 7：全局画风缺失 → ERROR
        bad4 = _good_spec()
        bad4["global"]["style"] = ""
        _, p = go(bad4)
        assert any(f["rule"] == "C-NO-STYLE" for f in p["findings"]), "缺画风应报"
        print("用例7 PASS  缺全局画风报 ERROR")

        # 用例 8：运镜耗时超过镜长 → ERROR
        bad5 = _good_spec()
        bad5["shots"][0]["observed"]["camera_move_dur"] = 6.0
        _, p = go(bad5)
        assert any(f["rule"] == "C-MOVE-OVERRUN" for f in p["findings"]), \
            "运镜耗时超镜长应报"
        print("用例8 PASS  运镜耗时超镜长报 ERROR")

        # 用例 9：走秀镜自动补步态锁
        walk = _good_spec()
        walk["shots"][0]["observed"]["subject_action"] = "模特沿 T 台向前行进三步"
        done_w = tmp / "walk"
        done_w.mkdir()
        C.write_json(done_w / "spec.json", walk)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            run(SimpleNamespace(out=str(done_w), apply=True, json=True,
                                target_model="seedance2.0"))
        wtxt = (done_w / "prompts" / "S001.txt").read_text(encoding="utf-8")
        assert "脚跟先落地" in wtxt and "一只脚着地" in wtxt,             f"走秀镜未补步态锁：{wtxt[:160]}"
        jw = js.loads(buf.getvalue())
        assert any(f["rule"] == "C-GAIT" for f in jw["findings"]),             "走秀镜缺步态锁应报 WARN"
        print("用例9 PASS  走秀镜自动补步态锁并报 WARN")

        # 用例 10：产物齐 + reproducibility 含免责声明
        done = tmp / "done"
        done.mkdir()
        C.write_json(done / "spec.json", _good_spec())
        a = SimpleNamespace(out=str(done), apply=True, json=True,
                            target_model="seedance2.0")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = run(a)
        assert rc == 0, f"应成功，实得 {rc}"
        for rel in ("storyboard.md", "reproducibility.json",
                    "prompts/S001.txt", "prompts/S002.json"):
            assert (done / rel).exists(), f"缺产物 {rel}"
        repro = js.loads((done / "reproducibility.json").read_text(encoding="utf-8"))
        assert "不是源视频的原提示词" in repro["disclaimer"], "缺免责声明"
        assert repro["spec_status"] == "FILLED", "复现档未记 spec 状态"
        sb = (done / "storyboard.md").read_text(encoding="utf-8")
        assert "反推生成规格" in sb and "不是源视频的原提示词" in sb, "分镜表缺声明"
        print("用例10 PASS  产物齐，免责声明与复现信息到位")

        print("selftest PASS（10 用例）")
        return 0
    finally:
        sh.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="04 段 · 校验 spec 并编译分镜表与提示词")
    ap.add_argument("out", nargs="?", help="产物目录")
    ap.add_argument("--check", action="store_true", help="只校验（默认行为）")
    ap.add_argument("--apply", action="store_true", help="校验通过则编译")
    ap.add_argument("--target-model", default=None,
                    help="覆盖 spec 里的目标模型：seedance2.0|seedance2.5|generic")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    C.utf8_stdout()
    if args.selftest:
        sys.exit(selftest())
    if not args.out:
        ap.print_help()
        sys.exit(C.EXIT_USAGE)
    sys.exit(run(args))


if __name__ == "__main__":
    main()
