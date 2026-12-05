# -*- coding: utf-8 -*-
"""废弃区清理自保（ai-short-drama-studio 技能）。

用途：`07_分镜/废弃/` 会随时间堆积。清理一旦算错引用集就会误删素材——
wind-comic 真发生过：保护名单正则从 URL 编码路径抽出 `2Ffinal-xxx.mp4`，
导致 534 个素材被误删。本脚本的核心不是「删得更狠」，而是「该停手时停手」。

铁律：**少清一次磁盘是可逆的，删错文件不是。**

用法：
  python scripts/cleanup_guard.py <分镜目录>                 # 只报告，不动文件
  python scripts/cleanup_guard.py <分镜目录> --apply         # 执行移动（不是删除）
  python scripts/cleanup_guard.py <分镜目录> --apply --days 30
  python scripts/cleanup_guard.py <分镜目录> --json
  python scripts/cleanup_guard.py selftest

判据（C1-C5）：
  C1 废弃区内每个文件必须能在账本里找到归档记录（versions[].archived）
  C2 若废弃区「有文件但一个都找不到账本记录」→ 引用集几乎必然算错，停机
  C3 被 current/adopted 引用的文件绝不能出现在废弃区
  C4 未满 --days 天（默认 30）的归档目录不处理
  C5 目标清理目录必须非空且全部文件通过 C1/C3 才动

动作：把可清理的文件移到 `<项目>/_cleanup_held/<日期>/`（不是删除），
      并写 `清理底账.md` 记录每一项。真删由人工在确认后执行。

退出码：0=无需清理或已安全移动，1=检测到危险暂停，2=用法错误
"""
import argparse
import json
import shutil
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

LEDGER_NAME = "_ledger.json"
TRASH_DIR = "废弃"
HOLD_DIR = "_cleanup_held"


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_ledger(shots: Path):
    """分镜目录或项目根下的账本。"""
    for cand in (shots / LEDGER_NAME, shots.parent / LEDGER_NAME):
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                return None
            if data.get("kind") == "episode_ledger":
                return data
    return None


def collect_refs(ledger):
    """从账本抽出三组文件名：受保护（current/adopted）、已归档（archived）、全部版本。"""
    protected, archived, all_versions = set(), set(), set()
    for ep in ledger.get("episodes") or []:
        for sh in ep.get("shots") or []:
            for key in ("current", "adopted"):
                obj = sh.get(key)
                if isinstance(obj, dict) and obj.get("path"):
                    protected.add(Path(obj["path"]).name)
            for v in sh.get("versions") or []:
                if not isinstance(v, dict) or not v.get("path"):
                    continue
                name = Path(v["path"]).name
                all_versions.add(name)
                if v.get("archived"):
                    archived.add(name)
    return protected, archived, all_versions


def plan_cleanup(shots: Path, days: int):
    """返回 (可移列表, 需停手的问题列表, 跳过原因列表)。"""
    trash = shots / TRASH_DIR
    if not trash.is_dir():
        return [], [], ["无废弃目录"]

    ledger = load_ledger(shots)
    if ledger is None:
        return [], ["C2 找不到账本：无法确认废弃区文件的来源，拒绝清理"], []

    protected, archived, all_versions = collect_refs(ledger)

    # 收集废弃区全部文件
    files = [p for p in trash.rglob("*") if p.is_file() and p.name.endswith(".mp4")]
    if not files:
        return [], [], ["废弃区无 mp4"]

    # C2：有文件但一个都找不到账本记录 → 引用集算错
    known = [f for f in files if f.name in all_versions]
    if not known:
        return [], [f"C2 废弃区有 {len(files)} 个 mp4，但账本里一个都找不到——"
                    f"引用集几乎必然算错，停手（少清一次可逆，删错不是）"], []
    unknown = [f for f in files if f.name not in all_versions]
    if unknown:
        return [], [f"C2 废弃区有 {len(unknown)} 个文件不在账本任何版本里："
                    + "、".join(x.name for x in unknown[:5])
                    + ("…" if len(unknown) > 5 else "")], []

    # C3：受保护文件混进废弃区
    leaked = [f for f in files if f.name in protected]
    if leaked:
        return [], [f"C3 受保护文件出现在废弃区（current/adopted 仍指向它）："
                    + "、".join(x.name for x in leaked[:5])], []

    # C4：按归档日期过滤（目录名形如 20261205）
    cutoff = datetime.now() - timedelta(days=days)
    movable, skipped = [], []
    for f in files:
        date_dir = f.parent.name
        try:
            d = datetime.strptime(date_dir, "%Y%m%d")
        except ValueError:
            skipped.append(f"{f.name}：父目录非日期格式，跳过")
            continue
        if d > cutoff:
            skipped.append(f"{f.name}：未满 {days} 天，跳过")
            continue
        if f.name not in archived:
            skipped.append(f"{f.name}：账本未标 archived，跳过（可能是手工放错的）")
            continue
        movable.append(f)

    return movable, [], skipped


