<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { Check, CircleCheck, RefreshCw, TriangleAlert } from '@lucide/vue'
import { api } from '@/api/client'
import { confirmAction } from '@/stores/dialogs'
import { toast } from '@/stores/ui'
import { dateTime } from '@/utils/format'
import { useNow } from '@/composables/useNow'
import Badge from '@/components/ui/Badge.vue'
import Btn from '@/components/ui/Btn.vue'
import Modal from '@/components/ui/Modal.vue'
import Skeleton from '@/components/ui/Skeleton.vue'
import { accountPath, errorLine, notifyChanged } from './oauthApi'
import {
  CLAUDE_GRANT_KIND_LABEL,
  CLAUDE_PROGRAM_LABEL,
  CLAUDE_RESULT,
  claudeGrantKind,
  claudeReason,
  pick,
  type CedarGrantKind,
  type ClaudeProgram,
  type ClaudeResetPlan,
  type ClaudeResetResult,
} from './meta'

type Rec = Record<string, unknown>

const props = defineProps<{ open: boolean; accountId: string; name: string }>()
const emit = defineEmits<{ close: [] }>()

const PROGRAMS: ClaudeProgram[] = ['cedar_ember', 'juniper_tide']
const plans = reactive<Record<ClaudeProgram, ClaudeResetPlan | null>>({ cedar_ember: null, juniper_tide: null })
const errors = reactive<Record<ClaudeProgram, string>>({ cedar_ember: '', juniper_tide: '' })
const loadingProgram = reactive<Record<ClaudeProgram, boolean>>({ cedar_ember: false, juniper_tide: false })
const loading = computed(() => loadingProgram.cedar_ember && !plans.cedar_ember)
const now = useNow()
const selectingGrant = ref('')
const executing = ref<ClaudeProgram | ''>('')
const result = ref<ClaudeResetResult | null>(null)
const queryEpochs: Record<ClaudeProgram, number> = { cedar_ember: 0, juniper_tide: 0 }

/** Step 1 — explanation: read-only plan for one program (never consumes anything). */
async function queryProgram(program: ClaudeProgram): Promise<void> {
  if (loadingProgram[program]) return
  loadingProgram[program] = true
  if (program === 'cedar_ember') selectingGrant.value = ''
  const epoch = ++queryEpochs[program]
  const accountId = props.accountId
  result.value = null
  errors[program] = ''
  if (plans[program]) plans[program] = { ...plans[program]!, available: false, planToken: null }
  let ok = false
  try {
    const data = (await api.post<ClaudeResetPlan>(accountPath(accountId, '/claude-reset/plans'), { program })).data
    if (epoch === queryEpochs[program]) {
      plans[program] = data
      ok = true
    }
  } catch (err) {
    if (epoch === queryEpochs[program]) errors[program] = errorLine(err).replace(/[。.]\s*$/, '')
  } finally {
    if (epoch === queryEpochs[program]) {
      loadingProgram[program] = false
      if (ok) notifyChanged(accountId)
    }
  }
}

/** Default modal query checks cedar_ember only; juniper_tide is on-demand to avoid double /api/oauth/usage hits. */
async function query(): Promise<void> {
  await queryProgram('cedar_ember')
}

watch(
  () => props.accountId,
  () => {
    selectingGrant.value = ''
    for (const program of PROGRAMS) {
      queryEpochs[program]++
      loadingProgram[program] = false
      plans[program] = null
      errors[program] = ''
    }
    if (props.open) void query()
  },
)
watch(
  () => props.open,
  (o) => o && query(),
  { immediate: true },
)

const status = computed<Rec>(() => ({ ...(plans.juniper_tide?.status || {}), ...(plans.cedar_ember?.status || {}) }))
const cedar = computed(() => pick<Rec>(status.value, 'cedarEmber') || null)
const juniper = computed(() => pick<Rec>(status.value, 'juniperTide') || null)
const grants = computed(() => ((pick<Rec[]>(cedar.value, 'grants') || []) as Rec[]).filter((g) => g && typeof g === 'object'))
const queries = computed(
  () =>
    ({
      ...(pick<Rec>(plans.juniper_tide?.status, 'claudeResetQueries') || {}),
      ...(pick<Rec>(plans.cedar_ember?.status, 'claudeResetQueries') || {}),
    }) as Rec,
)

