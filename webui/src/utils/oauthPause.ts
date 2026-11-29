import type { Schemas } from '@/api/client'
import { dateTime } from '@/utils/format'

export type Restriction = Schemas['OAuthRestrictionData']
export type PauseTone = 'neutral' | 'orange' | 'red'
export type PauseLines = { reason: string; timing: string; tone: PauseTone }

const WINDOW: Record<string, string> = {
  five_hour: '5 小时', seven_day: '7 天', thirty_day: '30 天', sonnet: 'Sonnet', opus: 'Opus',
}
const POOL: Record<string, string> = {
  cursor_models: 'Cursor Models / Auto', other_models: 'Other Models / API',
  claude_fable: 'Fable', claude_sonnet: 'Sonnet', claude_opus: 'Opus', antigravity_credits: 'GOOGLE_ONE_AI 积分',
}
const LABEL: Record<Restriction['kind'], string> = {
  quota: '额度暂停', cooldown: '冷却中', frozen: '永久冻结', rate_limit: '请求限流',
  validation_required: '上游要求验证', plan_excluded: '套餐不含此模型', provider_restriction: '供应商限制账号',
  account_pause: '账号暂停', rule_pause: '规则暂停', manual_disabled: '手动停用', auth_error: '认证失效',
  provider_disabled: '上游停用', rule_disabled: '规则停用', account_disabled: '账号已停用',
}
const PROVIDER_DISABLE: Record<string, [string, string]> = {
  arrears: ['账户欠费', '充值后手动启用账号。'],
  plan_expired: ['套餐到期或失效', '续订后手动启用账号。'],
  fair_use_limited: ['公平使用限制', '请在官网申请解除，确认后手动启用账号。'],
  key_not_allowed: ['Key 资格不符', '请更换符合套餐要求的模型 Key，然后手动启用账号。'],
}
const HANDLING: Record<Restriction['action'], string> = {
  enable_account: '手动启用账号', update_key: '更新模型 Key', relogin: '重新登录或授权',
  resolve_and_enable: '处理后手动启用', review_account: '请检查账号', verify_quota: '按最新额度与调度状态确认',
  manual_clear: '人工确认并解除', contact_provider: '请在官方客户端确认限制', retry: '届时可再次尝试', check_plan: '确认套餐已开通此模型',
}
const RED: Restriction['kind'][] = ['frozen', 'auth_error', 'provider_restriction', 'provider_disabled', 'rule_disabled', 'validation_required']

export function pauseTone(fact: Restriction): PauseTone {
  return RED.includes(fact.kind) ? 'red' : ['manual_disabled', 'account_disabled'].includes(fact.kind) ? 'neutral' : 'orange'
}
export function pauseLabel(fact: Restriction): string { return LABEL[fact.kind] }
function windowName(id: string): string { return WINDOW[id] || '未识别窗口' }
function poolName(id: string | null | undefined): string { return id ? POOL[id] || '' : '' }

export function pauseReason(fact: Restriction, count = false): string {
  const kind = fact.kind
  const note = poolName(fact.poolId) || (fact.windows || []).map(w => windowName(w.id)).join(' / ') || fact.ruleName
  const reason = kind === 'quota'
    ? fact.reasonCode === 'quota_threshold' ? '额度达到暂停阈值' : fact.reasonCode === 'quota_exhausted' ? '额度用尽' : '额度受限'
    : kind === 'provider_disabled' ? PROVIDER_DISABLE[fact.reasonCode || '']?.[0] || LABEL[kind]
      : kind === 'account_disabled' ? '账号已停用（原因未识别）' : LABEL[kind]
  if (count && fact.modelCount && kind === 'rule_pause') return `${fact.modelCount} 个模型规则暂停`
  if (note) return `${reason} · ${note}`
  if (count && fact.modelCount && kind === 'quota') return `${reason} · ${fact.modelCount} 个模型`
  return count && fact.modelCount ? `${fact.modelCount} 个模型${LABEL[kind]}` : reason
}

