# Price Auditor — Sentry Agent Tracing Challenge demo

**DEV 投稿：** https://dev.to/kongqing-dsh/silent-failures-tracing-a-price-auditor-agent-with-sentry-2m73 · **Demo 页：** https://723827783-stack.github.io/sentry-price-auditor/ — 文章数字来自真实 qwen3.8-max 运行（metrics.json）。

一个只有一个工具 `get_price` 的小型 function-calling agent，用 **DashScope OpenAI 兼容接口 + `qwen3.8-max`** 跑三次报价审计任务；用 **sentry-sdk 3.x 手动 Agent Tracing**（`start_span` + `gen_ai.*` 约定）把 buggy / fixed 两条链路完整打出来做对比。

先跑 buggy，再跑 fixed，最后在 Sentry 里对照截图。三个 bug 是真实代码缺陷（不是日志里写死的假数据）：

| # | buggy（`get_price_buggy` / `agent_loop`） | Sentry 里看到什么 | fixed（`get_price_fixed` / `MAX_STEPS`） |
|---|---|---|---|
| 1 | 查价路径写成 `DATA[PRICEBOOK_VERSION]`，版本实际在 `DATA["pricebooks"][...]` 下 → `KeyError('pricebook-v2')` 被 `except KeyError` 吞掉，返回编造的 `888.00`，`source=estimated_fabricated` | 工具 span 全绿、Tool Errors = 0，但 12 次查价全是假价格 | 修正为 `DATA["pricebooks"]["pricebook-v2"]["items"]`；查不到就抛 `PricebookMiss`，**`span.status = "error"` + `error.type` + `sentry.status.message`，再 `raise`**，agent span 一并置错并 `sentry_sdk.capture_exception()` |
| 2 | 工具结果把整包价目表 JSON（`catalog_dump`，约 15 KB/次）塞进 `role=tool` 消息，每轮继续累积进 prompt | `gen_ai.usage.input_tokens` / `price_auditor.prompt.chars` 逐级暴涨 | 字段投影 `PROJECTION = (sku, price, currency, updated_at, source)`，工具结果约 100 字节；`price_auditor.result.chars` / `result.fields` 可核对 |
| 3 | `agent_loop` 在 buggy 分支没有任何步数上限，工具结果带 `verify_again: true`，system prompt 要求"必须再查一次"，形成死循环 | 一条 trace 里 4+ 个 `chat` / `execute_tool` 兄弟 span，`price_auditor.stop_reason=cli_hard_stop` | `MAX_STEPS = 3`，到顶即 `max_steps` 收敛；正常任务 2 步 `final_answer` |

`BUGGY_HARD_STOP = 4` 只是 CLI 的**钱包熔断**，不属于 agent 逻辑；它正是"人工兜底"而不是 agent 自身的上界。

## 目录

```
agent.py           # 全部代码：数据 / 工具 / planner / Sentry 埋点 / agent loop / CLI
requirements.txt
README.md
```

## 安装

```bash
cd /Users/baobao/WorkBuddy/2026-12-23-19-25-17
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

环境变量（按需，全部可选）：

```bash
export SENTRY_DSN="https://<key>@<org>.ingest.sentry.io/<project>"
export SENTRY_ENVIRONMENT="price-auditor-demo"
export DASHSCOPE_API_KEY="sk-xxx"                 # 北京地域 key
# 可选覆盖：
# export DASHSCOPE_BASE_URL="https://dashscope.aliyuncs.com/compatible-mode/v1"
# export QWEN_MODEL="qwen3.8-max"
```

不用把 DSN 或 key 写进代码：没设 `SENTRY_DSN` 时用内存 transport（不会发网络请求）；没设 `DASHSCOPE_API_KEY` 时自动用本地确定性 planner。

## 运行命令

```bash
# 0) 零凭证直接跑：离线 planner + 内存 Sentry transport（推荐先跑这个）
.venv/bin/python agent.py compare --mock

# 1) 只跑 buggy（先制造 3 个 bug）
.venv/bin/python agent.py buggy --mock
SENTRY_DSN=... DASHSCOPE_API_KEY=... .venv/bin/python agent.py buggy --tasks t1   # 真实模型，便宜的单任务烟测

# 2) 再跑 fixed 做对比
.venv/bin/python agent.py fixed --mock
SENTRY_DSN=... DASHSCOPE_API_KEY=... .venv/bin/python agent.py fixed

