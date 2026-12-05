# -*- coding: utf-8 -*-
"""集级账本机检（ai-short-drama-studio 技能）。

用途：`_ledger.json` 是分段视频的唯一审计入口，但长期没有脚本读取——
规范写了「拼接三硬条件」「审核结论记账本」，代码一行没执行。本脚本补上
这一层：只校验账本自身是否自洽，不判断创作内容好坏。

用法：
  python scripts/ledger_check.py <分镜目录或 _ledger.json>
  python scripts/ledger_check.py <项目目录>            # 递归找全部 _ledger.json
  python scripts/ledger_check.py <账本> --json
  python scripts/ledger_check.py selftest

判据（八条，全部可机检）：
  L1 账本可解析，schema/kind/episodes 齐
  L2 每个 shot 必需字段齐（shot_number/scene_id/intent_duration/actual_frames/
     actual_duration/chain/first_frame/prompt/versions/current/adopted/gate）
  L3 actual_frames 与 actual_duration 自洽（容差 0.001）；actual_frames<=345（H3 安全上限）
  L4 current 指向的版本存在于 versions[]，且 path 文件存在、sha256 匹配
  L5 adopted 为空表示未选定；非空时必须等于某个 approved 版本的标识
  L6 gate.decision=approved 时必须有 adopted；decision=pending 时 adopted 必须为空
  L7 first_frame 非空时文件必须存在
  L8 versions[] 里每个 path 要么在 视频段/ 要么标了 archived；archived 的不得在 视频段/

退出码：0=全过，1=有问题，2=用法/路径错误
"""
import argparse
import hashlib
import json
import re
import sys
import tempfile
from pathlib import Path

LEDGER_NAME = "_ledger.json"
GATE_VALUES = ("pending", "approved", "revise", "abandoned")
REVIEW_VALUES = ("pending", "approve", "reject")
MAX_FRAMES_SAFE = 345          # H3 17 对齐后 <=15s 的安全帧数
FPS = 24
DUR_TOL = 0.001

SHOT_REQUIRED = (
    "shot_number", "scene_id", "intent_duration", "actual_frames",
    "actual_duration", "chain", "first_frame", "prompt", "versions",
    "current", "adopted", "gate",
)


def sha256_file(p: Path):
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def find_ledgers(root: Path):
    """项目目录 → 全部 _ledger.json；单文件直接返回。"""
    if root.is_file():
        return [root]
    return sorted(root.rglob(LEDGER_NAME))


def rel(p: Path, base: Path):
    try:
        return str(p.relative_to(base)).replace("\\", "/")
    except ValueError:
        return str(p).replace("\\", "/")


def resolve_path(ledger_parent: Path, ref: str):
    """账本里的路径可能相对项目根，也可能相对分镜目录。依次试，返回首个存在的。

    基准顺序：项目根（账本在 07_分镜/ 下，根是它父目录的父目录）→ 分镜目录。
    两者都不存在时返回最后一个候选，供报错使用。
    """
    p = Path(ref)
    if p.is_absolute():
        return p
    cands = [ledger_parent.parent / ref, ledger_parent / ref]
    for c in cands:
        if c.is_file():
            return c
    return cands[-1]


