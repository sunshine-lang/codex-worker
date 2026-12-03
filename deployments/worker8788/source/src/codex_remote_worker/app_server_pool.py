"""Up to eight independently owned, reusable App Servers with isolated cancellation."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
from weakref import WeakValueDictionary

from .app_server_text import TextAppServerRunner
from .common import JobError


class ParallelTextAppServerRunner:
    def __init__(self, settings, *, lane_factory=TextAppServerRunner):
        count = settings.max_concurrent_jobs
        if type(count) is not int or not 1 <= count <= 8:
            raise ValueError('The worker instance supports one to eight execution slots')
        if not 1 <= settings.task_batch_concurrency <= count:
            raise ValueError('Invalid batch concurrency')
        self.settings = settings
        self.lanes = [lane_factory(settings, slot_id=f'slot-{i+1}') for i in range(count)]
        self.available = asyncio.Queue(maxsize=count)
        self.active = {}
        self.project_locks = WeakValueDictionary()
        self.verified_lanes = set()
        self.started = False
        self.blocked = None

    async def start(self, *, resume_verified=False):
        if self.started:
            return
        try:
            for lane in self.lanes:
                if lane in self.verified_lanes:
                    if lane.ready()['ready']:
                        continue
                    self.verified_lanes.remove(lane)
                    await lane.close()
                await lane.start()
                self.verified_lanes.add(lane)
            # A previously verified daemon may have gone away while a later slot retried.
            for lane in self.lanes:
                state = lane.ready()
                if not state['ready']:
                    raise JobError(state['code'], state.get('message', state['code']), 503)
            self.available = asyncio.Queue(maxsize=len(self.lanes))
            for lane in self.lanes:
                self.available.put_nowait(lane)
            self.started = True
        except JobError as exc:
            if resume_verified and exc.code in (
                'APP_SERVER_RPC_TIMEOUT', 'APP_SERVER_REUSE_UNVERIFIED', 'APP_SERVER_UNAVAILABLE',
            ):
                self.verified_lanes.discard(lane)
                await lane.close()
            else:
                await self.close()
            raise
        except BaseException:
            await self.close()
            raise

    def ready(self):
        states = [lane.ready() for lane in self.lanes]
        value = dict(next((s for s in states if not s['ready']), states[0]))
        value.update(execution_backend='codex-app-server', scheduler_version='app-server-pool/1',
            startup_verified_slots=len(self.verified_lanes),
            max_concurrent_jobs=len(self.lanes), task_batch_concurrency=self.settings.task_batch_concurrency,
            supported_max_concurrent_jobs=8, app_server_reuse=True,
            independent_app_server_processes=len(self.lanes), active_execution_slots=len(self.active),
            app_server_generations={lane.slot_id: lane.generation for lane in self.lanes})
        if not self.started:
            value.update(ready=False, code='APP_SERVER_UNAVAILABLE', message='App Server 执行池尚未启动。')
        if self.blocked:
            value.update(ready=False, **self.blocked)
        return value

    def recover(self, job):
        return self.lanes[0].recover(job)

    @asynccontextmanager
    async def _reserve(self, execution_id, project_name):
        # Use the existing 8788 project-name binding, including queued jobs from older releases.
        name = project_name.strip() if self.settings.port == 8788 and project_name else ''
        lock = self.project_locks.setdefault(name, asyncio.Lock()) if name else nullcontext()
        async with lock:
            state = self.ready()
            if not state['ready']:
                raise JobError('NOT_READY', state.get('message', state['code']), 503)
            lane = await self.available.get()
            self.active[execution_id] = lane.slot_id
            reusable = True
            try:
                yield lane
            except JobError as exc:
                if exc.code == 'PROCESS_CLEANUP_FAILED':
                    self.blocked = exc.public()
                    reusable = False
                raise
            finally:
                if reusable:
                    self.active.pop(execution_id, None)
                    self.available.put_nowait(lane)

    async def run(self, job, root, touch, stopped, redactor):
        async with self._reserve(job['job_id'], job.get('project_name')) as lane:
            def tagged_touch(**fields):
                if 'execution' in fields:
                    fields['execution'] = {**fields['execution'], 'execution_slot': lane.slot_id}
                touch(**fields)

            if stopped():
                raise JobError('CANCEL_REQUESTED', '任务在取得执行通道前已请求停止。')
            result = await lane.run(job, root, tagged_touch, stopped, redactor)
            return {**result, 'execution_slot': lane.slot_id}

    async def run_chat(self, run_id, workspace, thread_id, context):
        from .chat_runner import run_chat_turn

        name = context.request.document.project_name
        async with self._reserve(run_id, name) as lane:
            return await run_chat_turn(lane, workspace, thread_id, context)

    async def close(self):
        self.verified_lanes.clear()
        self.started = False
        results = await asyncio.gather(*(lane.close() for lane in self.lanes), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
