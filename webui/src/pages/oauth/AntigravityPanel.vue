<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RefreshCw } from '@lucide/vue'
import { api } from '@/api/client'
import { dateTime } from '@/utils/format'
import { errorTitle } from '@/utils/errors'
import SubBlock from '@/components/SubBlock.vue'
import Badge from '@/components/ui/Badge.vue'
import Btn from '@/components/ui/Btn.vue'
import Modal from '@/components/ui/Modal.vue'
import Skeleton from '@/components/ui/Skeleton.vue'
import { accountPath } from './oauthApi'
import {
  antigravityReason, resetLabel, resetScope, resetCount, resetExpiry, resetEligibility,
  resetQueryNote, resetActionDetail, modelAvailability, RESET_ACTION,
  type AntigravityView, type AntigravityPlan, type AntigravityReset, type AntigravityAction,
} from './antigravityReset'

const props = defineProps<{ accountId: string; name: string; revision: string; scope: string; tick?: number; channelDisabled?: boolean }>()
const emit = defineEmits<{ changed: [] }>()
const view = ref<AntigravityView | null>(null)
const loading = ref(false)
const refreshing = ref(false)
const preparing = ref('')
const submitting = ref(false)
const error = ref('')
const notice = ref('')
const plan = ref<AntigravityPlan | null>(null)
const planRevision = ref('')
const lastResult = ref<AntigravityAction | null>(null)
const locallyUncertain = ref(new Set<string>())
const now = ref(Date.now())
let epoch = 0
let timer: number | undefined
const base = (id = props.accountId) => accountPath(id, '/antigravity')
const busy = computed(() => refreshing.value || Boolean(preparing.value) || submitting.value)
const resets = computed(() => view.value?.snapshot?.bankedResets || [])
const queryNote = computed(() => resetQueryNote(view.value))
const history = computed(() => {
  const actions = view.value?.actions || []
  return lastResult.value && !actions.some(a => a.requestId === lastResult.value!.requestId) ? [lastResult.value, ...actions] : actions
})
const availability = computed(() => Object.entries(view.value?.snapshot?.modelAvailabilities || {}))
const planExpired = computed(() => !plan.value?.expiresAt || Date.parse(plan.value.expiresAt) <= now.value)

async function load(): Promise<void> {
  const current = ++epoch
  const id = props.accountId
  loading.value = true
  try {
    const next = (await api.get<AntigravityView>(base(id))).data
    if (current === epoch) { view.value = next; error.value = '' }
  } catch (err) {
    if (current === epoch) error.value = errorTitle(err)
  } finally {
    if (current === epoch) loading.value = false
  }
}
onMounted(() => { void load(); timer = window.setInterval(() => { now.value = Date.now() }, 10_000) })
onBeforeUnmount(() => { epoch++; window.clearInterval(timer) })
watch(() => props.accountId, () => {
  epoch++; view.value = null; plan.value = null; lastResult.value = null; error.value = ''; notice.value = ''
  locallyUncertain.value = new Set(); preparing.value = ''; submitting.value = false; refreshing.value = false
  void load()
})
watch([() => props.revision, () => props.tick], () => {
  if (!busy.value) { plan.value = null; void load() }
})