def check_ledger(path: Path):
    """返回 (errors, warnings, summary)。错误阻断，警告不阻断。"""
    errors, warnings = [], []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as e:
        return [f"L1 账本无法解析：{e}"], [], {}

    base = path.parent
    # ---- L1 ----
    if not isinstance(data, dict):
        return ["L1 账本顶层必须是对象"], [], {}
    for k in ("schema", "kind", "episodes"):
        if k not in data:
            errors.append(f"L1 缺顶层字段 {k}")
    if data.get("kind") != "episode_ledger":
        warnings.append(f"L1 kind={data.get('kind')!r}，非 episode_ledger（可能是别的账本）")
    episodes = data.get("episodes")
    if not isinstance(episodes, list) or not episodes:
        return ["L1 episodes 必须是非空数组"], warnings, {}

    counter = {"shots": 0, "approved": 0, "pending": 0, "revise": 0,
               "abandoned": 0, "adopted": 0, "rejected": 0}

    for ep in episodes:
        ep_no = ep.get("episode", "?")
        shots = ep.get("shots") or []
        if not shots:
            warnings.append(f"L1 第{ep_no}集无 shots")
        for sh in shots:
            counter["shots"] += 1
            tag = f"第{ep_no}集 段{sh.get('shot_number', '?')}"

            # ---- L2 必需字段 ----
            miss = [k for k in SHOT_REQUIRED if k not in sh]
            if miss:
                errors.append(f"L2 {tag} 缺字段：{'、'.join(miss)}")
                continue

            # ---- L3 帧与时长自洽 ----
            frames = sh.get("actual_frames")
            adur = sh.get("actual_duration")
            if isinstance(frames, int) and isinstance(adur, (int, float)):
                expect = round(frames / FPS, 3)
                if abs(expect - float(adur)) > DUR_TOL:
                    errors.append(f"L3 {tag} actual_duration={adur} 与 actual_frames/24={expect} 不符")
                if frames > MAX_FRAMES_SAFE:
                    errors.append(f"L3 {tag} actual_frames={frames} 超 H3 安全上限 {MAX_FRAMES_SAFE}（15s）")
            else:
                errors.append(f"L3 {tag} actual_frames/actual_duration 类型不对")

            versions = sh.get("versions") or []
            # 版本标识集合：version 号 + path 都算合法标识
            ver_ids, ver_paths = set(), set()
            for v in versions:
                if isinstance(v, dict):
                    if "version" in v:
                        ver_ids.add(v["version"])
                    if v.get("path"):
                        ver_paths.add(v["path"])
                    vr = v.get("visual_review")
                    if vr is not None and vr not in REVIEW_VALUES:
                        errors.append(f"L2 {tag} versions 里 visual_review={vr!r} 不在 {REVIEW_VALUES}")

            # ---- L4 current 自洽 ----
            cur = sh.get("current")
            if cur:
                cid, cpath, csha = cur.get("version"), cur.get("path"), cur.get("sha256")
                if cid is not None and cid not in ver_ids:
                    errors.append(f"L4 {tag} current.version={cid} 不在 versions[]")
                if cpath and cpath not in ver_paths:
                    errors.append(f"L4 {tag} current.path={cpath} 不在 versions[]")
                if cpath:
                    fp = resolve_path(base, cpath)
                    if not fp.is_file():
                        errors.append(f"L4 {tag} current 指向的文件不存在：{cpath}")
                    elif csha:
                        actual = sha256_file(fp)
                        if actual != csha:
                            errors.append(f"L4 {tag} current.sha256 失配（账本 {csha[:12]}… / 实际 {actual[:12]}…）")

            # ---- L5/L6 adopted 与 gate ----
            adopted = sh.get("adopted")
            gate = sh.get("gate") if isinstance(sh.get("gate"), dict) else {}
            decision = gate.get("decision")
            if decision not in GATE_VALUES:
                errors.append(f"L6 {tag} gate.decision={decision!r} 不在 {GATE_VALUES}")
            counter[decision] = counter.get(decision, 0) + 1 if decision in counter else 0

            if adopted:
                counter["adopted"] += 1
                aid = adopted.get("version") if isinstance(adopted, dict) else None
                apath = adopted.get("path") if isinstance(adopted, dict) else None
                if aid is not None and aid not in ver_ids:
                    errors.append(f"L5 {tag} adopted.version={aid} 不在 versions[]")
                if apath and apath not in ver_paths:
                    errors.append(f"L5 {tag} adopted.path={apath} 不在 versions[]")
                # adopted 对应的那版必须是 approve
                target = aid if aid is not None else apath
                for v in versions:
                    if not isinstance(v, dict):
                        continue
                    if v.get("version") == target or v.get("path") == target:
                        if v.get("visual_review") != "approve":
                            errors.append(f"L5 {tag} adopted 的版本 visual_review={v.get('visual_review')!r}，未通过审核")
                        break

            if decision == "approved" and not adopted:
                errors.append(f"L6 {tag} gate=approved 但未记录 adopted（不能只标通过不指定采用哪版）")
            if decision in ("pending", "revise") and adopted:
                errors.append(f"L6 {tag} gate={decision} 但已有 adopted（未通过不应选定采用版本）")

            # ---- L7 首帧 ----
            ff = sh.get("first_frame")
            if ff:
                fp = resolve_path(base, ff)
                if not fp.is_file():
                    errors.append(f"L7 {tag} first_frame 不存在：{ff}")

            # ---- L8 版本归档一致性 ----
            for v in versions:
                if not isinstance(v, dict):
                    continue
                vp = v.get("path")
                if not vp:
                    continue
                in_active = "/视频段/" in vp.replace("\\", "/")
                archived = bool(v.get("archived"))
                if archived and in_active:
                    errors.append(f"L8 {tag} 标了 archived 但仍在 视频段/：{vp}")
                if not archived and not in_active:
                    warnings.append(f"L8 {tag} 版本不在 视频段/ 也未标 archived：{vp}")

    summary = dict(counter)
    summary["episodes"] = len(episodes)
    return errors, warnings, summary


