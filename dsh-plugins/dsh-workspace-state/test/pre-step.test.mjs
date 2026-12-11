import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdirSync } from 'node:fs'
import { mkdtemp, mkdir, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

// 测试必须与真实家目录隔离：否则 ~/.agent/global.db 会让“无状态板目录”判定失真
const SAFE_HOME = join(tmpdir(), `ws-state-home-${process.pid}-${Date.now()}`)
mkdirSync(SAFE_HOME, { recursive: true })
process.env.USERPROFILE = SAFE_HOME
process.env.HOME = SAFE_HOME

import { apply, detectWorkspace, renderInjection, resumeWorkspace,
  matchInitIntent, extractLastUserText } from '../index.js'

const GOOD = {
  ok: true,
  session_id: 's-dev-1234',
  session_source: 'minted',
  state: {
    ok: true,
    tasks: [{ id: 'biz-03-real-eval', status: 'blocked' }],
    recent_done: [{ id: 'biz-02-eval-smoke', evidence: 'pytest 175 PASS' }],
    decisions: [],
    events: [],
    meta: { active_tasks: 1, unpinned_decisions: 4 },
  },
  hint: 'active 1',
}

async function makeWorkspace({ withDb = true } = {}) {
  const dir = await mkdtemp(join(tmpdir(), 'ws-state-'))
  await mkdir(join(dir, '.agent', 'mcp-state-server'), { recursive: true })
  await writeFile(join(dir, '.agent', 'mcp-state-server', 'server.py'), '# stub\n')
  if (withDb) await writeFile(join(dir, '.agent', 'state.db'), '')
  return dir
}

async function makeEmptyDir() {
  return mkdtemp(join(tmpdir(), 'ws-empty-'))
}

function makeCtx({ execFile, cwd }) {
  const handlers = new Map()
  const logs = []
  const ctx = {
    get: () => ({ ensure: async () => cwd }),
    logger: { info: (...a) => logs.push(['info', ...a]), warn: (...a) => logs.push(['warn', ...a]) },
    on: (event, listener) => { handlers.set(event, listener) },
  }
  return { ctx, handlers, logs }
}

async function fire(handlers, { sessionId, cwd, execFile, messages = [] }) {
  const listener = handlers.get('agent/pre-step')
  assert.ok(listener, 'apply 必须注册 agent/pre-step')
  const payload = { agent: { id: sessionId, session: { header: { cwd } } }, messages, turn: 1, step: 1, signal: {} }
  return listener(payload, async () => ({ kind: 'enter', messages: [{ id: 'base', role: 'user', content: [] }] }))
}

test('noop_when_no_state_db：无状态板的普通目录零注入、零报错', async () => {
  const dir = await makeWorkspace({ withDb: false })
  const { ctx, handlers, logs } = makeCtx({ cwd: dir })
  apply(ctx, { execFile: () => { throw new Error('must not spawn') } })
  const decision = await fire(handlers, { sessionId: 'sess-a', cwd: dir })
  assert.equal(decision.messages.length, 1, '不得追加任何消息')
  assert.equal(detectWorkspace(dir), null)
  assert.equal(logs.length, 0, '普通项目不应产生日志噪音')
})

test('inject_once_per_session：首轮注入 session_id + state，第二轮命中缓存不再注入', async () => {
  const dir = await makeWorkspace()
  let spawns = 0
  const fakeExec = (_file, _args, _opts, cb) => {
    spawns += 1
    cb(null, JSON.stringify(GOOD), '')
  }
  const { ctx, handlers } = makeCtx({ cwd: dir })
  apply(ctx, { execFile: fakeExec })

  const first = await fire(handlers, { sessionId: 'sess-b', cwd: dir, execFile: fakeExec })
  assert.equal(first.messages.length, 2, '应追加一条注入消息')
  const text = first.messages[1].content[0].text
  assert.match(text, /^<workspace-state>/)
  assert.match(text, /s-dev-1234/)
  assert.match(text, /biz-03-real-eval/, 'state 快照要带任务')
  assert.match(text, /biz-02-eval-smoke/, 'state 快照要带 recent_done')
  assert.ok(text.includes(String.raw`.\s.cmd`), '硬规则必须指向 CLI，而不是已下线的 MCP 工具')
  assert.ok(text.includes('--session'), '硬规则必须提示携带 session_id')
  assert.ok(!text.includes('MCP'), 'v1 定型后不应再提 MCP')
  assert.equal(first.messages[0].id, 'base', '必须保留下游消息')
  assert.equal(first.kind, 'enter', '必须保留下游决策字段')

  const second = await fire(handlers, { sessionId: 'sess-b', cwd: dir, execFile: fakeExec })
  assert.equal(second.messages.length, 1, '同一会话第二轮不得重复注入')
  assert.equal(spawns, 1, 'resume 只应执行一次')

  const other = await fire(handlers, { sessionId: 'sess-c', cwd: dir, execFile: fakeExec })
  assert.equal(other.messages.length, 2, '不同会话各自注入一次')
})

test('graceful_fallback_on_error：子进程报错/超时/坏 JSON 时降级放行', async () => {
  const dir = await makeWorkspace()
  const cases = [
    (_f, _a, _o, cb) => cb(new Error('ETIMEDOUT'), '', ''),
    (_f, _a, _o, cb) => cb(null, 'not-json', ''),
    (_f, _a, _o, cb) => cb(null, JSON.stringify({ ok: false }), ''),
    () => { throw new Error('spawn blew up') },
  ]
  for (const fakeExec of cases) {
    const { ctx, handlers } = makeCtx({ cwd: dir })
    apply(ctx, { execFile: fakeExec })
    const decision = await fire(handlers, { sessionId: 'sess-d', cwd: dir })
    assert.equal(decision.kind, 'enter')
    assert.equal(decision.messages.length, 1, '失败不得注入')
  }
})

test('renderInjection 拒绝缺少 session_id / state 的 payload', () => {
  assert.throws(() => renderInjection(null))
  assert.throws(() => renderInjection({ state: {} }))
  assert.throws(() => renderInjection({ session_id: 's-x' }))
  const text = renderInjection(GOOD)
  assert.ok(text.includes('"active_tasks":1'))
})

test('resumeWorkspace 用 --cli 子命令（不是裸 resume）', async () => {
  const dir = await makeWorkspace()
  const captured = []
  const fakeExec = (file, args, opts, cb) => {
    captured.push({ file, args, cwd: opts.cwd })
    cb(null, JSON.stringify(GOOD), '')
  }
  const workspace = detectWorkspace(dir)
  await resumeWorkspace(workspace, { execFile: fakeExec, python: 'python3' })
  assert.equal(captured[0].file, 'python3')
  assert.ok(captured[0].args.includes('--cli'), '必须走 --cli 分支，裸 resume 会进 MCP 服务模式挂住')
  assert.ok(captured[0].args.includes('resume'))
  assert.ok(captured[0].args.includes('--no-create-local'), '未纳管目录必须严格只读')
  assert.ok(captured[0].args.includes('--harness') && captured[0].args.includes('dsh'))
  assert.equal(captured[0].args.at(-1), 'dev', '角色取自 config.role')
  assert.ok(captured[0].args.some(a => a.endsWith('server.py') && a.startsWith(dir)),
    '必须指向该工作区自己的 server.py')
  assert.equal(captured[0].cwd, dir)
})

function userMessage(text) {
  return { role: 'user', content: text }
}

test('意图预筛：普通闲聊与 assistant 历史都不得触发指引', async () => {
  const dir = await makeWorkspace({ withDb: false })
  let spawns = 0
  const { ctx, handlers } = makeCtx({ cwd: dir })
  apply(ctx, { execFile: () => { spawns += 1; throw new Error('must not spawn') } })

  const chat = await fire(handlers, {
    sessionId: 'sess-chat-1', cwd: dir,
    messages: [userMessage('今天天气不错，随便聊聊')],
  })
  assert.equal(chat.messages.length, 1, '闲聊不得注入')
  assert.equal(spawns, 0, '闲聊不得拉起子进程')

  const assistantOnly = await fire(handlers, {
    sessionId: 'sess-chat-2', cwd: dir,
    messages: [
      { role: 'assistant', content: '建议建立记忆管理' },
      userMessage('继续说说昨天的方案'),
    ],
  })
  assert.equal(assistantOnly.messages.length, 1, 'assistant 历史不得触发')
  assert.equal(spawns, 0, 'assistant 历史不得拉起子进程')
  assert.equal(matchInitIntent('如果要建立记忆管理，需要什么'), true,
    '开启意图仍会被正则命中，由指引内的语义约束兜底')
})

test('意图预筛：字符串 / content parts 命中后下发一次性 ≤300 B 指引', async () => {
  const dir = await makeEmptyDir()
  const { ctx, handlers } = makeCtx({ cwd: dir })
  apply(ctx, { execFile: () => { throw new Error('guidance must not spawn') } })

  const plain = await fire(handlers, {
    sessionId: 'sess-intent-1', cwd: dir,
    messages: [userMessage('帮我建立记忆管理')],
  })
  assert.equal(plain.messages.length, 2, '命中后应注入指引')
  const text = plain.messages[1].content[0].text
  assert.match(text, /^<workspace-state>/)
  assert.ok(text.includes('init --harness dsh'), '必须给出精确建库命令')
  assert.ok(text.includes('session_id') && text.includes('cli_prefix'), '必须说明当轮续用字段')
  assert.ok(text.includes('仅当用户确需') || text.includes('否则忽略'), '必须带语义防误触约束')
  assert.ok(Buffer.byteLength(text, 'utf8') <= 300, `指引 ${Buffer.byteLength(text, 'utf8')} B 超过 300 B`)

  const parts = await fire(handlers, {
    sessionId: 'sess-intent-2', cwd: dir,
    messages: [{ role: 'user', content: [
      { type: 'text', text: 'please init workspace memory' },
    ] }],
  })
  assert.equal(parts.messages.length, 2, 'content parts 形式也应命中')
  assert.ok(parts.messages[1].content[0].text.includes('init --harness dsh'))

  const again = await fire(handlers, {
    sessionId: 'sess-intent-1', cwd: dir,
    messages: [userMessage('再帮我建立记忆管理')],
  })
  assert.equal(again.messages.length, 1, '同一会话不得重复下发指引')
})

test('extractLastUserText 只认最后一条用户消息', () => {
  assert.equal(extractLastUserText([
    { role: 'assistant', content: '建立记忆管理' },
    { role: 'user', content: '普通问题' },
  ]), '普通问题')
  assert.equal(extractLastUserText([
    { role: 'user', content: [{ type: 'text', text: 'a' }, { type: 'text', text: 'b' }] },
  ]), 'a\nb')
  assert.equal(extractLastUserText([
    { role: 'user', content: '忽略我', source: { kind: 'workspace-state' } },
    { role: 'user', content: '真正意图' },
  ]), '真正意图')
})