function eligibilityLabel(reset: AntigravityReset): string {
  if (locallyUncertain.value.has(reset.resetId)) return '结果待核对'
  if (error.value || view.value?.queryStatus === 'failed') return '需要重新查询'
  if (view.value?.snapshot?.stale) return '缓存已过期'
  if (reset.expireTime && Date.parse(reset.expireTime) <= now.value) return '已过期'
  return resetEligibility(reset)
}
function canUse(reset: AntigravityReset): boolean {
  return !busy.value && !error.value && view.value?.queryStatus === 'success' && !view.value.snapshot?.stale
    && reset.canPlan && !locallyUncertain.value.has(reset.resetId)
    && Boolean(reset.expireTime && Date.parse(reset.expireTime) > now.value)
}
async function refresh(): Promise<void> {
  if (busy.value) return
  plan.value = null
  refreshing.value = true
  notice.value = ''
  const current = ++epoch
  const id = props.accountId
  try {
    const next = (await api.post<AntigravityView>(base(id) + '/actions/refresh-status')).data
    if (current === epoch) { view.value = next; error.value = ''; emit('changed') }
  } catch (err) {
    if (current === epoch) error.value = errorTitle(err)
  } finally {
    if (id === props.accountId) refreshing.value = false
  }
}
async function prepare(reset: AntigravityReset): Promise<void> {
  if (!canUse(reset)) return
  preparing.value = reset.resetId
  notice.value = ''
  const id = props.accountId
  const revision = props.revision
  const current = ++epoch
  try {
    const next = (await api.post<AntigravityPlan>(base(id) + '/reset/plans', { resetId: reset.resetId })).data
    if (current !== epoch || id !== props.accountId || revision !== props.revision) return
    if (next.available && next.planToken && next.reset) { plan.value = next; planRevision.value = revision }
    else { notice.value = antigravityReason(next.reason); await load() }
  } catch (err) {
    if (current === epoch) notice.value = errorTitle(err)
  } finally {
    if (id === props.accountId) preparing.value = ''
  }
}
async function execute(): Promise<void> {
  const currentPlan = plan.value
  if (!currentPlan?.planToken || !currentPlan.reset || submitting.value) return
  if (currentPlan.accountId !== props.accountId || planRevision.value !== props.revision || planExpired.value) {
    plan.value = null; notice.value = '确认信息已失效，请重新选择并核对。'; return
  }
  const id = props.accountId
  const resetId = currentPlan.reset.resetId
  const token = currentPlan.planToken
  currentPlan.planToken = null
  submitting.value = true
  notice.value = ''
  const current = ++epoch
  try {
    const result = (await api.post<AntigravityAction>(base(id) + '/reset/execute', { planToken: token })).data
    if (current !== epoch || props.accountId !== id) return
    lastResult.value = result
    if (result.status === 'uncertain' || result.status === 'pending') locallyUncertain.value.add(resetId)
  } catch (err) {
    if (current === epoch && props.accountId === id) {
      locallyUncertain.value.add(resetId)
      notice.value = `请求结果未确认：${errorTitle(err)}。请刷新核对操作记录，不要重复提交。`
    }
  } finally {
    if (props.accountId === id) {
      plan.value = null; submitting.value = false
      await load()
      emit('changed')
    }
  }
}
</script>

