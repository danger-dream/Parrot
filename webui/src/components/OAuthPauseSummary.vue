<script setup lang="ts">
import type { PauseLines } from '@/utils/oauthPause'

defineProps<{ status: PauseLines; title?: string }>()
</script>

<template>
  <div class="pause-compact" :class="`p-${status.tone}`" :title="title || `${status.reason}\n${status.timing}`">
    <p class="pause-reason truncate">{{ status.reason }}</p>
    <p class="pause-time truncate">{{ status.timing }}</p>
  </div>
</template>

<style scoped>
.pause-compact {
  min-width: 0;
  padding: 4px 7px;
  border-inline-start: 2px solid var(--state-color);
  border-radius: 6px;
  background: color-mix(in srgb, var(--state-color) 8%, var(--surface));
  --state-color: var(--text-3);
  text-align: left;
}
.p-orange { --state-color: var(--orange); }
.p-red { --state-color: var(--red); }
.pause-reason, .pause-time { margin: 0; line-height: 1.45; }
.pause-reason { font-size: 11.5px; font-weight: 550; color: var(--text); }
.pause-time { font-size: 11px; color: var(--text-2); }
</style>
