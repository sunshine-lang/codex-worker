import asyncio
from io import BytesIO
import json
from uuid import uuid4

import httpx
import pytest
from docx import Document as WordDocument

from codex_remote_worker.app import create_app
from codex_remote_worker.app_server_text import TextAppServerRunner
from codex_remote_worker.chat_contract import ChatRequest, Materials
from codex_remote_worker.chat_langflow import Langflow
from codex_remote_worker.common import JobError, digest
from test_chat_api import request_for
from test_project_session import ProjectRpc
from test_translation_tasks import JsonRunner, headers, row, uploads, wait_for_task


@pytest.mark.parametrize('reference_files', [[], [('one.md', b'first')], [
    ('same.md', b'first'), ('same.md', b'second'), ('terms.csv', b'source,target')]])
def test_8788_materials_go_from_multipart_to_model_and_review(settings, monkeypatch, project_markdown_runtime, reference_files):
    settings = settings.model_copy(update={'port': 8788, 'project_context_enabled': True, 'continuous_project_session': True})
    settings.doc_converter.write_bytes(b'fixture')
    monkeypatch.setattr(TextAppServerRunner, 'baseline_ready', lambda _: {
        'ready': True, 'service_version': 'fixture', 'codex_version': 'fixture', 'tools': {}})
    runner = TextAppServerRunner(settings)
    runner.rpc = ProjectRpc(runner, 'same_turn')
    runner.started, runner.generation = True, 1
    app = create_app(settings, runner=runner)
    segment = {**row(), 'tb_list': []}
    original = {'project_name': 'current project', 'segments': [segment]}
    src = uploads(original, 'explicit new order prompt')
    files = [(k, src[k]) for k in ('source_file', 'prompt_file')]
    files.extend(('reference_files', item) for item in reference_files)

    async def exercise():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url='http://worker', headers=headers(settings)) as client:
            async def submit(parts):
                return await client.post('/v1/tasks', files=parts, data={'options': '{}'})
            for invalid in ([files[0]], [files[0], ('prompt_file', ('p.md', b'  '))], [*files, files[1]],
                            [*files, ('reference_files', ('invalid.md', b'\xff'))]):
                assert (await submit(invalid)).status_code == 422
            receipt = await submit(files)
            assert receipt.status_code == 202, receipt.text
            task_id = receipt.json()['task_id']
            assert (await submit(files)).json()['task_id'] == task_id
            if reference_files:
                changed = files[:-1] + [('reference_files', (reference_files[-1][0], b'changed'))]
                assert (await submit(changed)).status_code == 409
            if len(reference_files) > 1:
                assert (await submit(files[:2] + list(reversed(files[2:])))).status_code == 409
            final = await wait_for_task(client, task_id)
            assert final['status'] == 'completed', final
            assert (await client.get(final['result_path'])).json()['segments'][0]['target_text']
            session = runner.project_session
            queries = session.overview()['guide_queries']
            assert queries == ['prompt'] + [f'reference_{i:04d}' for i in range(1, len(reference_files)+1)]
            assert [c['query'] for c in session.calls if c.get('operation') == 'guides'] == queries
            first_turn = next(p['input'][0]['text'] for method,p in runner.rpc.calls if method=='turn/start')
            initial, _ = json.JSONDecoder().raw_decode(first_turn)
            assert initial['uploaded_prompt'] == 'explicit new order prompt'
            assert initial['guides'] == {role: data.decode() for role, (_,data) in zip(queries[1:], reference_files)}
            for role, (name,data) in zip(queries[1:], reference_files):
                entry = session.task['inputs'][role]
                assert entry['original_filename'] == name and entry['sha256'] == digest(data)
            bound = app.state.chat._saved_guides(session.task)
            assert bound == {'prompt': 'explicit new order prompt', **initial['guides']}
    asyncio.run(exercise())


def test_legacy_chat_materials_keep_their_stored_request_fingerprint():
    old = {'general_style_path': 'files/general.md', 'project_style_path': 'files/project.md'}
    req = ChatRequest.model_validate({**request_for(), 'materials': old})
    assert req.model_dump(mode='json')['materials'] == old
    assert list(req.materials.references().values()) == ['files/project.md', 'files/general.md']


def test_same_project_next_order_does_not_inherit_previous_materials(settings):
    settings = settings.model_copy(update={'port': 8788, 'project_context_enabled': True, 'continuous_project_session': True})
    app = create_app(settings, runner=JsonRunner())
    order = {'project_name': 'shared project', 'segments': [row(0, True)]}
    async def exercise():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url='http://worker') as client:
            records = []
            for prompt, refs in [('first prompt', [('reference_files', ('customer.md', b'first order only'))]),
                                 ('second prompt', [])]:
                packet = uploads(order, prompt)
                parts = [(k, packet[k]) for k in ('source_file', 'prompt_file')]
                auth = headers(settings)
                res = await client.post('/v1/tasks', headers=auth, files=parts+refs, data={'options':'{}'})
                assert res.status_code == 202, res.text
                client.headers['Authorization'] = auth['Authorization']
                final = await wait_for_task(client, res.json()['task_id'])
                assert final['status'] == 'completed', final
                records.append(app.state.translation_tasks.store.get(final['task_id']))
            first, second = records
            assert first['project_id'] == second['project_id']
            assert app.state.chat._saved_guides(first) == {'prompt':'first prompt','reference_0001':'first order only'}
            assert app.state.chat._saved_guides(second) == {'prompt':'second prompt'}
    asyncio.run(exercise())


def test_chat_reads_the_registered_word_reference_and_rejects_unknown_paths(settings, monkeypatch):
    settings.data_root.mkdir(exist_ok=True)
    worker = Langflow(settings)
    document = WordDocument()
    document.add_paragraph('Customer term')
    document.add_table(rows=1, cols=1).cell(0, 0).text = 'Approved translation'
    content = BytesIO()
    document.save(content)
    prompt_id, ref_id = str(uuid4()), str(uuid4())
    files = {'/api/v2/files/': json.dumps([{'path': 'p.md', 'id': prompt_id},
                                           {'path': 'terms.docx', 'id': ref_id}]).encode(),
             '/api/v2/files/'+prompt_id: b'Current prompt', '/api/v2/files/'+ref_id: content.getvalue()}
    monkeypatch.setattr(worker, '_json', files.__getitem__)
    loaded = asyncio.run(worker.guides(Materials(prompt_file_path='p.md', reference_file_paths=['terms.docx'])))
    assert loaded == {'prompt': 'Current prompt', 'reference_0001': 'Customer term\nApproved translation'}
    with pytest.raises(JobError, match='reference_file_paths'):
        asyncio.run(worker.guides(Materials(prompt_file_path='p.md', reference_file_paths=['absent.docx'])))