def apply_cleanup(shots: Path, movable):
    """把可移文件移到 <项目>/_cleanup_held/<日期>/，不删除。"""
    project = shots.parent.parent if shots.name != TRASH_DIR else shots.parent
    hold = project / HOLD_DIR / datetime.now().strftime("%Y%m%d")
    hold.mkdir(parents=True, exist_ok=True)
    moved = []
    for f in movable:
        dst = hold / f.name
        n = 1
        while dst.exists():
            dst = hold / f"{f.stem}_{n}{f.suffix}"
            n += 1
        shutil.move(str(f), str(dst))
        moved.append((f, dst))
    # 写底账
    md = hold / "清理底账.md"
    lines = [f"# 清理底账 · {datetime.now().strftime('%Y%m%d')}", "",
             f"> 由 cleanup_guard.py 生成于 {now_str()}",
             "> **这里是移动不是删除**。确认无误后由人工删除本目录。", "",
             "| 原文件 | 移到 | 时间 |", "|---|---|---|"]
    for src, dst in moved:
        lines.append(f"| {src.name} | {dst.name} | {now_str()} |")
    md.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return moved, hold


def main():
    ap = argparse.ArgumentParser(description="废弃区清理自保")
    ap.add_argument("shots", nargs="?", help="分镜目录（含 废弃/）")
    ap.add_argument("--days", type=int, default=30, help="归档多少天后才可清理（默认 30）")
    ap.add_argument("--apply", action="store_true", help="执行移动（不删）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if not args.shots:
        ap.print_help()
        return 2

    shots = Path(args.shots)
    if not shots.is_dir():
        print(f"目录不存在：{shots}")
        return 2

    movable, hazards, skipped = plan_cleanup(shots, args.days)

    if args.json:
        print(json.dumps({"movable": [str(x) for x in movable],
                          "hazards": hazards, "skipped": skipped,
                          "applied": False}, ensure_ascii=False, indent=2))
        return 1 if hazards else 0

    if hazards:
        print("!! 已停手，不动任何文件：")
        for h in hazards:
            print(f"   {h}")
        return 1

    print(f"可清理：{len(movable)} 个文件（归档超过 {args.days} 天且账本标 archived）")
    for f in movable:
        print(f"   {f.relative_to(shots)}")
    if skipped:
        print(f"跳过：{len(skipped)} 项")
        for s in skipped[:10]:
            print(f"   {s}")
        if len(skipped) > 10:
            print(f"   …还有 {len(skipped) - 10} 项")

    if not args.apply:
        print("\n干跑：加 --apply 移到 _cleanup_held/（不是删除）")
        return 0
    if not movable:
        print("\n无可清理文件。")
        return 0

    moved, hold = apply_cleanup(shots, movable)
    print(f"\n已移动 {len(moved)} 个文件 → {hold}")
    print("注意：这是移动不是删除。确认无误后由人工删除该目录。")
    return 0


def selftest():
    tmp = Path(tempfile.mkdtemp(prefix="cg_st_"))
    try:
        shots = tmp / "07_分镜"
        trash = shots / "废弃" / "20200101"   # 老日期，必然超过 30 天
        trash.mkdir(parents=True)
        (trash / "段01_v001.mp4").write_bytes(b"old")
        (trash / "段02_v001.mp4").write_bytes(b"old2")

        def write_ledger(archived_names, extra_versions=None):
            versions = [{"version": 1, "path": f"07_分镜/废弃/20200101/{n}",
                         "archived": True} for n in archived_names]
            versions += extra_versions or []
            d = {"schema": 1, "kind": "episode_ledger",
                 "episodes": [{"episode": 1, "shots": [
                     {"shot_number": "1", "versions": versions,
                      "current": {"path": "07_分镜/视频段/段01_v002.mp4"},
                      "adopted": {"path": "07_分镜/视频段/段01_v002.mp4"},
                      "gate": {"decision": "approved"}}]}]}
            (shots / LEDGER_NAME).write_text(
                json.dumps(d, ensure_ascii=False), encoding="utf-8")

        # C2：有文件但账本没有 → 停手
        write_ledger([], [{"version": 2, "path": "07_分镜/视频段/段01_v002.mp4"}])
        movable, hazards, _ = plan_cleanup(shots, 30)
        assert not movable and hazards, f"应停手：{movable} {hazards}"
        assert any("C2" in h for h in hazards), hazards

        # 合规：账本标 archived → 可移
        write_ledger(["段01_v001.mp4", "段02_v001.mp4"],
                     [{"version": 2, "path": "07_分镜/视频段/段01_v002.mp4"}])
        movable, hazards, _ = plan_cleanup(shots, 30)
        assert not hazards, hazards
        assert len(movable) == 2, [str(x) for x in movable]

        # C3：受保护文件混进废弃区 → 停手
        write_ledger(["段01_v001.mp4", "段02_v001.mp4"],
                     [{"version": 2, "path": "07_分镜/视频段/段01_v002.mp4"}])
        led = json.loads((shots / LEDGER_NAME).read_text(encoding="utf-8"))
        led["episodes"][0]["shots"][0]["current"]["path"] = "07_分镜/废弃/20200101/段01_v001.mp4"
        (shots / LEDGER_NAME).write_text(json.dumps(led, ensure_ascii=False), encoding="utf-8")
        movable, hazards, _ = plan_cleanup(shots, 30)
        assert any("C3" in h for h in hazards), hazards

        # C4：未满天数 → 跳过
        write_ledger(["段01_v001.mp4", "段02_v001.mp4"],
                     [{"version": 2, "path": "07_分镜/视频段/段01_v002.mp4"}])
        recent = datetime.now().strftime("%Y%m%d")
        (shots / "废弃" / recent).mkdir(parents=True)
        (shots / "废弃" / recent / "段03_v001.mp4").write_bytes(b"new")
        led = json.loads((shots / LEDGER_NAME).read_text(encoding="utf-8"))
        led["episodes"][0]["shots"][0]["versions"].append(
            {"version": 3, "path": f"07_分镜/废弃/{recent}/段03_v001.mp4", "archived": True})
        (shots / LEDGER_NAME).write_text(json.dumps(led, ensure_ascii=False), encoding="utf-8")
        movable, hazards, _ = plan_cleanup(shots, 30)
        assert not hazards, hazards
        assert all("段03" not in str(x) for x in movable), [str(x) for x in movable]

        # apply：移动不删除
        moved, hold = apply_cleanup(shots, movable)
        assert moved and hold.is_dir()
        assert (hold / "清理底账.md").is_file()
        assert not (trash / "段01_v001.mp4").exists(), "原位置应已移走"

        print("cleanup_guard selftest: OK（5 项断言）")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
