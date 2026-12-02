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

# 提示词契约：中文单段 · 分号串联（h3-ref2va-subject-replace 定版格式）。
# 已废弃英文六段（subject_definitions/summary/retention_analysis/
# detailed_description/overall_soundscape/non_diegetic_music）——同一批素材
# 只保留一条写提示词的路，两套格式并存会让 agent 选错。
ROLE_CARD_MARK = "四视图角色卡"
REPLACE_MARK = "替换参考视频里那个"
AUDIO_LINE = "音频整轨 1:1 保留"
CAMERA_LINE = "机位、景别、景深和镜头运动全部按参考视频来"
SCENE_MARK = "背景整体换成"
APPEARANCE_MIN, APPEARANCE_MAX = 5, 11
PLACEHOLDER_RE = re.compile(r"\bTODO\b|\[TODO")
# 视觉内容复述（单段契约明令不写）
FORBIDDEN_META = {
    "分辨率": re.compile(r"\b\d{3,4}\s*[x×]\s*\d{3,4}\b|\b[48]K\b"),
    "帧率": re.compile(r"\b\d{2}(?:\.\d+)?\s*fps\b", re.I),
    "时长": re.compile(r"\d+(?:\.\d+)?\s*秒(?:的|片段|视频)"),
    "帧数": re.compile(r"\b\d+\s*帧\b"),
    "时间戳": re.compile(r"\b\d{2}:\d{2}\.\d{3}\b"),
    "否定句": re.compile(r"(?:不|没|无)有?(?:出现|要|生成|保留|添加)|不要|禁止"),
}


def finding(level, rule, seg, msg, fix=""):
    return {"level": level, "rule": rule, "file": f"提示词/{seg}.txt"
            if seg else "", "line": 0, "msg": msg, "fix": fix, "shot": seg}


def role_card_blocks(text):
    """{picture_num: 该角色卡句}，按「<Picture N> 是…四视图角色卡」切句。"""
    blocks = {}
    for m in re.finditer(
            r"(?s)(<Picture (\d+)>[^；;]*?" + ROLE_CARD_MARK + r"[^；;]*)", text):
        blocks[m.group(2)] = m.group(1)
    return blocks


