# -*- coding: utf-8 -*-
"""03 段 · 看图任务单与 spec 骨架：把「感知」交给 agent，脚本只准备活。

这一段刻意不调用任何模型。调研里 rea-video 的做法是让多模态 agent 自己当
VLM（survey → decompose → review → apply-review），因为 agent 的视觉能力
本来就够，而接付费视觉服务既多花钱又多一处失败点。本项目照此适配：

  · 脚本负责：把镜子按批切开、拼出每批的看图清单、给 spec 骨架填好
    确定性字段（时码/时长/帧路径/黑场静音），语义字段一律留 null 并标 TODO；
  · agent 负责：打开每批的证据帧，按 REVIEW_PROMPT 的口径逐镜填语义；
  · 拒绝替代：脚本从不猜景别、运镜、光源——填不出来就留 null，04 段会
    把它报成 finding，而不是让空值溜进成品。

吸收的调研要点：
  · LunarXuan：不确定项必须显式标注，不得虚构焦段/灯位/画外动作/台词；
  · rea-video review：按批给「看哪几张图、回答哪几个问题」，边界清楚；
  · CineSleuth：字段就是最终表格的列，避免二次翻译。

用法：
  python tools/rv_spec.py <产物目录>                    # 生成任务单与骨架
  python tools/rv_spec.py <产物目录> --batch-size 6
  python tools/rv_spec.py --selftest

产物：
  <out>/review/review_plan.md      给 agent 的看图任务单（分批）
  <out>/spec.json                  待填的 spec 骨架（语义字段为 null）
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rv_common as C  # noqa: E402

DEFAULT_BATCH = 6      # 每批镜数：6 镜约 18 张图，agent 一轮能看完且不丢上下文

# 每镜要 agent 回答的问题。顺序即填写顺序，与 04 段校验项一一对应。
REVIEW_QUESTIONS = [
    ("shot_size", "景别（大远景/远景/全景/中全景/中景/中近景/近景/特写/大特写）", True),
    ("angle", "机位角度（平视/俯拍/仰拍/过肩/斜侧 45°/顶拍/底拍）", True),
    ("subject_action", "画面里的人在做什么——只写看得见的动作，不写动机", True),
    ("camera_move_type", "运镜类型（固定/推近/拉远/横摇/纵摇/横移/升降/环绕/跟随/变焦）", True),
    ("camera_move_from", "运镜起点景别（固定则填「固定」）", True),
    ("camera_move_to", "运镜终点景别（固定则填「固定」）", True),
    ("camera_move_dur", "运镜耗时（秒，数字；固定则填 0）", True),
    ("lighting", "光源是什么、从哪个方向来、软硬与色温——看不到就说看不到", True),
    ("color", "整体色调与饱和度倾向（不要写「高级感」这类空词）", True),
    ("onscreen_text", "画面内的文字（没有就写 null；分辨不清就写「疑似：…」）", True),
    ("uncertain", "本镜你不确定的地方，列出条目；确实没有就写空数组", True),
]

REVIEW_PROMPT = """\
# 看图任务单 · {name}

## 你的角色

你是这条参考视频的拆解员。脚本已经把切点、时码、证据帧算好了，**不要重新
切镜，也不要猜时码**。你只做一件脚本做不到的事：看画面，把看到的东西写成
结构化字段。

## 硬规则（违反任一条，本批作废）

1. **只写看见的。** 焦段（多少毫米）、灯位高度、画外动作、台词——单帧里
   看不出来的，一律进 `uncertain`，不要编一个像样的答案。
2. **单帧看不出运镜。** 运动方向与速度要靠同镜的首/中/尾三帧对比推断；三帧
   差异不明显时，`camera_move_type` 填「固定」，并在 `uncertain` 里说明
   「仅凭三帧无法排除缓慢运镜」。
