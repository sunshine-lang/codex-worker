"""The Transflow Chat request and its structured results."""
from __future__ import annotations

from collections import Counter
import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, ValidationError, model_serializer, model_validator

from .common import JobError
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

    def requests_scope_unlock(self):
        """A model decision alone cannot authorize removing a lock."""
        user_text = self.message.partition('\n\n【TransFlow 检查回执】')[0].strip()
        text = ' '.join(user_text.casefold().split()).rstrip('。.!！').strip()
        selected = self.scope.type == 'segments'
        zh_scope = r'(?:选中|选定|所选|这些|当前选区)' if selected else r'(?:全文|整篇|整份|整个|当前文档|本篇|本)'
        zh_target = (rf'(?:(?:{zh_scope})(?:文档)?(?:中|内)?的?)?(?:(?:所有|全部)的?)?'
                     r'(?:已(?:经)?锁定的?|锁定的)?(?:内容|句段|段落|译文|行|段)?')
        if selected and len(self.scope.segment_ids) == 1 and self.scope.segment_ids[0].isascii() and self.scope.segment_ids[0].isdigit():
            zh_target = rf'(?:{zh_target}|第\s*{self.scope.segment_ids[0]}\s*(?:段|行))'
        zh_verb = r'(?:解锁|解除锁定|取消锁定)'
        quantifier = r'(?:全部都|全都|全部|都)?'
        zh_command = (rf'(?:请)?(?:再)?(?:帮我)?(?:把|将)?'
                      rf'(?:{zh_verb}{zh_target}|{zh_target}{quantifier}{zh_verb}|'
                      rf'(?:取消|解除|去掉){zh_target}的锁定|'
                      rf'(?:{zh_scope}的?)?(?:(?:全部|所有)的?)?(?:已(?:经)?)?锁定的'
                      rf'(?:内容|句段|段落|译文|行|段){quantifier}打开)(?:吧|一下)?')
        en_scope = r'(?:selected|these)' if selected else r'(?:in (?:this|the) document)'
        en_noun = r'(?:rows?|segments?|paragraphs?|translations?)'
        if selected:
            en_target = rf'(?:(?:the )?{en_scope} (?:locked )?{en_noun}|(?:locked )?{en_noun})'
        else:
            en_target = rf'(?:locked )?{en_noun}(?: {en_scope})?'
        en_command = rf'(?:please )?unlock(?: (?:all(?: the)? |the )?{en_target}| all)?'
        return bool(re.fullmatch(zh_command, text) or re.fullmatch(en_command, text))


class Edit(Contract):
    segment_id: SegmentId
    target_text: str | None = Field(default=None, min_length=1)
    locked: StrictBool = False

    @model_validator(mode='after')
    def has_change(self):
        if self.target_text is not None and not self.target_text.strip():
            raise ValueError('改稿译文不能为空白。')
        if self.target_text is None and not self.locked:
            raise ValueError('每项修改需要译文或锁定操作。')
        return self


class Decision(Contract):
    action: Literal['reply', 'revise', 'apply_exact_tm_and_lock', 'unlock_scope', 'term_extraction', 'term_filtering', 'translate']
    reply: str = Field(min_length=1, max_length=20000)
    edits: list[Edit] = Field(default_factory=list, max_length=10000)

    @model_validator(mode='after')
    def check_edits(self):
        if not self.reply.strip() or (self.action == 'revise') != bool(self.edits):
            raise ValueError('需要有效的聊天回复，译后改稿需要句段修改。')
        if self.reply.lstrip().startswith('{'):
            try:
                receipt = load_json(self.reply)
            except (ValueError, RecursionError):
                receipt = None
            if isinstance(receipt, dict) and receipt.get('action') == 'lock_passed':
                raise ValueError('锁定状态应随文档返回。')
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


def draft_result(request):
    return {'type': 'translation', 'base_revision': request.base_revision,
            'changed_segment_ids': [], 'data': request.document.model_dump(mode='json')}


