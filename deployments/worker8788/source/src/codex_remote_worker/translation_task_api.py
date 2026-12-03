"""Two-line integration into an existing Worker app; runner and sandbox stay owned by that app."""
from contextlib import asynccontextmanager
import asyncio
import re
import shutil
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse
from typing import Literal
from pydantic import Field, ValidationError
from starlette.datastructures import UploadFile

from .common import JobError, MAX_TASK_FILES, ROLES
from .config import Options
from .contextual_tm import CONTEXTUAL_TM
from .review_issues import FILENAME as REVIEW_ISSUES_FILENAME
from .segment_languages import PER_SEGMENT
from .files import ensure_space, receive_files
from .translation_tasks import BatchPolicy, TaskManager, TASK_CONTRACT, public_task


class TranslationTaskOptions(Options):
    project_id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]*$')
    tm_policy: Literal['contextual-v2'] | None = None
    language_mode: Literal['per-segment'] | None = None
    replaces_task_id: str | None = Field(default=None, pattern=r'^task_[a-f0-9]{32}$')


def install_translation_tasks(app, settings, authorized, *, policy=None):
    policy = policy or BatchPolicy()
    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with original_lifespan(application):
            manager = TaskManager(settings, application.state.store, application.state.worker, policy)
            application.state.translation_tasks = manager
            await manager.start()
            try:
                yield
            finally:
                await manager.stop()

    app.router.lifespan_context = lifespan
    router = APIRouter(prefix='/v1/tasks', dependencies=[Depends(authorized)])

    @router.get('/capabilities')
    async def capabilities():
        return {**({'task_stop': True, 'same_name_parallel': settings.port != 8788} if settings.independent_whole_orders else {}),
                **({'project_thread_continuity': 'source_file.project_name', 'explicit_project_id_supported': True,
                    'strict_project_order': True, 'task_resume': True, 'replace_in_place': True,
                    'auto_resume_interrupted_predecessor': True}
                   if settings.port == 8788 and settings.continuous_project_session else {}),
                **({'optional_reference_files': True} if settings.port == 8788 else {}),
                'contract': TASK_CONTRACT, 'whole_request_submission': True, 'tm100_routing': True,
                'tm_policies': [CONTEXTUAL_TM] if settings.continuous_project_session else [],
                'language_modes': [PER_SEGMENT],
                'automatic_batching': True, 'status_query': True, 'result_download': True,
                'semantic_review': False, 'max_segments': 10000, 'task_recent_actions': settings.continuous_project_session,
                'codex_self_review': settings.continuous_project_session,
                'review_issues_download': settings.continuous_project_session,
                'conversation_mode': 'one_project_one_thread' if settings.continuous_project_session else 'independent_batch_threads',
                'result_publication': 'after_project_self_review' if settings.continuous_project_session else 'per_batch',
                'execution_slot_unit': 'whole_project' if settings.continuous_project_session else 'batch',
                'timeout_scope': 'whole_project' if settings.continuous_project_session else 'each_batch',
                'batch_results': True, 'batch_result_contract': 'translation-task-batches/1',
                'batch_policy': {'max_rows': policy.max_rows, 'max_chars': policy.max_chars},
                'scheduler_version': 'project-session/1' if settings.continuous_project_session else 'bounded-concurrency/1', 'bounded_parallel_execution': True,
                'concurrency': {'max_concurrent_jobs': settings.max_concurrent_jobs,
                                'task_batch_concurrency': settings.task_batch_concurrency}}

    @router.post('')
    async def submit(request: Request):
        try:
            key = str(uuid.UUID(request.headers.get('idempotency-key', '')))
        except ValueError:
            raise JobError('INVALID_IDEMPOTENCY_KEY', 'Idempotency-Key 必须为 UUID。') from None
        manager = app.state.translation_tasks
        task_id, stage = manager.new_stage()
        try:
            async with request.form(max_files=MAX_TASK_FILES if settings.port == 8788 else 4, max_fields=1, max_part_size=64*1024) as form:
                items = list(form.multi_items())
                names = set(form)
                required = {'source_file', 'prompt_file', 'options'} if settings.port == 8788 else {*ROLES, 'options'}
                refs = form.getlist('reference_files') if settings.port == 8788 else []
                allowed = {*ROLES, 'options'} | ({'reference_files'} if settings.port == 8788 else set())
                if required - names:
                    raise JobError('INVALID_INPUT', '缺少必填字段：' + ', '.join(sorted(required - names)))
                if names - allowed or any(len(form.getlist(k)) != 1 for k in names - {'reference_files'}):
                    raise JobError('INVALID_INPUT', '未知或重复的字段；只有 reference_files 可以重复上传。')
                if any(not isinstance(value, UploadFile) for k, value in items if k != 'options') or not isinstance(form['options'], str):
                    raise JobError('INVALID_INPUT', '上传字段类型不正确。')
                try:
                    task_options = TranslationTaskOptions.model_validate_json(form['options'])
                    options = Options(timeout_seconds=task_options.timeout_seconds)
                except ValidationError:
                    raise JobError('INVALID_OPTIONS', '请检查 timeout_seconds、tm_policy、language_mode 和 project_id。') from None
                ensure_space(settings)
                uploads = {role: form[role] for role in ROLES if role in form}
                uploads.update((f'reference_{i:04d}', file) for i, file in enumerate(refs, 1))
                manifest = await receive_files(settings, uploads, stage)
                if manager.store.by_key(key) is None:
                    ready = await app.state.worker.ready()
                    if not ready.get('ready'):
                        raise JobError('NOT_READY', ready.get('message', 'Worker 尚未就绪。'), 503)
                submit_call = asyncio.to_thread(manager.accept, task_id, stage, manifest, options, key,
                                               tm_policy=task_options.tm_policy, language_mode=task_options.language_mode,
                                               project_id=task_options.project_id, replaces_task_id=task_options.replaces_task_id)
                if task_options.replaces_task_id:
                    async with manager.transition_lock:
                        task, reused = await submit_call
                else:
                    task, reused = await submit_call
                manager.wakeup.set()
                return JSONResponse({**public_task(task), 'reused_submission': reused}, status_code=200 if reused else 202)
        finally:
            if stage.exists():
                shutil.rmtree(stage)

    def identifier(task_id):
        if not re.fullmatch(r'task_[a-f0-9]{32}', task_id):
            raise JobError('INVALID_TASK_ID', '任务编号格式无效。')
        return task_id

    @router.get('/{task_id}')
    async def status(task_id: str, include_actions: bool = False):
        return public_task(app.state.translation_tasks.store.get(identifier(task_id)), include_actions=include_actions)

    if settings.independent_whole_orders:
        @router.post('/{task_id}/stop')
        async def stop_task(task_id: str):
            task = await app.state.translation_tasks.request_stop(identifier(task_id))
            return JSONResponse(public_task(task), status_code=202 if task['status'] == 'stopping' else 200)

    if settings.port == 8788 and settings.continuous_project_session:
        @router.post('/{task_id}/resume')
        async def resume_task(task_id: str, request: Request):
            try:
                key = str(uuid.UUID(request.headers.get('idempotency-key', '')))
            except ValueError:
                raise JobError('INVALID_IDEMPOTENCY_KEY', '恢复请求的 Idempotency-Key 必须为 UUID。') from None
            return JSONResponse(public_task(await app.state.translation_tasks.request_resume(identifier(task_id), key)))

    @router.get('/{task_id}/result')
    async def result(task_id: str):
        path = await asyncio.to_thread(app.state.translation_tasks.result_path, identifier(task_id))
        return FileResponse(path, filename=task_id+'.json', media_type='application/json', headers={'Cache-Control': 'no-store'})

    @router.get('/{task_id}/review-issues')
    async def review_issues(task_id: str):
        path = await asyncio.to_thread(app.state.translation_tasks.review_issues_path, identifier(task_id))
        return FileResponse(path, filename=REVIEW_ISSUES_FILENAME, media_type='application/json',
                            headers={'Cache-Control': 'no-store'})

    @router.get('/{task_id}/batches')
    async def batch_manifest(task_id: str):
        value = await asyncio.to_thread(app.state.translation_tasks.batch_manifest, identifier(task_id))
        return JSONResponse(value, headers={'Cache-Control': 'no-store'})

    @router.get('/{task_id}/batches/{batch_index}')
    async def batch_result(task_id: str, batch_index: int):
        path = await asyncio.to_thread(app.state.translation_tasks.batch_result_path, identifier(task_id), batch_index)
        return FileResponse(path, media_type='application/json', headers={'Cache-Control': 'no-store'})

    app.include_router(router)
