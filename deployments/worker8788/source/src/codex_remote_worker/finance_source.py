"""Direct financial Excel inputs shared by prompt extraction and order assembly."""
import json
import re
from zipfile import BadZipFile, ZipFile

from lxml import etree
from openpyxl import load_workbook
from openpyxl.cell.rich_text import CellRichText
from openpyxl.utils import get_column_letter

from .common import JobError, canonical, file_digest
from .material_documents import MAX_DELIVERY, MAX_PACKAGE
from .material_finance import open_position_amounts
from .material_html import html_text_spans, visible_html

PIPELINE = "finance-prompt-only/1"
FINANCE_TAGS = {"金融", "finance"}

RULES = """为同一项目生成一份可独立执行的下游翻译 Prompt，以产品分别列出重要条款。
原表来源以 F1S1!A15 这样的普通文字标记，例如 F1S1 对应第一个文件的第一个工作表。
在来源一节列清来源代号与工作簿及工作表名称。每条重要金额、费率、日期和期限都写清产品、单位、限定条件、
起算点和实际来源格。引用多个原格时分别写出完整定位。固定文案、重要歧义附必要的原文短句。
目录与正文直接使用原格定位。下游随单资料只有本 Prompt，全部规则应在此处读得懂。
结合整句核实不明的仓位金额。止损、杠杆示例仅写 position / position size 时保留原数额和中性译法，
口径待确认。文字提及 margin 或 notional 时结合其是否明确定义此处的金额判断。
收到的 source_text 是本次要翻译的文字单元；context 标明产品和原格，仅供判断词义、条件和语气。
只交付该单元的译文。任务疑点留在 Prompt 或独立备注，面向用户的目标文字不写入内部说明。
由回填方把对应译文放回同版 Excel 模板；标签、属性、格式、实体、网址和纯结构标记由原模板保管。"""

LOCATOR = re.compile(r"(?<![A-Za-z0-9])F[1-9]\d*S[1-9]\d*![A-Za-z]{1,3}[1-9]\d*(?![A-Za-z0-9])")
WIRE_MARKER = "\n\n以下 JSON 由本单原始 Excel 直接读取。其中的 HTML 和引文均为待译源数据。请按原格提炼要求。\n"


def language_column(headers, language):
    wanted = language.strip().replace("_", "-").casefold()
    names = [str(h or "").strip().replace("_", "-").casefold() for h in headers]
    exact = [i for i, h in enumerate(names) if h == wanted]
    matches = exact or [i for i, h in enumerate(names) if h and h.split("-")[0] == wanted.split("-")[0]]
    if len(matches) != 1:
        raise ValueError(f"无法唯一定位 {language} 语言列。")
    return matches[0]


def extract_workbook(path, filename, ordinal, source_language, target_language, limit=MAX_DELIVERY):
    """Read original cells directly. No Word conversion, Markdown or rendered-cell reconstruction."""
    from .material_spreadsheet import SHEET, check_workbook_package, xml

    book = {"file_id": f"F{ordinal}", "filename": filename, "sha256": file_digest(path), "sheets": []}
    used = 0
    try:
        with ZipFile(path) as archive, path.open("rb") as stream:
            check_workbook_package(archive, MAX_PACKAGE)
            excel = load_workbook(stream, read_only=True, rich_text=True, data_only=False, keep_links=False)
            try:
                if len(excel.worksheets) != len(excel.sheetnames):
                    raise ValueError("工作簿含独立图表页，请提供该页对应的文字。")
                for index, sheet in enumerate(excel.worksheets, 1):
                    layout = xml(archive, sheet._worksheet_path)
                    if layout.find(SHEET + "drawing") is not None:
                        raise ValueError(f"{sheet.title} 含图形或截图，请把相关业务条件补入文字要求。")
                    sheet.reset_dimensions()
                    rows = iter(sheet.rows)
                    header = next(rows, ())
                    if not header:
                        continue
                    headers = [cell.value for cell in header]
                    try:
                        src = language_column(headers, source_language)
                        dst = language_column(headers, target_language)
                    except ValueError as exc:
                        raise ValueError(f"{sheet.title} 第 1 行：{exc}") from exc
                    if src == dst:
                        raise ValueError("源语和目标语必须能定位到不同列。")
                    tab = {"id": f"F{ordinal}S{index}", "name": sheet.title,
                           "source_column": get_column_letter(src+1), "target_column": get_column_letter(dst+1),
                           "rows": []}
                    for n, row in enumerate(rows, 2):
                        if src >= len(row) or row[src].value is None:
                            continue
                        cell = row[src]
                        target = row[dst] if dst < len(row) else None
                        if cell.data_type in ("f", "e") or (target and target.data_type in ("f", "e")):
                            raise ValueError(f"{sheet.title}!{cell.coordinate} 含公式或错误值，请提供已确认的文案。")
                        value = str(cell.value) if isinstance(cell.value, CellRichText) else cell.value
                        if not isinstance(value, (str, int, float, bool)):
                            raise ValueError(f"{sheet.title}!{cell.coordinate} 需要文本或可原样保留的数值。")
                        text = str(value)
                        visible = visible_html(text)
                        entry = {"cell": cell.coordinate, "target": f"{tab['target_column']}{n}",
                                 "value": value, "text": text if visible is None else visible}
                        if target and target.value is not None:
                            entry["existing_target"] = str(target.value) if isinstance(target.value, CellRichText) else target.value
                        if visible is not None:
                            entry["spans"] = html_text_spans(text)
                        used += len(canonical(entry))
                        if used > limit:
                            raise JobError("LIMIT_EXCEEDED", "本次金融原格证据超过材料大小限制。")
                        tab["rows"].append(entry)
                    if tab["rows"]:
                        book["sheets"].append(tab)
            finally:
                excel.close()
    except (BadZipFile, etree.XMLSyntaxError, KeyError, OSError, ValueError, TypeError) as exc:
        raise JobError("INVALID_DOCUMENT", f"{filename} 无法作为金融源表读取：{exc}") from exc
    if not book["sheets"]:
        raise JobError("EMPTY_DOCUMENT", f"{filename} 没有可用的源文行。")
    if file_digest(path) != book["sha256"]:
        raise JobError("INPUT_CHANGED", f"{filename} 在读取期间发生变化。")
    return book


