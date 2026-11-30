"""Financial prompts use native source cells and have zero named reference files."""
import json

from .common import JobError, canonical, write_json
from .finance_source import LOCATOR, RULES, evidence, extract_workbook, position_notes, verify_source_marks
from .material_agent import MaterialSession, PROMPT_SECTIONS, run_material_io, tool, validate_prompt_outline
from .material_documents import MAX_DELIVERY
from .material_references import resolve_references


def finish_finance_prompt(prompt, books, requirements=""):
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("缺少金融翻译 Prompt。")
    prompt = prompt.strip()
    validate_prompt_outline(prompt)
    supplemental = []
    for amount, refs in position_notes(books, requirements):
        if not any("待确认" in line and amount in line and set(refs).issubset(LOCATOR.findall(line))
                   for line in prompt.splitlines()):
            supplemental.append(f"- {'、'.join(refs)}　原文写作 position 或 position size，金额为 "
                                f"{amount}。保证金或名义仓位的口径待确认，译文保留中性说法和原值。")
    if supplemental:
        prompt += "\n\n## 原行待确认\n\n" + "\n".join(supplemental)
    verify_source_marks(prompt, books, requirements)
    return resolve_references(prompt, [])


class FinancePromptSession(MaterialSession):
    thread_field = "finance_prompt_thread_id"
    tools = [tool("material_read", "按文件编号和字符偏移分段读取原始 Excel 的结构化 JSON。", "offset")]
    instructions = (RULES + "\n原件按 material_read 分别从 offset=0 读到 next_offset=null。"
                    "输出含 translation_prompt 字符串的 JSON。按以下一级标题组织成稿，"
                    "第一节按需保留，外部指南一节列原件与原表代号。使用原格定位，不生成材料链接。\n"
                    + "\n".join(PROMPT_SECTIONS))

    def __init__(self, root, job, touch):
        super().__init__(root, job, touch)
        self.docs = list(job["documents"])
        self.books = []
        self.evidence_bytes = 0

    def prepare_document(self, index, entry):
        source = self.root / "input" / entry["stored_name"]
        name = entry["source_filename"]
        self.update("reading_source_rows", "正在读取金融 Excel 原格", name)
        book = extract_workbook(source, name, index+1, self.request["source_language"],
                                self.request["target_language"], MAX_DELIVERY-self.evidence_bytes)
        if book["sha256"] != entry["sha256"]:
            raise JobError("INPUT_CHANGED", "金融源件指纹与提交记录不一致。")
        encoded = canonical(evidence(book))
        self.evidence_bytes += len(encoded)
        if self.evidence_bytes > MAX_DELIVERY:
            raise JobError("LIMIT_EXCEEDED", "金融原格证据合计超过材料大小限制。")
        folder = self.root / "evidence"
        folder.mkdir(exist_ok=True)
        (folder / f"{index}.json").write_bytes(encoded)
        self.books.append(book)
        self.prepared_count += 1

    def read_source(self, index):
        return (self.root / "evidence" / f"{index}.json").read_text(encoding="utf-8")

    def model_documents(self):
        return [{"document": i, "source_filename": b["filename"],
                 "sheets": [{"id": s["id"], "sheet": s["name"]} for s in b["sheets"]]}
                for i, b in enumerate(self.books)]

    def call(self, name, args):
        index = args.get("document") if isinstance(args, dict) else None
        if name != "material_read" or type(index) is not int or not 0 <= index < len(self.books):
            raise ValueError("请使用本次登记的结构化源格文件编号。")
        part, offset = self.read_chunk(index, args.get("offset"), self.docs[index]["source_filename"])
        return [{"type": "inputText", "text": json.dumps({"document": index, "source_rows": part, "next_offset": offset},
                                                        ensure_ascii=False)}]

    def prompt(self, final):
        if not self.reading_complete:
            raise ValueError("请读完本单的所有源格。")
        value = json.loads(final)
        return finish_finance_prompt(value.get("translation_prompt") if isinstance(value, dict) else None,
                                     self.books, self.request.get("translation_requirements", ""))


async def run_finance_task(settings, folder, job, touch, agent):
    session = FinancePromptSession(folder, job, touch)
    await session.prepare()
    prompt = await agent(settings, folder, session)
    if not session.reading_complete:
        raise JobError("INCOMPLETE_DELIVERY", "金融原件尚未读完。")
    session.update("validating_result", "正在复核原格定位和待确认项")
    try:
        prompt = await run_material_io(finish_finance_prompt, prompt, session.books,
                                       session.request.get("translation_requirements", ""))
    except ValueError as exc:
        raise JobError("INCOMPLETE_DELIVERY", str(exc)) from exc
    if len(prompt.encode()) > MAX_DELIVERY:
        raise JobError("LIMIT_EXCEEDED", "项目 Prompt 超过交付限额。")
    await run_material_io(write_json, folder / "result.json",
                          {"processing_mode": "prompt_only", "translation_prompt": prompt, "documents_markdown": []})