def main():
    ap = argparse.ArgumentParser(description="集级账本机检")
    ap.add_argument("target", nargs="?", help="分镜目录 / 项目目录 / _ledger.json")
    ap.add_argument("--json", action="store_true", help="机读输出")
    ap.add_argument("--selftest", action="store_true", help="自检")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if not args.target:
        ap.print_help()
        return 2

    root = Path(args.target)
    if not root.exists():
        print(f"路径不存在：{root}")
        return 2

    ledgers = find_ledgers(root)
    if not ledgers:
        print(f"未找到 {LEDGER_NAME}：{root}")
        return 2

    all_err, all_warn, results = [], [], []
    for lp in ledgers:
        e, w, s = check_ledger(lp)
        results.append({"ledger": str(lp), "ok": not e, "errors": e,
                        "warnings": w, "summary": s})
        all_err += [f"{lp.name}: {x}" for x in e]
        all_warn += [f"{lp.name}: {x}" for x in w]

    ok = not all_err
    if args.json:
        print(json.dumps({"ok": ok, "results": results,
                          "errors": all_err, "warnings": all_warn},
                         ensure_ascii=False, indent=2))
    else:
        for r in results:
            s = r["summary"]
            print(f"\n{r['ledger']}")
            if s:
                print(f"  {s.get('shots', 0)} 段 · approved {s.get('approved', 0)} · "
                      f"pending {s.get('pending', 0)} · revise {s.get('revise', 0)} · "
                      f"abandoned {s.get('abandoned', 0)} · adopted {s.get('adopted', 0)}")
            for x in r["errors"]:
                print(f"  [ERROR] {x}")
            for x in r["warnings"]:
                print(f"  [WARN ] {x}")
            if not r["errors"] and not r["warnings"]:
                print("  全部通过")
        print()
        print("账本机检：通过" if ok else f"账本机检：{len(all_err)} 项错误")
    return 0 if ok else 1


def _base_shot(**over):
    """构造一份合规 shot 的最小样本。"""
    shot = {
        "shot_number": "1",
        "scene_id": "S-01@day",
        "intent_duration": 8.0,
        "actual_frames": 192,
        "actual_duration": 8.0,
        "chain": {"type": "none", "from": None},
        "first_frame": "07_分镜/首帧/段01/定稿.png",
        "prompt": {"path": "08_提示词/1.txt", "sha256": "a" * 12},
        "versions": [
            {"version": 1, "path": "07_分镜/视频段/段01_v001.mp4", "sha256": "b" * 64,
             "visual_review": "approve"}
        ],
        "current": {"version": 1, "path": "07_分镜/视频段/段01_v001.mp4", "sha256": "b" * 64},
        "adopted": {"version": 1, "path": "07_分镜/视频段/段01_v001.mp4"},
        "gate": {"decision": "approved", "note": "用户确认", "at": "2026-12-06T00:00:00+08:00"},
    }
    shot.update(over)
    return shot


