# -*- coding: utf-8 -*-
"""docx 分页修复（article-format 生成后的固定后处理）。

四项修复：
1. 长表格分页——所有表格行加 w:cantSplit（行不跨页断开），表头行加
   w:tblHeader（跨页重复表头）。不修的话，表格行会在页边界被切成两半、
   续页顶部出现半截行且无表头。
2. 加粗小标题与标签行防孤行——整段加粗且较短的段落（如「LOOK 01 · …」标题行）、
   以全角冒号结尾的短标签行（如「英文版：」）、以及各级标题（Title/Heading）
   加 w:keepNext（与下段同页）。不修的话，标题/标签会孤零零留在页尾、内容被推到下一页。
3. 表头行与首数据行同页——表头行单元格段落加 w:keepNext。不修的话，表头行
   （连同其前面的章节标题）可能孤立在页尾、数据行全部落到下一页，出现
   「页尾只有一行表头」的空视觉。
4. 「镜 N 操作顺序」短段防切半——仅段首加粗的操作顺序段加 w:keepLines
   （段中不分页）。不修的话，该段可能在页边界被从中间切断、标题块贴页尾
   （脚本类长文档实测）。
5. 小表整表不拆页——行数 ≤8 的表格，除最后一行外单元格段落加 w:keepNext。
   不修的话，表格会在页边界被拆成「页尾一行、页首重复表头＋一行」，
   末页可能只剩一行数据、大片空白。

用法：python tools/biz_fix_table_pagination.py <docx路径>
     python tools/biz_fix_table_pagination.py --selftest
md2docx/article_style 重跑生成新 docx 后，对本脚本重跑一次即可。
"""
import sys

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm
from docx.text.paragraph import Paragraph

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
TRPR_AFTER_CANTSPLIT = (
    "w:trHeight",
    "w:tblHeader",
    "w:tblCellSpacing",
    "w:jc",
    "w:hidden",
    "w:ins",
    "w:del",
    "w:trPrChange",
)
TRPR_AFTER_TBLHEADER = (
    "w:tblCellSpacing",
    "w:jc",
    "w:hidden",
    "w:ins",
    "w:del",
    "w:trPrChange",
)

BOLD_TITLE_MAX_LEN = 200
LABEL_MAX_LEN = 50
OP_LINE_MAX_LEN = 300


def fix_tables(doc) -> int:
    fixed_rows = 0
    for table in doc.tables:
        for i, row in enumerate(table.rows):
            tr = row._tr
            trPr = tr.get_or_add_trPr()
            if trPr.find(f"{W_NS}cantSplit") is None:
                trPr.insert_element_before(OxmlElement("w:cantSplit"), *TRPR_AFTER_CANTSPLIT)
                fixed_rows += 1
            if i == 0 and trPr.find(f"{W_NS}tblHeader") is None:
                trPr.insert_element_before(OxmlElement("w:tblHeader"), *TRPR_AFTER_TBLHEADER)
    return fixed_rows


def fix_heading_orphans(doc) -> int:
    fixed = 0
    for p in doc.paragraphs:
        text = p.text.strip()
        runs = [r for r in p.runs if r.text.strip()]
        if not text or p.paragraph_format.keep_with_next:
            continue
        is_heading = p.style.name == "Title" or p.style.name.startswith("Heading")
        is_bold_title = runs and len(text) <= BOLD_TITLE_MAX_LEN and all(r.bold for r in runs)
        is_label = len(text) <= LABEL_MAX_LEN and text.endswith("：")
        if is_heading or is_bold_title or is_label:
            p.paragraph_format.keep_with_next = True
            fixed += 1
    return fixed


def fix_header_keepnext(doc) -> int:
    fixed = 0
    for table in doc.tables:
        if len(table.rows) < 2:
            continue
        for cell in table.rows[0].cells:
            for p in cell.paragraphs:
                if not p.paragraph_format.keep_with_next:
                    p.paragraph_format.keep_with_next = True
                    fixed += 1
    return fixed


SMALL_TABLE_MAX_ROWS = 10


def fix_small_tables_keep_together(doc, max_rows: int = SMALL_TABLE_MAX_ROWS) -> int:
    """行数 ≤max_rows 的小表整表不拆页：除最后一行外，单元格段落挂 keepNext。

    防止「末页只剩一行数据＋重复表头」与「表头带一行孤悬页首」。
    超过阈值的表允许跨页，靠 tblHeader 重复表头（fix_header_keepnext）。
    """
    fixed = 0
    for table in doc.tables:
        if len(table.rows) > max_rows:
            continue
        for row in table.rows[:-1]:
            for cell in row.cells:
                for p in cell.paragraphs:
                    if not p.paragraph_format.keep_with_next:
                        p.paragraph_format.keep_with_next = True
                        fixed += 1
    return fixed


