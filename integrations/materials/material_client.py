"""项目材料预处理联调。Python 3.9+，仅使用标准库。"""
import argparse
import base64
import gzip
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid


FLOW_URL = ""  # The Feishu quickstart supplies its approved test endpoint here.
OUTPUT_NODE = "ChatOutput-Materials"
KEY_FILE = Path(__file__).resolve().with_name("langflow_api_key.txt")
MAX_BYTES = 256 * 1024 * 1024  # 一笔提交中所有原件在 Base64 编码前的字节总数。
BUSINESS_TAGS = ("patent", "im", "ict", "life_science", "finance", "game")
TAG_ALIASES = {"专利": "patent", "im 智慧制造": "im", "智慧制造": "im",
               "生科": "life_science", "金融": "finance", "游戏": "game"}


def canonical_tag(value):
    raw = (value or "").strip()
    key = raw.casefold()
    return key if key in BUSINESS_TAGS else TAG_ALIASES.get(key, raw)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_key():
    if KEY_FILE.is_file():
        key = KEY_FILE.read_text(encoding="utf-8-sig").strip()
    else:
        key = os.environ.get("LANGFLOW_API_KEY", "").strip()
    if not key or any(ch.isspace() for ch in key):
        raise ValueError("请把单行 langflow_api_key.txt 放到 material_client.py 同一目录。")
    return key


def call(key, operation, **fields):
    """传入一次业务操作，取出材料节点返回的业务 JSON。"""
    business = {"operation": operation, **fields}
    envelope = {
        "input_type": "chat", "output_type": "chat", "output_component": OUTPUT_NODE,
        "input_value": json.dumps(business, ensure_ascii=False),
    }
    url = FLOW_URL or os.environ.get("MATERIALS_FLOW_URL")
    if not url:
        raise ValueError("请设置 MATERIALS_FLOW_URL 为已确认的 Langflow 运行地址。")
    req = Request(url, method="POST", data=json.dumps(envelope, ensure_ascii=False).encode("utf-8"),
                  headers={"Content-Type": "application/json; charset=utf-8",
                           "x-api-key": key, "Accept-Encoding": "gzip"})
    try:
        with build_opener(NoRedirect()).open(req, timeout=240) as response:
            data = response.read()
            if response.headers.get("Content-Encoding", "").lower() == "gzip":
                data = gzip.decompress(data)
    except HTTPError as exc:
        raise RuntimeError(f"Langflow 返回 HTTP {exc.code}。请核对入口、网络和 Key。") from None
    except (URLError, OSError) as exc:
        raise RuntimeError(f"连接中断（{type(exc).__name__}）。保留输出目录后重试。") from None
    nodes = [node for group in json.loads(data).get("outputs", []) for node in group.get("outputs", [])
             if node.get("component_id") == OUTPUT_NODE]
    if len(nodes) != 1:
        raise RuntimeError("未找到唯一的 ChatOutput-Materials 输出，请核对 Flow。")
    value = json.loads(nodes[0]["results"]["message"]["text"])
    if not isinstance(value, dict):
        raise ValueError("材料节点返回的业务 JSON 结构异常。")
    if value.get("error"):
        err = value["error"]
        raise RuntimeError(f"{err.get('code')}  {err.get('message')}  {value.get('current_file') or ''}")
    return value


