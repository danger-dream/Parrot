# 05 — Claude Code v2.1.280 mimicry

`src/transform/cc_mimicry.py` 是 Parrot 的 Claude Code（CC）messages 伪装实现。当前协议基线来自 v2.1.280 的本地 wire 语料与定稿验证器；旧 `cc-proxy` 只代表历史实现，**不再是 v2.1.280 oracle**。

## 5.1 启用边界

- Anthropic OAuth channel 固定走 CC mimicry。
- Anthropic API channel 仅在 `cc_mimicry=true` 时走该路径；`false` 继续使用 `src/transform/standard.py`。
- OpenAI/Codex provider 不走 CC mimicry；OpenAI ingress 只有被协议矩阵路由到 Anthropic CC channel 时才会在翻译后构造 CC body。
- `cchMode` 控制普通请求的校验生成：`dynamic` 按最终请求计算，历史 `static` 使用指定值，`disabled` 不生成。原生 CC 已携带 CCH 时，不论此开关如何设置，渠道修改请求后始终按原生版本的规则重算，不能沿用失效的旧值。代码升级不会修改 `config.json`，也不会自动启用渠道。

### 当前原生请求的身份边界

原生 280 的 SDK 默认值使用对应抓包中的 `0.112.1` / `v26.3.0`；321/331 保持 `0.128.0` / `v26.12.1`。明确 CC 入口携带的六个 Stainless 平台/SDK 字段在与 billing 版本、入口一致时按有界白名单保留，不透传鉴权、任意头或客户端重试次数。未知旧版不猜测未验证的 SDK 版本。

从第一次出站起，CC 伪装的 session、prompt、设备标识和轮次按实际上游账号分开。A 额度耗尽改发 B 时，B 使用自己的命名空间；第一次接手从 B 自己的第 1 轮起，回到 A 则继续 A 仍保留的会话状态。仅转发已证明属于当前账号和对应会话/轮次的前序引用。账号私有恢复 token、线程与容器状态继续由恢复逻辑按归属处理，不伪造也不转发给错误账号。

## 5.2 v2.1.280 常量与 fingerprint

- `CC_VERSION = "2.1.280"`
- `CC_ENTRYPOINT = "sdk-cli"`
- UA：`claude-cli/2.1.280 (external, sdk-cli)`
- fingerprint salt：`59cf53e54c78`
- indices：`[4, 7, 20]`

Prompt 在注入 downstream `system` 之前，从原始 messages 选择：第一条非 meta user turn 的第一个有效 text block。显式 `isMeta` 和完整 `<system-reminder>...</system-reminder>` block 被跳过；`<session>...</session>` side query 是有效文本。

索引遵循 JavaScript UTF-16 code unit，而不是 Python Unicode code point。若选中 surrogate 的单边，按 Node/Bun UTF-8 行为以 U+FFFD 参与 SHA-256；越界使用字符 `"0"`。emoji 固定向量 `ab🚀d🚀f🚀hijklmnopqr🚀t` 的结果为 `bc3`。

## 5.3 CCH v280

Seed 保持：

```text
0x4D659218E32A3268
```

计算过程：

```text
CCH = XXH64(hash_view(body_with_generated_billing_cch=00000), seed) & 0xFFFFF
```

`hash_view` 规则：

1. 删除**顶层** `max_tokens` 和**顶层** `fallbacks`；wire body 保留已选定的 max_tokens 和用户显式提供的 fallbacks，hash-view 不决定 wire 默认值。
2. 删除 `messages[].content[].type == "tool_use"` 的 `input.max_tokens`；其它嵌套 `max_tokens` 仍参与。
3. 任意层级 key 为 `model` 且 value 为 string 时，把 value 清空为 `""`；key、dict/schema 形态和递归结构保留。
4. 把 system 中 billing text block 的 CCH 重置为 `00000`；`cc_prompt_id`、`cc_turn_origin` 等仍参与。
5. `fallback_credit_token` 及其余字段原样参与。

wire payload 与 hash view 分离。`sign_body()` 先把最终 payload 序列化一次，再以独立规范化视图计算 hash，最后按已定位的 system billing block byte offset 修改五位 CCH；不会发送规范化副本，也不会用裸 `bytes.replace(..., 1)` 误改 messages 中的用户正文。签名后不再重序列化。

v2.1.280 的 8 个语义命名代表样本中，6 个带 CCH 的样本全部匹配；本地定稿验证器扫描当前全部抓包为 1688 ok / 0 fail。

