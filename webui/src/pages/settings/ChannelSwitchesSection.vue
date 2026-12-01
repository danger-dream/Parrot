<script setup lang="ts">
import { computed, ref } from 'vue'
import { TriangleAlert } from '@lucide/vue'
import { api, type Schemas } from '@/api/client'
import { useResource } from '@/composables/useResource'
import { confirmAction } from '@/stores/dialogs'
import { toast } from '@/stores/ui'
import { errorTitle } from '@/utils/errors'
import SettingsSection from '@/components/ui/SettingsSection.vue'
import Field from '@/components/ui/Field.vue'
import Switch from '@/components/ui/Switch.vue'

type ChannelSwitches = Schemas['ChannelSwitchSettingsData']
const res = useResource<ChannelSwitches>('/settings/channel-switches')
const { draft, data, dirty, loading, error } = res
const submitting = ref(false)
const saveError = ref('')

const enablingAntigravity = computed(
  () => Boolean(draft.value && !data.value?.antigravityOAuthEnabled && draft.value.antigravityOAuthEnabled),
)

async function save(): Promise<void> {
  if (!draft.value || !data.value || submitting.value) return
  saveError.value = ''
  const target = Boolean(draft.value.antigravityOAuthEnabled)
  const needsConfirm = !data.value.antigravityOAuthEnabled && target
  if (needsConfirm) {
    const ok = await confirmAction({
      title: '确认开启 Antigravity OAuth？',
      detail:
        '该功能疑似会被 Google 上游检测到，开启后可能触发账号验证挑战、限流或封禁风险。\n\n' +
        '开启后将恢复已登录 Antigravity OAuth 账号的接入，并允许新登录（API 渠道始终不受此开关影响）。请确认已知晓上述风险。',
      confirmText: '确认开启',
      danger: true,
    })
    if (!ok) return
  }
  submitting.value = true
  try {
    const body: Schemas['ChannelSwitchSettingsPatch'] = needsConfirm
      ? { antigravityOAuthEnabled: true, confirmAntigravityRisk: true }
      : { antigravityOAuthEnabled: target }
    await api.patch<ChannelSwitches>('/settings/channel-switches', body, {
      ifMatch: data.value.revision,
    })
    await res.load()
    toast(target ? 'Antigravity OAuth 已开启' : 'Antigravity OAuth 已关闭', 'success')
  } catch (err) {
    saveError.value = errorTitle(err)
  } finally {
    submitting.value = false
  }
}

function reset(): void {
  saveError.value = ''
  res.reset()
}
</script>

<template>
  <SettingsSection
    title="渠道开关"
    description="单独控制特定 OAuth 渠道的全局接入状态，修改后立即生效；API 渠道不受影响。"
    :dirty="dirty"
    :saving="submitting"
    :loading="loading && !draft"
    :error="saveError || (error ? errorTitle(error) : '')"
    @save="save"
    @reset="reset"
  >
    <template v-if="draft">
      <Field
        label="Antigravity OAuth"
        hint="默认关闭。关闭时不允许接入和使用 Antigravity OAuth（包括已登录的账号），不影响任何 API 渠道。"
        inline
      >
        <Switch v-model="draft.antigravityOAuthEnabled" label="Antigravity OAuth" />
      </Field>
      <p v-if="enablingAntigravity" class="warn">
        <TriangleAlert /> 该功能疑似会被上游检测到，存在账号验证或封禁风险；点击保存前需再次确认。
      </p>
    </template>
  </SettingsSection>
</template>

<style scoped>
.warn {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  font-size: 12px;
  color: var(--red);
  background: color-mix(in srgb, var(--red) 9%, transparent);
}
.warn svg {
  width: 14px;
  height: 14px;
  flex-shrink: 0;
}
</style>
