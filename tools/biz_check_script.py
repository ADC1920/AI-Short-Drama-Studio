#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分镜脚本句法机检（只读）。

用途：在生成视频前检查分镜脚本是否漏掉必备句，避免等生成出问题才发现。
对象：走秀分镜提示词脚本 md 源稿（开场 1 条 + 逐镜 LOOK 段）。

检查项分两级：
  FAIL  必备项，缺失会导致生成偏离设计（素材绑定、机位、时序、色调、画幅、长度、@图编号）
  WARN  建议项，缺失不阻断但值得补（连续单镜头声明、素材职责、多角度防护）

用法：
  python tools/biz_check_script.py --latest
  python tools/biz_check_script.py "源稿/<分镜脚本>.md"
  python tools/biz_check_script.py <脚本.md> --max-chars 4000 --quiet

退出码：0 = 无 FAIL；1 = 有 FAIL；2 = 文件或格式错误。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

MAX_CHARS_DEFAULT = 4000  # 本地 CLI 实测口径；第三方有 5000 说法，以界面为准

REQUIRED = {
    "scene": ("场景", ["场景参考", "场景锁定句", "S-01"]),
    "bind": ("素材绑定", ["@图1"]),
    "camera": ("机位指令", ["镜头语言", "镜头"]),
    "order": ("顺序式时序", ["开场", "随后", "接着", "最后"]),
    "tone": ("色调统一", ["色调"]),
    "quality": ("画质稳定", ["不模糊", "不闪烁", "不跳帧"]),
    "negative": ("负面约束", ["不出现", "不要", "禁止"]),
}

# 全脚本级检查：参数段（1.1）必须写清的项目
GLOBAL = {
    "frame": ("画幅口径", ["9:16"]),
    "duration": ("单镜时长口径", ["5 秒", "5秒"]),
    "resolution": ("分辨率口径", ["720"]),
}

WARN = {
    "single_shot": ("连续单镜头声明", ["连续长镜头", "不切镜", "中途不切"]),
    "same_person": ("多角度设定图防护", ["同一个人", "各角度"]),
    "duty": ("素材职责不重叠", ["只使用", "只控制", "职责"]),
}

LOOK_RE = re.compile(r"^\*\*LOOK\s*(\d{1,2})\b")
OPEN_RE = re.compile(r"^\*\*镜\s*0\s*[·・]?\s*开场")
IMAGE_REF_RE = re.compile(r"@图\s*(\d+)")


class Shot:
    def __init__(self, label: str, index: int | None, prompt: str, body: str):
        self.label = label
        self.index = index
        self.prompt = prompt
        self.body = body


def extract_shots(text: str) -> list[Shot]:
    lines = text.splitlines()
    shots: list[Shot] = []
    current: dict | None = None
    active = False

    def flush() -> None:
        if not current:
            return
        prompt = pick_prompt(current["lines"])
        shots.append(
            Shot(current["label"], current["index"], prompt, "\n".join(current["lines"]))
        )

    for raw in lines:
        line = raw.strip()
        if line.startswith("## "):
            if line.startswith("## 2") or line.startswith("## 3"):
                active = True
                continue
            if line.startswith("## 4") or line.startswith("## 5"):
                break
            active = False
            continue
        if not active:
            continue
        m = LOOK_RE.match(line)
        if m:
            flush()
            current = {"label": f"LOOK {int(m.group(1)):02d}", "index": int(m.group(1)), "lines": []}
            continue
        if OPEN_RE.match(line):
            flush()
            current = {"label": "开场", "index": 0, "lines": []}
            continue
        if current is not None:
            current["lines"].append(line)
    flush()
    shots.sort(key=lambda s: (s.index if s.index is not None else 99))
    return shots


def global_section(text: str) -> str:
    """取 1.1 生成参数段，供全脚本级口径检查。"""
    lines = text.splitlines()
    out: list[str] = []
    active = False
    for raw in lines:
        line = raw.strip()
        if line.startswith("### 1.1"):
            active = True
            continue
        if active and line.startswith("### "):
            break
        if active:
            out.append(line)
    return "\n".join(out)


def pick_prompt(lines: list[str]) -> str:
    candidates = []
    for line in lines:
        s = line.strip()
        if not s or s.startswith("**") or s.startswith("参考素材") or s.startswith("用法"):
            continue
        if s.startswith("|") or s.startswith("-") or s.startswith(">"):
            continue
        if len(s) >= 200:
            candidates.append(s)
    return max(candidates, key=len) if candidates else ""


def check_shot(shot: Shot, max_chars: int) -> tuple[list[str], list[str]]:
    fails: list[str] = []
    warns: list[str] = []
    prompt = shot.prompt

    if not prompt:
        return [f"{shot.label}: 未找到提示词正文（长度 >=200 的独立段落）"], []

    if len(prompt) > max_chars:
        fails.append(f"{shot.label}: 提示词 {len(prompt)} 字符，超过 {max_chars} 上限")

    for key, (name, tokens) in REQUIRED.items():
        if key == "order":
            hits = sum(1 for t in tokens if t in prompt)
            need = 2 if shot.index == 0 else 2
            if hits < need:
                fails.append(f"{shot.label}: 顺序式时序不足（命中 {hits}/{need}，需要开场/随后/接着/最后）")
            continue
        if key == "camera" and shot.index == 0:
            continue  # 开场没有「镜头语言（本镜为…）」标记，含「镜头」即可
        if not any(t in prompt for t in tokens):
            fails.append(f"{shot.label}: 缺少{name}（{'/'.join(tokens)}）")

    refs = sorted({int(n) for n in IMAGE_REF_RE.findall(prompt)})
    if refs:
        expect = list(range(1, max(refs) + 1))
        if refs != expect:
            fails.append(f"{shot.label}: @图编号不连续 {refs}，应为 {expect}")
        if len(refs) > 9:
            fails.append(f"{shot.label}: @图引用 {len(refs)} 张，超过 9 张上限")

    for key, (name, tokens) in WARN.items():
        if not any(t in prompt for t in tokens):
            warns.append(f"{shot.label}: 建议补{name}（{'/'.join(tokens)}）")

    return fails, warns


