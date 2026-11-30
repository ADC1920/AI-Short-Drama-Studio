# -*- coding: utf-8 -*-
"""03 段 · 提示词机检：结构、绑定与禁用串，errors 0 才允许提交。

这是老复刻包 validate_prompts.py 的通用化版本。关键差异：老脚本把
「当前参考图长什么样」硬编码成 CURRENT_REFERENCE_CHECKS（深蓝渐变鲸鱼尾、
红棕双马尾 QZZ……），换一套参考图就得改代码。现在外貌特征从
replica.json 的 backend.roles 读，没有配置就不查外貌——明确跳过，不假装查过。

查什么（分三级）：
  ERROR 阻断提交：六段缺失或顺序错、<Picture N> 绑定错、出现角色文件名、
                  结构前缀缺失、TODO 未填、需要生成却没提示词
  WARN  不阻断：外貌特征未配置、TEXT_POLICY 缺失、时间戳数量为 0
  INFO  仅提示：跳过的段、用原片的段

用法：
  python tools/rc_check.py <项目目录>
  python tools/rc_check.py <项目目录> --json
  python tools/rc_check.py <项目目录> --only 003 004
  python tools/rc_check.py --selftest

退出码：0=无 ERROR, 1=有 ERROR, 2=用法/配置错误。
"""
import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rc_common as RC          # noqa: E402

SECTIONS = ["subject_definitions:", "summary:", "retention_analysis:",
            "detailed_description:", "overall_soundscape:", "non_diegetic_music:"]
SUMMARY_PREFIX = "[video editing + reference generation]"
TARGET_LINE = "The target video is an edited version of <Video 1>."
TS_RE = re.compile(r"\b\d{2}:\d{2}\.\d{3}\b")
PLACEHOLDER_RE = re.compile(r"\bTODO\b")


def finding(level, rule, seg, msg, fix=""):
    return {"level": level, "rule": rule, "file": f"提示词/{seg}.txt"
            if seg else "", "line": 0, "msg": msg, "fix": fix, "shot": seg}


def subject_blocks(text):
    """{subject_num: block_text}，只取 subject_definitions 段内的。"""
    start = text.find("subject_definitions:")
    end = text.find("summary:")
    if start < 0 or end < 0 or end <= start:
        return {}
    section = text[start:end]
    blocks = {}
    for m in re.finditer(r"(?ms)^<Subject (\d+)>.*?(?=^<Subject \d+>|^<Video \d+>|\Z)",
                         section):
        blocks[m.group(1)] = m.group(0)
    return blocks


def role_checks(cfg):
    """从配置读每个角色的外貌校验项。返回 {角色: {required, forbidden, label}}。

    没配置的角色不返回——调用方据此报 WARN「外貌未配置」而不是假装通过。
    """
    roles_cfg = (cfg.get("backend") or {}).get("roles") or {}
    out = {}
    for role, spec in roles_cfg.items():
        if not isinstance(spec, dict):
            continue
        req = spec.get("required") or []
        forb = spec.get("forbidden") or []
        if req or forb:
            out[role] = {
                "label": spec.get("label") or role,
                "required": [(str(x), [str(x).lower()]) for x in req],
                "forbidden": [(str(x), [str(x).lower()]) for x in forb],
            }
    return out


def check_appearance(seg_id, text, roles, checks, findings):
    """核对 Subject 定义里是否写出了该角色的身份特征、是否混入禁用特征。"""
    blocks = subject_blocks(text)
    for i, role in enumerate(roles, 1):
        spec = checks.get(role)
        if spec is None:
            findings.append(finding(
                "WARN", "R10", seg_id,
                f"角色 {role} 的外貌特征未在 replica.json 配置，无法核对身份一致性",
                "在 backend.roles.<角色> 写 required/forbidden 特征后重跑"))
            continue
        block = blocks.get(str(i))
        if block is None:
            continue          # 缺 Subject 定义由 R03 单独报，这里不重复
        low = block.lower()
        # 否定句不算混入：「never cel-shaded」不应被判成用了赛璐璐
        neg = re.sub(r"\b(?:never|not|no|without)\s+\w+(?:-\w+)*\s*\w*", " ", low)
        missing = [lab for lab, alts in spec["required"]
                   if not any(a in low for a in alts)]
        if missing:
            findings.append(finding(
                "ERROR", "R10", seg_id,
                f"Subject {i}（{spec['label']}）缺身份特征：" + ", ".join(missing),
                "按参考图把这些可见特征写进 Subject 定义"))
        mixed = [lab for lab, alts in spec["forbidden"]
                 if any(a in neg for a in alts)]
        if mixed:
            findings.append(finding(
                "ERROR", "R11", seg_id,
                f"Subject {i}（{spec['label']}）混入其他身份特征：" + ", ".join(mixed),
                "删掉这些词，只按当前参考图写"))


