import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import ts from 'typescript'

function loadTs(relPath, deps = {}) {
  const source = readFileSync(new URL(relPath, import.meta.url), 'utf8')
  const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText
  const mod = { exports: {} }
  new Function('require', 'exports', 'module', js)((id) => deps[id] || {}, mod.exports, mod)
  return mod.exports
}

const format = loadTs('../src/utils/format.ts')
const { compactPause, pauseDetails, pauseTiming, pauseScope } = loadTs('../src/utils/oauthPause.ts', {
  '@/utils/format': format,
})

// 2026-11-29 17:00:00 Asia/Shanghai
const now = Date.parse('2026-11-29T09:00:00Z')
const threeHoursLater = '2026-11-29T12:00:00Z' // 11-29 20:00:00
const quota = { scope: 'account', kind: 'quota', action: 'verify_quota', windows: [{ id: 'seven_day', upstreamResetAt: threeHoursLater }] }

test('concurrent account/model gates do not advertise just the first deadline', () => {
  const pause = compactPause([quota, { scope: 'model', kind: 'frozen', action: 'manual_clear', modelId: 'gpt-x' }], now)
  assert.match(pause.reason, /另有 1 项限制/)
  assert.equal(pause.timing, '多项限制，查看详情')
  assert.equal(pause.tone, 'red')
})

test('unknown, official, local and elapsed times remain distinct with relative countdowns', () => {
  assert.equal(pauseTiming({ scope: 'account', kind: 'quota', action: 'verify_quota' }, now), '重置时间未知')
  assert.equal(pauseTiming(quota, now), '官方重置：3小时后（11-29 20:00）')
  assert.equal(pauseTiming(quota, Date.parse(threeHoursLater)), '官方重置时间已到')
  assert.equal(pauseTiming({ ...quota, windows: [], localRetryAt: threeHoursLater }, now), '本地截止：3小时后（11-29 20:00）')
  assert.deepEqual(pauseDetails({ ...quota, localRetryAt: '2026-11-29T13:30:00Z' }, now), [
    '7 天窗口 · 官方重置：3小时后（11-29 20:00:00）',
    '本地截止：4小时 30分后（11-29 21:30:00）',
  ])
  assert.deepEqual(pauseDetails(quota, Date.parse(threeHoursLater)), [
    '7 天窗口 · 官方重置时间已到（原定 11-29 20:00:00）',
  ])
  assert.equal(pauseTiming({ ...quota, windows: [...quota.windows, { id: 'five_hour' }] }, now), '重置时间未知')
})

test('countdown formats days, exact days, hours+minutes, same-day/cross-midnight minutes and seconds cleanly', () => {
  const at = (iso) => pauseTiming({ scope: 'account', kind: 'quota', action: 'verify_quota', upstreamResetAt: iso }, now)
  // 3 days 5 hours -> 12-02 22:00
  assert.equal(at('2026-12-02T14:00:00Z'), '官方重置：3天 5小时后（12-02 22:00）')
  // exact 3 days (0 hours) -> no "0小时"
  assert.equal(at('2026-12-02T09:00:00Z'), '官方重置：3天后（12-02 17:00）')
  // 4 hours 20 minutes -> 11-29 21:20
  assert.equal(at('2026-11-29T13:20:00Z'), '官方重置：4小时 20分后（11-29 21:20）')
  // 18 minutes same day -> HH:mm only in compact
  assert.equal(
    pauseTiming({ scope: 'model', kind: 'cooldown', action: 'retry', localRetryAt: '2026-11-29T09:18:00Z' }, now),
    '本地重试：18分后（17:18）',
  )
  // 18 minutes crossing midnight (23:50 -> next day 00:08) -> keep MM-DD HH:mm
  const lateNight = Date.parse('2026-11-29T15:50:00Z')
  assert.equal(
    pauseTiming({ scope: 'model', kind: 'cooldown', action: 'retry', localRetryAt: '2026-11-29T16:08:00Z' }, lateNight),
    '本地重试：18分后（11-30 00:08）',
  )
  // 45 seconds -> compact omits date, details keep full timestamp
  assert.equal(
    pauseTiming({ scope: 'model', kind: 'cooldown', action: 'retry', localRetryAt: '2026-11-29T09:00:45Z' }, now),
    '本地重试：45秒后',
  )
  assert.deepEqual(
    pauseDetails({ scope: 'model', kind: 'cooldown', action: 'retry', localRetryAt: '2026-11-29T09:00:45Z' }, now),
    ['本地重试：45秒后（11-29 17:00:45）'],
  )
})

test('media and exact models never inherit the chat scope label', () => {
  assert.equal(pauseScope(quota, 'image'), '此账号的图片来源')
  assert.equal(pauseScope({ scope: 'model', modelId: 'image-a' }, 'image'), '此账号的 image-a')
  assert.equal(pauseScope({ scope: 'media', purpose: 'video' }, 'video'), '仅此视频来源')
})
