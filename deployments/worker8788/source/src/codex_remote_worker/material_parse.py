"""Loopback-only conversion jobs for the Chat worker, on the materials FIFO."""
import hashlib
import hmac
import json
from pathlib import Path
import tempfile
from uuid import UUID, uuid4

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse

from .common import JobError, canonical, digest, file_digest, now, safe_name, write_json
from .material_documents import DOCUMENT_TYPES, MAX_DELIVERY, transcribe

PIPELINE = 'chat-parse/1'
PREFIX = '/internal/v1/parse'


def internal_authorized(request, root):
    if not request.client or request.client.host not in ('127.0.0.1', '::1'):
        return False
    try:
        key = (root/'private/chat-parser.key').read_text(encoding='ascii').strip()
    except OSError:
        return False
    return len(key) >= 32 and hmac.compare_digest(request.headers.get('authorization','').encode(), ('Bearer '+key).encode())


def parse_job(folder, job):
    entry = job['documents'][0]
    source = folder/'input'/entry['stored_name']
    if file_digest(source) != entry['sha256']:
        raise JobError('INPUT_CHANGED', '解析附件指纹不一致。')
    view = folder/'parsed'
    path = transcribe(source, view, inline_delivery=False)
    if path.stat().st_size > MAX_DELIVERY:
        raise JobError('LIMIT_EXCEEDED', '解析文本超过交付上限。')
    text = path.read_text(encoding='utf-8')
    pages = json.loads((view/'pdf-pages.json').read_text(encoding='utf-8')) if (view/'pdf-pages.json').exists() else {}
    write_json(folder/'result.json', {'task_id':job['job_id'],'source_sha256':entry['sha256'],
               'filename':entry['source_filename'],'markdown':text,'page_count':pages.get('page_count'),
               'visual_pages':pages.get('visual_pages',[])})


def install_parser(app, settings, root, maximum):
    @app.post(PREFIX)
    async def submit(request: Request, filename: str):
        filename = safe_name(filename)
        ext = Path(filename).suffix.lower()
        if ext[1:] not in (*DOCUMENT_TYPES, 'md', 'markdown'):
            raise JobError('UNSUPPORTED_DOCUMENT', '不支持该解析格式。', 415)
        try:
            key = str(UUID(request.headers.get('Idempotency-Key', '')))
        except ValueError:
            raise JobError('INVALID_INPUT', '需要 UUID 提交键。') from None
        task = 'mat_'+uuid4().hex
        with tempfile.TemporaryDirectory(dir=root/'staging') as temp:
            stage = Path(temp)/task
            (stage/'input').mkdir(parents=True)
            stored = 'source'+ext
            size = 0
            sha = hashlib.sha256()
            with (stage/'input'/stored).open('xb') as output:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > maximum:
                        raise JobError('UPLOAD_TOO_LARGE', '解析附件超过上限。', 413)
                    sha.update(chunk)
                    output.write(chunk)
            if not size:
                raise JobError('EMPTY_DOCUMENT', '文件不能为空。')
            stamp = now()
            entry = {'source_filename':filename,'stored_name':stored,'sha256':sha.hexdigest()}
            record = {'job_id':task,'request_key':key,'fingerprint':digest(canonical([PIPELINE,entry])),
                      'status':'queued','stage':'queued','created_at':stamp,'updated_at':stamp,
                      'project_name':'Chat 文件解析','request':{},'documents':[entry],
                      'documents_total':1,'documents_completed':0,'material_pipeline':PIPELINE}
            job, replay = app.state.store.accept(record,stage,root/'tasks'/task,settings.queue_capacity)
        app.state.wake.set()
        return JSONResponse({'task_id':job['job_id'],'status':job['status']},status_code=200 if replay else 202)

    @app.get(PREFIX+'/{task_id}')
    async def poll(task_id: str):
        job = app.state.store.get(task_id)
        if job.get('material_pipeline') != PIPELINE:
            raise JobError('NOT_FOUND', '解析任务不存在。', 404)
        if job['status'] == 'completed':
            return FileResponse(root/'tasks'/job['job_id']/'result.json', media_type='application/json')
        return {'task_id':task_id,'status':job['status'],'error':job.get('error')}