def selftest():
    tmp = Path(tempfile.mkdtemp(prefix="lc_st_"))
    try:
        # 铺一个最小项目骨架
        seg = tmp / "07_分镜" / "视频段"
        ff = tmp / "07_分镜" / "首帧" / "段01"
        seg.mkdir(parents=True)
        ff.mkdir(parents=True)
        (ff / "定稿.png").write_bytes(b"png")
        vid = seg / "段01_v001.mp4"
        vid.write_bytes(b"video-bytes")
        real_sha = sha256_file(vid)

        def write_ledger(shot):
            d = {"schema": 1, "kind": "episode_ledger",
                 "episodes": [{"episode": 1, "shots": [shot]}]}
            p = tmp / "07_分镜" / LEDGER_NAME
            p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            return p

        good = _base_shot()
        good["versions"][0]["sha256"] = real_sha
        good["current"]["sha256"] = real_sha
        p = write_ledger(good)
        e, w, s = check_ledger(p)
        assert not e, f"合规样本应通过，实际报错：{e}"
        assert s["approved"] == 1 and s["adopted"] == 1, s

        # L3 帧与时长不符
        bad = _base_shot(actual_duration=9.0)
        bad["versions"][0]["sha256"] = real_sha
        bad["current"]["sha256"] = real_sha
        e, _, _ = check_ledger(write_ledger(bad))
        assert any("L3" in x and "不符" in x for x in e), e

        # L3 超帧上限
        bad = _base_shot(actual_frames=362, actual_duration=round(362 / 24, 3))
        bad["versions"][0]["sha256"] = real_sha
        bad["current"]["sha256"] = real_sha
        e, _, _ = check_ledger(write_ledger(bad))
        assert any("超 H3 安全上限" in x for x in e), e

        # L4 current sha 失配
        bad = _base_shot()
        bad["versions"][0]["sha256"] = real_sha
        bad["current"]["sha256"] = "f" * 64
        e, _, _ = check_ledger(write_ledger(bad))
        assert any("sha256 失配" in x for x in e), e

        # L6 gate=approved 但无 adopted
        bad = _base_shot(adopted=None)
        bad["versions"][0]["sha256"] = real_sha
        bad["current"]["sha256"] = real_sha
        e, _, _ = check_ledger(write_ledger(bad))
        assert any("未记录 adopted" in x for x in e), e

        # L6 gate=pending 但有 adopted
        bad = _base_shot(gate={"decision": "pending"})
        bad["versions"][0]["sha256"] = real_sha
        bad["current"]["sha256"] = real_sha
        e, _, _ = check_ledger(write_ledger(bad))
        assert any("未通过不应选定采用版本" in x for x in e), e

        # L5 adopted 指向未通过审核的版本
        bad = _base_shot()
        bad["versions"][0]["sha256"] = real_sha
        bad["versions"][0]["visual_review"] = "reject"
        bad["current"]["sha256"] = real_sha
        e, _, _ = check_ledger(write_ledger(bad))
        assert any("未通过审核" in x for x in e), e

        # L7 首帧不存在
        bad = _base_shot(first_frame="07_分镜/首帧/段01/不存在.png")
        bad["versions"][0]["sha256"] = real_sha
        bad["current"]["sha256"] = real_sha
        e, _, _ = check_ledger(write_ledger(bad))
        assert any("L7" in x for x in e), e

        # L8 标 archived 但仍在 视频段/
        bad = _base_shot()
        bad["versions"][0]["sha256"] = real_sha
        bad["versions"][0]["archived"] = True
        bad["current"]["sha256"] = real_sha
        e, _, _ = check_ledger(write_ledger(bad))
        assert any("L8" in x and "仍在" in x for x in e), e

        print("ledger_check selftest: OK（9 项断言）")
        return 0
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