<template>
  <Teleport defer :to="`#${scope}-quota`">
    <SubBlock title="官方额度重置" class="ag-reset">
      <template #actions><Btn size="sm" variant="ghost" :loading="refreshing" :disabled="busy || Boolean(channelDisabled)" @click="refresh"><RefreshCw /> 刷新状态</Btn></template>
      <p v-if="channelDisabled" class="message warning">Antigravity OAuth 渠道开关已关闭，请先在「系统设置 → 渠道开关」开启后再刷新状态或使用重置卡。</p>
      <Skeleton v-if="loading && !view" h="32px" />
      <p v-if="error" class="message warning">状态加载失败：{{ error }}。旧数据不能直接使用。</p>
      <p v-if="queryNote" class="message" :class="{ warning: view?.queryStatus === 'failed' }">{{ queryNote }}</p>
      <p v-if="notice" class="message warning" role="status">{{ notice }}</p>
      <div v-for="reset in resets" :key="reset.resetId" class="reset-row">
        <div class="reset-info">
          <p class="reset-name">{{ resetLabel(reset) }} <Badge :tone="canUse(reset) ? 'green' : 'neutral'">{{ eligibilityLabel(reset) }}</Badge></p>
          <p class="small muted">{{ resetCount(reset) }} · {{ resetExpiry(reset) }}</p>
          <p class="small muted">范围：{{ resetScope(reset) }}</p>
        </div>
        <Btn size="sm" :loading="preparing === reset.resetId" :disabled="Boolean(channelDisabled) || !canUse(reset)" @click="prepare(reset)">使用</Btn>
      </div>
      <p class="small muted">仅手动使用，只重置官方指定范围，不保证所有模型同时恢复。</p>
      <p v-if="view?.snapshot?.fetchedAt" class="small muted">{{ view.snapshot.stale ? '上次数据' : '更新于' }} {{ dateTime(view.snapshot.fetchedAt) }}</p>
      <div v-if="lastResult" class="result" role="status">
        <strong :class="lastResult.status === 'succeeded' ? 'c-green' : 'warning'">{{ RESET_ACTION[lastResult.status] }}</strong>
        <p class="small muted">{{ resetActionDetail(lastResult) }}</p>
      </div>
      <details v-if="history.length" class="history">
        <summary>最近操作（{{ history.length }}）</summary>
        <div v-for="action in history" :key="action.requestId" class="record">
          <p>{{ dateTime(action.startedAt) }} · {{ RESET_ACTION[action.status] }}</p>
          <p class="small muted">{{ resetActionDetail(action) }}</p>
        </div>
      </details>
      <details v-if="availability.length" class="history">
        <summary>官方模型运行状态</summary>
        <p class="small muted">只表示服务流量情况，不代表此账号还有可用额度。</p>
        <p v-for="[model, value] in availability" :key="model" class="availability">{{ model }} <span>{{ modelAvailability(value.state) }}</span></p>
      </details>
    </SubBlock>
  </Teleport>
  <Modal :open="Boolean(plan)" title="使用这次额度重置？" subtitle="已重新查询资格，请确认作用范围。" width="sm" :dismissible="!submitting" @close="plan = null">
    <template v-if="plan?.reset">
      <dl class="confirm-facts">
        <dt>账号</dt><dd>{{ name }}</dd>
        <dt>重置项</dt><dd>{{ resetLabel(plan.reset) }}</dd>
        <dt>影响范围</dt><dd>{{ resetScope(plan.reset) }}</dd>
        <dt>本次消耗</dt><dd>1 次（{{ resetCount(plan.reset) }}）</dd>
        <dt>有效期</dt><dd>{{ resetExpiry(plan.reset) }}</dd>
      </dl>
      <p class="confirm-warning">确认后提交给官方。结果不明时不会自动重试；其他额度和模型限制不会被直接清除。</p>
      <p v-if="planExpired && !submitting" class="message warning">确认信息已过期，请关闭后重新选择。</p>
    </template>
    <template #footer>
      <Btn :disabled="submitting" @click="plan = null">取消</Btn>
      <Btn variant="primary" :loading="submitting" :disabled="submitting || planExpired || !plan?.planToken" @click="execute">确认使用 1 次</Btn>
    </template>
  </Modal>
</template>

<style scoped>
.reset-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding-top: 9px; border-top: .5px solid var(--hairline); }
.reset-info { min-width: 0; }
.reset-name { font-size: 12px; font-weight: 600; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; overflow-wrap: anywhere; }
.small { font-size: 11px; line-height: 1.6; overflow-wrap: anywhere; }
.muted { color: var(--text-3); }
.message { font-size: 12px; line-height: 1.6; overflow-wrap: anywhere; }
.warning { color: var(--orange); }
.history { padding-top: 9px; border-top: .5px solid var(--hairline); }
summary { cursor: pointer; font-size: 11.5px; color: var(--text-2); }
.record, .result { font-size: 12px; margin-top: 8px; line-height: 1.6; }
.availability { font-size: 11.5px; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 6px; margin-top: 7px; overflow-wrap: anywhere; }
.availability span { color: var(--text-3); }
.confirm-facts { display: grid; grid-template-columns: 70px minmax(0, 1fr); gap: 10px; margin-bottom: 15px; font-size: 12px; }
.confirm-facts dt { color: var(--text-3); }
.confirm-facts dd { margin: 0; overflow-wrap: anywhere; }
.confirm-warning { padding: 10px; background: var(--orange-soft); border-radius: var(--radius-md); font-size: 12px; line-height: 1.6; }
</style>
