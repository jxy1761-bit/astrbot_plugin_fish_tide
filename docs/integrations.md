# 潮汐可选接口

下面的功能都可以留空。它们面向已经提供相应协议的服务，安装潮汐不会安装世界服务器、MCP 服务、配对桥接或社区客户端。填写插件 ID 时使用插件 `metadata.yaml` 里的 `name`。

## 模式边界

先设置 `binding.mode`。只有 `外部世界` 且连接参数完整时才加载旧版档案。`纯陪伴` 的状态接口只提供陪伴相关数据，不包含 `world_live`、`world_rest`、`budget`、`social`。不要根据旧版缓存补齐缺少的字段。重读顶层 `mode` 和布尔值 `world_enabled`，两者冲突时停止显示世界数据。

同一私聊、人格与配对绑定的两套档案分别位于插件数据目录的 `profiles/companion/<摘要>/` 和 `profiles/<摘要>/`。潮汐不会清理第三方存储。日记、计划和送达数据库的两组参数分别位于 `companion` 与 `journal`，纯陪伴的字段名另加 `companion_` 前缀。使用彼此独立的目录和数据库文件。原有潮笺联动开关移至 `memory` 分组。

## 世界观测

在「基础设置」切换到「外部世界」。配置服务根地址、Bearer 密钥、状态相对路径和通知相对路径。远端必须使用 HTTPS，仅本机允许 HTTP。相对路径须不同，不能以斜杠开头，不能包含上级目录、查询参数或片段。请求不跟随重定向。地址和路径中请勿夹带令牌。

- 状态接口接收 GET，返回 JSON 对象。`time` 使用当前 ISO 8601 时间并带时区，`figure.asleep` 为布尔值，`money` 为整数。可选 `where`、`doing`、`body`、`weather`、`outfit` 和 `unread`。
- 通知接口接收 GET，查询参数 `cursor` 由上次响应提供。返回 `items` 事件数组和新 `cursor`。每个事件应有稳定的 `id`、时间戳 `t`、类型 `kind` 和文字 `text`。识别器按约定的中文回执格式解析。任意自然语言消息不能代替回执。
- 本地面板可刷新。绑定的管理员私聊可发送 `/tide`、`/tide pause` 和 `/tide resume`。暂停自动操作后仍可观测。自动唤醒另受检查间隔、空闲阈值、冷却和每日上限约束。

**MCP 和外发权限**　在 AstrBot 中自行配置 MCP 服务并填写服务器名。世界唤醒只保留指定命名空间的 `world_now` 观测工具。手动和自动唤醒都要求「允许世界唤醒向绑定私聊输出」，可能产生实际回复、工具动态、错误提示和模型费用。仅开启观测不会发起唤醒。自动唤醒还需要单独的开关。

启用作息同步可能通过 `world_do` 实际改变游戏状态。需准备有效作息或模型已选定的休息计划。查询好友、允许模型调整模拟预算也各有开关。工具名称和回执结构须与接口匹配。凭据不足的记录保留给管理员核对。

### 最小只读联调

以服务根地址 `https://example.invalid/api`、状态路径 `viewer` 和通知路径 `inbox` 为示意。该域名为占位示例，部署时必须换成自己的服务。两条 GET 请求都由潮汐发送 `Authorization: Bearer <密钥>`，只在已授权服务端验证。状态示例中的时间由服务端替换为实际带时区的当前时间。

```json
{
  "figure": {"asleep": false},
  "money": 100,
  "where": {"kind": "park", "text": "公园"},
  "doing": {},
  "time": "<当前 ISO 8601 时间>"
}
```

空通知可返回 `{"items":[],"cursor":"<服务端游标>"}`。优先核对观测时间和游标是否前进。确认成功后再选择额外权限，勿用真实消费、重复写入或主动发信测试接口。

