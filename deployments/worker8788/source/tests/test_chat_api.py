import asyncio
from copy import deepcopy
import json
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from codex_remote_worker.app import create_app
from codex_remote_worker.app_server_pool import ParallelTextAppServerRunner
from codex_remote_worker.app_server_text import TextAppServerRunner
from codex_remote_worker.chat_contract import ChatDraft, ChatRequest, RowPatch, read_answer
from codex_remote_worker.common import JobError, canonical, digest, now
from codex_remote_worker.config import ChatLangflow
from test_app_server_adapter import Rpc


class ChatRpc(Rpc):
    def __init__(self, decide):
        super().__init__()
        self.decide = decide
        self.tool_threads = set()
        self.stored_workspaces = {}
        self.received_drafts = []

    async def request(self, method, params, **kwargs):
        if method == 'thread/read':
            self.calls.append((method, params))
            return {'thread': {'id': params['threadId'], 'cwd': self.stored_workspaces[params['threadId']]}}
        if method == 'thread/resume':
            self.calls.append((method, params))
            assert 'dynamicTools' not in params
            self.thread_id = params['threadId']
            assert params['cwd'] == self.stored_workspaces[self.thread_id]
            return {'thread': {'id': self.thread_id}, 'activePermissionProfile': {'id': 'translation'},
                    'approvalPolicy': 'never', 'model': 'server/default-model', 'modelProvider': 'fixture',
                    'reasoningEffort': 'high', 'cwd': params['cwd'], 'runtimeWorkspaceRoots': []}
        if method != 'turn/start':
            return await super().request(method, params, **kwargs)
        self.calls.append((method, params))
        self.turns += 1
        self.turn_id = 'chat-turn-' + str(self.turns)
        self.message = json.loads(params['input'][0]['text'])
        self.queues[self.thread_id].put_nowait({
            'id': 'read', 'method': 'item/tool/call', 'params': {
                'threadId': self.thread_id, 'turnId': self.turn_id, 'tool': 'project_read',
                'arguments': {'operation': 'source', 'start': 0, 'count': 2},
            },
        })
        return {'turn': {'id': self.turn_id, 'status': 'inProgress'}}

    async def _write(self, message):
        assert message['result']['success']
        payload = json.loads(message['result']['contentItems'][0]['text'])
        draft = json.loads(payload['content'])
        self.received_drafts.append(draft)
        decision = self.decide(self.message, draft)
        params = {'threadId': self.thread_id, 'turnId': self.turn_id}
        queue = self.queues[self.thread_id]
        queue.put_nowait({'method': 'item/completed', 'params': {**params, 'item': {
            'id': 'answer', 'type': 'agentMessage', 'phase': 'final_answer', 'text': json.dumps(decision)}}})
        queue.put_nowait({'method': 'turn/completed', 'params': {**params, 'turn': {
            'id': self.turn_id, 'status': 'completed', 'items': []}}})


def make_app(base_settings, monkeypatch, decide, **extra):
    settings = base_settings.model_copy(update={'port': 8788, 'continuous_project_session': True, **extra})
    monkeypatch.setattr(TextAppServerRunner, 'baseline_ready',
                        lambda _: {'ready': True, 'service_version': 'fixture', 'codex_version': 'fixture', 'tools': {}})
    pool = ParallelTextAppServerRunner(settings)
    lane = pool.lanes[0]
    rpc = ChatRpc(decide)
    lane.rpc, lane.started = rpc, True
    pool.available.put_nowait(lane)
    pool.started = True
    return create_app(settings, runner=pool), settings, rpc