def check_segment(root, cfg, seg, roles, checks, all_role_names):
    """单段全量检查。返回 findings 列表。"""
    seg_id = seg["id"]
    out = []
    pp = RC.prompt_path(root, seg_id)
    if not pp.is_file():
        out.append(finding("ERROR", "R01", seg_id, "需要生成但没有提示词文件",
                           "跑 tools/rc_plan.py 生成骨架后填写"))
        return out
    text = pp.read_text(encoding="utf-8", errors="replace")
    if text.startswith("\ufeff"):
        out.append(finding("ERROR", "R02", seg_id, "文件带 BOM",
                           "存成无 BOM 的 UTF-8"))
        text = text.lstrip("\ufeff")

    # R02 六段齐全且顺序正确
    pos = []
    for s in SECTIONS:
        k = text.find(s)
        if k < 0:
            out.append(finding("ERROR", "R02", seg_id, f"缺段 {s}"))
        pos.append(k)
    if all(k >= 0 for k in pos) and pos != sorted(pos):
        out.append(finding("ERROR", "R02", seg_id, "六段顺序不对",
                           "顺序：" + " → ".join(s.rstrip(":") for s in SECTIONS)))

    # R03 骨架占位未清理
    if PLACEHOLDER_RE.search(text):
        n = len(PLACEHOLDER_RE.findall(text))
        out.append(finding("ERROR", "R03", seg_id, f"还有 {n} 处 TODO 未填",
                           "把每处 TODO 换成实际内容"))

    # R04 摘要前缀与目标句
    if SUMMARY_PREFIX not in text:
        out.append(finding("ERROR", "R04", seg_id, f"summary 缺前缀 {SUMMARY_PREFIX}"))
    if TARGET_LINE not in text:
        out.append(finding("ERROR", "R04", seg_id, f"缺目标句 {TARGET_LINE}"))

    # R05 角色文件名不得出现在正文
    for name in all_role_names:
        if name in text:
            out.append(finding("ERROR", "R05", seg_id,
                               f"正文出现角色名「{name}」",
                               "只用 <Subject N> / <Picture N> 指代"))
    if ".png" in text.lower() or ".jpg" in text.lower():
        out.append(finding("ERROR", "R05", seg_id, "正文出现图片文件名"))

    # R06 Picture 绑定：第 N 个角色 → Subject N + Picture N，且各引一次
    #
    # 例外：某个多人段故意只给一张参考图（另一人靠文字描述）时，该段在
    # backend.single_picture 里列出。此时 Picture 1 挂到 Subject 1 上，
    # Subject 2 只用文字定义、不引 Picture。这是真实生产里的合法做法，
    # 不是放水——段号必须显式声明，不能靠猜。
    single_pic = set((cfg.get("backend") or {}).get("single_picture") or [])
    pics = re.findall(r"<Picture (\d+)>", text)
    subs = re.findall(r"<Subject (\d+)>", text)
    if roles:
        want = [str(i) for i in range(1, len(roles) + 1)]
        if seg_id in single_pic:
            if pics != ["1"]:
                out.append(finding(
                    "ERROR", "R06", seg_id,
                    f"声明了单图模式，Picture 引用应为 ['1']，实为 {pics}"))
            if not all(str(i) in subs for i in range(1, len(roles) + 1)):
                out.append(finding(
                    "ERROR", "R06", seg_id,
                    f"单图模式仍要有全部 {len(roles)} 个 Subject 定义"))
        else:
            if sorted(set(pics)) != want:
                out.append(finding(
                    "ERROR", "R06", seg_id,
                    f"Picture 编号 {sorted(set(pics))}，本段角色 {len(roles)} 人应为 {want}"))
            blocks = subject_blocks(text)
            for i in range(1, len(roles) + 1):
                refs = re.findall(r"<Picture (\d+)>", blocks.get(str(i), ""))
                if refs and refs != [str(i)]:
                    out.append(finding(
                        "ERROR", "R06", seg_id,
                        f"Subject {i} 里的 Picture 引用 {refs}，应只引 Picture {i}"))
        for i in range(1, len(roles) + 1):
            if str(i) not in subs:
                out.append(finding("ERROR", "R06", seg_id, f"缺 <Subject {i}>"))
    else:
        # 角色空但文件存在——rc_init 已保证空角色段不进待写清单，这里防手滑
        out.append(finding("WARN", "R06", seg_id,
                           "该段 role 为空（用原片），却存在提示词文件"))

    # R07 时间戳（动作段要有具体时码）
    ts = TS_RE.findall(text)
    if not ts:
        out.append(finding("WARN", "R07", seg_id,
                           "detailed_description 没有 HH:MM.mmm 时间戳",
                           "逐拍动作应带时码；固定机位长镜头也要给起止"))

    # R08 空词与画风冲突（复用技能侧词表口径）
    banned = ["电影感", "高级感", "大片感", "极致画质", "cinematic",
              "8k", "ultra-detailed", "masterpiece"]
    hit = [w for w in banned if w in text.lower()]
    if hit:
        out.append(finding("ERROR", "R08", seg_id,
                           "含空词：" + ", ".join(hit), "换成具体可见的描述"))

    # R09 去字幕/台标这类交付纪律不能漏
    low = text.lower()
    if "subtitle" not in low and "字幕" not in text:
        out.append(finding("WARN", "R09", seg_id,
                           "没写去字幕句", "加一句 no subtitles / 无字幕"))

    # R10/R11 外貌特征
    check_appearance(seg_id, text, roles, checks, out)
    return out


