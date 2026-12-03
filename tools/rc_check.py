# -*- coding: utf-8 -*-
"""03 段 · 提示词机检：结构、绑定与禁用串，errors 0 才允许提交。

这是老复刻包 validate_prompts.py 的通用化版本。关键差异：老脚本把
「当前参考图长什么样」硬编码成 CURRENT_REFERENCE_CHECKS（深蓝渐变鲸鱼尾、
红棕双马尾 QZZ……），换一套参考图就得改代码。现在外貌特征从
replica.json 的 backend.roles 读，没有配置就不查外貌——明确跳过，不假装查过。

查什么（分三级）：
  ERROR 阻断提交：角色卡句缺失、外观锚点不在 5~11 项、替换句不足、
                  <Picture N> 编号错、出现角色文件名、复用视觉内容、
                  缺音频句、TODO 未填、需要生成却没提示词
  WARN  不阻断：外貌特征未配置、叠加层处理句缺失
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

# 提示词契约：六段式英文（viggle-remake-prompt 定版格式）。
# 依据：新一采工作流条件节点 QiuRemakeConditioning6Refs.prompt 的 tooltip
# 明确写「The six-section prompt, used verbatim」——模型原样吃这六段。
# 旧的中文单段契约（角色卡句/替换句/音频句）已于 2026-12-03 作废：
# 它会把六段稿判缺角色卡句直接打回，与工作流要求正好相反。
SECTIONS = ("subject_definitions", "summary", "retention_analysis",
            "detailed_description", "overall_soundscape", "non_diegetic_music")
SECTION_RE = re.compile(
    r"^\s*(subject_definitions|summary|retention_analysis|"
    r"detailed_description|overall_soundscape|non_diegetic_music)\s*:\s*$",
    re.M)
APPEARANCE_MIN, APPEARANCE_MAX = 5, 11
PLACEHOLDER_RE = re.compile(r"\bTODO\b|\[TODO")
# 视觉内容复述（六段契约同样不写分辨率/帧率/时长/帧数）。
# 时间戳不列入——detailed_description 要求按 `[Shot N] At 00:00.000` 标时间。
FORBIDDEN_META = {
    "分辨率": re.compile(r"\b\d{3,4}\s*[x×]\s*\d{3,4}\b|\b[48]K\b"),
    "帧率": re.compile(r"\b\d{2}(?:\.\d+)?\s*fps\b", re.I),
    "时长": re.compile(r"\d+(?:\.\d+)?\s*秒(?:的|片段|视频)"),
    "帧数": re.compile(r"\b\d+\s*帧\b"),
    "否定句": re.compile(r"(?:不|没|无)有?(?:出现|要|生成|保留|添加)|不要|禁止"),
}
# detailed_description 必须带 Shot 标记
SHOT_RE = re.compile(r"\[Shot\s+\d+\]")


def finding(level, rule, seg, msg, fix=""):
    return {"level": level, "rule": rule, "file": f"提示词/{seg}.txt"
            if seg else "", "line": 0, "msg": msg, "fix": fix, "shot": seg}


def split_sections(text):
    """把六段式正文切成 {段名: 段体}，按出现顺序。

    没有段名的内容（代码块围栏、交付说明）归到 "" 键下，便于报「段名前有废话」。
    """
    out, order, cur = {}, [], ""
    for line in text.splitlines():
        m = SECTION_RE.match(line)
        if m:
            cur = m.group(1)
            out[cur] = []
            order.append(cur)
        elif cur:
            out[cur].append(line)
    head = []
    cur = ""
    for line in text.splitlines():
        m = SECTION_RE.match(line)
        if m:
            break
        head.append(line)
    res = {k: "\n".join(v).strip() for k, v in out.items()}
    if "".join(head).strip():
        res[""] = "\n".join(head).strip()
    return res, order


def appearance_items(text):
    """从 subject_definitions 里取每张图上写的可见外观，按逗号切项。

    六段式没有中文「——」锚点分隔，改为从每句 `<Subject N> ... using <Picture M>: ...`
    的冒号后取到句号为止——这一段就是外观清单。
    """
    items = {}
    for m in re.finditer(
            r"<Subject\s+(\d+)>[^.\n]*?using\s*<Picture\s*(\d+)>\s*:\s*([^.\n]+)", text, re.I):
        subject, pic, body = m.group(1), m.group(2), m.group(3)
        items[pic] = [x.strip() for x in re.split(r"[，,]", body) if x.strip()]
    return items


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
    """核对每张参考图的外观项数、是否写出该角色特征、是否混入禁用特征。"""
    items_by_pic = appearance_items(text)
    for i, role in enumerate(roles, 1):
        items = items_by_pic.get(str(i))
        if items is None:
            findings.append(finding(
                "ERROR", "R06", seg_id,
                f"缺 <Picture {i}> 的外观描述",
                "在 subject_definitions 里写 <Subject N> replaces … using "
                f"<Picture {i}>: 外观1, 外观2, …（5~11 项）"))
            continue
        if not (APPEARANCE_MIN <= len(items) <= APPEARANCE_MAX):
            findings.append(finding(
                "ERROR", "R12", seg_id,
                f"<Picture {i}> 外观 {len(items)} 项，应为 "
                f"{APPEARANCE_MIN}~{APPEARANCE_MAX} 项",
                "冒号后按逗号分隔写外观，每项「名词 + 主色」；"
                "写太细会让模型按文字生成而不是复制参考图"))
        spec = checks.get(role)
        if spec is None:
            findings.append(finding(
                "WARN", "R10", seg_id,
                f"角色 {role} 的外貌特征未在 replica.json 配置，无法核对身份一致性",
                "在 backend.roles.<角色> 写 required/forbidden 特征后重跑"))
            continue
        low = " ".join(items).lower()
        neg = re.sub(r"\b(?:never|not|no|without)\s+\w+(?:-\w+)*\s*\w*", " ", low)
        missing = [lab for lab, alts in spec["required"]
                   if not any(a in low for a in alts)]
        if missing:
            findings.append(finding(
                "ERROR", "R10", seg_id,
                f"<Picture {i}>（{spec['label']}）缺身份特征：" + ", ".join(missing),
                "按参考图把这些可见特征写进该图的外观清单"))
        mixed = [lab for lab, alts in spec["forbidden"]
                 if any(a in neg for a in alts)]
        if mixed:
            findings.append(finding(
                "ERROR", "R11", seg_id,
                f"<Picture {i}>（{spec['label']}）混入其他身份特征：" + ", ".join(mixed),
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
    # R13 源片描述混进了生成提示词——两套 txt 性质不同，放错目录会静默提交错内容
    if "【源片描述" in text:
        out.append(finding("ERROR", "R13", seg_id,
                           "提示词/ 里放的是源片描述，不是生成提示词",
                           "源片描述留在 分段生成用/NNN.txt，"
                           "提示词/ 请按 rc_plan 骨架填中文单段（h3-ref2va-subject-replace 格式）"))
        return out
    # R14 看片记录必须是已填内容。参考包把 分段生成用/NNN.txt 当作写提示词的
    # 唯一依据——它还是 TODO 占位，说明提示词是凭空写的，没按片核对过。
    desc = RC.dirs(root)["src"] / f"{seg_id}.txt"
    if not desc.is_file():
        out.append(finding("ERROR", "R14", seg_id,
                           "缺源片看片记录（分段生成用/NNN.txt）",
                           "先看片写中文简介：画面里有谁、穿什么、做什么、"
                           "镜头怎么动、背景灯光、字幕台标"))
    else:
        dtext = desc.read_text(encoding="utf-8", errors="replace")
        if "TODO" in dtext:
            out.append(finding("ERROR", "R14", seg_id,
                               "源片看片记录还是 TODO 占位，没填内容",
                               "看片后在 分段生成用/NNN.txt 写实际画面描述，"
                               "提示词必须按它来写"))

    # ============ 六段式契约（viggle-remake-prompt 定版） ============
    # 工作流条件节点的 prompt 字段要求「six-section prompt, used verbatim」，
    # 所以机检的对象就是这六段的完整性与内部绑定。

    # R03 骨架占位未清理（rc_plan 生成的骨架用 [TODO …] 标待填项）
    if PLACEHOLDER_RE.search(text):
        n = len(PLACEHOLDER_RE.findall(text))
        out.append(finding("ERROR", "R03", seg_id, f"还有 {n} 处 TODO 未填",
                           "把每处 TODO 换成实际内容（看片后按六段式写）"))

    sections, order = split_sections(text)

    # R20 六个段名齐全、顺序正确、段前无废话
    missing_sec = [s for s in SECTIONS if s not in sections]
    if missing_sec:
        out.append(finding(
            "ERROR", "R20", seg_id,
            "缺段：" + ", ".join(missing_sec),
            "六段必须齐全且用英文段名 + 冒号独占一行："
            + " / ".join(SECTIONS)))
    if order != [s for s in SECTIONS if s in order]:
        out.append(finding(
            "ERROR", "R20", seg_id,
            f"段序不对：{order}",
            "顺序固定为 " + " → ".join(SECTIONS)))
    if "" in sections:
        out.append(finding(
            "ERROR", "R20", seg_id,
            "首个段名前有额外文字",
            "提示词文件开头直接写 subject_definitions:，不要前言/标题/代码块围栏"))
    # 段体不能空——空段等于没写
    for name in SECTIONS:
        if name in sections and not sections[name].strip():
            out.append(finding(
                "ERROR", "R20", seg_id, f"段 {name} 是空的",
                "补上该段内容；空段会被模型当成未提供"))

    # R21 subject_definitions：必须定义 <Video 1>，每张图绑定到稳定的 <Subject N>
    sd = sections.get("subject_definitions", "")
    if sd and "<Video 1>" not in sd:
        out.append(finding(
            "ERROR", "R21", seg_id,
            "subject_definitions 没写 <Video 1>",
            "首句固定：<Video 1> is [verified source shot or sequence]."))
    subjects = set(re.findall(r"<Subject\s+(\d+)>", text))
    if sd and not subjects:
        out.append(finding(
            "ERROR", "R21", seg_id,
            "没用 <Subject N> 指代替换目标",
            "每个源片目标用稳定的 <Subject N>，跨段沿用同一编号"))
    bound_pics = {m.group(1) for m in re.finditer(
        r"<Subject\s+\d+>[^.\n]*?using\s*<Picture\s*(\d+)>", sd, re.I)}
    want_pics = {str(i) for i in range(1, len(roles) + 1)}
    if roles and bound_pics != want_pics:
        out.append(finding(
            "ERROR", "R21", seg_id,
            f"参考图绑定 {sorted(bound_pics) or '空'}，本段 {len(roles)} 张应为 "
            f"{sorted(want_pics)}",
            "每张图在 subject_definitions 里写一句 "
            "<Subject N> replaces … using <Picture M>: 外观清单"))

    # R22 summary 必须以 [video editing + character replacement] 开头
    sm = sections.get("summary", "")
    if sm and not sm.lstrip().startswith("[video editing + character replacement]"):
        out.append(finding(
            "ERROR", "R22", seg_id,
            "summary 没有以 [video editing + character replacement] 开头",
            "该前缀是官方案例的固定开头，模型据此识别为换人任务"))

    # R23 retention_analysis：必须同时出现 reference 与 preserved 语义
    ra = sections.get("retention_analysis", "")
    if ra:
        if "reference" not in ra.lower():
            out.append(finding(
                "ERROR", "R23", seg_id,
                "retention_analysis 没标 reference",
                "每张 <Picture N> 标 reference - 它提供的外观或构图"))
        if not re.search(r"(fully|partially)_preserved", ra):
            out.append(finding(
                "ERROR", "R23", seg_id,
                "retention_analysis 没写 fully_preserved / partially_preserved",
                "写明哪些内容保留、哪些被替换"))

    # R24 detailed_description：必须有 [Shot N]，时间从 00:00.000 起
    dd = sections.get("detailed_description", "")
    if dd:
        if not SHOT_RE.search(dd):
            out.append(finding(
                "ERROR", "R24", seg_id,
                "detailed_description 没有 [Shot N] 标记",
                "按真实镜头顺序写 [Shot 1] / [Shot 2]…；连续镜头只设一个 Shot"))
        if "00:00.000" not in dd:
            out.append(finding(
                "ERROR", "R24", seg_id,
                "detailed_description 没从 00:00.000 起算时间",
                "时间以本窗口起点为 00:00.000，按 MM:SS.mmm 标可核实的切点"))

    # R25 声音两段必须交代
    oss = sections.get("overall_soundscape", "")
    ndm = sections.get("non_diegetic_music", "")
    if oss and not re.search(r"retain|source audio|sound", oss, re.I):
        out.append(finding(
            "ERROR", "R25", seg_id,
            "overall_soundscape 没交代沿用源音轨",
            "写 Retain the source audio from <Video 1> …"))
    if ndm and not re.search(r"retain|N/A|music", ndm, re.I):
        out.append(finding(
            "ERROR", "R25", seg_id,
            "non_diegetic_music 没交代配乐处理",
            "无法核实时写 Retain any music present in the source soundtrack"))

    # R05 角色文件名与图片文件名不得出现（六段式契约同样适用：
    # 正文只用 <Picture N> / <Subject N> 指代，写文件名会让模型去读文件路径）
    for name in all_role_names:
        if name in text:
            out.append(finding("ERROR", "R05", seg_id,
                               f"正文出现角色名「{name}」",
                               "只用 <Picture N> 指代"))
    if ".png" in text.lower() or ".jpg" in text.lower():
        out.append(finding("ERROR", "R05", seg_id, "正文出现图片文件名",
                           "六段式正文只引用 <Picture N>，不写文件名"))

    # R06 参考图编号必须与角色数一致（漏图/多图都会让模型错绑）
    if roles:
        used = sorted({m for m in re.findall(r"<Picture\s+(\d+)>", text)}, key=int)
        want = [str(i) for i in range(1, len(roles) + 1)]
        if used and not set(want).issubset(set(used)):
            out.append(finding(
                "ERROR", "R06", seg_id,
                f"正文只引用了 <Picture {','.join(used)}>，本段 {len(roles)} 张应为 "
                f"{want}",
                "每张实际输入的图都要在 subject_definitions 里绑定一次"))
    else:
        out.append(finding("WARN", "R06", seg_id,
                           "该段 role 为空（用原片），却存在提示词文件"))

    # R08 空词（复用技能侧词表口径）
    banned = ["电影感", "高级感", "大片感", "极致画质", "cinematic",
              "8k", "ultra-detailed", "masterpiece"]
    hit = [w for w in banned if w in text.lower()]
    if hit:
        out.append(finding("ERROR", "R08", seg_id,
                           "含空词：" + ", ".join(hit), "换成具体可见的描述"))

    # R15 视觉内容复述：分辨率/帧率/时长/帧数/否定句一律不写。
    # 时间戳不在其列——detailed_description 要求按 00:00.000 标时间。
    for label, pat in FORBIDDEN_META.items():
        m = pat.search(text)
        if m:
            out.append(finding(
                "ERROR", "R15", seg_id,
                f"复述了视觉内容（{label}）：「{m.group(0)}」",
                "模型看得到 <Video 1> 本身，写这些只占位"))

    # R10/R11 外貌特征
    check_appearance(seg_id, text, roles, checks, out)
    return out


def check_seg_durations(cfg, findings, only=None):
    """R19 每段不得短于配置的分段时间下限（默认 4 秒）。

    这条查的是 segment 表本身，与提示词写得对不对无关——所以跳过用原片的段
    也要查：一个 2 秒的段无论用原片还是生成，都是复刻节奏上的碎段。
    配置没写 min_seg_sec（老包接管 / 手写配置）时打 WARN 并跳过，
    不假装查过。
    """
    min_sec = RC.min_seg_sec(cfg)
    if min_sec is None:
        findings.append(finding(
            "WARN", "R19", None,
            "replica.json 未声明 min_seg_sec，分段时间下限未机检",
            "新包由 rc_init 自动写入；老包可手工加 \"min_seg_sec\": 4"),
        )
        return
    fps = float(cfg.get("fps") or 0)
    if fps <= 0:
        return                       # fps 缺失时秒数无法换算，load_config 已拦过
    for seg in cfg["segments"]:
        if only and seg["id"] not in only:
            continue
        sec = seg["frames"] / fps
        if sec < min_sec - 1e-9:
            findings.append(finding(
                "ERROR", "R19", seg["id"],
                f"该段 {seg['frames']} 帧 = {sec:.2f}s，短于分段时间下限 "
                f"{min_sec:g}s",
                f"回到 rc_init 重切（会把短镜头并入相邻段），或手工把这段"
                f"并入前后段后重跑 rc_plan"))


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
    check_seg_durations(cfg, findings, only)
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


ANCHORS = {
    1: "黑色长发，红色盘扣上衣，黑色长裤，红色绣花鞋，金色耳环，红色发带",
    2: "绿色短发，绿色围巾，米色外套，黑色短靴，银色胸针，绿色手套",
}
CLOTHES = {1: "穿红色盘扣上衣的人", 2: "穿绿色围巾的人"}


def _good_prompt(roles=("甲",), scene=False):
    """合格样本：六段式英文（viggle-remake-prompt 定版，2026-12-03 起）。

    六段齐全、顺序正确、段前无废话；每张图在 subject_definitions 里
    按 `<Subject N> … using <Picture M>: 外观清单` 绑定。
    """
    sd = ["<Video 1> is the verified source shot."]
    for i in range(1, len(roles) + 1):
        sd.append(f"<Subject {i}> replaces the identifiable source character, "
                  f"using <Picture {i}>: {ANCHORS[i]}.")
    sm = ("[video editing + character replacement] Replace the confirmed targets "
          "with the assigned subjects. Preserve the verified performance, framing, "
          "cuts, setting, and source audio. Remove source watermarks.")
    ra = ["<Video 1> (source video editing): partially_preserved - preserve motion, "
          "framing and cuts; replace the confirmed appearances."]
    for i in range(1, len(roles) + 1):
        ra.append(f"<Picture {i}>: reference - assigned appearance for subject {i}.")
        ra.append(f"<Subject {i}>: fully_preserved - consistent target identity.")
    if scene:
        ra.append(f"<Picture {len(roles) + 1}>: reference - replacement background.")
    dd = ["[Shot 1] At 00:00.000, "] + [
        f"subject {i} stands in frame, facing the camera" + ("; " if i < len(roles) else ".")
        for i in range(1, len(roles) + 1)]
    oss = "Retain the source audio from <Video 1>, synchronized with the original action."
    ndm = "Retain any music present in the source soundtrack."
    return "\n".join([
        "subject_definitions:", " ".join(sd), "",
        "summary:", sm, "",
        "retention_analysis:", "\n".join(ra), "",
        "detailed_description:", "".join(dd), "",
        "overall_soundscape:", oss, "",
        "non_diegetic_music:", ndm, "",
    ])


def selftest():
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="rc_check_st_"))
    try:
        root = tmp / "proj"
        (root / "分段生成用").mkdir(parents=True)
        (root / "提示词").mkdir(parents=True)
        (root / "角色替换参考图").mkdir(parents=True)
        # R14 要求看片记录已填
        for sid in ("001", "002"):
            (root / "分段生成用" / f"{sid}.txt").write_text(
                "两人并排站在舞台上，镜头缓慢后拉，背景是白色 LED 墙。",
                encoding="utf-8")
        cfg = {
            "schema": "replica/1", "title": "st", "fps": 24, "audio_offset": 0,
            "segments": [
                {"id": "001", "frames": 96, "role": "甲"},
                {"id": "002", "frames": 96, "role": "甲,乙"},
                {"id": "003", "frames": 96, "role": ""},
            ],
            "backend": {"roles": {
                "甲": {"label": "甲参考图", "required": ["红色盘扣上衣"],
                       "forbidden": ["绿色围巾"]},
                "乙": {"label": "乙参考图", "required": ["绿色围巾"],
                       "forbidden": ["红色盘扣上衣"]},
            }},
            "output": {},
        }
        (root / "replica.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                           encoding="utf-8")
        P = root / "提示词"

        def check(only=None):
            return run(argparse.Namespace(root=str(root), json=False, only=only))

        # 规则 1：合格的六段式单人段 → errors 0
        (P / "001.txt").write_text(_good_prompt(("甲",)), encoding="utf-8")
        assert check(["001"]) == 0, "合格的六段式单人段应通过"

        # 规则 2：合格的双人段 → errors 0
        (P / "002.txt").write_text(_good_prompt(("甲", "乙")), encoding="utf-8")
        assert check(["002"]) == 0, "合格的六段式双人段应通过"

        # 规则 3：缺段必须拦（R20）
        (P / "001.txt").write_text(
            _good_prompt().replace("non_diegetic_music:", "music_note:"), encoding="utf-8")
        assert check(["001"]) == 1, "缺段应报 R20"

        # 规则 4：段序错必须拦（R20）
        six = _good_prompt()
        a = six.index("summary:")
        b = six.index("retention_analysis:")
        c = six.index("detailed_description:")
        (P / "001.txt").write_text(
            six[:a] + six[b:c] + six[a:b] + six[c:], encoding="utf-8")
        assert check(["001"]) == 1, "段序错应报 R20"

        # 规则 5：段名前有废话必须拦（R20）
        (P / "001.txt").write_text("以下是提示词：\n" + _good_prompt(), encoding="utf-8")
        assert check(["001"]) == 1, "段名前有前言应报 R20"

        # 规则 6：空段必须拦（R20）
        (P / "001.txt").write_text(
            _good_prompt().replace(
                "Retain any music present in the source soundtrack.", ""),
            encoding="utf-8")
        assert check(["001"]) == 1, "空段应报 R20"

        # 规则 7：subject_definitions 缺 <Video 1> 必须拦（R21）
        (P / "001.txt").write_text(
            _good_prompt().replace("<Video 1> is the verified source shot.", "Source clip."),
            encoding="utf-8")
        assert check(["001"]) == 1, "缺 <Video 1> 应报 R21"

        # 规则 8：参考图绑定数与角色数不符必须拦（R21）
        (P / "002.txt").write_text(_good_prompt(("甲",)), encoding="utf-8")
        assert check(["002"]) == 1, "双人段只绑一张图应报 R21"
        (P / "002.txt").write_text(_good_prompt(("甲", "乙")), encoding="utf-8")

        # 规则 9：summary 缺固定前缀必须拦（R22）
        (P / "001.txt").write_text(
            _good_prompt().replace("[video editing + character replacement] ", ""),
            encoding="utf-8")
        assert check(["001"]) == 1, "summary 缺前缀应报 R22"

        # 规则 10：retention_analysis 缺 reference 必须拦（R23）
        (P / "001.txt").write_text(
            _good_prompt().replace("reference - assigned", "note - assigned"),
            encoding="utf-8")
        assert check(["001"]) == 1, "缺 reference 应报 R23"

        # 规则 11：retention_analysis 缺 preserved 语义必须拦（R23）
        (P / "001.txt").write_text(
            _good_prompt().replace("fully_preserved", "kept").replace(
                "partially_preserved", "changed"), encoding="utf-8")
        assert check(["001"]) == 1, "缺 preserved 应报 R23"

        # 规则 12：detailed_description 缺 [Shot N] 必须拦（R24）
        (P / "001.txt").write_text(
            _good_prompt().replace("[Shot 1] ", ""), encoding="utf-8")
        assert check(["001"]) == 1, "缺 [Shot N] 应报 R24"

        # 规则 13：detailed_description 不从 00:00.000 起必须拦（R24）
        (P / "001.txt").write_text(
            _good_prompt().replace("00:00.000", "00:01.500"), encoding="utf-8")
        assert check(["001"]) == 1, "起点非 00:00.000 应报 R24"

        # 规则 14：overall_soundscape 不交代源音轨必须拦（R25）
        (P / "001.txt").write_text(
            _good_prompt().replace(
                "Retain the source audio from <Video 1>, synchronized with the original action.",
                "Audio follows the scene."), encoding="utf-8")
        assert check(["001"]) == 1, "音轨未交代应报 R25"

        # 规则 15：外观项数越界必须拦（R12）
        (P / "001.txt").write_text(
            _good_prompt().replace(ANCHORS[1], "黑色长发，红色上衣"), encoding="utf-8")
        assert check(["001"]) == 1, "外观不足 5 项应报 R12"
        (P / "001.txt").write_text(
            _good_prompt().replace(ANCHORS[1], "，".join(f"锚点{i}" for i in range(12))),
            encoding="utf-8")
        assert check(["001"]) == 1, "外观超 11 项应报 R12"

        # 规则 16：缺身份特征必须拦（R10）
        (P / "001.txt").write_text(
            _good_prompt().replace("红色盘扣上衣", "灰色毛衣"), encoding="utf-8")
        assert check(["001"]) == 1, "required 特征缺失应报 R10"

        # 规则 17：混入其他角色特征必须拦（R11）
        (P / "001.txt").write_text(
            _good_prompt().replace(ANCHORS[1], ANCHORS[1] + "，绿色围巾"), encoding="utf-8")
        assert check(["001"]) == 1, "混入 forbidden 应报 R11"
        (P / "001.txt").write_text(_good_prompt(), encoding="utf-8")

        # 规则 18：TODO 残留必须拦（R03）
        (P / "001.txt").write_text(_good_prompt() + "TODO\n", encoding="utf-8")
        assert check(["001"]) == 1, "TODO 残留应报 R03"
        (P / "001.txt").write_text(
            _good_prompt().replace("黑色长发", "[TODO 补发型]"), encoding="utf-8")
        assert check(["001"]) == 1, "[TODO ...] 占位应报 R03"

        # 规则 19：空词必须拦（R08）
        (P / "001.txt").write_text(
            _good_prompt().replace("verified source shot", "cinematic masterpiece"),
            encoding="utf-8")
        assert check(["001"]) == 1, "空词应报 R08"
        (P / "001.txt").write_text(_good_prompt(), encoding="utf-8")

        # 规则 20：复述分辨率/帧率必须拦（R15）
        (P / "001.txt").write_text(
            _good_prompt().replace("verified source shot", "1920x1080 clip"), encoding="utf-8")
        assert check(["001"]) == 1, "复述分辨率应报 R15"
        (P / "001.txt").write_text(
            _good_prompt().replace("verified source shot", "a 30fps clip"), encoding="utf-8")
        assert check(["001"]) == 1, "复述帧率应报 R15"
        (P / "001.txt").write_text(_good_prompt(), encoding="utf-8")

        # 规则 21：角色文件名出现在正文必须拦（R05）
        (P / "001.txt").write_text(_good_prompt() + "see 甲.png\n", encoding="utf-8")
        assert check(["001"]) == 1, "正文出现角色名应报 R05"
        (P / "001.txt").write_text(_good_prompt(), encoding="utf-8")

        # 规则 22：缺提示词文件必须拦（R01）
        cfg["segments"].append({"id": "004", "frames": 96, "role": "甲"})
        (root / "replica.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                           encoding="utf-8")
        assert check(["004"]) == 1, "缺提示词文件应报 R01"

        # 规则 23：外观未配置时只 WARN 不阻断
        cfg2 = json.loads((root / "replica.json").read_text(encoding="utf-8"))
        cfg2["backend"]["roles"] = {}
        cfg2["segments"] = [s for s in cfg2["segments"] if s["id"] == "001"]
        (root / "replica.json").write_text(json.dumps(cfg2, ensure_ascii=False),
                                           encoding="utf-8")
        assert check(["001"]) == 0, "未配置外貌应只 WARN"

        # 规则 24：看片记录 TODO / 缺失 都必须拦（R14）
        (root / "分段生成用" / "001.txt").write_text("TODO（看片后填）\n", encoding="utf-8")
        assert check(["001"]) == 1, "看片记录 TODO 应报 R14"
        (root / "分段生成用" / "001.txt").unlink()
        assert check(["001"]) == 1, "缺看片记录应报 R14"
        (root / "分段生成用" / "001.txt").write_text("两人并排站在舞台上。", encoding="utf-8")

        # 规则 25：源片描述误放进 提示词/ 必须拦（R13）
        (P / "001.txt").write_text("【源片描述 · 001】\n两人并排站着\n", encoding="utf-8")
        assert check(["001"]) == 1, "源片描述误放应报 R13"

        # 规则 26：R19 段时长下限
        (P / "001.txt").write_text(_good_prompt(), encoding="utf-8")
        cfg3 = json.loads((root / "replica.json").read_text(encoding="utf-8"))
        cfg3["min_seg_sec"] = 4
        cfg3["segments"] = [dict(cfg3["segments"][0], frames=24)]
        (root / "replica.json").write_text(json.dumps(cfg3, ensure_ascii=False),
                                           encoding="utf-8")
        assert check(["001"]) == 1, "24 帧段在 4s 下限下应报 R19"
        cfg3["segments"] = [dict(cfg3["segments"][0], frames=96)]
        (root / "replica.json").write_text(json.dumps(cfg3, ensure_ascii=False),
                                           encoding="utf-8")
        assert check(["001"]) == 0, "96 帧段不应报 R19"
        cfg3.pop("min_seg_sec")
        (root / "replica.json").write_text(json.dumps(cfg3, ensure_ascii=False),
                                           encoding="utf-8")
        assert check(["001"]) == 0, "未声明 min_seg_sec 应只 WARN"

        print("selftest PASS（六段式契约：段齐/段序/前言/空段 / Video1 与 Subject 绑定 / "
              "summary 前缀 / retention reference+preserved / Shot 与 00:00.000 / "
              "音轨两段 / 外观 5~11 项 / required·forbidden / TODO×2 / 空词 / "
              "复述分辨率·帧率 / 角色名 / 缺文件 / 未配置外貌 / 看片记录 / 源片描述误放 / "
              "R19 段时长下限）")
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
