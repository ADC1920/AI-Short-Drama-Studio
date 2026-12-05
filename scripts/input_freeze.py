# -*- coding: utf-8 -*-
"""生成输入快照冻结（ai-short-drama-studio 技能）。

用途：生成前把「这一段用了哪些资产、各自的 sha256」冻结下来，执行时校验。
否则中途换图会导致产物与账本对不上，而事后无从查起。

行业依据（2026-12 调研 11 个项目）：
  - ai-fusion-video：提交前冻结 resourceId→version，不一致直接 409 拒绝提交供应商
  - waoowaoo：调用方只提交 resourceId + contentVersion，Task 开始后不得按路径重读
  - Jellyfish：input_snapshot 随 Task 落库

本脚本是文件系统版：不连供应商，只做「冻结/校验」两件事。

用法：
  python scripts/input_freeze.py freeze <分镜目录>            # 按账本+资产目录冻结
  python scripts/input_freeze.py check  <分镜目录>            # 校验当前资产是否与冻结一致
  python scripts/input_freeze.py status <分镜目录>            # 只看有没有冻结记录
  python scripts/input_freeze.py selftest

冻结文件：<分镜目录>/_inputs.json
  {
    "schema": 1, "frozen_at": "...",
    "assets": { "05_资产/角色/A_四视图.jpg": "<sha256>", ... },
    "shots": { "1": { "refs": ["05_资产/角色/A_四视图.jpg", ...], "prompt_sha256": "..." } }
  }

退出码：0=一致/成功，1=不一致（有资产变了），2=用法/路径错误，3=拒绝执行（无冻结记录）
"""
import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

LEDGER_NAME = "_ledger.json"
FREEZE_NAME = "_inputs.json"
IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sha256_file(p: Path):
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def project_root(shots: Path):
    """分镜目录 → 项目根。07_分镜/ → 上一级；07_分镜/第1集/ → 上两级。"""
    if shots.name.startswith("第") and shots.parent.name == "07_分镜":
        return shots.parent.parent
    if shots.name == "07_分镜":
        return shots.parent
    return shots.parent


def load_ledger(shots: Path):
    for cand in (shots / LEDGER_NAME, shots.parent / LEDGER_NAME):
        if cand.is_file():
            try:
                d = json.loads(cand.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                return None
            if d.get("kind") == "episode_ledger":
                return d
    return None


def resolve_asset(root: Path, ref: str):
    """把账本里的资产路径变成实际文件。相对项目根。"""
    p = Path(ref)
    if p.is_absolute():
        return p if p.is_file() else None
    cand = root / ref
    return cand if cand.is_file() else None


def build_freeze(shots: Path):
    """按账本 cast/scenes + 每镜 reference_indices 生成冻结内容。"""
    root = project_root(shots)
    ledger = load_ledger(shots)
    if ledger is None:
        return None, "找不到 _ledger.json（需先有账本才能冻结输入）"

    # 资产清单：cast / scenes 的图
    ref_map = {}          # reference_index -> 相对路径
    assets = {}
    for c in ledger.get("cast") or []:
        idx, rel = c.get("reference_index"), c.get("anchor_image")
        if idx and rel:
            ref_map[idx] = rel
            fp = resolve_asset(root, rel)
            assets[rel] = sha256_file(fp) if fp else None
    for sc in ledger.get("scenes") or []:
        idx, rel = sc.get("reference_index"), sc.get("plate_image")
        if idx and rel:
            ref_map[idx] = rel
            fp = resolve_asset(root, rel)
            assets[rel] = sha256_file(fp) if fp else None

    # 每镜引用了哪些资产
    per_shot = {}
    for ep in ledger.get("episodes") or []:
        for sh in ep.get("shots") or []:
            n = str(sh.get("shot_number"))
            pr = sh.get("prompt") or {}
            idxs = pr.get("reference_indices") or []
            refs = [ref_map[i] for i in idxs if i in ref_map]
            per_shot[n] = {"refs": refs,
                           "prompt_sha256": pr.get("sha256")}

    return {"schema": 1, "frozen_at": now_str(),
            "project": str(root),
            "assets": assets, "shots": per_shot}, None


def cmd_freeze(shots: Path):
    data, err = build_freeze(shots)
    if err:
        print(f"无法冻结：{err}")
        return 2
    missing = [k for k, v in data["assets"].items() if v is None]
    if missing:
        print("!! 以下资产文件不存在，先补齐再冻结：")
        for m in missing:
            print(f"   {m}")
        print("（冻结必须在资产齐备后进行，否则冻结的是「空引用」）")
        return 2
    fp = shots / FREEZE_NAME
    if fp.is_file():
        # 已冻结：覆盖前备份
        bak = shots / f"{FREEZE_NAME}.bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(fp, bak)
        print(f"已有冻结记录，旧版备份为 {bak.name}")
    fp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                  encoding="utf-8", newline="\n")
    print(f"已冻结 {len(data['assets'])} 项资产、{len(data['shots'])} 个镜头 → {fp.name}")
    for rel, sha in data["assets"].items():
        print(f"   {sha[:12]}…  {rel}")
    return 0