def appearance_items(block):
    """角色卡—— 之后按逗号切开的外观锚点数。"""
    k = block.find("——")
    if k < 0:
        return []
    tail = block[k + 2:]
    return [x.strip() for x in re.split(r"[，,]", tail) if x.strip()]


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
    """核对每张角色卡的外观锚点数、是否写出该角色特征、是否混入禁用特征。"""
    blocks = role_card_blocks(text)
    for i, role in enumerate(roles, 1):
        block = blocks.get(str(i))
        if block is None:
            findings.append(finding(
                "ERROR", "R06", seg_id,
                f"缺 <Picture {i}> 的四视图角色卡句",
                "每张参考图一句：<Picture N> 是同一个角色的…四视图角色卡，角色卡——外观锚点"))
            continue
        items = appearance_items(block)
        if not (APPEARANCE_MIN <= len(items) <= APPEARANCE_MAX):
            findings.append(finding(
                "ERROR", "R12", seg_id,
                f"<Picture {i}> 外观锚点 {len(items)} 项，应为 "
                f"{APPEARANCE_MIN}~{APPEARANCE_MAX} 项",
                "「——」后按逗号分隔写外观，每项「名词 + 主色」；"
                "写太细会让模型按文字生成而不是复制参考图"))
        spec = checks.get(role)
        if spec is None:
            findings.append(finding(
                "WARN", "R10", seg_id,
                f"角色 {role} 的外貌特征未在 replica.json 配置，无法核对身份一致性",
                "在 backend.roles.<角色> 写 required/forbidden 特征后重跑"))
            continue
        low = block.lower()
        # 否定句不算混入（角色卡句本身不该有否定句，R15 另行报）
        neg = re.sub(r"\b(?:never|not|no|without)\s+\w+(?:-\w+)*\s*\w*", " ", low)
        missing = [lab for lab, alts in spec["required"]
                   if not any(a in low for a in alts)]
        if missing:
            findings.append(finding(
                "ERROR", "R10", seg_id,
                f"<Picture {i}>（{spec['label']}）缺身份特征：" + ", ".join(missing),
                "按参考图把这些可见特征写进角色卡外观锚点"))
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

    # R02 中文单段契约：角色卡句齐 + 替换句齐（旧的英文六段段序检查已废弃）
    cards = role_card_blocks(text)
    has_scene = bool((cfg.get("backend") or {}).get("scene_picture"))
    for i in range(1, len(roles) + 1):
        if str(i) not in cards:
            out.append(finding(
                "ERROR", "R02", seg_id,
                f"缺 <Picture {i}> 角色卡句",
                "照 rc_plan 骨架写：<Picture N> 是同一个角色的…四视图角色卡，角色卡——外观锚点"))

    # R03 骨架占位未清理（旧骨架是英文 TODO，新骨架写 [TODO …]）
    if PLACEHOLDER_RE.search(text):
        n = len(PLACEHOLDER_RE.findall(text))
        out.append(finding("ERROR", "R03", seg_id, f"还有 {n} 处 TODO 未填",
                           "把每处 TODO 换成实际内容"))

    # R04 替换句：每张图一句「用 <Picture N> 替换参考视频里那个…」
    n_replace = text.count(REPLACE_MARK)
    if n_replace < len(roles):
        out.append(finding(
            "ERROR", "R04", seg_id,
            f"替换句 {n_replace} 句，本段 {len(roles)} 个角色应为 {len(roles)} 句",
            f"写「用 <Picture N> 替换参考视频里那个{{源片角色可辨识特征}}」，逐图一句"))

    # R05 角色文件名与图片文件名不得出现（中文单段契约同样适用）
    for name in all_role_names:
        if name in text:
            out.append(finding("ERROR", "R05", seg_id,
                               f"正文出现角色名「{name}」",
                               "只用 <Picture N> 指代"))
    if ".png" in text.lower() or ".jpg" in text.lower():
        out.append(finding("ERROR", "R05", seg_id, "正文出现图片文件名"))

    # R06 角色卡编号必须与角色数一致（只看角色卡句，场景图的 <Picture N> 不算角色）
    if roles:
        got = sorted(cards.keys(), key=int)
        want = [str(i) for i in range(1, len(roles) + 1)]
        if got != want:
            out.append(finding(
                "ERROR", "R06", seg_id,
                f"角色卡编号 {got}，本段角色 {len(roles)} 人应为 {want}",
                "第 N 个角色用 <Picture N>，按加载位顺序排"))
        scene_pics = sorted(set(re.findall(r"<Picture (\d+)>", text)) - set(got), key=int)
        if scene_pics and not has_scene:
            out.append(finding(
                "WARN", "R06", seg_id,
                f"正文引用了角色卡以外的 <Picture {','.join(scene_pics)}>，但未配背景参考图",
                "要么在 backend.scene_picture 声明场景图，要么删掉该引用"))
    else:
        # 角色空但文件存在——rc_init 已保证空角色段不进待写清单，这里防手滑
        out.append(finding("WARN", "R06", seg_id,
                           "该段 role 为空（用原片），却存在提示词文件"))

    # R07 音频句（单段契约里固定写「音频整轨 1:1 保留」）
    if AUDIO_LINE not in text:
        out.append(finding("ERROR", "R07", seg_id,
                           f"缺音频句「{AUDIO_LINE}」",
                           "单段契约固定收尾：音频整轨 1:1 保留"))

    # R08 空词（复用技能侧词表口径）
    banned = ["电影感", "高级感", "大片感", "极致画质", "cinematic",
              "8k", "ultra-detailed", "masterpiece"]
    hit = [w for w in banned if w in text.lower()]
    if hit:
        out.append(finding("ERROR", "R08", seg_id,
                           "含空词：" + ", ".join(hit), "换成具体可见的描述"))

    # R15 视觉内容复述：分辨率/帧率/时长/帧数/时间戳/否定句一律不写
    for label, pat in FORBIDDEN_META.items():
        m = pat.search(text)
        if m:
            out.append(finding(
                "ERROR", "R15", seg_id,
                f"复述了视觉内容（{label}）：「{m.group(0)}」",
                "模型看得到 <Video 1> 本身，写这些只占位；"
                "唯一例外是背景图段的机位跟随句"))

    # R16 有背景参考图时必须写场景锚点 + 机位跟随句
    if has_scene:
        if SCENE_MARK not in text:
            out.append(finding("ERROR", "R16", seg_id,
                               "配了背景参考图却没写场景替换句",
                               f"写「{SCENE_MARK} <Picture N> 里那间…」，"
                               "再接 5~8 项场景锚点"))
        if CAMERA_LINE not in text:
            out.append(finding(
                "ERROR", "R16", seg_id,
                "有背景参考图但缺机位跟随句",
                f"必写「{CAMERA_LINE}」，否则场景图会被当静止贴图"))

    # R09 去字幕/台标这类交付纪律不能漏
    # R09 叠加层处理句（水印/标识/字幕）。单段契约只写正面描述，
    # 所以判据是「有没有交代叠加层怎么处理」，不是「有没有写不要字幕」。
    if not any(w in text for w in ("擦除", "水印", "字幕", "标识")):
        out.append(finding("WARN", "R09", seg_id,
                           "没写叠加层处理句",
                           "源片有水印/字幕时补「画面左上角的…全部擦除并用背景材质填充」，"
                           "没有叠加层则忽略此告警"))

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


