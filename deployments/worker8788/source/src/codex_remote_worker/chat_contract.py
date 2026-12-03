"""The Transflow Chat request and its structured results."""
from __future__ import annotations

from collections import Counter
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, ValidationError, model_serializer, model_validator

from .common import JobError, MAX_TASK_FILES, canonical
from .contextual_tm import same_reference_languages, tm_protected_error, tm_terms_present
from .json_delivery import load_json

Identifier = Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$')]
SegmentId = Annotated[str, StringConstraints(min_length=1, max_length=256)]


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Segment(BaseModel):
    model_config = ConfigDict(extra='allow')

    segment_id: SegmentId
    source_language: str = Field(min_length=1, max_length=32)
    target_language: str = Field(min_length=1, max_length=32)
    source_text: str = Field(min_length=1)
    target_text: str
    context: str | None
    tb_list: list[dict]
    tm_list: list[dict]
    locked: StrictBool | None = None

    @model_serializer(mode='wrap')
    def preserve_draft_fields(self, serialize):
        data = serialize(self)
        if 'locked' not in self.model_fields_set:
            # Older drafts and their persisted request fingerprints omit this key.
            data.pop('locked', None)
        return data


class Document(BaseModel):
    model_config = ConfigDict(extra='allow')

    project_name: str = Field(min_length=1, max_length=200)
    segments: list[Segment] = Field(max_length=10000)


class Scope(Contract):
    type: Literal['document', 'segments']
    segment_ids: list[SegmentId] = Field(default_factory=list, max_length=10000)

    @model_validator(mode='after')
    def selected_once(self):
        if (self.type == 'segments') != bool(self.segment_ids):
            raise ValueError('句段范围需要句段 ID，整篇范围只提供 type。')
        if len(self.segment_ids) != len(set(self.segment_ids)):
            raise ValueError('句段范围包含重复 ID。')
        return self


class Materials(Contract):
    # Omitted new fields must not change the stored fingerprint of older Chat requests.
    prompt_file_path: str | None = Field(default=None, min_length=1, max_length=1024, exclude_if=lambda v: v is None)
    reference_file_paths: list[Annotated[str, StringConstraints(min_length=1, max_length=1024)]] = Field(
        default_factory=list, max_length=MAX_TASK_FILES-2, exclude_if=lambda v: not v)
    project_style_path: str | None = Field(default=None, min_length=1, max_length=1024, exclude_if=lambda v: v is None)
    general_style_path: str | None = Field(default=None, min_length=1, max_length=1024, exclude_if=lambda v: v is None)

    def references(self):
        refs = {}
        if self.project_style_path is not None:
            refs['project_style'] = self.project_style_path
        if self.general_style_path is not None:
            refs['general_style'] = self.general_style_path
        refs.update((f'reference_{i:04d}', path) for i, path in enumerate(self.reference_file_paths, 1))
        return refs

    @model_validator(mode='after')
    def check_references(self):
        if len(self.reference_file_paths) + bool(self.project_style_path) + bool(self.general_style_path) > MAX_TASK_FILES-2:
            raise ValueError('参考文件超过整单上传数量上限。')
        return self


class ToolContext(Contract):
    business: Literal['patent', 'im', 'ict', 'life_science', 'finance', 'game'] | None = None
    tm_index: Identifier | None = None


class FileOwner(Contract):
    project_id: Identifier
    workspace_id: Identifier


FileId = Annotated[str, StringConstraints(pattern=r'^file_[a-f0-9]{32}$')]


