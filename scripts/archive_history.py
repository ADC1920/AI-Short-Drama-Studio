# -*- coding: utf-8 -*-
"""文档归档到 history（ai-short-drama-studio 技能）。

用途：`SKILL.md` 的修订模式写着「旧版移 00_project/history/」，但这条一直是
纸面规定——`init_project.py` 只建了目录，没有任何脚本往里搬文件。

补上这一层，并采用 huobao 的两条实用约束：
  - 每类型最多保留 10 条快照
  - 内容与上一条完全一致则跳过（不制造噪音快照）

用法：
  python scripts/archive_history.py <项目目录> <待归档文件>            # 干跑
  python scripts/archive_history.py <项目目录> <待归档文件> --apply    # 执行
  python scripts/archive_history.py <项目目录> --list                 # 看现有快照
  python scripts/archive_history.py selftest

归档规则：
  1 目标文件必须存在且非空
  2 与同类型最新快照内容一致 → 跳过（不产生重复快照）
  3 归档路径：<项目>/02_项目文档/history/<类型>/<原文件名>.bak-YYYYMMDD-HHMMSS
  4 超过 10 条 → 淘汰最旧的（移到 history/_pruned/，不删）
  5 原文件保留不动（归档是复制，不是移动——修订模式要能继续在原位改）

退出码：0=成功/跳过，1=有问题，2=用法/路径错误
"""
import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

MAX_KEEP = 10            # 每类型最多保留快照数
HISTORY_DIRNAME = "history"
PRUNED = "_pruned"


def now_stamp():
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def sha256_file(p: Path):
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def history_root(project: Path):
    """项目文档目录 → 其下 history/。兼容带序与不带序两种命名。"""
    for name in ("02_项目文档", "00_project", "项目文档"):
        d = project / name
        if d.is_dir():
            return d / HISTORY_DIRNAME
    # 都没有时按新命名建
    return project / "02_项目文档" / HISTORY_DIRNAME


def type_dir(hroot: Path, src: Path):
    """按父目录名 + 扩展名分类，避免所有快照混在一起。"""
    kind = src.parent.name or "root"
    return hroot / f"{kind}-{src.suffix.lstrip('.') or 'file'}"


def existing_snaps(d: Path, fname: str):
    """同类型里属于同一原文件的快照，按时间升序。"""
    if not d.is_dir():
        return []
    pat = f"{fname}.bak-"
    return sorted([p for p in d.iterdir() if p.is_file() and p.name.startswith(pat)],
                  key=lambda p: p.name)


def latest_sha(snaps):
    if not snaps:
        return None
    return sha256_file(snaps[-1])


def cmd_list(project: Path):
    hroot = history_root(project)
    if not hroot.is_dir():
        print(f"无 history 目录：{hroot}")
        return 0
    total = 0
    for d in sorted(p for p in hroot.iterdir() if p.is_dir() and p.name != PRUNED):
        snaps = [p for p in d.iterdir() if p.is_file()]
        if not snaps:
            continue
        print(f"\n{d.name}（{len(snaps)} 条）")
        for s in sorted(snaps, key=lambda x: x.name):
            print(f"   {s.name}")
        total += len(snaps)
    print(f"\n共 {total} 条快照")
    return 0