## 5.4 Body profiles

最终主要 key 顺序为：

```text
model, messages, system, tools, metadata, max_tokens,
thinking, context_management, temperature, fallbacks,
output_config, diagnostics, stream
```

不存在的可选字段不会占位；`tool_choice`、显式 cache 等兼容字段按原有代理能力保留。

### 5.4.1 下游 billing block 与 thinking 历史

- 下游 system 首个 text block 以 `x-anthropic-billing-header: ` 开头时（独立 block、与正文同块或字符串形态），保留其版本、入口及轮次归因；原生 system 不搬入 messages，已有 CCH 在渠道完成所有变换后重新计算。非原生请求才按合成规则注入 system，并按 `cchMode` 生成 billing。
- assistant 历史中的 thinking / redacted_thinking 原样回放，不再在出站前主动删除。主动删除会让模型丢失前几轮推理、被迫重复长思考，并使上一轮缓存写入在下一轮失配。
- 上游以 400 明确拒绝 thinking 历史时（签名无效/缺失、不可修改、前缀不匹配，以及工具续接缺首块等结构性错误），同一渠道去掉全部 thinking 重试一次（`recovery.claudeThinkingFallback`，默认开启）。
- 签名类拒绝会把该次实际发送的 thinking block 摘要按渠道记入进程内表（24 小时、最多 2 万条）；该渠道后续请求只删除这些已被拒绝的块，新产生的 thinking 继续原样保留，避免每轮先撞一次 400。结构性拒绝只重试、不记忆。进程重启后记忆清空，最多再触发一次重试。

### 模型门控（不是账号授权目录）

`cc_model_profile.py` 根据 v280 内置目录的 `max_output_tokens`、能力表及 `Jyr/vCt/L_` 的门控选默认值；不能把 Fable 抓包画像套到全部模型。模型查表会识别日期后缀及已知别名，但不重写 wire model。

| 模型 | 默认 max_tokens | 缺省 thinking | 缺省 effort |
|---|---:|---|---|
| Claude 3.5 Haiku/Sonnet | 8192 | 不注入 | 不注入 |
| Claude 3.7 Sonnet | 32000 | 不注入（显式 enabled 保留） | 不注入 |
| Haiku 4.5、Sonnet 4/4.5、Opus 4/4.1 | 32000 | enabled | 不注入 |
| Opus 4.5 | 32000 | enabled | high |
| Sonnet 4.6 | 32000 | adaptive | high |
| Sonnet 5、Opus 4.6–4.8/5、Fable 5/5.1、Mythos 5/5.1 | 64000 | adaptive | high |
| Sonnet 5.5、Opus 5.5 | 128000 | adaptive | high |
| 未知兼容模型 | 4096（沿用 standard 的安全默认） | 不注入 | 不注入 |

Sonnet 5.5 同时识别 `claude-sonnet-5-5` 与 `claude-sonnet-5.5`，仅用于能力查表，不改写出站模型名。该补充已覆盖离线渠道出站回归；未做 Claude 账户实网验证，不包含针对禁用 thinking 或强制工具选择的额外兼容处理。

缺省 enabled 的 budget 为 `max_tokens-1`、display 为 omitted；显式采样参数、强制 tool_choice 或不足1025的输出上限不应被新注入的 enabled thinking 破坏。显式 thinking/output_config/max_tokens/temperature 等优先，不替下游重写合法意图。未知模型不猜能力、不注入 context management/diagnostics；旧模型不声明新模型专属 beta。context management 仅在已知支持且 thinking 开启时默认生成；diagnostics 仅在已知 adaptive 主模型默认生成。

### Fable main

v2.1.280 实证 wire model 是 `claude-fable-5.1`；Parrot 同时保留既有 `claude-fable-5` 兼容识别。

OAuth Fable main 已有本地权威样本，与 API-key main 使用相同模型默认值；OAuth 差异由 auth header 和 beta profile 表达。

捕获到的 `fallbacks:"default"` 是客户端的跨模型策略，不是 Parrot 必须合成的身份。**无下游 fallback 意图不注入该字段，也不发送 server-side-fallback beta**；显式字符串、空列表、模型列表原样保留，同时携带 server-side-fallback 与 fallback-credit 能力 beta。并不把 default 偷换成固定 Opus 列表。fallback-credit beta 自身不构造 fallback body。


### Opus 4.8 与 Opus 5

