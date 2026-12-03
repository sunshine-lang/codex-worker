# TransFlow 右侧 Chat 文件对接

TransFlow 后端沿用 8788 的基础地址与 Worker Bearer Token。后端从当前用户的真实项目权限确定 `project_id`、`workspace_id`，对上传、消息、文件列表和下载分别校验权限。浏览器由 TransFlow 自己的后端代理下载。8787 的调用和凭据只在服务器内部使用。

## 上传与发送

1. 选择文件后调用 `POST /v1/chat/files?project_id=…&workspace_id=…&filename=…`。查询参数按 UTF-8 URL 编码。请求头包含 `Authorization: Bearer …`、`Content-Type: application/octet-stream` 和 UUID 格式的 `Idempotency-Key`，正文直接发送原文件字节。HTTP 201 返回 `file_id` 等元数据；同一上传键和相同名称、内容会取回原文件，不同内容返回 409。
2. 在原有 `POST /v1/chat` JSON 中加 `"attachments":["file_…"]`，一次最多 64 个引用。文件已经在本机项目内时，可省略此字段，用文件名或版本指明底稿。重试同一条 Chat 保持整份请求和 `request_id`；发新消息用新的 UUID。
3. 原有文档问答、改稿保持原格式。仅处理文件、没有打开的译稿时，可使用下面的简化请求。将占位符换成真实值。关联已有翻译单时使用原项目名，首次关联需带已完成的 `translation_task_id`，以便读取已保存的订单材料。

```json
{
  "request_id": "b75ad3fe-66df-48d0-85c9-eaaaea24f027",
  "project_id": "p_demo",
  "workspace_id": "ws_demo",
  "project_name": "示例项目",
  "message": "请保留表头，把 Terms 表中完全重复的数据行去掉，保留首次出现顺序，返回 Excel。",
  "attachments": ["file_0123456789abcdef0123456789abcdef"]
}
```

上传支持 UTF-8 Markdown、TXT、CSV、JSON，以及 XLSX、DOC、DOCX、PDF。单文件受 8788 的 `max_file_bytes` 限制（默认 32 MiB）。文本与 XLSX 在本机读取；PDF、Word 由 8787 生成文本阅读稿。当前 Chat PDF 测试及交付针对文字层内容，纯扫描页需要先进行 OCR。文件会话使用单独的执行目录和临时 Codex 会话，通过受控文件读取及输出工具处理材料。

## 查询与下载

继续用 `GET /v1/chat/{chat_run_id}`；轮询频率、状态、`latest_activity`、`reply` 及原文档 `result` 约定不变。任务完成时独立检查 `artifacts` 数组：纯文件交付可以同时有 `result: null` 和非空的 `artifacts`；有译稿改动时可以同时回填文档、展示文件。普通历史回包可以没有 `artifacts`。

每个交付物包括 `file_id`、`filename`、`content_type`、`size`（字节）、`sha256`、`logical_id`、`version`、`parent_file_id`、`role`、`source_task_id`、`run_id` 和 `download_path`。将基础地址拼上返回的相对 `download_path`，由后端用同一 Bearer 鉴权 GET 获取二进制；可用 `X-Content-SHA256` 校验。勿将 Token 拼入链接。

- `GET /v1/chat/files?project_id=…&workspace_id=…` 返回本工作区各份文件的最新版本。
- 加 `&logical_id=file_…` 可列出该文件从新到旧的各个版本；版本的 `file_id` 可单独下载。
- `FILE_NOT_FOUND` 表示当前工作区没有该文件；`FILE_VERSION_CONFLICT` 表示底稿已经有更新版本，刷新后重提。任务失败时不会登记半套交付文件。原件与历史版本保留。

## 本期文件处理边界

Codex 可以生成或修改 Markdown、TXT、CSV、JSON，以及普通 XLSX 数据表。Excel 支持按整行或指定列去重、选定单元格更新，以及从表格数据创建新工作簿。去重保留首次出现顺序和表头。对有公式、合并或复杂版式且无法可靠移动行的工作簿，返回明确错误；Word/PDF 作为参考输入。表格有效区域上限为 500,000 个单元格。

原翻译单清单内的本机文件按任务号和原件哈希引入，后续 Chat 可直接按文件名继续修改。新版本记录底稿、来源订单和生成它的 Chat。Prompt 输出标为 `prompt_draft`；Chat 文件版本保存在 8788 数据目录的 SQLite 文件表。下载新版不会修改原订单输入，也不会切换后续翻译订单的生效 Prompt。
