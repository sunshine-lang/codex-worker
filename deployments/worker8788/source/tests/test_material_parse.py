import time
from uuid import uuid4
from fastapi.testclient import TestClient
from codex_remote_worker.material_service import create_material_app
from test_materials import settings, AUTH


def test_internal_parse_is_queued_and_has_no_prompt(tmp_path):
    (tmp_path/'private').mkdir()
    token='fixture-parser-internal-token-only-for-test'
    (tmp_path/'private/chat-parser.key').write_text(token)
    headers={'Authorization':'Bearer '+token,'Idempotency-Key':str(uuid4())}
    async def no_agent(*args):
        raise AssertionError('Parse-only must not invoke a translation/materials agent')
    app=create_material_app(settings(tmp_path),no_agent)
    route='/internal/v1/parse'
    with TestClient(app,client=('127.0.0.1',1)) as c:
        assert c.post(route,params={'filename':'a.txt'},headers=AUTH,content=b'hello').status_code==401
        def submit(content):
            return c.post(route,params={'filename':'a.txt'},headers=headers,content=content)
        result=submit(b'customer rule MX-71')
        assert result.status_code==202,result.text
        tid=result.json()['task_id']
        assert submit(b'customer rule MX-71').json()['task_id']==tid
        assert submit(b'different').status_code==409
        for _ in range(200):
            value=c.get(route+'/'+tid,headers=headers).json()
            if 'markdown' in value or value.get('status')=='failed':break
            time.sleep(.02)
        assert 'MX-71' in value['markdown'] and 'translation_prompt' not in value
        assert c.get('/v1/material-tasks/'+tid+'/result',headers=AUTH).status_code==404
    with TestClient(app,client=('192.0.2.5',1)) as c:
        assert c.get(route+'/'+tid,headers=headers).status_code==401