def request_for(project='p1', workspace='ws1', task_id=None, *, message='把选中的句子改短一点'):
    return {'request_id': str(uuid4()), 'project_id': project, 'workspace_id': workspace,
            'document_id': 'doc1', 'translation_task_id': task_id, 'base_revision': 'v3', 'message': message,
            'scope': {'type': 'segments', 'segment_ids': ['12']},
            'document': {'project_name': project + '-' + workspace, 'segments': [
                {'segment_id': '12', 'source_language': 'en', 'target_language': 'zh', 'source_text': 'Open the settings.',
                 'target_text': '人工保存的译文', 'context': None, 'tb_list': [], 'tm_list': [], 'custom': 'preserve'},
                {'segment_id': '13', 'source_language': 'en', 'target_language': 'zh', 'source_text': 'Close the window.',
                 'target_text': '关闭窗口。', 'context': None, 'tb_list': [], 'tm_list': []},
            ]}}


def seed_completed(app, settings, request, rpc, thread='original-thread'):
    manager = app.state.translation_tasks
    task_id, stage = manager.new_stage()
    manifest = {}
    for role in ('prompt_file', 'project_style', 'general_style'):
        filename = role + '.md'
        content = ('Original ' + role).encode()
        (stage / 'input' / filename).write_bytes(content)
        manifest[role] = {'filename': filename, 'sha256': digest(content)}
    name = request['document']['project_name']
    task, _ = manager.store.accept({
        'task_id': task_id, 'request_key': str(uuid4()), 'fingerprint': 'fixture',
        'status': 'completed', 'created_at': now(), 'project_name': name, 'inputs': manifest,
        'codex_thread_id': thread,
    }, stage, manager.root / task_id, settings.queue_capacity, project_name_key=name)
    workspace = settings.data_root / 'project-workspaces' / digest(task['project_id'].encode()) / 'work'
    workspace.mkdir(parents=True, exist_ok=True)
    rpc.stored_workspaces[thread] = str(workspace)
    return task_id


def client_for(app, settings):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://worker',
                             headers={'Authorization': 'Bearer ' + settings.service_token.get_secret_value()})


async def result_of(client, run_id):
    async with asyncio.timeout(5):
        while True:
            response = await client.get('/v1/chat/' + run_id)
            assert response.status_code == 200
            value = response.json()
            if value['status'] in ('completed', 'failed'):
                return value
            await asyncio.sleep(.01)


def put_skill(settings, project, content):
    root = settings.data_root / 'project-skills' / digest(project.encode()) / 'term-filter'
    (root / '1').mkdir(parents=True)
    (root / 'active.json').write_text('{"version": 1}')
    (root / '1' / 'SKILL.md').write_text(content, encoding='utf-8')


def test_chat_resumes_translation_and_only_updates_selected_draft(settings, monkeypatch):
    def decide(message, draft):
        assert message['scope'] == {'type': 'segments', 'segment_ids': ['12']}
        schema = message['response_schema']
        assert {'reply','steps','files'} == set(schema['properties'])
        assert set(schema['$defs']['RowPatch']['required']) == {'segment_ids','fields'}
        assert draft['rows'][0]['target_text'] == '人工保存的译文'
        assert [r['in_scope'] for r in draft['rows']] == [True, False]
        assert 'Project A rules' in message['project_skills']['term-filter']['files']['SKILL.md']
        return {'reply': '建议简化为「打开设置」。', 'steps': [
            {'segment_ids': ['12'], 'fields': {'target_text': '打开设置。'}}]}

    app, settings, rpc = make_app(settings, monkeypatch, decide)

    async def exercise():
        async with app.router.lifespan_context(app):
            request = request_for()
            request['translation_task_id'] = seed_completed(app, settings, request, rpc)
            put_skill(settings, 'p1', 'Project A rules')
            put_skill(settings, 'p2', 'Project B rules')
            async with client_for(app, settings) as client:
                denied = await client.post('/v1/chat', json=request, headers={'Authorization': 'Bearer wrong'})
                assert denied.status_code == 401
                receipt = await client.post('/v1/chat', json=request)
                assert receipt.status_code == 202
                run_id = receipt.json()['chat_run_id']
                retried = await client.post('/v1/chat', json=request)
                assert retried.json()['chat_run_id'] == run_id
                conflict = await client.post('/v1/chat', json={**request, 'message': '另一个请求'})
                assert conflict.status_code == 409
                result = await result_of(client, run_id)
                assert result['status'] == 'completed', result
                expected = deepcopy(request['document'])
                expected['segments'][0]['target_text'] = '打开设置。'
                assert result['result'] == {'type': 'translation', 'base_revision': 'v3',
                    'changed_segment_ids': ['12'], 'data': expected}
                assert rpc.turns == 1
                resume = [v for k, v in rpc.calls if k == 'thread/resume']
                assert [p['threadId'] for p in resume] == ['original-thread']
                assert not [k for k, _ in rpc.calls if k == 'thread/start']
                second = {**request, 'request_id': str(uuid4()), 'translation_task_id': None}
                receipt = await client.post('/v1/chat', json=second)
                followup = await result_of(client, receipt.json()['chat_run_id'])
                assert followup['status'] == 'completed', followup
                assert [v['threadId'] for k, v in rpc.calls if k == 'thread/resume'] == ['original-thread'] * 2
                wrong_project = await client.post('/v1/chat', json={**request, 'request_id': str(uuid4()),
                    'project_id': 'p2', 'workspace_id': 'ws2'})
                assert wrong_project.status_code == 409

    asyncio.run(exercise())


