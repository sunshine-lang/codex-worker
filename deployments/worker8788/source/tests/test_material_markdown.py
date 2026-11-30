import base64
import io
import json
import runpy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from codex_remote_worker import material_image_source as media
from codex_remote_worker.material_patent_session import (
    PatentEvidenceSession,
    PatentReviewSession,
)
from codex_remote_worker.material_service import create_material_app
from test_materials import AUTH, ROUTE, example_prompt, request, settings, wait


def png(color):
    stream = io.BytesIO()
    Image.new("RGB", (12, 10), color).save(stream, "PNG")
    return stream.getvalue()


@pytest.mark.parametrize(
    "tag", ["patent", "im", "ict", "life_science", "finance", "game"]
)
def test_real_markdown_intake_uses_images_before_delivery(tmp_path, monkeypatch, tag):
    root = Path(__file__).resolve().parents[4]
    make_docs = runpy.run_path(str(root / "integrations/materials/material_client.py"))[
        "make_documents"
    ]
    local, web, inline = png("red"), png("green"), png("blue")
    md = tmp_path / "Guide.md"
    assets = tmp_path / "images"
    assets.mkdir()
    (assets / "示意 图.png").write_bytes(local)
    uri = "data:image/png;base64," + base64.b64encode(inline).decode()
    md.write_text(
        f"# 说明\n\n![相对图片][fig]\n\n[fig]: <images/示意 图.png>\n\n"
        f'<img src="https://example.test/screen.png" alt="网页图片">\n\n'
        f"![内嵌图]({uri})\n\n![缺图](missing.png)\n\n`![示例](never-read.png)`",
        encoding="utf-8",
    )
    docs = make_docs([md])
    assert len(docs) == 1 and len(docs[0]["image_assets"]) == 1
    assert base64.b64decode(docs[0]["content_base64"]) == md.read_bytes()
    calls = []

    def get(url):
        calls.append(url)
        return web

    monkeypatch.setattr(media, "fetch_picture", get)
    expected = ["红色图中可见第一项。", "绿色图中可见第二项。", "蓝色图中可见第三项。"]
    rounds = []

    async def agent(_, folder, session):
        for i in range(len(session.docs)):
            offset = 0
            while offset is not None:
                response = json.loads(
                    session.call("material_read", {"document": i, "offset": offset})[0][
                        "text"
                    ]
                )
                offset = response["next_offset"]
        if isinstance(session, PatentEvidenceSession):
            rounds.append(type(session).__name__)
            assert len(session.sources[0]["views"]) == 3
            for n, data in enumerate([local, web, inline], 1):
                args = {"document": 0, "number": n}
                pic = session.call("material_figure", args)[1]
                assert (
                    pic["type"] == "inputImage"
                    and base64.b64decode(pic["imageUrl"].split(",", 1)[1]) == data
                )
                if isinstance(session, PatentReviewSession):
                    session.call(
                        "material_verify", {**args, "decision": "keep", "text": ""}
                    )
                else:
                    session.call("material_note", {**args, "text": expected[n - 1]})
            return session.prompt('{"complete":true}')
        assert all(x in session.read_source(0) for x in expected)
        prompt = example_prompt(
            "据 F1 说明与图 1–3 执行。图 4 未提供，待确认。"
            if tag == "finance"
            else "[材料](material:0) 指南。"
        )
        return session.prompt(json.dumps({"translation_prompt": prompt}))

    with TestClient(create_material_app(settings(tmp_path / "db"), agent)) as http:
        req = request(docs, business_tag=tag)
        ack = http.post(ROUTE, headers=AUTH, json=req).json()
        tid = ack["task_id"]
        wait(http, tid, "completed")
        result = http.get(ROUTE + "/" + tid + "/result", headers=AUTH).json()
        assert http.post(ROUTE, headers=AUTH, json=req).json()["task_id"] == tid
        docs[0]["image_assets"][0]["content_base64"] = base64.b64encode(web).decode()
        assert http.post(ROUTE, headers=AUTH, json=req).status_code == 409
    assert calls == ["https://example.test/screen.png"]
    assert "data:image/" not in json.dumps(result)
    assert len(rounds) == (2 if tag == "patent" else 1)
    if tag == "finance":
        assert (
            set(result) == {"translation_prompt", "documents_markdown"}
            and result["documents_markdown"] == []
        )
    else:
        reading = result["documents_markdown"][0]["markdown"]
        assert all(
            f"〔原图 {i}〕{text}" in reading for i, text in enumerate(expected, 1)
        )
        assert (
            "待确认" in reading
            and "未随单提供" in reading
            and "never-read.png" in reading
        )
        assert "example.test" not in reading and len(result["documents_markdown"]) == 1


def test_remote_image_requires_public_peer(monkeypatch):
    monkeypatch.setattr(
        media.socket,
        "getaddrinfo",
        lambda *a, **kw: [(None, None, None, "", ("127.0.0.1", 80))],
    )
    with pytest.raises(media.MissingImage, match="公网"):
        media.fetch_picture("http://example.test/image.png")


