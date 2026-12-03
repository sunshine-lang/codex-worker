import asyncio
from io import BytesIO
from uuid import uuid4
import pytest
from codex_remote_worker.common import JobError, canonical
from codex_remote_worker.chat_contract import WorkbookEdit
from codex_remote_worker.chat_files import edit_workbook
from openpyxl import load_workbook
from test_chat_api import client_for, make_app, result_of


def test_files_ownership_revisions_idempotency_and_atomic_publish(settings,monkeypatch):
    app,settings,_=make_app(settings,monkeypatch,lambda *_: {})
    async def exercise():
        async with app.router.lifespan_context(app), client_for(app,settings) as client:
            owner={'project_id':'p1','workspace_id':'ws1'}
            def upload(key,data):
                return client.post('/v1/chat/files',params={**owner,'filename':'base.md'},
                                   headers={'Idempotency-Key':key},content=data)
            key=str(uuid4());a=await upload(key,b'keep term ABC')
            assert a.status_code==201,a.text
            old=a.json()
            assert (await upload(key,b'keep term ABC')).json()==old
            assert (await upload(key,b'other')).status_code==409
            assert (await client.get(old['download_path'])).content==b'keep term ABC'
            other={**owner,'workspace_id':'ws2'}
            assert (await client.get('/v1/chat/files/'+old['file_id'],params=other)).status_code==404
            packet={**owner,'request_id':str(uuid4()),'project_name':'file-fixture','message':'更新 Prompt',
                    'attachments':[old['file_id']]}
            assert (await client.post('/v1/chat',json={**packet,**other})).status_code==404
            async def run(run_id,workspace,thread,context):
                assert thread is None and workspace.name==run_id and context.files
                assert await context.files.read(old['file_id'])=='keep term ABC'
                return canonical({'reply':'生成了草稿。','files':[{'filename':'draft.md','role':'prompt_draft',
                                  'base_file_id':old['file_id'],'text':'keep term ABC plus XYZ'}]}).decode()
            monkeypatch.setattr(app.state.worker.runner,'run_chat',run)
            accepted=await client.post('/v1/chat',json=packet)
            assert accepted.status_code==202,accepted.text
            value=await result_of(client,accepted.json()['chat_run_id'])
            assert value['status']=='completed',value
            new,=value['artifacts']
            assert value['result'] is None and new['version']==2 and new['parent_file_id']==old['file_id']
            assert (await client.get(new['download_path'])).content==b'keep term ABC plus XYZ'
            assert (await client.get(old['download_path'])).content==b'keep term ABC'
            assert (await client.post('/v1/chat',json=packet)).json()==value
            store=app.state.chat.files
            # A stale parent rolls back an earlier output in the same publication.
            with pytest.raises(JobError) as error:
                store.complete(('p1','ws1'),value,[('new.txt',b'a','document',None),
                    ('bad.md',b'b','prompt_draft',old['file_id'])],settings.max_output_bytes)
            assert error.value.code=='FILE_VERSION_CONFLICT'
            listing=(await client.get('/v1/chat/files',params=owner)).json()['files']
            assert listing==[new]
            versions=(await client.get('/v1/chat/files',params={**owner,'logical_id':old['logical_id']})).json()
            assert versions['files']==[new,old]
    asyncio.run(exercise())


def test_workbook_dedup_uses_typed_keys_and_keeps_other_sheets():
    original=edit_workbook(None,WorkbookEdit(sheet='Terms',rows=[
        ['key','value'],[1,'one'],[True,'boolean'],[1,'duplicate'],['=SUM(1)','literal']]),100000)
    wb=load_workbook(BytesIO(original))
    assert wb.active['A5'].data_type=='s'
    wb.create_sheet('Info')['A1']='original info'
    buf=BytesIO()
    wb.save(buf)
    b=edit_workbook(buf.getvalue(),WorkbookEdit(sheet='Terms',deduplicate=True,key_columns=[1]),100000)
    after=load_workbook(BytesIO(b))
    assert list(after['Terms'].values)==[('key','value'),(1,'one'),(True,'boolean'),('=SUM(1)','literal')]
    assert after['Info']['A1'].value=='original info'
