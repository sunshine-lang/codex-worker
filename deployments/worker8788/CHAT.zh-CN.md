# Worker 8788 Chat 联调

附件、项目文件版本和下载见 [Chat 文件对接](CHAT-FILES.zh-CN.md)。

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

提交回执和普通 GET 回包的顶层字段 `latest_activity` 是一行可直接展示的文字。Worker 在动作完成后覆盖它，例如核对了当前范围、读取了一页句段、取回了翻译结果或生成了完整文档。界面每次轮询替换同一行即可；相同动作可能连续出现，两次轮询之间也可能发生多个动作。旧任务没有记录时该字段为 `null`。失败详情看 `error`，完成后的回答和数据仍看 `reply` 和 `result`。文档生成表示 Worker 已生成回包，页面另行确认保存是否成功。

| 状态或结果 | 页面怎么用 |
| --- | --- |
| `queued` 或 `running` | 继续查同一个 Chat 任务。整单翻译一经受理，查询回包会带上 `translation_task_id`。 |
| `completed` | 在右侧显示 `reply`。纯问答的 `result` 为 `null`。 |
| `result.type = term_extraction` 或 `term_filtering` | `result.data.segments` 按 `segment_id` 给出每段的 `data`，其中保留该 Langflow 流程的业务结果。 |
| `result.type = translation` | `result.data` 是完整文档。先核对 `base_revision`，再按 `segment_id` 对照完整文档保存本轮发生变化的字段（例如译文、锁定状态或术语数据）。回包缺少 `locked` 时保留原状态。`changed_segment_ids` 只列出最终译文文字变化的行。 |
| `failed` | 显示 `error.message`，保留 `error.code` 和任务号供联调定位。 |

Chat 按本轮 `message` 的自然语言含义和 `scope` 处理当前 `document`，无需提交动作名、解锁授权标记或匹配固定句式。问答、解释和未改变数据的请求返回文字 `reply` 和 `result: null`。受支持的术语流程沿用上述结构化业务回包。

需要改数据时，同一轮可连续执行多个字段修改，包括解锁后改稿、修改术语参考和重新锁定。Worker 按句段 ID 在请求范围内应用修改，校验字段格式，以最终底稿的实际差异生成一个完整文档。同一字段多次修改以最后结果为准。只修改锁定状态时所有译文保持原样，`changed_segment_ids` 为 `[]`。页面收到完整文档后对照底稿版本，按本轮实际变更保存。

已有的术语提取、筛选、翻译流程和经校验的 100% TM 批处理可按指令调用。批量 TM 工具自带的术语及保护项检查仅用于该检查流程。一般字段修改由本轮指令决定，无需先通过该翻译流程。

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
