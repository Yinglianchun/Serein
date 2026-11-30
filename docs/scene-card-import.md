# 把已有手写卡批量导入为 Scene

已有卡片正文和聊天原话时，可用脚本逐张调用公开版 MCP 工具 `write_scene`。把卡片正文放在 `content`，把它引用的每条原话放在同一次请求的 `evidence_refs`。两条消息可以相隔几十轮，也可以来自不同会话。卡片和这些来源一起保存，无需先导入整段聊天、生成 Event 或请模型重写卡片。没有保留原话的卡片也可以单独导入。

## 先试一张

下载[可直接发送的 JSON 样例](../examples/scene-write.json)。这张卡引用了上陶艺课和取杯子当天的两句话。两段会话里的消息恰好都叫 `17`，各自的 `session_id` 能区分它们。样例会写入一张演示卡；要直接迁移自己的第一张，可以先替换其中的正文和来源。

在能访问实例的机器上，用部署时的 **MCP 地址**和 **Gateway Key** 调用。实例须允许写入，工具白名单须允许 `write_scene`。默认本机网关的 MCP 地址为 `http://127.0.0.1:18217/serein/mcp`。在 PowerShell 中，将 `SEREIN_GATEWAY_KEY` 环境变量设为自己的 Key 后，从仓库根目录运行：

```powershell
$mcpUrl = 'http://127.0.0.1:18217/serein/mcp'
$headers = @{
    Authorization = "Bearer $env:SEREIN_GATEWAY_KEY"
    Accept = 'application/json, text/event-stream'
}
$reply = Invoke-RestMethod -Method Post -Uri $mcpUrl -Headers $headers -ContentType 'application/json; charset=utf-8' -InFile './examples/scene-write.json'
if ($reply.error) { throw $reply.error.message }
if ($reply.result.isError) { throw $reply.result.content[0].text }
$reply.result.content[0].text
```

成功回执的文本里有三项：`[scene_id:…]` 是新卡 ID，`[evidence_status:bound]` 表示已绑定，样例会返回 `[evidence_bound_count:2]`。用自己的 MCP 客户端调用时，选择 `write_scene`，只传样例里的 `params.arguments` 对象。

## 转换旧卡时怎么填

下表是 `write_scene` 的导入字段。一张只有正文和线索的卡，参数可以简化为 `{"content":"第一次烧好的杯子，杯底有我刻的小叶子。","cues":["杯底的小叶子"]}`。

| 卡片字段 | 格式与含义 |
| --- | --- |
| `content` | 必填，非空字符串。填已有卡片正文，保留原有分段。 |
| `cues` | 必填，推荐传字符串数组，1–8 条，每条最多 80 字符。可用旧卡里能让你想起这件事的短语。 |
| `title`、`date`、`domain` | 可选。标题省略时取正文前 40 个字符。日期用 `YYYY-MM-DD`。主域可填实例中已有的域 key，省略时为 `general`。 |
| `evidence_refs` | 可选，每条来源一个对象。省略或传 `[]` 会保存为未绑定；这次写入只绑定明确传入的原话。 |
| `favorite` | 可选，布尔值。若需同时收藏，实例须开启收藏功能。 |

每条 `evidence_refs` 按下面的字段转换：

| 原话字段 | 怎么填 |
| --- | --- |
| `source_system` | 必填。旧聊天来源的稳定名称，同一来源沿用同一个值。 |
| `session_id` 或 `thread_id` | 至少填一个。填这条消息实际所属的会话或线程；两者都有时优先使用 `session_id` 定位。 |
| `message_id` | 必填。消息在原会话里的稳定标识，推荐用字符串以保留前导零。 |
| `role`、`created_at` | 必填。填原发言角色（如 `user`、`assistant`）和原消息时间，推荐带时区的 ISO 8601 字符串。 |
| `content` | 传非空的原话文本，保留空格、标点和换行。外层 `content` 是手写卡，内层 `content` 是逐字引文。只传消息 ID 无法读回原话。 |
| `binding_method` | 必填。本次按旧卡明确记录的引用绑定，可填 `manual_import`。 |
| `evidence_kind` | 可选。主要依据用 `primary`（默认），补充依据用 `supporting`，相邻上下文用 `adjacent_context`。 |
| `content_sha256` | 可省略，服务端会按原话的 UTF-8 字节计算。如果携带旧校验值，须与所传文本完全一致。 |

同一段会话中跳着引用第 3、19、42 条消息，就传三个对象，保留各自的消息 ID。跨会话时再换成各自的会话 ID。后端保存的是你提供的文本和来源信息；只有转述、无法确认出处的内容可以留在卡片正文里，省略对应的引用。

## 核对后再跑整批

1. 先将一张卡的回执记成「旧卡 ID → `scene_id`」。用同一 MCP 地址调用 `read_memory` 核对正文和原话。沿用样例的请求外层，将 `params` 替换为下方对象，把占位符换成回执里的实际 ID。样例应读到 `bound_sources: 2` 和两段逐字引文。
2. 转换脚本遍历旧卡，每张发一次 `write_scene`，收到成功回执就保存映射，续跑时跳过已经记录的卡。JSON-RPC 的 `id` 只对应一次请求，重复调用会新建另一张 Scene。若请求超时、回执丢失，先按旧卡标题和正文在记忆页核对，找回已写入的 ID 后再继续。
3. 若某条原话校验失败，本次单卡写入会回滚。修正报错的字段后重发该卡，前面已成功的卡仍然有效。导入正文和绑定本身无需摘要模型；如配置了后台打标或向量索引，这些后续任务可能产生费用。

```json
{
  "name": "read_memory",
  "arguments": {
    "identifier": "<回执里的 scene_id>",
    "with_evidence": true
  }
}
```

网页「对话与记忆导入」支持聊天导出和 Operit 备份。上面的 JSON 是发送给 MCP 的单卡请求，要迁移几百张手写卡就由脚本逐张发送。已有完整 Operit 备份时，可直接走[文件导入](file-imports.md#operit-记忆库)。