# 3) 一次跑完两个模式，共 6 条 trace、2 个 conversation（提交时推荐）
SENTRY_DSN=... DASHSCOPE_API_KEY=... .venv/bin/python agent.py compare

# 4) 导出本地指标，方便贴进文章
.venv/bin/python agent.py compare --mock --save-json metrics.json
```

其它参数：`--tasks t1,t2,t3`（默认全跑）、`--mock`、`--save-json <path>`。

`compare` 输出两个 conversation id（形如 `conv_priceauditor_buggy_065dc289`、`conv_priceauditor_fixed_065dc289`），拿它们去 Sentry 里搜最快。

⚠️ 下表是离线 --mock planner 的结果（chars/4 估算），不是 DEV 文章里的数字。DEV 投稿的真实数字来自真实 qwen3.8-max run 的 metrics.json（estimated_tokens: false）。

### 本地离线 mock 结果（不是 DEV 文章中的数字；offline planner，token 为 chars/4 估算）

| metric | buggy | fixed | delta |
|---|---:|---:|---:|
| agent runs (`gen_ai.invoke_agent`) | 3 | 3 | — |
| model calls (`gen_ai.chat`) | 12 | 5 | -58.3% |
| tool calls (`gen_ai.execute_tool`) | 12 | 3 | -75.0% |
| tool spans status=error | 0 | 1 | 静默失败 → 显式报错 |
| input tokens | 78,832 | 714 | **-99.1%** |
| output tokens | 540 | 188 | -65.2% |
| prompt chars | 315,304 | 2,848 | -99.1% |
| tool result chars | 185,692 | 217 | -99.9% |
| loop steps | 12 | 5 | -58.3% |
| 编造价格次数 | 12 | 0 | -100% |

内存 transport 同时自证 SDK 真的发出了 span：`38 span items (38 gen_ai), 17 chat, 15 tool, 2 spans status=error, 2 with error.type, 1 error events`。

## Span 结构（严格按 Sentry Python 3.x manual instrumentation）

```
invoke_agent Price Auditor            gen_ai.invoke_agent   <- 每个任务一个 root / trace
 ├── chat qwen3.8-max                 gen_ai.chat           <- 每次模型请求
 ├── execute_tool get_price          gen_ai.execute_tool   <- 每次工具执行（与 chat 是兄弟）
 ├── chat qwen3.8-max                 gen_ai.chat
 └── ...