def find_latest(root: Path) -> Path | None:
    """在承载根 源稿/ 下找版本号最大的分镜脚本。"""
    src = root / "源稿"
    if not src.is_dir():
        return None
    best: tuple[tuple[int, float], Path] | None = None
    for p in src.glob("*分镜提示词脚本v*.md"):
        m = re.search(r"脚本v(\d+)", p.stem)
        if not m:
            continue
        key = (int(m.group(1)), p.stat().st_mtime)
        if best is None or key > best[0]:
            best = (key, p)
    return best[1] if best else None


def selftest() -> int:
    """负向用例：证明检查器能拦住缺句、@图跳号与超长。"""
    base = find_latest(Path(__file__).resolve().parent.parent)
    if base is None:
        print("[FAIL] selftest: 未找到分镜脚本")
        return 1
    text = base.read_text(encoding="utf-8")
    shots = extract_shots(text)
    look = next((s for s in shots if s.index not in (0, None)), None)
    if look is None or not look.prompt:
        print("[FAIL] selftest: 未取到 LOOK 提示词")
        return 1

    prompt = look.prompt
    cases = [
        ("drop_tone", prompt.replace("色调", ""), "缺少色调统一"),
        ("image_gap", re.sub(r"@图1\b", "@图4", prompt, count=1), "@图编号不连续"),
        ("too_long", prompt + "补" * (MAX_CHARS_DEFAULT + 1), "超过 4000 上限"),
    ]
    ok = True
    for name, variant, want in cases:
        probe = Shot(look.label, look.index, variant, "")
        fails, _ = check_shot(probe, MAX_CHARS_DEFAULT)
        hit = any(want in f for f in fails)
        print(f"[{'OK' if hit else 'FAIL'}] selftest {name}: 期望命中「{want}」")
        ok = ok and hit
    print("selftest：PASS" if ok else "selftest：FAIL")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="分镜脚本句法机检（只读）")
    ap.add_argument("script", nargs="?", help="分镜脚本 md 路径；与 --latest 二选一")
    ap.add_argument("--latest", action="store_true", help="自动取 源稿/ 下版本号最大的分镜脚本")
    ap.add_argument("--selftest", action="store_true", help="跑三个负向用例验证判别力")
    ap.add_argument("--max-chars", type=int, default=MAX_CHARS_DEFAULT, help="单条提示词字符上限")
    ap.add_argument("--quiet", action="store_true", help="只输出问题与结论")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    if args.latest:
        path = find_latest(Path(__file__).resolve().parent.parent)
        if path is None:
            print("[错误] 源稿/ 下未找到分镜提示词脚本")
            return 2
    elif args.script:
        path = Path(args.script)
    else:
        print("[错误] 需要给出脚本路径，或使用 --latest")
        return 2
    if not path.is_file():
        print(f"[错误] 文件不存在：{path}")
        return 2
    text = path.read_text(encoding="utf-8", errors="replace")
    shots = extract_shots(text)
    if not shots:
        print("[错误] 未解析到镜头。请确认脚本含「## 3 LOOK」段与 **LOOK NN** 标题。")
        return 2

    all_fails: list[str] = []
    all_warns: list[str] = []

    gsec = global_section(text)
    if not gsec:
        all_fails.append("未找到 1.1 生成参数段，无法核对画幅、时长与分辨率口径")
    else:
        for key, (name, tokens) in GLOBAL.items():
            if not any(t in gsec for t in tokens):
                all_fails.append(f"全脚本 1.1: 缺少{name}（{'/'.join(tokens)}）")

    looks = [s.index for s in shots if s.index not in (None, 0)]
    if looks:
        expect = list(range(1, max(looks) + 1))
        if sorted(looks) != expect:
            all_fails.append(f"LOOK 镜号不连续：{sorted(looks)}，应为 {expect}")
    if not any(s.index == 0 for s in shots):
        all_fails.append("缺少开场镜头（**镜 0 · 开场**）")

    for shot in shots:
        f, w = check_shot(shot, args.max_chars)
        all_fails.extend(f)
        all_warns.extend(w)

    if not args.quiet:
        print("== 分镜脚本机检 ==")
        print(f"文件：{path}")
        print(f"镜数：{len(shots)}（开场 {sum(1 for s in shots if s.index == 0)}，LOOK {len(looks)}）")
        print(f"单条上限：{args.max_chars} 字符")
        print()

    for item in all_fails:
        print(f"[FAIL] {item}")
    for item in all_warns:
        print(f"[WARN] {item}")

    print()
    if all_fails:
        print(f"结果：FAIL（{len(all_fails)} 项必修，{len(all_warns)} 项建议）")
        return 1
    print(f"结果：PASS（{len(all_warns)} 项建议）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