| 额外能力 | 还需配置 |
| --- | --- |
| 工具和结果 | `world_mcp_server` 指向经过授权的 MCP 服务。工具如 `world_now`、`world_do`、`world_go`、`world_say` 按指定服务器命名空间识别，只有匹配的成功结果才能用于相应核验。 |
| 好友和指定同伴 | `world_roster` 与 `world_friends`。可选 `social_kin` 填游戏内编号。 |
| 作息和主动唤醒 | `world_rest_sync` 控制作息动作。`world_wake_output` 控制唤醒输出。`world_auto_wake` 还受活跃状态、空闲时间、冷却和每日上限约束，不能替代输出许可。 |
| 模拟预算 | 在外部世界面板调整本地目标。`tools.budget_tool_enabled` 允许人格调用 `tide_budget` 调整目标，不执行交易。 |
| 工具统计 | 在 `tools.stats_plugin` 指定统计插件 ID。 |

## 配对服务

选择一个已经负责传输和身份认证的桥接插件，填写本机节点、对端节点、对端私聊标识。两个节点 ID 必须不同。桥接实例提供 `star_cls.service`，其 `config` 须包含与当前绑定一致的 `node_id`、`peer_node_id`、`owner_umo`，并有非空的 `thread_id` 与 `token`。发送方和接收方都应核验身份，不能依据消息正文自称的节点授权。

| 桥接服务提供的异步方法 | 接收端本地调用 |
| --- | --- |
| `peer_panel("tide", "", mode=mode)` | `await tide.paired_snapshot(service, mode=mode)` |
| `peer_panel("diary", day, mode=mode)` | `await tide.paired_diary(service, day, mode=mode)` |
| `peer_tide_control(data)` | `await tide.paired_control(service, data)` |
| `peer_life(query)` | `await tide.space.serve(service, query)` |

自 1.1.0 起，桥接须原样传递 `mode`，值为 `纯陪伴` 或 `外部世界`。面板和日记的请求及返回均需带上模式。`peer_tide_control` 的 `data` 带 `mode`，`peer_life` 请求包含 `mode`、`cursor`、`day`、`offset`，响应也带 `mode`。纯陪伴的 `day` 必须为空字符串，只交换共同留言增量。同伴没有声明模式或模式不一致时不读取、不代改，待双方升级并统一模式后重试。

`service` 是本机已经注册的桥接服务对象。共享面板、日记、远程修改与共同留言分别授权。远程修改需要刚收到的面板票据与单次请求编号。超时先刷新，避免重复执行。请只在双方信任的实例间使用。

送达核对是独立的高级选项，纯陪伴的配对数据库须与外部世界分开，需指定配对插件数据目录里的数据库文件名、发送工具名和转达报告工具名。仅读取对应 `thread_id` 下的 `messages`、`joint_notes`、`joint_attempts` 及 AstrBot 的会话事件。以 `accords.py`、`agreements.py` 和 `proofs.py` 的表字段与事件格式为准。没有该适配层时请留空。

## 其他服务

- 社区适配器提供 `service.list_threads(board)` 与 `service.read_thread(board, id)` 两个异步方法。前者返回带 `id`、`title` 和可选 `summary` 的字典列表，后者返回公开回复字符串列表。设置版面白名单后，可在绑定私聊使用 `/tide_read 版面名` 看目录，或 `/tide_read 版面名 1` 读取当前首帖。不会代发帖子。
- 工具统计插件提供异步 `tide_counts(owner_session, persona_id)`，返回短标签到非负整数的映射。只将身份标识交给管理员指定的插件。
- 计划目录相对于 `data/plugin_data`，按 `SHA256(json.dumps([会话标识, 对话ID, 人格ID]).encode())` 的十六进制摘要查找同名 JSON 文件。数组元素需要 `id`、`state`、`goal`、`until`。状态可取 `open`、`done`、`cancel`。计划本身不会作为已兑现的证据。
- 日记阅读仅访问设置的工作区子目录。可选日记回执工具需要成功返回“已追加并回读核验 YYYY-MM-DD.md。”才计入核对。潮汐不代写日记。