def unlock_scope_result(request):
    if not request.requests_scope_unlock():
        return None, '请确认要解锁的范围：整篇可发送“解锁全部句段”；部分句段请先选中，再发送“解锁选中句段”。'
    result = draft_result(request)
    selected = {row.segment_id for row in request.selected()}
    count = 0
    for row in result['data']['segments']:
        if row['segment_id'] in selected and row.get('locked') is True:
            row['locked'] = False
            count += 1
    return result, f'已在返回文档中解锁 {count} 个句段，译文保持原样。'


def update_segment(row, target, *, lock, check_protected=True):
    text_changed = target != row['target_text']
    if not text_changed and (not lock or row.get('locked') is True):
        return False
    if row.get('locked') is True:
        raise JobError('CHAT_ROW_LOCKED', '本轮改稿包含锁定的句段。', 409)
    if not target.strip():
        raise JobError('INVALID_CHAT_RESULT', '空译文不能保存或锁定。')
    if check_protected:
        terms = [{'target_text': t.get('target', t.get('target_text')), 'enabled': t.get('enabled', True)}
                 for t in row['tb_list']]
        checked = {**row, 'tb_list': terms}
        if any(not isinstance(t['target_text'], str) or not t['target_text'].strip()
               for t in terms if t['enabled'] is not False):
            raise JobError('INVALID_CHAT_INPUT', f"句段 {row['segment_id']} 的生效术语缺少目标译法。", 422)
        if not tm_terms_present(checked, target):
            raise JobError('CHAT_REQUIRED_TERM_MISSING', f"句段 {row['segment_id']} 缺少生效术语的指定译法。")
        if tm_protected_error(checked, target):
            raise JobError('INVALID_CHAT_RESULT', '译文未能保留原文的标签、占位符或技术数值。')
    row['target_text'] = target
    if lock:
        row['locked'] = True
    return text_changed


def translation_result(request, edits, *, check_protected=True):
    result = draft_result(request)
    allowed = {row.segment_id for row in request.selected()}
    changes = {}
    for edit in edits:
        if edit.segment_id not in allowed or edit.segment_id in changes:
            raise JobError('INVALID_CHAT_RESULT', '改稿含重复句段或超出了本轮选区。')
        changes[edit.segment_id] = edit
    for row in result['data']['segments']:
        segment_id = row['segment_id']
        edit = changes.get(segment_id)
        if edit is None:
            continue
        target = row['target_text'] if edit.target_text is None else edit.target_text
        if update_segment(row, target, lock=edit.locked, check_protected=check_protected):
            result['changed_segment_ids'].append(segment_id)
    return result


def apply_exact_tm_and_lock(request):
    result = draft_result(request)
    allowed = {row.segment_id for row in request.selected()}
    counts = Counter()
    for row in result['data']['segments']:
        if row['segment_id'] not in allowed or row.get('locked') is True:
            continue
        targets = [ref.get('target', ref.get('target_text')) for ref in row['tm_list']
                   if ref.get('enabled') is not False and ref.get('match_rate') == 100
                   and same_reference_languages(row, ref)]
        if not targets:
            continue
        if any(not isinstance(t, str) or not t.strip() for t in targets) or len(set(targets)) != 1:
            counts['候选有冲突或无有效译文'] += 1
            continue
        try:
            changed = update_segment(row, targets[0], lock=True)
        except JobError as exc:
            counts[{'CHAT_REQUIRED_TERM_MISSING': '缺少强制术语', 'INVALID_CHAT_INPUT': '术语数据不完整',
                    'INVALID_CHAT_RESULT': '原文保护项校验未通过'}[exc.code]] += 1
            continue
        if changed:
            result['changed_segment_ids'].append(row['segment_id'])
        counts['新增锁定'] += 1
    reply = f"已在返回文档中修改 {len(result['changed_segment_ids'])} 段译文，新增锁定 {counts.pop('新增锁定', 0)} 段。"
    if counts:
        reply += '保持原状：' + '；'.join(f'{reason} {n} 段' for reason, n in counts.items()) + '。'
    return result, reply


def order_for_translation(request):
    order = request.document.model_dump(mode='json')
    allowed = {row.segment_id for row in request.selected()}
    order['segments'] = [row for row in order['segments'] if row['segment_id'] in allowed]
    return order