function queryMeta(program: ClaudeProgram): { time: string; warning: string } {
  const q = pick<Rec>(queries.value, program === 'cedar_ember' ? 'cedarEmber' : 'juniperTide') || {}
  const fetched = pick(q, 'fetchedAt')
  const retry = pick(q, 'retryAt')
  const warnParts: string[] = []
  if (retry) warnParts.push(`查询限流，${countdownClock(retry)}可重试（到期不保证上游已解除）`)
  if (pick(q, 'state') === 'error') warnParts.push('本次查询失败，以下为上次缓存数据')
  return {
    time: fetched ? `更新于 ${when(fetched)}` : '',
    warning: warnParts.join(' · '),
  }
}

function missing(program: ClaudeProgram): string {
  const q = (pick<Rec>(queries.value, program === 'cedar_ember' ? 'cedarEmber' : 'juniperTide') || pick<Rec>(queries.value, program) || {}) as Rec
  const state = pick(q, 'state')
  if (state === 'not_provided') return '已查询，官方未返回此功能状态（不代表 0 张或无资格）'
  if (state === 'invalid_response') return '官方返回格式无法识别，请稍后重新查询'
  if (state === 'error') {
    const code = pick<number>(q, 'httpStatus')
    const why = code === 401 || code === 403 ? '认证或权限被拒绝' : code === 429 ? '请求被限流' : '请求失败'
    return `查询失败：${why}${code ? `（HTTP ${code}）` : ''}`
  }
  return '暂无状态数据'
}

function when(v: unknown, short = false): string {
  if (typeof v !== 'string' && typeof v !== 'number') return '—'
  const text = dateTime(v)
  return short && /^\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(text) ? text.slice(0, 11) : text
}

function countdownClock(v: unknown): string {
  const ms = stampMs(v)
  if (ms === null) return when(v, true)
  const diff = ms - now.value
  if (diff <= 0) return `时间已到（${when(v, true)}）`
  const totalSeconds = Math.ceil(diff / 1000)
  if (totalSeconds < 60) return `${totalSeconds}秒后`
  const totalMinutes = Math.floor(totalSeconds / 60)
  let rel: string
  if (totalMinutes < 60) rel = `${totalMinutes}分后`
  else {
    const d = Math.floor(totalMinutes / 1440)
    const h = Math.floor((totalMinutes % 1440) / 60)
    const m = totalMinutes % 60
    rel = d > 0 ? (h > 0 ? `${d}天 ${h}小时后` : `${d}天后`) : m > 0 ? `${h}小时 ${m}分后` : `${h}小时后`
  }
  return `${rel}（${when(v, true)}）`
}

/** Normalize both snake_case and camelCase upstream window IDs to clean Chinese labels. */
const WINDOW_ID: Record<string, string> = {
  five_hour: '5 小时',
  seven_day: '7 天',
  seven_day_overage_included: 'Fable 7 天',
  seven_day_opus: 'Opus 7 天',
  seven_day_sonnet: 'Sonnet 7 天',
  seven_day_fable: 'Fable 7 天',
  seven_day_cowork: 'Cowork 7 天',
  seven_day_omelette: 'Omelette 7 天',
  seven_day_oauth_apps: '7 天（OAuth 应用）',
}
function windowNameById(rawKey: unknown): string {
  const s = String(rawKey || '').trim()
  if (!s) return '—'
  if (WINDOW_ID[s]) return WINDOW_ID[s]
  const snake = s.replace(/[A-Z]/g, (c) => `_${c.toLowerCase()}`)
  return WINDOW_ID[snake] || s
}
function list(v: unknown): string {
  return Array.isArray(v) && v.length ? v.map(windowNameById).join('、') : '—'
}
function grantClearsText(g: Rec): string {
  const base = list(pick(g, 'clears'))
  if (pick(g, 'givesBackWeekly') === true) {
    return base === '—' ? '清 Fable 用量并退回 7 天周池' : `${base}（退回本周 Fable 占用的 7 天周额度）`
  }
  return base
}
function grantPercentInfo(g: Rec): { text: string; allZero: boolean } {
  const raw = pick<Rec>(g, 'percentUsed')
  if (!raw || typeof raw !== 'object') return { text: '', allZero: false }
  const entries = Object.entries(raw).filter(([, v]) => typeof v === 'number' && Number.isFinite(v)) as [string, number][]
  if (!entries.length) return { text: '', allZero: false }
  return {
    text: entries.map(([k, v]) => `${windowNameById(k)} ${v}%`).join(' · '),
    allZero: entries.every(([, v]) => v <= 0),
  }
}

