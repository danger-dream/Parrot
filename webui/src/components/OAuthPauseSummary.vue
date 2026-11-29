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
  padding: 5px 8px;
  border: 1px solid var(--pause-border);
  border-inline-start: 2.5px solid var(--pause-accent);
  border-radius: 7px;
  background: var(--pause-bg);
  --pause-accent: var(--text-3);
  --pause-title: var(--text);
  --pause-bg: var(--fill-3);
  --pause-border: var(--border);
  text-align: left;
}
.p-orange {
  --pause-accent: var(--orange);
  --pause-title: var(--text-orange);
  --pause-bg: color-mix(in srgb, var(--orange) 7%, transparent);
  --pause-border: color-mix(in srgb, var(--orange) 20%, transparent);
}
.p-red {
  --pause-accent: var(--red);
  --pause-title: var(--text-red);
  --pause-bg: color-mix(in srgb, var(--red) 7%, transparent);
  --pause-border: color-mix(in srgb, var(--red) 22%, transparent);
}
.p-neutral {
  --pause-title: var(--text-2);
}
.pause-reason, .pause-time { margin: 0; line-height: 1.42; }
.pause-reason { font-size: 11.5px; font-weight: 600; color: var(--pause-title); }
.pause-time { font-size: 11px; color: color-mix(in srgb, var(--text) 78%, transparent); font-variant-numeric: tabular-nums; }
</style>
