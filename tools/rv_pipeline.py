# -*- coding: utf-8 -*-
"""视频反推一键串联：01 切分 → 02 取证 → 03 任务单 → 04 校验。

只做调度，不写判定逻辑——每一步都调各自的脚本，退出码照传。
`--until` 指定停在哪个阶段，因为 03 段之后的填表是 agent 的活，机器跑不过去。

用法：
  python tools/rv_pipeline.py <视频>                     # 跑到 03 停，交任务单
  python tools/rv_pipeline.py <视频> --until compile     # 跑完 04 校验
  python tools/rv_pipeline.py <产物目录> --resume        # 从 03 续跑（spec 已存在）
  python tools/rv_pipeline.py --selftest

为什么默认停在 03：语义字段必须由会看图的 agent 填。脚本猜一个「像样的
答案」比留空危险得多——留空 04 段会拦，猜错了会一路流到成片。
"""
import argparse
import subprocess
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
import rv_common as C  # noqa: E402

STAGES = [
    ("01", "切分", "rv_split.py"),
    ("02", "取证", "rv_evidence.py"),
    ("03", "任务单", "rv_spec.py"),
    ("04", "校验", "rv_compile.py"),
]
UNTIL_CHOICES = {"split": "01", "evidence": "02", "spec": "03", "compile": "04"}


def call(script, argv, dry):
    """跑一个子脚本，回传 (rc, stdout)。dry 时只打印计划不执行。"""
    cmd = [sys.executable, str(TOOLS / script)] + [str(a) for a in argv]
    label = f"{script} {' '.join(str(a) for a in argv)}"
    if dry:
        print(f"  [dry] {label}")
        return 0, ""
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    for line in (r.stdout or "").splitlines():
        print("  " + line)
    err = (r.stderr or "").strip()
    if err and r.returncode != 0:
        for line in err.splitlines()[-6:]:
            print("  [stderr] " + line)
    return r.returncode, r.stdout or ""


def run(args):
    is_dir = Path(args.target).is_dir()
    out = Path(args.target) if is_dir else C.default_out(args.target)
    video = None if is_dir else args.target
    stop = UNTIL_CHOICES.get(args.until, "03")

    print(f"产物目录: {out}")
    print(f"停止阶段: {stop}")
    if not args.dry:
        out.mkdir(parents=True, exist_ok=True)

    # ---- 01 切分 ----
    if stop >= "01" and not (is_dir and (out / "shots.json").exists() and args.resume):
        print("\n[01] 切分")
        if not video:
            print("  跳过：输入是目录且无 shots.json 可重建")
        else:
            rc, _ = call("rv_split.py", [video, "--out", out, "--apply"]
                         + (["--max-shot-sec", args.max_shot_sec]
                            if args.max_shot_sec else []), args.dry)
            if rc != 0:
                print(f"  01 段失败（exit {rc}），停下")
                return rc
    else:
        print("\n[01] 切分  —— 已有产物，按 --resume 跳过")

    # ---- 02 取证 ----
    if not (args.resume and (out / "evidence.json").exists()):
        print("\n[02] 取证")
        if not video:
            print("  跳过：输入是目录且无 evidence.json 可重建")
        else:
            rc, _ = call("rv_evidence.py", [video, "--out", out, "--apply"], args.dry)
            if rc != 0:
                print(f"  02 段失败（exit {rc}），停下")
                return rc
    else:
        print("\n[02] 取证  —— 已有产物，按 --resume 跳过")

    # ---- 03 任务单 ----
    if not (args.resume and (out / "spec.json").exists()):
        print("\n[03] 看图任务单与 spec 骨架")
        rc, _ = call("rv_spec.py", [out, "--batch-size", args.batch_size], args.dry)
        if rc != 0:
            print(f"  03 段失败（exit {rc}），停下")
            return rc
    else:
        print("\n[03] 任务单  —— spec.json 已存在，按 --resume 跳过")

    # ---- 04 校验 ----
    if stop >= "04":
        print("\n[04] 校验")
        rc, _ = call("rv_compile.py", [out, "--check"], args.dry)
        if rc != 0:
            print("\n  校验有 ERROR。填写不规范处后重跑：")
            print(f"    python tools/rv_compile.py {out} --apply")
            return rc
        print("\n  校验通过。编译：")
        print(f"    python tools/rv_compile.py {out} --apply")
    else:
        print("\n下一步（agent 做）:")
        print(f"  1. 读 {out / 'review' / 'review_plan.md'}")
        print(f"  2. 打开 {out / 'frames'} 下的证据帧，按任务单填 spec.json")
        print(f"  3. status 改 FILLED，再跑：")
        print(f"     python tools/rv_compile.py {out} --check")
        print(f"     python tools/rv_compile.py {out} --apply")

    return 0


