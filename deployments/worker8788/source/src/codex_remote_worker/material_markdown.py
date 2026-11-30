"""Parse Markdown into text fragments and actual pictures for the normal visual-review sessions."""

from html.parser import HTMLParser
import json
from pathlib import Path
import re
import uuid
from urllib.parse import urlsplit

from .common import JobError, file_digest
from .material_documents import MAX_DELIVERY, pandoc_executable, run_converter
from .material_image_source import (
    MissingImage,
    image_bytes,
    image_key,
    validate_picture,
)
from .material_text import decode_text

SUFFIXES = {".md", ".markdown"}
INLINE_DATA = re.compile(
    r"data:image/[\w.+-]+(?:;[\w.=-]+)*;base64,[a-zA-Z0-9+/=%]*(?:\r?\n[ \t]*[A-Za-z0-9+/=]{16,})*",
    re.I,
)
RAW_IMAGE = re.compile(r"(?:iVBORw0KGgo|/9j/|R0lGOD[lh]|UklGR)[A-Za-z0-9+/\s]*={0,2}")


def standalone_target(inlines):
    if not inlines:
        return None
    if len(inlines) == 1 and inlines[0].get("t") == "Link":
        _, label, target = inlines[0]["c"]
        if len(label) != 1 or label[0].get("c") != target[0]:
            return None
        value = target[0]
    elif all(n.get("t") in ("Str", "Space") for n in inlines):
        value = "".join(n.get("c", " ") for n in inlines)
    else:
        return None
    if value.lower().startswith("data:image/"):
        return value
    if len(value) > 32 and RAW_IMAGE.fullmatch(value):
        return (
            "data:image/png;base64," + value
        )  # The image decoder detects the actual format.
    try:
        path = urlsplit(value).path
    except ValueError:
        return None
    if re.search(r"\.(?:png|jpe?g|gif|webp|bmp|tiff?)$", path, re.I) and not re.search(
        r"\s", value
    ):
        return value
    return None


class HtmlPictures(HTMLParser):
    def __init__(self, source, replace):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.starts = [0, *(m.end() for m in re.finditer("\n", source))]
        self.replace = replace
        self.edits = []
        self.candidates = None

    def position(self):
        line, col = self.getpos()
        return self.starts[line - 1] + col

    def finish_picture(self):
        if self.candidates:
            selected = next(
                (c for c in self.candidates if c[0] == "img" and c[1]),
                self.candidates[0],
            )
            _, ref, alt, index = selected
            self.edits[index][2] = self.replace(ref, alt)
        self.candidates = None

    def handle_starttag(self, tag, attrs):
        if tag not in ("picture", "img", "source"):
            return
        fields = dict(attrs)
        if tag == "source" and "srcset" not in fields:
            return
        at = self.position()
        edit = [at, at + len(self.get_starttag_text()), ""]
        self.edits.append(edit)
        if tag == "picture":
            self.finish_picture()
            self.candidates = []
            return
        srcset = (fields.get("srcset") or "").strip()
        first = srcset.split()[0] if srcset else ""
        if not first.lower().startswith("data:"):
            first = first.split(",")[0]
        ref, alt = (
            fields.get("src") or fields.get("data-src") or first,
            fields.get("alt") or "",
        )
        if self.candidates is not None:
            self.candidates.append((tag, ref, alt, len(self.edits) - 1))
        else:
            edit[2] = self.replace(ref, alt)

    def handle_endtag(self, tag):
        if tag == "picture":
            self.finish_picture()
            at = self.position()
            self.edits.append([at, self.source.index(">", at) + 1, ""])

    def render(self):
        self.feed(self.source)
        self.close()
        self.finish_picture()
        text = self.source
        for start, end, body in reversed(self.edits):
            text = text[:start] + body + text[end:]
        return text