function stampMs(v: unknown): number | null {
  if (typeof v === 'number' && Number.isFinite(v)) return v > 1e12 ? v : v * 1000
  if (typeof v === 'string' && v) {
    const ms = Date.parse(v)
    return Number.isNaN(ms) ? null : ms
  }
  return null
}
function grantTone(kind: CedarGrantKind): 'purple' | 'teal' | 'blue' | 'neutral' {
  return kind === 'fable' ? 'purple' : kind === 'session' ? 'teal' : kind === 'weekly' ? 'blue' : 'neutral'
}
function grantReasonCode(g: Rec): string | null {
  if (pick(g, 'paused')) return 'paused'
  const current = now.value
  const end = stampMs(pick(g, 'endsAt'))
  if (end !== null && end <= current) return 'expired'
  const start = stampMs(pick(g, 'startsAt'))
  if (start !== null && start > current) return 'not_started'
  const left = pick(g, 'resetsLeft')
  if (typeof left !== 'number' || !Number.isInteger(left) || left <= 0) return 'already_used'
  const rawBlocking = pick<unknown[]>(g, 'blocking')
  const blocking = Array.isArray(rawBlocking) ? rawBlocking.map(String) : []
  const ur = pick<string>(g, 'unavailableReason')
  if (typeof ur === 'string' && ur.trim()) {
    const reason = ur.trim()
    if (pick(g, 'givesBackWeekly') === true && (reason === 'blocked_seven_day' || blocking.includes('seven_day'))) {
      return 'fable_no_weekly_usage'
    }
    return reason
  }
  if (pick(g, 'useRequiresLimit') !== false && pick(cedar.value, 'atLimit') !== true) return 'not_limited'
  if (blocking.length) {
    if (pick(g, 'givesBackWeekly') === true && blocking.includes('seven_day')) return 'fable_no_weekly_usage'
    const first = blocking[0]
    if (first === 'five_hour') return 'blocked_five_hour'
    if (first === 'seven_day') return 'blocked_seven_day'
    if (first === 'seven_day_opus') return 'blocked_opus'
    if (first === 'seven_day_sonnet') return 'blocked_sonnet'
    return 'blocked_other'
  }
  if (pick(g, 'usableNow') !== true) return 'unavailable'
  return null
}
function grantRemaining(g: Rec): number | null {
  const left = pick<number>(g, 'resetsLeft')
  return typeof left === 'number' && Number.isInteger(left) ? left : null
}
function isGrantUsedUp(g: Rec): boolean {
  const left = grantRemaining(g)
  return left !== null && left <= 0
}
function grantUnavailableText(g: Rec): string {
  const code = grantReasonCode(g)
  if (!code) return ''
  if (code === 'already_used') return '这张卡已用完'
  return claudeReason(code)
}
const showCedarSectionReason = computed(() => {
  const reason = plans.cedar_ember?.reason
  if (!plans.cedar_ember || plans.cedar_ember.available || !reason || reason === USED) return false
  if (!grants.value.length) return false
  // Avoid repeating a card-level reason when every card above already explains why it is unavailable.
  const cardCodes = grants.value.map(grantReasonCode)
  if (cardCodes.every(Boolean) && cardCodes.includes(reason)) return false
  return true
})

const activeGrantCount = computed(() =>
  grants.value.reduce((acc, g) => {
    const left = pick<number>(g, 'resetsLeft')
    return !pick(g, 'paused') && typeof left === 'number' && left > 0 ? acc + left : acc
  }, 0),
)

const cedarBlockExecutable = computed<boolean>(() => {
  const q = (pick<Rec>(queries.value, 'cedarEmber') || pick<Rec>(queries.value, 'cedar_ember') || {}) as Rec
  const state = pick(q, 'state')
  if (state === 'error' || state === 'cached') return false
  if (!cedar.value || pick(cedar.value, 'eligible') !== true) return false
  const cd = stampMs(pick(cedar.value, 'cooldownUntil'))
  return !(cd !== null && cd > now.value)
})
function isSelectedGrant(g: Rec): boolean {
  return Boolean(plans.cedar_ember?.available && plans.cedar_ember.grantId && String(pick(g, 'id')) === plans.cedar_ember.grantId)
}
function canSelectGrant(g: Rec): boolean {
  const id = String(pick(g, 'id') || '')
  return Boolean(id) && cedarBlockExecutable.value && plans.cedar_ember?.reason !== USED && !grantReasonCode(g)
}
const selectedCedarGrant = computed<Rec | null>(() => {
  const gid = plans.cedar_ember?.grantId
  return gid ? grants.value.find((g) => String(pick(g, 'id')) === gid) || null : null
})
const selectedCedarSummary = computed<string>(() => {
  const g = selectedCedarGrant.value
  const gid = plans.cedar_ember?.grantId || ''
  if (!g) return gid
  return `${CLAUDE_GRANT_KIND_LABEL[claudeGrantKind(g)]}（${gid}）`
})