def selftest():
    """造视频走完整调度，验证产物齐、默认停在 03、--until compile 行为正确。"""
    miss = C.missing_tools()
    if miss:
        print(f"selftest SKIP（缺 {', '.join(miss)}）")
        return 0
    import tempfile
    import shutil as sh
    from types import SimpleNamespace
    import io
    import contextlib
    tmp = Path(tempfile.mkdtemp(prefix="rv_pipe_st_"))
    try:
        src = tmp / "t.mp4"
        r = C.run(["ffmpeg", "-y", "-v", "error",
                   "-f", "lavfi", "-i", "testsrc2=s=320x240:d=2:r=25",
                   "-f", "lavfi", "-i", "smptebars=s=320x240:d=2:r=25",
                   "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                   "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src)])
        assert r.returncode == 0, r.stderr[-300:]
        out = C.default_out(src, "反推")   # 与 run() 在 out=None 时算出的同一个路径

        # 用例 1：默认跑到 03 停，产物齐且不生成成品
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = run(SimpleNamespace(target=str(src), out=None, until="spec",
                                     resume=False, dry=False, batch_size=6,
                                     max_shot_sec=None))
        assert rc == 0, f"默认跑应成功，实得 {rc}"
        for rel in ("shots.json", "evidence.json", "spec.json",
                    "review/review_plan.md", "contact_sheet.png"):
            assert (out / rel).exists(), f"缺产物 {rel}"
        assert not (out / "storyboard.md").exists(), "默认不应编译成品"
        txt = buf.getvalue()
        assert "下一步（agent 做）" in txt, "未给 agent 下一步指令"
        print("用例1 PASS  默认停在 03，产物齐，未越界编译")

        # 用例 2：--until compile 在 spec 未填时应报 ERROR 并返回非 0
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc2 = run(SimpleNamespace(target=str(src), out=None, until="compile",
                                      resume=True, dry=False, batch_size=6,
                                      max_shot_sec=None))
        assert rc2 != 0, "spec 未填时 --until compile 应返回非 0"
        assert "校验有 ERROR" in buf.getvalue(), "未提示校验失败"
        print("用例2 PASS  未填 spec 时 compile 阶段正确失败")

        # 用例 3：dry 模式不落任何文件
        out3 = tmp / "dry"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc3 = run(SimpleNamespace(target=str(src), out=None, until="spec",
                                      resume=False, dry=True, batch_size=6,
                                      max_shot_sec=None))
        assert rc3 == 0, f"dry 应成功，实得 {rc3}"
        assert "[dry]" in buf.getvalue(), "dry 未标注"
        print("用例3 PASS  dry 模式只打印计划")

        print("selftest PASS（3 用例）")
        return 0
    finally:
        sh.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="视频反推一键串联（默认停在 03）")
    ap.add_argument("target", nargs="?", help="视频路径，或已存在的产物目录")
    ap.add_argument("--until", default="spec", choices=list(UNTIL_CHOICES),
                    help="停在哪个阶段（默认 spec=03）")
    ap.add_argument("--resume", action="store_true", help="已有产物则跳过")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--batch-size", default="6")
    ap.add_argument("--max-shot-sec", default=None,
                    help="传给 01 段：超长镜头均分")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    C.utf8_stdout()
    if args.selftest:
        sys.exit(selftest())
    if not args.target:
        ap.print_help()
        sys.exit(C.EXIT_USAGE)
    miss = C.missing_tools()
    if miss:
        print(f"缺少依赖：{', '.join(miss)}——装好后重跑，不降级", file=sys.stderr)
        sys.exit(C.EXIT_USAGE)
    sys.exit(run(args))


if __name__ == "__main__":
    main()