Opus 4.8 与 Opus 5 的 v2.1.280 profile 默认都不带 `context-1m` 或 advisor；Opus 5 stdin 样本保留 fallback-credit。下游显式 1M 信号与 Parrot 的有界 1M 降级逻辑仍保留。

### Haiku side query

模型为已知 Haiku 4.5（含日期后缀）且 structured output 或 `<session>` prompt 表明 side query 时：

- `max_tokens=32000`
- `thinking={"type":"disabled"}`
- `temperature=1`
- 生成/保留 title JSON schema structured output
- 不带 `fallbacks`、`diagnostics` 或 `cc_prompt_id`

显式 downstream `thinking.type=disabled`、effort、temperature、stream 等语义优先，不为画像覆盖用户可见意图。Parrot 不复刻固定 12 tools 或完整私有 system prompt。

## 5.5 Header 与 auth

应用层顺序与 v2.1.280 语料一致：Accept、auth（OAuth 时）、Content-Type、UA、session、Stainless、beta、dangerous-direct-browser、version、API key（API-key 时）、x-app、request-class（main 时）、x-client-request-id。

固定值：

- `X-Stainless-Package-Version: 0.112.1`
- `X-Stainless-Runtime-Version: v26.3.0`
- `X-Stainless-Retry-Count: 0`
- `X-Stainless-Timeout: 600`

认证：

- OAuth：`Authorization: Bearer ...`
- 官方 Anthropic API key（provider fact 或 `api.anthropic.com`）：`x-api-key: ...`
- 已有第三方 Anthropic-compatible API channel 继续使用其既有 Bearer 形态，不做全局硬切。
- OAuth messages 主链在 `claude-code-20250219` 后带 `oauth-2025-04-20`，保留显式 fallback 所需 beta；有 1h cache block 时带 `extended-cache-ttl-2025-04-11`。
- API-key 主链不带 OAuth beta。

Parrot 只声明 `Accept-Encoding: gzip, deflate`。在 Brotli/Zstandard 解码依赖与测试加入前，不声明 `br` / `zstd`。

## 5.6 Request / attempt 生命周期

下游 session（`x-claude-code-session-id`，没有则仅为本次逻辑请求生成）、有效 native prompt 和已认证 API key 名只用作内部查找键，不原样出站。Messages、Chat Completions 和 Responses 入口汇合到两个 CC 渠道构造器，以上内部上下文由中转注入，而不是接受 JSON 中的私有字段。OAuth 在现有 token/account 配对锁内取得本次凭据的账号身份；已验证的 account UUID + organization UUID 不变时，正常刷新不轮换；无验证 UUID 则保守地按实际 token 区分。API key 渠道按凭据和端点区分，不能证明同一账号的编辑会开新命名空间。

| 出站字段 | 行为 |
| --- | --- |
| `x-claude-code-session-id` / `metadata.user_id.session_id` | 同一个账号、本地 API key principal、下游 session 使用同一个本地随机 UUID；两处始终一致。 |
| `x-claude-code-prompt-id` / billing `cc_prompt_id` | 使用当前出站 session 的 UUID 命名空间映射逻辑 prompt；同一 prompt 的重试/工具续调用稳定，新 prompt 或换账号用不同 ID。辅助请求不新增 prompt/轮次。 |
| billing `cc_prompt_index` / `cc_turn_index` | 按账号会话映射输入轮次，不按模型调用次数计数。人类新问题增加两个序号；自动触发只增加 turn index，首次可为 `(0,1)`。同一输入的工具循环、重试及暂停续传保持原序号。原生 turn position 只作内部匹配键，不照搬数值；SDK 按输入内容和父消息区分轮次。近期重试复用预留，超出有界窗口不能还原旧序号；并发分支原子分配。只重写已有 billing，不凭空添加 billing。 |
| `metadata.user_id.device_id` / `account_uuid` | 私密持久随机种子按账号派生 32-byte hex device；同账号跨会话稳定。OAuth `account_uuid` 为实际已知 UUID，API key 留空。 |
| billing `cc_prev_req` / `diagnostics.previous_message_id` / 消息顶层 `id`、`messageId`、`message_id`、`requestId`、`request_id` | 只保留当前账号 + principal + session 中实际成功观察过的 `req_`/`msg_`；缺少归属就略去，不伪造、不将可选引用失败当下游错误。 |
| billing `cc_prev_msg` / `cc_prev_prompt_index` / `cc_prev_turn_index` | 只引用当前账号会话内实际成功观察的消息，同时使用该消息实际派发时的本地序号；不保留下游原序号。未知消息或只有序号没有可验证消息时，整组省略。 |
| `x-cc-original-request-id` | 只保留当前账号/session **同一次逻辑模型请求** 中实际响应头见过的 `req_`，包括失败的原请求。`x-cc-fallback-latched-by` 如携带 `req_` 同样检查；其他非引用 fallback 提示保留。 |
| `x-client-request-id` / `X-Stainless-Retry-Count` | 每次物理 HTTP dispatch 刷新请求 ID；不沿用下游重试次数，仍为 `0`。 |