def test_markdown_missing_sources_and_code_examples(tmp_path, monkeypatch):
    from codex_remote_worker.common import file_digest
    from codex_remote_worker.material_markdown import prepare_markdown, markdown_body

    md = tmp_path / "guide.md"
    image = png("white")
    b64 = base64.b64encode(image).decode()
    md.write_text(
        f"# 数据\n\n![缺图](no.png)\n\nhttps://invalid.example/a.png\n\n"
        f"{b64}\n\n```markdown\n![示例](data:image/png;base64,{b64})\n```",
        encoding="utf-8",
    )

    def unavailable(url):
        raise media.MissingImage("图片服务返回 HTTP 404")

    monkeypatch.setattr(media, "fetch_picture", unavailable)
    s = prepare_markdown(md, {"sha256": file_digest(md)}, tmp_path / "parts")
    assert len(s["views"]) == 1 and s["views"][0]["figure"] == 3
    text = markdown_body(s, ["图为白色方块。"])
    assert (
        "〔原图 1〕待确认" in text and "〔原图 2〕待确认：图片服务返回 HTTP 404" in text
    )
    assert "〔原图 3〕图为白色方块。" in text
    assert b64 not in text and "data:image/" not in text


def test_client_limits_local_resources_to_material_scope(tmp_path):
    root = Path(__file__).resolve().parents[4]
    make_docs = runpy.run_path(str(root / "integrations/materials/material_client.py"))[
        "make_documents"
    ]
    local = tmp_path / "materials"
    local.mkdir()
    outer = tmp_path / "outer.png"
    outer.write_bytes(png("red"))
    dummy = local / "not-image.png"
    dummy.write_text("ordinary text")
    md = local / "guide.markdown"
    md.write_text(
        "![图](../outer.png)\n\n![其他](not-image.png)\n\n"
        "```md\n![代码](hidden.png)\n```",
        encoding="utf-8",
    )
    (local / "hidden.png").write_bytes(png("white"))
    assert "image_assets" not in make_docs([md])[0]
    assert [a["ref"] for a in make_docs([md], [outer])[0]["image_assets"]] == [
        "../outer.png"
    ]


def test_finance_mix_preserves_excel_locators_and_markdown_questions(tmp_path):
    from test_material_finance import source_file

    md = {
        "source_filename": "说明.md",
        "content_base64": base64.b64encode("![规则](missing.png)".encode()).decode(),
    }
    sheet = source_file(tmp_path / "表.xlsx")

    async def agent(_, folder, session):
        assert [v["document"] for v in session.model_documents()] == [0, 1]
        for i in (0, 1):
            page = json.loads(
                session.call("material_read", {"document": i, "offset": 0})[0]["text"]
            )
            assert page["next_offset"] is None
        return session.prompt(
            json.dumps({"translation_prompt": example_prompt("工作表见 F2S1!A2。")})
        )

    with TestClient(create_material_app(settings(tmp_path / "db"), agent)) as http:
        ack = http.post(
            ROUTE, headers=AUTH, json=request([md, sheet], business_tag="finance")
        ).json()
        wait(http, ack["task_id"], "completed")
        r = http.get(f"{ROUTE}/{ack['task_id']}/result", headers=AUTH).json()
        assert (
            r["documents_markdown"] == []
            and "F1 〔原图 1〕待确认" in r["translation_prompt"]
        )


def test_redirect_rechecks_address_and_does_not_forward_credentials(monkeypatch):
    calls = []

    def dns(host, port, **kw):
        return [
            (
                None,
                None,
                None,
                "",
                ("93.184.216.34" if host == "public.test" else "127.0.0.1", port),
            )
        ]

    class Connection:
        def __init__(self, *a, **kw):
            pass

        def request(self, method, path, headers):
            calls.append((method, path, headers))

        def getresponse(self):
            from types import SimpleNamespace

            return SimpleNamespace(
                status=302, getheader=lambda _: "http://private.test/image.png"
            )

        def close(self):
            pass

    monkeypatch.setattr(media.socket, "getaddrinfo", dns)
    monkeypatch.setattr(
        media.socket, "create_connection", lambda addr, timeout: object()
    )
    monkeypatch.setattr(media.http.client, "HTTPConnection", Connection)
    with pytest.raises(media.MissingImage, match="公网"):
        media.fetch_picture("http://public.test/image.png")
    assert len(calls) == 1 and set(calls[0][2]) == {"Accept", "Connection"}


def test_picture_fallback_and_inline_code_stay_distinct():
    from codex_remote_worker.material_markdown import HtmlPictures

    received = []

    def caption(ref, alt):
        received.append((ref, alt))
        return "图示文字"

    s = '<div><picture><source srcset="a.webp 1x"><img src="a.png" alt="图"></picture></div>'
    assert HtmlPictures(s, caption).render() == "<div>图示文字</div>"
    assert received == [("a.png", "图")]