def cmd_archive(project: Path, src: Path, apply: bool):
    if not src.is_file():
        print(f"文件不存在：{src}")
        return 2
    if src.stat().st_size == 0:
        print(f"拒绝归档空文件：{src}")
        return 1

    hroot = history_root(project)
    d = type_dir(hroot, src)
    snaps = existing_snaps(d, src.name)

    cur_sha = sha256_file(src)
    prev_sha = latest_sha(snaps)
    if prev_sha and cur_sha == prev_sha:
        print(f"跳过：{src.name} 与最新快照内容一致（{cur_sha[:12]}…），不制造重复快照")
        return 0

    dst = d / f"{src.name}.bak-{now_stamp()}"
    n = 1
    while dst.exists():
        dst = d / f"{src.name}.bak-{now_stamp()}-{n}"
        n += 1

    print(f"归档：{src.name}")
    print(f"  来源 sha256 {cur_sha[:16]}…")
    print(f"  目标 {dst}")
    print(f"  同类型现有 {len(snaps)} 条，归档后 {len(snaps) + 1} 条（上限 {MAX_KEEP}）")

    to_prune = []
    if len(snaps) + 1 > MAX_KEEP:
        overflow = len(snaps) + 1 - MAX_KEEP
        to_prune = snaps[:overflow]
        print(f"  超出上限，需淘汰最旧 {overflow} 条 → 移到 {PRUNED}/")
        for p in to_prune:
            print(f"    - {p.name}")

    if not apply:
        print("\n干跑：加 --apply 执行（复制，不移动原文件）")
        return 0

    d.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    print(f"\n已归档 → {dst}")

    if to_prune:
        pdir = hroot / PRUNED
        pdir.mkdir(parents=True, exist_ok=True)
        for p in to_prune:
            shutil.move(str(p), str(pdir / p.name))
        print(f"已淘汰 {len(to_prune)} 条 → {pdir}（移动不是删除）")

    print("原文件保留在原位（归档是复制，修订可继续在原位改）。")
    return 0


def main():
    ap = argparse.ArgumentParser(description="文档归档到 history")
    ap.add_argument("project", nargs="?", help="项目目录")
    ap.add_argument("file", nargs="?", help="待归档文件")
    ap.add_argument("--apply", action="store_true", help="执行归档（默认干跑）")
    ap.add_argument("--list", action="store_true", help="列出已有快照")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if not args.project:
        ap.print_help()
        return 2
    project = Path(args.project)
    if not project.is_dir():
        print(f"项目目录不存在：{project}")
        return 2
    if args.list:
        return cmd_list(project)
    if not args.file:
        ap.print_help()
        return 2
    return cmd_archive(project, Path(args.file), args.apply)


def selftest():
    tmp = Path(tempfile.mkdtemp(prefix="ah_st_"))
    try:
        project = tmp / "proj"
        doc = project / "04_剧本" / "第1集"
        doc.mkdir(parents=True)
        src = doc / "剧本.md"
        src.write_text("# 第1集\n第一版内容\n", encoding="utf-8")

        # 1 首次归档成功
        assert cmd_archive(project, src, apply=True) == 0
        hroot = history_root(project)
        d = type_dir(hroot, src)
        snaps = existing_snaps(d, src.name)
        assert len(snaps) == 1, [p.name for p in snaps]
        # 原文件仍在
        assert src.is_file(), "归档不应移动原文件"

        # 2 内容未变 → 跳过
        assert cmd_archive(project, src, apply=True) == 0
        assert len(existing_snaps(d, src.name)) == 1, "内容相同时不应新增快照"

        # 3 内容变化 → 新增
        src.write_text("# 第1集\n第二版内容\n", encoding="utf-8")
        assert cmd_archive(project, src, apply=True) == 0
        assert len(existing_snaps(d, src.name)) == 2

        # 4 上限淘汰：造 12 版
        for i in range(12):
            src.write_text(f"# 第1集\n版本 {i}\n", encoding="utf-8")
            cmd_archive(project, src, apply=True)
        live = existing_snaps(d, src.name)
        assert len(live) == MAX_KEEP, f"应保留 {MAX_KEEP} 条，实际 {len(live)}"
        pruned = hroot / PRUNED
        assert pruned.is_dir(), "应有淘汰目录"
        assert len([p for p in pruned.iterdir() if p.is_file()]) >= 2, "淘汰的应移走"

        # 5 空文件拒绝
        empty = doc / "空的.md"
        empty.write_text("", encoding="utf-8")
        assert cmd_archive(project, empty, apply=False) == 1

        print("archive_history selftest: OK（5 项断言）")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
