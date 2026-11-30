# -*- coding: utf-8 -*-
"""docx 表格列宽按内容重排（article-format 生成后的固定后处理）。

md2docx 用 python-docx 默认自动布局，Word 分配列宽常把长文本列（运镜、内容）
压到每行六七字，短列却留大片空白。本脚本按内容实测宽度重算：

1. 权重 = 该列所有单元格的最大显示宽度（中文按 2、其他按 1）；
2. 下限 = 该列最长不可断片段（无空格的英文/编号串）宽度 + 1，防 @名称被折断；
3. 列宽下限 1.1cm，剩余宽度按权重分配，总宽取页面可用宽度；
4. 写死 tblLayout=fixed、tblW、gridCol 与每个单元格 tcW。

用法：python fit_table_columns.py <docx路径> [--width-cm 15.92] [--dry-run]
     [--widths "1:2.2,5.5,8.2;4:2.0,2.0,8.2,4.7"]   指定第 N 张表（从 1 起）的列宽，分号分隔多表，其余按内容分配
     python fit_table_columns.py --selftest
"""
import re
import sys
import tempfile

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Cm
from docx.table import Table

DEFAULT_WIDTH_CM = 15.92  # A4 21cm - 左右各 2.54cm
MIN_COL_CM = 2.5          # 中文列下限：容纳 5 个字＋单元格内边距，防短标签被拆行
CJK_FLOOR_CHARS = 12      # 中文列下限按最长内容计，最多 12 字（更长的句子必然换行，不占整列宽）


def _display_width(text):
    """中文与全角按 2，其余按 1。"""
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in text)


def _longest_token(text):
    """不可断片段的下限宽度：@素材名整串、西文串、以及不超过 8 字的中文短语。"""
    at_tokens = re.findall(r"@[^\s，。、；：（）()【】「」/|]+", text)
    west = re.findall(r"[A-Za-z0-9_./\-+]+", text)
    cjk = re.findall(r"[\u4e00-\u9fff]{2,}", text)
    widths = [_display_width(t) for t in at_tokens + west]
    widths += [min(_display_width(t), CJK_FLOOR_CHARS * 2) for t in cjk]
    return max(widths + [1])


def _column_stats(table):
    ncols = len(table.columns)
    max_w = [1] * ncols
    max_tok = [1] * ncols
    for row in table.rows:
        for j, cell in enumerate(row.cells[:ncols]):
            text = cell.text.strip()
            if not text:
                continue
            max_w[j] = max(max_w[j], _display_width(text))
            max_tok[j] = max(max_tok[j], _longest_token(text))
    return max_w, max_tok


def _allocate(max_w, max_tok, total_cm):
    n = len(max_w)
    # 下限：该列最长内容宽度（中文按 12 字封顶，超长句必然折行），
    # 保证短列内不出现「末行只剩一个字」的孤字。
    floors = [max(MIN_COL_CM, min(w, CJK_FLOOR_CHARS * 2) * 0.21 + 0.4)
              for w in max_w]
    if MIN_COL_CM * n >= total_cm:
        return [total_cm / n] * n
    # 每列先拿 MIN，余量按「超出 MIN 的下限」比例分（下限被压缩时不至于均分）
    extra = total_cm - MIN_COL_CM * n
    weights = [max(0.0, f - MIN_COL_CM) for f in floors]
    weight_sum = sum(weights)
    if weight_sum == 0:
        return [total_cm / n] * n
    return [MIN_COL_CM + extra * weights[i] / weight_sum for i in range(n)]


