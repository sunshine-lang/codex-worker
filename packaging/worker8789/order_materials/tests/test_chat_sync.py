"""Check the staged 8789 application; no live service or model is used."""
import asyncio
from copy import deepcopy
from pathlib import Path
import json
import sqlite3
from uuid import uuid4

import pytest
from pydantic import SecretStr

from codex_remote_worker.chat_langflow import DEV_TRANSLATION_FLOW, Langflow
from codex_remote_worker.common import JobError, canonical, digest, now
from codex_remote_worker.config import ChatLangflow, load_settings
from codex_remote_worker.materials import materials_digest, materials_index
from codex_remote_worker.worker_materials import chat_order_materials
from test_chat_api import client_for, make_app, request_for, result_of
from test_orders import materials


def completed_order(app, settings, rpc, document, bundle):
    manager = app.state.translation_tasks
    task_id, stage = manager.new_stage()
    inputs = {}
    files = [("prompt_file", bundle["prompt_file"])]
    files.extend((f"ref_{i:04d}", item) for i, item in enumerate(bundle["reference_files"]))
    for role, item in files:
        raw = item["content"].encode("utf-8")
        name = role + ".md"
        (stage / "input" / name).write_bytes(raw)
        inputs[role] = {"filename": name, "display_name": item["filename"], "sha256": digest(raw), "bytes": len(raw)}
    source = canonical(document)
    (stage / "input" / "source_file.json").write_bytes(source)
    inputs["source_file"] = {"filename": "source_file.json", "sha256": digest(source), "bytes": len(source)}
    project = document["project_name"]
    task, _ = manager.store.accept({
        "task_id": task_id, "request_key": str(uuid4()), "fingerprint": "test",
        "created_at": now(), "status": "completed", "project_name": project,
        "inputs": inputs, "codex_thread_id": "test-thread",
    }, stage, manager.root / task_id, settings.queue_capacity, project_name_key=project)
    work = settings.data_root / "project-workspaces" / digest(task["project_id"].encode()) / "work"
    work.mkdir(parents=True, exist_ok=True)
    rpc.stored_workspaces["test-thread"] = str(work)
    return task_id


def test_chat_resumes_named_order_and_delivers_an_immutable_prompt(settings, monkeypatch):
    bundle = materials(count=4)
    bundle["prompt_file"]["content"] = "\ufeffOriginal prompt\r\nSecond line."
    last = bundle["reference_files"][-1]
    last["filename"] = "a" * 205 + ".md"

    def answer(message, _):
        assert set(message["document"]["guide_roles"]) == {"prompt", *(r["filename"] for r in bundle["reference_files"])}
        return {"reply": "收到反馈。"}

    app, settings, rpc = make_app(settings, monkeypatch, answer, port=8789, project_context_enabled=True)
    packet = request_for()
    owner = {k: packet[k] for k in ("project_id", "workspace_id")}

    async def exercise():
        async with app.router.lifespan_context(app), client_for(app, settings) as client:
            anchor = completed_order(app, settings, rpc, packet["document"], bundle)
            receipt = await client.post("/v1/chat", json={**packet, "translation_task_id": anchor})
            assert receipt.status_code == 202
            run = await result_of(client, receipt.json()["chat_run_id"])
            assert run["status"] == "completed" and run["result"] is None
            assert any(k == "thread/resume" and v["threadId"] == "test-thread" for k, v in rpc.calls)
            task = app.state.translation_tasks.store.get(anchor)
            saved = app.state.chat._saved_guides(task)
            assert chat_order_materials(settings.data_root, tuple(owner.values()), task, saved, {}) == bundle

            uploaded = await client.post("/v1/chat/files", params={**owner, "filename": "客户要求.md"},
                                         headers={"Idempotency-Key": str(uuid4())}, content=b"extra instruction")
            assert uploaded.status_code == 201
            attachment = uploaded.json()["file_id"]
            async def revise(run_id, workspace, thread, context):
                assert thread is None and workspace.name == run_id
                items = list(context.files.items.values())
                source = next(item for item in items if item["role"] == "prompt_file")
                assert source["filename"] == bundle["prompt_file"]["filename"]
                data = await context.files.read(source["file_id"])
                reference = next(item for item in items if item["filename"] == last["filename"])
                assert await context.files.read(reference["file_id"]) == last["content"]
                added = await context.files.read(attachment)
                return json.dumps({"reply": "已生成草稿。", "files": [{
                    "filename": "draft.md", "base_file_id": source["file_id"], "text": data + "\n" + added,
                }]})
            monkeypatch.setattr(app.state.worker.runner, "run_chat", revise)
            receipt = await client.post("/v1/chat", json={
                **owner, "request_id": str(uuid4()), "project_name": packet["document"]["project_name"],
                "message": "根据附件修改原 Prompt", "attachments": [attachment],
            })
            assert receipt.status_code == 202
            done = await result_of(client, receipt.json()["chat_run_id"])
            assert done["status"] == "completed", done
            out, = done["artifacts"]
            assert out["role"] == "prompt_draft" and out["source_task_id"] == anchor and out["version"] == 2
            versions = (await client.get("/v1/chat/files", params={**owner, "logical_id": out["logical_id"]})).json()["files"]
            assert [v["version"] for v in versions] == [2, 1] and versions[1]["file_id"] == out["parent_file_id"]
            assert (await client.get(versions[1]["download_path"])).content == bundle["prompt_file"]["content"].encode()
            assert (await client.get(out["download_path"])).text.endswith("extra instruction")
    asyncio.run(exercise())