def run(args):
    root = Path(args.root).resolve()
    try:
        cfg = RC.load_config(root)
    except RC.ConfigError as e:
        print(f"[错误] {e}")
        return 2
    roles_cfg = RC.roles_of(cfg)
    all_names = RC.role_names(cfg)
    checks = role_checks(cfg)
    only = set(args.only) if args.only else None

    findings, skipped = [], []
    for seg in cfg["segments"]:
        if only and seg["id"] not in only:
            continue
        roles = roles_cfg.get(seg["id"], [])
        if not roles:
            skipped.append(seg["id"])
            continue
        findings.extend(check_segment(root, cfg, seg, roles, checks, all_names))

    errs = [f for f in findings if f["level"] == "ERROR"]
    warns = [f for f in findings if f["level"] == "WARN"]
    summary = {"checked": len(cfg["segments"]) - len(skipped),
               "skipped": len(skipped), "error": len(errs), "warn": len(warns)}
    payload = {"ok": not errs, "findings": findings, "summary": summary}

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if not errs else 1

    print(f"检查 {summary['checked']} 段（跳过 {summary['skipped']} 段用原片）"
          f"：errors {len(errs)}, warns {len(warns)}")
    for f in findings:
        print(f"  [{f['level']}] {f['rule']} {f['shot']} {f['msg']}"
              + (f"\n        修法：{f['fix']}" if f.get("fix") else ""))
    if not errs:
        print("errors 0，可以提交。")
    return 0 if not errs else 1


def _good_prompt(roles=("甲",), pics=True):
    subs = "\n".join(
        f"<Subject {i}> is the person in <Picture {i}>, a photorealistic woman with "
        f"real pore texture and a red coat." for i in range(1, len(roles) + 1))
    return (f"subject_definitions:\n<Video 1> is the source clip.\n{subs}\n\n"
            f"summary:\n{SUMMARY_PREFIX} {TARGET_LINE}\nThis is a face swap, not a preservation.\n\n"
            f"retention_analysis:\nfully_preserved: background and lighting\n"
            f"partially_preserved: the person\nno subtitles, no station logo\n\n"
            f"detailed_description:\n00:00.000 she stands still; 00:01.200 she turns.\n\n"
            f"overall_soundscape: room tone\n\n"
            f"non_diegetic_music: no non-diegetic music\n")


