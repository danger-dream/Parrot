<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'
import { ArrowUpRight, RotateCcw } from '@lucide/vue'
import type { Schemas } from '@/api/client'
import { useResource } from '@/composables/useResource'
import { errorTitle } from '@/utils/errors'
import { humanSeconds } from '@/utils/format'
import { goPage } from '@/links'
import { dismissToast, toasts } from '@/stores/ui'
import SettingsSection from '@/components/ui/SettingsSection.vue'
import Switch from '@/components/ui/Switch.vue'
import Field from '@/components/ui/Field.vue'
import NumberInput from '@/components/ui/NumberInput.vue'
import NumberList from '@/components/ui/NumberList.vue'

type Guard = Schemas['ApiKeyGuardSettingsData']
type NumberKey = Exclude<keyof Guard, 'enabled' | 'stages' | 'revision'>
type Row = { key: NumberKey; label: string; unit: string; min?: number; max: number; hint?: string; error?: string }

const defaults: Omit<Guard, 'revision'> = {
  enabled: true, span: 1, warn: 5, stop: 10, window: 5, hits: 20, percent: 50, stages: [5, 30, 120], reset: 24,
}
const keys = Object.keys(defaults) as (keyof typeof defaults)[]
const savedTitle = '异常保护设置已保存'
const res = useResource<Guard>('/settings/api-key-guard', { successText: savedTitle })
const { draft, dirty, saving, loading, error } = res
const target = ref<HTMLElement | null>(null)
const bad = ref(false)
const inputVersion = ref(0)
const isDefault = computed(() => !bad.value && keys.every(k => JSON.stringify(draft.value?.[k]) === JSON.stringify(defaults[k])))
const warning = computed(() => draft.value && draft.value.warn >= draft.value.stop ? '提醒次数要少于暂停次数。' : '')
const stagesError = computed(() => draft.value?.stages.some((v, i, a) => i > 0 && v < a[i - 1]) ? '后一次暂停时间不能比前一次短。' : '')
const resetError = computed(() => draft.value && draft.value.reset * 60 <= Math.max(...draft.value.stages) ? '清零间隔要长于最长的一次临时暂停。' : '')
const groups = computed<{ name: string; rows: Row[] }[]>(() => {
  const d = draft.value
  if (!d) return []
  return [
    { name: '连续发错请求', rows: [
      { key: 'span', label: '统计最近多久的请求', unit: '分钟', max: 60, hint: '成功一次，连续错误次数清零。' },
      { key: 'warn', label: '连续错几次提醒管理员', unit: '次', max: 9999, error: warning.value },
      { key: 'stop', label: '连续错几次暂停', unit: '次', min: 2, max: 10000 },
    ] },
    { name: '同一模型反复报同一种错', rows: [
      { key: 'window', label: '统计最近多久的请求', unit: '分钟', max: 1440, hint: '中间有成功请求也继续累计。' },
      { key: 'hits', label: '同一种错出现几次提醒管理员', unit: '次', min: 2, max: 10000 },
      { key: 'percent', label: '错误占比达到多少才暂停', unit: '%', max: 100, hint: `这类错误至少出现 ${d.hits} 次，且占比不低于 ${d.percent}% 才暂停。总数只算这把 Key 在所有模型上成功和发错的请求。` },
    ] },
  ]
})

function duration(minutes: number): string {
  return minutes % 60 === 0 ? humanSeconds(minutes * 60) : `${minutes} 分钟`
}
function setNumber(key: NumberKey, value: number | null): void {
  if (draft.value && value !== null) draft.value[key] = value
}

function dismissSaved(): void {
  const notice = toasts.find(t => t.tone === 'success' && t.title === savedTitle)
  if (notice) dismissToast(notice.id)
}
onBeforeUnmount(dismissSaved)

