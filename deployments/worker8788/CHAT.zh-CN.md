# Worker 8788 Chat 联调

Transflow 后端提交一条消息，Worker 返回聊天任务号。页面按号查询，完成后在右侧显示回复。有改稿时，回包带完整的新版译文 JSON 和变更句段，Transflow 核对底稿版本后走现有保存方式。

## 启动与鉴权

使用本分支的 `deployments/worker8788/source/src/codex_remote_worker/` 和 8788 现有 App Server 启动方式。运行配置使用 `port=8788` 和 `continuous_project_session=true`。两个 Chat 接口沿用 Worker 的 Bearer 鉴权，由 Transflow 后端保管服务令牌和校验用户对当前项目的权限。

带原翻译任务号的 Chat 使用 8788 已保存的项目工作目录和 Codex 会话。Worker 验证项目关联，按用户当前保存的文档读原文、译文和资料。本工作区尚无翻译记录时可以发起首翻，翻译受理后会保存它的任务号。

## 提交消息

```http
POST /v1/chat
Authorization: Bearer <WORKER_SERVICE_TOKEN>
Content-Type: application/json
```

下面是一条选中第 12 段的反馈。用真实任务号和当前保存的文档替换示例数据，`document.project_name` 沿用原翻译请求的项目名。

```json
{
  "request_id": "b519c0d1-7fe9-4da5-b75b-e7c152cf12a7",
  "project_id": "project_demo",
  "workspace_id": "ws_demo",
  "document_id": "doc_demo",
  "translation_task_id": "task_1234567890abcdef1234567890abcdef",
  "base_revision": "rev_7",
  "message": "把选中的句子改得简洁一点。",
  "scope": {"type": "segments", "segment_ids": ["12"]},
  "document": {
    "project_name": "transflow_demo_ws_demo",
    "segments": [
      {
        "segment_id": "12",
        "source_language": "en",
        "target_language": "zh",
        "source_text": "Open the settings to change the startup options.",
        "target_text": "打开设置，即可修改启动选项。",
        "context": null,
        "tb_list": [],
        "tm_list": []
      }
    ]
  }
}
```

- 每条新消息生成一个 UUID。超时重试沿用原 `request_id` 和请求内容。已有任务返回原聊天任务号。
- 整篇操作传 `"scope": {"type": "document"}`。文档里的句段 ID 要唯一。
- 首翻前可以省略 `translation_task_id`。已有翻译的工作区在首次 Chat 时提供它，后续可以沿用已保存的工作区关联。
- 术语提取用 `tool_context.business`，例如 `im`。术语筛选用 `tool_context.tm_index`，候选术语来自各段的 `tb_list`。
- 本轮随单使用两份 Markdown 时，`materials.project_style_path` 和 `materials.general_style_path` 取自 Langflow 文件上传回包。

新任务返回 HTTP 202，正文包含 `chat_run_id` 和 `status: queued`。相同请求已到终态时返回原结果和 HTTP 200。

## 查询和回填

```http
GET /v1/chat/{chat_run_id}
Authorization: Bearer <WORKER_SERVICE_TOKEN>
```

| 状态或结果 | 页面怎么用 |
| --- | --- |
| `queued` 或 `running` | 继续查同一个 Chat 任务。整单翻译一经受理，查询回包会带上 `translation_task_id`。 |
| `completed` | 在右侧显示 `reply`。纯问答的 `result` 为 `null`。 |
| `result.type = term_extraction` 或 `term_filtering` | `result.data.segments` 按 `segment_id` 给出每段的 `data`，其中保留该 Langflow 流程的业务结果。 |
| `result.type = translation` | `result.data` 是完整文档。先核对 `base_revision`，再按 `segment_id` 比较每行的 `target_text` 和 `locked`，同一次保存。回包中缺少 `locked` 时保留当前锁定状态。`changed_segment_ids` 仍只列出译文变化的行，只有锁定变化的行也要回填。 |
| `failed` | 显示 `error.message`，保留 `error.code` 和任务号供联调定位。 |

用户要求替换 100% TM 并锁定时，Worker 在请求选区内按生效候选和语言对检查，逐字复制唯一一致的目标译文。强制术语与原文保护项校验通过后，该段在返回文档中为 `locked: true`。译文原已匹配时可以只锁定。冲突、校验失败及原已锁定的行保留原状。普通改稿仅在用户要求时设置锁定。页面从完整文档读取状态，`reply` 用于展示文字，无需解析锁定段号。

明确解锁时，使用现有的 `message` 和 `scope`。整篇可发送“解锁全部句段”或“再帮我把锁定的内容全部都打开吧”；选段使用 `scope.type=segments` 并提供 `segment_ids`，发送“解锁选中句段”。Worker 在本轮范围内只把已有的 `locked: true` 设为 `false`。返回完整文档和原 `base_revision`，译文不变，`changed_segment_ids` 为空数组。没有锁定时也可安全重试。涉及锁定的问答、否定或不明确的请求不会触发解锁。

## Langflow 和项目 Skill 配置

在 8788 的 Worker JSON 配置中添加 `chat_langflow`。联调时填三个按钮实际使用的 Flow 和输出组件。术语流程有 `input_component` 时按 Advanced 请求组装，统一翻译流程沿用已验收的基础运行入口。

```json
{
  "chat_langflow": {
    "base_url": "http://langflow.example",
    "term_extraction": {
      "flow_id": "5cf1774e-abf0-4cc8-9dcd-45378bb4d022",
      "input_component": "ChatInput-uz07u",
      "output_component": "ChatOutput-id1Yq"
    },
    "term_filtering": {
      "flow_id": "392dd7e8-19cd-4680-8aee-44abd49371b8",
      "output_component": "ChatOutput-x8tN6"
    },
    "translation_flow_id": "0da8b7c3-dc59-4df7-85cc-5f37cc84158b"
  }
}
```

Worker 的 Langflow 密钥从服务运行环境或现有私有凭据文件的 `CODEX_WORKER_CHAT_LANGFLOW_API_KEY` 读取。问答和使用原任务资料的译后改稿可直接走 Codex。术语处理、整单翻译和读取本轮新上传的指南使用上面的 Langflow 连接。

项目 Skill 可先在服务端登记在数据目录的 `project-skills/<project_id 的 UTF-8 SHA-256>/<skill-name>/`。在这个目录写入 `active.json`，如 `{"version": 1}`，将说明放在 `1/SKILL.md`，参考资料放在同版本的 `references/`。Chat 在每轮只读本项目选中的版本。Skill 上传接口留到后续独立接入。

当前 App Server 的续接请求沿用原项目工具配置。Codex 给出本轮要执行的操作，Worker 释放会话执行位后再调用 Langflow，已有翻译的队列可以继续运行。
