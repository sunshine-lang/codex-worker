import asyncio
from types import SimpleNamespace

import pytest

from codex_remote_worker.app_server_pool import ParallelTextAppServerRunner
from codex_remote_worker.app_server_runner import AppServerRunner
from codex_remote_worker.common import JobError


class Lane:
    def __init__(self, settings, slot_id):
        self.slot_id = slot_id
        self.generation = 0
        self.online = False
        self.error = None

    async def start(self):
        self.generation += 1
        self.online = True
        if self.error:
            raise JobError(self.error, self.error)

    def ready(self):
        return {'ready': self.online, 'code': 'READY' if self.online else 'APP_SERVER_UNAVAILABLE'}

    async def close(self):
        self.online = False


def pool():
    settings = SimpleNamespace(max_concurrent_jobs=3, task_batch_concurrency=1)
    return ParallelTextAppServerRunner(settings, lane_factory=Lane)


@pytest.mark.parametrize('code', ['APP_SERVER_REUSE_UNVERIFIED', 'APP_SERVER_RPC_TIMEOUT'])
@pytest.mark.parametrize('first_survives', [True, False])
def test_transient_retry_preserves_only_live_verified_slots(code, first_survives):
    async def run():
        worker = pool()
        a, b, c = worker.lanes
        b.error = code
        for _ in range(2):
            with pytest.raises(JobError, match=code):
                await worker.start(resume_verified=True)
            state = worker.ready()
            assert not state['ready'] and state['startup_verified_slots'] == 1
            assert a.online and not b.online and not c.online
            assert worker.available.empty()
        a.online = first_survives
        b.error = None
        await worker.start(resume_verified=True)
        await worker.start(resume_verified=True)
        assert worker.ready()['ready']
        assert [a.generation, b.generation, c.generation] == [1 if first_survives else 2, 3, 1]
        assert [worker.available.get_nowait() for _ in range(3)] == [a, b, c]
        assert worker.available.empty()
        await worker.close()
        assert worker.ready()['startup_verified_slots'] == 0
    asyncio.run(run())


def test_fatal_error_rolls_back_verified_slots():
    async def run():
        worker = pool()
        a, b, _ = worker.lanes
        b.error = 'APP_SERVER_REUSE_UNVERIFIED'
        with pytest.raises(JobError):
            await worker.start(resume_verified=True)
        assert a.online
        b.error = 'APP_SERVER_POLICY_MISMATCH'
        with pytest.raises(JobError, match=b.error):
            await worker.start(resume_verified=True)
        assert not any(lane.online for lane in worker.lanes)
        assert worker.available.empty()
    asyncio.run(run())


def test_shutdown_during_partial_start():
    async def run():
        worker = pool()
        entered = asyncio.Event()

        async def wait():
            entered.set()
            await asyncio.Event().wait()

        worker.lanes[1].start = wait
        pending = asyncio.create_task(worker.start(resume_verified=True))
        await entered.wait()
        assert worker.lanes[0].online
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not worker.ready()['ready'] and worker.ready()['startup_verified_slots'] == 0
        assert not any(lane.online for lane in worker.lanes)
    asyncio.run(run())


@pytest.mark.parametrize('grace,disappears,expected', [(1, True, True), (.02, False, False), (0, True, False)])
def test_unload_rechecks_loaded_list_until_confirmed(grace, disappears, expected):
    async def run():
        pages = []

        async def request(method, params, **kwargs):
            if method == 'thread/unsubscribe':
                return {'status': 'unsubscribed'}
            assert method == 'thread/loaded/list'
            pages.append(params['cursor'])
            if not params['cursor']:
                return {'data': ['other'], 'nextCursor': 'next'}
            return {'data': [] if disappears and len(pages) >= 4 else ['owned']}

        rpc = SimpleNamespace(connected=True, request=request)
        result = await AppServerRunner._unload_thread(None, rpc, 'owned', asyncio.Queue(),
                                                       timeout=.005, retry_loaded_for=grace)
        assert result is expected and pages[:2] == [None, 'next']
    asyncio.run(run())


def test_five_slot_http_warmup_retries_only_fifth_slot(settings, monkeypatch):
    from threading import Event
    import time
    from fastapi.testclient import TestClient
    from codex_remote_worker.app_server_service import build_app
    from codex_remote_worker.app_server_text import TextAppServerRunner

    settings = settings.model_copy(update={'port': 8788, 'authentication_mode': 'chatgpt',
                                          'max_concurrent_jobs': 5, 'task_batch_concurrency': 1})
    (settings.codex_home / 'auth.json').write_text('{}')
    failed = Event()
    attempts = []

    async def start(self):
        attempts.append(self.slot_id)
        self.generation += 1
        if self.slot_id == 'slot-5' and not failed.is_set():
            failed.set()
            raise JobError('APP_SERVER_REUSE_UNVERIFIED', 'startup fixture')
        self.started = True

    monkeypatch.setattr(TextAppServerRunner, 'start', start)
    monkeypatch.setattr(TextAppServerRunner, 'ready', lambda lane: {
        'ready': lane.started, 'code': 'READY' if lane.started else 'APP_SERVER_UNAVAILABLE'})
    auth = {'Authorization': 'Bearer ' + settings.service_token.get_secret_value()}
    with TestClient(build_app(settings)) as client:
        assert failed.wait(3)
        warm = client.get('/v1/ready', headers=auth)
        assert warm.status_code == 503
        assert warm.json()['code'] == 'APP_SERVER_REUSE_UNVERIFIED'
        assert warm.json()['startup_verified_slots'] == 4
        until = time.monotonic() + 12
        while time.monotonic() < until:
            ready = client.get('/v1/ready', headers=auth)
            if ready.status_code == 200:
                break
            time.sleep(.1)
        assert ready.status_code == 200 and ready.json()['startup_verified_slots'] == 5
    assert attempts == ['slot-1', 'slot-2', 'slot-3', 'slot-4', 'slot-5', 'slot-5']