def cmd_check(shots: Path):
    fp = shots / FREEZE_NAME
    if not fp.is_file():
        print(f"拒绝校验：无冻结记录（{FREEZE_NAME}）。先跑 freeze。")
        return 3
    frozen = json.loads(fp.read_text(encoding="utf-8"))
    root = project_root(shots)
    changed, missing, added = [], [], []

    for rel, sha in (frozen.get("assets") or {}).items():
        cur = resolve_asset(root, rel)
        if cur is None:
            missing.append(rel)
        else:
            now_sha = sha256_file(cur)
            if now_sha != sha:
                changed.append((rel, sha, now_sha))

    # 新增资产（冻结后加进 cast/scenes 但没冻结的）
    data, _ = build_freeze(shots)
    if data:
        for rel in (data.get("assets") or {}):
            if rel not in (frozen.get("assets") or {}):
                added.append(rel)

    if not changed and not missing and not added:
        print(f"输入一致（冻结于 {frozen.get('frozen_at')}，{len(frozen.get('assets') or {})} 项资产）")
        return 0

    print("!! 输入已变化，拒绝继续生成：")
    for rel, old, new in changed:
        print(f"   [改] {rel}")
        print(f"        冻结 {old[:12]}… → 现在 {new[:12]}…")
    for rel in missing:
        print(f"   [缺] {rel}（冻结时有，现在找不到）")
    for rel in added:
        print(f"   [新] {rel}（冻结后新增，尚未纳入）")
    print("\n处理：确认这些变化是有意的 → 重跑 freeze 重新冻结；否则恢复原图。")
    return 1


def cmd_status(shots: Path):
    fp = shots / FREEZE_NAME
    if not fp.is_file():
        print("未冻结")
        return 3
    d = json.loads(fp.read_text(encoding="utf-8"))
    print(f"冻结于 {d.get('frozen_at')}")
    print(f"资产 {len(d.get('assets') or {})} 项 · 镜头 {len(d.get('shots') or {})} 个")
    return 0


def main():
    ap = argparse.ArgumentParser(description="生成输入快照冻结")
    ap.add_argument("cmd", nargs="?", choices=["freeze", "check", "status"])
    ap.add_argument("shots", nargs="?", help="分镜目录")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if not args.cmd or not args.shots:
        ap.print_help()
        return 2
    shots = Path(args.shots)
    if not shots.is_dir():
        print(f"目录不存在：{shots}")
        return 2
    return {"freeze": cmd_freeze, "check": cmd_check,
            "status": cmd_status}[args.cmd](shots)


def selftest():
    tmp = Path(tempfile.mkdtemp(prefix="if_st_"))
    try:
        shots = tmp / "07_分镜"
        assets_dir = tmp / "05_资产" / "角色"
        shots.mkdir(parents=True)
        assets_dir.mkdir(parents=True)
        img = assets_dir / "A.jpg"
        img.write_bytes(b"img-v1")

        def write_ledger():
            d = {"schema": 1, "kind": "episode_ledger",
                 "cast": [{"id": "A", "anchor_image": "05_资产/角色/A.jpg",
                           "reference_index": 1}],
                 "scenes": [],
                 "episodes": [{"episode": 1, "shots": [
                     {"shot_number": "1",
                      "prompt": {"reference_indices": [1], "sha256": "abc"}}]}]}
            (shots / LEDGER_NAME).write_text(
                json.dumps(d, ensure_ascii=False), encoding="utf-8")

        write_ledger()
        # 1 冻结成功
        assert cmd_freeze(shots) == 0
        assert (shots / FREEZE_NAME).is_file()

        # 2 未变 → 一致
        assert cmd_check(shots) == 0

        # 3 资产被改 → 不一致
        img.write_bytes(b"img-v2-changed")
        assert cmd_check(shots) == 1, "资产改动应报不一致"

        # 4 重新冻结后可过
        assert cmd_freeze(shots) == 0
        assert cmd_check(shots) == 0

        # 5 资产缺失 → 不一致
        img.unlink()
        assert cmd_check(shots) == 1, "资产缺失应报不一致"

        # 6 无冻结记录 → 拒绝
        (shots / FREEZE_NAME).unlink()
        assert cmd_check(shots) == 3, "无冻结记录应拒绝"

        # 7 资产不齐时拒绝冻结
        write_ledger()
        assert cmd_freeze(shots) == 2, "资产缺失时应拒绝冻结"

        print("input_freeze selftest: OK（7 项断言）")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
