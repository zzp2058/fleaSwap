# fleaSwap：飞书跳蚤市场自动撮合机器人

只负责报价信息撮合和消息推送，不处理支付、付款、退款、担保或物品交付。文中的成交价仅为双方报价计算出的参考价格。

## 环境

- Python 3.11+
- 飞书企业自建应用，已启用机器人能力
- 一个允许机器人接收消息和发送私信的测试群

本项目使用 `flea` conda 环境：

```bash
conda activate flea
python -m pip install -r requirements.txt
```

## 创建和配置飞书应用

### 1. 创建应用并启用机器人

1. 登录[飞书开放平台](https://open.feishu.cn/)，进入开发者后台。
2. 创建**企业自建应用**，应用名称设置为 `跳蚤交易所`。
3. 在“应用能力”中添加并启用**机器人**能力。

### 2. 开通权限

在“权限管理”中开通以下能力，具体权限项名称以飞书后台当前显示为准：

- 接收群聊中 `@机器人` 消息。
- 以应用身份发送单聊、群聊消息。
- 更新消息，用于刷新盘口卡片。
- 获取群成员信息，用于读取群昵称。
- 获取群组信息，用于查询机器人所在群及群 ID。
- `sheets:spreadsheet`（查看、评论、编辑和管理电子表格），用于创建表格、查询工作表和写入订单。
- `drive:drive`（查看、评论、编辑和管理云空间中所有文件），用于把表格设置为组织内链接只读。

本项目只需要接收群聊中 `@机器人` 的消息，无需开放读取群内全部聊天内容。新增电子表格权限后，必须创建并发布新的应用版本；需要管理员审批时，先完成审批再重启机器人。

### 3. 配置事件订阅

1. 进入“事件订阅”，订阅方式选择**长连接接收事件**。
2. 添加“接收消息”事件，事件类型为 `im.message.receive_v1`。
3. 不需要配置公网回调地址；部署服务器只需能够访问飞书开放接口。

### 4. 发布应用并准备测试群

1. 创建应用版本并发布；如果企业要求审批，先由管理员完成审批。
2. 将机器人加入测试群，并确认测试账号在应用可用范围内。
3. 让测试账号主动打开一次与机器人的单聊会话，避免私信因未建立会话而发送失败。

### 5. 获取应用凭据和群 ID

- 在“凭证与基础信息”页面获取 App ID 和 App Secret。App ID 写入 `config.toml` 的 `feishu.app_id`，App Secret 只通过 `FEISHU_APP_SECRET` 环境变量注入。
- 确保机器人已加入测试群，然后在开放平台 API 调试台调用“获取群列表”接口 `GET /open-apis/im/v1/chats`，按群名称找到结果中的 `chat_id`，写入 `feishu.group_chat_id`，通常以 `oc_` 开头。

App Secret 不得写入 `config.toml`、代码、文档、群消息或日志，也不得提交到代码仓库。

## 配置文件

业务与运行配置从项目根目录的 `config.toml` 读取，启动时逐项校验。修改后需要重启服务才能生效。首次使用时准备本地配置和启动脚本：

```bash
cp config.example.toml config.toml
cp run.example.sh run.sh
chmod 600 config.toml
chmod +x run.sh
```

`config.toml` 和 `run.sh` 均被 Git 忽略，真实凭据不得提交到仓库。

| 配置项 | 当前值 | 说明 |
|---|---|---|
| `feishu.app_id` | 按应用填写 | 企业自建应用 ID |
| `feishu.group_chat_id` | 按群填写 | 唯一允许报价和更新盘口的群 |
| `feishu.bot_name` | `跳蚤交易所` | 必须与实际机器人名称一致 |
| `matching.price_threshold` | `10` | 价差百分比阈值，`10` 表示 `10%`，实际百分比必须严格小于该值 |
| `matching.deal_price_mode` | `midpoint` | `midpoint` 均价、`buy` 买方报价、`sell` 卖方报价、`resting` 先挂单报价 |
| `orders.ttl_hours` | `72` | 待成交订单有效期，同时作为买卖单限额的滚动窗口，单位为小时 |
| `orders.max_buy_orders_per_user` | `3` | 每用户每群在滚动窗口内的最大买单数，必须为正整数 |
| `orders.max_sell_orders_per_user` | `0` | 每用户每群最大卖单数；`0` 表示不限，正整数表示启用限制 |
| `orders.max_open_orders` | `100` | 当前群最大有效待成交订单存量；能立即成交的新报价不受此限制 |
| `orders.max_message_length` | `200` | 报价文本最大字符数 |
| `database.path` | `data/flea.db` | SQLite 路径；相对路径以 `config.toml` 所在目录为基准 |
| `logging.level` | `INFO` | `DEBUG/INFO/WARNING/ERROR/CRITICAL` |
| `notifications.max_attempts` | `5` | 私信最大发送次数，达到后按通知类型告警或群内兜底 |
| `notifications.retry_base_seconds` | `2` | 首次失败后的基础重试间隔，随后指数增加 |
| `notifications.retry_max_seconds` | `300` | 通知重试间隔上限，单位为秒 |
| `notifications.poll_interval_seconds` | `1` | 通知后台任务轮询间隔，单位为秒 |
| `expiry.scan_interval_seconds` | `60` | 到期补偿扫描间隔，单位为秒；到点定时器仍独立运行 |
| `market.refresh_debounce_seconds` | `1` | 盘口更新的合并等待时间，单位为秒 |
| `sheet.refresh_interval_seconds` | `60` | 表格中剩余时间的周期刷新间隔；订单变化仍会立即触发同步 |
| `order_list.max_chars` | `2500` | 单条订单清单私信的目标最大字符数 |
| `order_list.max_orders_per_side` | `10` | 全群清单中买单和卖单各自最多显示的数量，同时作为“我的订单”最近成交单数量 |
| `ai.enabled` | `false` | 是否启用 AI 自然语言解析兜底 |
| `ai.url` | OpenAI 聊天补全地址 | OpenAI 兼容接口的完整 URL，默认以 `/v1/chat/completions` 结尾 |
| `ai.api_key` | 空 | OpenAI 或兼容服务的接口密钥，启用时必填 |
| `ai.model` | `gpt-4o-mini` | 模型名称，启用时必填 |
| `ai.max_input_length` | `50` | 允许交给 AI 解析的最大字符数，不包含 @机器人，必须为正整数 |
| `ai.daily_limit` | `20` | 每用户每天最多调用 AI 的次数，接口失败也计入，按上海时区自然日重置 |
| `ai.invalid_input_limit` | `5` | 每用户每天允许的无效 AI 输入次数，第 `X+1` 次触发冻结 |
| `ai.freeze_hours` | `24` | 无效 AI 输入超限后的冻结时长，单位为小时 |
| `ai.timeout_seconds` | `10` | AI 请求超时时间，单位为秒 |

AI 默认关闭。启用时在 `[ai]` 中填写 `url`、`api_key`、`model`，把 `enabled` 改为 `true`，再重启服务。API Key 保存在配置文件中时，应执行 `chmod 600 config.toml` 限制文件访问，不得把配置文件提交到公开仓库或发送到群聊。

`FEISHU_APP_SECRET` 是唯一必填环境变量。可在启动前安全输入：

```bash
read -rsp '请输入 FEISHU_APP_SECRET：' FEISHU_APP_SECRET
echo
export FEISHU_APP_SECRET
```

`read -s` 用于避免 App Secret 直接留在命令历史中。环境变量只在当前终端会话中生效；正式运行时应通过安全的密钥配置或 `systemd` 环境文件注入，并限制文件访问权限。

## 启动与测试

修改 `config.toml` 后直接运行；如果当前终端没有设置 `FEISHU_APP_SECRET`，启动脚本会隐藏输入并询问密钥：

```bash
cd /home/ubuntu/codebase/跳蚤交易所
./run.sh
```

也可以不使用该脚本，手动启动：

```bash
cd /home/ubuntu/codebase/跳蚤交易所
conda activate flea
export FEISHU_APP_SECRET='你的应用密钥'
python -m app.main
```

运行自动化测试：

```bash
conda run -n flea python -m unittest discover -s tests -v
```

服务启动时会恢复未完成通知、立即清理已到期订单，为其余有效订单恢复到点调度，并创建或复用实时订单表格。不要把数据库放在临时目录，也不要同时启动多个使用同一数据库的服务实例。

## 群内使用

```text
@跳蚤交易所 元旦卡 1470 出
@跳蚤交易所 元旦卡 1500 收
@跳蚤交易所 我的订单
@跳蚤交易所 撤销 S000001
@跳蚤交易所 撤销所有订单
@跳蚤交易所 成交 S000001
@跳蚤交易所 修改价格 S000001 1450
@跳蚤交易所 搜索 元旦卡 卖 1400-1500
@跳蚤交易所
```

其中 `[订单号]` 要替换为清单或下单反馈中的实际编号，例如 `S000001`。单独 `@跳蚤交易所` 仅用于查询：机器人私信当前群有效订单摘要，不创建订单，也不在群内公开清单。买单和卖单分区显示，各自最多展示 `order_list.max_orders_per_side` 项；买单按价格从高到低、卖单按价格从低到高排序，消息末尾提示查看实时表格中的完整订单。`收/买` 表示买，`出/卖` 表示卖；物品名不能包含空格。

启用 AI 后，只有上述标准命令解析失败且去除 @后的输入不超过 `ai.max_input_length` 个字符时，机器人才调用一次 OpenAI 兼容接口。例如“我要卖一个过年卡 1110”可转换为“过年卡 1110 卖”，“帮我查一下我有多少订单”可转换为“我的订单”。模型输出必须通过原有命令格式校验，再执行相同的归属、限额和撮合规则；接口异常、输出无效或输入超长时仍回复原格式说明，不创建订单。自然语言会发送给所配置的 AI 服务，请勿输入密码、密钥等敏感信息。

AI 调用次数按用户和上海时区自然日记录，实际发起接口调用即占用一次 `ai.daily_limit` 额度，包括接口失败；标准命令、超长输入、被冻结或已达日限额的请求不会调用接口。模型调用成功但无法生成合法命令时累计一次无效输入，接口异常不计入；当天第 `ai.invalid_input_limit + 1` 次无效输入会将该用户冻结 `ai.freeze_hours` 小时。冻结跨自然日和服务重启持续有效，到期后首次使用时清空无效计数，期间标准命令不受影响。

- `我的订单`：私信展示本人在当前群的全部有效待成交买单、卖单和最近成交单，三个分区分别展示。最近成交按时间倒序，数量取 `order_list.max_orders_per_side`，展示本人方向、原订单号、本人报价、参考成交价和成交时间。
- `撤销 [订单号]`：只能撤销自己在当前群的待成交订单，不能撤销他人的、已成交或已到期的订单。
- `撤销所有订单`：撤销自己在当前群的全部有效待成交订单，不影响其他用户及已成交订单。
- `成交 [订单号]`：直接接下其他用户的有效挂单，按该挂单报价生成参考成交价，不受自动撮合价差阈值限制，也不能接自己的订单。系统按相反方向为接单人生成已成交订单，双方都会收到“已成交”私信；买卖单限额仍然生效。
- `修改价格 [订单号] [价格]`：只能修改本人在当前群的有效待成交订单，价格必须为正数且最多两位小数。订单号、创建时间和原到期时间不变，改价后立即按当前阈值重新撮合；成交时正常通知双方。已成交、已取消、已到期及他人的订单不能修改。
- `搜索 [物品] [买/卖] [最低价]-[最高价]`：按物品精确名称、方向和价格区间组合筛选当前群有效订单，三个条件均可省略、顺序不限，价格区间包含边界。例如 `搜索 元旦卡`、`搜索 买`、`搜索 1000-1500`、`搜索 元旦卡 卖 1000-1500`。结果按买单、卖单分区私信，数量限制和表格链接规则与全群订单清单一致。

自动撮合仍要求物品名完全一致、方向相反、不同用户且未过期，并满足 `abs(买价 - 卖价) / max(买价, 卖价) × 100 < matching.price_threshold`。例如 `10` 表示价差百分比必须小于 `10%`。待成交订单在创建满 `orders.ttl_hours` 后删除并私信提醒。买卖单限额均统计滚动窗口内的待成交和已成交订单，取消待成交订单会释放名额。

当前群的有效待成交订单总数达到 `orders.max_open_orders` 后，不能立即撮合的新报价会被拒绝，不会留下订单；能立即成交的新报价仍允许成交。已成交、已取消和已到期订单不计入存量，直接接单会减少存量，因此不受该上限限制。

## 实时订单表格

机器人会自动创建一份名为 `跳蚤交易所 · 实时订单` 的电子表格，无需手动建表或把机器人添加为文档协作者。表格权限设置为**组织内获得链接的人可阅读**，不授予组织成员编辑权限，订单内容只由机器人维护。

表格分为 `买单` 和 `卖单` 两个工作表，包含订单 ID、物品名称、买/卖、价格、下单人群昵称、剩余时间和到期时间，不包含用户 Open ID。两个工作表均按到期时间升序排列，剩余时间越少的订单越靠前；标题行使用灰色背景，各列宽度根据内容自动调整。旧版单工作表会在重启后原地升级，不会重新创建电子表格。

下单、撤单、成交和到期会触发同步，剩余时间按 `sheet.refresh_interval_seconds` 周期刷新；已删除的订单对应的旧行会被清空。

单独 `@跳蚤交易所` 时，私信第一行会显示表格链接。表格 token、买卖工作表 ID 和链接保存在 SQLite 的 `order_sheets` 表中，重启后复用原表格；删除数据库后可能会创建新表格。表格接口失败不会中断报价、撮合和原有订单清单，但日志会记录错误，且清单暂时无法附上链接。

如果启动日志出现权限不足，请在飞书后台确认 `sheets:spreadsheet`、`drive:drive` 均已开通，并已发布包含这些权限的应用版本。

## 数据备份

在线备份应使用 SQLite 备份接口，而不是直接复制正在写入的数据库文件：

```bash
conda run -n flea python -c "import sqlite3; source=sqlite3.connect('data/flea.db'); target=sqlite3.connect('data/flea-backup.db'); source.backup(target); target.close(); source.close()"
```

备份文件包含订单和用户标识，应限制访问权限并定期清理旧备份。

## 目录

```text
config.example.toml            # 不含真实凭据的配置模板
run.example.sh                 # 安全询问密钥的启动脚本模板
config.toml                   # 本地业务配置（Git 忽略，勿公开）
app/
├── main.py                    # 应用组装与飞书事件入口
├── config.py                  # TOML 配置读取与启动校验
├── domain/                    # 不依赖外部平台的业务规则
│   ├── models.py              # 订单、成交和通知数据结构
│   ├── parser.py              # 报价与订单命令解析
│   ├── matcher.py             # 撮合与参考成交价
│   └── limits.py              # 滚动窗口与买卖单限额
├── storage/
│   ├── repository.py          # SQLite 事务与持久化
│   └── schema.sql             # 表结构和索引
├── services/
│   ├── order_query.py         # 有效订单查询与条件搜索
│   ├── order_sheet.py         # 只读共享表格创建与订单同步
│   ├── expiry.py              # 到期调度与恢复
│   ├── notifier.py            # 通知重试与兜底
│   └── market.py              # 盘口合并刷新
├── integrations/
│   ├── feishu_service.py      # 飞书消息、表格与权限接口适配
│   └── openai_service.py      # OpenAI 兼容自然语言命令解析
└── presentation/
    └── renderer.py            # 清单、盘口与通知文案
```

每个 Python 文件顶部的一行模块说明描述其具体职责。领域层不依赖飞书 SDK，便于独立测试和后续替换外部平台。

## 许可证

Copyright 2026 zhangzhipeng

本项目基于 [Apache License 2.0](LICENSE) 开源。