```

* `sentry.op` 必须写在 `attributes` 里（3.x 的 `start_span(name=..., attributes=...)` 没有独立 `op` 参数）；span name 用 `invoke_agent {agent}` / `chat {model}` / `execute_tool {tool}`。
* 写属性统一 `span.set_attribute()`（3.x 不再用 `set_data`）；复杂值必须是 JSON 字符串。
* `gen_ai.input.messages` / `gen_ai.output.messages` 用 `{role, parts:[...]}` 形状（`text` / `tool_call` / `tool_call_response`），system prompt 放 `gen_ai.system_instructions`，保证 Conversations 能生成标题和对话回放。
* `gen_ai.usage.input_tokens` / `output_tokens` / `total_tokens` 只写在 `chat` span 上（避免 dashboard 把 agent span 和 chat span 的 cost 重复计入）；agent span 上放 `price_auditor.aggregate.*` 自定义汇总。
* `sentry_sdk.ai.set_conversation_id()` + 每个 span 上显式 `gen_ai.conversation.id`（每个模式一个 id，三个任务复用）；`set_user()` 让 Conversations 的 User 列有值。
* 失败时：`span.status = "error"`、`error.type = type(exc).__name__`（低基数异常类名）、`sentry.status.message`，然后 `raise`；外层 `capture_exception` 生成 Issue 并自动关联 trace。
* `auto_enabling_integrations=False`：我们用 openai SDK 打 DashScope，`OpenAIIntegration` 若自动启用会给同一次调用再造一个 `gen_ai.chat` span。手动埋点必须关掉它。
* 3.x 用 `data_collection={"gen_ai":{"inputs":True,"outputs":True}}`；`send_default_pii` / `include_prompts` 在 3.1.0 已不是合法 init 选项。

可用来自定义查询的 span 属性：`price_auditor.mode`、`price_auditor.build`、`price_auditor.task`、`price_auditor.sku`、`price_auditor.step`、`price_auditor.steps`、`price_auditor.stop_reason`、`price_auditor.prompt.chars`、`price_auditor.result.chars`、`price_auditor.result.fields`、`price_auditor.projected`、`price_auditor.tool.error`、`price_auditor.tokens.estimated`。

## 要截的 Sentry 页面（提交材料清单）

按这个顺序截，before/after 成对：

1. **Explore → Agents（概览 / Agents dashboard）**：agent runs、tool calls、token / cost 图表。筛选 `price_auditor.build:auditor-buggy` 与 `auditor-fixed`（或环境/时间范围分开跑）。重点截 **Tool Errors widget**：buggy 显示 0 错误，fixed 显示 1 个 `PricebookMiss`。
2. **Explore → Agents → Conversations 列表**：应看到 `conv_priceauditor_buggy_*` 与 `conv_priceauditor_fixed_*` 两条，含 User、Messages、Errors、Tools 列；用 span 搜索框输入 `price_auditor.mode:buggy` 再截一次。
3. **Conversation 详情 / Timeline**（buggy 那条）：聊天式回放里反复出现的 `get_price` 调用、超长的 tool 消息，以及右侧 duration / messages / errors 汇总。
4. **Trace 瀑布图 — buggy**：展开一条 `invoke_agent Price Auditor`，展示 4 个 `chat qwen3.8-max` + 4 个 `execute_tool get_price` 兄弟 span；点开某个 chat span 截 `gen_ai.usage.input_tokens`、`price_auditor.prompt.chars`、`gen_ai.provider.name=dashscope`，再点开 tool span 截 `gen_ai.tool.call.result`（整包 JSON）与 `price_auditor.result.fields`。
5. **Trace 瀑布图 — fixed**：同一任务的 2 个 chat + 1 个 tool，`gen_ai.tool.call.result` 只有 5 个字段，`price_auditor.stop_reason=final_answer`、`price_auditor.projected=true`。
6. **Trace 瀑布图 — fixed / t3（关键对比）**：红色 `execute_tool get_price` span，属性里 `status=error`、`error.type=PricebookMiss`、`sentry.status.message`；parent `invoke_agent` 也是 error，并能跳到关联 Issue。这是"异常上抛"最直观的一张图。
7. **Explore → Traces / Trace Explorer**：查询 `gen_ai.operation.name:chat`，按 `price_auditor.mode` 分组看 `avg(gen_ai.usage.input_tokens)` 或 `sum(gen_ai.usage.input_tokens)`，截 -99% 的柱状/曲线对比；再查 `error.type:PricebookMiss`。
8. **Issues**：`PricebookMiss: SKU SKU-GHOST not found in pricebook-v2` 的 Issue 详情，能看到 `price_auditor.mode=fixed`、`price_auditor.task=t3` tag 和跳转 trace 的链接。旁边说明：buggy 模式查同一个 SKU 完全不报错，只是给出 `¥888.00`。

## 诚实性与成本说明

* 真实模式下 `gen_ai.usage.*` 来自 DashScope 响应里的 `prompt_tokens` / `completion_tokens`，不是估算；`--mock`（或无 key）时是 `chars/4` 估算，并在 span 上标了 `price_auditor.tokens.estimated=true` / `price_auditor.tokens.method=chars/4`，CLI 也会打印"ESTIMATES"。
* Mock planner 只替换"模型"这一层；工具、异常、投影、循环、全部 Sentry span 都是真实代码，离线 transport 会逐条核对 SDK 发出的 span。
* buggy 模式是**故意烧 token**的：每任务最多 4 步、每步 prompt 带 ~15 KB 整包 JSON。真实模式会打印 warning；先用 `--tasks t1` 烟测，别一次跑很多任务。
* 为了避免超大 envelope 被丢弃，内容型属性做了截断（单条 part 2000 字符、tool result 6000 字符）；但发给模型的 prompt 是完整的，`price_auditor.prompt.chars` / `price_auditor.result.chars` / `gen_ai.usage.input_tokens` 记录的是**未截断的真实数值**。
* `gen_ai.provider.name` 设为 `dashscope`（OpenAI 兼容协议但供应商是百炼）。Sentry 的价格表可能不认识 `qwen3.8-max`，所以 $ cost 可能显示不准/为 0；对比请以 **token 数** 为准，不要用金额做结论。
* DSN 与 API key 只从环境变量读取；离线模式的 `OFFLINE_DSN` 配内存 transport，不会向 `offline.invalid` 发任何请求。