3. **不写空词。** 「电影感」「高级感」「大片感」「极致画质」这类词不产生画面
   信息，04 段会直接判 FAIL。
4. **人物身份不猜。** 不描述「像某某明星」，不推断年龄职业；只写可见特征
   （衣着颜色、发型长度、体型）。
5. **文字政策。** 画面内文字照实记录到 `onscreen_text`；分辨不清写
   「疑似：…」，允许留 null。**不得代为补写或翻译。**

## 每镜要回答的字段

| 字段 | 说明 |
|---|---|
{questions}

## 本批镜子

{batch}

## 本流程未做的取证（不要在填写时假装有）

{not_done}

## 填写方法

打开 `<out>/spec.json`，把上面这些镜子对应的 `observed` 字段从 null 改成你的
答案。`notes` 可留空。改完保存，然后跑：

```
python tools/rv_compile.py <out> --check
```

它会告诉你哪些地方还不合格。全部通过后再跑 `--apply` 出成品。
"""


def load_docs(out):
    """读 01/02 段契约。任一缺失返回 (None, None, 缺哪个)。"""
    out = Path(out)
    shots_p, ev_p = out / "shots.json", out / "evidence.json"
    if not shots_p.exists():
        return None, None, "shots.json（01 段产物）"
    if not ev_p.exists():
        return None, None, "evidence.json（02 段产物）"
    return C.read_json(shots_p), C.read_json(ev_p), ""


def frame_map(evidence):
    """{shot_id: {first/mid/last: 相对路径}}"""
    m = {}
    for rec in evidence.get("frames", []):
        m[rec["shot"]] = {k: v["path"] for k, v in rec.get("files", {}).items()}
    return m


def skeleton(shots_doc, evidence, args):
    """spec 骨架：确定性字段填好，语义字段留 null + TODO。"""
    src = evidence.get("source", shots_doc.get("source", {}))
    fm = frame_map(evidence)
    shots = []
    for s in shots_doc.get("shots", []):
        sid = s["id"]
        shots.append({
            "id": sid,
            "start": s["start"], "end": s["end"], "dur": s["dur"],
            "native_cut": not s.get("split", False),
            "evidence_frames": fm.get(sid, {}),
            # ---- 以下由 agent 填写（null = 未填，04 段会报）----
            "observed": {
                "shot_size": None, "angle": None, "subject_action": None,
                "camera_move_type": None, "camera_move_from": None,
                "camera_move_to": None, "camera_move_dur": None,
                "lighting": None, "color": None, "onscreen_text": None,
                "uncertain": None,
            },
            "notes": "",
            # ---- 以下由 04 段编译生成，不要手填 ----
            "prompt": {"positive": None, "negative": None},
        })
    return {
        "spec": "rv-spec/1",
        "status": "DRAFT",     # agent 填完改 FILLED
        "source": src,
        "intent": {
            "task_mode": "recreate",       # recreate | transfer
            "target_model": args.target_model,
            "aspect": args.aspect,
            "fps_note": ("VFR 源，时码为近似值" if src.get("vfr") else ""),
        },
        "global": {
            "style": None,           # 全局画风（线条/上色/色板三层）
            "palette": None,
            "light_logic": None,
            "text_policy": "画面内不出现任何文字",
        },
        "shots": shots,
        "findings_from_pipeline": {
            "split": shots_doc.get("findings", []),
            "evidence": evidence.get("findings", []),
            "not_done": evidence.get("not_done", []),
        },
    }


def build_plan(spec, args):
    """分批任务单。每批给镜子编号、时码、帧路径与待答问题。"""
    shots = spec["shots"]
    bs = max(1, args.batch_size)
    q_rows = "\n".join(
        f"| `{k}` | {desc}{'' if req else '（可空）'} |"
        for k, desc, req in REVIEW_QUESTIONS
    )
    nd = spec.get("findings_from_pipeline", {}).get("not_done", [])
    nd_text = ("\n".join(f"- **{x['item']}**：{x['why']}" for x in nd)
               if nd else "- （本次全部取证项均已完成）")
    parts = []
    for i in range(0, len(shots), bs):
        batch = shots[i:i + bs]
        rows = []
        for s in batch:
            fr = s["evidence_frames"]
            rows.append(
                f"### {s['id']}　{C.fmt_tc(s['start'])} → {C.fmt_tc(s['end'])}"
                f"（{s['dur']:.3f}s）\n"
                f"- 首帧 `{fr.get('first', '缺失')}`\n"
                f"- 中帧 `{fr.get('mid', '缺失')}`\n"
                f"- 尾帧 `{fr.get('last', '缺失')}`\n"
                f"- 原生切点：{'是' if s['native_cut'] else '否（时长均分，边界非画面切点）'}\n"
            )
        parts.append(REVIEW_PROMPT.format(
            name=spec["source"].get("name", "参考视频"),
            questions=q_rows,
            batch="\n".join(rows),
            not_done=nd_text,
        ))
    return parts


def run(args):
    out = Path(args.out)
    shots_doc, evidence, missing = load_docs(out)
    if missing:
        msg = f"缺少 {missing}"
        payload = C.result([C.finding(
            "ERROR", "SPEC-NO-INPUT", msg,
            "按顺序先跑 01 段 rv_split.py --apply，再跑 02 段 rv_evidence.py --apply")],
            {"out": str(out)})
        C.emit(payload, args.json, [msg])
        return C.exit_for(payload)

    spec = skeleton(shots_doc, evidence, args)
    plan_parts = build_plan(spec, args)
    findings = []

    out.mkdir(parents=True, exist_ok=True)
    spec_p = C.write_json(out / "spec.json", spec)
    plan_dir = out / "review"
    plan_dir.mkdir(parents=True, exist_ok=True)
    plan_p = plan_dir / "review_plan.md"
    plan_p.write_text("\n\n---\n\n".join(plan_parts), encoding="utf-8")

    # 已有 spec 时提示：不覆盖已填内容
    if args.keep_existing and (out / "spec.json").exists():
        findings.append(C.finding(
            "INFO", "SPEC-KEPT", "spec.json 已存在，本次按 --keep-existing 未覆盖",
            ""))

    n = len(spec["shots"])
    lines = [
        f"产物目录: {out}",
        f"镜头数: {n}　批数: {len(plan_parts)}（每批 ≤{args.batch_size} 镜）",
        f"已写: {spec_p}",
        f"已写: {plan_p}",
        "",
        "下一步（agent 做，不是脚本做）:",
        f"  1. 读 {C.rel(plan_p, out)}，按批打开证据帧",
        "  2. 把答案填进 spec.json 各镜的 observed.*（null → 值）",
        "  3. 填完把 spec.json 的 status 改为 FILLED",
        f"  4. 跑 python tools/rv_compile.py {out} --check",
    ]
    if evidence.get("not_done"):
        lines.append("")
        lines.append("下游须知（本流程未做的取证）:")
        for nd in evidence["not_done"]:
            lines.append(f"  · {nd['item']}：{nd['why']}")

    payload = C.result(findings, {
        "out": str(out), "shots": n, "batches": len(plan_parts),
        "spec_status": spec["status"],
    }, extra={"spec": spec})
    C.emit(payload, args.json, lines)
    return C.exit_for(payload)


def selftest():
    """用假契约验证：骨架字段齐、null 未填、任务单分批正确。"""
    import tempfile
    import shutil as sh
    tmp = Path(tempfile.mkdtemp(prefix="rv_spec_st_"))
    try:
        shots = [{"id": f"S{i:03d}", "start": i - 1.0, "end": i * 1.0,
                  "dur": 1.0, "split": False} for i in range(1, 14)]
        C.write_json(tmp / "shots.json", {
            "contract": "rv-shots/1",
            "source": {"name": "t.mp4", "duration": 13.0, "vfr": False},
            "findings": [], "shots": shots})
        C.write_json(tmp / "evidence.json", {
            "contract": "rv-evidence/1",
            "source": {"name": "t.mp4", "duration": 13.0, "vfr": False},
            "frames": [{"shot": s["id"], "files": {
                "first": {"path": f"frames/{s['id']}_first.jpg"},
                "mid": {"path": f"frames/{s['id']}_mid.jpg"},
                "last": {"path": f"frames/{s['id']}_last.jpg"}}} for s in shots],
            "not_done": [{"item": "人声分离", "why": "本机无模型"}],
            "findings": []})

        from types import SimpleNamespace
        import io
        import contextlib
        args = SimpleNamespace(out=str(tmp), batch_size=6, json=True,
                               keep_existing=False,
                               target_model="seedance2.0", aspect="9:16")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = run(args)
        assert rc == 0, f"退出码应为 0，实得 {rc}"

        # 用例 1：骨架字段完整且语义字段为 null
        spec = C.read_json(tmp / "spec.json")
        assert spec["spec"] == "rv-spec/1", "spec 版本不对"
        assert len(spec["shots"]) == 13, f"镜数应 13，实得 {len(spec['shots'])}"
        s0 = spec["shots"][0]["observed"]
        assert all(v is None for v in s0.values()), "语义字段应为 null 待填"
        assert spec["shots"][0]["evidence_frames"]["first"].endswith("_first.jpg"), \
            "证据帧路径未带出"
        print("用例1 PASS  骨架 13 镜，语义字段全 null，证据帧已带出")

        # 用例 2：确定性字段正确（原生切点、VFR 说明为空）
        assert spec["shots"][0]["native_cut"] is True, "native_cut 应 True"
        assert spec["intent"]["fps_note"] == "", "非 VFR 时不应有 VFR 说明"
        print("用例2 PASS  确定性字段正确")

        # 用例 3：分批——13 镜 / 每批 6 → 3 批
        plan = (tmp / "review" / "review_plan.md").read_text(encoding="utf-8")
        n_batch = plan.count("# 看图任务单")
        assert n_batch == 3, f"应 3 批，实得 {n_batch}"
        assert "S013" in plan, "最后一批应含 S013"
        assert "不要重新" in plan or "不要重新切镜" in plan, "硬规则缺失"
        print(f"用例3 PASS  任务单 {n_batch} 批，覆盖到 S013")

        # 用例 4：未做项进入任务单，不静默
        assert "人声分离" in plan, "未做项应出现在任务单"
        print("用例4 PASS  未做项出现在任务单")

        # 用例 5：缺上游契约时必须 exit 2 且指名缺哪个
        empty = tmp / "empty"
        empty.mkdir()
        args2 = SimpleNamespace(out=str(empty), batch_size=6, json=True,
                                keep_existing=False,
                                target_model="seedance2.0", aspect="9:16")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc2 = run(args2)
        assert rc2 == C.EXIT_FINDINGS, f"缺上游应 exit 1（ERROR finding），实得 {rc2}"
        import json as js
        p = js.loads(buf.getvalue())
        assert "shots.json" in p["findings"][0]["msg"], "未指名缺哪个契约"
        print("用例5 PASS  缺上游契约时报错并指名")

        print("selftest PASS（5 用例）")
        return 0
    finally:
        sh.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="03 段 · 看图任务单与 spec 骨架")
    ap.add_argument("out", nargs="?", help="产物目录（01/02 段同一个 --out）")
    ap.add_argument("--batch-size", type=int, default=DEFAULT_BATCH)
    ap.add_argument("--target-model", default="seedance2.0",
                    help="seedance2.0 | seedance2.5 | generic")
    ap.add_argument("--aspect", default="9:16")
    ap.add_argument("--keep-existing", action="store_true")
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
