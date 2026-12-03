"""Independent material task API. Uses the dev Worker's durable FIFO and Codex transport."""
import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
import hmac
import json
import logging
from pathlib import Path
import re
import tempfile
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse

from .common import JobError, canonical, digest, now, safe_name, write_json
from .material_agent import MaterialSession, finalize_translation_prompt, run_agent, run_material_io
from .finance_source import FINANCE_TAGS, PIPELINE as FINANCE_PIPELINE
from .material_prompt_only import run_finance_task
from .material_image_source import image_key
from .material_markdown_session import prepare_markdown_readings
from .material_patent_session import run_patent_task
from .material_documents import DOCUMENT_TYPES, MAX_DELIVERY
from . import material_parse
from .material_organize import organize_documents
from .material_patent import PIPELINE as PATENT_PIPELINE
from .material_reading_copy import ReadingCopyPromptSession, freeze_reading_copies
from .store import InstanceLock, Store

LOG = logging.getLogger(__name__)
MAX_INPUT = 256 * 1024 * 1024  # Combined original attachment sizes per submission, before Base64.
MAX_BODY = (MAX_INPUT * 4 // 3) + 1024 * 1024  # Allow for Base64 expansion and JSON metadata.
TASK_ID = re.compile(r"mat_[0-9a-f]{32}\Z")
FIELDS = ("project_name", "business_tag", "source_language", "target_language")
IM_PIPELINE = "im-reading-prompt/1"


def public(job):
    fields = ("project_name", "status", "stage", "documents_completed", "documents_total",
              "current_file", "recent_action", "execution_slot", "created_at", "updated_at", "error",
              "material_pipeline", "reading_copy_sha256", "markdown_image_assets_received")
    return {"task_id": job["job_id"], "submission_key": job["request_key"],
            **{field: job[field] for field in fields if field in job}}


def accept(store, root, obj, capacity, organize=False):
    if not isinstance(obj, dict):
        raise JobError("INVALID_INPUT", "请求需要是 JSON 对象。")
    request = {}
    for field in FIELDS:
        value = obj.get(field)
        if not isinstance(value, str) or not value.strip():
            raise JobError("INVALID_INPUT", f"{field} 需要非空文本。")
        request[field] = value.strip()
    request["translation_requirements"] = obj.get("translation_requirements", "")
    if "output_mode" in obj:
        mode = obj["output_mode"]
        if organize or request["business_tag"].casefold() not in FINANCE_TAGS or mode not in ("prompt_only", "documents"):
            raise JobError("INVALID_INPUT", "请用业务标签提交金融单。")
        request["output_mode"] = mode
    if organize:
        if request["business_tag"].casefold() != "im":
            raise JobError("INVALID_INPUT", "独立资料整理当前支持 IM。")
        request["processing_mode"] = "organize"
    if not isinstance(request["translation_requirements"], str):
        raise JobError("INVALID_INPUT", "translation_requirements 需要文本。")
    try:
        key = str(uuid.UUID(str(obj["submission_key"]))) if "submission_key" in obj else str(uuid.uuid4())
    except ValueError as exc:
        raise JobError("INVALID_INPUT", "submission_key 需要是 UUID。") from exc
    # Allow a byte-identical replay of an already accepted legacy documents request.
    if request.get("output_mode") == "documents" and store.by_key(key) is None:
        raise JobError("INVALID_INPUT", "金融新单只交付 Prompt，请省略 output_mode。")
    docs = obj.get("documents", [])
    if not isinstance(docs, list):
        raise JobError("INVALID_INPUT", "documents 需要是附件数组。")
    task = "mat_" + uuid.uuid4().hex
    manifest = []
    total = 0
    with tempfile.TemporaryDirectory(dir=root / "staging") as temp:
        stage = Path(temp) / task
        (stage / "input").mkdir(parents=True)
        for index, obj_doc in enumerate(docs):
            if not isinstance(obj_doc, dict) or not isinstance(obj_doc.get("source_filename"), str):
                raise JobError("INVALID_DOCUMENT", "每份附件需要 source_filename。")
            name = safe_name(obj_doc["source_filename"])
            suffix = Path(name).suffix.lower()
            encoded = obj_doc.get("content_base64")
            if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_INPUT - total + 2) // 3):
                raise JobError("INVALID_DOCUMENT", f"附件编码无效或过大：{name}")
            try:
                raw = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise JobError("INVALID_DOCUMENT", f"附件不是有效的 Base64：{name}") from exc
            total += len(raw)
            if not raw or total > MAX_INPUT:
                raise JobError("INVALID_DOCUMENT", f"附件为空或总量超过 256 MiB：{name}")
            # Keep legacy storage names (and idempotency fingerprints); unfamiliar suffixes stay inert.
            stored = f"{index:04d}" + (suffix if suffix[1:] in DOCUMENT_TYPES else ".input")
            (stage / "input" / stored).write_bytes(raw)
            entry = {"source_filename": name, "stored_name": stored, "sha256": digest(raw)}
            assets = obj_doc.get("image_assets", [])
            if not isinstance(assets, list) or len(assets) > 256 or (assets and suffix not in (".md", ".markdown")):
                raise JobError("INVALID_DOCUMENT", "image_assets 需要是 Markdown 的图片清单。")
            refs = set()
            for number, asset in enumerate(assets):
                ref = asset.get("ref") if isinstance(asset, dict) else None
                if not isinstance(ref, str) or not ref or len(ref) > 4096 or image_key(ref) in refs:
                    raise JobError("INVALID_DOCUMENT", "Markdown 配图引用为空、重复或过长。")
                refs.add(image_key(ref))
                encoded_image = asset.get("content_base64")
                limit = min(MAX_INPUT-total, 16*1024*1024)
                if not isinstance(encoded_image, str) or len(encoded_image) > 4*((limit+2)//3):
                    raise JobError("LIMIT_EXCEEDED", "Markdown 配图超过附件接收大小。")
                try:
                    image = base64.b64decode(encoded_image, validate=True)
                except ValueError as exc:
                    raise JobError("INVALID_DOCUMENT", "Markdown 配图编码无效。") from exc
                if not image or len(image) > limit:
                    raise JobError("INVALID_DOCUMENT", "Markdown 配图为空或过大。")
                total += len(image)
                blob = f"{index:04d}-image-{number:04d}"
                (stage / "input" / blob).write_bytes(image)
                entry.setdefault("image_assets", []).append({"ref": ref, "stored_name": blob, "sha256": digest(image)})
            manifest.append(entry)
        timestamp = now()
        record = {"job_id": task, "request_key": key, "fingerprint": digest(canonical([request, manifest])),
                  "request": request, "project_name": request["project_name"], "documents": manifest,
                  "status": "queued", "stage": "queued", "documents_completed": 0, "documents_total": len(docs),
                  "created_at": timestamp, "updated_at": timestamp, "recent_action": "已收妥本次项目材料"}
        # Route new submissions outside the fingerprint. Replays retain the original job and pipeline.
        if any(Path(d["source_filename"]).suffix.lower() in (".md", ".markdown") for d in manifest):
            record["markdown_image_assets_received"] = sum(len(d.get("image_assets", [])) for d in manifest)
        if not organize:
            if request["business_tag"].casefold() == "im":
                record["material_pipeline"] = IM_PIPELINE
            elif request["business_tag"].casefold() in ("patent", "专利"):
                record["material_pipeline"] = PATENT_PIPELINE
            elif request["business_tag"].casefold() in FINANCE_TAGS:
                record["material_pipeline"] = FINANCE_PIPELINE
        return store.accept(record, stage, root / "tasks" / task, capacity)


def transcribed_documents(session):
    docs = []
    for doc in session.docs:
        name = doc["markdown_filename"]
        markdown = (session.root / "markdown" / name).read_bytes().decode("utf-8")
        docs.append({"source_filename": doc["source_filename"], "markdown_filename": name, "markdown": markdown})
    return docs


def organize_im_files(session, notes):
    try:
        result = organize_documents(transcribed_documents(session), notes)
    except ValueError as exc:
        raise JobError("INCOMPLETE_DELIVERY", str(exc)) from exc
    if sum(len(doc["markdown"].encode("utf-8")) for doc in result["documents_markdown"]) > MAX_DELIVERY:
        raise JobError("LIMIT_EXCEEDED", "本次资料交付合计超过 96 MiB。")
    return result


async def run_im_task(settings, folder, job, touch, agent):
    with_prompt = job.get("material_pipeline") == IM_PIPELINE
    session = MaterialSession(folder, job, touch, organize=True)
    if with_prompt:
        session.thread_field = "material_organization_thread_id"
    await session.prepare()
    if any(session.figure_counts):
        notes = await agent(settings, folder, session)
        if not session.reading_complete:
            raise JobError("INCOMPLETE_DELIVERY", "本单原文或原图核对尚未完成。")
    else:
        notes = {"im_figures": [[] for _ in session.docs]}
    session.update("organizing_documents", "正在整理 IM 材料")
    result = await run_material_io(organize_im_files, session, notes)
    if not with_prompt:
        session.update("validating_result", "正在发布 IM 整理稿")
        await run_material_io(write_json, folder / "result.json", result)
        return
    snapshot = await run_material_io(freeze_reading_copies, folder, session.docs,
                                     (doc["markdown"] for doc in result["documents_markdown"]))
    del result
    prompt_session = ReadingCopyPromptSession(folder, job, touch, snapshot)
    await prompt_session.generate_and_publish(settings, agent)


def publish_result(folder, session, agent_result):
    try:
        if session.position_queries:
            agent_result = agent_result.rstrip() + "\n\n## 原行待确认\n\n" + "\n".join(session.position_queries)
        prompt = finalize_translation_prompt(agent_result, session.docs)
    except ValueError as exc:
        raise JobError("INCOMPLETE_DELIVERY", str(exc)) from exc
    if session.markdown_bytes + len(prompt.encode("utf-8")) > MAX_DELIVERY:
        raise JobError("LIMIT_EXCEEDED", "本次资料交付合计超过 96 MiB。")
    write_json(folder / "result.json", {"translation_prompt": prompt, "documents_markdown": transcribed_documents(session)})


def create_material_app(settings, agent=run_agent):
    root = Path(settings.data_root)
    slots = settings.max_concurrent_jobs

    async def run_slot(store, slot, wake):
        while True:
            wake.clear()
            job = store.claim(max_active=slots)
            if not job:
                await wake.wait()
                continue
            task = job["job_id"]
            folder = root / "tasks" / task
            def touch(**values):
                store.update(task, expected={"running"}, **values)
            try:
                touch(execution_slot=slot, recent_action="已取得执行通道")
                async with asyncio.timeout(7200):
                    if job.get("material_pipeline") == material_parse.PIPELINE:
                        touch(stage="parsing", recent_action="正在提取附件内容")
                        await run_material_io(material_parse.parse_job, folder, job)
                        touch(status="completed", stage="completed", documents_completed=1, recent_action="解析结果已保存")
                        continue
                    if job.get("material_pipeline") != PATENT_PIPELINE:
                        await prepare_markdown_readings(settings, folder, job, touch, agent)
                    if job.get("material_pipeline") == PATENT_PIPELINE:
                        await run_patent_task(settings, folder, job, touch, agent)
                    elif job.get("material_pipeline") == FINANCE_PIPELINE:
                        await run_finance_task(settings, folder, job, touch, agent)
                    elif job.get("material_pipeline") == IM_PIPELINE or job["request"].get("processing_mode") == "organize":
                        await run_im_task(settings, folder, job, touch, agent)
                    else:
                        session = MaterialSession(folder, job, touch)
                        await session.prepare()
                        result = await agent(settings, folder, session)
                        if not session.reading_complete or not isinstance(result, str) or not result.strip():
                            raise JobError("INCOMPLETE_DELIVERY", "Prompt 或逐份原文核对尚未完成。")
                        session.update("validating_result", "正在核对并发布本次产物")
                        await run_material_io(publish_result, folder, session, result)
                touch(status="completed", stage="completed", recent_action="交付文件已保存", current_file=None)
            except asyncio.CancelledError:
                # Startup reconciles an atomically published result or marks this task interrupted.
                raise
            except Exception as exc:
                if isinstance(exc, JobError):
                    error = exc.public()
                elif isinstance(exc, TimeoutError):
                    # A shielded publisher can finish its atomic replace while the deadline expires.
                    if (folder / "result.json").is_file():
                        touch(status="completed", stage="completed", recent_action="交付文件已保存", current_file=None)
                        continue
                    error = {"code": "TIMEOUT", "message": "材料任务超过执行时限。"}
                else:
                    LOG.exception("Material task %s failed", task)
                    error = {"code": "EXECUTION_FAILED", "message": "材料处理失败，请按任务号查询服务日志。"}
                touch(status="failed", stage="failed", error=error, recent_action="任务失败")
            finally:
                wake.set()

    @asynccontextmanager
    async def lifespan(app):
        root.mkdir(parents=True, exist_ok=True)
        lock = InstanceLock(root / ".materials.lock")
        try:
            for sub in ("tasks", "staging"):
                (root / sub).mkdir(exist_ok=True)
            store = Store(root / "materials.sqlite")
            try:
                for job in store.unfinished():
                    task = job["job_id"]
                    if (root / "tasks" / task / "result.json").is_file():
                        store.update(task, status="completed", stage="completed", current_file=None, recent_action="已恢复交付文件")
                    else:
                        store.update(task, status="interrupted", stage="interrupted", recent_action="Worker 在运行中中断",
                                     error={"code": "INTERRUPTED", "message": "已保留原任务记录；重新处理请使用新提交键。"})
                wake = asyncio.Event()
                app.state.store, app.state.wake = store, wake
                workers = [asyncio.create_task(run_slot(store, i + 1, wake)) for i in range(slots)]
                try:
                    yield
                finally:
                    for worker in workers:
                        worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
            finally:
                store.close()
        finally:
            lock.close()

    app = FastAPI(title="Project materials Worker", lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.exception_handler(JobError)
    async def job_error(_request, exc):
        return JSONResponse({"error": exc.public()}, status_code=exc.http_status)

    @app.middleware("http")
    async def authenticate(request, call_next):
        if request.url.path == material_parse.PREFIX or request.url.path.startswith(material_parse.PREFIX + '/'):
            if not material_parse.internal_authorized(request, root):
                return JSONResponse({'error':{'code':'UNAUTHORIZED','message':'需要本机内部调用凭据。'}},status_code=401)
            return await call_next(request)
        expected = "Bearer " + settings.service_token.get_secret_value()
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), expected.encode()):
            return JSONResponse({"error": {"code": "UNAUTHORIZED", "message": "材料 Worker 令牌无效。"}}, status_code=401)
        return await call_next(request)

    @app.get("/v1/ready")
    async def ready(include_channels: bool = False):
        result = {"ready": True, "service": "materials", "execution_slots": slots,
                  "execution_slot_unit": "whole_submission", "document_types": (*DOCUMENT_TYPES, "md", "markdown"),
                  "format_detection": "content", "markdown_filenames": True, "organize_business_tags": ["im", "IM"],
                  "business_tags": ["patent", "im", "ict", "life_science", "finance", "game"],
                  "markdown_image_text": True,
                  "im_reading_prompt": IM_PIPELINE, "patent_reading_prompt": PATENT_PIPELINE,
                  "xlsx_cell_originals": True,
                  "finance_prompt_only": FINANCE_PIPELINE,
                  "max_attachment_bytes_per_task": MAX_INPUT}
        if include_channels:
            channels = [{"execution_slot": i, "status": "idle"} for i in range(1, slots + 1)]
            for job in app.state.store.unfinished():
                slot = job["execution_slot"]
                channel = channels[slot - 1]
                channel.update(status=job["status"], task_id=job["job_id"])
                for field in ("project_name", "stage", "recent_action", "current_file",
                              "documents_completed", "documents_total"):
                    channel[field] = job.get(field)
            result["channels"] = channels
        return result

    async def receive(request, organize):
        raw = bytearray()
        async for block in request.stream():
            if len(raw) + len(block) > MAX_BODY:
                raise JobError("LIMIT_EXCEEDED", "请求超过接收大小。", 413)
            raw.extend(block)
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise JobError("INVALID_INPUT", "请求需要 UTF-8 JSON。") from exc
        del raw  # Release the encoded request buffer before decoding attachments.
        job, replay = await asyncio.to_thread(accept, app.state.store, root, obj, settings.queue_capacity, organize)
        app.state.wake.set()
        return JSONResponse(public(job), status_code=200 if replay else 202)

    @app.post("/v1/material-tasks")
    async def submit(request: Request):
        return await receive(request, False)

    @app.post("/v1/material-tasks/organize")
    async def organize(request: Request):
        return await receive(request, True)

    def lookup(task_id):
        if not TASK_ID.fullmatch(task_id):
            raise JobError("NOT_FOUND", "任务编号无效。", 404)
        job = app.state.store.get(task_id)
        if job.get('material_pipeline') == material_parse.PIPELINE:
            raise JobError('NOT_FOUND', '任务不存在。', 404)
        return job

    @app.get("/v1/material-tasks/{task_id}")
    async def status(task_id: str):
        return public(lookup(task_id))

    @app.get("/v1/material-tasks/{task_id}/result")
    async def result(task_id: str):
        job = lookup(task_id)
        if job["status"] != "completed":
            value = public(job)
            value.setdefault("error", {"code": "RESULT_NOT_READY", "message": "当前任务尚无可交付结果。"})
            return JSONResponse(value, status_code=409)
        return FileResponse(root / "tasks" / task_id / "result.json", media_type="application/json")
    material_parse.install_parser(app, settings, root, MAX_INPUT)
    return app