ANCHORS = {
    1: "黑色长发，红色盘扣上衣，黑色长裤，红色绣花鞋，金色耳环，红色发带",
    2: "绿色短发，绿色围巾，米色外套，黑色短靴，银色胸针，绿色手套",
}
CLOTHES = {1: "穿红色盘扣上衣的人", 2: "穿绿色围巾的人"}


def _good_prompt(roles=("甲",), scene=False):
    """合格样本：中文单段 · 分号串联，外观锚点 6 项（落在 5~11 区间）。"""
    parts = []
    for i in range(1, len(roles) + 1):
        parts.append(f"<Picture {i}> 是同一个角色的正面、侧面、背面三个全身视角和一处头部特写"
                     f"并排的四视图角色卡，角色卡不作为画面内容，只做参考使用，"
                     f"角色卡——{ANCHORS[i]}")
    if scene:
        parts.append(f"背景整体换成 <Picture {len(roles) + 1}> 里那间深蓝黑色调的室内空间"
                     f"——深色墙面，木质长桌，左侧落地窗，灰色水泥地面，哑光金属扶手，顶部冷白灯带")
        parts.append(CAMERA_LINE)
    parts.append("，".join(f"用 <Picture {i}> 替换参考视频里那个{CLOTHES[i]}"
                          for i in range(1, len(roles) + 1)))
    parts.append("参考视频是院子里的真人短片片段，画面左上角的水印全部擦除并用背景材质填充")
    parts.append(AUDIO_LINE)
    return "；".join(parts) + "。\n"