class ChatRequest(FileOwner):
    request_id: UUID
    document_id: Identifier | None = None
    translation_task_id: Annotated[str, StringConstraints(pattern=r'^task_[a-f0-9]{32}$')] | None = None
    base_revision: str | None = Field(default=None, min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=20000)
    scope: Scope = Field(default_factory=lambda: Scope(type='document'))
    document: Document
    materials: Materials | None = None
    tool_context: ToolContext | None = None
    attachments: list[FileId] = Field(default_factory=list, max_length=64, exclude_if=lambda v: not v)

    @model_validator(mode='before')
    @classmethod
    def file_only_envelope(cls, data):
        if isinstance(data, dict) and 'document' not in data and 'project_name' in data:
            data = dict(data)
            data['document'] = {'project_name':data.pop('project_name'), 'segments':[]}
        return data

    @model_validator(mode='after')
    def check_document(self):
        if self.document.segments and (not self.document_id or not (self.base_revision or '').strip() or 'scope' not in self.model_fields_set):
            raise ValueError('稿件需要文档编号、版本及范围。')
        if not all(value.strip() for value in (self.message, self.document.project_name)):
            raise ValueError('消息、底稿版本和项目名称必须有实际内容。')
        ids = [row.segment_id for row in self.document.segments]
        if not all(i.strip() for i in ids) or len(ids) != len(set(ids)):
            raise ValueError('文档内句段 ID 必须非空且唯一。')
        if not set(self.scope.segment_ids).issubset(ids):
            raise ValueError('选区包含当前文档之外的句段。')
        return self

    def selected(self):
        if self.scope.type == 'document':
            return self.document.segments
        ids = set(self.scope.segment_ids)
        return [row for row in self.document.segments if row.segment_id in ids]


def read_request(data):
    try:
        return ChatRequest.model_validate(load_json(data))
    except (ValidationError, ValueError, RecursionError) as exc:
        field = exc.errors(include_input=False)[0]['loc'] if isinstance(exc, ValidationError) else ()
        label = '.'.join(map(str, field)) or '请求正文'
        raise JobError('INVALID_CHAT_INPUT', f'{label} 格式无效，请按 Chat 接口示例提交。', 422) from None


class RowPatch(Contract):
    """Apply field updates to explicit segment IDs or the current scope."""
    segment_ids: Literal['scope'] | list[SegmentId]
    where: dict = Field(default_factory=dict)
    fields: dict = Field(min_length=1)

    @model_validator(mode='after')
    def check_identity(self):
        if 'segment_id' in self.fields:
            raise ValueError('segment_id 用于定位原行，不能覆盖。')
        if isinstance(self.segment_ids, list) and (
                not self.segment_ids or len(self.segment_ids) != len(set(self.segment_ids))):
            raise ValueError('需要唯一且非空的句段编号。')
        return self


class ToolCall(Contract):
    tool: Literal['checked_exact_tm', 'term_extraction', 'term_filtering', 'translate', 'project_files']


class CellUpdate(Contract):
    cell: Annotated[str, StringConstraints(pattern=r'^[A-Z]{1,3}[1-9][0-9]{0,6}$')]
    value: str | int | float | bool | None


class WorkbookEdit(Contract):
    sheet: str
    deduplicate: bool = False
    header_rows: int = Field(default=1, ge=0)
    key_columns: list[int] = Field(default_factory=list)
    cells: list[CellUpdate] = Field(default_factory=list)
    rows: list[list[str | int | float | bool | None]] | None = None


class FileOutput(Contract):
    filename: str
    base_file_id: FileId | None = None
    role: Literal['document','prompt_draft'] = 'document'
    text: str | None = None
    workbook: WorkbookEdit | None = None

    @model_validator(mode='after')
    def one_format(self):
        if (self.text is None) == (self.workbook is None):
            raise ValueError('需要一种文件内容。')
        return self


class ChatAnswer(Contract):
    reply: str = Field(min_length=1, max_length=20000)
    steps: list[RowPatch | ToolCall] = Field(default_factory=list, max_length=10000)
    files: list[FileOutput] = Field(default_factory=list, max_length=32)


def read_answer(text):
    try:
        answer = ChatAnswer.model_validate(load_json(text))
        if not answer.reply.strip():
            raise ValueError('Empty reply')
        return answer
    except (ValidationError, ValueError, RecursionError):
        raise JobError('INVALID_CHAT_RESULT', '聊天回复或文档修改格式有误。') from None