def test_poll_returns_latest_completed_activity(settings, monkeypatch):
    from codex_remote_worker.chat_runner import ChatContext

    app, settings, rpc = make_app(settings, monkeypatch, lambda *_: {'reply': '解锁完成。', 'steps': [
        {'segment_ids': 'scope', 'where': {'locked': True}, 'fields': {'locked': False}}]})

    async def exercise():
        scope_ready, allow_turn, page_read, allow_finish = (asyncio.Event() for _ in range(4))
        original_request, original_write = rpc.request, rpc._write

        async def gated_request(method, params, **kwargs):
            if method == 'turn/start':
                scope_ready.set()
                await allow_turn.wait()
            return await original_request(method, params, **kwargs)

        async def gated_write(message):
            page_read.set()
            await allow_finish.wait()
            return await original_write(message)

        monkeypatch.setattr(rpc, 'request', gated_request)
        monkeypatch.setattr(rpc, '_write', gated_write)
        packet = request_for()
        packet['document']['segments'][0]['locked'] = True
        async with app.router.lifespan_context(app), client_for(app, settings) as client:
            receipt = (await client.post('/v1/chat', json=packet)).json()
            run_id = receipt['chat_run_id']
            url = '/v1/chat/' + run_id
            try:
                assert receipt['status'] == 'queued' and receipt['latest_activity'] == '已接收文档，共 2 段。'
                await asyncio.wait_for(scope_ready.wait(), 5)
                current = (await client.get(url)).json()
                assert current['status'] == 'running'
                assert current['latest_activity'] == '已核对本轮范围，共 1 段，其中 1 段已锁定。'
                allow_turn.set()
                await asyncio.wait_for(page_read.wait(), 5)
                assert (await client.get(url)).json()['latest_activity'] == '已读取本轮文稿的句段页。'
                store = app.state.chat.store
                ctx = ChatContext(ChatRequest.model_validate(packet), {}, {}, lambda text: store.note_activity(run_id, text))
                assert not ctx.read('project_read', {'operation':'unknown'}, None)[1]
                assert (await client.post('/v1/chat', json=packet)).json()['latest_activity'] == '已读取本轮文稿的句段页。'
            finally:
                allow_turn.set()
                allow_finish.set()
            final = await result_of(client, run_id)
            assert final['latest_activity'] == '已生成完整文档，解锁 1 段，译文变化 0 段。'
            store.note_activity(run_id, '迟到的更新')
            assert (await client.get(url)).json() == final
            # Receipts persisted before the field existed still replay their original result.
            old = store.get(run_id)
            del old['latest_activity']
            store.save(old)
            assert (await client.get(url)).json() == {**final, 'latest_activity': None}
            assert (await client.post('/v1/chat', json=packet)).json()['latest_activity'] is None
    asyncio.run(exercise())


