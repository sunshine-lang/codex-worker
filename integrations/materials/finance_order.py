"""Prepare 8789 financial translation units and put their results back into verified Excel copies."""
import argparse
import json
import os
from pathlib import Path
import tempfile

from openpyxl import load_workbook

from codex_remote_worker.common import canonical, digest, file_digest, safe_name, write_json
from codex_remote_worker.finance_source import extract_workbook, wire_requirements
from codex_remote_worker.material_html import html_text_spans, plain_text_spans, refill_html, visible_html


def build_order(books, project_name, source_language, target_language):
    segments, sources = [], []
    if len({safe_name(b["filename"]).casefold() for b in books}) != len(books):
        raise ValueError("工作簿文件名重复，无法唯一回填。")
    for book in books:
        source = {k: book[k] for k in ("file_id", "filename", "sha256")}
        source["sheets"] = []
        for sheet in book["sheets"]:
            tab = {k: sheet[k] for k in ("id", "name", "source_column", "target_column")}
            tab["rows"] = []
            source["sheets"].append(tab)
            for row in sheet["rows"]:
                if row.get("existing_target") not in (None, ""):
                    continue
                original = row["value"]
                text = str(original)
                is_html = "spans" in row
                spans = row["spans"] if is_html else plain_text_spans(text)
                pieces = [text[start:stop] for start, stop in spans]
                ref = sheet["id"] + "!" + row["cell"]
                slots = []
                for i, ((start, stop), piece) in enumerate(zip(spans, pieces, strict=True)):
                    sid = f"{ref}:{i+1}@{book['sha256'][:16]}"
                    context = (f"{book['filename']} · {sheet['name']} · {ref} · "
                               f"本格第 {i+1}/{len(spans)} 个可译区间。只翻译当前 source_text，邻文仅供理解。")
                    if len(spans) > 1:
                        left = pieces[i-1][-120:] if i else ""
                        right = pieces[i+1][:120] if i+1 < len(spans) else ""
                        context += f" 本格开头：{row['text'][:110]}。前一区间：{left}。后一区间：{right}。"
                    segments.append({"segment_id": sid, "source_language": source_language,
                                     "target_language": target_language, "source_text": piece, "target_text": "",
                                     "context": context, "tb_list": [], "tm_list": []})
                    slots.append({"segment_id": sid, "start": start, "end": stop})
                tab["rows"].append({"cell": row["cell"], "target": row["target"], "html": is_html,
                                    "value_sha256": digest(canonical(original)), "slots": slots})
        sources.append(source)
    if not segments:
        raise ValueError("本单没有待译文字区间。")
    order = {"project_name": project_name, "segments": segments}
    binding = {"project_name": project_name, "order_sha256": digest(canonical(order)), "files": sources}
    return order, binding


