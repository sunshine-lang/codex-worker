import base64
import json

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from codex_remote_worker.finance_source import PIPELINE, extract_workbook, position_notes, verify_source_marks, wire_requirements
from codex_remote_worker.material_finance import open_position_amounts
from codex_remote_worker.material_service import create_material_app
from test_materials import AUTH, ROUTE, example_prompt, request, settings, wait


def source_file(path):
    book = Workbook()
    sheet = book.active
    sheet.title = "i18n"
    for pair in [("en-US", "zh"), ("Stop-loss: 5%, leverage: 10x → Position size: 75 USDC", None),
                 ("A 75 USDC position with 10x leverage and a 5% stop-loss. Margin basis is unspecified.", None),
                 ('<p>[Join]&lt;<a href="https://example.test">https://example.test</a>&gt;</p>', None)]:
        sheet.append(pair)
    book.save(path)
    return {"source_filename": path.name, "content_base64": base64.b64encode(path.read_bytes()).decode()}


def test_finance_submit_reads_raw_rows_and_returns_only_prompt(tmp_path):
    doc = source_file(tmp_path/"finance.xlsx")
    prompt = example_prompt("本单仓位示例见 F1S1!A2。")

    async def agent(_settings, folder, session):
        assert session.model_documents() == [{"document": 0, "source_filename": "finance.xlsx",
                                              "sheets": [{"id": "F1S1", "sheet": "i18n"}]}]
        with pytest.raises(ValueError, match="读完"):
            session.prompt(json.dumps({"translation_prompt": prompt}))
        part = json.loads(session.call("material_read", {"document": 0, "offset": 0})[0]["text"])
        rows = json.loads(part["source_rows"])["sheets"][0]["rows"]
        assert part["next_offset"] is None and [r["ref"] for r in rows] == ["F1S1!A2", "F1S1!A3", "F1S1!A4"]
        assert rows[-1]["html"].startswith("<p>[Join]") and "https://example.test" in rows[-1]["text"]
        assert not list(folder.rglob("*.md")) and not list(folder.rglob("*.docx"))
        return session.prompt(json.dumps({"translation_prompt": prompt}))

    with TestClient(create_material_app(settings(tmp_path/"worker"), agent)) as client:
        data = request([doc], business_tag="金融")
        receipt = client.post(ROUTE, headers=AUTH, json=data).json()
        assert receipt["material_pipeline"] == PIPELINE
        tid = receipt["task_id"]
        assert wait(client, tid, "completed")["documents_completed"] == 1
        result = client.get(f"{ROUTE}/{tid}/result", headers=AUTH).json()
        assert set(result) == {"translation_prompt", "documents_markdown"} and result["documents_markdown"] == []
        assert any(all(s in line for s in ("待确认", "75 USDC", "F1S1!A2", "F1S1!A3"))
                   for line in result["translation_prompt"].splitlines())
        assert client.post(ROUTE, headers=AUTH, json=data).json()["task_id"] == tid
        assert client.post(ROUTE, headers=AUTH, json={**data, "output_mode": "documents"}).status_code == 409
        new_request = request([doc], business_tag="finance")
        assert client.post(ROUTE, headers=AUTH, json={**new_request, "output_mode": "documents"}).status_code == 422


@pytest.mark.parametrize("basis, expected", [
    ("Position size: 75 USDC. Margin basis is unspecified.", ["75 USDC"]),
    ("Notional position size: 75 USDC", []),
    ("Position size: 75 USDC (initial margin)", []),
    ("75 USDC position", ["75 USDC"]),
])
def test_uncertain_position_basis(basis, expected):
    assert open_position_amounts("5% stop-loss; 10x leverage. " + basis) == expected


def test_source_references_support_native_and_structured_transport(tmp_path):
    path = tmp_path/"finance.xlsx"
    source_file(path)
    books = [extract_workbook(path, path.name, 1, "en-US", "zh")]
    for sources, text in [(books, ""), ([], wire_requirements("翻译本单", books))]:
        assert position_notes(sources, text) == [("75 USDC", ["F1S1!A2", "F1S1!A3"])]
        verify_source_marks("见 F1S1!A3", sources, text)
        with pytest.raises(ValueError, match="不在"):
            verify_source_marks("见 F1S1!A88", sources, text)
        with pytest.raises(ValueError, match="定位"):
            verify_source_marks("按原文翻译。", sources, text)