/** Bind a one-shot plan to a user-chosen eligible card (hits 60s cache, no extra upstream GET). */
async function selectGrant(grantId: string): Promise<void> {
  if (!grantId || loadingProgram.cedar_ember || executing.value || selectingGrant.value) return
  if (plans.cedar_ember?.available && plans.cedar_ember.grantId === grantId) return
  selectingGrant.value = grantId
  const epoch = queryEpochs.cedar_ember
  const accountId = props.accountId
  errors.cedar_ember = ''
  try {
    const data = (await api.post<ClaudeResetPlan>(accountPath(accountId, '/claude-reset/plans'), { program: 'cedar_ember', grantId })).data
    if (epoch === queryEpochs.cedar_ember) plans.cedar_ember = data
  } catch (err) {
    if (epoch === queryEpochs.cedar_ember) toast('切换重置卡失败', 'error', errorLine(err), 7000)
  } finally {
    if (epoch === queryEpochs.cedar_ember) selectingGrant.value = ''
  }
}

function onCardClick(g: Rec): void {
  if (!canSelectGrant(g) || isSelectedGrant(g)) return
  void selectGrant(String(pick(g, 'id') || ''))
}

/** Steps 2 + 3 — final confirmation, then the consuming request (one-shot plan, never retried). */
async function execute(program: ClaudeProgram): Promise<void> {
  const plan = plans[program]
  if (!plan?.available || !plan.planToken) return
  const cedarProgram = program === 'cedar_ember'
  const g = cedarProgram ? selectedCedarGrant.value : null
  const kind = g ? claudeGrantKind(g) : null
  const kindLabel = kind ? CLAUDE_GRANT_KIND_LABEL[kind] : CLAUDE_PROGRAM_LABEL.cedar_ember
  const grantLabel = g ? String(pick(g, 'label') || plan.grantId || '') : plan.grantId || ''
  const cedarDesc =
    kind === 'fable'
      ? `使用「${kindLabel}」（${grantLabel}），清零 Fable 周额度并将本周 Fable 已用份额退回 7 天总额度；每周自动重置时间不变。`
      : `使用「${kindLabel}」（${grantLabel}），清零 ${g ? grantClearsText(g) : '对应窗口'} 的已用额度；每周自动重置时间不变。`
  const ok = await confirmAction({
    title: `最终确认：使用${cedarProgram ? kindLabel : CLAUDE_PROGRAM_LABEL[program]}`,
    detail: [
      `账号：${props.name}`,
      cedarProgram ? cedarDesc : '提前清零当前的 5 小时限制；之后用量仍计入本周 7 天总额度（不会增加周额度），每周可用 1 次。',
      '',
      '• 确认后会立即向官方提交，消耗 1 次且不可撤销。',
      '• 提交后会自动刷新最新额度，若仍超限会保留本地限制。',
      '• 如遇网络超时导致结果不明，不会自动重发，请重新查询核对。',
    ].join('\n'),
    confirmText: '确认重置',
    danger: true,
    requireText: '重置',
  })
  if (!ok) return
  executing.value = program
  try {
    result.value = (await api.post<ClaudeResetResult>(accountPath(props.accountId, '/claude-reset/execute'), { planToken: plan.planToken })).data
    const good = result.value.result === 'reset'
    toast(`Claude 官方重置：${CLAUDE_RESULT[result.value.result || ''] || result.value.result || '已提交'}`, good ? 'success' : 'warning', claudeReason(result.value.reason) || undefined, 8000)
    notifyChanged(props.accountId)
  } catch (err) {
    toast('官方重置没有完成', 'error', `${errorLine(err).replace(/[。.]\s*$/, '')}。不会自动重发，请重新查询核对。`, 9000)
  } finally {
    plans[program] = plans[program] ? { ...plans[program]!, available: false, planToken: null, reason: USED } : null
    executing.value = ''
  }
}