async def serve_with_desktop_stop(server, stop_file):
    async def watch_stop():
        while not stop_file.exists():
            await asyncio.sleep(0.4)
        server.should_exit = True

    watcher = asyncio.create_task(watch_stop())
    try:
        await server.serve()
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        stop_file.unlink(missing_ok=True)


def main(stop_file=None):
    import uvicorn
    from .config import load_settings
    from .material_documents import office_executable, pandoc_executable
    parser = argparse.ArgumentParser(description="Start the independent materials Worker")
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    root = Path(config["data_root"])
    settings = load_settings(args.config, root / "private/credentials.local.json")
    source = args.config.parent / "model-instance.path"
    if source.is_file():
        from .app_server_service import trial_settings
        existing = trial_settings(Path(source.read_text(encoding="utf-8-sig").strip()))
        if existing.codex_home != settings.codex_home:
            raise RuntimeError("Configured model instance and materials worker refer to different Codex homes")
        settings = settings.model_copy(update={"provider_env": {**existing.provider_env, **settings.provider_env}})
    if not settings.codex_executable.is_file():
        raise RuntimeError("Codex executable in the Worker configuration does not exist")
    if settings.authentication_mode in ("chatgpt", "codex_auto"):
        from .subscription import require_configured_login
        require_configured_login(settings)
    office_executable()
    pandoc_executable()
    server = uvicorn.Server(uvicorn.Config(create_material_app(settings), host=settings.bind_host,
                                           port=settings.port, access_log=False, workers=1))
    if stop_file is None:
        server.run()
    else:
        asyncio.run(serve_with_desktop_stop(server, stop_file))


if __name__ == "__main__":
    main()