def refill_workbooks(original_dir, output_dir, mapping, order, result):
    if output_dir.exists():
        raise ValueError("回填输出目录已存在，请选新目录。")
    if (digest(canonical(order)) != mapping["order_sha256"] or
            result.get("project_name") != mapping["project_name"] or
            {**result, "segments": order["segments"]} != order):
        raise ValueError("回填映射或订单身份与原提交不一致。")
    outputs = {}
    for original, returned in zip(order["segments"], result["segments"], strict=True):
        sid = original["segment_id"]
        if sid in outputs or {**returned, "target_text": original["target_text"]} != original:
            raise ValueError("结果句段身份或源文发生变化。")
        if not isinstance(returned.get("target_text"), str) or not returned["target_text"].strip():
            raise ValueError(f"{sid} 缺少译文。")
        outputs[sid] = returned
    used, names = set(), set()
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir.parent) as tmp:
        staging = Path(tmp)/"workbooks"
        staging.mkdir()
        for file in mapping["files"]:
            name = safe_name(file["filename"])
            path = original_dir/name
            if name.casefold() in names or file_digest(path) != file["sha256"]:
                raise ValueError(f"{name} 重名或版本发生变化，停止回填。")
            names.add(name.casefold())
            book = load_workbook(path, rich_text=True, keep_links=True)
            try:
                for tab in file["sheets"]:
                    sheet = book[tab["name"]]
                    for row in tab["rows"]:
                        cell = sheet[row["cell"]]
                        target = sheet[row["target"]]
                        if cell.column_letter != tab["source_column"] or target.column_letter != tab["target_column"] or cell.row != target.row:
                            raise ValueError("源格与目标格的行列映射发生变化。")
                        value = cell.value
                        if not isinstance(value, (int, float, bool, str)):
                            value = str(value)
                        if digest(canonical(value)) != row["value_sha256"] or target.value not in (None, ""):
                            raise ValueError(f"{name} {cell.coordinate} 的源格或目标格变化。")
                        raw = str(value)
                        spans = [(s["start"], s["end"]) for s in row["slots"]]
                        is_html = visible_html(raw) is not None
                        intervals = html_text_spans(raw) if is_html else plain_text_spans(raw)
                        if is_html != row["html"] or spans != [tuple(s) for s in intervals]:
                            raise ValueError(f"{name} {cell.coordinate} 的文字区间与原格不一致。")
                        translated = []
                        for i, slot in enumerate(row["slots"], 1):
                            sid = slot["segment_id"]
                            if sid != f"{tab['id']}!{cell.coordinate}:{i}@{file['sha256'][:16]}" or sid in used:
                                raise ValueError("文字区间身份重复或不属于本格。")
                            returned = outputs[sid]
                            if returned["source_text"] != raw[slot["start"]:slot["end"]]:
                                raise ValueError("文字区间与原格切片不一致。")
                            translated.append(returned["target_text"].strip())
                            used.add(sid)
                        if not translated:
                            filled = value
                        elif is_html:
                            filled = refill_html(raw, translated)
                        else:
                            pieces, end = [], 0
                            for (start, stop), text in zip(spans, translated, strict=True):
                                pieces.extend((raw[end:start], text))
                                end = stop
                            filled = "".join([*pieces, raw[end:]])
                        if isinstance(filled, str) and len(filled) > 32767:
                            raise ValueError(f"{name} {target.coordinate} 的译文超过 Excel 单元格长度限制。")
                        target.value = filled
                        if isinstance(filled, str):
                            target.data_type = "s"
                book.save(staging/name)
            finally:
                book.close()
            if file_digest(path) != file["sha256"]:
                raise ValueError(f"{name} 在回填期间发生变化。")
        if used != set(outputs):
            raise ValueError("存在未对应回原格的译文。")
        os.rename(staging, output_dir)
    return len(used)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    commands = ap.add_subparsers(dest="action", required=True)
    p = commands.add_parser("prepare")
    p.add_argument("--file", action="append", type=Path, required=True)
    p.add_argument("--project", required=True)
    p.add_argument("--source", required=True)
    p.add_argument("--target", required=True)
    p.add_argument("--requirements-file", type=Path, help="读取项目要求，为兼容版 8787 同时导出含原格数据的文字入参")
    p.add_argument("--out", type=Path, required=True)
    q = commands.add_parser("refill")
    for k in ("original-dir", "mapping", "order", "result", "out"):
        q.add_argument("--"+k, type=Path, required=True)
    args = ap.parse_args()
    if args.action == "prepare":
        books = [extract_workbook(p, p.name, i, args.source, args.target) for i, p in enumerate(args.file, 1)]
        order, binding = build_order(books, args.project, args.source, args.target)
        args.out.mkdir(parents=True, exist_ok=False)
        write_json(args.out/"order.json", order)
        write_json(args.out/"mapping.json", binding)
        if args.requirements_file:
            requirements = wire_requirements(args.requirements_file.read_text(encoding="utf-8-sig"), books)
            (args.out/"8787-requirements.txt").write_bytes(requirements.encode("utf-8"))
    else:
        def load(path):
            return json.loads(path.read_bytes())

        refill_workbooks(args.original_dir, args.out, load(args.mapping), load(args.order), load(args.result))


if __name__ == "__main__":
    main()