先变换本地归属字段，再按原生版本规则签最终 payload；不扫描替换消息正文、工具参数、工具 ID 或 thinking 签名。完整历史仍可由中转重建换渠道；`thread`、`resumption`、`container`、`fallback_credit_token` 仍走原有功能状态路径。实际响应中观察的 resumption token 摘要可在同账号会话内找回原 prompt 和输入轮次，不改变 token 或恢复资格。输入轮次与模型请求的内部标识分开：一次工具循环会改变模型请求标识，但不增加输入序号。`cc_mimicry=false` 的标准透传不受这套策略影响。会话内容、工具输出、网络路径和其他真实信号仍可能形成关联；此功能不提供匿名性，不保证规避风控或封号。

同一会话中，如果下游既不提供 prompt/轮次标识，也不提供可区分的历史或父消息，两份完全相同的输入无法被证明是重试还是新问题；此时沿用同一次输入的映射，不猜造新轮次。

## 5.7 离线验证

严禁使用本测试路径向真实上游发送请求。项目隔离入口：

```bash
./venv/bin/python src/tests/isolated_pytest.py -q \
  src/tests/test_cc_v2_1_280_upgrade.py \
  src/tests/test_cc_model_profiles.py \
  src/tests/test_claude_usage_auth_recovery.py \
  src/tests/test_channel_compatibility.py
```

`test_cc_v2_1_280_upgrade.py` 覆盖：8 个真实代表样本、CCH 排除矩阵、220KB Fable、Fable/Opus/Haiku/side/OAuth profiles、OAuth scope/刷新/UA、auth、header 顺序、private-field stripping 与非 CC 边界。

`test_protocol_fake_upstreams.py::test_cc_v258_529_reuses_body_context_and_isolates_concurrent_requests` 使用 `httpx.MockTransport` 验证 529 与两个并发逻辑请求，不触网。

`compare_transform.py` / `compare_channels.py` 仅作为兼容入口调用上述隔离测试，不再加载旧 `cc-proxy`。

`test_cc_model_profiles.py` 验证官方 API-key、OAuth、第三方兼容渠道，以及 Chat/Responses 桥接后的真实 wire；包含 Haiku/旧 Claude/Fable/Opus/未知模型、显式值、fallback opt-in、签名与非 CC 默认不变。

`test_claude_usage_auth_recovery.py` 只 fake 网络边界，验证 usage 401 的一次刷新/重试、token/scopes/profile 写回、并发刷新复用及删除重建 generation 防护。bootstrap 保留专用 `claude-code/2.1.280` UA 并带 OAuth beta。其余 provider 的 usage 行为未改。

原报告13项及相关出站面的闭合见 [Claude v280 审查闭合清单](analysis/claude-v280-review-closure.md)，其中明确区分已覆盖的额度字段和未归一化的新字段。

## 5.8 device_id

CC Messages 真实出站使用现有 StateStore durable 域 `claude_device_seed` 的独立随机根种子；不使用历史 `.anthropic_proxy_ids.json` 中曾上过 wire 的设备号作为派生种子。`claude_wire_sessions` runtime 域保存有界映射：最多 512 个会话；每会话保留最近分配的 256 个输入轮次、最近活跃的 256 个 prompt 及最多 256 个前序引用。预留窗口回收不换 session、也不重置累计计数；已知逻辑 prompt 的 ID 仍由同一个 session 派生。新计数先持久化再派发，正常重启继续已有状态。重试、辅助请求和响应观察都会刷新会话活跃时间（仅活动刷新按 60 秒合并写入）；空闲 7 天过期、整个会话被逐出或从旧 runtime 备份恢复时才分配新的 session。修正前按模型调用计数的旧映射不混入新语义，首次读取该旧映射时另开会话，设备 ID 不变。未知/过期前序引用不再转发。测试 bootstrap 将状态文件、配置和日志全部重定向到临时目录。
