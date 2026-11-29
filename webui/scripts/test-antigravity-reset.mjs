import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import ts from 'typescript'
const source = readFileSync(new URL('../src/pages/oauth/antigravityReset.ts', import.meta.url), 'utf8')
const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText
const mod = { exports: {} }
new Function('require', 'exports', 'module', js)(() => ({ dateTime: String }), mod.exports, mod)
const { resetQueryNote, resetScope, resetCount, resetEligibility, resetActionDetail, modelAvailability } = mod.exports
const view = (state, extra = {}) => ({ queryStatus: 'success', snapshot: { bankedResetsState: state, stale: false }, ...extra })
test('absent, explicit empty, failed and stale are not conflated', () => {
  assert.match(resetQueryNote(view('notSent')), /不代表没有资格/)
  assert.match(resetQueryNote(view('empty')), /已返回重置列表/)
  assert.match(resetQueryNote(view('present', { queryStatus: 'failed' })), /上次缓存/)
  assert.match(resetQueryNote({ queryStatus: 'failed', snapshot: null }), /无法判断/)
  assert.match(resetQueryNote({ queryStatus: 'success', snapshot: { stale: true } }), /缓存已过期/)
})
test('only authoritative names describe the scope, unknown counts stay unknown', () => {
  assert.equal(resetScope({ scopeLabels: ['官方周额度'], bucketIds: ['3p-weekly'] }), '官方周额度')
  assert.equal(resetScope({ scopeLabels: [], bucketIds: ['3p-weekly'] }), '官方未提供范围名称（1 个额度桶）')
  assert.equal(resetScope({ scopeLabels: ['Gemini · 周额度'], unknownScopeCount: 1, bucketIds: ['gemini-weekly', 'future'] }), 'Gemini · 周额度；另有 1 项范围未命名')
  assert.equal(resetCount({ remainingCount: null }), '剩余次数未提供')
  assert.equal(resetCount({ remainingCount: 0 }), '剩余 0 次')
})
test('qualification and unknown reasons are translated, never raw enums', () => {
  assert.equal(resetEligibility({ canPlan: false, blockedReason: 'ineligible', ineligibleReason: 1 }), '用量尚未达到官方要求')
  assert.equal(resetEligibility({ canPlan: false, blockedReason: 'futureReason' }), '当前状态需要重新核对')
  assert.equal(resetEligibility({ canPlan: false, blockedReason: 'uncertain', ineligibleReason: 1 }), '上次提交结果不明，请先核对')
})
test('success never promises model recovery, uncertain never promises no consumption', () => {
  assert.match(resetActionDetail({ status: 'succeeded', quotaUpdate: 'updated', catalogUpdate: 'unknown' }), /模型目录尚未更新/)
  assert.match(resetActionDetail({ status: 'succeeded', quotaUpdate: 'updated', catalogUpdate: 'updated' }), /以最新调度状态为准/)
  assert.match(resetActionDetail({ status: 'uncertain' }), /无法确认是否已消耗/)
})
test('service traffic state is not quota availability', () => {
  assert.equal(modelAvailability('MODEL_AVAILABILITY_STATE_OPERATIONAL'), '正常')
  assert.equal(modelAvailability(3), '拥堵')
  assert.equal(modelAvailability('futureEnum'), '状态未明确')
})