const USED = '__used'

const LOCAL_ACTION: Record<string, string> = {
  resumed: '最新用量已低于阈值，账号已自动恢复',
  kept_enabled: '账号保持可用',
  still_over_quota: '最新用量仍超限，本地限制已保留',
  refresh_failed_keep_disabled: '刷新用量失败，本地限制已保留',
  quota_unknown_keep_disabled: '最新用量没有有效数据，本地限制已保留',
  claude_fable_model_recovered: '最新 Fable 用量已低于阈值，Fable 模型限流已自动恢复',
  claude_fable_model_still_cooling: '最新 Fable 用量仍超阈值，Fable 模型冷却已保留',
  claude_fable_model_cooldown: '最新 Fable 用量已超阈值，仅对 Fable 模型保留冷却',
}

const juniperReasonText = computed(() => {
  if (!juniper.value) return ''
  if (pick(juniper.value, 'available') === true) return '当前可使用（清零 5 小时限制，仍计入 7 天周额度）'
  const raw = pick<string>(juniper.value, 'ineligibleReason') || plans.juniper_tide?.reason
  if (raw === 'already_used') return '本周次数已用完'
  return claudeReason(raw ? String(raw) : 'not_at_wall')
})
</script>

<template>
  <Modal :open="open" title="Claude 官方额度重置" :subtitle="`${name} · 查看状态不扣次数，只有手动输入「重置」确认后才会使用`" width="lg" @close="emit('close')">
    <div class="wrap">
      <div v-if="result" class="result">
        <p class="rt"><CircleCheck /> 执行结果：{{ CLAUDE_RESULT[result.result || ''] || result.result || '未知' }}</p>
        <dl class="kv">
          <template v-if="result.grantId"><dt>使用卡片</dt><dd class="mono">{{ result.grantId }}</dd></template>
          <template v-if="result.reason"><dt>原因说明</dt><dd>{{ claudeReason(result.reason) }}</dd></template>
          <template v-if="result.resetsLeft !== null && result.resetsLeft !== undefined"><dt>剩余次数</dt><dd class="mono">{{ result.resetsLeft }}</dd></template>
          <template v-if="result.cleared?.length"><dt>已清窗口</dt><dd>{{ list(result.cleared) }}</dd></template>
          <template v-if="result.cooldownUntil"><dt>冷却至</dt><dd>{{ countdownClock(result.cooldownUntil) }}</dd></template>
          <template v-if="result.nextAvailableAt"><dt>下次可用</dt><dd>{{ countdownClock(result.nextAvailableAt) }}</dd></template>
          <template v-if="result.weeklyResetsAt"><dt>周额度自动重置</dt><dd>{{ countdownClock(result.weeklyResetsAt) }}</dd></template>
          <template v-if="pick(result.quotaAction, 'action')">
            <dt>本地评估</dt>
            <dd>{{ LOCAL_ACTION[String(pick(result.quotaAction, 'action'))] || pick(result.quotaAction, 'action') }}</dd>
          </template>
        </dl>
      </div>

      <div v-if="loading" class="sk">
        <Skeleton h="150px" r="10px" />
        <Skeleton h="76px" r="10px" />
      </div>

      <div v-else class="sections">
        <!-- 1. 官方重置卡 -->
        <section class="sec">
          <header class="sec-head">
            <div class="sec-title-wrap">
              <p class="sec-title">官方重置卡</p>
              <span v-if="cedar" class="sec-sub">
                可用 <b class="num">{{ activeGrantCount }}</b> 次<template v-if="grants.length > 1">（共 {{ grants.length }} 张卡）</template>
                <template v-if="Array.isArray(pick(cedar, 'exhausted')) && (pick<unknown[]>(cedar, 'exhausted') || []).length">
                  · {{ list(pick(cedar, 'exhausted')) }} 已用满
                </template>
                <template v-if="pick(cedar, 'weeklyResetsAt')"> · {{ countdownClock(pick(cedar, 'weeklyResetsAt')) }}自动重置</template>
              </span>
            </div>
            <div class="sec-right">
              <span v-if="queryMeta('cedar_ember').time" class="stamp">{{ queryMeta('cedar_ember').time }}</span>
              <Badge v-if="plans.cedar_ember?.available" tone="green">可使用</Badge>
              <Badge v-else-if="plans.cedar_ember" tone="neutral">暂不可用</Badge>
              <Badge v-else-if="errors.cedar_ember" tone="red">查询失败</Badge>
            </div>
          </header>

          <p v-if="errors.cedar_ember" class="err"><TriangleAlert /> {{ errors.cedar_ember }}（未消耗任何次数）</p>
          <p v-if="queryMeta('cedar_ember').warning" class="warn-line">{{ queryMeta('cedar_ember').warning }}</p>

          <template v-if="cedar">
            <ul v-if="grants.length" class="glist">
              <li
                v-for="g in grants"
                :key="String(pick(g, 'id'))"
                class="gcard"
                :class="{
                  selected: isSelectedGrant(g),
                  selectable: canSelectGrant(g) && !isSelectedGrant(g),
                  disabled: Boolean(grantUnavailableText(g)),
                  'has-radio': canSelectGrant(g) || isSelectedGrant(g),
                }"
                @click="onCardClick(g)"
              >
                <div class="gtop">
                  <span
                    v-if="canSelectGrant(g) || isSelectedGrant(g)"
                    class="radio"
                    :class="{ on: isSelectedGrant(g), busy: selectingGrant === String(pick(g, 'id')) }"
                    aria-hidden="true"
                  >
                    <Check v-if="isSelectedGrant(g)" />
                  </span>
                  <div class="ghead">
                    <div class="gbadges">
                      <Badge :tone="grantTone(claudeGrantKind(g))">{{ CLAUDE_GRANT_KIND_LABEL[claudeGrantKind(g)] }}</Badge>
                      <template v-if="!isGrantUsedUp(g)">
                        <Badge v-if="pick(g, 'id') === pick(cedar, 'nextGrantId')" tone="blue">官方推荐</Badge>
                        <Badge v-if="pick(g, 'paused')" tone="orange">已暂停</Badge>
                        <span class="trigger-pill">{{ pick(g, 'useRequiresLimit') === false ? '可随时使用' : '用满后可用' }}</span>
                      </template>
                    </div>
                    <p class="gname" :title="pick(g, 'id') ? `卡片 ID: ${String(pick(g, 'id'))}` : undefined">{{ pick(g, 'label') || pick(g, 'id') }}</p>
                  </div>
                  <span class="gcount mono" :class="{ empty: isGrantUsedUp(g) }">
                    {{ isGrantUsedUp(g) ? `已用完（0 / ${pick(g, 'resetsTotal') ?? 1}）` : `剩余 ${pick(g, 'resetsLeft') ?? '?'} / ${pick(g, 'resetsTotal') ?? '?'}` }}
                  </span>
                </div>

                <dl class="gspecs">
                  <dt>可清零</dt>
                  <dd>{{ grantClearsText(g) }}</dd>
                  <template v-if="grantPercentInfo(g).text">
                    <dt>当前已用</dt>
                    <dd>
                      <span class="num">{{ grantPercentInfo(g).text }}</span>
                      <span v-if="grantPercentInfo(g).allZero" class="zero-hint">（当前各窗口均未消耗，暂无需使用）</span>
                    </dd>
                  </template>
                  <dt>有效期</dt>
                  <dd class="num">{{ when(pick(g, 'startsAt'), true) }} 至 {{ when(pick(g, 'endsAt'), true) }}</dd>
                </dl>

                <p v-if="grantUnavailableText(g)" class="gunavail" :class="{ muted: isGrantUsedUp(g) }">
                  {{ grantUnavailableText(g) }}
                </p>
              </li>
            </ul>
            <p v-else class="empty-line">
              当前账号暂无官方重置卡
              <template v-if="pick(cedar, 'ineligibleReason')">（{{ claudeReason(String(pick(cedar, 'ineligibleReason'))) }}）</template>
            </p>
          </template>
          <p v-else-if="plans.cedar_ember" class="empty-line">{{ missing('cedar_ember') }}</p>

          <div v-if="plans.cedar_ember?.available" class="action-bar">
            <p class="selected-hint truncate">
              当前已选：<b>{{ selectedCedarSummary }}</b>
              <span v-if="grants.length > 1" class="faint">（点击上方其它卡片可切换）</span>
            </p>
            <Btn
              variant="danger"
              size="sm"
              :loading="executing === 'cedar_ember'"
              :disabled="Boolean(selectingGrant)"
              @click="execute('cedar_ember')"
            >
              使用已选重置卡…
            </Btn>
          </div>
          <p v-else-if="showCedarSectionReason" class="unavail-summary">
            暂不可用：{{ claudeReason(plans.cedar_ember?.reason) || '原因未知' }}
          </p>
          <p v-else-if="plans.cedar_ember?.reason === USED" class="empty-line">本次操作已完成；如需再次查看，请点右下角「重新查询重置卡」。</p>
        </section>

        <!-- 2. 5 小时提前清零 -->
        <section class="sec sec-compact">
          <header class="sec-head">
            <div class="sec-title-wrap">
              <p class="sec-title">5 小时提前清零</p>
            </div>
            <div class="sec-right">
              <span v-if="queryMeta('juniper_tide').time" class="stamp">{{ queryMeta('juniper_tide').time }}</span>
              <Badge v-if="plans.juniper_tide?.available" tone="green">可使用</Badge>
              <Badge v-else-if="plans.juniper_tide" tone="neutral">暂不可用</Badge>
              <Badge v-else-if="errors.juniper_tide" tone="red">查询失败</Badge>
              <Btn
                size="sm"
                variant="ghost"
                :loading="loadingProgram.juniper_tide"
                :disabled="Boolean(executing || loadingProgram.cedar_ember)"
                @click="queryProgram('juniper_tide')"
              >
                <RefreshCw /> {{ plans.juniper_tide ? '重新查询' : '查询状态' }}
              </Btn>
            </div>
          </header>

          <p class="sec-desc">
            仅在 5 小时用满时可用，把当前 5 小时限制提前清零；后续用量仍计入本周 7 天总额度（不会增加周额度），每周可用 {{ pick(juniper, 'resetsPerWeek') ?? 1 }} 次。
          </p>

          <p v-if="errors.juniper_tide" class="err"><TriangleAlert /> {{ errors.juniper_tide }}（未消耗任何次数）</p>
          <p v-if="queryMeta('juniper_tide').warning" class="warn-line">{{ queryMeta('juniper_tide').warning }}</p>

          <div v-if="juniper" class="juniper-body">
            <div class="juniper-info">
              <p class="juniper-state">
                当前状态：<span :class="plans.juniper_tide?.available ? 'c-green' : 'c-muted'">{{ juniperReasonText }}</span>
              </p>
              <p v-if="pick(juniper, 'nextAvailableAt') || pick(juniper, 'weeklyResetsAt')" class="juniper-meta">
                <template v-if="pick(juniper, 'nextAvailableAt')">下次可用：{{ countdownClock(pick(juniper, 'nextAvailableAt')) }}</template>
                <template v-if="pick(juniper, 'nextAvailableAt') && pick(juniper, 'weeklyResetsAt')"> · </template>
                <template v-if="pick(juniper, 'weeklyResetsAt')">周额度重置：{{ countdownClock(pick(juniper, 'weeklyResetsAt')) }}</template>
              </p>
            </div>
            <Btn
              v-if="plans.juniper_tide?.available"
              variant="danger"
              size="sm"
              :loading="executing === 'juniper_tide'"
              @click="execute('juniper_tide')"
            >
              清零 5 小时限制…
            </Btn>
          </div>
          <p v-else-if="plans.juniper_tide" class="empty-line">{{ missing('juniper_tide') }}</p>
          <p v-else-if="!errors.juniper_tide" class="empty-line">默认不自动查询（避免多发请求触发限流）；需要时点右上角「查询状态」。</p>
        </section>
      </div>
    </div>

    <template #footer>
      <Btn variant="ghost" @click="emit('close')">关闭</Btn>
      <Btn :loading="loadingProgram.cedar_ember" :disabled="Boolean(executing || selectingGrant || loadingProgram.juniper_tide)" @click="query"><RefreshCw /> 重新查询重置卡（不消耗）</Btn>
    </template>
  </Modal>