def test_freeform_reply_or_compound_updates(settings, monkeypatch):
    def decide(turn, _):
        assert 'scope_unlock_requested' not in turn
        if turn['request'] == '看看这些锁有多少，先不要动':
            return {'reply': '选区有一个锁定句段。'}
        return {'reply': '已按要求解锁、更改译文并补上注释。', 'steps': [
            {'segment_ids':'scope', 'where':{'locked':True}, 'fields':{'locked':False}},
            {'segment_ids':['12'], 'fields':{'target_text':'改过的译文','context':'编辑器注释'}},
            {'segment_ids':['12'], 'fields':{'tb_list':[],'reviewed':True}},
        ]}
    app, settings, _ = make_app(settings, monkeypatch, decide)
    async def exercise():
        packet = request_for(message='看看这些锁有多少，先不要动')
        rows = packet['document']['segments']
        rows[0].update(locked=True, tb_list=[{'source':'Open','target':'开启'}])
        rows[1]['locked'] = True
        async with app.router.lifespan_context(app), client_for(app, settings) as client:
            resp = await client.post('/v1/chat', json=packet)
            answer = await result_of(client, resp.json()['chat_run_id'])
            assert answer['status']=='completed' and answer['result'] is None
            assert answer['latest_activity'] == '已生成回复。'
            assert answer['reply']=='选区有一个锁定句段。'
            request = {**packet, 'message':'去掉选区的限制，然后改写并补注释', 'request_id':str(uuid4())}
            receipt = await client.post('/v1/chat', json=request)
            result = await result_of(client, receipt.json()['chat_run_id'])
            expected = deepcopy(packet['document'])
            expected['segments'][0].update(locked=False, target_text='改过的译文',
                                           context='编辑器注释', tb_list=[], reviewed=True)
            assert result['result'] == {'type':'translation','data':expected,'base_revision':'v3',
                                        'changed_segment_ids':['12']}
            assert (await client.post('/v1/chat', json=request)).json() == result
            for name in ('.maintenance.json', '.desktop-stopped'):
                marker = settings.data_root / name
                marker.touch()
                assert (await client.post('/v1/chat', json=request)).json()['chat_run_id'] == receipt.json()['chat_run_id']
                assert (await client.post('/v1/chat', json={**request,'request_id':str(uuid4())})).status_code == 503
                marker.unlink()
    asyncio.run(exercise())


@pytest.mark.parametrize('phrase', ['再帮我把锁定状态全部解除掉吧','我想重新编辑，把这些段落的锁拿掉','Please release these rows for editing'])
def test_paraphrases_use_same_edit_contract(settings, monkeypatch, phrase):
    def decide(turn, _):
        assert turn['request'] == phrase and 'scope_unlock_requested' not in turn
        return {'reply':'解锁完成。', 'steps':[{'segment_ids':'scope','where':{'locked':True},'fields':{'locked':False}}]}
    app, settings, _ = make_app(settings, monkeypatch, decide)
    async def exercise():
        packet=request_for(message=phrase)
        rows=packet['document']['segments']
        rows[0]['locked']=True
        rows[1]['locked']=True
        async with app.router.lifespan_context(app), client_for(app, settings) as client:
            receipt=await client.post('/v1/chat', json=packet)
            value=await result_of(client,receipt.json()['chat_run_id'])
            expected=deepcopy(packet['document'])
            expected['segments'][0]['locked']=False
            assert value['result']=={'type':'translation','base_revision':'v3','data':expected,'changed_segment_ids':[]}
    asyncio.run(exercise())


