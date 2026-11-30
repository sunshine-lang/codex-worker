# 项目材料预处理 Worker

一次材料提交占用一个执行位。下游统一使用 `submit`，由 Worker 按业务标签分流。金融单直接从原始 Excel 或 Markdown 提取一份项目 Prompt，交付的材料列表为空。IM 依据同版整理稿生成 Prompt，专利按定稿流程处理，其他标签沿用通用流程并交付逐文件 Markdown。任务状态保存在材料服务自己的 SQLite 中。[金融输入、返回字段与回填方式](../../README.md#金融-excel-只交付-prompt)

支持 Markdown 配图的版本在就绪接口返回 `markdown_image_text: true`。随单路径配图由新版 Langflow 材料节点转发 `image_assets`。[输入约定与图片转写](../../README.md#markdown-图片转文字)

## 在现有 Windows Worker 服务器部署

在仓库的 `codex/materials-preprocess-worker` 分支，以管理员身份打开 PowerShell 7。安装器优先读取同机 8789 的现有运行配置，也支持仅安装 8788 的服务器。材料服务沿用该实例的 Codex 模型、登录和 Windows 服务账号，监听 TCP **8787**。安装器沿用原安装目录 `C:\CodexRemoteWorker-AppServer-8790` 和数据目录 `C:\CodexWorkerData-AppServer-8790`，升级时继续使用已有令牌和任务库。默认支持五笔提交并行，同名项目的不同提交各自拥有任务号、文件目录和会话。

可以为本分支单独签出一个目录。

~~~powershell
git clone --single-branch --branch codex/materials-preprocess-worker https://github.com/sunshine-lang/codex-worker.git codex-worker-materials
Set-Location codex-worker-materials
~~~

1. 安装 LibreOffice，以便转写旧版 Word 和渲染原件页图。标准安装位置会被自动识别，自定义位置可设置 `MATERIALS_SOFFICE` 指向 `soffice.com`。安装器使用 uv、系统 Python 启动器或现有 Python 的 pip 将附加依赖装到材料服务目录。
2. 执行以下命令。升级已运行的旧版时，等材料任务结束并停止旧材料实例后再安装。服务器上的 TCP 8787 需可用。安装器会把自己管理的已有 Windows 防火墙规则迁至 8787，沿用原放行来源。首次配置可用 `-LangflowAddress` 指定 Langflow 的实际出口 IP 或网段。若使用云安全组，允许该来源访问 8787。若使用反向代理，将材料请求转发至该端口。
3. 打开 Langflow 画布的第二个「项目材料 Worker」节点，在 **Worker 调用地址** 填写服务基址，在 **材料 Worker 令牌** 粘贴专用令牌并保存。线上画布预填开发服务器的 8787 地址。使用 HTTPS 代理时填写代理基址。地址、令牌留空时分别读取 Langflow 服务环境的 `MATERIALS_WORKER_URL`、`MATERIALS_WORKER_TOKEN`。

~~~powershell
.\packaging\materials\install.ps1 -Slots 5
.\packaging\materials\start.ps1
~~~

安装器仅在首次安装时生成专用令牌。部署人员可在服务器上将它复制到剪贴板，随后粘贴到 Langflow 的密钥输入框。

~~~powershell
$privateConfig = 'C:\CodexWorkerData-AppServer-8790\private\credentials.local.json'
(Get-Content -LiteralPath $privateConfig -Raw | ConvertFrom-Json).CODEX_WORKER_SERVICE_TOKEN | Set-Clipboard
~~~

安装器会将 `Worker8787.exe` 放在当前用户的 Windows 桌面。双击后会启动或接管已运行的材料服务。“刷新状态”读取带鉴权的 `GET /v1/ready?include_channels=true`，按通道列出空闲和运行状态；运行中的通道同时显示项目、当前动作、文件和已转写文档数。最小化或点击“隐藏到托盘”会保留服务，双击托盘图标或再次双击桌面 EXE 可打开窗口。点击窗口 × 或右击托盘选择“退出并停止服务”时，控制台会停止材料服务并退出。

`install.ps1 -BaseUrl` 可指定控制台显示和复制的调用地址，默认是本机地址。主机重启后可再次双击 EXE。排队任务会继续调度，已发布的结果可用原任务号找回，中断的在途任务显示 `interrupted`，需要重新处理时使用新提交键。首次真实模型验收可用下文的材料提交。运行日志位于材料数据目录的 `serve.stderr.log`。

## 更新 8787 以按内容读取附件

1. 在材料分支的检出目录运行 `git pull --ff-only origin codex/materials-preprocess-worker`。等待当前材料任务结束，停止 8787 后运行上面的安装和启动命令。安装器同时更新旧 Word 容器读取依赖 olefile。
2. 用材料令牌请求 `GET /v1/ready`，确认 `format_detection` 为 `content`，`document_types` 中包括 `csv` 和 `txt`。上游只需提供原文件名与内容，文件后缀不作为提交白名单。
3. 在原 Langflow 画布同步材料网关代码及聊天附件字段定义，保留原流程 ID、Worker 地址和令牌。网关读取已上传文件时继续核对路径所属用户或流程。[节点源码](../../integrations/materials/component.py) · [画布文件](../../integrations/materials/flow.json)
4. 可将六类原件放在同一笔 `documents` 中。任务完成后应收到一个 `translation_prompt` 和六项 `documents_markdown`。CSV 可按原记录和物理行号复核，TXT 应保留正文及空行。无法读取的附件会在任务状态中标明原文件名和原因。旧联调客户端如仍在本机限制附件后缀，可使用仓库调用脚本。[调用脚本](../../integrations/materials/call.py)

## Markdown 材料文件名与升级验收

专利新流程使用同一材料入口和端口。服务器在材料分支更新后，按照上方安装和启动步骤更新材料实例。请求 `GET /v1/ready` 应见 `patent_reading_prompt="patent-reading-prompt/1"`。Langflow 原有的 `submit/status/result` 即可调用。以 `business_tag="patent"` 提交参考原件，结果中的 `prompt_input.files[].sha256` 应逐项等于所取回材料 Markdown 的 UTF-8 字节指纹，`prompt_input.sha256` 应与状态中的 `reading_copy_sha256` 相同。

更新材料分支、运行安装和启动命令后，通过带材料令牌的 `GET /v1/ready` 确认 `markdown_filenames` 为 `true`。新任务先转写全部附件，含图的独立 Markdown 也准备好后才启动模型。任一附件转换失败时，状态保留失败原件名。

每项 `documents_markdown` 返回三个字段：`source_filename` 为上传原名，`markdown_filename` 为交付名，`markdown` 为正文。下游用返回的交付名保存或挂载，把 Prompt 与全部材料放在同一目录。例如 `说明.docx` 和 `说明.pdf` 返回 `01-说明.md`、`02-说明.md`。目录与正文里的本单材料链接均指向对应 Markdown，可在链接后保留原页码、工作表或行号。历史任务保持原文档和 Prompt，读取历史 JSON 的客户端应兼容缺少新增字段。[联调 Python 示例](../../integrations/materials/material_client.py)

## Langflow 与上游契约

流程是请求输入 → 项目材料 Worker → 任务响应。可移植的画布在 [flow.json](../../integrations/materials/flow.json)，节点源码在 [component.py](../../integrations/materials/component.py)。导入新实例后，在第二个节点配置地址与令牌。运行入口使用 `POST /api/v1/run/<flow_id>`，以聊天输入传入序列化的业务 JSON，输出组件是 `ChatOutput-Materials`。

以下为示例提交。将示意的 Base64 替换为文件内容。首版 `translation_requirements` 接受文字，可传空字符串。项目名是标识，`documents` 默认为空列表。文件按内容识别，每单附件原始字节合计上限为 256 MiB。更新后可在 `GET /v1/ready` 查看 `max_attachment_bytes_per_task`（268435456）。通过 Langflow 提交大单时，同步本分支的「项目材料 Worker」节点代码及下游使用的 `material_client.py`。

~~~json
{
  "operation": "submit",
  "submission_key": "bc9f05dd-d73c-416c-8a7c-cdb024083ce4",
  "project_name": "设备手册",
  "business_tag": "im",
  "source_language": "en",
  "target_language": "zh-CN",
  "translation_requirements": "面向现场工程师",
  "documents": [
    {"source_filename": "客户指南.docx", "content_base64": "<文件的Base64>"}
  ]
}
~~~

Langflow 也可接收当前调用者已上传的文件，在附件对象里以 `file_path` 替代 `content_base64`，并用 `source_filename` 保留原名。聊天附件和业务 JSON 附件选择一种传递方式。直连 Worker 时使用文件名和 Base64 内容。

| 操作 | 用户请求 | Worker HTTP | 成功结果 |
|---|---|---|---|
| 提交 | 上述 JSON | `POST /v1/material-tasks` | HTTP 202，取得 `task_id` 和 `submission_key`。同键同内容复用原任务，同键改内容返回 409。 |
| 查询 | `{"operation":"status","task_id":"mat_…"}` | `GET /v1/material-tasks/{task_id}` | 排队、执行、完成或失败状态，同时返回阶段、当前文件、文档完成数、最近动作与更新时间。 |
| 取回 | `{"operation":"result","task_id":"mat_…"}` | `GET /v1/material-tasks/{task_id}/result` | 按提交时的业务标签验收。金融只返回非空 `translation_prompt` 和 `documents_markdown: []`。其余五类业务按输入顺序返回材料，元素含 `source_filename`、`markdown_filename` 和 `markdown`。[完整的章节顺序及示例](../../README.md#快速试用) |

Worker 请求使用 `Authorization: Bearer <专用令牌>`。运行 Langflow 时要读取任务响应 JSON 的 `error.code`，Langflow 外层的 HTTP 200 只表示画布完成了本次调用。上传已接收但网络断开时，用相同提交键和同一组原件重试。已获得任务号则直接查询。提供了附件但解析失败时，状态中会给出失败文件和错误，结果接口不会当作空附件交付。

## 首次验收

调用脚本使用 Python 标准库。先在本地设置 `MATERIALS_FLOW_URL` 为完整的 Langflow 运行入口；`LANGFLOW_API_KEY` 未设置时，脚本会隐藏输入。附件路径换成实际项目原件路径。

~~~powershell
python integrations/materials/call.py submit --project-name 西门子 --business-tag im --source-language en --target-language zh-CN --requirements "设备手册" --document "EC通用准则.doc" --document "西门子指南.docx"
python integrations/materials/call.py status <返回的任务号>
python integrations/materials/call.py result <返回的任务号> --output result.json --save-markdown
~~~

检查两份 Markdown 是否对应原文件、术语表的行列和例外是否保留。对 IM 示例，核对原图位置的图号和文字说明，再查看 Prompt 是否正确引用了相应的客户修订。再用新提交键去掉客户指南重跑，核对客户专属要求是否随材料变化。单独验证零附件时，预期得到该业务标签和语向的 Prompt 以及空文档数组。
