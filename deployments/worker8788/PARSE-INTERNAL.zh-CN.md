# 8787 内部文件解析

仅供本机 8788 服务调用。两个服务各自数据根目录的 `private/chat-parser.key` 保存相同的高熵内部密钥，文件继承私有凭据目录的访问权限。仅接受回环连接及独立的 Bearer 密钥。

- `POST /internal/v1/parse?filename=…`：UTF-8 URL 编码文件名，原始文件字节作为正文；`Idempotency-Key` 为 UUID。首次返回 HTTP 202 和 `task_id`，同键同文件重放返回原接单号。
- `GET /internal/v1/parse/{task_id}`：进行中返回 `status`；失败返回 `status` 和 `error`；完成返回 `task_id`、`filename`、`source_sha256`、`markdown`、可选页数和需视觉核查的页号。

解析任务复用材料服务的持久化队列、执行槽、转换器和停止维护机制。该入口不生成翻译 Prompt，不运行材料 Agent。TransFlow 使用 8788 的项目文件接口。
