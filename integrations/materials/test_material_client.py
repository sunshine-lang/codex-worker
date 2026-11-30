from pathlib import Path
import io
import json
import runpy
import sys
from types import SimpleNamespace

import pytest


save = runpy.run_path(str(Path(__file__).with_name("material_client.py")))["save_result"]


def result(*docs):
    return {"translation_prompt": "项目说明", "documents_markdown": list(docs)}


def test_save_organized_materials_without_project_prompt(tmp_path):
    doc = {"source_filename": "客户.docx", "markdown_filename": "01-客户.md", "markdown": "# 客户指南\n\n## 规则\n"}
    data = {"processing_mode": "organize", "documents_markdown": [doc]}
    save(tmp_path, data, ["客户.docx"])
    assert (tmp_path / "01-客户.md").read_text() == doc["markdown"]
    assert json.loads((tmp_path / "result.json").read_bytes()) == data
    assert not (tmp_path / "翻译Prompt.md").exists()


def test_download_uses_server_names_and_can_read_historical_results(tmp_path):
    old = {"source_filename": "同名.pdf", "markdown": "原文"}
    new = {**old, "markdown_filename": "实际  交付.md"}
    save(tmp_path / "new", result(new), ["同名.pdf"])
    assert (tmp_path / "new/实际  交付.md").read_bytes() == "原文".encode()
    assert not (tmp_path / "new/01-同名.md").exists()
    save(tmp_path / "old", result(old, {**old,"source_filename":"同名.docx"}))
    assert (tmp_path / "old/01-同名.md").is_file() and (tmp_path / "old/02-同名.md").is_file()
    save(tmp_path / "none", result(), [])
    assert (tmp_path/"none/翻译Prompt.md").is_file()


@pytest.mark.parametrize("bad", ["../other.md", r"..\other.md", "C:other.md", "NUL.md", "翻译Prompt.md", "",
                                  "01-ONE.MD", None])
def test_bad_delivered_names_are_rejected_before_writing(tmp_path, bad):
    first = {"source_filename":"one.txt", "markdown_filename":"01-one.md", "markdown":"one"}
    last = {**first,"source_filename":"two.pdf", "markdown_filename":bad}
    with pytest.raises(ValueError):
        save(tmp_path, result(first,last))
    assert not list(tmp_path.iterdir())


def test_partially_upgraded_item_is_reported(tmp_path):
    with pytest.raises(ValueError):
        save(tmp_path, result({"source_filename":"a","markdown_filename":"01-a.md","markdown":"one"},
                              {"source_filename":"b","markdown":"two"}))
    assert not list(tmp_path.iterdir())


def test_finance_delivery_with_source_files_and_zero_materials(tmp_path):
    data = result()
    names = ["terms.xlsx", "rates.xlsx"]
    save(tmp_path, data, names, business_tag="  Finance ")
    assert [p.name for p in tmp_path.glob("*.md")] == ["翻译Prompt.md"]
    assert json.loads((tmp_path/"result.json").read_bytes()) == data
    with_docs = result(*[{"source_filename": n, "markdown": n} for n in names])
    attempts = [(data, "IM"), (data, "专利"), (data, "生科"), (with_docs, "金融"),
                ({**data, "processing_mode": "prompt_only"}, "生科"),
                ({"processing_mode": "organize", "documents_markdown": []}, "金融"),
                ({**data, "translation_prompt": "  "}, "金融")]
    for reply, tag in attempts:
        with pytest.raises(ValueError):
            save(tmp_path/"wrong", reply, names, business_tag=tag)
    assert not (tmp_path/"wrong").exists()


def test_agreed_wire_tags_and_patent_delivery(tmp_path):
    api = runpy.run_path(str(Path(__file__).with_name("material_client.py")))
    labels = ["专利", "IM 智慧制造", "ICT", "生科", "金融", "游戏"]
    agreed = ["patent", "im", "ict", "life_science", "finance", "game"]
    assert [api["canonical_tag"](label) for label in labels] == agreed
    assert [api["canonical_tag"](tag) for tag in agreed] == agreed
    with pytest.raises(ValueError, match="专利定稿"):
        save(tmp_path/"wrong", result(), [], business_tag="patent")
    data = {**result(), "processing_mode": "patent-reading-prompt/1"}
    save(tmp_path/"valid", data, [], business_tag="patent")