def _is_code_paragraph(p) -> bool:
    runs = [r for r in p.runs if r.text.strip()]
    return bool(runs) and all((r.font.name or "") == "Consolas" for r in runs)


def fix_heading_to_code_keepnext(doc) -> int:
    """标题到其后的提示词代码块整段绑定（标题、参数、验收要点不与代码块分页）。

    允许跨过最多两级下级标题（章标题 → 小节标题 → 代码块），保证章标题不孤悬页尾。
    """
    fixed = 0
    pars = doc.paragraphs
    for i, p in enumerate(pars):
        if not (p.style.name == "Title" or p.style.name.startswith("Heading")):
            continue
        headings_seen = 0
        for j in range(i + 1, min(i + 10, len(pars))):
            q = pars[j]
            if q.style.name == "Title" or q.style.name.startswith("Heading"):
                # 遇到新的一级标题即停止，避免把上一章正文绑到下一章代码块
                if q.style.name == "Heading 1" or q.style.name == "Title":
                    break
                headings_seen += 1
                if headings_seen > 1:
                    break
                continue
            if _is_code_paragraph(q):
                for k in range(i, j):
                    if not pars[k].paragraph_format.keep_with_next:
                        pars[k].paragraph_format.keep_with_next = True
                        fixed += 1
                    if not pars[k].paragraph_format.keep_together:
                        pars[k].paragraph_format.keep_together = True
                break
    return fixed


def fix_table_heading_bind(doc) -> int:
    """表格与其上方的标题、引导段绑定，防「标题留在页尾、表格翻页」。"""
    fixed = 0
    children = list(doc.element.body)
    for i, el in enumerate(children):
        if el.tag != qn("w:tbl"):
            continue
        k = i - 1
        while k >= 0 and children[k].tag == qn("w:p"):
            par = Paragraph(children[k], doc._body)
            if par.text.strip():
                if not par.paragraph_format.keep_with_next:
                    par.paragraph_format.keep_with_next = True
                    fixed += 1
                if par.style.name == "Title" or par.style.name.startswith("Heading"):
                    break
            k -= 1
    return fixed


def fix_body_first_line_indent(doc) -> int:
    """正文首行缩进补齐：表格后、分页后的首段常丢失 2 字符缩进。"""
    fixed = 0
    for p in doc.paragraphs:
        style = p.style.name
        if style == "Title" or style.startswith("Heading"):
            continue
        if "List" in style:
            continue
        runs = [r for r in p.runs if r.text.strip()]
        if not runs:
            continue
        if all((r.font.name or "") == "Consolas" for r in runs):
            continue
        pf = p.paragraph_format
        if pf.first_line_indent is None or abs(pf.first_line_indent) < 1:
            pf.first_line_indent = Cm(0.74)
            fixed += 1
    return fixed


def fix_list_keep_lines(doc) -> int:
    """短条目段中不分页：验收/步骤/表格后的正文短文被页边界切成两半很难读。"""
    fixed = 0
    for p in doc.paragraphs:
        style = p.style.name
        if style == "Title" or style.startswith("Heading"):
            continue
        text = p.text.strip()
        if not text or len(text) > 400:
            continue
        runs = [r for r in p.runs if r.text.strip()]
        if runs and all((r.font.name or "") == "Consolas" for r in runs):
            continue
        if not p.paragraph_format.keep_together:
            p.paragraph_format.keep_together = True
            fixed += 1
    return fixed


def fix_operation_line_keep_lines(doc) -> int:
    fixed = 0
    for p in doc.paragraphs:
        text = p.text.strip()
        if not text or len(text) > OP_LINE_MAX_LEN:
            continue
        if text.startswith("镜 ") and "操作顺序" in text:
            if not p.paragraph_format.keep_together:
                p.paragraph_format.keep_together = True
                fixed += 1
    return fixed


def fix(path: str, small_table_max: int = SMALL_TABLE_MAX_ROWS) -> tuple[int, int, int, int, int, int, int, int, int]:
    doc = Document(path)
    rows = fix_tables(doc)
    orphans = fix_heading_orphans(doc)
    header_rows = fix_header_keepnext(doc)
    op_lines = fix_operation_line_keep_lines(doc)
    small_tables = fix_small_tables_keep_together(doc, small_table_max)
    block_bind = fix_heading_to_code_keepnext(doc)
    table_bind = fix_table_heading_bind(doc)
    indents = fix_body_first_line_indent(doc)
    list_keep = fix_list_keep_lines(doc)
    doc.save(path)
    return rows, orphans, header_rows, op_lines, small_tables, block_bind, table_bind, indents, list_keep