def test_updates_validate_identity_types_and_net_diff():
    packet = request_for()
    draft = ChatDraft(ChatRequest.model_validate(packet), max_bytes=10000)
    assert draft.document == packet['document']
    def patch(values, **extra):
        return RowPatch(segment_ids=['12'], fields=values, **extra)
    draft.apply(patch({'locked':False},where={'locked':True}))
    assert draft.result() is None and 'locked' not in draft.document['segments'][0]
    draft.apply(patch({'target_text':''}))
    assert draft.result()['changed_segment_ids']==['12']
    draft.apply(patch({'target_text':packet['document']['segments'][0]['target_text']}))
    assert draft.result() is None
    for values in ({'locked':'false'}, {'tb_list':{}}, {'source_text':None}):
        with pytest.raises(JobError):
            draft.apply(patch(values))
    with pytest.raises(JobError) as exc:
        draft.apply(patch({'target_text':'x' * 10000}))
    assert exc.value.code == 'LIMIT_EXCEEDED'
    with pytest.raises(JobError):
        read_answer('{"reply":"重复","steps":[{"segment_ids":["12","12"],"fields":{"locked":false}}]}')
    with pytest.raises(JobError):
        read_answer('{"reply":"改号","steps":[{"segment_ids":"scope","fields":{"segment_id":"13"}}]}')


def test_bulk_tm_locks_are_returned_on_scoped_rows(settings, monkeypatch):
    decision = {'reply':'核对', 'steps':[{'tool':'checked_exact_tm'}]}
    app, settings, _ = make_app(settings, monkeypatch, lambda *_: decision)
    request = request_for()
    base = request['document']['segments'][0]
    ref = {'match_rate': 100.0, 'source': 'Open', 'target': '打开'}
    def row(key, target='旧译', refs=None, **extra):
        return {**base, 'source_text': 'Open', 'segment_id': key, 'target_text': target,
                'tm_list': [ref] if refs is None else refs, **extra}
    rows = [row('1'), row('2', '打开', locked=False), row('3', locked=True),
            row('4', refs=[ref, {**ref, 'target': '开启'}]), row('5', tb_list=[{'target':'开启'}]),
            row('6', refs=[{**ref, 'enabled': False}]), row('7', refs=[{**ref, 'match_rate': 99}]),
            row('8', refs=[{**ref, 'target_language': 'de'}]), row('9'),
            row('10', refs=[{'target_text': '打开', 'match_rate': 100}, ref]),
            row('11', source_text='Open {0}')]
    request['document']['segments'] = rows
    request['scope'] = {'type': 'segments', 'segment_ids': [r['segment_id'] for r in rows if r['segment_id'] != '9']}
    async def exercise():
        async with app.router.lifespan_context(app), client_for(app, settings) as client:
            post = await client.post('/v1/chat', json=request)
            assert post.status_code == 202
            value = await result_of(client, post.json()['chat_run_id'])
            assert value['status'] == 'completed', value
            result = value['result']
            expected = deepcopy(request['document'])
            for idx in (0, 1, 9):
                expected['segments'][idx].update(locked=True, target_text='打开')
            assert result == {'type':'translation', 'data':expected, 'base_revision':request['base_revision'],
                              'changed_segment_ids':['1', '10']}
            assert '新增锁定 3 段' in value['reply'] and 'passed_segment_ids' not in value['reply']
            retry = await client.post('/v1/chat', json=request)
            assert retry.status_code == 200 and retry.json() == value
    asyncio.run(exercise())


def test_chat_rejects_model_edits_outside_the_selected_scope(settings, monkeypatch):
    app, settings, rpc = make_app(settings, monkeypatch, lambda *_: {
        'reply':'改完', 'steps':[{'segment_ids':['13'], 'fields':{'target_text':'改写。'}}],
    })

    async def exercise():
        async with app.router.lifespan_context(app):
            request = request_for()
            request['translation_task_id'] = seed_completed(app, settings, request, rpc)
            async with client_for(app, settings) as client:
                receipt = await client.post('/v1/chat', json=request)
                result = await result_of(client, receipt.json()['chat_run_id'])
                assert result['status'] == 'failed'
                assert result['error']['code'] == 'INVALID_CHAT_RESULT'
                assert result['latest_activity'] == '已收到并解析本轮回复。'
                assert 'result' not in result
                invalid = await client.post('/v1/chat', json={**request, 'scope': {'type': 'segments', 'segment_ids': ['999']}})
                assert invalid.status_code == 422

    asyncio.run(exercise())