def test_client_resumes_with_accepted_submit_tag(tmp_path, monkeypatch):
    main = runpy.run_path(str(Path(__file__).with_name("material_client.py")))["main"]
    out = tmp_path/"out"
    workbook = tmp_path/"one.xlsx"
    workbook.write_bytes(b"source")
    tid = "mat_"+"1"*32
    calls = []
    def call(_key, op, **fields):
        calls.append(op)
        if op == "submit":
            assert fields["business_tag"] == "finance" and "output_mode" not in fields
            return {"task_id": tid, "submission_key": fields["submission_key"]}
        assert fields == {"task_id": tid}
        if op == "status":
            return {"task_id": tid, "status": "completed"}
        if calls.count("result") == 1:
            raise ConnectionError("network interrupted after acceptance")
        return result()

    monkeypatch.setitem(main.__globals__, "call", call)
    monkeypatch.setitem(main.__globals__, "read_key", lambda: "fixture")
    args = ["client", "--out", str(out)]
    monkeypatch.setattr(sys, "argv", args+["--project","p","--source","en","--target","zh",
                                           "--tag","金融","--file",str(workbook)])
    with pytest.raises(ConnectionError):
        main()
    assert (out/"business_tag.txt").read_text() == "finance"
    assert json.loads((out/"source_filenames.json").read_bytes()) == [workbook.name]
    monkeypatch.setattr(sys, "argv", args+["--resume", "--tag", "专利"])
    with pytest.raises(ValueError, match="业务标签"):
        main()
    monkeypatch.setattr(sys, "argv", args+["--resume"])
    main()
    assert calls == ["submit", "status", "result", "status", "result"]
    assert json.loads((out/"result.json").read_bytes()) == result()


def test_resume_legacy_directory_uses_saved_submission_intent(tmp_path, monkeypatch):
    main = runpy.run_path(str(Path(__file__).with_name("material_client.py")))["main"]
    tid = "mat_"+"2"*32
    (tmp_path/"task_id.txt").write_text(tid)
    (tmp_path/"source_filenames.json").write_text('["terms.xlsx"]')
    monkeypatch.setitem(main.__globals__, "read_key", lambda: "fixture")
    monkeypatch.setitem(main.__globals__, "call", lambda _key, op, **fields:
                        {"task_id": tid, "status": "completed"} if op == "status" else result())
    monkeypatch.setattr(sys, "argv", ["client", "--out", str(tmp_path), "--resume"])
    with pytest.raises(ValueError, match="提交清单"):
        main()
    (tmp_path/"output_mode.txt").write_text("prompt_only")
    main()
    assert (tmp_path/"business_tag.txt").read_text() == "金融"
    assert json.loads((tmp_path/"result.json").read_bytes()) == result()


@pytest.mark.parametrize("export_files", [False, True])
def test_result_command_preserves_json_mode_and_can_save_delivered_names(tmp_path, monkeypatch, export_files):
    here = Path(__file__).parent
    module = runpy.run_path(str(here/"call.py"))
    data = result({"source_filename":"示例.pdf","markdown_filename":"服务端指定.md","markdown":"正文"})
    envelope = {"outputs":[{"outputs":[{"component_id":"ChatOutput-Materials",
                "results":{"message":{"text":json.dumps(data)}}}]}]}
    def open_request(*args, **kwargs):
        return io.BytesIO(json.dumps(envelope).encode())
    monkeypatch.setitem(module["main"].__globals__, "build_opener", lambda *_:SimpleNamespace(open=open_request))
    monkeypatch.syspath_prepend(str(here))
    monkeypatch.setenv("LANGFLOW_API_KEY", "local-fixture")
    target = tmp_path/"received.json"
    args = ["call.py","--flow-url","https://worker.example.test","result","mat_"+"1"*32,"--output",str(target)]
    monkeypatch.setattr(sys, "argv", args + (["--save-markdown"] if export_files else []))
    assert module["main"]() == 0 and json.loads(target.read_bytes()) == data
    assert (tmp_path/"服务端指定.md").is_file() == export_files
    assert (tmp_path/"翻译Prompt.md").is_file() == export_files