function remainingText(totalSeconds: number): string {
  if (totalSeconds < 60) return `${totalSeconds}秒后`
  const totalMinutes = Math.floor(totalSeconds / 60)
  if (totalMinutes < 60) return `${totalMinutes}分后`
  const days = Math.floor(totalMinutes / 1440)
  const hours = Math.floor((totalMinutes % 1440) / 60)
  const minutes = totalMinutes % 60
  if (days > 0) return hours > 0 ? `${days}天 ${hours}小时后` : `${days}天后`
  return minutes > 0 ? `${hours}小时 ${minutes}分后` : `${hours}小时后`
}
function compactClock(at: string, now: number, totalSeconds: number): string {
  const formatted = dateTime(at)
  if (!/^\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(formatted)) return formatted
  if (totalSeconds < 3600) {
    const nowText = dateTime(now)
    if (nowText.slice(0, 5) === formatted.slice(0, 5)) return formatted.slice(6, 11)
  }
  return formatted.slice(0, 11)
}
function clockText(label: string, at: string, now: number, detailed = false): string {
  const target = Date.parse(at)
  if (!Number.isFinite(target)) return `${label}：${dateTime(at)}`
  const ms = target - now
  if (ms <= 0) return `${label}时间已到${detailed ? `（原定 ${dateTime(at)}）` : ''}`
  const totalSeconds = Math.ceil(ms / 1000)
  const rel = remainingText(totalSeconds)
  if (detailed) return `${label}：${rel}（${dateTime(at)}）`
  if (totalSeconds < 60) return `${label}：${rel}`
  return `${label}：${rel}（${compactClock(at, now, totalSeconds)}）`
}
function upstreamTimes(fact: Restriction): string[] {
  return [...new Set([fact.upstreamResetAt, ...(fact.windows || []).map(w => w.upstreamResetAt)].filter((x): x is string => Boolean(x)))]
}
function localLabel(fact: Restriction): string { return fact.scope === 'account' && fact.kind === 'quota' ? '本地截止' : '本地重试' }

export function pauseTiming(fact: Restriction, now = Date.now()): string {
  if (fact.timingVaries) return '各模型时间不同，查看详情'
  if (fact.kind === 'provider_restriction') return '解除时间：官方未提供'
  const clocks = upstreamTimes(fact)
  if (clocks.length > 1) return '各窗口重置时间不同，查看详情'
  if (clocks[0] && !fact.windows?.some(w => !w.upstreamResetAt)) return clockText('官方重置', clocks[0], now)
  if (fact.localRetryAt) return clockText(localLabel(fact), fact.localRetryAt, now)
  if (fact.kind === 'quota') return '重置时间未知'
  if (fact.action === 'retry') return '重试时间未知'
  return `处理：${HANDLING[fact.action]}`
}

export function pauseDetails(fact: Restriction, now = Date.now()): string[] {
  const times: string[] = []
  if (fact.kind === 'provider_restriction') times.push('解除时间：官方未提供')
  else if (fact.windows?.length) {
    for (const w of fact.windows) times.push(`${windowName(w.id)}窗口 · ${w.upstreamResetAt ? clockText('官方重置', w.upstreamResetAt, now, true) : '重置时间未知'}`)
  } else if (fact.upstreamResetAt) times.push(clockText('官方重置', fact.upstreamResetAt, now, true))
  else if (fact.kind === 'quota') times.push('重置时间未知')
  if (fact.localRetryAt && !upstreamTimes(fact).includes(fact.localRetryAt)) times.push(clockText(localLabel(fact), fact.localRetryAt, now, true))
  return times
}

export function pauseScope(fact: Restriction, purpose: 'chat' | 'image' | 'video' = 'chat'): string {
  if (fact.scope === 'account') return purpose === 'chat' ? '此账号的全部对话模型' : `此账号的${purpose === 'image' ? '图片' : '视频'}来源`
  if (fact.scope === 'media') return fact.purpose === 'video' ? '仅此视频来源' : '仅此图片来源'
  if (fact.modelId) return `此账号的 ${fact.modelId}`
  const name = poolName(fact.poolId)
  return [name, fact.modelCount ? `${fact.modelCount} 个已启用模型` : '此账号的模型'].filter(Boolean).join(' · ')
}

export function pauseFollowup(fact: Restriction): string {
  if (fact.kind === 'provider_restriction') return '请在官方客户端确认限制或申诉。本地退避到期不代表官方已解除。'
  if (fact.kind === 'provider_disabled') return PROVIDER_DISABLE[fact.reasonCode || '']?.[1] || '处理后手动启用账号。'
  if (fact.kind === 'quota') return '重置或截止时间到达不代表已恢复，请以最新额度与调度状态为准。'
  if (fact.kind === 'plan_excluded') return '需确认套餐已包含此模型；本地重试时间并非套餐恢复时间。'
  if (fact.action === 'manual_clear') return '没有自动到期，需人工确认并解除。'
  if (fact.action === 'retry') return fact.localRetryAt ? '本地退避到期后可再次尝试，不代表上游已恢复。' : '没有可确认的重试时间，请检查详情。'
  if (fact.action === 'enable_account') return '需手动启用；额度恢复不会自动启用账号。'
  return `${HANDLING[fact.action]}。`
}

