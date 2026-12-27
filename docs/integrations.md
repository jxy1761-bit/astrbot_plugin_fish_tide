# 潮汐可选接口

下面的功能都可以留空。它们面向已经提供相应协议的服务，安装潮汐不会安装世界服务器、MCP 服务、配对桥接或社区客户端。填写插件 ID 时使用插件 `metadata.yaml` 里的 `name`。

## 世界观测

配置服务根地址、Bearer 密钥、状态相对路径和通知相对路径。远端必须使用 HTTPS，仅本机允许 HTTP。相对路径须不同，不能以斜杠开头，不能包含上级目录、查询参数或片段。请求不跟随重定向。地址和路径中请勿夹带令牌。

- 状态接口接收 GET，返回 JSON 对象。`time` 使用当前 ISO 8601 时间并带时区，`figure.asleep` 为布尔值，`money` 为整数。可选 `where`、`doing`、`body`、`weather`、`outfit` 和 `unread`。
- 通知接口接收 GET，查询参数 `cursor` 由上次响应提供。返回 `items` 事件数组和新 `cursor`。每个事件应有稳定的 `id`、时间戳 `t`、类型 `kind` 和文字 `text`。识别器按约定的中文回执格式解析。任意自然语言消息不能代替回执。
- 本地面板可刷新。绑定的管理员私聊可发送 `/tide`、`/tide pause` 和 `/tide resume`。暂停自动操作后仍可观测。自动唤醒另受检查间隔、空闲阈值、冷却和每日上限约束。

**MCP 和外发权限**　在 AstrBot 中自行配置 MCP 服务并填写服务器名。世界唤醒只保留指定命名空间的 `world_now` 观测工具。手动和自动唤醒都要求「允许世界唤醒向绑定私聊输出」，可能产生实际回复、工具动态、错误提示和模型费用。仅开启观测不会发起唤醒。自动唤醒还需要单独的开关。

启用作息同步可能通过 `world_do` 实际改变游戏状态。需准备有效作息或模型已选定的休息计划。查询好友、允许模型调整模拟预算也各有开关。工具名称和回执结构须与接口匹配。凭据不足的记录保留给管理员核对。

## 配对服务

选择一个已经负责传输和身份认证的桥接插件，填写本机节点、对端节点、对端私聊标识。两个节点 ID 必须不同。桥接实例提供 `star_cls.service`，其 `config` 须包含与当前绑定一致的 `node_id`、`peer_node_id`、`owner_umo`，并有非空的 `thread_id` 与 `token`。发送方和接收方都应核验身份，不能依据消息正文自称的节点授权。

| 桥接服务提供的异步方法 | 接收端本地调用 |
| --- | --- |
| `peer_panel("tide", "")` | `await tide.paired_snapshot(service)` |
| `peer_panel("diary", day)` | `await tide.paired_diary(service, day)` |
| `peer_tide_control(data)` | `await tide.paired_control(service, data)` |
| `peer_life(query)` | `await tide.space.serve(service, query)` |

`service` 是本机已经注册的桥接服务对象。共享面板、日记、远程修改与共同留言分别授权。远程修改需要刚收到的面板票据与单次请求编号。超时先刷新，避免重复执行。请只在双方信任的实例间使用。

送达核对是独立的高级选项，需指定配对插件数据目录里的数据库文件名、发送工具名和转达报告工具名。仅读取对应 `thread_id` 下的 `messages`、`joint_notes`、`joint_attempts` 及 AstrBot 的会话事件。以 `accords.py`、`agreements.py` 和 `proofs.py` 的表字段与事件格式为准。没有该适配层时请留空。

## 其他服务

- 社区适配器提供 `service.list_threads(board)` 与 `service.read_thread(board, id)` 两个异步方法。前者返回带 `id`、`title` 和可选 `summary` 的字典列表，后者返回公开回复字符串列表。设置版面白名单后，可在绑定私聊使用 `/tide_read 版面名` 看目录，或 `/tide_read 版面名 1` 读取当前首帖。不会代发帖子。
- 工具统计插件提供异步 `tide_counts(owner_session, persona_id)`，返回短标签到非负整数的映射。只将身份标识交给管理员指定的插件。
- 计划目录相对于 `data/plugin_data`，按 `SHA256(json.dumps([会话标识, 对话ID, 人格ID]).encode())` 的十六进制摘要查找同名 JSON 文件。数组元素需要 `id`、`state`、`goal`、`until`。状态可取 `open`、`done`、`cancel`。计划本身不会作为已兑现的证据。
- 日记阅读仅访问设置的工作区子目录。可选日记回执工具需要成功返回“已追加并回读核验 YYYY-MM-DD.md。”才计入核对。潮汐不代写日记。
