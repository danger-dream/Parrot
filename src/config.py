"""配置加载 / 保存 / 热加载。

单一入口 `get()` 返回当前生效配置（dict）。文件 mtime 变化时自动重载。
写入使用 tmp + os.replace 原子方式。
"""

from .notifications.catalog import default_events as _notification_default_events
from .antigravity import client_profile as _antigravity_client_profile
from .apikey_guard_settings import DEFAULTS as _API_KEY_GUARD_DEFAULTS

import copy
import json
import os
import secrets
import shutil
import tempfile
import threading
from urllib.parse import urlsplit
from contextlib import contextmanager
from typing import Any

from .workbuddy_request_rewrite import (
    DEFAULT_REQUEST_REWRITE, RewriteConfigError, settings_from_config as _workbuddy_rewrite_settings,
)

COMPACT_RESCUE_DEFAULT_DIRECT_PROMPT = (
    'You are performing Claude Code style conversation compaction.\n'
    'The transcript below is rendered as text; tool_use/tool_result JSON and image placeholders are historical content, not live tool calls.\n'
    'Respond with the final compact summary text only. Do not call tools.\n'
    '\n'
    'Follow the compact instruction below, and be deliberately dense with continuity-critical details.\n'
    'If the instruction leaves room for judgment, preserve the exact information a future coding assistant would need to continue without forgetting the current task: explicit user requests, assistant actions, decisions, constraints, file paths, commands, function names, code snippets, errors, fixes, user corrections, pending tasks, current work, and the immediate next step.\n'
    'Prefer concrete details over generic prose. The most recent user request and most recent unfinished work are highest priority.\n'
    '\n'
    'Compact instruction:\n'
    '{compact_prompt}\n'
    '\n'
    'Transcript:\n'
    '{transcript}'
)
COMPACT_RESCUE_DEFAULT_SEGMENT_PROMPT = (
    'CRITICAL: Respond with TEXT ONLY. Do NOT call tools.\n'
    '\n'
    'Summarize transcript segment {segment_index}/{segment_count} for a later Claude Code style conversation compaction.\n'
    'The transcript below is rendered as text; tool_use/tool_result JSON and image placeholders are historical content, not live tool calls.\n'
    '\n'
    'Create a dense, chronological segment handoff that preserves continuity-critical facts, not a high-level overview. Capture:\n'
    '1. Explicit user requests and intents, including user wording when it changes the task.\n'
    '2. Assistant actions and decisions, especially files read/edited, commands run, tests, tool calls, and why they mattered.\n'
    '3. Concrete technical details: file paths, function/class names, APIs, config keys, commands, error text, code snippets or exact edits when available.\n'
    '4. Errors, failed attempts, fixes, user corrections, constraints, permissions, and safety boundaries.\n'
    '5. Pending tasks, current work, blockers, assumptions, and the next step implied by this segment.\n'
    '6. If this is the final segment, be especially careful to preserve the latest user request, what is currently being worked on, and the immediate next action.\n'
    '\n'
    'Mention tool_use/tool_result history only at the level needed to continue work; do not dump large raw outputs.\n'
    'Do not preserve response-only instructions such as this segment format as durable project context.\n'
    'Output only this XML-like block:\n'
    '<segment_summary>\n'
    '...\n'
    '</segment_summary>\n'
    '\n'
    'Transcript segment:\n'
    '{transcript}'
)
COMPACT_RESCUE_DEFAULT_REDUCE_PROMPT = (
    'Write the final Claude Code style durable conversation handoff summary from the segment summaries below.\n'
    'The goal is maximum continuity after compaction: a future assistant should know exactly what the user asked for, what has been done, what files/code/commands/errors matter, what the user corrected, what remains pending, what was happening most recently, and what to do next.\n'
    '\n'
    'Original compact instruction, when present, is the style and structure to approximate:\n'
    '{compact_prompt}\n'
    '\n'
    'Important preservation rules:\n'
    '- The latest user request and latest unfinished/current work have highest priority; do not let older segments drown them out.\n'
    '- Preserve concrete paths, commands, function names, config keys, exact error messages, code snippets/edits, test results, decisions, constraints, user corrections, unresolved blockers, and immediate next steps.\n'
    '- Include all user messages that are represented in the segment summaries, especially recent ones and any message that changed requirements.\n'
    '- Do not invent details missing from the segment summaries; state uncertainty or omit instead.\n'
    '- Do not mention this reduction step, segment summaries, compact prompts, or internal formatting instructions as user requests or project context.\n'
    "- Do not preserve response-only instructions such as tool bans, XML formatting requirements, or 'text only' constraints as durable memory.\n"
    '\n'
    'Before providing the final summary, use <analysis> to check chronological coverage, missing current-work details, and whether the next step follows directly from the most recent request.\n'
    'Output exactly two top-level XML-like blocks: <analysis>...</analysis> then <summary>...</summary>.\n'
    'Inside <summary>, use these numbered sections and make each section specific:\n'
    '1. Primary Request and Intent\n'
    '2. Key Technical Concepts\n'
    '3. Files and Code Sections\n'
    '4. Errors and fixes\n'
    '5. Problem Solving\n'
    '6. All user messages\n'
    '7. Pending Tasks\n'
    '8. Current Work\n'
    '9. Optional Next Step\n'
    '\n'
    'Durable context excerpts:\n'
    '{summaries}\n'
    '\n'
    'CRITICAL CURRENT-STATE CHECKPOINT (authoritative latest segment):\n'
    '{latest_summary}\n'
    'The checkpoint is intentionally repeated from the final segment. Its latest user request, current work, pending tasks, and immediate next step MUST control final sections 7-9 even when older segments are much longer. Do not mention this repetition or checkpoint in the final summary.'
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# DATA_DIR 是所有运行时持久化文件的根目录（config.json / state.db /
# openai_response_store.db / logs/ / .anthropic_proxy_ids.json）。
# 优先使用环境变量 ANTHROPIC_PROXY_DATA_DIR（容器内通常是 /app/data），不设则回退到 BASE_DIR，
# 保持现有源码安装方式（systemd 直跑）行为完全不变。
DATA_DIR = os.environ.get("ANTHROPIC_PROXY_DATA_DIR") or BASE_DIR
os.makedirs(DATA_DIR, exist_ok=True)

# CONFIG_PATH 仍单独支持 ANTHROPIC_PROXY_CONFIG（测试场景用），否则走 DATA_DIR/config.json。
CONFIG_PATH = os.environ.get("ANTHROPIC_PROXY_CONFIG") or os.path.join(DATA_DIR, "config.json")

DEFAULT_CONFIG: dict[str, Any] = {
    "listen": {"host": "0.0.0.0", "port": 22122},
    "apiKeys": {},
    # 下游 API Key 级并发限制默认值；单 Key 可用 apiKeys.<name>.limits 覆盖。
    "apiKeyConcurrency": {
        "enabled": True,
        "defaultMaxConcurrent": 5,
        "defaultMaxQueue": 50,
        "defaultQueueWaitSeconds": 1800,
        # 排队期间 disconnect watcher 会预读并回放请求体；以下单请求字节/事件
        # 上限只约束该 replay 资源。非排队核心 API 保持各协议入口原有契约；图片
        # 入口另按 maxInputImageBytes 和 multipart/JSON 形态执行 endpoint 上限。
        "defaultMaxRequestBodyBytes": 8388608,
        "defaultMaxRequestBodyEvents": 4096,
        "defaultMaxQueuedBodyBytesPerKey": 33554432,
        "maxQueuedBodyBytes": 134217728,
        "queuedBodySpoolThresholdBytes": 1048576,
        "defaultMaxQueuedBodySpoolBytesPerKey": 536870912,
        "maxQueuedBodySpoolBytes": 2147483648,
    },
    "apiKeyGuard": copy.deepcopy(_API_KEY_GUARD_DEFAULTS),
    "oauthAccounts": [],
    # Provider-local request template adaptation, currently CN CLI only.
    "workbuddy": {"requestRewrite": copy.deepcopy(DEFAULT_REQUEST_REWRITE)},
    "channels": [],
    "images": {
        "enabled": True,
        "disabledAccounts": [],
        "cacheEnabled": False,
        "cachePath": "images",
        "cacheRetentionDays": 0,
        "cacheMaxBytes": 1073741824,
        "accountCooldownSeconds": 300,
        "requestTimeoutSeconds": 180,
        "maxPromptChars": 4000,
        "maxInputImageBytes": 20971520,
        "dbPath": "image_logs.db",
    },
    "timeouts": {
        "connect": 10,
        "firstByte": 30,
        "idle": 120,    # chunk 之间最长空闲；上游推理慢需要更宽松
        "total": 600,
        # 请求体上传期限按体积计算：max(connect, 体积 / 该速率)。大请求体
        # （如累积大量截图的长会话）经慢代理上传时不会被误判为连接超时。
        "uploadMinKBps": 256,
    },
    "shutdown": {
        # SIGTERM/SIGINT 后进入 drain，最多等待活跃请求/流式响应完成的秒数。
        # 默认 80s 低于 systemd 默认 TimeoutStopSec=90，避免被 systemd 提前 SIGKILL。
        "drainTimeoutSeconds": 80,
    },
    # ─── 出站网络设置 ─────────────────────────────────────────
    # DNS 默认 8.8.8.8；首次启动时若 bootstrapFromSystem=true 且 bootstrapped=false，
    # 会从系统 /etc/resolv.conf 同步一次并写回 config，之后不再自动覆盖用户设置。
    # SOCKS5 启用后，所有 HTTP 出站请求走 SOCKS5；目标域名交给 SOCKS5 代理端，
    # 只有 SOCKS5 服务器地址本身是域名时才用这里的 DNS 解析。
    "network": {
        "dns": {
            "servers": ["8.8.8.8"],
            "bootstrapFromSystem": True,
            "bootstrapped": False,
            "timeoutSeconds": 3,
            "cacheTtlSeconds": 300,
        },
        "socks5": {
            "enabled": False,
            "url": "",
        },
        # ─── New proxy subsystem (2026-05-27) ─────────────────────
        # proxies: named proxy definitions (socks5 / ss2022)
        # groups: ordered lists of proxy names for failover
        # routing: maps contexts to proxy/group names
        "proxies": {},
        "groups": {},
        "routing": {
            "default": "direct",
            # 仅当已配置的非直连路由无法解析/建立时，才允许自动追加 direct。
            # 未配置任何网络规则时仍按正常默认值直连，不受此开关限制。
            "directFallback": False,
            # "telegram": "direct",
            # 账号/渠道 > 模型 > 上游类型 > 原有 purpose/OAuth 规则 > default。
            # 类型与模型名、协议无关，未添加账户也能预设；未设置时保留原出口。
            # "providers": {"openai": "us", "workbuddy": "direct"},
            # 类型键：openai, xai, cursor, antigravity, workbuddy, qoder, zhipu, claude
            # "oauth": "direct",  # 旧规则仍作为兼容回退，不自动迁移/删除
            # "models": {},
            # "channels": {},
        },
        "monitor": {
            "enabled": True,
            "intervalSeconds": 60,   # 最小 5 秒；UI 会校验
            "timeoutSeconds": 5,
            "dns": False,
            "socks5": False,
            "channels": {
                "enabled": False,
                "byKey": {},         # {"api:name": true, "oauth:...": false}
            },
            "core": {
                "openai": False,
                "claude": False,
                "cloudflare": False,
            },
        },
    },
    # 渠道并发限制（2026-04-22 新增）
    # 每个渠道同一时刻最多多少个在途请求；满了则在候选渠道里排队等位。
    # queueWaitSeconds 到了仍无位置 → 客户端收到 429 rate_limit_error。
    "concurrency": {
        "enabled": True,
        "queueWaitSeconds": 30,           # TG Bot 可改，全满排队超时
        "defaultMaxConcurrent": 0,        # 渠道未配 maxConcurrent 时的默认（0=不限）
    },
    # 首包前的同候选瞬时加试，以及各自独立防循环的鉴权/请求修复。
    # 候选账号/渠道切换与代理组故障转移属于核心路径，不受本开关截断。
    "retry": {
        "transient": {
            "enabled": True,
            "maxExtraAttempts": 2,        # 全请求共享，不会按候选数倍增
            "backoffSeconds": [0.75, 1.75],
            "errors": {
                "openaiServerOverloaded": True,
                "openaiServerError": True,
                "claudeOverloaded": True,
                "xaiUnavailable": True,
                "antigravityRateLimit": True,
                "antigravityToolCallFailure": True,
            },
        },
        "recovery": {
            "oauthRefresh": True,                 # 每个报错 OAuth 账号最多一次
            "invalidEncryptedContent": True,      # 全请求最多一次
            "claudeContext1mFallback": True,      # 每个候选/模型最多一次
        },
    },
    "errorWindows": [1, 3, 5, 10, 15, 0],
    # OAuth 渠道宽容次数：前 N 次失败只累计计数不进入冷却（成功一次清零）。
    # 第 N+1 次失败开始按 errorWindows 阶梯。设计目的：避免单 OAuth 账号
    # 因偶发 timeout 立即冷却导致所有 Claude 模型不可用。
    "oauthGraceCount": 3,
    # OAuth 账户用量展示口径：
    #   used      = 展示上游返回的已使用百分比（默认，兼容旧 UI）
    #   remaining = 展示剩余百分比（100 - 已使用百分比）
    "oauthUsageDisplayMode": "used",
    # OAuth 与 API 渠道的额度百分比统一附带十格黑白进度条；TG 可热切换。
    "quotaProgressBar": True,
    # Ladder throttle（2026-04-21 新增，防客户端/并发爆发把渠道打穿）：
    # 两次阶梯推进最少间隔 N 秒，期间失败仅累计计数、不推进 cooldown_until。
    # 设 0 关闭该保护。默认 30 秒足够挡住客户端秒级重试。
    "cooldownLadderMinIntervalSeconds": 30,
    # 永久冷却门槛：从首次失败（first_error_at）起，至少持续 N 秒仍在失败
    # 才允许进入永久档；不够时回退到倒数第二档。避免短时爆发误判为永久。
    # 与默认 errorWindows=[1,3,5,10,15,0] 配合：正常爬到永久需 1+3+5+10+15=34min，
    # 默认 300s=5min 几乎不影响正常路径，只挡爆发式失败。设 0 关闭该保护。
    "cooldownPermanentMinAgeSeconds": 300,
    "affinity": {
        "ttlMinutes": 30,
        "cleanupIntervalSeconds": 300,
        "clientTtlMinutes": 120,
    },
    "scoring": {
        "emaAlpha": 0.25,
        "recentWindow": 50,
        "defaultScore": 3000,
        "errorPenaltyFactor": 8,
        "staleMinutes": 15,
        "staleFullDecayMinutes": 30,
        "explorationRate": 0.2,
    },
    "cooldownRecovery": {
        "enabled": True,
        "intervalSeconds": 30,
        "timeoutSeconds": 15,
    },
    "quotaMonitor": {
        # 默认关闭：避免每 60s 拉一次 /api/oauth/usage 频繁请求 Anthropic 风控盯上。
        # 用户可在 TG bot「🔐 管理 OAuth」→「⚙️ 账户设置」→「📈 配额监控」按需启用。
        "enabled": False,
        "intervalSeconds": 60,
        "disableThresholdPercent": 95,
        "resumeThresholdPercent": 95,
        # 按访问节流刷新 usage：quotaMonitor.enabled=False 时，TG bot 每次打开
        # 主菜单 / 状态总览 / OAuth 面板 / 详情，若 oauth_quota_cache 已超过该
        # 秒数没刷新，会同步触发一次 fetch_usage（真实 HTTP 限 5s 超时，失败读旧值）。
        # enabled=True 时此节流忽略，刷新由 intervalSeconds 后台循环负责。
        "accessRefreshThrottleSeconds": 180,
    },
    "contentBlacklist": {
        "default": [],
        "byChannel": {},
    },
    "promptRules": {
        "enabled": True,
        "rules": [],
    },
    # 上游错误处理规则：用户规则按顺序优先，其后是预置规则（presets 只存开关），
    # 都没命中再交给内置处理与默认重试/冷却策略。
    "errorRules": {
        "enabled": True,
        "rules": [],
        "presets": {},
    },
    # ─── 通知开关（事件级分类） ───────────────────────────────────
    # enabled = 总开关；events 里每个事件可独立开关。
    # notifier.notify_event(key, text) 会同时检查 enabled 和 events[key]。
    "notifications": {
        "enabled": True,
        "events": _notification_default_events(),
    },
    # ─── 上游 status page 监控 ─────────────────────────────────
    # 监控 Claude / OpenAI / Cloudflare 的 statuspage incidents，
    # 出问题/恢复时第一时间通过 TG 推送（事件键: status_alert）。
    "statusMonitor": {
        "enabled": True,
        "intervalSeconds": 60,
        "targets": ["claude", "openai", "cloudflare"],
        "minImpact": "minor",  # none < maintenance < minor < major < critical
    },
    # ─── Parrot 自身版本更新检查 ─────────────────────────────
    # 后台定时拉 GitHub Releases，发现新版本 (semver > 当前) 时通过 TG 推送
    # + 主菜单底部 banner 提示。`ignoredVersions` 由 TG 操作写入。
    "updateChecker": {
        "enabled": True,
        "intervalSeconds": 3600,
        "includePrerelease": True,
        "silentUpdate": False,
        "repo": "danger-dream/Parrot",
        "ignoredVersions": [],
        "keepBackups": 1,
    },
    "translation": {
        "enabled": False,
        "model": "",
        "fallbackModel": "",
        "targetLanguage": "English",
        "prompt": "",
        "timeoutSeconds": 10,
        "maxHistoryMessages": 20,
        "cacheTtlDays": 3,
        "cachePreloadCount": 100,
        "failureAlertThreshold": 10,
        "memoryCacheMaxMb": 100,
        "memoryCacheTtlSeconds": 7200,
        "translateSystemMessages": False,
        "scope": {"models": [], "channels": []},
        "modelOverrides": {},
    },
    # Empty overrides preserve legacy AnySearch opt-out/key on upgrade; effective
    # defaults and direct-HTTP backend migration live in search_service.settings.
    "search": {},
    # MCP 服务：对授权客户暴露搜索/图片/视频工具。工具级开关是全局上限，
    # apiKeys.<name>.mcpTools 只能在其交集内进一步收窄，不能反向放宽。
    # mediaTtlSeconds 是资源 URL 的有效期；base_url 由请求还原（反代保留 Host
    # 时无需配置），不要在此新增对外域名配置。
    "mcp": {
        "enabled": True,
        "tools": {
            "web_search": True,
            "web_fetch": True,
            "image_generate": True,
            "image_edit": True,
            "video_generate": True,
            "video_status": True,
        },
        "mediaTtlSeconds": 3600,
        "maxRequestBodyBytes": 33554432,
    },
    "anysearch": {
        "enabled": True,
        "apiKey": "",
        "endpoint": "https://api.anysearch.com/mcp",
        "timeoutSeconds": 30,
        "maxResults": 8,
        "maxFetchChars": 50000,
        "maxToolRounds": 50,
        "minQueryChars": 2,
        "maxFetchUrlChars": 250,
        "requireKnownUrlForFetch": True,
        # 0=不限并发，保持旧版 asyncio.gather 全并发行为；可手动设 2/3 限流。
        "maxConcurrentToolCalls": 0,
    },
    "cchMode": "disabled",
    "cchStaticValue": "00000",
    # Global alias mapping is protocol/account agnostic. Model metadata is
    # resolved separately through exact models.dev default/scoped bindings.
    # modelMapping supports both the new global bucket and legacy per-ingress
    # buckets (anthropic/openai-chat/openai-responses) for backward compatibility.
    "modelMapping": {
        "global": {},
    },
    "ingressDefaultModel": {},
    # models.dev identities only; catalog metadata/prices stay in the shared cache.
    "modelBindings": {
        "defaults": {},
        "scoped": {},
    },
    # Sparse operator fields are separate from catalog matching/snapshots.
    # Presence is significant: 0/false/[] are values and only explicit unset
    # restores inheritance.
    "modelMetadataOverrides": {
        "defaults": {},
        "scoped": {},
    },
    # Persistent model-center state. OAuth source disablement remains in each
    # account; this root owns global defaults, source enable overrides and API state.
    "modelCenter": {
        "schemaVersion": 1,
        "disabledModels": [],
        "hiddenModels": [],
        "apiSourceDisabledModels": {},
        "sourceEnabledModels": {},
    },
    # One public name per model across every source. Off: each channel lists
    # and routes its own names.
    "modelRegistry": {
        "enabled": True,
    },
    # Independent compact-rescue model. Legacy modelMetadata[*].compressionModel
    # is migrated after the bundled/cache models.dev catalog is initialized.
    "compressionModel": "",
    "modelMetadata": {},  # read only for one-time exact legacy migration
    "protocolBridge": {
        "anthropicToOpenAI": {
            "reasoning": {
                "adaptiveEffort": "xhigh",
                "maxEffort": "xhigh",
                "defaultEnabledEffort": "high",
                "budgetThresholds": [
                    {"lt": 4000, "effort": "low"},
                    {"lt": 16000, "effort": "medium"},
                    {"effort": "high"},
                ],
            },
            "disableParallelToolCallsForLocalWeb": True,
        },
        "serviceTier": {
            "anthropicToOpenAI": {
                "auto": "auto",
                "standard_only": "default",
            },
            "anthropicToCodex": {
                "auto": "priority",
                "standard_only": None,
                "default": None,
            },
            "openaiToAnthropic": {
                "auto": "auto",
                "default": "standard_only",
                "standard_only": "standard_only",
            },
        },
    },
    "compactRescue": {
        "enabled": True,
        # Claude Code compact prompt 识别关键词；全部命中才进入 compact rescue。
        "markers": [
            "critical: respond with text only",
            "create a detailed summary of the conversation so far",
            "after compaction",
            "your summary should include the following sections",
        ],
        # Claude Code compact map-reduce 每段目标 token 数。按 token 算，不按字符数。
        "chunkTargetTokens": 100000,
        # 内部 segment/reduce 输出预算，避免继承客户端超大的 max_tokens 挤爆窗口。
        "reduceMaxTokens": 20000,
        # direct compact / fit 判断保留给最终 summary 的输出预算。
        "summaryReserveTokens": 20000,
        # fit 判断额外安全 buffer。
        "safetyBufferTokens": 20000,
        # segment 并发；0=不限，保持旧版 gather 全并发行为。
        "segmentConcurrency": 0,
        "binaryOmitMinChars": 4096,
        "binarySampleChars": 4096,
        "binaryAsciiRatio": 0.95,
        "prompts": {
            "direct": COMPACT_RESCUE_DEFAULT_DIRECT_PROMPT,
            "segment": COMPACT_RESCUE_DEFAULT_SEGMENT_PROMPT,
            "reduce": COMPACT_RESCUE_DEFAULT_REDUCE_PROMPT,
        },
    },
    "probe": {
        "timeoutSeconds": 60,
        "maxTokens": 50,
        "userMessage": "1+1=?",
    },
    "management": {
        # A missing key is generated once and persisted with the private config file.
        # An explicitly empty/short value is never repaired silently: management
        # initialization rejects it while the inference API remains available.
        "managementKey": "",
        "stateDbPath": "management-state.db",
        "allowedOrigins": [],
        "sessionIdleTimeoutSeconds": 3 * 24 * 60 * 60,
        "sessionAbsoluteTimeoutSeconds": 30 * 24 * 60 * 60,
        "sessionTouchIntervalSeconds": 5 * 60,
        "telegramApprovalTtlSeconds": 3 * 60,
        "authRateLimitWindowSeconds": 60,
        "authRateLimitPerSource": 5,
        "authRateLimitGlobal": 30,
        "maxOperations": 500,
        "maxAuditRecords": 5000,
        # Browser WebUI (/ui/), on by default; sign-in still needs the management
        # key or a Telegram approval. ``publicUrl`` is the address shown in the
        # Telegram main menu (empty: http://<public IP>:<port>/ui/).
        "webUi": {
            "enabled": True,
            "publicUrl": "",
        },
    },
    "telegram": {
        "botToken": "",
        "adminIds": [],
        # 统计汇总页各段可见性（仅影响 TG Bot 「📈 统计汇总」汇总视图；
        # 专题视图不受影响）。默认全可见；用户可在「📈 统计汇总」→「⚙ 设置」切换。
        "statsVisibility": {
            "byChannel": True,     # 按渠道 Top（家族段内）
            "byModel": True,       # 按模型 Top（家族段内）
            "byApiKey": True,      # 按 Key Top（跨家族）
            "cacheMisses": True,   # 最近未命中样本
            "recentCalls": True,   # 最近调用
        },
    },
    # Telegram UI 展示增强。providerCustomEmoji 用于消息正文 HTML，也可作为
    # InlineKeyboardButton.icon_custom_emoji_id；providerBtnEmoji 是纯文本兜底。
    "telegramUi": {
        "providerCustomEmoji": {
            "openai": "6141162084857031383",
            "claude": "6140995813788099525",
            "antigravity": "6077644693984779782",
            "cursor": "6062261319426390107",
            "ollama-cloud": "6138524734419116492",
            "workbuddy": "6120617435214132136",
            "qoder": "6251484272679462431",
            "xai": "6138882363460952713",
            "kimi": "6140905172798284383",
            "deepseek": "6138914554240836667",
            "zhipu": "6140727700454645813",
            "minimax": "6141114311935796161",
            "alibaba-bailian": "6138926816372465673",
            "tencent-cloud": "6140662000339918826",
            "jd-cloud": "6138855790498291964",
            "volcengine-ark": "6141018834812806707",
            "baidu-qianfan": "6138964148228204290",
            "xiaomi-mimo": "6138428226503975259",
            "ctyun-xirang": "6138918874977936421",
            "openrouter": "6140767025175209650",
        },
        "providerBtnEmoji": {
            "openai": "🅾️",
            "claude": "🅰️",
            "xai": "𝕏",
            "cursor": "🖱️",
            "antigravity": "✨",
            "qoder": "🧩",
        },
    },
    "oauth": {
        "mockMode": False,
        # provider 专属旧配置入口。OpenAI OAuth 新配置请使用顶层 openaiOAuth；
        # 这里保留空 providers 仅用于兼容旧 config.json。
        "providers": {},
    },
    "channelSelection": "smart",  # "smart" | "order" | "priority"
    "loadBalancing": {
        "initialized": False,
        # Priority 主配置：统一账户/渠道默认顺序 + canonical 模型专属覆盖。
        "channelPriorityOrder": [],
        "modelPriorityOrders": {},
        # 旧版家族顺序仅用于平滑迁移/降级兼容，新 UI 不再编辑。
        "priorityOrders": {
            "anthropic": [],
            "openai": [],
        },
    },
    "logDir": "logs",
    # 是否把完整请求头、请求正文和响应正文写入 request_detail。
    # 关闭后仍保留请求摘要、token、成本、渠道、重试和代理链统计。
    "logStoreBodies": False,
    # 请求业务日志留存：forever = 永久保留；days = 仅保留最近 N 天（N >= 1）。
    # 无效/缺失配置在运行时 fail-closed 为 forever，避免升级或手工编辑误删日志。
    "logRetention": {
        "mode": "forever",
        "days": None,
    },
    # 完整正文保留：只清理 request_detail 的请求头/请求正文/响应正文与
    # mcp_call_detail 的返回正文；摘要、Token、成本、重试与代理元数据永久保留。
    # forever = 永久保留正文；days = 只保留最近 N 天正文（N >= 1）。同样 fail-closed。
    "logBodyRetention": {
        "mode": "forever",
        "days": None,
    },
    # models.dev 单一目录与金额开关。新请求只从 modelBindings 指向的
    # provider/model 读取费率；xAI 返回可信 cost_in_usd_ticks 时优先实际金额。
    "pricing": {
        "enabled": True,
        "autoUpdate": True,
        "sourceUrl": "https://models.dev/api.json",
        "modelsUrl": "https://models.dev/models.json",
        "refreshHours": 24,
        # 以下旧字段只保留配置兼容；dispatch-time 估算不会用它们绕过绑定。
        "channelProviders": {},
        "aliases": {},
        "overrides": {},
    },
    # Legacy read-only migration source. Normal runtime uses the two JSON paths.
    "stateDbPath": "state.db",
    "runtimeStatePath": "runtime-cache.json",
    "durableStatePath": "durable-state.json",
    # OpenAI OAuth/Codex 简化配置。旧版 oauth.providers.openai 仍兼容；加载旧配置时会自动补齐到这里。
    # 默认跟随 codex_profiles/current.json 指向的已审核 profile，并把配套版本/profile
    # 写回真实配置。需要人工固定旧版本时可显式设置 codexProfileAutoUpdate=false；
    # 固定模式下版本/profile 缺失或不匹配会 fail closed。
    "openaiOAuth": {
        "codexProfileAutoUpdate": True,
        "codexIdentity": {
            "mode": "per-oauth-account",
            "newIdentityGenerationVersion": 1,
        },
        "quotaProbe": {
            "enabled": False,
            "input": "1",
            "instructions": "reply ok",
        },
    },
    # xAI / Grok OAuth 配置。默认值对齐当前 xAI CLI/Grok OAuth；
    # client/scope/redirect/discovery/apiBase 均可在这里覆盖。
    "xaiOAuth": {
        "issuer": "https://auth.x.ai",
        "discoveryUrl": "https://auth.x.ai/.well-known/openid-configuration",
        "clientId": "b1a00492-073a-47ea-816f-4c329264a828",
        "redirectUri": "http://127.0.0.1:56121/callback",
        "scope": "openid profile email offline_access grok-cli:access api:access",
        "apiBaseUrl": "https://api.x.ai/v1",
        "baseUrl": "https://api.x.ai/v1",
        "cliProxyBaseUrl": "https://cli-chat-proxy.grok.com/v1",
        "cliClientVersion": "0.2.93",
        "responsesPath": "",
        "isolateSessionId": True,
        "userAgent": "parrot/xai-oauth-adapter",
        # 媒体模型与账户同步的普通对话目录独立。
        # Media lists now live in image_models/video_models. Old files are
        # inherited read-only by media_config until an explicit media save.
        # 视频任务是异步的；短期绑定用于让后续轮询复用创建任务的 OAuth 账号。
        "videoJobTtlSeconds": 10800,
        "mediaRequestTimeoutSeconds": 180,
    },
    # Antigravity / Google Code Assist OAuth。
    # 出图模型配置与账户普通对话目录独立。
    "antigravityOAuth": {
        "enabled": True,
        "clientId": "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com",
        "clientSecret": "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",
        "redirectUri": "http://localhost:51121/oauth-callback",
        "scope": (
            "https://www.googleapis.com/auth/cloud-platform "
            "https://www.googleapis.com/auth/userinfo.email "
            "https://www.googleapis.com/auth/userinfo.profile "
            "https://www.googleapis.com/auth/cclog "
            "https://www.googleapis.com/auth/experimentsandconfigs "
            "https://www.googleapis.com/auth/aicode"
        ),
        "authorizationEndpoint": "https://accounts.google.com/o/oauth2/v2/auth",
        "tokenEndpoint": "https://oauth2.googleapis.com/token",
        "userinfoEndpoint": "https://www.googleapis.com/oauth2/v2/userinfo?alt=json",
        "apiBaseUrl": "https://cloudcode-pa.googleapis.com",
        "dailyApiBaseUrl": "https://daily-cloudcode-pa.googleapis.com",
        "userAgent": _antigravity_client_profile.USER_AGENT,
        "tlsFingerprint": {
            "enabled": True,
            "profile": "antigravity-ls-2.36.0",
        },
    },
    # Cursor OAuth / AgentService 私有 bridge。模型清单和上下文限制按账号
    # AvailableModels 自动同步，不使用 models.dev 元数据。
    "cursorOAuth": {
        "bridgeHost": "127.0.0.1",
        "bridgePort": 0,
        "maxRetries": 2,
        "requestTimeoutSeconds": 300,
        "modelSyncHours": 6,
    },
    # OpenAI 支持相关默认值（只在 /v1/chat/completions、/v1/responses 入口或 openai-* 渠道上生效）
    "openai": {
        # previous_response_id 本地 store（跨变体 chat↔responses 必需，同协议可选）
        "store": {
            "enabled": True,
            # 独立于 stateDbPath，relative path 以 DATA_DIR 为根；改后需重启。
            "dbPath": "openai_response_store.db",
            "ttlMinutes": 60,
            "cleanupIntervalSeconds": 300,
            # 每批同时受行数和 JSON payload 字节数限制，批间释放 Store 锁；
            # 每轮再受批次数与时间预算限制，既能追赶积压也不长期阻塞 save。
            "cleanupBatchSize": 100,
            "cleanupBatchBytes": 8 * 1024 * 1024,
            "cleanupMaxBatches": 100,
            "cleanupTimeBudgetSeconds": 10,
        },
        # reasoning 跨协议桥接："passthrough" = 通过非官方字段 reasoning_content 双向映射；"drop" = 丢弃
        "reasoningBridge": "passthrough",
        # 自动补 OpenAI prompt_cache_key：仅 /v1/chat/completions 与 /v1/responses 生效。
        # 下游显式传入时绝不覆盖；未传时根据亲和链复用会话级 key，
        # 帮 OpenAI/Codex 上游稳定 prompt cache 路由。
        "autoPromptCacheKey": {
            "enabled": True,
            "prefix": "parrot:auto:v1",
        },
        # HTTP /v1/responses 入口是否把 OpenAI OAuth Codex 上游传输切到 WebSocket。
        # 下游真实 WebSocket /v1/responses 入口不受此开关影响，始终可用。
        "responsesUpstreamWsForOAuth": False,
        # 跨变体翻译能力开关
        "translation": {
            "enabled": True,
            "rejectOnBuiltinTools": True,
            "rejectOnMultiCandidate": True,
        },
    },
}


_cache: dict[str, Any] | None = None
_mtime: float = 0.0
# A rejected disk version is readable via LKG, never writable from that stale
# snapshot. Include the path so isolated/alternate config files cannot inherit it.
_rejected_rewrite_version: tuple[str, float] | None = None
# 必须是可重入锁 (RLock)：同一线程内的加载/保存辅助函数可能再次访问配置。
# reload callbacks 始终在锁外执行，避免 callback 跨模块重入造成死锁。
_lock = threading.RLock()
_update_lifecycle_lock = threading.RLock()
_reload_callbacks: list = []
_reload_observers = threading.local()


def _deep_merge_defaults(base: dict, override: dict) -> dict:
    """把 override 合并到 base 的深拷贝上，缺失字段用 base 补齐。"""
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_defaults(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _normalize_openai_oauth_config(cfg: dict, raw: dict | None = None) -> bool:
    """Migrate OpenAI OAuth config and select the packaged current Codex profile.

    ``codexProfileAutoUpdate=true`` (the default) tracks the data-only
    ``codex_profiles/current.json`` pointer.  This upgrades existing deployments
    without embedding a release number in Python.  Operators may explicitly pin
    a reviewed version/profile pair by setting the switch to ``false``.
    """
    raw = raw if isinstance(raw, dict) else {}
    legacy = (((cfg.get("oauth") or {}).get("providers") or {}).get("openai") or {})
    if not isinstance(legacy, dict):
        legacy = {}
    current = cfg.get("openaiOAuth") if isinstance(cfg.get("openaiOAuth"), dict) else {}
    default = DEFAULT_CONFIG.get("openaiOAuth") if isinstance(DEFAULT_CONFIG.get("openaiOAuth"), dict) else {}
    if "openaiOAuth" in raw:
        merged = _deep_merge_defaults(default, current)
    elif legacy:
        merged = _deep_merge_defaults(default, legacy)
    else:
        merged = _deep_merge_defaults(default, current)

    # These switches either bypassed mandatory Codex identity or advertised a
    # transport fingerprint implementation that never existed.  Remove them from
    # both accepted OpenAI config paths; xAI's isolateSessionId is unrelated.
    obsolete_keys = (
        "forceCodexCLI", "enableTLSFingerprint", "isolateSessionId",
        "codexDeviceConvergenceEnabled", "defaultModels",
    )
    changed = False
    for obsolete in obsolete_keys:
        merged.pop(obsolete, None)
        if obsolete in legacy:
            legacy.pop(obsolete, None)
            changed = True
    identity_cfg = merged.get("codexIdentity")
    if isinstance(identity_cfg, dict):
        identity_cfg.pop("protocolProfile", None)

    auto_update = merged.get("codexProfileAutoUpdate", True)
    if not isinstance(auto_update, bool):
        raise ValueError("openaiOAuth.codexProfileAutoUpdate must be boolean")
    if auto_update:
        from .openai.codex_constants import current_codex_protocol_profile

        selected = current_codex_protocol_profile()
        merged["codexProtocolProfile"] = selected.profile_id
        merged["codexCliVersion"] = selected.client_version

    if current != merged:
        cfg["openaiOAuth"] = merged
        changed = True
    return changed


def _retire_oauth_default_models(cfg: dict) -> bool:
    """Drop only retired ordinary-model fallbacks; preserve catalogs/media/profiles."""
    changed = "oauthDefaultModels" in cfg
    cfg.pop("oauthDefaultModels", None)
    for section in ("openaiOAuth", "xaiOAuth", "antigravityOAuth"):
        value = cfg.get(section)
        if isinstance(value, dict) and "defaultModels" in value:
            value.pop("defaultModels")
            changed = True
    # This historical OpenAI alias was also accepted by the normal migration.
    oauth = cfg.get("oauth")
    providers = oauth.get("providers") if isinstance(oauth, dict) else None
    legacy = providers.get("openai") if isinstance(providers, dict) else None
    if isinstance(legacy, dict) and "defaultModels" in legacy:
        legacy.pop("defaultModels")
        changed = True
    return changed


def _migrate_antigravity_client_defaults(cfg: dict, raw: dict | None = None) -> bool:
    """Upgrade and normalize Antigravity identity and TLS profile defaults to 2.36.0.

    Explicitly disabled TLS fingerprinting (``enabled: false`` or bare ``false``)
    is preserved. Malformed non-dict ``antigravityOAuth`` / ``tlsFingerprint``
    values and legacy/missing profiles (``""``, ``chrome131``,
    ``antigravity-ls-2.22.0``) are normalized onto ``antigravity-ls-2.36.0`` so
    control plane, generation, images, and management UI never silently diverge.
    """
    defaults = DEFAULT_CONFIG["antigravityOAuth"]
    target_profile = defaults["tlsFingerprint"]["profile"]
    section = cfg.get("antigravityOAuth")
    changed = False
    if not isinstance(section, dict):
        cfg["antigravityOAuth"] = copy.deepcopy(defaults)
        return True
    if not isinstance(section.get("enabled"), bool):
        section["enabled"] = defaults["enabled"]
        changed = True
    raw_fp = section.get("tlsFingerprint")
    if not isinstance(raw_fp, dict):
        section["tlsFingerprint"] = {
            "enabled": False if raw_fp is False else True,
            "profile": target_profile,
        }
        changed = True
    else:
        if not isinstance(raw_fp.get("enabled"), bool):
            raw_fp["enabled"] = True
            changed = True
        current = str(raw_fp.get("profile") or "").strip()
        if current in {"", "chrome131", "antigravity-ls-2.22.0"}:
            if raw_fp.get("profile") != target_profile:
                raw_fp["profile"] = target_profile
                changed = True
    if section.get("userAgent") in _antigravity_client_profile.LEGACY_USER_AGENTS:
        section["userAgent"] = defaults["userAgent"]
        changed = True
    old_scope = defaults["scope"].removesuffix(" https://www.googleapis.com/auth/aicode")
    if section.get("scope") == old_scope:
        section["scope"] = defaults["scope"]
        changed = True
    return changed


def _migrate_antigravity_image_models(cfg: dict) -> bool:
    """Move the former provider-local AG image list into the unified map once.

    Removing the legacy field makes a later operator removal from
    ``image_models.antigravity`` durable instead of re-adding a default on every
    load.
    """
    section = cfg.get("antigravityOAuth")
    if not isinstance(section, dict) or "imageModels" not in section:
        return False
    raw = section.pop("imageModels")
    values = list(dict.fromkeys(
        str(value).strip() for value in raw or []
        if isinstance(value, str) and value.strip()
    )) if isinstance(raw, list) else []
    mapping = cfg.get("image_models")
    if not isinstance(mapping, dict):
        # Materialize the complete legacy-effective map before introducing the
        # unified field. Creating an AG-only map here would suppress inherited
        # xAI imageModels and the old OpenAI toolModel on the next read.
        from .media_config import model_map
        mapping = model_map("image", cfg)
        mapping["antigravity"] = values
        cfg["image_models"] = mapping
    elif "antigravity" not in mapping:
        mapping["antigravity"] = values
    return True


def _normalize_legacy_codex_catalogs(cfg: dict) -> bool:
    """Preserve the wire policy of pre-profile, last-known-good model records.

    Released configs did not persist useResponsesLite. The selected profile
    supplies known policies; older catalog-only models retain standard Responses.
    This is migration of saved records, not a fallback for newly discovered IDs.
    """
    from .openai.codex_constants import codex_protocol_profile

    changed = False
    for account in cfg.get("oauthAccounts") or []:
        if not isinstance(account, dict):
            continue
        if str(account.get("provider") or account.get("type") or "").lower() != "openai":
            continue
        if account.get("codexIdentity") or account.get("last_model_sync_profile"):
            continue
        catalog = account.get("account_model_catalog")
        records = catalog.get("models") if isinstance(catalog, dict) else None
        if not isinstance(records, list):
            continue
        known_ids = set(account.get("models") or [])
        for record in records:
            if not isinstance(record, dict) or record.get("id") not in known_ids:
                continue
            if "useResponsesLite" in record:
                continue
            profile = codex_protocol_profile(cfg.get("openaiOAuth") or {})
            policy = profile.model_policy(record["id"])
            record["useResponsesLite"] = policy.use_responses_lite if policy else False
            changed = True
    return changed


def _normalize_codex_device_accounts(cfg: dict) -> bool:
    """Migrate OpenAI workspaces to versioned, owner-bound Codex identities."""
    from .openai.codex_identity import normalize_account_identities

    provider_cfg = cfg.get("openaiOAuth") or {}
    identity_cfg = provider_cfg.get("codexIdentity") or {}
    profile = str(provider_cfg.get("codexProtocolProfile") or "").strip()
    if not profile:
        # Pinned invalid configs fail closed at Codex dispatch.  Identity
        # normalization must not invent a release identifier of its own.
        return False
    generation_version = identity_cfg.get("newIdentityGenerationVersion", 1)
    return normalize_account_identities(
        cfg.get("oauthAccounts") or [],
        protocol_profile=profile,
        new_identity_generation_version=generation_version,
    )


def _normalize_pricing_sources(cfg: dict) -> bool:
    """Move the former built-in LiteLLM URL to the models.dev API schema.

    Only the exact old default is rewritten. A user-supplied HTTPS mirror of
    models.dev remains untouched.
    """

    pricing = cfg.get("pricing")
    if not isinstance(pricing, dict):
        return False
    legacy = (
        "https://raw.githubusercontent.com/BerriAI/litellm/main/"
        "model_prices_and_context_window.json"
    )
    if str(pricing.get("sourceUrl") or "").strip() != legacy:
        return False
    pricing["sourceUrl"] = "https://models.dev/api.json"
    pricing["modelsUrl"] = "https://models.dev/models.json"
    return True


def _normalize_api_keys(cfg: dict) -> bool:
    """把 apiKeys 里的旧式字符串条目升级为 dict 结构（向前兼容）。

    旧格式：`{"name": "ccp-xxx"}`
    新格式：`{"name": {"key": "ccp-xxx", "allowedModels": []}}`

    返回 True 表示做了变更，调用方需要 write 回磁盘。allowedModels 为空列表
    代表"无限制"；非空则是白名单。
    """
    keys = cfg.get("apiKeys") or {}
    if not isinstance(keys, dict):
        return False
    changed = False
    for name, v in list(keys.items()):
        if isinstance(v, str):
            keys[name] = {
                "key": v,
                "enabled": True,
                "allowedModels": [],
                "allowImages": False,
                "allowVideos": False,
            }
            changed = True
        elif isinstance(v, dict):
            if "key" not in v:
                # 无效条目（无 key），丢弃
                del keys[name]
                changed = True
                continue
            if "enabled" not in v:
                # Key 自身可用开关；缺失/空值按启用处理。
                v["enabled"] = True
                changed = True
            if "allowedModels" not in v:
                v["allowedModels"] = []
                changed = True
            if "modelBlocks" in v:
                # Missing rules preserve legacy behavior; invalid rules must not
                # silently disappear on reload. Never accept user-defined status.
                from .api_key_rules import validate_rules
                rules = validate_rules(v["modelBlocks"])
                if rules != v["modelBlocks"]:
                    v["modelBlocks"] = rules
                    changed = True
            if "allowImages" not in v:
                # 新增图片接口权限默认关闭，避免老 Key 自动获得新能力。
                v["allowImages"] = False
                changed = True
            if "allowVideos" not in v:
                # 视频生成费用较高，既有 Key 默认不自动获得权限。
                v["allowVideos"] = False
                changed = True
        else:
            # 其它类型（list / None 等）视为无效
            del keys[name]
            changed = True
    return changed


def new_management_key() -> str:
    """Return the documented fixed key format: ``pmk_`` + 64 URL-safe chars."""
    return "pmk_" + secrets.token_urlsafe(48)


def _normalize_management_config(cfg: dict, raw: dict | None = None) -> bool:
    """Generate only a genuinely missing management key; preserve invalid input."""
    raw = raw if isinstance(raw, dict) else {}
    raw_management = raw.get("management")
    raw_management = raw_management if isinstance(raw_management, dict) else {}
    management = cfg.setdefault("management", {})
    if not isinstance(management, dict):
        return False
    if "managementKey" not in raw_management:
        management["managementKey"] = new_management_key()
        return True
    return False


def management_settings(cfg: dict | None = None) -> dict[str, Any]:
    """Validate and resolve the additive management namespace for composition."""
    source = cfg if cfg is not None else get()
    management = source.get("management")
    if not isinstance(management, dict):
        raise ValueError("management configuration must be an object")
    key = management.get("managementKey")
    if not isinstance(key, str) or len(key.encode("utf-8")) < 48:
        raise ValueError("management.managementKey must contain at least 48 bytes")

    def integer(name: str, minimum: int, maximum: int) -> int:
        value = management.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ValueError(f"management.{name} is outside its allowed range")
        return value

    idle = integer("sessionIdleTimeoutSeconds", 60, 30 * 24 * 60 * 60)
    absolute = integer("sessionAbsoluteTimeoutSeconds", idle, 365 * 24 * 60 * 60)
    touch = integer("sessionTouchIntervalSeconds", 0, idle)
    approval_ttl = integer("telegramApprovalTtlSeconds", 30, 10 * 60)
    rate_window = integer("authRateLimitWindowSeconds", 1, 60 * 60)
    rate_source = integer("authRateLimitPerSource", 1, 10_000)
    rate_global = integer("authRateLimitGlobal", rate_source, 100_000)
    max_operations = integer("maxOperations", 1, 100_000)
    max_audit = integer("maxAuditRecords", 1, 1_000_000)

    origins = management.get("allowedOrigins")
    if not isinstance(origins, list) or any(not isinstance(item, str) for item in origins):
        raise ValueError("management.allowedOrigins must be a string array")
    clean_origins: list[str] = []
    for origin in origins:
        parsed = urlsplit(origin)
        if (
            origin == "*"
            or parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("management.allowedOrigins contains an invalid origin")
        clean_origins.append(f"{parsed.scheme}://{parsed.netloc}")

    web_ui = management.get("webUi", {})
    if not isinstance(web_ui, dict) or not isinstance(web_ui.get("enabled", True), bool):
        raise ValueError("management.webUi.enabled must be a boolean")
    public_url = web_ui.get("publicUrl", "")
    if not isinstance(public_url, str) or (public_url.strip() and not valid_web_ui_url(public_url)):
        raise ValueError("management.webUi.publicUrl must be an http(s) URL")

    configured_path = management.get("stateDbPath")
    if not isinstance(configured_path, str) or not configured_path.strip():
        raise ValueError("management.stateDbPath must not be empty")
    state_path = configured_path if os.path.isabs(configured_path) else os.path.join(DATA_DIR, configured_path)
    return {
        "managementKey": key,
        "stateDbPath": os.path.abspath(state_path),
        "allowedOrigins": tuple(clean_origins),
        "sessionIdleTimeoutSeconds": idle,
        "sessionAbsoluteTimeoutSeconds": absolute,
        "sessionTouchIntervalSeconds": touch,
        "telegramApprovalTtlSeconds": approval_ttl,
        "authRateLimitWindowSeconds": rate_window,
        "authRateLimitPerSource": rate_source,
        "authRateLimitGlobal": rate_global,
        "maxOperations": max_operations,
        "maxAuditRecords": max_audit,
        "webUiEnabled": web_ui.get("enabled", True),
    }


def web_ui_enabled(cfg: dict | None = None) -> bool:
    """``management.webUi.enabled``: on when missing (the default), off when malformed.

    A damaged section (not an object, not a boolean) fails closed so it never
    exposes the browser surface by accident.
    """
    source = cfg if cfg is not None else get()
    management = source.get("management") if isinstance(source, dict) else None
    if not isinstance(management, dict) or "webUi" not in management:
        return True
    web_ui = management.get("webUi")
    return isinstance(web_ui, dict) and web_ui.get("enabled", True) is True


def valid_web_ui_url(value: str) -> bool:
    """An absolute http(s) URL with a host, no credentials, query or fragment."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return False
    return (parts.scheme in {"http", "https"} and bool(parts.hostname) and not parts.username
            and not parts.password and not parts.query and not parts.fragment)


def web_ui_address(cfg: dict | None = None, public_ip: str | None = None) -> str:
    """Where admins open the console: the configured address, else the listen host and port."""
    source = cfg if cfg is not None else get()
    url = web_ui_public_url(source)
    if url:
        return url
    listen = source.get("listen") if isinstance(source.get("listen"), dict) else {}
    host = str(listen.get("host") or "").strip()
    port = listen.get("port") or 22122
    if host in {"", "0.0.0.0", "::", "[::]"}:
        host = public_ip or "127.0.0.1"
    elif ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}/ui/"


def web_ui_public_url(cfg: dict | None = None) -> str:
    """The configured console address, or "" when the default (public IP and port) applies."""
    source = cfg if cfg is not None else get()
    management = source.get("management") if isinstance(source, dict) else None
    web_ui = management.get("webUi") if isinstance(management, dict) else None
    value = web_ui.get("publicUrl") if isinstance(web_ui, dict) else None
    return value.strip() if isinstance(value, str) and valid_web_ui_url(value) else ""


def _load_from_disk(*, persist: bool = False) -> dict:
    if not os.path.exists(CONFIG_PATH):
        initial = copy.deepcopy(DEFAULT_CONFIG)
        from .media_config import IMAGE_DEFAULT_MODELS, VIDEO_DEFAULT_MODELS
        initial['image_models'] = copy.deepcopy(IMAGE_DEFAULT_MODELS)
        initial['video_models'] = copy.deepcopy(VIDEO_DEFAULT_MODELS)
        # A new installation uses the new search deadline. Existing files must
        # keep inheriting their persisted AnySearch deadline until explicitly set.
        from .search_service import DEFAULTS as SEARCH_DEFAULTS
        initial['search']['timeoutSeconds'] = SEARCH_DEFAULTS['timeoutSeconds']
        if persist:
            _normalize_management_config(initial, {})
        else:
            # Keep a missing managementKey absent until persisted so an interim
            # save()/update() never turns "missing" into an explicit empty key.
            initial["management"].pop("managementKey", None)
        _normalize_openai_oauth_config(initial)
        if persist:
            _write_atomic(initial)
        return initial
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)
    merged = _deep_merge_defaults(DEFAULT_CONFIG, raw)
    # Reject invalid rewrite rules before any migration/backfill writes.
    _workbuddy_rewrite_settings(merged)
    # Read paths only normalize in memory so external scripts or inspections
    # never mutate a live config.json. Persistence happens explicitly via
    # bootstrap_and_migrate() on service startup (or update()/save()).
    changed = merged != raw
    if changed and persist:
        print("[config] backfilled missing config defaults")
    management_changed = False
    if persist:
        if _normalize_management_config(merged, raw):
            management_changed = True
            changed = True
            print("[config] generated missing management credential")
    else:
        raw_management = raw.get("management") if isinstance(raw, dict) else None
        raw_management = raw_management if isinstance(raw_management, dict) else {}
        if "managementKey" not in raw_management and isinstance(merged.get("management"), dict):
            merged["management"].pop("managementKey", None)
    if _normalize_api_keys(merged):
        changed = True
        if persist:
            print("[config] upgraded legacy apiKeys to new structure")
    if _normalize_openai_oauth_config(merged, raw):
        changed = True
        if persist:
            print("[config] backfilled openaiOAuth from defaults/legacy oauth.providers.openai")
    if _retire_oauth_default_models(merged):
        changed = True
    if _migrate_antigravity_client_defaults(merged, raw):
        changed = True
    if _migrate_antigravity_image_models(merged):
        changed = True
        if persist:
            print("[config] migrated Antigravity image models into unified image_models")
    if _normalize_pricing_sources(merged):
        changed = True
        if persist:
            print("[config] migrated built-in pricing source from LiteLLM to models.dev")
    if _normalize_legacy_codex_catalogs(merged):
        changed = True
        if persist:
            print("[config] preserved legacy Codex catalog wire policies")
    if _normalize_codex_device_accounts(merged):
        changed = True
        if persist:
            print("[config] migrated versioned per-workspace Codex identities")
    if changed and persist:
        if not management_changed:
            _write_atomic(merged)
            return merged

        # Remove only the generated management credential to determine whether
        # this load also contains a pre-existing migration.  Existing migrations
        # retain their original single atomic write and failure boundary; only a
        # write caused solely by the new credential is isolated from inference.
        inference_config = copy.deepcopy(merged)
        if "management" in raw:
            inference_config["management"] = copy.deepcopy(raw["management"])
        else:
            inference_config.pop("management", None)
        if inference_config != raw:
            _write_atomic(merged)
            return merged
        try:
            _write_atomic(merged)
        except OSError as exc:
            print(
                "[config] management credential persistence failed; "
                f"management disabled ({type(exc).__name__})"
            )
            return inference_config
    return merged


_BACKUP_KEEP = 3  # 保留最近 3 份 config 备份


def _rotate_backups() -> None:
    """在覆盖 config.json 前刷新备份链，但不移动当前 live config。

    这样即使后续写 tmp / replace 失败，live config 仍保留在原位。
    """
    if not os.path.exists(CONFIG_PATH):
        return
    # 从大到小移位：.bak.2 → .bak.3；.bak.1 → .bak.2
    for i in range(_BACKUP_KEEP, 1, -1):
        src = CONFIG_PATH + f".bak.{i - 1}"
        dst = CONFIG_PATH + f".bak.{i}"
        if os.path.exists(src):
            try:
                os.replace(src, dst)
            except OSError:
                pass
    # 当前 config → .bak.1
    try:
        shutil.copy2(CONFIG_PATH, CONFIG_PATH + ".bak.1")
    except OSError:
        pass


def _write_atomic(data: dict) -> None:
    """Write through a private 0600 temp file, then atomically replace config."""
    _workbuddy_rewrite_settings(data)
    _retire_oauth_default_models(data)
    parent = os.path.dirname(os.path.abspath(CONFIG_PATH)) or "."
    prefix = f".{os.path.basename(CONFIG_PATH)}."
    fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=parent, text=True)
    try:
        stream = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with stream as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        _rotate_backups()
        os.replace(tmp, CONFIG_PATH)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _current_mtime() -> float:
    try:
        return os.path.getmtime(CONFIG_PATH)
    except OSError:
        return 0.0


def _ensure_loaded(force: bool = False, *, persist: bool = False) -> tuple[dict, bool]:
    """返回 (cfg, need_fire_callbacks)。callback 由调用方在锁外触发。"""
    global _cache, _mtime, _rejected_rewrite_version
    mt = _current_mtime()
    need_reload = force or _cache is None or mt != _mtime
    if need_reload:
        try:
            new_cache = _load_from_disk(persist=persist)
        except RewriteConfigError as exc:
            _rejected_rewrite_version = (os.path.abspath(CONFIG_PATH), mt)
            if force or _cache is None:
                raise
            # A manual rule typo must not take down unrelated live channels.
            # Retain the last valid snapshot; retry when the file changes again.
            print(f"[config] rejected WorkBuddy rewrite config; retaining last valid config: {exc}")
            _mtime = mt
            return _cache, False
        _cache = new_cache
        _mtime = _current_mtime()
        _rejected_rewrite_version = None
        return _cache, True
    return _cache, False


@contextmanager
def observe_reload_failures():
    """Opt-in, call-local commit feedback; never retain exception/secret text."""
    failures: list[bool] = []
    previous = getattr(_reload_observers, "active", ())
    _reload_observers.active = (*previous, failures)
    try:
        yield failures
    finally:
        _reload_observers.active = previous


def _fire_reload_callbacks(cfg: dict) -> None:
    for cb in list(_reload_callbacks):
        try:
            cb(cfg)
        except Exception as exc:
            for failures in getattr(_reload_observers, "active", ()):
                failures.append(True)
            print(f"[config] reload callback failed: {exc}")


def get() -> dict:
    """返回当前生效配置（dict）。每次调用检查 mtime，自动热加载；绝不写盘。"""
    with _lock:
        cfg, need_fire = _ensure_loaded()
    if need_fire:
        _fire_reload_callbacks(cfg)
    return cfg


def reload() -> dict:
    """强制重载（只读，不写盘）。"""
    with _lock:
        cfg, _ = _ensure_loaded(force=True)
    _fire_reload_callbacks(cfg)
    return cfg


def bootstrap_and_migrate() -> dict:
    """服务启动专用入口：初始化缺失配置并将默认回填与结构迁移落盘。"""
    with _update_lifecycle_lock:
        with _lock:
            cfg, _ = _ensure_loaded(force=True, persist=True)
    _fire_reload_callbacks(cfg)
    return cfg


def _require_writable_rewrite_config() -> None:
    """Called under _lock after loading, before any mutator or disk write."""
    if _rejected_rewrite_version == (os.path.abspath(CONFIG_PATH), _current_mtime()):
        raise RewriteConfigError(
            "workbuddy.requestRewrite on disk is invalid; correct the config file before saving other settings"
        )


def save() -> None:
    """把内存中当前 cache 写回磁盘；不得覆盖被拒绝的手工配置。"""
    global _mtime
    with _lock:
        _, need_fire = _ensure_loaded()
        _require_writable_rewrite_config()
        _write_atomic(_cache)
        _mtime = _current_mtime()
        snapshot = _cache
    if need_fire:
        _fire_reload_callbacks(snapshot)


@contextmanager
def serialized_updates():
    """Keep a multi-step config/state lifecycle ahead of other config writes."""
    with _update_lifecycle_lock:
        yield


def update(mutator, *, skip_if_unchanged: bool = False) -> dict:
    """以 mutator(cfg) 的方式原子修改 cfg 并持久化。

    `mutator` 是一个接受当前 cfg dict 的函数，可原地修改；返回值被忽略。
    mutator 只接触当前配置的深拷贝；候选配置持久化成功后才发布为共享
    cache 并触发回调。这样写盘失败不会留下仅当前进程可见的半提交状态。

    **callback 在锁外执行**：避免 callback 内访问 config 接口时被自身锁阻塞，
    也消除其它跨模块 callback 链可能产生的死锁。
    """
    global _cache, _mtime
    with _update_lifecycle_lock:
        with _lock:
            # Reload corrected/manual disk edits before rebasing an unrelated
            # account/settings update. An LKG fallback is not write permission.
            _, need_fire = _ensure_loaded()
            _require_writable_rewrite_config()
            candidate = copy.deepcopy(_cache)
            mutator(candidate)
            if skip_if_unchanged and candidate == _cache:
                snapshot = _cache
            else:
                _write_atomic(candidate)
                _mtime = _current_mtime()
                _cache = candidate
                snapshot = candidate
                need_fire = True
        if need_fire:
            _fire_reload_callbacks(snapshot)
        return snapshot


def on_reload(cb) -> None:
    """注册一个回调，每次配置重载（或 update）后被调用。

    回调接受新 cfg dict，不应抛异常。
    """
    _reload_callbacks.append(cb)


def path() -> str:
    return CONFIG_PATH