def local_image_refs(text):
    """Find common local Markdown/HTML attachments; the Worker parses the full GFM document."""
    import html
    from html.parser import HTMLParser
    from urllib.parse import unquote

    text = re.sub(
        r"data:image/[\w.+-]+;base64,[A-Za-z0-9+/=%]+", "data:,", text, flags=re.I
    )
    lines, fence = [], ""
    for line in text.splitlines():
        line = re.sub(r"^(?: {0,3}> ?)+", "", line)
        if fence:
            if re.fullmatch(
                r" {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}\s*", line
            ):
                fence = ""
            continue
        start = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if start:
            fence = start[1]
        elif not line.startswith(("    ", "\t")):
            lines.append(line)
    text = re.sub(
        r"<!--.*?-->|(?<!`)(`+)(?!`).*?\1(?!`)", "", "\n".join(lines), flags=re.S
    )
    label = r"((?:\\.|[^\]\\])*)"
    dest = r"(?:<([^>\n]+)>|((?:\\.|[^\s()<>]|\((?:[^()\s]|\([^()\s]*\))*\))+))"
    refs = [
        a or b for a, b in re.findall(r"(?<!\\)!\[(?:\\.|[^\]\\])*\]\(\s*" + dest, text)
    ]
    refs.extend(
        line.strip()
        for line in text.splitlines()
        if re.fullmatch(
            r"[^\s<>]+\.(?:png|jpe?g|webp|gif|bmp|tiff?)(?:[?#]\S*)?",
            line.strip(),
            re.I,
        )
    )
    definitions = {
        k.casefold(): a or b
        for k, a, b in re.findall(r"(?m)^ {0,3}\[" + label + r"\]:\s*" + dest, text)
    }
    for alt, key in re.findall(
        r"(?<!\\)!\[" + label + r"\](?!\()(?:\[" + label + r"\])?", text
    ):
        if (key or alt).casefold() in definitions:
            refs.append(definitions[(key or alt).casefold()])

    class HtmlRefs(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag in ("img", "source"):
                fields = dict(attrs)
                if tag == "img":
                    refs.append(fields.get("src") or fields.get("data-src") or "")
                srcset = (fields.get("srcset") or "").strip()
                if srcset and not srcset.lower().startswith("data:"):
                    refs.append(
                        srcset.split(",")[0].strip().split()[0]
                        if srcset.split(",")[0].strip()
                        else ""
                    )

    parser = HtmlRefs()
    parser.feed(text)
    return list(
        dict.fromkeys(
            unquote(html.unescape(re.sub(r"\\([() ])", r"\1", s)))
            .removeprefix("./")
            .replace("\\", "/")
            for s in refs
            if s and not s.lower().startswith(("data:", "http:", "https:", "//"))
        )
    )


def markdown_image_assets(path, raw, allowed, remaining):
    from urllib.parse import urlsplit

    for codec in (
        "utf-8-sig",
        "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "gb18030",
    ):
        try:
            text = raw.decode(codec)
            break
        except UnicodeError:
            continue
    else:
        return [], 0
    folder = path.parent.resolve()
    assets, used = [], 0
    refs = local_image_refs(text)
    for ref in refs:
        if len(ref) > 4096 or "\x00" in ref:
            continue
        candidate = Path(ref.split("?", 1)[0].split("#", 1)[0])
        if ref.startswith("file:"):
            candidate = Path(urlsplit(ref).path)
            if os.name == "nt" and re.match(
                r"^/[A-Za-z]:", str(candidate).replace("\\", "/")
            ):
                candidate = Path(str(candidate)[1:])
        try:
            data_path = (folder / candidate).resolve()
            if data_path not in allowed and (
                not data_path.is_relative_to(folder) or ref.startswith("file:")
            ):
                continue
            if not data_path.is_file() or data_path.stat().st_size > 16 * 1024 * 1024:
                continue
            with data_path.open("rb") as f:
                header = f.read(16)
                if not (
                    header.startswith(
                        (
                            b"\x89PNG\r\n\x1a\n",
                            b"\xff\xd8\xff",
                            b"GIF87a",
                            b"GIF89a",
                            b"BM",
                            b"II*\0",
                            b"MM\0*",
                            b"\0\0\1\0",
                        )
                    )
                    or (header[:4] == b"RIFF" and header[8:12] == b"WEBP")
                ):
                    continue
                if used + data_path.stat().st_size > remaining:
                    raise ValueError("原件与 Markdown 配图合计超过附件限额。")
                data = header + f.read(min(remaining - used, 16 * 1024 * 1024) + 1)
        except (OSError, RuntimeError):
            continue
        if len(data) > min(remaining - used, 16 * 1024 * 1024):
            raise ValueError("读取 Markdown 配图时超过附件限额。")
        used += len(data)
        assets.append(
            {"ref": ref, "content_base64": base64.b64encode(data).decode("ascii")}
        )
    return assets, used


def make_documents(paths, image_files=()):
    """按传入顺序读取文件，保留原文件名。"""
    allowed = {p.resolve() for p in image_files}
    documents, total = [], 0
    for path in paths:
        if path.stat().st_size > MAX_BYTES - total:
            raise ValueError("每笔任务的附件原始字节合计最多 256 MiB。")
        raw = path.read_bytes()
        total += len(raw)
        if not raw or total > MAX_BYTES:
            raise ValueError(f"附件为空或合计过大：{path.name}")
        item = {"source_filename": path.name, "content_base64": base64.b64encode(raw).decode("ascii")}
        if path.suffix.lower() in (".md", ".markdown"):
            assets, size = markdown_image_assets(path, raw, allowed, MAX_BYTES-total)
            if assets:
                item["image_assets"] = assets
            total += size
        documents.append(item)
    return documents


def check_result(result, names=None, business_tag=None):
    finance = canonical_tag(business_tag) == "finance"
    organized = not finance and result.get("processing_mode") == "organize"
    prompt, docs = result.get("translation_prompt"), result.get("documents_markdown")
    if not isinstance(docs, list) or (not organized and (not isinstance(prompt, str) or not prompt.strip())):
        raise ValueError("结果缺少项目 Prompt 或附件 Markdown 列表。")
    if finance and docs:
        raise ValueError("金融单只交付项目 Prompt，documents_markdown 应为空数组。")
    if (business_tag or "").strip().casefold() == "patent" and result.get("processing_mode") != "patent-reading-prompt/1":
        raise ValueError("该任务未返回专利定稿，请核对 8787 是否已支持 patent 发送值。")
    if not all(isinstance(doc, dict) for doc in docs):
        raise ValueError("材料列表中有无效条目。")
    md_docs = [doc for doc in docs if Path(str(doc.get("source_filename", ""))).suffix.lower() in (".md", ".markdown")]
    if md_docs or any(Path(n).suffix.lower() in (".md", ".markdown") for n in (names or [])):
        texts = [prompt or "", *(doc.get("markdown", "") for doc in md_docs)]
        if any(isinstance(text, str) and re.search(r"data:image/[^,\s]+;base64,[A-Za-z0-9+/]{8}", text, re.I)
               for text in texts):
            raise ValueError("Markdown 交付中仍有图片编码，请核实图片转写结果。")
    if not finance and names is not None and [doc.get("source_filename") for doc in docs] != names:
        raise ValueError("返回附件与提交清单的文件名或顺序不同。")
    return prompt, docs, organized


def save_result(out, result, names=None, json_name="result.json", business_tag=None):
    prompt, docs, organized = check_result(result, names, business_tag)
    if not json_name or re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', json_name) or json_name in (".",".."):
        raise ValueError("JSON 输出名须为当前目录下的单个文件名。")
    outputs = {} if organized else {"翻译Prompt.md": prompt}
    used = {unicodedata.normalize("NFC", n).casefold() for n in (json_name, "翻译Prompt.md")}
    if len(used) != 2:
        raise ValueError("JSON 输出名与项目 Prompt 冲突。")
    has_names = any("markdown_filename" in doc for doc in docs)
    for i, doc in enumerate(docs, 1):
        name, body = doc["source_filename"], doc["markdown"]
        if not isinstance(name, str) or not name or "/" in name or "\\" in name or not isinstance(body, str) or not body.strip():
            raise ValueError("返回的原件文件名或 Markdown 正文异常。")
        # New results name the file themselves. Only historical results use the old convention.
        filename = doc.get("markdown_filename") if has_names else f"{i:02d}-{Path(name).stem}.md"
        if (not isinstance(filename, str) or Path(filename).suffix.lower() != ".md"
                or re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', filename)
                or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", filename.split(".", 1)[0].rstrip(" "))):
            raise ValueError("返回的 markdown_filename 不是可保存的 Markdown 文件名。")
        normalized = unicodedata.normalize("NFC", filename).casefold()
        if normalized in used:
            raise ValueError(f"返回的 Markdown 文件名重复或与输出文件冲突：{filename}")
        used.add(normalized)
        outputs[filename] = body
    outputs[json_name] = json.dumps(result, ensure_ascii=False, indent=2)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        for filename, text in outputs.items():
            if (out / filename).is_dir():
                raise ValueError(f"输出目录中已有同名文件夹：{filename}")
            (stage / filename).write_bytes(text.encode("utf-8"))
        for filename in outputs:
            (stage / filename).replace(out / filename)
    print(f"已保存 {len(docs)} 份材料 Markdown" + ("" if organized else " 和 1 份项目 Prompt")
          + f"，目录为 {out.resolve()}")


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--out", type=Path, required=True)
    for name in ("project", "source", "target"):
        args.add_argument("--" + name)
    args.add_argument("--tag", help="business_tag: " + ", ".join(BUSINESS_TAGS))
    args.add_argument("--requirements", default="")
    args.add_argument("--file", action="append", type=Path, default=[])
    args.add_argument("--image", type=Path, action="append", default=[], help="允许读取 Markdown 目录外的指定配图，可重复")
    args.add_argument("--resume", action="store_true")
    args.add_argument("--organize", action="store_true", help="仅整理 IM 项目材料，交付可编辑的 Markdown")
    args.add_argument("--output-mode", choices=("prompt_only",), help=argparse.SUPPRESS)
    opt = args.parse_args()
    if not opt.resume and not all((opt.project, opt.tag, opt.source, opt.target)):
        args.error("首次提交需提供 --project、--tag、--source 和 --target。")
    if not opt.resume and opt.output_mode and (opt.organize or opt.tag.strip().casefold() not in ("金融", "finance")):
        args.error("--output-mode 适用于金融 submit。")
    key = read_key()
    opt.out.mkdir(parents=True, exist_ok=True)
    task_file = opt.out / "task_id.txt"
    names_file = opt.out / "source_filenames.json"
    tag_file = opt.out / "business_tag.txt"
    image_count_file = opt.out / "markdown_image_assets.txt"
    tag = opt.tag
    if tag_file.exists():
        saved_tag = tag_file.read_text(encoding="utf-8").strip()
        if tag and canonical_tag(tag) != canonical_tag(saved_tag):
            raise ValueError("业务标签与本单提交时保存的标签不同。")
        tag = saved_tag
    if opt.resume:
        if not task_file.exists():
            raise ValueError("此目录尚无任务号，请用相同目录、原参数和原附件重发首次命令。")
        task = task_file.read_text(encoding="utf-8").strip()
        names = json.loads(names_file.read_text(encoding="utf-8")) if names_file.exists() else None
        if not tag:
            # Older financial callers recorded their submit intent in output_mode.txt.
            old_mode = opt.out / "output_mode.txt"
            if old_mode.is_file() and old_mode.read_text(encoding="utf-8").strip() == "prompt_only":
                tag = "金融"
    else:
        docs = make_documents(opt.file, opt.image)
        names = [doc["source_filename"] for doc in docs]
        key_file = opt.out / "submission_key.txt"
        # Keep the exact wire value with the key even if the first response is lost.
        if not key_file.exists() and not tag_file.exists():
            tag = canonical_tag(tag)
            tag_file.write_text(tag, encoding="utf-8")
        try:
            with key_file.open("x", encoding="utf-8") as stream:
                stream.write(str(uuid.uuid4()))
        except FileExistsError:
            pass
        idem = str(uuid.UUID(key_file.read_text(encoding="utf-8").strip()))
        options = {"output_mode": opt.output_mode} if opt.output_mode else {}
        receipt = call(key, "organize" if opt.organize else "submit", project_name=opt.project, business_tag=tag,
                       source_language=opt.source, target_language=opt.target, translation_requirements=opt.requirements,
                       documents=docs, submission_key=idem, **options)
        task = receipt.get("task_id", "")
        if receipt.get("submission_key") != idem or not re.fullmatch(r"mat_[0-9a-f]{32}", task):
            raise ValueError("任务回执与本次提交不符。")
        names_file.write_bytes(json.dumps(names, ensure_ascii=False).encode("utf-8"))
        if any(Path(n).suffix.lower() in (".md", ".markdown") for n in names):
            count = sum(len(doc.get("image_assets", [])) for doc in docs)
            image_count_file.write_text(str(count), encoding="utf-8")
        tag_file.write_text(tag.strip(), encoding="utf-8")
        task_file.write_text(task, encoding="utf-8")
    if not re.fullmatch(r"mat_[0-9a-f]{32}", task):
        raise ValueError("任务号格式无效。")
    print("task_id =", task, flush=True)
    while True:
        state = call(key, "status", task_id=task)
        if state.get("task_id") != task:
            raise ValueError("状态回执的任务号不匹配。")
        if image_count_file.is_file() and state.get("markdown_image_assets_received") != int(image_count_file.read_text(encoding="utf-8")):
            raise ValueError("当前任务没有按新版 Markdown 协议收齐配图，请核实 Worker 和 Langflow 网关版本。")
        print(state["status"], state.get("stage", ""), state.get("current_file") or "",
              f"{state.get('documents_completed', 0)}/{state.get('documents_total', 0)}", flush=True)
        if state["status"] == "completed":
            break
        if state["status"] not in ("queued", "running"):
            raise RuntimeError(f"任务已终止：{state['status']}。请保留任务号。")
        time.sleep(5)
    save_result(opt.out, call(key, "result", task_id=task), names, business_tag=tag)
    if opt.resume and tag and not tag_file.exists():
        tag_file.write_text(tag.strip(), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, RuntimeError, OSError) as exc:
        sys.exit(str(exc))