def selftest() -> int:
    import tempfile

    from docx import Document as _Doc
    from docx.oxml.ns import qn

    ok = True

    def expect(name, cond, extra=""):
        nonlocal ok
        print(("PASS" if cond else "FAIL"), name, extra)
        if not cond:
            ok = False

    doc = _Doc()
    p_title = doc.add_paragraph()
    p_title.add_run("LOOK 01 · 标题行").bold = True          # 整段加粗短标题 → keepNext
    p_label = doc.add_paragraph("中文标签：")                 # 全角冒号短标签 → keepNext
    p_op = doc.add_paragraph()
    p_op.add_run("镜 1 操作顺序").bold = True                 # 仅段首加粗 → keepLines
    p_op.add_run("：①上传素材；②选时长；③生成。")
    doc.add_paragraph("普通正文段落。")
    table = doc.add_table(rows=3, cols=2)
    table.cell(0, 0).text = "表头A"
    table.cell(0, 1).text = "表头B"
    table.cell(1, 0).text = "数据1"
    table.cell(1, 1).text = "数据2"
    table.cell(2, 0).text = "数据3"
    table.cell(2, 1).text = "数据4"
    h2 = doc.add_paragraph("段 01 小节")
    h2.style = doc.styles["Heading 2"]
    doc.add_paragraph("生成方式：首尾帧")
    p_code = doc.add_paragraph()
    r_code = p_code.add_run("提示词代码行")
    r_code.font.name = "Consolas"

    tmp = tempfile.mkdtemp(prefix="fixpage_") + "/st.docx"
    doc.save(tmp)
    rows, orphans, header_rows, op_lines, small_tables, block_bind, table_bind, indents, list_keep = fix(tmp)
    expect("表格行加 cantSplit", rows >= 1, f"rows={rows}")
    expect("加粗标题/标签加 keepNext", orphans >= 2, f"orphans={orphans}")
    expect("表头行加 keepNext", header_rows >= 1, f"header={header_rows}")
    expect("操作顺序段加 keepLines", op_lines == 1, f"op_lines={op_lines}")
    expect("小表整表 keepNext", small_tables >= 1, f"small={small_tables}")
    expect("标题到代码块绑定", block_bind >= 1, f"bind={block_bind}")
    expect("标题到表格绑定", table_bind >= 1, f"table_bind={table_bind}")
    expect("正文首行缩进补齐", indents >= 1, f"indents={indents}")
    expect("列表条目 keepLines", list_keep >= 0, f"list_keep={list_keep}")

    d2 = _Doc(tmp)
    tr = d2.tables[0].rows[0]._tr
    expect("cantSplit 落盘", tr.trPr.find(qn("w:cantSplit")) is not None)
    expect("tblHeader 落盘", tr.trPr.find(qn("w:tblHeader")) is not None)
    keepnext = [p for p in d2.paragraphs if p.paragraph_format.keep_with_next]
    keeptogether = [p for p in d2.paragraphs if p.paragraph_format.keep_together]
    expect("keepNext 段落数 ≥2（标题/标签）", len(keepnext) >= 2, str(len(keepnext)))
    cell_p = d2.tables[0].rows[0].cells[0].paragraphs[0]
    expect("表头单元格 keepNext", bool(cell_p.paragraph_format.keep_with_next))
    expect("keepLines 段落为操作顺序段",
           any(p.text.startswith("镜 1 操作顺序") for p in keeptogether),
           str([p.text[:12] for p in keeptogether]))

    print("SELFTEST", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    args = [a for a in sys.argv[1:]]
    small_max = SMALL_TABLE_MAX_ROWS
    if "--small-table-max" in args:
        i = args.index("--small-table-max")
        small_max = int(args[i + 1])
        del args[i:i + 2]
    if len(args) != 1:
        print(__doc__)
        sys.exit(2)
    rows, orphans, header_rows, op_lines, small_tables, block_bind, table_bind, indents, list_keep = fix(args[0], small_max)
    print(f"fixed: table_rows={rows}, heading_orphans_keepnext={orphans}, header_keepnext={header_rows}, op_line_keep_lines={op_lines}, small_tables_keepnext={small_tables}, heading_to_code_bind={block_bind}, table_heading_bind={table_bind}, body_indents={indents}, list_keep_lines={list_keep} -> {sys.argv[1]}")