</template>

<style scoped>
.wrap {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.notice {
  padding: 9px 12px;
  border-radius: var(--radius-md);
  background: var(--fill-3);
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-2);
}
.sections {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.sec {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px;
  border-radius: var(--radius-md);
  background: var(--surface-sunken);
  box-shadow: inset 0 0 0 0.5px var(--border-strong);
}
.sec-compact {
  gap: 8px;
  padding: 12px 14px;
}
.sec-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px 12px;
}
.sec-title-wrap {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px 10px;
  min-width: 0;
}
.sec-title {
  font-size: 13.5px;
  font-weight: 650;
  color: var(--text);
}
.sec-sub {
  font-size: 12px;
  font-weight: 400;
  color: var(--text-3);
}
.sec-sub b {
  color: var(--text);
  font-weight: 650;
}
.sec-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.stamp {
  font-size: 11.5px;
  color: var(--text-3);
  font-variant-numeric: tabular-nums;
}
.warn-line {
  font-size: 11.5px;
  color: var(--text-orange);
}
.glist {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.gcard {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 11px 13px;
  border-radius: 10px;
  background: var(--surface);
  border: 1px solid var(--border);
  transition: border-color 0.15s, background 0.15s, box-shadow 0.15s;
}
.gcard.selectable {
  cursor: pointer;
}
.gcard.selectable:hover {
  border-color: var(--border-strong);
  box-shadow: var(--shadow-sm);
}
.gcard.selected {
  border-color: color-mix(in srgb, var(--green) 55%, var(--border));
  background: color-mix(in srgb, var(--green) 4%, var(--surface));
}
.gcard.disabled {
  opacity: 0.78;
}
.gtop {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}
.radio {
  margin-top: 2px;
  width: 17px;
  height: 17px;
  border-radius: 50%;
  border: 1.5px solid var(--border-strong);
  background: var(--surface);
  display: grid;
  place-items: center;
  flex-shrink: 0;
  transition: border-color 0.15s, background 0.15s;
}
.radio.on {
  border-color: var(--green);
  background: var(--green);
  color: #fff;
}
.radio.busy {
  opacity: 0.5;
}
.radio svg {
  width: 11px;
  height: 11px;
  stroke-width: 3;
}
.ghead {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.gbadges {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
}
.trigger-pill {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  color: var(--text-2);
  background: var(--fill-2);
}
.gname {
  font-size: 13px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--text);
  overflow-wrap: anywhere;
}
.gcount {
  padding: 2px 8px;
  border-radius: 6px;
  background: var(--fill-2);
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-2);
  white-space: nowrap;
  flex-shrink: 0;
}
.sec-desc {
  margin: -2px 0 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-2);
}
.gcount.empty {
  color: var(--text-3);
}
.gspecs {
  display: grid;
  grid-template-columns: 58px minmax(0, 1fr);
  gap: 4px 10px;
  margin: 0;
  font-size: 12px;
  line-height: 1.45;
}
.gcard.has-radio .gspecs,
.gcard.has-radio .gunavail {
  padding-left: 27px;
}
.gspecs dt {
  color: var(--text-3);
}
.gspecs dd {
  margin: 0;
  color: var(--text-2);
  overflow-wrap: anywhere;
}
.zero-hint {
  color: var(--text-3);
  font-size: 11.5px;
}
.gunavail {
  margin: 0;
  font-size: 12px;
  color: var(--text-orange);
}
.gunavail.muted {
  color: var(--text-3);
}
.action-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-top: 4px;
  border-top: 0.5px solid var(--hairline);
}
.selected-hint {
  flex: 1;
  min-width: 0;
  font-size: 12px;
  color: var(--text-2);
}
.selected-hint b {
  color: var(--text);
}
.unavail-summary {
  font-size: 12px;
  color: var(--text-orange);
}
.juniper-body {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
}
.juniper-info {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.juniper-state {
  font-size: 12.5px;
  color: var(--text-2);
}
.juniper-meta {
  font-size: 11.5px;
  color: var(--text-3);
}
.empty-line {
  font-size: 12px;
  color: var(--text-3);
}
.result {
  padding: 12px 14px;
  border-radius: var(--radius-md);
  background: color-mix(in srgb, var(--green) 7%, var(--surface));
  border: 1px solid color-mix(in srgb, var(--green) 30%, var(--border));
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.rt {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 650;
}
.rt svg {
  width: 15px;
  height: 15px;
  color: var(--green);
}
.kv {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 4px 12px;
  margin: 0;
  font-size: 12px;
}
.kv dt {
  color: var(--text-3);
}
.kv dd {
  margin: 0;
}
.err {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  font-size: 12px;
  color: var(--text-red);
}
.err svg {
  width: 14px;
  height: 14px;
  flex-shrink: 0;
  margin-top: 2px;
}
.sk {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.c-green {
  color: var(--text-green);
  font-weight: 600;
}
.c-muted {
  color: var(--text-2);
}
@media (max-width: 560px) {
  .gspecs,
  .gunavail {
    padding-left: 0;
  }
  .action-bar {
    flex-direction: column;
    align-items: stretch;
  }
}
</style>
