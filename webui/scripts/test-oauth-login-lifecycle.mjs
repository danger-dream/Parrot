import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import * as Vue from 'vue'
import { parse, compileScript } from 'vue/compiler-sfc'
import ts from 'typescript'

const filename = new URL('../src/pages/oauth/AddAccountModal.vue', import.meta.url)
const { descriptor } = parse(readFileSync(filename, 'utf8'), { filename: filename.pathname })
const js = ts.transpileModule(compileScript(descriptor, { id: 'test-oauth-login-lifecycle' }).content, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText
const settled = () => new Promise((resolve) => setImmediate(resolve))
const response = (enabled) => ({ data: { antigravityOAuthEnabled: enabled, revision: 'r1' } })
const login = (id) => ({ data: { flowId: id, flowSecret: `secret-${id}`, authUrl: 'https://example.invalid/auth', expiresAt: '2099-01-01T00:00:00Z' } })
function deferred() {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

function mountDialog({ relogin = true, create, cancel } = {}) {
  const reads = [], posts = [], navigations = [], toasts = []
  const open = Vue.ref(true)
  const api = {
    get(path) {
      if (path !== '/settings/channel-switches') return Promise.resolve({ data: [] })
      const pending = deferred()
      reads.push(pending)
      return pending.promise
    },
    async post(path, body) {
      posts.push({ path, body })
      if (path === '/oauth/login-flows') return create ? create(posts.filter((p) => p.path === path).length) : login('oflow-current')
      if (path.endsWith('/cancel')) return cancel ? cancel(path) : { data: {} }
      assert.fail(`unexpected POST ${path}`)
    },
  }
  const mod = { exports: {} }
  function require(id) {
    if (id === 'vue') return Vue
    if (id === '@/api/client') return { api, enc: encodeURIComponent }
    if (id === '@/links') return { goPage: (...args) => navigations.push(args) }
    if (id === '@/stores/ui') return { toast: (...args) => toasts.push(args) }
    if (id === './meta') return { pick: (value, key) => value?.[key], PROVIDER_ORDER: [], providerMeta: () => ({}) }
    if (id === './oauthApi') return { errorLine: (err) => err.message, errorToast: (err) => toasts.push([err.message]) }
    return {}
  }
  let timer = 0
  const window = { setTimeout: () => ++timer, clearTimeout() {}, setInterval: () => ++timer, clearInterval() {} }
  new Function('require', 'exports', 'module', 'window', js)(require, mod.exports, mod, window)
  const component = mod.exports.default
  component.render = () => null
  const renderer = Vue.createRenderer({
    createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
    insert() {}, remove() {}, setText() {}, setElementText() {}, patchProp() {},
    parentNode: () => null, nextSibling: () => null,
  })
  let instance
  const app = renderer.createApp({
    setup: () => () => Vue.h(component, {
      open: open.value,
      relogin: relogin ? { accountId: 'audit-antigravity', provider: 'antigravity' } : null,
      onClose: () => { open.value = false },
      ref: (value) => { if (value) instance = value.$ },
    }),
  })
  app.mount({})
  return {
    state: () => instance.setupState, reads, posts, navigations, toasts,
    isOpen: () => open.value, unmount: () => app.unmount(),
    async setOpen(value) { open.value = value; await Vue.nextTick() },
    creates: () => posts.filter((p) => p.path === '/oauth/login-flows'),
    cancels: () => posts.filter((p) => p.path.endsWith('/cancel')),
  }
}

test('closing and reopening before channel reads finish creates only the current login', async () => {
  const dialog = mountDialog()
  try {
    await dialog.state().close()
    await dialog.setOpen(true)
    assert.equal(dialog.reads.length, 2)
    dialog.reads[0].resolve(response(true))
    dialog.reads[1].resolve(response(true))
    await settled()
    assert.equal(dialog.creates().length, 1)
    assert.equal(dialog.state().flow.flowId, 'oflow-current')
  } finally { dialog.unmount() }
})

test('a stale disabled response cannot close or redirect a newly opened login', async () => {
  const dialog = mountDialog()
  try {
    await dialog.state().close()
    await dialog.setOpen(true)
    dialog.reads[0].resolve(response(false))
    dialog.reads[1].resolve(response(true))
    await settled()
    assert.equal(dialog.isOpen(), true)
    assert.deepEqual(dialog.navigations, [])
    assert.equal(dialog.state().antigravityOAuthEnabled, true)
    assert.equal(dialog.creates().length, 1)
  } finally { dialog.unmount() }
})

test('a closed or unmounted dialog cannot start a delayed login', async () => {
  for (const unmount of [false, true]) {
    const dialog = mountDialog()
    try {
      if (unmount) dialog.unmount()
      else await dialog.state().close()
      dialog.reads[0].resolve(response(true))
      await settled()
      assert.equal(dialog.creates().length, 0)
      assert.deepEqual(dialog.navigations, [])
    } finally { if (!unmount) dialog.unmount() }
  }
})

test('only one login creation runs while its response is pending', async () => {
  const pending = deferred()
  const dialog = mountDialog({ create: () => pending.promise })
  try {
    dialog.reads[0].resolve(response(true))
    await settled()
    const first = dialog.state().startFlow()
    const second = dialog.state().startFlow()
    await settled()
    const count = dialog.creates().length
    pending.resolve(login('oflow-one'))
    await Promise.all([first, second])
    await settled()
    assert.equal(count, 1)
    assert.equal(dialog.state().busy, false)
  } finally { dialog.unmount() }
})

test('regenerating retires the old flow once before creating a replacement', async () => {
  const pending = deferred()
  const dialog = mountDialog({ cancel: () => pending.promise })
  try {
    dialog.reads[0].resolve(response(true))
    await settled()
    const first = dialog.state().startFlow()
    const second = dialog.state().startFlow()
    await settled()
    const cancellations = dialog.cancels().length
    assert.equal(dialog.creates().length, 1)
    pending.resolve({ data: {} })
    await Promise.all([first, second])
    assert.equal(cancellations, 1)
    assert.equal(dialog.creates().length, 2)
  } finally { dialog.unmount() }
})

test('a creation response from an old opening is cancelled without replacing the current flow', async () => {
  const old = deferred(), current = deferred()
  const dialog = mountDialog({ create: (n) => n === 1 ? old.promise : current.promise })
  try {
    dialog.reads[0].resolve(response(true))
    await settled()
    await dialog.setOpen(false)
    await dialog.setOpen(true)
    dialog.reads[1].resolve(response(true))
    await settled()
    current.resolve(login('oflow-new'))
    await settled()
    old.resolve(login('oflow-old'))
    await settled()
    assert.equal(dialog.state().flow.flowId, 'oflow-new')
    assert.deepEqual(dialog.cancels(), [{ path: '/oauth/login-flows/oflow-old/cancel', body: { flowSecret: 'secret-oflow-old' } }])
    assert.equal(dialog.state().busy, false)
  } finally { dialog.unmount() }
})

for (const relogin of [true, false]) {
  test(`disabled channel navigation passes its section separately (relogin=${relogin})`, async () => {
    const dialog = mountDialog({ relogin })
    try {
      dialog.reads[0].resolve(response(false))
      await settled()
      if (!relogin) { dialog.state().choose('antigravity'); await settled() }
      assert.deepEqual(dialog.navigations, [['/settings', { section: 'channel-switches' }]])
      assert.equal(dialog.creates().length, 0)
      assert.equal(dialog.isOpen(), false)
    } finally { dialog.unmount() }
  })
}

test('account detail uses the same section query as the login dialog', () => {
  const source = readFileSync(new URL('../src/pages/oauth/AccountDetail.vue', import.meta.url), 'utf8')
  assert.ok(source.includes("goPage('/settings', { section: 'channel-switches' })"))
  assert.ok(!source.includes("goPage('/settings?section=channel-switches')"))
})

test('an unavailable channel read still defers final admission to the server', async () => {
  const dialog = mountDialog()
  try {
    dialog.reads[0].reject(new Error('fixture read failure'))
    await settled()
    assert.equal(dialog.creates().length, 1)
    assert.deepEqual(dialog.navigations, [])
    await dialog.state().close()
    await settled()
    assert.equal(dialog.cancels().length, 1)
    assert.equal(dialog.isOpen(), false)
  } finally { dialog.unmount() }
})