def test_chat_translation_runs_the_development_flow_and_checks_materials(settings, monkeypatch):
    cfg = ChatLangflow(base_url="http://langflow.test", translation_flow_id=DEV_TRANSLATION_FLOW)
    app, settings, rpc = make_app(settings, monkeypatch, lambda *_: {"reply": "翻译。", "steps": [{"tool": "translate"}]},
                                  port=8789, project_context_enabled=True, chat_langflow=cfg,
                                  chat_langflow_api_key=SecretStr("fixture"))
    packet = request_for()
    owner = [packet["project_id"], packet["workspace_id"]]
    bundle = materials()
    folder = settings.data_root / "chat-workspaces" / digest(canonical(owner))
    folder.mkdir(parents=True)
    (folder / "translation-materials.json").write_bytes(canonical(bundle))
    sha = materials_digest(materials_index(bundle))
    operations = []

    async def exercise():
        async with app.router.lifespan_context(app), client_for(app, settings) as client:
            task_id = None
            translated_order = None
            mismatch = False
            def respond(path, body):
                nonlocal task_id, translated_order
                assert path == "/api/v1/run/advanced/" + str(DEV_TRANSLATION_FLOW)
                turn, = body["inputs"]
                assert turn["components"] == ["ChatInput-MVPInput"] and body["stream"] is False
                payload = json.loads(turn["input_value"])
                output, = body["outputs"]
                operation = payload.get("operation", "submit")
                operations.append(operation)
                if operation == "submit":
                    assert output == "ChatOutput-MVPResult"
                    fields = body["tweaks"]["CustomComponent-MVPInputs"]
                    assert fields["submission_key"] and json.loads(fields["materials_json"]) == bundle
                    assert [r["segment_id"] for r in payload["segments"]] == ["12"]
                    translated_order = deepcopy(payload)
                    translated_order["segments"][0]["target_text"] = "用于验证的译文"
                    task_id = completed_order(app, settings, rpc, payload, bundle)
                    value = {"task_id": task_id, "status": "queued", "materials_contract": "order-materials/1",
                             "project_name": payload["project_name"], "materials_sha256": sha}
                else:
                    assert output == "ChatOutput-MVPStatus" and "CustomComponent-MVPInputs" not in body["tweaks"]
                    assert payload["task_id"] == task_id
                    value = {"task_id": task_id, "status": "completed", "result_available": True}
                    if operation == "result":
                        value.update(result=translated_order, worker_input_verified=True, business_result_restored=True,
                                     business_result_sha256=digest(canonical(translated_order)),
                                     worker_result_hash_verified=True, materials_sha256="wrong" if mismatch else sha)
                return canonical({"outputs": [{"outputs": [{"component_id": output,
                                   "results": {"message": {"text": json.dumps(value)}}}]}]})

            monkeypatch.setattr(app.state.chat.langflow, "_json", respond)
            for mismatch in (False, True):
                receipt = await client.post("/v1/chat", json={**packet, "request_id": str(uuid4())})
                assert receipt.status_code == 202
                run = await result_of(client, receipt.json()["chat_run_id"])
                if mismatch:
                    assert run["status"] == "failed" and run["error"]["code"] == "LANGFLOW_RESULT_INVALID"
                else:
                    assert run["status"] == "completed", run
                    assert run["translation_task_id"] == task_id and run["result"]["changed_segment_ids"] == ["12"]
            assert operations == ["submit", "status", "result"] * 2

    asyncio.run(exercise())
    with pytest.raises(JobError, match="翻译资料"):
        chat_order_materials(settings.data_root, ("another", "workspace"), None, {}, {})
    foreign = ChatLangflow(base_url="http://langflow.test", translation_flow_id=uuid4())
    with pytest.raises(JobError) as exc:
        Langflow(settings.model_copy(update={"chat_langflow": foreign})).translation_flow()
    assert exc.value.code == "CHAT_TOOL_NOT_CONFIGURED"