export function pauseTitle(facts: readonly Restriction[], now = Date.now(), purpose: 'chat' | 'image' | 'video' = 'chat'): string {
  return facts.map(f => [pauseReason(f), `范围：${pauseScope(f, purpose)}`, ...pauseDetails(f, now), pauseFollowup(f)].join('\n')).join('\n\n')
}

/** Compact status only. Additional gates and exact model/condition details stay in the inspector. */
export function compactPause(facts: readonly Restriction[], now = Date.now()): PauseLines | null {
  if (!facts.length) return null
  const account = facts.find(f => f.scope === 'account')
  const fact = account || facts[0]!
  if (facts.length === 1) return { reason: pauseReason(fact, true), timing: pauseTiming(fact, now), tone: pauseTone(fact) }
  if (account) return { reason: `${pauseReason(account, true)} · 另有 ${facts.length - 1} 项限制`, timing: '多项限制，查看详情',
    tone: facts.some(f => pauseTone(f) === 'red') ? 'red' : pauseTone(account) }
  const parts = [...new Set(facts.map(f => pauseReason(f, true)))]
  return { reason: parts.slice(0, 2).join(' · '), timing: '多项限制，查看详情', tone: facts.some(f => pauseTone(f) === 'red') ? 'red' : pauseTone(fact) }
}

/** Older management responses identify the account gate but not its causing window. */
export function accountRestrictions(a: Pick<Schemas['OAuthAccountSummaryData'], 'restrictions' | 'enabled' | 'disabledReason' | 'disabledUntil' | 'provider' | 'card'>): Restriction[] {
  if (a.restrictions) return a.restrictions
  const r = a.disabledReason
  switch (r) {
    case 'quota': return [{ scope: 'account', kind: 'quota', action: 'verify_quota', localRetryAt: a.disabledUntil }]
    case 'auth_error': return [{ scope: 'account', kind: 'auth_error', action: a.provider === 'zhipu' ? 'update_key' : 'relogin' }]
    case 'user': return [{ scope: 'account', kind: 'manual_disabled', action: 'enable_account' }]
    case 'error_rule': return [{ scope: 'account', kind: 'rule_disabled', action: 'resolve_and_enable' }]
    case '供应商限制': return [{ scope: 'account', kind: 'provider_restriction', action: 'contact_provider', localRetryAt: a.disabledUntil }]
    case 'account_paused': return [{ scope: 'account', kind: a.card?.cooldown.accountPauseRuleName ? 'rule_pause' : 'account_pause', action: 'retry', ruleName: a.card?.cooldown.accountPauseRuleName, localRetryAt: a.disabledUntil }]
    default:
      if (r && a.provider === 'zhipu' && Object.hasOwn(PROVIDER_DISABLE, r)) return [{ scope: 'account', kind: 'provider_disabled', action: 'resolve_and_enable', reasonCode: r }]
      return !a.enabled || r ? [{ scope: 'account', kind: 'account_disabled', action: 'review_account' }] : []
  }
}

export function channelRestrictions(channel: Pick<Schemas['ChannelStatusData'], 'restrictions' | 'cooldowns'>): Restriction[] {
  return [...(channel.restrictions || []), ...channel.cooldowns.flatMap(row => row.restriction ? [row.restriction] : [])]
}

function usageExpiry(it: Pick<Schemas['OAuthUsageItemData'], 'label' | 'note'>): boolean {
  return it.label === '套餐' || it.note === 'resetsAt=最近到期'
}
export function usageTimeTitle(it: Pick<Schemas['OAuthUsageItemData'], 'label' | 'note' | 'resetsAt'>): string {
  if (!it.resetsAt || it.resetsAt.startsWith('9999')) return ''
  return `${usageExpiry(it) ? '到期' : '用量窗口记录的重置时间'}：${dateTime(it.resetsAt)}`
}
export function usageTimeText(it: Pick<Schemas['OAuthUsageItemData'], 'label' | 'note' | 'resetsAt'>, countdown: (at: string) => string): string {
  if (!it.resetsAt || it.resetsAt.startsWith('9999')) return ''
  return usageExpiry(it) ? `${dateTime(it.resetsAt)} 到期` : countdown(it.resetsAt)
}
