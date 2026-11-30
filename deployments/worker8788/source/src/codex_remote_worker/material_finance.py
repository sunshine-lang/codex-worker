"""Financial copy uses the generic material task and cites the original cells."""
import json
import re

from .material_html import visible_html

FINANCE_RULES = """## 金融文案的原行核对
按产品分别核对金额与币种、费率、期限、收付方向、风险声明和限定词。把每项重要条款的数值、
条件和精确出处写在一起，用该产品的 reference 和工作表原单元格（例如 i18n!A7）引用。
可用材料中的数值索引找到原行，再核对完整原句、排名表的列头和限定条件。
分别标清个人上限与总奖池、促销与标准费率、不同期限及其起算点。列内有排名表时，按表头说明数值的对象。
分清预估与保证、抵押资产与借入资产、零费率与接近零成本。原行没有给出金额口径时，保留原数值并标为待确认。
尤其核对杠杆和止损示例中 position / position size 表示的金额。按实际单元格保留，不自行推算为保证金或名义仓位。
富文本按工作簿、工作表、单元格回填，只翻译可见文案，标签原串、属性、链接和实体沿用回填原值。"""

NUMBER = r"\d+(?:,\d{3})*(?:\.\d+)?"
AMOUNT = rf"{NUMBER}[ \t\u00a0]+[A-Z]{{2,8}}\b"
RANGE = rf"{NUMBER}(?:\s*[–−-]\s*{NUMBER})?"
UNITS = (r"[%％]|[x×]\b|(?i:business\s+days?|working\s+days?|days?|weeks?|months?|hours?|years?|cp)\b"
         r"|[A-Z]{2,8}\b(?:\s*/\s*[A-Z]{2,8}\b)?|个工作日|工作日|天|小时|周|个月|年|美元|人民币|欧元|元")
MONTH = r"(?i:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun[e]?|Jul[y]?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
UTC_TIME = r"\d{1,2}(?::\d{2})?\s*(?i:am|pm)?\s+UTC\b"
MEASURE = re.compile(
    rf"\b{MONTH}\.?\s+\d{{1,2}}\b(?:,?\s+\d{{4}}\b)?(?:,?\s+{UTC_TIME})?|\b{UTC_TIME}"
    rf"|(?<![A-Za-z0-9_.])(?:[$€£¥]\s*{RANGE}|{RANGE}[kK]?[ \t\u00a0-]*(?:{UNITS}))"
    r"|\b(?i:(?:near[- ]zero|zero)[ -](?:fees?|funding rates?|holding costs?))\b"
)
POSITION = re.compile(
    rf"\b(?i:position(?:\s+size)?)\s*[:：]\s*({AMOUNT})"
    rf"|(?<!\w)({AMOUNT})\s+(?i:position(?:\s+size)?)\b"
)


def open_position_amounts(text):
    """A basis must actually qualify the amount; mentioning margin elsewhere does not define it."""
    if not (re.search(r"\bleverage(?:d)?\b", text, re.IGNORECASE) and re.search(r"\bstop[ -]?loss\b", text, re.IGNORECASE)):
        return []
    amounts = []
    for match in POSITION.finditer(text):
        before = text[:match.start()]
        after = text[match.end():]
        if re.search(r"\b(?:notional|initial margin|posted margin|margin)\s+$", before, re.IGNORECASE):
            continue
        if re.match(r"\s*(?:\(\s*(?:initial margin|margin|notional(?: value)?)\s*\)|(?:of|in|as) (?:initial margin|margin|notional value)\b)", after, re.IGNORECASE):
            continue
        amount = match[1] or match[2]
        if amount not in amounts:
            amounts.append(amount)
    return amounts


def annotate_financial_rows(folder, reference, source_language):
    """Add verbatim value locators to the reading copy and return outstanding position questions."""
    path = folder / "xlsx-cells.jsonl"
    if not path.is_file():
        return []
    groups = {}
    index = []
    headers = {}
    source_column = None
    language = source_language.lower().replace("_", "-")
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            row = json.loads(line)
            if row["sheet"].casefold() != "i18n":
                continue
            value = row["value"]
            column = row["cell"].rstrip("0123456789")
            if row["cell"] == column + "1":
                headers[column] = str(value).strip().lower().replace("_", "-")
                continue
            if source_column is None:
                exact = [col for col, header in headers.items() if header == language]
                matches = exact or [col for col, header in headers.items() if header.split("-")[0] == language.split("-")[0]]
                source_column = matches[0] if len(matches) == 1 else ""
            if column != source_column:
                continue
            if not isinstance(value, str):
                continue
            visible = visible_html(value)
            text = value if visible is None else visible
            coordinate = row["sheet"] + "!" + row["cell"]
            values = list(dict.fromkeys(match[0] for match in MEASURE.finditer(text)))
            if values:
                index.append(f"- {cell_span(coordinate)}　" + "、".join(values))
            for amount in open_position_amounts(text):
                locations = groups.setdefault(amount, [])
                if coordinate not in locations:
                    locations.append(coordinate)
    if index:
        with (folder / "source.md").open("a", encoding="utf-8", newline="\n") as md:
            md.write("\n\n## 数值原行索引\n\n摘录金额、费率和期限等写法，完整条件见对应原行。\n\n")
            md.write("\n".join(index) + "\n")
    return [f"- {reference} {cell_span('、'.join(locations))}　{amount} 在止损和杠杆示例中写作 "
            "position 或 position size。原文未明确指投入保证金还是名义仓位，金额口径待确认。"
            for amount, locations in groups.items()]


def cell_span(text):
    ticks = "`" * (1 + max((len(m[0]) for m in re.finditer(r"`+", text)), default=0))
    return f"{ticks} {text} {ticks}"