def selftest():
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="rc_check_st_"))
    try:
        root = tmp / "proj"
        (root / "提示词").mkdir(parents=True)
        (root / "替换用参考图").mkdir(parents=True)
        (root / "补齐生成用").mkdir(parents=True)
        cfg = {
            "schema": "replica/1", "title": "st", "fps": 24, "audio_offset": 0,
            "segments": [
                {"id": "001", "frames": 24, "role": "甲"},
                {"id": "002", "frames": 24, "role": "甲,乙"},
                {"id": "003", "frames": 24, "role": ""},
            ],
            "backend": {"roles": {
                "甲": {"label": "甲参考图", "required": ["red coat"],
                       "forbidden": ["blue hat"]},
                "乙": {"label": "乙参考图", "required": ["green scarf"],
                       "forbidden": []},
            }},
            "output": {},
        }
        (root / "replica.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                           encoding="utf-8")
        P = root / "提示词"

        # 用例 1：合格单人段 → errors 0
        (P / "001.txt").write_text(_good_prompt(("甲",)), encoding="utf-8")
        # 用例 2：合格双人段 → errors 0（Subject 2 要写出乙的特征）
        dual = _good_prompt(("甲", "乙")).replace(
            "<Subject 2> is the person in <Picture 2>, a photorealistic woman with "
            "real pore texture and a red coat.",
            "<Subject 2> is the person in <Picture 2>, a photorealistic woman with "
            "real pore texture and a green scarf.")
        (P / "002.txt").write_text(dual, encoding="utf-8")

        rc = run(argparse.Namespace(root=str(root), json=False, only=None))
        assert rc == 0, f"两个合格段应通过，实得 {rc}"

        # 用例 3：TODO 残留必须拦
        (P / "001.txt").write_text(_good_prompt() + "TODO\n", encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "TODO 残留应报错"
        (P / "001.txt").write_text(_good_prompt(), encoding="utf-8")

        # 用例 4：外貌特征缺失必须拦（required 未写出）
        (P / "001.txt").write_text(
            _good_prompt().replace("red coat", "grey sweater"), encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "缺身份特征应报错"

        # 用例 5：否定句里的禁用词不算混入（R11 的负向排除）
        (P / "001.txt").write_text(
            _good_prompt().replace("red coat", "red coat, never a blue hat"),
            encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 0, \
            "never a blue hat 不应触发 forbidden"

        # 用例 6：角色文件名出现在正文必须拦
        (P / "001.txt").write_text(_good_prompt() + "see 甲.png\n", encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "正文出现角色名应报错"

        # 用例 7：双人段的 Picture 绑定错必须拦
        (P / "001.txt").write_text(_good_prompt(), encoding="utf-8")
        bad = (P / "002.txt").read_text(encoding="utf-8").replace(
            "<Picture 2>", "<Picture 3>")
        (P / "002.txt").write_text(bad, encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["002"])) == 1, "Picture 编号错应报错"

        # 用例 8：空词必须拦
        (P / "002.txt").write_text(_good_prompt(("甲", "乙")), encoding="utf-8")
        (P / "002.txt").write_text(
            (P / "002.txt").read_text(encoding="utf-8") + "8K cinematic\n",
            encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["002"])) == 1, "空词应报错"

        # 用例 9：没有 prompt 文件的需生成段必须拦
        (root / "replica.json").write_text(json.dumps(
            {**cfg, "segments": cfg["segments"] + [
                {"id": "004", "frames": 24, "role": "甲"}]},
            ensure_ascii=False), encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["004"])) == 1, "缺提示词文件应报错"

        # 用例 10：外貌未配置时报 WARN 不阻断
        cfg2 = json.loads((root / "replica.json").read_text(encoding="utf-8"))
        cfg2["backend"]["roles"] = {}
        cfg2["segments"] = [s for s in cfg2["segments"] if s["id"] == "001"]
        (root / "replica.json").write_text(json.dumps(cfg2, ensure_ascii=False),
                                           encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 0, "未配置外貌应只 WARN"
        print("selftest PASS（合格单人/双人 / TODO / 缺特征 / 否定句豁免 / "
              "角色名 / Picture 绑定 / 空词 / 缺文件 / 未配置外貌）")
        return 0
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    RC.utf8_stdout()
    ap = argparse.ArgumentParser(description="复刻提示词机检")
    ap.add_argument("root", nargs="?", help="项目目录（含 replica.json）")
    ap.add_argument("--json", action="store_true", help="机读输出")
    ap.add_argument("--only", nargs="+", help="只查这些段号")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not args.root:
        ap.print_help()
        return 2
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
