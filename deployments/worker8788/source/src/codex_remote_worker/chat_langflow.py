"""Calls to the three existing Langflow workflows from the Worker host."""
from __future__ import annotations

import asyncio
import re
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID, uuid4

from .chat_contract import Edit, order_for_translation, translation_result
from .common import JobError, canonical
from .json_delivery import load_json


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Langflow:
    def __init__(self, settings):
        self.options = settings.chat_langflow
        self.api_key = settings.chat_langflow_api_key
        self.limit = settings.max_upload_bytes + 2 * settings.max_output_bytes
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def _require(self):
        if not self.options or not self.api_key or not self.api_key.get_secret_value():
            raise JobError('CHAT_TOOL_NOT_CONFIGURED', '该 Worker 尚未配置 Chat 的 Langflow 连接。', 503)

    def _json(self, path, body=None):
        self._require()
        request = Request(str(self.options.base_url).rstrip('/') + path,
                          data=canonical(body) if body is not None else None,
                          headers={'x-api-key': self.api_key.get_secret_value(), 'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=120) as response:
                data = response.read(self.limit + 1)
        except (URLError, OSError, TimeoutError):
            raise JobError('LANGFLOW_REQUEST_FAILED', 'Langflow 请求失败，请在 Worker 端核对流程配置和状态。', 502) from None
        if len(data) > self.limit:
            raise JobError('LANGFLOW_RESULT_INVALID', 'Langflow 回包超过大小限制。', 502)
        return data

    async def _run(self, flow_id, output, value, *, input_component=None, tweaks=None):
        text = canonical(value).decode('utf-8')
        settings = {output: {'should_store_message': False}, **(tweaks or {})}
        if output in ('ChatOutput-MVPResult', 'ChatOutput-MVPStatus'):
            settings['ChatInput-MVPInput'] = {'should_store_message': False}
        path = '/api/v1/run/'
        if input_component:
            path += 'advanced/'
            body = {'inputs': [{'components': [input_component], 'type': 'chat', 'input_value': text}],
                    'outputs': [output], 'stream': False, 'tweaks': {output: {'should_store_message': False}}}
        else:
            body = {'input_type': 'chat', 'output_type': 'chat', 'output_component': output,
                    'session_id': str(uuid4()), 'input_value': text, 'tweaks': settings}
        raw = await asyncio.to_thread(self._json, path + str(flow_id), body)
        try:
            outer = load_json(raw)
            nodes = [node for group in outer['outputs'] for node in group['outputs'] if node.get('component_id') == output]
            if len(nodes) != 1:
                raise ValueError('Output missing or ambiguous')
            message = nodes[0]['results']['message']
            result = load_json(message.get('text') or message['data']['text'])
            if not isinstance(result, dict):
                raise ValueError('Expected a business object')
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise JobError('LANGFLOW_RESULT_INVALID', 'Langflow 未返回约定的业务结果。', 502) from None
        return result

    async def terms(self, action, request):
        self._require()
        tool = getattr(self.options, action)
        field = 'business' if action == 'term_extraction' else 'tm_index'
        value = getattr(request.tool_context, field, None)
        if not tool:
            raise JobError('CHAT_TOOL_NOT_CONFIGURED', '此术语流程尚未配置。', 503)
        if not value:
            raise JobError('INVALID_CHAT_INPUT', f'术语流程需要 tool_context.{field}。', 422)
        results = []
        for row in request.selected():
            payload = {'source_language': row.source_language, 'target_language': row.target_language,
                       'source_text': row.source_text, field: value}
            if action == 'term_extraction':
                payload['target_text'] = row.target_text
            else:
                payload['tb_list'] = [{'source_text': t.get('source', t.get('source_text')),
                                       'target_text': t.get('target', t.get('target_text'))} for t in row.tb_list]
                if any(not isinstance(v, str) or not v.strip() for t in payload['tb_list'] for v in t.values()):
                    raise JobError('INVALID_CHAT_INPUT', '术语筛选需要完整的候选术语对。', 422)
            result = await self._run(tool.flow_id, tool.output_component, payload, input_component=tool.input_component)
            if action == 'term_extraction':
                terms = result.get('terms')
                valid = isinstance(terms, list) and result.get('has_terms') is bool(terms)
            else:
                effective, ineffective = result.get('effective_terms'), result.get('ineffective_terms')
                valid = (result.get('status') == 'success' and isinstance(effective, list)
                         and isinstance(ineffective, list) and len(effective) + len(ineffective) == len(payload['tb_list']))
            if not valid or result.get('status') == 'error':
                raise JobError('LANGFLOW_RESULT_INVALID', '术语流程未返回有效的处理结果。', 502)
            results.append({'segment_id': row.segment_id, 'data': result})
        return {'type': action, 'data': {'segments': results}}

    async def submit_translation(self, request, submission_key):
        self._require()
        flow = self.options.translation_flow_id
        if not flow:
            raise JobError('CHAT_TOOL_NOT_CONFIGURED', '尚未配置 MVP-v2 翻译流程。', 503)
        fields = {'submission_key': submission_key}
        if request.materials:
            fields.update(project_style=request.materials.project_style_path,
                          general_style=request.materials.general_style_path)
        receipt = await self._run(flow, 'ChatOutput-MVPResult', order_for_translation(request),
                                  tweaks={'CustomComponent-MVPInputs': fields})
        task_id = receipt.get('task_id')
        if (not isinstance(task_id, str) or not re.fullmatch(r'task_[a-f0-9]{32}', task_id)
                or receipt.get('status') not in ('queued', 'running', 'completed')):
            raise JobError('LANGFLOW_RESULT_INVALID', '翻译流程未返回有效的受理回执。', 502)
        return task_id

    async def translation(self, task_id, request):
        flow = self.options.translation_flow_id
        while True:
            status = await self._run(flow, 'ChatOutput-MVPStatus', {'operation': 'status', 'task_id': task_id})
            if status.get('task_id') != task_id:
                raise JobError('LANGFLOW_RESULT_INVALID', '翻译状态与受理任务不一致。', 502)
            if status.get('status') == 'completed' and status.get('result_available') is True:
                break
            if status.get('status') not in ('queued', 'running', 'stopping'):
                raise JobError('TRANSLATION_FAILED', '翻译任务未成功交付，按原 task_id 查看详情。', 502)
            await asyncio.sleep(5)
        final = await self._run(flow, 'ChatOutput-MVPStatus', {'operation': 'result', 'task_id': task_id})
        result = final.get('result')
        source = order_for_translation(request)
        if (final.get('task_id') != task_id or final.get('status') != 'completed'
                or final.get('worker_input_verified') is not True or final.get('worker_result_hash_verified') is not True
                or not isinstance(result, dict) or not isinstance(result.get('segments'), list)
                or {**result, 'segments': source['segments']} != source
                or len(result['segments']) != len(source['segments'])):
            raise JobError('LANGFLOW_RESULT_INVALID', '翻译定稿未通过校验或与原订单不一致。', 502)
        edits = []
        for original, translated in zip(source['segments'], result['segments'], strict=True):
            if (not isinstance(translated, dict) or not isinstance(translated.get('target_text'), str)
                    or not translated['target_text'].strip()
                    or {**translated, 'target_text': original['target_text']} != original):
                raise JobError('LANGFLOW_RESULT_INVALID', '翻译定稿的句段匹配或译文内容无效。', 502)
            edits.append(Edit(segment_id=translated['segment_id'], target_text=translated['target_text']))
        return translation_result(request, edits, check_protected=False)

    async def guides(self, materials):
        paths = {'project_style': materials.project_style_path, 'general_style': materials.general_style_path}
        try:
            files = load_json(await asyncio.to_thread(self._json, '/api/v2/files/'))
            if isinstance(files, dict):
                files = files.get('files', files.get('items', []))
            by_path = {item['path']: str(item['id']) for item in files}
            guides = {}
            for role, path in paths.items():
                identifier = str(UUID(by_path[path]))
                raw = await asyncio.to_thread(self._json, '/api/v2/files/' + identifier)
                if not raw or len(raw) > 1024**2:
                    raise ValueError('Guide exceeds the Chat size limit')
                guides[role] = raw.decode('utf-8-sig')
            return guides
        except (ValueError, TypeError, KeyError, RecursionError):
            raise JobError('CHAT_MATERIALS_INVALID', '本轮指南路径不存在，或上传的指南不是可读的 Markdown。', 422) from None
