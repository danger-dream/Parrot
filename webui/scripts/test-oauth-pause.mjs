import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/utils/oauthPause.ts', import.meta.url), 'utf8')
const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText
const mod = { exports: {} }
new Function('require', 'exports', 'module', js)(() => ({ dateTime: String }), mod.exports, mod)
const { compactPause, pauseDetails, pauseTiming, pauseScope } = mod.exports
const now = Date.parse('2026-11-29T09:00:00Z')
const later = '2026-11-29T12:00:00Z'
const quota = { scope: 'account', kind: 'quota', action: 'verify_quota', windows: [{ id: 'seven_day', upstreamResetAt: later }] }

test('concurrent account/model gates do not advertise just the first deadline', () => {
  const pause = compactPause([quota, { scope: 'model', kind: 'frozen', action: 'manual_clear', modelId: 'gpt-x' }], now)
  assert.match(pause.reason, /另有 1 项限制/)
  assert.equal(pause.timing, '多项限制，查看详情')
  assert.equal(pause.tone, 'red')
})

test('unknown, official, local and elapsed times remain distinct', () => {
  assert.equal(pauseTiming({ scope: 'account', kind: 'quota', action: 'verify_quota' }, now), '重置时间未知')
  assert.equal(pauseTiming(quota, now), `官方重置：${later}`)
  assert.equal(pauseTiming(quota, Date.parse(later)), '官方重置时间已到')
  assert.equal(pauseTiming({ ...quota, windows: [], localRetryAt: later }, now), `本地截止：${later}`)
  assert.deepEqual(pauseDetails({ ...quota, localRetryAt: '2026-11-29T13:00:00Z' }, now), [
    `7 天窗口 · 官方重置：${later}`, '本地截止：2026-11-29T13:00:00Z',
  ])
  assert.equal(pauseTiming({ ...quota, windows: [...quota.windows, { id: 'five_hour' }] }, now), '重置时间未知')
})

test('media and exact models never inherit the chat scope label', () => {
  assert.equal(pauseScope(quota, 'image'), '此账号的图片来源')
  assert.equal(pauseScope({ scope: 'model', modelId: 'image-a' }, 'image'), '此账号的 image-a')
  assert.equal(pauseScope({ scope: 'media', purpose: 'video' }, 'video'), '仅此视频来源')
})