class ChatDraft:
    def __init__(self, request, max_bytes):
        self.request = request
        self.document = request.document.model_dump(mode='json')
        allowed = {row.segment_id for row in request.selected()}
        self.selected = {row['segment_id']: row for row in self.document['segments'] if row['segment_id'] in allowed}
        self.max_bytes = max_bytes
        self.size = len(canonical(self.document))

    def set_fields(self, row, fields):
        candidate = {**row, **fields}
        try:
            Segment.model_validate(candidate, strict=True)
        except ValidationError:
            raise JobError('INVALID_CHAT_RESULT', '修改后的句段不符合文档字段格式。') from None
        # A compact scope-wide patch can expand to much more than the model output.
        size = self.size + len(canonical(candidate)) - len(canonical(row))
        if size > self.max_bytes and size > self.size:
            raise JobError('LIMIT_EXCEEDED', '修改后的文档超过 Worker 输出大小限制。')
        row.update(fields)
        self.size = size

    def apply(self, patch):
        if patch.segment_ids == 'scope':
            rows = self.selected.values()
        else:
            if any(key not in self.selected for key in patch.segment_ids):
                raise JobError('INVALID_CHAT_RESULT', '文档修改超出了本轮选区。')
            rows = (self.selected[key] for key in patch.segment_ids)
        for row in rows:
            if any(key not in row or type(row[key]) is not type(value) or row[key] != value
                   for key, value in patch.where.items()):
                continue
            self.set_fields(row, patch.fields)

    def result(self):
        original = self.request.document.model_dump(mode='json')
        if canonical(original) == canonical(self.document):
            return None
        changed = [row['segment_id'] for before, row in zip(original['segments'], self.document['segments'], strict=True)
                   if before['target_text'] != row['target_text']]
        return {'type': 'translation', 'base_revision': self.request.base_revision,
                'changed_segment_ids': changed, 'data': self.document}

    def request_for_tool(self):
        return self.request.model_copy(update={'document': Document.model_validate(self.document)})

    def apply_checked_tm(self):
        counts = Counter()
        for row in self.selected.values():
            if row.get('locked') is True:
                continue
            targets = [ref.get('target', ref.get('target_text')) for ref in row['tm_list']
                       if ref.get('enabled') is not False and ref.get('match_rate') == 100
                       and same_reference_languages(row, ref)]
            if not targets:
                continue
            if any(not isinstance(t, str) or not t.strip() for t in targets) or len(set(targets)) != 1:
                counts['候选有冲突或无有效译文'] += 1
                continue
            target = targets[0]
            terms = [{'target_text': t.get('target', t.get('target_text')), 'enabled': t.get('enabled', True)}
                     for t in row['tb_list']]
            checked = {**row, 'tb_list': terms}
            if any(not isinstance(t['target_text'], str) or not t['target_text'].strip()
                   for t in terms if t['enabled'] is not False):
                counts['术语数据不完整'] += 1
            elif not tm_terms_present(checked, target):
                counts['缺少强制术语'] += 1
            elif tm_protected_error(checked, target):
                counts['原文保护项校验未通过'] += 1
            else:
                counts['文字修改'] += int(row['target_text'] != target)
                counts['新增锁定'] += 1
                self.set_fields(row, {'target_text': target, 'locked': True})
        message = f"已在返回文档中修改 {counts.pop('文字修改', 0)} 段译文，新增锁定 {counts.pop('新增锁定', 0)} 段。"
        if counts:
            message += '保持原状：' + '；'.join(f'{reason} {n} 段' for reason, n in counts.items()) + '。'
        return message


def order_for_translation(request):
    order = request.document.model_dump(mode='json')
    allowed = {row.segment_id for row in request.selected()}
    order['segments'] = [row for row in order['segments'] if row['segment_id'] in allowed]
    return order
