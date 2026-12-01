"""The Transflow Chat request and its structured results."""
from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from .common import JobError
from .contextual_tm import tm_protected_error, tm_terms_present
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


class Document(BaseModel):
    model_config = ConfigDict(extra='allow')

    project_name: str = Field(min_length=1, max_length=200)
    segments: list[Segment] = Field(min_length=1, max_length=10000)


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
    project_style_path: str = Field(min_length=1, max_length=1024)
    general_style_path: str = Field(min_length=1, max_length=1024)


class ToolContext(Contract):
    business: Literal['patent', 'im', 'ict', 'life_science', 'finance', 'game'] | None = None
    tm_index: Identifier | None = None


class ChatRequest(Contract):
    request_id: UUID
    project_id: Identifier
    workspace_id: Identifier
    document_id: Identifier
    translation_task_id: Annotated[str, StringConstraints(pattern=r'^task_[a-f0-9]{32}$')] | None = None
    base_revision: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=20000)
    scope: Scope
    document: Document
    materials: Materials | None = None
    tool_context: ToolContext | None = None

    @model_validator(mode='after')
    def check_document(self):
        if not all(value.strip() for value in (self.message, self.base_revision, self.document.project_name)):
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


class Edit(Contract):
    segment_id: SegmentId
    target_text: str = Field(min_length=1)


class Decision(Contract):
    action: Literal['reply', 'revise', 'term_extraction', 'term_filtering', 'translate']
    reply: str = Field(min_length=1, max_length=20000)
    edits: list[Edit] = Field(default_factory=list, max_length=10000)

    @model_validator(mode='after')
    def check_edits(self):
        if not self.reply.strip() or (self.action == 'revise') != bool(self.edits):
            raise ValueError('需要有效的聊天回复，译后改稿需要句段修改。')
        return self


def read_request(data):
    try:
        return ChatRequest.model_validate(load_json(data))
    except (ValidationError, ValueError, RecursionError) as exc:
        field = exc.errors(include_input=False)[0]['loc'] if isinstance(exc, ValidationError) else ()
        label = '.'.join(map(str, field)) or '请求正文'
        raise JobError('INVALID_CHAT_INPUT', f'{label} 格式无效，请按 Chat 接口示例提交。', 422) from None


def read_decision(text):
    try:
        return Decision.model_validate(load_json(text))
    except (ValidationError, ValueError, RecursionError):
        raise JobError('INVALID_CHAT_RESULT', 'Codex 未返回符合约定的聊天结果。') from None


def translation_result(request, edits, *, check_protected=True):
    document = request.document.model_dump(mode='json')
    allowed = {row.segment_id for row in request.selected()}
    changes = {}
    for edit in edits:
        if edit.segment_id not in allowed or edit.segment_id in changes or not edit.target_text.strip():
            raise JobError('INVALID_CHAT_RESULT', '改稿含空译文、重复句段或超出了本轮选区。')
        changes[edit.segment_id] = edit.target_text
    changed = []
    for row in document['segments']:
        segment_id = row['segment_id']
        if segment_id not in changes or row['target_text'] == changes[segment_id]:
            continue
        if row.get('locked') is True:
            raise JobError('CHAT_ROW_LOCKED', '本轮改稿包含锁定的句段。', 409)
        candidate = changes[segment_id]
        # The translation checker expects normalized TB names; the accepted document stays untouched.
        terms = [{'source_text': t.get('source', t.get('source_text', '')),
                  'target_text': t.get('target', t.get('target_text', '')),
                  'enabled': t.get('enabled', True)} for t in row['tb_list']]
        if check_protected:
            checked = {**row, 'tb_list': terms}
            if any(not isinstance(t['target_text'], str) or not t['target_text'].strip()
                   for t in terms if t['enabled'] is not False):
                raise JobError('INVALID_CHAT_INPUT', f'句段 {segment_id} 的生效术语缺少目标译法。', 422)
            if not tm_terms_present(checked, candidate):
                raise JobError('CHAT_REQUIRED_TERM_MISSING', f'句段 {segment_id} 的改稿缺少生效术语的指定译法。')
            if tm_protected_error(checked, candidate):
                raise JobError('INVALID_CHAT_RESULT', '改稿未能保留原文的标签、占位符或技术数值。')
        row['target_text'] = candidate
        changed.append(segment_id)
    return {'type': 'translation', 'base_revision': request.base_revision,
            'changed_segment_ids': changed, 'data': document}


def order_for_translation(request):
    order = request.document.model_dump(mode='json')
    allowed = {row.segment_id for row in request.selected()}
    order['segments'] = [row for row in order['segments'] if row['segment_id'] in allowed]
    return order