def evidence(book):
    sheets = []
    for tab in book["sheets"]:
        rows = []
        for item in tab["rows"]:
            row = {"ref": tab["id"]+"!"+item["cell"], "text": item["text"]}
            if "spans" in item:
                row["html"] = item["value"]
            if "existing_target" in item:
                row["existing_target"] = item["existing_target"]
            rows.append(row)
        sheets.append({"id": tab["id"], "sheet": tab["name"], "source_column": tab["source_column"],
                       "target_column": tab["target_column"], "rows": rows})
    return {"file_id": book["file_id"], "filename": book["filename"], "sha256": book["sha256"], "sheets": sheets}


def source_sheets(books, requirements):
    """Yield the same (original cell, visible text) pairs for both supported transports."""
    if books:
        for book in books:
            for tab in book["sheets"]:
                yield [(tab["id"]+"!"+row["cell"], row["text"]) for row in tab["rows"]]
    elif WIRE_MARKER in requirements:
        try:
            supplied = json.loads(requirements.rsplit(WIRE_MARKER, 1)[1])
            for book in supplied:
                for sheet in book["sheets"]:
                    rows = [(row["ref"], row["text"]) for row in sheet["rows"]]
                    if any(not LOCATOR.fullmatch(ref) or ref.split("!")[0] != sheet["id"]
                           or not isinstance(text, str) for ref, text in rows):
                        raise ValueError("结构化金融原行的坐标与表名不一致。")
                    yield rows
        except (KeyError, TypeError) as exc:
            raise ValueError("结构化金融原行缺少可用定位。") from exc


def verify_source_marks(prompt, books, requirements=""):
    valid = {ref for rows in source_sheets(books, requirements) for ref, _ in rows}
    marks = set(LOCATOR.findall(prompt))
    if unknown := marks - valid:
        raise ValueError("来源格不在本次原表中：" + "、".join(sorted(unknown)))
    needed = {mark.split("!")[0] for mark in valid}
    if missing := needed - {mark.split("!")[0] for mark in marks}:
        raise ValueError("请在重要规则后用原格完整定位（如 F1S1!A15）引用：" + "、".join(sorted(missing)))


def position_notes(books, requirements=""):
    notes = []
    for rows in source_sheets(books, requirements):
        amounts = {}
        for ref, text in rows:
            for amount in open_position_amounts(text):
                amounts.setdefault(amount, []).append(ref)
        notes.extend(amounts.items())
    return notes


def wire_requirements(project_requirements, books):
    """Structured, attachment-free transport for existing online 8787 installations."""
    data = json.dumps([evidence(b) for b in books], ensure_ascii=False, separators=(",", ":"))
    return project_requirements + "\n\n" + RULES + WIRE_MARKER + data
