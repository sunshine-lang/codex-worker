"""Versioned workspace files. Public handles identify immutable bytes, never OS paths."""
import asyncio
from copy import copy
from io import BytesIO
import json
import re
from pathlib import Path
from urllib.parse import quote
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request as HttpRequest, build_opener
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL
import zipfile

from fastapi import Request
from fastapi.responses import Response
from openpyxl import Workbook, load_workbook
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.utils.exceptions import InvalidFileException

from .common import JobError, canonical, digest, now, safe_name
from .chat_contract import FileOwner

TEXT_TYPES = {'.txt':'text/plain', '.md':'text/markdown', '.markdown':'text/markdown',
              '.csv':'text/csv', '.tsv':'text/tab-separated-values', '.json':'application/json'}
MIME = {**TEXT_TYPES, '.xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        '.pdf':'application/pdf','.doc':'application/msword',
        '.docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}
META = 'file_id,logical_id,version,parent_file_id,filename,role,source_task_id,size,sha256,created_at,run_id'


def checked_name(name):
    name = safe_name(name)
    if Path(name).suffix.lower() not in MIME:
        raise JobError('UNSUPPORTED_FILE', '不支持的文件格式。', 415)
    return name


def manifest(row, owner):
    value = dict(zip(META.split(','),row,strict=True))
    value['content_type'] = MIME[Path(value['filename']).suffix.lower()]
    value['download_path'] = (f"/v1/chat/files/{value['file_id']}?project_id={quote(owner[0],safe='')}"
                              f"&workspace_id={quote(owner[1],safe='')}")
    return value


class ProjectFiles:
    def __init__(self, store):
        self.store = store
        self.db = store.db
        self.db.execute('''CREATE TABLE IF NOT EXISTS chat_file_versions (
            file_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
            logical_id TEXT NOT NULL, version INTEGER NOT NULL, parent_file_id TEXT, filename TEXT NOT NULL,
            role TEXT NOT NULL, source_task_id TEXT, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL, run_id TEXT, intake_key TEXT, content BLOB NOT NULL,
            UNIQUE(logical_id,version), UNIQUE(project_id,workspace_id,intake_key))''')
        self.db.execute('CREATE INDEX IF NOT EXISTS chat_file_owner_idx ON chat_file_versions(project_id,workspace_id,logical_id,version)')

    def file(self, owner, file_id, *, content=False):
        with self.store.lock:
            row = self.db.execute(f"SELECT {META}{',content' if content else ''} FROM chat_file_versions "
                                  'WHERE project_id=? AND workspace_id=? AND file_id=?',(*owner,file_id)).fetchone()
        if row is None:
            raise JobError('FILE_NOT_FOUND','当前工作区没有这份文件。',404)
        if not content:
            return manifest(row,owner)
        data = row[-1]
        if digest(data)!=row[8]:
            raise JobError('FILE_CHANGED','文件指纹校验失败。',409)
        return manifest(row[:-1],owner),data

    def heads(self, owner):
        with self.store.lock:
            rows=self.db.execute(f'SELECT {META} FROM chat_file_versions f WHERE project_id=? AND workspace_id=? '
                                 'AND NOT EXISTS (SELECT 1 FROM chat_file_versions n WHERE n.logical_id=f.logical_id '
                                 'AND n.version>f.version) ORDER BY created_at,file_id',owner).fetchall()
        return [manifest(row,owner) for row in rows]

    def versions(self, owner, logical_id):
        with self.store.lock:
            rows=self.db.execute(f'SELECT {META} FROM chat_file_versions WHERE project_id=? AND workspace_id=? '
                                 'AND logical_id=? ORDER BY version DESC',(*owner,logical_id)).fetchall()
        return [manifest(row,owner) for row in rows]

    def insert(self, owner, name, data, role, *, intake_key=None, source_task=None, parent=None, run_id=None):
        # Caller holds store.lock; multi-file publication also holds the runs transaction.
        name=checked_name(name)
        checksum=digest(data)
        if intake_key:
            prior=self.db.execute(f'SELECT {META} FROM chat_file_versions WHERE project_id=? AND workspace_id=? '
                                  'AND intake_key=?',(*owner,intake_key)).fetchone()
            if prior:
                item=manifest(prior,owner)
                if item['sha256']!=checksum or item['filename']!=name:
                    raise JobError('IDEMPOTENCY_CONFLICT','同一上传键携带了不同文件。',409)
                return item
        file_id='file_'+uuid4().hex
        logical_id=file_id
        version=1
        if parent:
            previous=self.file(owner,parent)
            logical_id=previous['logical_id']
            version=previous['version']+1
            if self.db.execute('SELECT max(version) FROM chat_file_versions WHERE logical_id=?',
                               (logical_id,)).fetchone()[0]!=previous['version']:
                raise JobError('FILE_VERSION_CONFLICT','底稿已有新版，请读取最新版本后重试。',409)
            source_task=previous['source_task_id']
        stamp=now()
        row=(file_id,logical_id,version,parent,name,role,source_task,len(data),checksum,stamp,run_id)
        self.db.execute(f'INSERT INTO chat_file_versions ({META},project_id,workspace_id,intake_key,content) '
                        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(*row,*owner,intake_key,data))
        return manifest(row,owner)

    def intake(self, owner, name, data, key, *, task=None, role='upload'):
        with self.store.lock:
            return self.insert(owner,name,data,role,intake_key=key,source_task=task)

    def complete(self, owner, run, prepared, limit):
        with self.store.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                artifacts=[self.insert(owner,name,data,role,parent=parent,run_id=run['chat_run_id'])
                           for name,data,role,parent in prepared]
                if artifacts:
                    run={**run,'artifacts':artifacts,'latest_activity':f'已生成 {len(artifacts)} 份可下载文件。'}
                if len(canonical(run))>limit:
                    raise JobError('LIMIT_EXCEEDED','Chat 结果超过输出限制。')
                self.store.save(run)
                self.db.execute('COMMIT')
            except BaseException:
                self.db.execute('ROLLBACK')
                raise


def owner_from(project_id,workspace_id):
    from pydantic import ValidationError
    try:
        obj=FileOwner(project_id=project_id,workspace_id=workspace_id)
    except ValidationError:
        raise JobError('INVALID_FILE_OWNER','项目或工作区编号格式无效。',422) from None
    return obj.project_id,obj.workspace_id


def install_file_routes(router, settings):
    @router.post('/files', status_code=201)
    async def upload(request: Request, project_id: str, workspace_id: str, filename: str):
        owner=owner_from(project_id,workspace_id)
        filename=checked_name(filename)
        try:
            key='upload:'+str(UUID(request.headers.get('Idempotency-Key','')))
        except ValueError:
            raise JobError('INVALID_INPUT','上传需要 UUID 格式的 Idempotency-Key。',422) from None
        data=bytearray()
        async for chunk in request.stream():
            if len(data)+len(chunk)>settings.max_file_bytes:
                raise JobError('UPLOAD_TOO_LARGE','附件超过单文件上限。',413)
            data.extend(chunk)
        if not data:
            raise JobError('EMPTY_FILE','附件不能为空。')
        return await asyncio.to_thread(request.app.state.chat.files.intake,owner,filename,bytes(data),key)

    @router.get('/files')
    async def listing(request: Request, project_id: str, workspace_id: str, logical_id: str | None = None):
        owner=owner_from(project_id,workspace_id)
        files=request.app.state.chat.files
        if logical_id:
            return {'files':await asyncio.to_thread(files.versions,owner,logical_id)}
        return {'files':await asyncio.to_thread(files.heads,owner)}

    @router.get('/files/{file_id}')
    async def download(request: Request, file_id: str, project_id: str, workspace_id: str):
        item,data=await asyncio.to_thread(request.app.state.chat.files.file,owner_from(project_id,workspace_id),file_id,content=True)
        return Response(data,media_type=item['content_type'],headers={
            'Content-Disposition':"attachment; filename*=UTF-8''"+quote(item['filename'],safe=''),
            'X-Content-SHA256':item['sha256'],'Cache-Control':'private, no-store'})


async def parse_reference(settings, item, data, run_id):
    try:
        secret=(settings.data_root/'private/chat-parser.key').read_text(encoding='ascii').strip()
    except OSError:
        raise JobError('PARSER_NOT_CONFIGURED','8787 内部解析连接未配置。',503) from None
    path='/internal/v1/parse'
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None
    opener=build_opener(ProxyHandler({}),NoRedirect())
    def call(route, body=None):
        headers={'Authorization':'Bearer '+secret,'Content-Type':'application/octet-stream',
                 'Idempotency-Key':str(uuid5(NAMESPACE_URL,'8788-parse:'+run_id+':'+item['file_id']))}
        with opener.open(HttpRequest('http://127.0.0.1:8787'+route,data=body,headers=headers),timeout=60) as res:
            raw=res.read(settings.max_upload_bytes+1)
        if len(raw)>settings.max_upload_bytes:
            raise JobError('LIMIT_EXCEEDED','解析结果超出本机输入上限。')
        return json.loads(raw)
    try:
        accepted=await asyncio.to_thread(call,path+'?filename='+quote(item['filename'],safe=''),data)
        task=accepted['task_id']
        if not re.fullmatch(r'mat_[0-9a-f]{32}',task):
            raise ValueError('Invalid parser receipt')
        while True:
            value=await asyncio.to_thread(call,path+'/'+task)
            if value.get('task_id')!=task:
                raise JobError('PARSER_INVALID','解析结果任务编号不匹配。',502)
            if 'markdown' in value and value.get('source_sha256')==item['sha256']:
                return value
            if value.get('status') not in ('queued','running'):
                raise JobError('PARSE_FAILED','8787 解析失败：'+str((value.get('error') or {}).get('code','无可用阅读稿')),422)
            await asyncio.sleep(1)
    except (URLError,OSError,KeyError,ValueError) as exc:
        raise JobError('PARSER_UNAVAILABLE','8787 解析请求未成功，请查询解析服务。',502) from exc


def open_sheet(data, limit, *, read_only):
    try:
        with zipfile.ZipFile(BytesIO(data)) as package:
            if sum(entry.file_size for entry in package.infolist())>limit:
                raise JobError('LIMIT_EXCEEDED','工作簿解包后超过处理上限。',413)
            if read_only is False and any(n.startswith(('xl/drawings/','xl/pivot','xl/charts/','xl/externalLinks/'))
                                          or 'vbaproject' in n.lower() for n in package.namelist()):
                raise JobError('UNSUPPORTED_WORKBOOK','此工作簿包含复杂对象，不能保证修改后保真。')
        wb=load_workbook(BytesIO(data),read_only=read_only,data_only=False)
        if sum((s.max_row or 1)*(s.max_column or 1) for s in wb.worksheets)>500000:
            wb.close()
            raise JobError('LIMIT_EXCEEDED','工作簿有效区域超过 500,000 个单元格。')
        return wb
    except (OSError, ValueError, KeyError, InvalidFileException, zipfile.BadZipFile) as exc:
        raise JobError('INVALID_WORKBOOK','工作簿无法读取。') from exc


def workbook_text(data, limit):
    wb=open_sheet(data,limit,read_only=True)
    try:
        lines=[]
        used=0
        for sheet in wb.worksheets:
            lines.append('Sheet: '+sheet.title)
            for index,values in enumerate(sheet.values,1):
                line=json.dumps([index,*values],ensure_ascii=False,default=str)
                used+=len(line.encode('utf-8'))
                if used>limit:
                    raise JobError('LIMIT_EXCEEDED','工作簿阅读稿超出大小限制。')
                lines.append(line)
        return '\n'.join(lines)
    finally:
        wb.close()


def edit_workbook(data, spec, limit):
    if data is None:
        if not spec.rows or not any(spec.rows):
            raise JobError('INVALID_WORKBOOK_EDIT','创建工作簿需要表格行数据。')
        if max(map(len,spec.rows))*len(spec.rows)>500000 or max(map(len,spec.rows))>16384:
            raise JobError('LIMIT_EXCEEDED','新工作表超过处理范围。')
        wb=Workbook()
        wb.active.title=spec.sheet
        for index,values in enumerate(spec.rows,1):
            for col,value in enumerate(values,1):
                cell=wb.active.cell(index,col,value)
                if isinstance(cell.value,str):
                    cell.data_type='s'
    else:
        if spec.rows is not None:
            raise JobError('INVALID_WORKBOOK_EDIT','修改原工作簿时使用 cells 或 deduplicate。')
        wb=open_sheet(data,limit,read_only=False)
    try:
        if spec.sheet not in wb.sheetnames:
            raise JobError('INVALID_WORKBOOK_EDIT','指定工作表不存在。')
        sheet=wb[spec.sheet]
        for update in spec.cells:
            r,c=coordinate_to_tuple(update.cell)
            if r>1048576 or c>16384 or max(r,sheet.max_row)*max(c,sheet.max_column)>500000:
                raise JobError('LIMIT_EXCEEDED','单元格地址超过处理范围。')
            cell=sheet.cell(r,c)
            if cell.coordinate in sheet.merged_cells:
                raise JobError('UNSUPPORTED_WORKBOOK','合并单元格不支持单独覆盖。')
            cell.value=update.value
            if isinstance(update.value,str):
                cell.data_type='s'  # Model-generated text is data, including an initial "=".
        if spec.deduplicate:
            if (sheet.tables or sheet.merged_cells.ranges or sheet.auto_filter.ref or any(r>spec.header_rows for r in sheet.row_dimensions)
                    or sheet.data_validations.count or len(sheet.conditional_formatting)
                    or any(c.data_type=='f' for s in wb.worksheets for row in s for c in row)):
                raise JobError('UNSUPPORTED_WORKBOOK','表格含公式、合并、筛选或行级规则，不能安全移动行。')
            width=sheet.max_column
            keys=spec.key_columns or list(range(1,width+1))
            if any(k<1 or k>width for k in keys) or spec.header_rows>sheet.max_row:
                raise JobError('INVALID_WORKBOOK_EDIT','表头行数或去重列超出范围。')
            seen=set()
            dest=spec.header_rows+1
            end=sheet.max_row
            for row in sheet.iter_rows(min_row=dest,max_row=end,max_col=width):
                key=tuple((cell.data_type,type(cell.value),cell.value) for cell in (row[k-1] for k in keys))
                if key in seen:
                    continue
                seen.add(key)
                if row[0].row!=dest:
                    for original in row:
                        cell=sheet.cell(dest,original.column)
                        cell.value=original.value
                        cell.data_type=original.data_type
                        cell._style=copy(original._style)
                        cell.comment=copy(original.comment)
                        cell.hyperlink=copy(original.hyperlink)
                dest+=1
            if dest<=end:
                sheet.delete_rows(dest,end-dest+1)
        out=BytesIO()
        wb.save(out)
        return out.getvalue()
    finally:
        wb.close()


class FileSession:
    def __init__(self, settings, store, owner, available, attachments, run_id):
        self.settings=settings
        self.store=store
        self.owner=owner
        self.items={f['file_id']:f for f in available}
        self.attachments=attachments
        self.readings={}
        self.parse_tasks={}
        self.run_id=run_id

    async def read(self, file_id):
        if file_id not in self.items:
            raise JobError('FILE_NOT_FOUND','文件不属于本轮项目材料。',404)
        if file_id not in self.readings:
            item,data=await asyncio.to_thread(self.store.file,self.owner,file_id,content=True)
            suffix=Path(item['filename']).suffix.lower()
            if suffix in TEXT_TYPES:
                try:
                    text=data.decode('utf-8-sig')
                except UnicodeError:
                    raise JobError('INVALID_FILE_ENCODING','文本附件需要 UTF-8。') from None
            elif suffix=='.xlsx':
                text=await asyncio.to_thread(workbook_text,data,self.settings.max_upload_bytes)
            else:
                result=await parse_reference(self.settings,item,data,self.run_id)
                self.parse_tasks[file_id]=result['task_id']
                text=result['markdown']
                if suffix=='.pdf' and '本页无可提取的文字，内容见原页图。' in text:
                    raise JobError('PDF_TEXT_REQUIRED','附件包含扫描页；当前 Chat 阅读稿需要 PDF 文字层。',422)
            if len(text.encode('utf-8'))+sum(len(v.encode('utf-8')) for v in self.readings.values())>self.settings.max_upload_bytes:
                raise JobError('LIMIT_EXCEEDED','本轮文件阅读稿超过上限。')
            self.readings[file_id]=text
        return self.readings[file_id]

    def render(self, outputs):
        prepared=[]
        total=0
        for f in outputs:
            name=checked_name(f.filename)
            base=f.base_file_id
            if base and (base not in self.items or base not in self.readings):
                raise JobError('FILE_BASE_INVALID','更新项目文件前必须读取指定底稿。',409)
            role=f.role
            if base and self.items[base]['role'] in ('prompt_file','prompt_draft'):
                role='prompt_draft'
            if not base and any(item['filename'].casefold()==name.casefold() or
                                (role=='prompt_draft' and item['role'] in ('prompt_file','prompt_draft'))
                                for item in self.items.values()):
                raise JobError('FILE_BASE_REQUIRED','项目中已有底稿，请指定所读取的版本。',409)
            suffix=Path(name).suffix.lower()
            if role=='prompt_draft' and suffix not in ('.md','.markdown','.txt'):
                raise JobError('INVALID_FILE_OUTPUT','Prompt 草稿需要文本格式。')
            if f.workbook is not None:
                if suffix!='.xlsx' or (base and Path(self.items[base]['filename']).suffix.lower()!='.xlsx'):
                    raise JobError('INVALID_FILE_OUTPUT','Excel 修改需要 .xlsx 工作簿。')
                original=self.store.file(self.owner,base,content=True)[1] if base else None
                data=edit_workbook(original,f.workbook,self.settings.max_upload_bytes)
            else:
                if suffix not in TEXT_TYPES or not f.text.strip():
                    raise JobError('INVALID_FILE_OUTPUT','文本产物需要支持的扩展名和完整内容。')
                if suffix=='.json':
                    json.loads(f.text)
                data=f.text.encode('utf-8')
            total+=len(data)
            if len(data)>self.settings.max_file_bytes or total>self.settings.max_output_bytes:
                raise JobError('LIMIT_EXCEEDED','输出文件超过交付上限。')
            prepared.append((name,data,role,base))
        return prepared