@pytest.mark.parametrize('references', [[], ['files/client.md'], ['files/client.md', 'files/terms.csv']])
def test_chat_langflow_term_and_translation_use_existing_contracts(settings, monkeypatch, references):
    term_flow, filter_flow, translation_flow = uuid4(), uuid4(), uuid4()
    configured = ChatLangflow.model_validate({
        'base_url': 'http://langflow.example', 'translation_flow_id': translation_flow,
        'term_extraction': {'flow_id': term_flow, 'input_component': 'ChatInput-test', 'output_component': 'ChatOutput-test'},
        'term_filtering': {'flow_id': filter_flow, 'output_component': 'ChatOutput-filter'},
    })

    def decide(message, _):
        actions = {'提取术语': 'term_extraction', '筛选术语': 'term_filtering', '开始翻译': 'translate'}
        return {'reply':'将按要求处理', 'steps':[{'tool':actions[message['request']]}]}

    app, settings, rpc = make_app(settings, monkeypatch, decide, chat_langflow=configured,
                                  chat_langflow_api_key=SecretStr('fixture-langflow-key'))
    calls = []

    async def exercise():
        async with app.router.lifespan_context(app):
            term_request = request_for('p1', 'ws1', message='提取术语')
            term_request['tool_context'] = {'business': 'im'}
            filter_request = request_for('p1', 'ws1', message='筛选术语')
            filter_request['tool_context'] = {'tm_index': 'project-tm'}
            filter_request['document']['segments'][0]['tb_list'] = [{'source': 'settings', 'target': '设置'}]
            translation_request = request_for('p2', 'ws2', message='开始翻译')
            translation_request['materials'] = {'prompt_file_path': 'files/prompt.md', 'reference_file_paths': references}
            paths = {path: str(uuid4()) for path in ['files/prompt.md', *references]}
            task_id = None

            def response(path, body=None):
                nonlocal task_id
                assert not app.state.worker.runner.active, 'Chat must release its lane before invoking Langflow'
                if path == '/api/v2/files/':
                    return canonical([{'path': p, 'id': ident} for p, ident in paths.items()])
                if path.startswith('/api/v2/files/'):
                    assert path.rsplit('/', 1)[-1] in paths.values()
                    return b'Current order material.'
                calls.append((path, body))
                if path.endswith(str(term_flow)):
                    assert path.startswith('/api/v1/run/advanced/')
                    assert json.loads(body['inputs'][0]['input_value']) == {
                        'business': 'im', 'source_language': 'en', 'target_language': 'zh',
                        'source_text': 'Open the settings.', 'target_text': '人工保存的译文',
                    }
                    component = 'ChatOutput-test'
                    value = {'has_terms': False, 'terms': []}
                elif path.endswith(str(filter_flow)):
                    assert path == '/api/v1/run/' + str(filter_flow)
                    value_in = json.loads(body['input_value'])
                    assert value_in['tm_index'] == 'project-tm'
                    assert value_in['tb_list'] == [{'source_text': 'settings', 'target_text': '设置'}]
                    component = 'ChatOutput-filter'
                    value = {'status': 'success', 'effective_terms': [{'input_index': 0}], 'ineffective_terms': []}
                else:
                    assert path == '/api/v1/run/' + str(translation_flow)
                    value_in = json.loads(body['input_value'])
                    operation = value_in.get('operation')
                    if operation is None:
                        task_id = seed_completed(app, settings, translation_request, rpc, thread='thread-for-translation')
                        component = 'ChatOutput-MVPResult'
                        assert [r['segment_id'] for r in value_in['segments']] == ['12']
                        fields = body['tweaks']['CustomComponent-MVPInputs']
                        assert fields == {'prompt_file': 'files/prompt.md', 'reference_files': references,
                                          'submission_key': fields['submission_key']} and fields['submission_key']
                        value = {'task_id': task_id, 'status': 'queued'}
                    elif operation == 'status':
                        component = 'ChatOutput-MVPStatus'
                        value = {'task_id': task_id, 'status': 'completed', 'result_available': True}
                    else:
                        component = 'ChatOutput-MVPStatus'
                        document = deepcopy(translation_request['document'])
                        document['segments'] = document['segments'][:1]
                        document['segments'][0]['target_text'] = '打开设置。'
                        value = {'task_id': task_id, 'status': 'completed', 'worker_input_verified': True,
                                 'worker_result_hash_verified': True, 'result': document}
                return canonical({'outputs': [{'outputs': [{'component_id': component,
                    'results': {'message': {'text': json.dumps(value)}}}]}]})

            monkeypatch.setattr(app.state.chat.langflow, '_json', response)
            async with client_for(app, settings) as client:
                receipt = await client.post('/v1/chat', json=term_request)
                term_result = await result_of(client, receipt.json()['chat_run_id'])
                assert term_result['status'] == 'completed', term_result
                assert term_result['result']['data']['segments'][0]['segment_id'] == '12'
                receipt = await client.post('/v1/chat', json=filter_request)
                filtered = await result_of(client, receipt.json()['chat_run_id'])
                assert filtered['status'] == 'completed', filtered
                assert filtered['result']['type'] == 'term_filtering'
                assert filtered['result']['data']['segments'][0]['data']['effective_terms'] == [{'input_index': 0}]
                no_prompt = {**translation_request, 'request_id': str(uuid4()), 'materials': None}
                receipt = await client.post('/v1/chat', json=no_prompt)
                refusal = await result_of(client, receipt.json()['chat_run_id'])
                assert refusal['status'] == 'failed' and refusal['error']['code'] == 'CHAT_TRANSLATION_PROMPT_REQUIRED'
                assert len(calls) == 2
                receipt = await client.post('/v1/chat', json=translation_request)
                translation = await result_of(client, receipt.json()['chat_run_id'])
                assert translation['status'] == 'completed', translation
                assert translation['translation_task_id'] == task_id
                assert translation['result']['changed_segment_ids'] == ['12']
                assert translation['result']['data']['segments'][1]['target_text'] == '关闭窗口。'
                assert 'submission_key' not in translation
                assert len(calls) == 5

    asyncio.run(exercise())


