import { onBeforeUnmount, onMounted, ref, type Ref } from 'vue'

/** Reactive wall clock for relative countdowns; updates on a shared interval while mounted. */
export function useNow(intervalMs = 30_000): Ref<number> {
  const now = ref(Date.now())
  let timer: number | undefined
  onMounted(() => {
    now.value = Date.now()
    timer = window.setInterval(() => (now.value = Date.now()), intervalMs)
  })
  onBeforeUnmount(() => window.clearInterval(timer))
  return now
}