def fit_table_columns(path, width_cm=DEFAULT_WIDTH_CM, dry_run=False, overrides=None):
    doc = Document(path)
    overrides = overrides or {}
    report = []
    for idx, table in enumerate(doc.tables):
        if idx in overrides:
            widths = overrides[idx]
        else:
            max_w, max_tok = _column_stats(table)
            widths = _allocate(max_w, max_tok, width_cm)
        report.append((idx, [round(w, 2) for w in widths]))
        if dry_run:
            continue
        table.autofit = False
        tbl = table._tbl
        tblPr = tbl.tblPr
        tblW = tblPr.find(qn("w:tblW"))
        if tblW is None:
            from docx.oxml import OxmlElement
            tblW = OxmlElement("w:tblW")
            tblPr.insert_element_before(
                tblW, "w:jc", "w:tblCellSpacing", "w:tblInd", "w:tblBorders",
                "w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook",
                "w:tblCaption", "w:tblDescription")
        tblW.set(qn("w:type"), "dxa")
        tblW.set(qn("w:w"), str(int(width_cm / 2.54 * 1440)))

        grid = tbl.find(qn("w:tblGrid"))
        if grid is not None:
            for gc, w in zip(grid.findall(qn("w:gridCol")), widths):
                gc.set(qn("w:w"), str(int(w / 2.54 * 1440)))
        for row in table.rows:
            for cell, w in zip(row.cells, widths):
                cell.width = Cm(w)
    if not dry_run:
        doc.save(path)
    return report


def _selftest():
    doc = Document()
    table = doc.add_table(rows=2, cols=3)
    table.cell(0, 0).text = "段号"
    table.cell(0, 1).text = "运镜"
    table.cell(0, 2).text = "段间转场"
    table.cell(1, 0).text = "01"
    table.cell(1, 1).text = "俯拍起幅左移，弧线转为向中心推进，随墨色下沉穿出（一条连续路径）"
    table.cell(1, 2).text = "墨晕融化（接段 02 草地空景）"
    tmp = tempfile.NamedTemporaryFile(suffix=".docx", delete=False)
    tmp.close()
    doc.save(tmp.name)

    report = fit_table_columns(tmp.name)
    widths = report[0][1]
    assert len(widths) == 3
    assert abs(sum(widths) - DEFAULT_WIDTH_CM) < 0.1, sum(widths)
    assert widths[1] > widths[0] and widths[1] >= widths[2], widths  # 长文本列不窄于短列

    d2 = Document(tmp.name)
    t = d2.tables[0]
    assert t.autofit is False
    assert t._tbl.tblPr.find(qn("w:tblLayout")).get(qn("w:type")) == "fixed"
    grid = t._tbl.find(qn("w:tblGrid"))
    assert len(grid.findall(qn("w:gridCol"))) == 3
    assert fit_table_columns(tmp.name, dry_run=True)[0][1] == widths
    rep = fit_table_columns(tmp.name, dry_run=True, overrides={0: [3.0, 6.0, 6.92]})
    assert rep[0][1] == [3.0, 6.0, 6.92], rep

    # 不可断片段（@名称）列不被压到折行
    doc2 = Document()
    t2 = doc2.add_table(rows=2, cols=3)
    t2.cell(0, 0).text = "@ 名称"
    t2.cell(1, 0).text = "@K2B_牛与牧童"
    t2.cell(0, 1).text = "说明"
    t2.cell(1, 1).text = "很短"
    t2.cell(0, 2).text = "备注"
    t2.cell(1, 2).text = "也很短"
    doc2.save(tmp.name)
    w2 = fit_table_columns(tmp.name)[0][1]
    assert w2[0] >= (13 + 1) * 0.21 * 0.95, w2
    print("selftest PASS: 分配/总宽/长列优先/fixed 布局/@名称列宽/干跑 6 项")


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--selftest" in args:
        _selftest()
        sys.exit(0)
    if not args or args[0].startswith("-"):
        print(__doc__)
        sys.exit(1)
    path = args[0]
    dry = "--dry-run" in args
    width = float(args[args.index("--width-cm") + 1]) if "--width-cm" in args else DEFAULT_WIDTH_CM
    overrides = {}
    if "--widths" in args:
        spec = args[args.index("--widths") + 1]
        for part in spec.split(";"):
            if not part.strip():
                continue
            n_str, cols = part.split(":", 1)
            overrides[int(n_str) - 1] = [float(x) for x in cols.split(",") if x.strip()]
    for idx, widths in fit_table_columns(path, width, dry_run=dry, overrides=overrides):
        print(f"table{idx + 1}: {widths}")
    print(f"dry_run={dry} -> {path}")
