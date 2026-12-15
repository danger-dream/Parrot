<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api, enc, type Schemas } from '@/api/client'
import { useResource } from '@/composables/useResource'
import { toast } from '@/stores/ui'
import { errorDetail, errorTitle } from '@/utils/errors'
import Btn from '@/components/ui/Btn.vue'
import CheckList from '@/components/ui/CheckList.vue'
import Modal from '@/components/ui/Modal.vue'
import { MCP_TOOLS, type ApiKey, type McpTool } from './meta'

const props = defineProps<{ open: boolean; k: ApiKey }>()
const emit = defineEmits<{ close: []; saved: [key: ApiKey] }>()

const selected = ref<string[]>([])
const saving = ref(false)
const mcp = useResource<Schemas['McpSettingsData']>('/mcp', { immediate: false })
const supported = (name: McpTool) => typeof mcp.data.value?.tools[name] === 'boolean'
const options = computed(() => MCP_TOOLS
  .filter((t) => supported(t.value))
  .map((t) => ({ value: t.value, label: t.label, hint: t.value })))
// Never silently turn a selection the server no longer recognises into an empty (follow-global) list.
const unavailable = computed(() => Boolean(mcp.error.value) || !options.value.length || props.k.mcpTools.some((name) => !supported(name)))

watch(
  () => props.open,
  (o) => {
    if (!o) return
    selected.value = [...props.k.mcpTools]
    mcp.load()
  },
)

async function save(): Promise<void> {
  if (mcp.loading.value || unavailable.value) return
  saving.value = true
  try {
    const res = await api.patch<ApiKey>(`/api-keys/${enc(props.k.keyId)}`, { mcpTools: selected.value as McpTool[] }, { ifMatch: props.k.revision })
    toast('MCP 工具设置已保存', 'success')
    emit('saved', res.data)
    emit('close')
  } catch (err) {
    toast(errorTitle(err), 'error', errorDetail(err), 7000)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <Modal :open="open" title="MCP 工具授权" :subtitle="k.name" width="sm" :dismissible="!saving" @close="emit('close')">
    <p v-if="mcp.loading.value" class="lead" role="status">正在加载工具…</p>
    <p v-else-if="unavailable" class="lead" role="alert">无法确认可授权的工具，请刷新后重试。</p>
    <template v-else>
      <p class="lead">不选表示<b>跟随全局开关</b>。勾选后只允许使用已在全局开启且在此选中的工具。</p>
      <CheckList v-model="selected" :options="options" :searchable="false" />
    </template>
    <template #footer>
      <Btn variant="ghost" :disabled="saving" @click="emit('close')">取消</Btn>
      <Btn variant="primary" :disabled="mcp.loading.value || unavailable" :loading="saving" @click="save">{{ selected.length ? `保存（${selected.length} 个）` : '保存（跟随全局）' }}</Btn>
    </template>
  </Modal>
</template>

<style scoped>
.lead {
  margin-bottom: 10px;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--text-2);
}
</style>
