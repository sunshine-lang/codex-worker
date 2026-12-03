"""Asynchronous Transflow Chat intake and polling for Worker 8788."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from functools import partial
import re
import sqlite3
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid4, uuid5
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from .chat_contract import ChatDraft, ChatRequest, RowPatch, read_answer, read_request
from .chat_files import FileSession, MIME, ProjectFiles, install_file_routes
from .chat_langflow import Langflow
from .chat_runner import ChatContext
from .common import JobError, REFERENCE_TEXT_TYPES, canonical, contained_file, digest, file_digest, now, reference_roles
from .json_delivery import load_json


class ChatStore:
    def __init__(self, path):
        self.data_root = path.parent
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
                fingerprint TEXT NOT NULL, status TEXT NOT NULL, input BLOB NOT NULL, record BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workspaces (
                project_id TEXT NOT NULL, workspace_id TEXT NOT NULL, project_name TEXT UNIQUE NOT NULL,
                worker_project_id TEXT UNIQUE, anchor_task_id TEXT, PRIMARY KEY(project_id, workspace_id)
            );
        ''')

    def close(self):
        self.db.close()

    def get(self, run_id):
        with self.lock:
            row = self.db.execute('SELECT record FROM runs WHERE run_id=?', (run_id,)).fetchone()
            if row is None:
                raise JobError('CHAT_NOT_FOUND', 'Chat 任务不存在。', 404)
            return load_json(row[0])

    def pending(self, status):
        with self.lock:
            return self.db.execute('SELECT run_id,input FROM runs WHERE status=? ORDER BY rowid', (status,)).fetchall()

    def save(self, value):
        with self.lock:
            self.db.execute('UPDATE runs SET status=?,record=? WHERE run_id=?',
                            (value['status'], canonical(value), value['chat_run_id']))

    def note_activity(self, run_id, text):
        with self.lock:
            self.db.execute(
                """UPDATE runs SET record=CAST(json_set(CAST(record AS TEXT),'$.latest_activity',?) AS BLOB)
                   WHERE run_id=? AND status='running'
                   AND json_extract(CAST(record AS TEXT),'$.latest_activity') IS NOT ?""",
                (text, run_id, text))

    def bound_task(self, request):
        with self.lock:
            row = self.db.execute('SELECT anchor_task_id FROM workspaces WHERE project_id=? AND workspace_id=?',
                                  (request.project_id, request.workspace_id)).fetchone()
        return row[0] if row else None

    def _bind(self, request, worker_project_id, anchor_task_id):
        key = (request.project_id, request.workspace_id)
        name = request.document.project_name.strip()
        current = self.db.execute('SELECT project_name,worker_project_id FROM workspaces '
                                  'WHERE project_id=? AND workspace_id=?', key).fetchone()
        if current and (current[0] != name or (current[1] and worker_project_id and current[1] != worker_project_id)):
            raise JobError('PROJECT_BINDING_INVALID', '工作区与已有翻译项目的关联不一致。', 409)
        try:
            if current is None:
                self.db.execute('INSERT INTO workspaces VALUES (?,?,?,?,?)', (*key, name, worker_project_id, anchor_task_id))
            elif worker_project_id:
                self.db.execute('UPDATE workspaces SET worker_project_id=?,anchor_task_id=? '
                                'WHERE project_id=? AND workspace_id=?', (worker_project_id, anchor_task_id, *key))
        except sqlite3.IntegrityError:
            raise JobError('PROJECT_BINDING_INVALID', '翻译项目已绑定其他工作区。', 409) from None

    def bind(self, request, task):
        with self.lock:
            self._bind(request, task['project_id'], task['task_id'])

    def accept(self, request, task, capacity):
        encoded = canonical(request.model_dump(mode='json'))
        fingerprint = digest(encoded)
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                prior = self.db.execute('SELECT fingerprint,record FROM runs WHERE request_id=?',
                                        (str(request.request_id),)).fetchone()
                if prior:
                    if prior[0] != fingerprint:
                        raise JobError('IDEMPOTENCY_CONFLICT', '同一 request_id 对应了不同的聊天请求。', 409)
                    self.db.execute('COMMIT')
                    return load_json(prior[1]), False
                if any((self.data_root / marker).exists() for marker in ('.maintenance.json', '.desktop-stopped')):
                    raise JobError('MAINTENANCE', '8788 正在维护或停止，请使用原 request_id 稍后重试。', 503)
                count = self.db.execute("SELECT count(*) FROM runs WHERE status IN ('queued','running')").fetchone()[0]
                if count >= capacity:
                    raise JobError('QUEUE_FULL', 'Chat 队列已满，请用原 request_id 稍后重试。', 429)
                self._bind(request, task['project_id'] if task else None, task['task_id'] if task else None)
                value = {'chat_run_id': 'chat_' + uuid4().hex, 'status': 'queued', 'created_at': now(),
                         'latest_activity': f'已接收文档，共 {len(request.document.segments):,} 段。'}
                self.db.execute('INSERT INTO runs VALUES (?,?,?,?,?,?)', (value['chat_run_id'], str(request.request_id),
                                fingerprint, 'queued', encoded, canonical(value)))
                self.db.execute('COMMIT')
                return value, True
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute('ROLLBACK')
                raise


def project_skills(settings, project_id):
    base = settings.data_root / 'project-skills'
    root = base / digest(project_id.encode('utf-8'))
    if not root.exists():
        return {}
    if root.resolve() != root:
        raise JobError('CHAT_SKILL_INVALID', '项目 Skill 目录不符合隔离要求。')
    skills, used = {}, 0
    try:
        for skill in sorted(root.iterdir()):
            if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', skill.name):
                continue
            pointer = skill / 'active.json'
            if not pointer.is_file():
                continue
            pointer = contained_file(root, pointer)
            if pointer.stat().st_size > 1024:
                raise ValueError('Invalid version pointer')
            version = load_json(pointer.read_bytes())['version']
            if type(version) is not int or version <= 0:
                raise ValueError('Invalid version')
            folder = skill / str(version)
            paths = [folder / 'SKILL.md']
            references = folder / 'references'
            if references.is_dir():
                paths.extend(path for path in sorted(references.rglob('*'))
                             if path.is_file() and path.suffix.lower() in ('.md', '.txt', '.json'))
            content = {}
            for path in paths:
                path = contained_file(root, path)
                used += path.stat().st_size
                if used > settings.max_prompt_bytes:
                    raise ValueError('Skills exceed prompt budget')
                content[path.relative_to(folder).as_posix()] = path.read_text(encoding='utf-8-sig')
            skills[skill.name] = {'version': version, 'files': content}
    except (KeyError, OSError, ValueError, JobError):
        raise JobError('CHAT_SKILL_INVALID', '当前项目的 Skill 资料不完整或超出限制。') from None
    return skills


class ChatManager:
    def __init__(self, settings, worker, tasks):
        self.settings = settings
        self.worker = worker
        self.tasks = tasks
        self.langflow = Langflow(settings)
        self.store = ChatStore(settings.data_root / 'chat.sqlite3')
        self.files = ProjectFiles(self.store)
        self.executions = {}
        self.workspaces = WeakValueDictionary()
        self.capacity = asyncio.Semaphore(settings.max_concurrent_jobs)

    def start(self):
        for run_id, _ in self.store.pending('running'):
            value = self.store.get(run_id)
            self.store.save({**value, 'status': 'failed', 'error': {
                'code': 'WORKER_RESTARTED', 'message': '服务重启中断了本次聊天，请按记录的任务编号核对状态。'}})
        for run_id, raw in self.store.pending('queued'):
            self._schedule(run_id, read_request(raw))

    async def stop(self):
        pending = list(self.executions.values())
        for execution in pending:
            execution.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self.store.close()

    def anchor(self, request, task_id):
        task = self.tasks.store.get(task_id)
        if task.get('project_name', '').strip() != request.document.project_name.strip() or not task.get('project_id'):
            raise JobError('PROJECT_BINDING_INVALID', '翻译任务与当前文档的项目关联不一致。', 409)
        return task

    async def submit(self, request):
        if not callable(getattr(self.worker.runner, 'run_chat', None)):
            raise JobError('CHAT_NOT_READY', '需要 8788 的 Codex App Server 运行方式。', 503)
        task = self.anchor(request, request.translation_task_id) if request.translation_task_id else None
        owner=(request.project_id,request.workspace_id)
        for file_id in request.attachments:
            self.files.file(owner,file_id)
        value, created = self.store.accept(request, task, self.settings.queue_capacity)
        if created:
            self._schedule(value['chat_run_id'], request)
        return value, created

    def _schedule(self, run_id, request):
        execution = asyncio.create_task(self._execute(run_id, request))
        self.executions[run_id] = execution
        execution.add_done_callback(lambda _: self.executions.pop(run_id, None))

    async def _context(self, request, run_id, *, file_mode=False):
        key = digest(canonical([request.project_id, request.workspace_id]))
        workspace = self.settings.data_root / 'chat-workspaces' / key
        thread_id = None
        guides = {}
        reference_names = {}
        task = None
        task_id = request.translation_task_id or self.store.bound_task(request)
        if task_id:
            task = self.anchor(request, task_id)
            if task['status'] != 'completed':
                raise JobError('SOURCE_TASK_NOT_READY', '原翻译任务还没有可用的定稿。', 409)
            thread_id = task.get('codex_thread_id') or task.get('project_parent_thread')
            if not thread_id and not file_mode:
                raise JobError('CHAT_SESSION_UNAVAILABLE', '这笔订单没有可续接的 Codex 翻译会话。', 409)
            workspace = self.settings.data_root / 'project-workspaces' / digest(task['project_id'].encode('utf-8'))
            if not file_mode and not (request.materials and request.materials.prompt_file_path):
                guides = await asyncio.to_thread(self._saved_guides, task)
                reference_names = {k: task['inputs'][k].get('original_filename', task['inputs'][k]['filename'])
                                   for k in reference_roles(task['inputs'])}
        elif self.tasks.store.has_project(request.document.project_name.strip()):
            raise JobError('PROJECT_BINDING_REQUIRED', '此项目已有翻译订单，请提供工作区原翻译 task_id。', 409)
        if request.materials:
            guides.update(await self.langflow.guides(request.materials))
            reference_names.update({k: Path(path).name for k, path in request.materials.references().items()})
        if file_mode:
            workspace=self.settings.data_root/'chat-file-runs'/run_id
            thread_id=None
        if workspace.resolve() != workspace:
            raise JobError('PROJECT_BINDING_INVALID', '项目工作目录不符合隔离要求。', 409)
        (workspace / 'work').mkdir(parents=True, exist_ok=True)
        context = ChatContext(request, guides, project_skills(self.settings, request.project_id),
                              partial(self.store.note_activity, run_id), reference_names=reference_names)
        if file_mode:
            context.files=await asyncio.to_thread(self._file_session,request,task,run_id)
        context.note_scope()
        return workspace, thread_id, context

    def _file_session(self, request, task, run_id):
        owner=(request.project_id,request.workspace_id)
        if task:
            root=self.tasks.root/task['task_id']
            for role,entry in task['inputs'].items():
                filename=entry['filename']
                if Path(filename).suffix.lower() not in MIME:
                    continue
                path=contained_file(root.resolve(),root/'input'/filename)
                data=path.read_bytes()
                if digest(data)!=entry['sha256']:
                    raise JobError('INPUT_CHANGED','原订单的文件指纹不一致。',409)
                self.files.intake(owner,entry.get('original_filename', filename),data,f"anchor:{task['task_id']}:{role}",task=task['task_id'],role=role)
        heads=self.files.heads(owner)
        references=[self.files.file(owner,f) for f in request.attachments]
        return FileSession(self.settings,self.files,owner,[*heads,*references],request.attachments,run_id)

    def _saved_guides(self, task):
        from .task_tools import TaskTools, read_reference_text

        root = self.tasks.root / task['task_id']
        guides = {}
        prepared = None
        for role in ['prompt_file', *reference_roles(task['inputs'])]:
            try:
                entry = task['inputs'][role]
                path = contained_file(root.resolve(), root / 'input' / entry['filename'])
                if file_digest(path) != entry['sha256']:
                    raise JobError('INPUT_CHANGED', '原订单的资料指纹不一致。', 409)
                if path.suffix.lower() not in REFERENCE_TEXT_TYPES:
                    if prepared is None:
                        child = self.tasks._ended_child(task)
                        if child is None:
                            # A rule-only TM order has no child with preprocessed references.
                            with TemporaryDirectory(dir=self.settings.data_root) as directory:
                                guides[role] = read_reference_text(path, self.settings.doc_converter, Path(directory)/'convert')
                            continue
                        prepared = TaskTools(self.settings.data_root / 'jobs' / child['job_id'] / 'work/.worker/manifest.json')
                    path = prepared.path(prepared.meta['styles'][role]['text_path'])
                guides['prompt' if role == 'prompt_file' else role] = path.read_text(encoding='utf-8-sig')
            except (OSError, ValueError, TypeError, KeyError):
                raise JobError('CHAT_MATERIALS_INVALID', '原翻译任务的项目资料无法读取。', 409) from None
        return guides

    async def _translate(self, request, value, step_index):
        key = str(uuid5(NAMESPACE_URL, f"{value['chat_run_id']}:translation:{step_index}"))
        value = {**value, 'submission_key': key}
        self.store.save(value)
        # Record a received task ID even when shutdown interrupts the request.
        submission = asyncio.create_task(self.langflow.submit_translation(request, key))
        def record(task_id):
            task = self.anchor(request, task_id)
            self.store.bind(request, task)
            self.store.save({**value, 'translation_task_id': task_id, 'latest_activity': '已取得翻译任务号。'})

        try:
            task_id = await asyncio.shield(submission)
        except asyncio.CancelledError:
            record(await submission)
            raise
        record(task_id)
        return await self.langflow.translation(task_id, request)

    async def _apply_answer(self, request, run_id, answer):
        if not answer.steps:
            return answer.reply, None
        draft = ChatDraft(request, self.settings.max_output_bytes)
        messages = [answer.reply]
        term_results = []
        for index, step in enumerate(answer.steps):
            if isinstance(step, RowPatch):
                draft.apply(step)
            elif step.tool == 'checked_exact_tm':
                messages.append(draft.apply_checked_tm())
                self.store.note_activity(run_id, '已核对选区内的 100% 翻译记忆。')
            elif step.tool == 'translate':
                translations = await self._translate(draft.request_for_tool(), self.store.get(run_id), index)
                for key, target in translations:
                    draft.set_fields(draft.selected[key], {'target_text': target})
                messages.append('翻译已完成。')
                self.store.note_activity(run_id, '已取回翻译结果。')
            else:
                terms = await self.langflow.terms(step.tool, draft.request_for_tool())
                term_results.append(terms)
                messages.append(f"术语流程已处理 {len(terms['data']['segments'])} 个句段。")
                self.store.note_activity(run_id, messages[-1])
        result = draft.result()
        # The public API has one result slot. Keep the established single-tool response;
        # for a compound request preserve other tool outputs in the textual answer.
        if term_results and result is None:
            result = term_results.pop()
        messages.extend(canonical(terms).decode('utf-8') for terms in term_results)
        return '\n'.join(messages), result

    async def _execute(self, run_id, request):
        lock = self.workspaces.setdefault((request.project_id, request.workspace_id), asyncio.Lock())
        async with lock, self.capacity:
            # Subscription-backed runners can still be starting after the HTTP app becomes available.
            while not (await self.worker.ready())['ready']:
                await asyncio.sleep(.5)
            value = self.store.get(run_id)
            self.store.save({**value, 'status': 'running'})
            try:
                async with asyncio.timeout(1800):
                    file_mode=bool(request.attachments or not request.document.segments)
                    workspace, thread_id, context = await self._context(request, run_id, file_mode=file_mode)
                    answer = read_answer(await self.worker.runner.run_chat(run_id, workspace, thread_id, context))
                    if not file_mode and (answer.files or any(getattr(s,'tool',None)=='project_files' for s in answer.steps)):
                        workspace,thread_id,context=await self._context(request,run_id,file_mode=True)
                        answer=read_answer(await self.worker.runner.run_chat(run_id,workspace,thread_id,context))
                    if any(getattr(step,'tool',None)=='project_files' for step in answer.steps):
                        raise JobError('INVALID_CHAT_RESULT','文件会话需要直接返回交付内容。')
                    if not request.document.segments and answer.steps:
                        raise JobError('INVALID_CHAT_RESULT','文件任务没有可编辑的译文句段。')
                    self.store.note_activity(run_id, '已收到并解析本轮回复。')
                # The App Server lane is free before calling a Flow that may create a Worker order.
                async with asyncio.timeout(7500):
                    reply, result = await self._apply_answer(request, run_id, answer)
                completed = {**self.store.get(run_id), 'status': 'completed',
                             'reply': self.worker.redactor.text(reply), 'result': result,
                             'latest_activity': completed_activity(request, result)}
                if len(canonical(completed)) > self.settings.max_output_bytes:
                    raise JobError('LIMIT_EXCEEDED', 'Chat 结果超过 Worker 的输出大小限制。')
                prepared=await asyncio.to_thread(context.files.render,answer.files) if answer.files else []
                if prepared:
                    completed['file_sources']={'attachments':request.attachments,'parsed_by_8787':context.files.parse_tasks,
                                               'read_file_ids':list(context.files.readings)}
                    self.files.complete((request.project_id,request.workspace_id),completed,prepared,self.settings.max_output_bytes)
                else:
                    self.store.save(completed)
            except asyncio.CancelledError:
                self._fail(run_id, 'WORKER_STOPPED', '服务停止中断了本次聊天。')
                raise
            except TimeoutError:
                self._fail(run_id, 'CHAT_TIMEOUT', '聊天任务超过执行时限，请按原任务编号查看。')
            except JobError as exc:
                self._fail(run_id, exc.code, self.worker.redactor.text(exc.public()['message']))
            except Exception:
                self._fail(run_id, 'CHAT_EXECUTION_FAILED', 'Chat 执行失败，请按聊天任务号核对。')

    def _fail(self, run_id, code, message):
        self.store.save({**self.store.get(run_id), 'status': 'failed', 'error': {'code': code, 'message': message}})


def completed_activity(request, result):
    if result is None:
        return '已生成回复。'
    if result['type'] != 'translation':
        return f"已生成术语结果，共 {len(result['data']['segments']):,} 段。"
    locked = unlocked = 0
    for old, new in zip(request.document.segments, result['data']['segments'], strict=True):
        was_locked, is_locked = old.locked is True, new.get('locked') is True
        locked += int(is_locked and not was_locked)
        unlocked += int(was_locked and not is_locked)
    details = []
    if unlocked:
        details.append(f'解锁 {unlocked:,} 段')
    if locked:
        details.append(f'新增锁定 {locked:,} 段')
    details.append(f"译文变化 {len(result['changed_segment_ids']):,} 段")
    return '已生成完整文档，' + '，'.join(details) + '。'


def public_chat(value):
    return {'latest_activity': None, **{key: item for key, item in value.items() if key != 'submission_key'}}


def install_chat(app, settings, authorized):
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def with_chat(application):
        async with lifespan(application):
            manager = ChatManager(settings, application.state.worker, application.state.translation_tasks)
            application.state.chat = manager
            try:
                manager.start()
                yield
            finally:
                await manager.stop()

    app.router.lifespan_context = with_chat
    router = APIRouter(prefix='/v1/chat', dependencies=[Depends(authorized)])
    install_file_routes(router, settings)

    @router.post('')
    async def post_chat(request: Request):
        chat = await asyncio.to_thread(read_request, await request.body())
        value, _ = await app.state.chat.submit(chat)
        return JSONResponse(public_chat(value), status_code=202 if value['status'] in ('queued', 'running') else 200)

    @router.get('/{chat_run_id}')
    async def get_chat(chat_run_id: str):
        if not re.fullmatch(r'chat_[a-f0-9]{32}', chat_run_id):
            raise JobError('CHAT_NOT_FOUND', 'Chat 任务不存在。', 404)
        return public_chat(await asyncio.to_thread(app.state.chat.store.get, chat_run_id))

    app.include_router(router)