def test_chat_uses_development_credentials(settings, tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    config.write_text(settings.model_dump_json(exclude={"service_token"}))
    private = settings.data_root / "private"
    private.mkdir(parents=True)
    creds = private / "credentials.local.json"
    fixture = {"CODEX_WORKER_SERVICE_TOKEN": settings.service_token.get_secret_value()}
    creds.write_text(json.dumps(fixture))
    monkeypatch.setenv("CODEX_WORKER_CHAT_LANGFLOW_API_KEY", "other-instance-fixture")
    monkeypatch.delenv("CODEX_WORKER_8789_CHAT_LANGFLOW_API_KEY", raising=False)
    assert load_settings(config, creds).chat_langflow_api_key is None
    creds.write_text(json.dumps({**fixture, "CODEX_WORKER_CHAT_LANGFLOW_API_KEY": "private-fixture"}))
    assert load_settings(config, creds).chat_langflow_api_key.get_secret_value() == "private-fixture"
    monkeypatch.setenv("CODEX_WORKER_8789_CHAT_LANGFLOW_API_KEY", "development-fixture")
    assert load_settings(config, creds).chat_langflow_api_key.get_secret_value() == "development-fixture"


def test_update_waits_for_queued_or_running_chat(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import settings8789
    for name in ("jobs", "tasks"):
        with sqlite3.connect(tmp_path / (name + ".sqlite3")) as db:
            db.execute("CREATE TABLE " + name + "(status TEXT)")
    with settings8789.idle_window(tmp_path):
        pass
    chat = tmp_path / "chat.sqlite3"
    with sqlite3.connect(chat) as db:
        db.execute("CREATE TABLE runs(status TEXT)")
    for status in ("queued", "running", "completed", "failed"):
        with sqlite3.connect(chat) as db:
            db.execute("DELETE FROM runs")
            db.execute("INSERT INTO runs VALUES (?)", (status,))
        if status in ("queued", "running"):
            with pytest.raises(ValueError, match="Chat"):
                settings8789.assert_idle(tmp_path)
        else:
            with settings8789.idle_window(tmp_path), sqlite3.connect(chat, timeout=0) as writer:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    writer.execute("BEGIN IMMEDIATE")