// NumberInput keeps invalid text locally and emits only valid values. Include that
// text in the unsaved state and never submit the previous value in its place.
async function validate(): Promise<void> {
  dismissSaved()
  await nextTick()
  const invalid = target.value?.querySelector('.ctl.invalid')
  bad.value = !!invalid
  if (!invalid) return
  await nextTick()
  const bar = target.value?.querySelector('.foot')
  const hint = invalid.nextElementSibling
  if (bar && hint && hint.getBoundingClientRect().bottom > bar.getBoundingClientRect().top) {
    invalid.scrollIntoView({ block: 'center' })
  }
}
function restore(useDefaults = false): void {
  res.reset()
  if (useDefaults && draft.value) Object.assign(draft.value, defaults, { stages: [...defaults.stages] })
  bad.value = false
  inputVersion.value++
}
async function save(): Promise<void> {
  await validate()
  if (bad.value || warning.value || stagesError.value || resetError.value) {
    const problem = target.value?.querySelector<HTMLElement>('.ctl.invalid input, .error')
    problem?.scrollIntoView({ block: 'center' })
    if (problem?.matches('input')) problem.focus({ preventScroll: true })
    return
  }
  if (await res.save()) inputVersion.value++
}
</script>

<template>
  <div ref="target" :inert="saving" @input="validate" @click="validate">
    <SettingsSection
      title="API Key 异常保护"
      description="只统计调用方的参数、格式、模型和权限错误。上游故障、限流和取消的请求不计入。"
      :dirty="dirty || bad"
      :saving="saving"
      :loading="loading && !draft"
      :error="error ? errorTitle(error) : ''"
      @reset="restore()"
      @save="save"
    >
      <template #actions>
        <button type="button" class="jump" @click="goPage('/keys')">下游 API Key <ArrowUpRight /></button>
      </template>
      <template v-if="draft">
        <Field inline label="启用异常保护" :hint="draft.enabled ? '触发暂停后，这把 Key 不能调用任何模型或接口。' : '关闭后不再新增限制。已暂停的 Key 按原时间恢复，永久禁用仍需管理员解除。'">
          <Switch v-model="draft.enabled" label="启用异常保护" />
        </Field>
        <template v-for="group in groups" :key="group.name">
          <p class="group">{{ group.name }}</p>
          <Field v-for="f in group.rows" :key="f.key" inline :label="f.label" :hint="f.hint" :error="f.error" :data-rule="f.key">
            <NumberInput :key="inputVersion" :model-value="draft[f.key]" integer :min="f.min ?? 1" :max="f.max" :unit="f.unit" @update:model-value="setNumber(f.key, $event)" />
          </Field>
        </template>
        <p class="group">暂停与恢复</p>
        <Field class="periods" label="每次暂停多久" :hint="`解禁后再触发就用下一档。第 ${draft.stages.length + 1} 次永久禁用，需管理员解除。暂停期间重试不会延长时间或升级。`" :error="stagesError">
          <NumberList
            :key="`${inputVersion}-${draft.stages.length}`"
            v-model="draft.stages"
            :min="1"
            :max="43200"
            :min-items="1"
            :max-items="8"
            integer
            unit="分钟"
            :item-label="i => `第 ${i + 1} 次`"
            :caption="v => v >= 60 && v % 60 === 0 ? duration(v) : ''"
          />
        </Field>
        <Field inline data-rule="reset" label="暂停次数清零间隔" :hint="`从上一次暂停开始，满 ${draft.reset} 小时没再触发，下次只停 ${duration(draft.stages[0])}。永久禁用除外。`" :error="resetError">
          <NumberInput :key="inputVersion" :model-value="draft.reset" integer :min="1" :max="8760" unit="小时" @update:model-value="setNumber('reset', $event)" />
        </Field>
        <div class="restore">
          <button class="jump" type="button" :disabled="isDefault" @click="restore(true)"><RotateCcw /> 恢复默认值</button>
        </div>
      </template>
    </SettingsSection>
  </div>
</template>

<style scoped>
.group {
  margin: 14px 0 0;
  padding-bottom: 4px;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-3);
  border-bottom: 0.5px solid var(--hairline);
}
.jump {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  min-height: 28px;
  font-size: 12px;
  color: var(--accent);
  white-space: nowrap;
}
.jump svg {
  width: 13px;
  height: 13px;
}
.periods {
  padding: 10px 0;
  border-bottom: 0.5px solid var(--hairline);
}
.periods :deep(.nl) { max-width: 380px; }
.restore {
  display: flex;
  justify-content: flex-end;
  margin-top: 5px;
}
.jump:disabled {
  color: var(--text-3);
  cursor: default;
}
@media (max-width: 560px) {
  [data-rule].inline { gap: 8px; }
  [data-rule].inline :deep(.meta) { flex: 1 1 145px; }
  [data-rule].inline :deep(.ctl) { max-width: 105px; }
  [data-rule].inline :deep(.control) { max-width: 120px; }
}
</style>