def selftest():
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="rc_check_st_"))
    try:
        root = tmp / "proj"
        (root / "分段生成用").mkdir(parents=True)
        (root / "提示词").mkdir(parents=True)
        (root / "角色替换参考图").mkdir(parents=True)
        # R14 要求看片记录已填：夹具里给需生成的两段写实内容
        for sid in ("001", "002"):
            (root / "分段生成用" / f"{sid}.txt").write_text(
                "两人并排站在舞台上，镜头缓慢后拉，背景是白色 LED 墙。",
                encoding="utf-8")
        cfg = {
            "schema": "replica/1", "title": "st", "fps": 24, "audio_offset": 0,
            "segments": [
                {"id": "001", "frames": 24, "role": "甲"},
                {"id": "002", "frames": 24, "role": "甲,乙"},
                {"id": "003", "frames": 24, "role": ""},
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

        # 用例 1：合格单人段 → errors 0
        (P / "001.txt").write_text(_good_prompt(("甲",)), encoding="utf-8")
        # 用例 2：合格双人段 → errors 0，且两份角色卡外观各写各的
        (P / "002.txt").write_text(_good_prompt(("甲", "乙")), encoding="utf-8")

        rc = run(argparse.Namespace(root=str(root), json=False, only=None))
        assert rc == 0, f"两个合格段应通过，实得 {rc}"

        # 用例 3：TODO 残留必须拦（新旧两种占位写法都要拦）
        (P / "001.txt").write_text(_good_prompt() + "TODO\n", encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "TODO 残留应报错"
        (P / "001.txt").write_text(
            _good_prompt().replace("红色发带", "[TODO 补配饰]"), encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "[TODO …] 占位应报错"

        # 用例 4：外观锚点少于 5 项必须拦（R12）
        (P / "001.txt").write_text(
            _good_prompt().replace(ANCHORS[1], "黑色长发，红色上衣"), encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "外观锚点不足应报错"

        # 用例 5：外观锚点超过 11 项必须拦（R12 上界）
        (P / "001.txt").write_text(
            _good_prompt().replace(ANCHORS[1], "，".join(f"锚点{i}" for i in range(12))),
            encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "外观锚点超上限应报错"

        # 用例 6：缺身份特征必须拦（required 未写出）
        (P / "001.txt").write_text(
            _good_prompt().replace("红色盘扣上衣", "灰色毛衣"), encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "缺身份特征应报错"

        # 用例 7：否定句里的禁用词不算混入（R11 的负向排除）
        (P / "001.txt").write_text(
            _good_prompt().replace("红色发带", "红色发带, never a 绿色围巾"),
            encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 0, \
            "否定句里的禁用词不应触发 forbidden"
        (P / "001.txt").write_text(_good_prompt(), encoding="utf-8")

        # 用例 8：角色文件名出现在正文必须拦
        (P / "001.txt").write_text(_good_prompt() + "see 甲.png\n", encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "正文出现角色名应报错"

        # 用例 9：Picture 编号与角色数不符必须拦
        bad = _good_prompt(("甲", "乙")).replace("<Picture 2>", "<Picture 3>")
        (P / "002.txt").write_text(bad, encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["002"])) == 1, "Picture 编号错应报错"

        # 用例 10：替换句数量不足必须拦（R04）
        one_only = _good_prompt(("甲", "乙")).replace(
            f"，用 <Picture 2> 替换参考视频里那个{CLOTHES[2]}", "")
        (P / "002.txt").write_text(one_only, encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["002"])) == 1, "替换句缺失应报错"
        (P / "002.txt").write_text(_good_prompt(("甲", "乙")), encoding="utf-8")

        # 用例 11：空词必须拦
        (P / "002.txt").write_text(
            _good_prompt(("甲", "乙")).replace("。\n", "，8K cinematic。\n"),
            encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["002"])) == 1, "空词应报错"
        (P / "002.txt").write_text(_good_prompt(("甲", "乙")), encoding="utf-8")

        # 用例 12：缺音频句必须拦（R07）
        (P / "001.txt").write_text(
            _good_prompt().replace("；" + AUDIO_LINE, ""), encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "缺音频句应报错"

        # 用例 13：复述视觉内容必须拦（R15：分辨率/帧率/时长/时间戳/否定句）
        for extra in ("画面 1920x1080", "30fps", "时长 8 秒的片段",
                      "00:01.200 她转身", "画面不要出现文字"):
            (P / "001.txt").write_text(
                _good_prompt().replace("。\n", f"，{extra}。\n"), encoding="utf-8")
            assert run(argparse.Namespace(root=str(root), json=False,
                                          only=["001"])) == 1, \
                f"复述视觉内容应报错：{extra}"
        (P / "001.txt").write_text(_good_prompt(), encoding="utf-8")

        # 用例 14：有背景参考图时缺场景锚点句 / 机位跟随句必须拦（R16）
        cfg["backend"]["scene_picture"] = {"005": "场景图"}
        (root / "replica.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                           encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "缺场景替换句应报错"
        (P / "001.txt").write_text(_good_prompt(("甲",), scene=True), encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 0, "补齐场景句与机位句应通过"
        (P / "001.txt").write_text(
            _good_prompt(("甲",), scene=True).replace("；" + CAMERA_LINE, ""),
            encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "缺机位跟随句应报错"
        (P / "001.txt").write_text(_good_prompt(), encoding="utf-8")
        cfg["backend"].pop("scene_picture")
        (root / "replica.json").write_text(json.dumps(cfg, ensure_ascii=False),
                                           encoding="utf-8")

        # 用例 15：没有 prompt 文件的需生成段必须拦
        (root / "replica.json").write_text(json.dumps(
            {**cfg, "segments": cfg["segments"] + [
                {"id": "004", "frames": 24, "role": "甲"}]},
            ensure_ascii=False), encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["004"])) == 1, "缺提示词文件应报错"

        # 用例 16：外貌未配置时报 WARN 不阻断
        cfg2 = json.loads((root / "replica.json").read_text(encoding="utf-8"))
        cfg2["backend"]["roles"] = {}
        cfg2["segments"] = [s for s in cfg2["segments"] if s["id"] == "001"]
        (root / "replica.json").write_text(json.dumps(cfg2, ensure_ascii=False),
                                           encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 0, "未配置外貌应只 WARN"
        # 用例 17：R14 看片记录还是 TODO → 必须报错（提示词不能凭空写）
        (root / "分段生成用" / "001.txt").write_text(
            "【源片描述 · 001】\nTODO（看片后填）\n", encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "看片记录 TODO 应报错"
        # 用例 18：R14 看片记录缺失 → 必须报错
        (root / "分段生成用" / "001.txt").unlink()
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "缺看片记录应报错"
        # 用例 19：R13 源片描述被误放进 提示词/ → 必须报错
        (root / "分段生成用" / "001.txt").write_text(
            "两人并排站在舞台上，镜头缓慢后拉。", encoding="utf-8")
        (P / "001.txt").write_text("【源片描述 · 001】\n两人并排站着\n",
                                   encoding="utf-8")
        assert run(argparse.Namespace(root=str(root), json=False,
                                      only=["001"])) == 1, "源片描述误放应报错"
        print("selftest PASS（中文单段契约：合格单人/双人 / TODO×2 写法 / "
              "锚点下界·上界 / 缺特征 / 否定句豁免 / 角色名 / Picture 编号 / "
              "替换句缺失 / 空词 / 缺音频句 / 复述视觉内容 5 类 / "
              "场景锚点与机位句 / 缺文件 / 未配置外貌 / 看片记录 / 源片描述误放）")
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
