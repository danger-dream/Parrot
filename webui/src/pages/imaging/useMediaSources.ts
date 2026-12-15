import { ref } from 'vue'
import { api, enc, type Schemas } from '@/api/client'
import { toast } from '@/stores/ui'
import { errorDetail, errorTitle } from '@/utils/errors'

type Source = Schemas['MediaSourceData']

export function useMediaSources(kind: Schemas['MediaKind'], onChanged?: () => void) {
  const path = `/media/${kind}/sources`
  const noun = { image: '图片', video: '视频' }[kind]
  const items = ref<Source[] | null>(null)
  const error = ref('')
  const busy = ref(new Set<string>())
  let sequence = 0

  async function load(): Promise<void> {
    const current = ++sequence
    try {
      const r = await api.get<Schemas['MediaSourcesData']>(path)
      if (current !== sequence) return
      items.value = r.data.sources
      error.value = ''
    } catch (err) {
      if (current === sequence) error.value = errorTitle(err)
    }
  }

  async function toggle(s: Source, enabled: boolean): Promise<void> {
    busy.value.add(s.sourceId)
    try {
      const r = await api.patch<Source>(`${path}/${enc(s.sourceId)}`, { enabled }, { ifMatch: s.revision })
      ++sequence // Discard any list loaded before this change.
      if (items.value) items.value = items.value.map((x) => (x.sourceId === s.sourceId ? r.data : x))
      toast(enabled ? `已允许 ${s.label} 用于${noun}` : `已停止 ${s.label} 用于${noun}`, 'success')
      onChanged?.()
    } catch (err) {
      toast(errorTitle(err), 'error', errorDetail(err), 7000)
      await load()
    } finally {
      busy.value.delete(s.sourceId)
    }
  }

  return { items, error, busy, load, toggle }
}
