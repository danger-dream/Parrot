// Mounted into Parrot's channel actions, using the same HttpOnly management session.
const endpoint = '/api/management/v1/agy-channels'
const button = document.createElement('button')
button.type = 'button'
button.id = 'agy-launch'
button.textContent = 'AGY 渠道'
const panel = document.createElement('dialog')
panel.id = 'agy-panel'
panel.setAttribute('aria-labelledby', 'agy-title')
panel.innerHTML = `
  <header><h2 id="agy-title">AGY 渠道</h2><div class="actions"></div>
  <button type="button" id="agy-close" aria-label="关闭">关闭</button></header>
  <div class="content"><p role="status"></p><main></main></div>`
document.body.append(panel)
const $ = selector => panel.querySelector(selector)
const main = $('main'), actions = $('.actions'), status = $('[role=status]')
function mount() {
  const head = document.querySelector('#app .page > header.head')
  const slot = head?.querySelector('.actions')
  if (head?.querySelector('h2')?.textContent.trim() === 'API 渠道' && slot) {
    if (!button.isConnected) slot.insertBefore(button, slot.lastElementChild)
  } else {
    button.remove()
    if (panel.open) panel.close()
  }
}
new MutationObserver(mount).observe(document.querySelector('#app'), {childList: true, subtree: true})
mount()
let data, controller
button.onclick = () => { panel.showModal(); list() }
$('#agy-close').onclick = () => panel.close()
panel.onclose = () => { controller?.abort(); main.replaceChildren(); data = undefined }
function node(parent, tag, text, cls) {
  const el = document.createElement(tag)
  el.textContent = text
  if (cls) el.className = cls
  parent.append(el)
  return el
}
function action(parent, text, run, cls) {
  const b = node(parent, 'button', text, cls)
  b.type = 'button'
  b.onclick = run
  return b
}
function screen(title) {
  $('#agy-title').textContent = title
  actions.replaceChildren()
  status.textContent = ''
  main.replaceChildren()
  $('.content').scrollTop = 0
}
async function request(body) {
  controller?.abort()
  controller = new AbortController()
  const options = {signal: controller.signal, credentials:'same-origin', cache:'no-store'}
  if (body) Object.assign(options, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)})
  const response = await fetch(endpoint, options)
  if (response.status === 401) throw Error('管理会话已过期，请重新登录。')
  if (response.status === 403) throw Error('当前会话没有此操作权限，或页面来源未获允许。')
  const result = await response.json()
  if (!response.ok) throw Error(result.error?.fields?.length ? '请检查名称、模型和别名格式。' : result.error?.message || '请求失败，请刷新重试。')
  return result
}
const time = value => new Date(value).toLocaleString('zh-CN', {month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit'})
function pauses(parent, items) {
  for (const item of items) {
    const model = item.model === '__account__' ? '整个账号' : item.model
    node(parent, 'p', `${model} · ${item.until === -1 ? '永久冷却' : '冷却至 ' + time(item.until)}`, 'warn')
  }
}
function accountInfo(parent, email, models) {
  const a = data.accounts.find(x => x.email === email)
  if (!a || a.ambiguous) return node(parent, 'p', a ? '多个项目使用同一邮箱，无法唯一绑定。' : '请在 OAuth 账号页配置 Antigravity 账号。', 'warn')
  if (!a.available) node(parent, 'p', a.quotaDisabled ? '账号因额度停用' : '账号不可用', 'warn')
  const lines = [...a.quota]
  for (const id of new Set(models)) {
    const info = a.models[id]
    if (info?.remainingFraction != null || info?.resetTime) lines.push({group:id, window:'', remainingPercent:info.remainingFraction == null ? null : 100*info.remainingFraction, reset:info.resetTime})
  }
  node(parent, 'p', (lines.length ? '剩余额度（缓存）' : '暂无额度记录') + (a.fetchedAt ? ` · 账号更新于 ${time(a.fetchedAt)}` : '') + (a.stale ? ' · 上次刷新失败' : ''), 'hint')
  for (const q of lines) {
    const row = node(parent, 'div', '', 'quota')
    node(row, 'span', q.credits != null ? '积分' : `${q.group} ${q.window}`)
    if (q.remainingPercent != null) {
      const meter = node(row, 'meter', '')
      meter.max = 100; meter.value = q.remainingPercent; meter.setAttribute('aria-label',q.group + ' 剩余百分比')
    }
    node(row, 'strong', q.credits ?? (q.remainingPercent == null ? '未知' : `${+q.remainingPercent.toFixed(2)}%`))
    if (q.reset) node(row, 'span', `${time(q.reset)} 重置`, 'hint')
  }
  if (!a.cooldowns.length) node(parent, 'p', '账号无活动冷却', 'hint')
  pauses(parent, a.cooldowns)
}
async function list(message = '') {
  screen('AGY 渠道')
  status.textContent = '正在读取渠道…'
  try { data = await request() }
  catch (error) {
    if (error.name === 'AbortError') return
    status.textContent = message + ' ' + error.message
    action(actions, '重试', () => list())
    return
  }
  status.textContent = message
  action(actions, '刷新', () => list())
  action(actions, '新建 AGY', () => edit(), 'primary')
  node(main, 'p', data.channels.length ? '本月请求按北京时间统计，错误率为错误数 / 请求数。额度和冷却由同一账号的渠道共享。' : '还没有 AGY 渠道。新建时选择已有 Antigravity 账号，并为模型设置客户端别名。', 'hint')
  for (const ch of data.channels) {
    const section = node(main, 'section', '')
    const line = node(section, 'div', '', 'line')
    node(line, 'h3', ch.name)
    node(line, 'span', ch.enabled ? '已启用' : '已停用', ch.enabled ? 'on' : 'hint')
    action(line, '编辑', () => edit(ch))
    node(section, 'p', ch.accountEmail)
    node(section, 'p', ch.models.map(m => m.alias).join('、'), 'hint')
    const rate = ch.errorRate == null ? '—' : (100 * ch.errorRate).toFixed(2) + '%'
    node(section, 'p', `本月请求 ${ch.requests.toLocaleString()} 次　错误 ${ch.errors} 次　错误率 ${rate}`, 'stats')
    pauses(section, ch.cooldowns)
    accountInfo(section, ch.accountEmail, ch.models.map(m => m.real))
  }
}
function edit(ch) {
  screen(ch ? '编辑 AGY 渠道' : '新建 AGY 渠道')
  const form = node(main, 'form', '')
  form.innerHTML = `
    <div class="pair"><label>渠道名称<input name="channel" required maxlength="80" placeholder="例如 agy-main"></label>
    <label>Antigravity OAuth 账号<select name="account" required></select></label></div>
    <aside></aside>
    <div class="line"><h3>模型映射</h3><button type="button" id="agy-add">添加模型</button></div>
    <p class="hint">从账号目录选择或输入模型 ID。客户端请求使用右侧别名，别名不能重复。</p>
    <datalist id="agy-real"></datalist><datalist id="agy-alias"></datalist><div class="mappings"></div>
    <label>代理<select name="proxy"></select></label>
    <p class="hint">默认出口沿用 AGY 传输设置。可选代理来自网络设置中的 SOCKS5。</p>
    <div class="pair"><label>工具模式<select name="tools"><option value="client_only">仅客户端</option><option value="native_only">仅原生</option><option value="merge">合并</option></select></label>
    <label>系统提示模式<select name="system"><option value="append_system">追加到系统提示</option><option value="user_wrapper">包装为用户消息</option><option value="replace">替换系统提示</option></select></label></div>
    <footer><label><input type="checkbox" name="enabled">启用渠道</label><button type="button" id="agy-cancel">取消</button><button class="primary" type="submit">保存渠道</button></footer><p role="alert"></p>`
  const f = form.elements, mappings = $('.mappings')
  f.channel.value = ch?.name || ''
  f.channel.readOnly = !!ch
  f.enabled.checked = ch?.enabled ?? true
  f.account.add(new Option('请选择账号', ''))
  for (const a of data.accounts) {
    const option = new Option(a.email + (a.available ? '' : a.ambiguous ? '（重复邮箱）' : '（不可用）'), a.email)
    option.disabled = !a.available && a.email !== ch?.accountEmail
    f.account.add(option)
  }
  f.account.value = ch?.accountEmail || ''
  for (const p of data.proxies) f.proxy.add(new Option(p.name, p.id))
  if (ch?.proxyId === 'keep') f.proxy.add(new Option('保留现有代理（已隐藏）', 'keep'))
  if (ch?.proxyId === 'missing') f.proxy.add(new Option('原代理已失效，请重新选择', 'missing'))
  f.proxy.value = ch?.proxyId || ''
  f.tools.value = ch?.toolsMode || 'client_only'
  f.system.value = ch?.systemPromptMode || 'append_system'
  function update() {
    const a = data.accounts.find(a => a.email === f.account.value)
    const ids = Object.keys(a?.models || {})
    const known = data.channels.flatMap(c => c.models)
    $('#agy-real').replaceChildren()
    for (const id of new Set([...ids, ...known.map(m => m.real)])) $('#agy-real').append(new Option(id,id))
    const aliases = new Set([...known.map(m => m.alias), ...ids.map(id => 'agy-acp/' + id)])
    $('#agy-alias').replaceChildren(...Array.from(aliases, id => new Option(id,id)))
    $('aside').replaceChildren()
    if (a || !data.accounts.length) accountInfo($('aside'), f.account.value, [...mappings.children].map(row => row.children[0].value))
  }
  function add(m) {
    const row = node(mappings, 'div', '', 'mapping')
    row.innerHTML = `<input list="agy-real" placeholder="上游模型 ID" aria-label="上游模型 ID" required maxlength="160"><span>→</span><input list="agy-alias" placeholder="客户端别名" aria-label="客户端别名" required maxlength="160">`
    const [real,,alias] = row.children
    real.value = m?.real || ''
    alias.value = m?.alias || ''
    real.onchange = () => { if (!alias.value && real.value) alias.value = 'agy-acp/' + real.value; update() }
    action(row, '移除', () => { if (mappings.children.length > 1) row.remove(); else {real.value = '';alias.value = ''} update() })
    if (!m) real.focus()
  }
  for (const m of ch?.models.length ? ch.models : [{}]) add(m)
  update()
  f.account.onchange = update
  $('#agy-add').onclick = () => add()
  $('#agy-cancel').onclick = () => list()
  ;(ch ? f.account : f.channel).focus()
  form.onsubmit = async event => {
    event.preventDefault()
    const models = [...mappings.children].map(row => ({real:row.children[0].value.trim(), alias:row.children[2].value.trim()}))
    const payload = {name:f.channel.value.trim(), revision:ch?.revision, accountEmail:f.account.value,
      models, proxyId:f.proxy.value, toolsMode:f.tools.value, systemPromptMode:f.system.value, enabled:f.enabled.checked}
    const save = $('button[type=submit]')
    save.disabled = true
    try { await request(payload); await list(`已保存 ${payload.name}`) }
    catch (error) { if (error.name !== 'AbortError') { $('[role=alert]').textContent = error.message; save.disabled = false } }
  }
}