def prepare_markdown(source, entry, folder, budget=MAX_DELIVERY):
    folder.mkdir(parents=True, exist_ok=True)
    if file_digest(source) != entry["sha256"]:
        raise JobError("INPUT_CHANGED", "Markdown 原件指纹与提交时不一致。")
    text, _ = decode_text(source.read_bytes())
    if len(text.encode()) > MAX_DELIVERY:
        raise JobError("LIMIT_EXCEEDED", "Markdown 原件过大。")
    original = folder / "original.md"
    original.write_text(text, encoding="utf-8")
    tree = folder / "document.json"
    pandoc = pandoc_executable()
    run_converter(
        [
            pandoc,
            "--sandbox",
            "-f",
            "gfm",
            "-t",
            "json",
            "-o",
            str(tree),
            str(original),
        ],
        folder,
    )
    ast = json.loads(tree.read_bytes())
    prefix = "MDFIG" + uuid.uuid4().hex + "X"
    assets = {
        image_key(a["ref"]): (source.parent / a["stored_name"], a["sha256"])
        for a in entry.get("image_assets", [])
    }
    slots, views, cache = [], [], {}
    image_dir = folder / "md-images"
    image_dir.mkdir(exist_ok=True)
    size = 0

    def picture(ref, alt):
        nonlocal size
        number = len(slots) + 1
        if number > 256:
            raise JobError("LIMIT_EXCEEDED", "单份 Markdown 图片数量超过 256。")
        if ref not in cache:
            try:
                data = image_bytes(ref, assets)
                validate_picture(data)
                size += len(data)
                if size > budget:
                    raise JobError(
                        "LIMIT_EXCEEDED", "本件 Markdown 图像合计超过材料大小限制。"
                    )
                path = image_dir / str(number)
                path.write_bytes(data)
                cache[ref] = path
            except MissingImage as exc:
                cache[ref] = str(exc)
        item = cache[ref]
        if isinstance(item, Path):
            slots.append(len(views))
            views.append(
                {
                    "kind": "markdown_figure",
                    "path": item,
                    "figure": number,
                    "alt": INLINE_DATA.sub("〔图片编码〕", alt)[:240],
                }
            )
        else:
            slots.append(f"〔原图 {number}〕待确认：{item}。")
        return f"{prefix}{number}END"

    def plain(n):
        if isinstance(n, list):
            return "".join(plain(i) for i in n)
        if not isinstance(n, dict):
            return ""
        return (
            n["c"]
            if n.get("t") == "Str"
            else (" " if n.get("t") == "Space" else plain(n.get("c")))
        )

    def replace(n):
        if isinstance(n, list):
            for child in n:
                replace(child)
        elif isinstance(n, dict):
            kind = n.get("t")
            if kind in ("Para", "Plain") and (target := standalone_target(n["c"])):
                n["c"] = [{"t": "Str", "c": picture(target, "")}]
            elif kind == "Image":
                _, alt, target = n["c"]
                marker = picture(target[0], plain(alt))
                n.update(t="Str", c=marker)
            elif kind in ("RawInline", "RawBlock") and n["c"][0] == "html":
                n["c"][1] = HtmlPictures(n["c"][1], picture).render()
            else:
                for child in n.values():
                    replace(child)

    replace(ast)
    tree.write_text(json.dumps(ast, ensure_ascii=False), encoding="utf-8")
    rendered = folder / "source.md"
    run_converter(
        [
            pandoc,
            "--sandbox",
            "-f",
            "json",
            "-t",
            "gfm",
            "--wrap=none",
            "-o",
            str(rendered),
            str(tree),
        ],
        folder,
    )
    body = INLINE_DATA.sub("〔已省略图片编码〕", rendered.read_text(encoding="utf-8"))
    # Literal code examples keep their syntax, but not a pasted raster payload.
    body = re.sub(
        r"(?<![A-Za-z0-9+/])(?:iVBORw0KGgo|/9j/|R0lGOD[lh]|UklGR)[A-Za-z0-9+/]{24,}={0,2}(?:\r?\n[ \t]*[A-Za-z0-9+/]{24,}={0,2})*",
        "〔已省略图片编码〕",
        body,
    )
    parts = []
    at = 0
    found = []
    for m in re.finditer(re.escape(prefix) + r"(\d+)END", body):
        num = int(m[1])
        found.append(num)
        parts.extend([body[at : m.start()], slots[num - 1]])
        at = m.end()
    if sorted(found) != list(range(1, len(slots) + 1)):
        raise JobError("INCOMPLETE_DELIVERY", "Markdown 图位与原文未能一一对应。")
    parts.append(body[at:])
    prepared = {
        "parts": parts,
        "views": views,
        "pages": [],
        "revisions": [],
        "markdown": True,
        "image_bytes": size,
    }
    rendered.write_text(markdown_body(prepared, None), encoding="utf-8")
    return prepared


def markdown_body(source, notes):
    from html import escape

    result = []
    for part in source["parts"]:
        if isinstance(part, str):
            result.append(part)
            continue
        view = source["views"][part]
        value = notes[part] if notes is not None else view["alt"]
        note = " ".join((value or "").split())
        # A caption is data even inside a table or a Markdown link.
        note = re.sub(r"([\\\[\]|`*_])", r"\\\1", escape(note, quote=False))
        result.append(f"〔原图 {view['figure']}〕{note}")
    return "".join(result)