def test_chat_and_translation_share_only_their_own_project_lock(settings, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from codex_remote_worker import chat_runner

    settings = settings.model_copy(update={'port': 8788, 'max_concurrent_jobs': 2})
    calls = []

    class Lane:
        def __init__(self, settings, slot_id):
            self.slot_id, self.generation = slot_id, 1

        async def start(self):
            pass

        async def close(self):
            pass

        def ready(self):
            return {'ready': True}

        async def run(self, job, root, touch, stopped, redactor):
            calls.append(job['project_name'])
            return {}

    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()

        async def chat(*args):
            entered.set()
            await release.wait()
            return 'chat done'

        monkeypatch.setattr(chat_runner, 'run_chat_turn', chat)
        pool = ParallelTextAppServerRunner(settings, lane_factory=Lane)
        await pool.start()
        context = SimpleNamespace(request=SimpleNamespace(document=SimpleNamespace(project_name='p1')))
        active = asyncio.create_task(pool.run_chat('chat-id', Path('.'), 'old-thread', context))
        await entered.wait()
        same = asyncio.create_task(pool.run({'job_id': 'one', 'project_name': 'p1'}, None, None, lambda: False, None))
        try:
            assert (await pool.run({'job_id': 'two', 'project_name': 'p2'}, None, None, lambda: False, None))['execution_slot']
            assert not same.done()
            assert calls == ['p2']
        finally:
            release.set()
            await asyncio.gather(active, same)
            await pool.close()
        assert calls == ['p2', 'p1']

    asyncio.run(exercise())
