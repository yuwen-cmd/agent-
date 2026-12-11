/**
 * dsh-workspace-state v2 端到端验收（独立 node 脚本，不走 node --test 的子进程隔离）。
 *
 * 三个场景都用真实 python 子进程跑 `--cli resume`：
 *   1. 局部库 + 全局库都有   → 注入 global + local 两段
 *   2. 只有全局库（空白项目） → 靠 ~/.agent/server.py 兜底内核，仍能注入
 *   3. 两个库都没有           → detectWorkspace 返回 null，零注入、零子进程
 *
 * 沙箱内 Node 的 piped spawn 会 EPERM，需在完全权限下运行本脚本。
 * 用法：node dsh-plugins/dsh-workspace-state/test/two-tier.e2e.mjs
 */
import { execFile } from 'node:child_process'
import { mkdirSync, writeFileSync, readFileSync, existsSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { basename, dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { apply, detectWorkspace, renderInjection, resumeWorkspace, resolveWorkspaceRoot } from '../index.js'

const HERE = dirname(fileURLToPath(import.meta.url))
const SERVER = join(HERE, '..', '..', '..', 'server', 'server.py')
const FAILS = []
let SEQ = 0

function check(name, cond, detail = '') {
  console.log(`  ${cond ? 'PASS' : 'FAIL'}  ${name}${cond || !detail ? '' : `  → ${detail}`}`)
  if (!cond) FAILS.push(`${name}: ${detail}`)
}

function newRoot(tag) {
  const dir = join(tmpdir(), `ws-e2e-${tag}-${process.pid}-${SEQ++}-${Date.now()}`)
  mkdirSync(dir, { recursive: true })
  return dir
}

function runCli(cwd, env, args) {
  return new Promise((resolve, reject) => {
    execFile('python', ['-X', 'utf8', SERVER, '--cli', ...args],
      { cwd, env, timeout: 20000, encoding: 'utf8', windowsHide: true },
      (error, stdout, stderr) => {
        if (error) {
          reject(new Error(`cli ${args[0]} failed: ${error.message} ${String(stderr).slice(0, 300)}`))
          return
        }
        try { resolve(JSON.parse(String(stdout).trim())) } catch (err) { reject(err) }
      })
  })
}

function envFor(home) {
  return {
    ...process.env,
    USERPROFILE: home,
    HOME: home,
    AGENT_GLOBAL_DB: join(home, '.agent', 'global.db'),
    PYTHONIOENCODING: 'utf-8',
  }
}

async function seedGlobal(home, cwd) {
  await runCli(cwd, envFor(home), [
    'decide', '--global', '--key', 'env.e2e', '--value', '跨项目通用坑：先跑测试',
    '--tags', 'general', '--session', 's-e2e-global',
  ])
}

function makeCtx(cwd, execFileImpl) {
  const handlers = new Map()
  const logs = []
  const ctx = {
    get: () => ({ ensure: async () => cwd }),
    logger: {
      info: (...a) => logs.push(['info', ...a]),
      warn: (...a) => logs.push(['warn', ...a]),
    },
    on: (event, fn) => handlers.set(event, fn),
  }
  const fire = async (sessionId, messages = []) => {
    const listener = handlers.get('agent/pre-step')
    const payload = {
      agent: { id: sessionId, session: { header: { cwd } } },
      messages, turn: 1, step: 1, signal: {},
    }
    return listener(payload, async () => ({ kind: 'enter', messages: [{ id: 'base', role: 'user', content: [] }] }))
  }
  return { ctx, fire, logs, execFileImpl }
}

async function scenarioBoth() {
  console.log('\n[1] 局部库 + 全局库都有')
  const root = newRoot('both')
  const ws = join(root, 'project')
  const home = join(root, 'home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  await runCli(ws, envFor(home), ['claim', '--task-id', 'e2e-task', '--title', '端到端任务',
    '--session', 's-e2e', '--files', 'ml/e2e.py'])
  await runCli(ws, envFor(home), ['decide', '--key', 'local.note', '--value', '局部决策',
    '--session', 's-e2e', '--tags', 'dsh'])
  await seedGlobal(home, ws)

  const detected = detectWorkspace(ws)
  check('detectWorkspace 识别双库', detected !== null && detected.hasLocal && detected.hasGlobal,
    JSON.stringify(detected))
  check('局部 server.py 缺失时回退 ~/.agent/server.py',
    detected !== null && detected.server === join(home, '.agent', 'server.py'), detected?.server)

  const resume = await resumeWorkspace(detected)
  check('resume 返回 global 段', Boolean(resume.global) && resume.global.decisions.some(d => d.key === 'env.e2e'),
    JSON.stringify(resume.global)?.slice(0, 160))
  check('resume 返回局部任务', resume.state.tasks.some(t => t.id === 'e2e-task'),
    JSON.stringify(resume.state.tasks)?.slice(0, 160))
  check('resume 预算 <= 2048', resume.budget.total_bytes <= 2048, JSON.stringify(resume.budget))

  const { ctx, fire, logs } = makeCtx(ws)
  apply(ctx, { execFile })
  const decision = await fire('sess-both')
  const text = decision.messages[1]?.content?.[0]?.text ?? ''
  check('注入一条消息', decision.messages.length === 2, String(decision.messages.length))
  check('注入含 session_id', /session_id: dsh:/.test(text), text.slice(0, 120))
  check('注入含全局段', text.includes('env.e2e') && text.includes('global:'), text.slice(0, 240))
  check('注入含局部任务', text.includes('e2e-task'), text.slice(0, 240))
  check('注入含 --global / promote 写回指引',
    text.includes('--global') && text.includes('promote'), text.slice(-240))
  check('注入不含 MCP', !text.includes('MCP'))
  check('注入日志 1 条', logs.length === 1, JSON.stringify(logs))
}

async function scenarioGlobalOnly() {
  console.log('\n[2] 只有全局库（空白项目）')
  const root = newRoot('global-only')
  const ws = join(root, 'blank')
  const home = join(root, 'home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  // 先在别处写一次全局库：会部署 ~/.agent/server.py
  const seedWs = join(root, 'seed')
  mkdirSync(seedWs, { recursive: true })
  await seedGlobal(home, seedWs)
  check('兜底内核已部署', existsSync(join(home, '.agent', 'server.py')))

  const detected = detectWorkspace(ws)
  check('空白项目靠全局库被识别', detected !== null && detected.hasLocal === false && detected.hasGlobal,
    JSON.stringify(detected))

  const resume = await resumeWorkspace(detected)
  check('空白项目 resume 成功', resume.ok === true && Boolean(resume.session_id), JSON.stringify(resume).slice(0, 160))
  check('空白项目加载到全局规则',
    (resume.global?.decisions ?? []).some(d => d.key === 'env.e2e'),
    JSON.stringify(resume.global)?.slice(0, 200))
  check('空白项目指纹为 False', resume.tags.fingerprint === false, JSON.stringify(resume.tags))
  check('空白项目局部为空态', resume.local_empty === true && resume.state === null,
    JSON.stringify({ local_empty: resume.local_empty, state: resume.state }))
  check('resume 严格只读不建局部库', !existsSync(join(ws, '.agent', 'state.db')))

  const { ctx, fire } = makeCtx(ws)
  apply(ctx, { execFile })
  const decision = await fire('sess-global')
  const text = decision.messages[1]?.content?.[0]?.text ?? ''
  check('仅全局库时也能注入', decision.messages.length === 2 && text.includes('env.e2e'),
    text.slice(0, 200))
  check('局部为空时省略 local 板块', !text.includes('\nlocal:') && !text.includes('"tasks":[]'),
    text.slice(0, 240))
  check('仍保留全局段与水位', text.includes('global:') && text.includes('budget:'),
    text.slice(-240))
}

async function scenarioNeither() {
  console.log('\n[3] 两个库都没有（纯对话目录）')
  const root = newRoot('none')
  const ws = join(root, 'chat')
  const home = join(root, 'empty-home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  check('detectWorkspace 返回 null', detectWorkspace(ws) === null)
  let spawns = 0
  const bomb = () => { spawns += 1; throw new Error('must not spawn') }
  const { ctx, fire, logs } = makeCtx(ws)
  apply(ctx, { execFile: bomb })
  const decision = await fire('sess-none')
  check('零注入（只有下游原消息）', decision.messages.length === 1, String(decision.messages.length))
  check('零子进程', spawns === 0, String(spawns))
  check('零日志噪音', logs.length === 0, JSON.stringify(logs))
  check('不创建 .agent', !existsSync(join(ws, '.agent')))
}

function scenarioRenderBackCompat() {
  console.log('\n[4] renderInjection 向后兼容（旧 payload 无 global/tags）')
  const legacy = {
    ok: true, session_id: 's-dev-1234',
    state: { ok: true, tasks: [{ id: 't-old' }], decisions: [], events: [], meta: { active_tasks: 1 } },
  }
  const text = renderInjection(legacy)
  check('旧 payload 仍能注入', text.startsWith('<workspace-state>') && text.includes('"active_tasks":1'))
  check('旧 payload 不产生 global 行', !text.includes('global:'))
  let threw = false
  try { renderInjection({ session_id: 's-x' }) } catch { threw = true }
  check('缺 state 仍拒绝', threw)
}

async function scenarioRepoFallback() {
  console.log('\n[5] 仅局部库、两处内核都缺失 → 同仓 server/server.py 回退（D1）')
  const root = newRoot('repo-fallback')
  const ws = join(root, 'project')
  const home = join(root, 'empty-home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  // 只用局部库：claim 会创建 <ws>/.agent/state.db，但不创建 mcp-state-server/
  await runCli(ws, envFor(home), ['claim', '--task-id', 'repo-task', '--title', '同仓内核任务',
    '--session', 's-repo', '--files', 'ml/repo.py'])
  check('局部 server.py 不存在', !existsSync(join(ws, '.agent', 'mcp-state-server', 'server.py')))
  check('全局 server.py 不存在', !existsSync(join(home, '.agent', 'server.py')))
  check('全局库不存在', !existsSync(join(home, '.agent', 'global.db')))

  const detected = detectWorkspace(ws)
  const expected = join(HERE, '..', '..', '..', 'server', 'server.py')
  check('三级回退命中同仓 server.py',
    detected !== null && resolve(detected.server) === resolve(expected), detected?.server)
  check('不产生局部副本', !existsSync(join(ws, '.agent', 'mcp-state-server')))

  const resume = await resumeWorkspace(detected)
  check('同仓内核能跑 resume', resume.ok === true && Boolean(resume.session_id),
    JSON.stringify(resume).slice(0, 160))
  check('resume 带回局部任务', resume.state.tasks.some(t => t.id === 'repo-task'),
    JSON.stringify(resume.state.tasks)?.slice(0, 160))
  check('resume 带 budget 水位行', String(resume.budget_line).startsWith('budget: '),
    String(resume.budget_line))

  const { ctx, fire } = makeCtx(ws)
  apply(ctx, { execFile })
  const decision = await fire('sess-repo')
  const text = decision.messages[1]?.content?.[0]?.text ?? ''
  check('E:\\Memory 式工作区也能注入',
    decision.messages.length === 2 && text.includes('repo-task'), text.slice(0, 200))
  check('注入含 budget 水位行', /budget: global \d+\/512B \| local \d+\/\d+B \(\d+ truncated\)/.test(text),
    text.slice(-240))
}

function scenarioKernelPriority() {
  console.log('\n[6] 三级内核优先级：局部 > ~/.agent > 同仓')
  const root = newRoot('priority')
  const repoServer = join(HERE, '..', '..', '..', 'server', 'server.py')

  // 场景 1：局部 server.py 存在（同仓/家目录也存在）
  const ws1 = join(root, 'with-local')
  const home1 = join(root, 'home1')
  mkdirSync(join(ws1, '.agent', 'mcp-state-server'), { recursive: true })
  mkdirSync(join(home1, '.agent'), { recursive: true })
  writeFileSync(join(ws1, '.agent', 'state.db'), '')
  const localServer = join(ws1, '.agent', 'mcp-state-server', 'server.py')
  writeFileSync(localServer, '# dummy\n')
  writeFileSync(join(home1, '.agent', 'server.py'), '# dummy\n')
  process.env.USERPROFILE = home1
  process.env.AGENT_GLOBAL_DB = join(home1, '.agent', 'global.db')
  check('优先级 1：局部 server.py 胜出',
    resolve(detectWorkspace(ws1)?.server ?? '') === resolve(localServer),
    detectWorkspace(ws1)?.server)

  // 场景 2：局部缺失、家目录内核存在
  const ws2 = join(root, 'with-global')
  const home2 = join(root, 'home2')
  mkdirSync(join(ws2, '.agent'), { recursive: true })
  mkdirSync(join(home2, '.agent'), { recursive: true })
  writeFileSync(join(ws2, '.agent', 'state.db'), '')
  const globalServer = join(home2, '.agent', 'server.py')
  writeFileSync(globalServer, '# dummy\nSERVER_VERSION = "3.3.0"\n')
  process.env.USERPROFILE = home2
  process.env.AGENT_GLOBAL_DB = join(home2, '.agent', 'global.db')
  check('优先级 2：局部缺失时用 ~/.agent/server.py',
    resolve(detectWorkspace(ws2)?.server ?? '') === resolve(globalServer),
    detectWorkspace(ws2)?.server)

  // 场景 3：两处都缺失，只剩同仓内核
  const ws3 = join(root, 'repo-only')
  const home3 = join(root, 'home3')
  mkdirSync(join(ws3, '.agent'), { recursive: true })
  mkdirSync(join(home3, '.agent'), { recursive: true })
  writeFileSync(join(ws3, '.agent', 'state.db'), '')
  process.env.USERPROFILE = home3
  process.env.AGENT_GLOBAL_DB = join(home3, '.agent', 'global.db')
  check('优先级 3：两处都缺失时回退同仓 server.py',
    resolve(detectWorkspace(ws3)?.server ?? '') === resolve(repoServer),
    detectWorkspace(ws3)?.server)
}

async function scenarioEmptySilent() {
  console.log('\n[7] 已纳管空库注入单行存根（P1）')
  const root = newRoot('empty-silent')
  const ws = join(root, 'project')
  const home = join(root, 'home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  const initOut = await runCli(ws, envFor(home), ['init'])
  check('init 预建空库', initOut.ok === true && initOut.scope === 'local', JSON.stringify(initOut))
  check('init 不生成 TASK.md', !existsSync(join(ws, 'TASK.md')))
  check('空库无任务无决策无事件', (await runCli(ws, envFor(home), ['state']))["tasks"].length === 0)

  const detected = detectWorkspace(ws)
  check('预建空库可被插件识别', detected !== null && detected.hasLocal === true, JSON.stringify(detected))
  const resume = await resumeWorkspace(detected, { harness: 'dsh' })
  check('空库 resume 标记 local_empty/global_empty/managed_empty',
    resume.local_empty === true && resume.global_empty === true && resume.managed_empty === true,
    JSON.stringify(resume).slice(0, 200))
  check('空库不返回 state 正文', resume.state === null, String(resume.state))
  check('stub_line <= 120 B 且含 session_id',
    Buffer.byteLength(resume.stub_line, 'utf8') <= 120 && resume.stub_line.includes(resume.session_id),
    resume.stub_line)
  check('harness 并入 detected_tags', (resume.tags.detected ?? []).includes('dsh'),
    JSON.stringify(resume.tags.detected))

  let spawns = 0
  const countingExec = (file, args, opts, cb) => {
    spawns += 1
    return execFile(file, args, opts, cb)
  }
  const { ctx, fire } = makeCtx(ws)
  apply(ctx, { execFile: countingExec })
  const first = await fire('sess-empty-1')
  const stub = first.messages[1]?.content?.[0]?.text ?? ''
  check('已纳管空库注入单行存根',
    first.messages.length === 2 && stub.startsWith('managed_empty:'), stub)
  check('存根不塞空局部/全局块',
    !stub.includes('local:') && !stub.includes('global:'), stub)
  const again = await fire('sess-empty-1')
  check('同会话后续轮次不重复注入', again.messages.length === 1, String(again.messages.length))
  check('空库只拉起一次子进程', spawns === 1, String(spawns))

  await runCli(ws, envFor(home), ['decide', '--key', 'e2e.later', '--value', '有数据了',
    '--session', 's-e2e'])
  const later = await fire('sess-empty-2')
  const text = later.messages[1]?.content?.[0]?.text ?? ''
  check('写入 1 条决策后新会话恢复标准注入',
    later.messages.length === 2 && text.startsWith('<workspace-state>'), text.slice(0, 120))
  check('标准注入含新写入的局部决策', text.includes('e2e.later'), text.slice(0, 240))
}

async function scenarioEmptyLocalWithGlobal() {
  console.log('\n[8] 局部空库 + 全局有匹配规则')
  const root = newRoot('empty-local-global')
  const ws = join(root, 'project')
  const home = join(root, 'home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  await runCli(ws, envFor(home), ['init'])
  await seedGlobal(home, ws)

  const resume = await resumeWorkspace(detectWorkspace(ws), { harness: 'dsh' })
  check('局部空、全局非空',
    resume.local_empty === true && resume.global_empty === false, JSON.stringify(resume).slice(0, 200))
  check('全局热桶有命中',
    (resume.global?.decisions ?? []).some(d => d.key === 'env.e2e'),
    JSON.stringify(resume.global)?.slice(0, 200))

  const { ctx, fire } = makeCtx(ws)
  apply(ctx, { execFile })
  const decision = await fire('sess-global-only-local-empty')
  const text = decision.messages[1]?.content?.[0]?.text ?? ''
  check('仅注入全局段', text.includes('env.e2e') && text.includes('global:'), text.slice(0, 240))
  check('不塞空白局部板块', !text.includes('\nlocal:'), text.slice(0, 240))
  check('仍带水位行', /budget: global \d+\/512B/.test(text), text.slice(-200))
}

async function scenarioEnsureGlobal() {
  console.log('\n[9] 首轮 pre-step --ensure-global 自动建空全局库')
  const root = newRoot('ensure-global')
  const ws = join(root, 'project')
  const home = join(root, 'home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  const initOut = await runCli(ws, envFor(home), ['init', '--local-only'])
  check('--local-only 只建局部库',
    initOut.ok === true && initOut.global_auto_init === false, JSON.stringify(initOut))
  check('局部库存在、全局库不存在',
    existsSync(join(ws, '.agent', 'state.db')) && !existsSync(join(home, '.agent', 'global.db')))

  let captured = null
  const spy = (file, args, opts, cb) => {
    captured = args
    return execFile(file, args, opts, cb)
  }
  const { ctx, fire } = makeCtx(ws)
  apply(ctx, { execFile: spy })
  const decision = await fire('sess-ensure')
  const stubText = decision.messages[1]?.content?.[0]?.text ?? ''
  check('已纳管空库首轮注入存根（非 0 Token 静默）',
    decision.messages.length === 2 && stubText.startsWith('managed_empty:'), stubText)
  check('resume 调用带 --ensure-global',
    Array.isArray(captured) && captured.includes('--ensure-global'), String(captured))
  check('resume 调用带 --harness dsh',
    Array.isArray(captured) && captured.includes('--harness') && captured.includes('dsh'),
    String(captured))
  check('空全局库已自动创建', existsSync(join(home, '.agent', 'global.db')))
  const g = await runCli(ws, envFor(home), ['search', '--tag', 'nope', '--global'])
  check('自动创建的全局库为空',
    g.ok === true && g.counts.decisions === 0 && g.counts.events === 0, JSON.stringify(g.counts))
}

async function scenarioVersionGuard() {
  console.log('\n[10] 内核版本防漂移与插件择优（P2）')
  const root = newRoot('version-guard')
  const ws = join(root, 'project')
  const home = join(root, 'home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  await runCli(ws, envFor(home), ['init'])
  const kernel = join(home, '.agent', 'server.py')
  check('init 部署当前版本内核',
    existsSync(kernel) && readFileSync(kernel, 'utf8').slice(0, 512).includes('SERVER_VERSION = "3.3.0"'))

  writeFileSync(kernel, 'SERVER_VERSION = "3.0.0"\n')
  await runCli(ws, envFor(home), ['init'])
  check('旧版内核被 ensure_global 自动升级',
    readFileSync(kernel, 'utf8').slice(0, 512).includes('SERVER_VERSION = "3.3.0"'))

  const repoServerText = readFileSync(join(HERE, '..', '..', '..', 'server', 'server.py'), 'utf8')
  writeFileSync(kernel, repoServerText.replace('SERVER_VERSION = "3.3.0"',
    'SERVER_VERSION = "9.9.9"'))
  const picked = detectWorkspace(ws)
  check('插件择优选择高版本内核',
    picked !== null && resolve(picked.server) === resolve(kernel), picked?.server)
  let invoked = null
  const spy = (file, args, opts, cb) => {
    invoked = args
    return execFile(file, args, opts, cb)
  }
  const { ctx, fire } = makeCtx(ws)
  apply(ctx, { execFile: spy })
  await fire('sess-version-pick')
  check('插件实际调用高版本内核',
    Array.isArray(invoked) && resolve(invoked[2]) === resolve(kernel), String(invoked))
  await runCli(ws, envFor(home), ['init'])
  check('高版本内核不会被当前版本降级',
    readFileSync(kernel, 'utf8').slice(0, 512).includes('SERVER_VERSION = "9.9.9"'))
}

async function scenarioWorkspaceMerge() {
  console.log('\n[11] Monorepo / Git Worktree 归并（P3）')
  const root = newRoot('workspace-merge')
  const home = join(root, 'home')
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  const repo = join(root, 'repo')
  mkdirSync(join(repo, '.git'), { recursive: true })
  const pkg = join(repo, 'pkg')
  mkdirSync(pkg, { recursive: true })
  await runCli(repo, envFor(home), ['init'])

  const detected = detectWorkspace(pkg)
  check('子目录探测归并到主仓',
    detected !== null && resolve(detected.root) === resolve(repo)
    && detected.resolved_from === 'ancestor', JSON.stringify(detected))
  const resume = await resumeWorkspace(detected)
  check('子目录 resume 使用主仓库',
    resume.resolved_from === 'ancestor'
    && basename(resume.workspace_root) === 'repo'
    && existsSync(join(resume.workspace_root, '.agent', 'state.db')),
    JSON.stringify({ root: resume.workspace_root, rf: resume.resolved_from }))

  const repo2 = join(root, 'repo2')
  mkdirSync(join(repo2, '.git'), { recursive: true })
  const sub2 = join(repo2, 'pkg')
  mkdirSync(sub2, { recursive: true })
  const detected2 = detectWorkspace(sub2)
  check('无局部库时按 .git 根归并',
    detected2 !== null && resolve(detected2.root) === resolve(repo2)
    && detected2.resolved_from === 'git_root', JSON.stringify(detected2))
  await runCli(sub2, envFor(home), ['decide', '--key', 'p3.e2e', '--value', '主仓决策',
    '--session', 's-p3'])
  check('子目录写入落到主仓 state.db',
    existsSync(join(repo2, '.agent', 'state.db')) && !existsSync(join(sub2, '.agent')))

  const main = join(root, 'main')
  mkdirSync(join(main, '.git', 'worktrees', 'wt'), { recursive: true })
  writeFileSync(join(main, '.git', 'worktrees', 'wt', 'commondir'), '../..\n')
  const wt = join(root, 'wt')
  mkdirSync(wt, { recursive: true })
  writeFileSync(join(wt, '.git'), `gitdir: ${join(main, '.git', 'worktrees', 'wt')}\n`)
  await runCli(main, envFor(home), ['init'])
  const detectedWt = detectWorkspace(wt)
  check('Worktree 探测绑定主仓根',
    detectedWt !== null && resolve(detectedWt.root) === resolve(main)
    && detectedWt.resolved_from === 'worktree', JSON.stringify(detectedWt))

  await runCli(sub2, envFor(home), ['init', '--here'])
  check('--here 在当前目录独立建库',
    existsSync(join(sub2, '.agent', 'state.db')))
}

async function scenarioUnmanagedAndMalformed() {
  console.log('\n[12] 未纳管严格只读 / 畸形 .git / 家目录边界')
  const root = newRoot('unmanaged')
  const ws = join(root, 'project')
  const home = join(root, 'home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  writeFileSync(join(ws, 'package.json'), '{"name":"plain-repo"}')
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  const detected = detectWorkspace(ws)
  check('有工程指纹但无局部库仍可探测',
    detected !== null && detected.hasLocal === false && detected.fingerprint === true,
    JSON.stringify(detected))
  const { ctx, fire } = makeCtx(ws)
  apply(ctx, { execFile })
  const first = await fire('sess-unmanaged-1')
  const second = await fire('sess-unmanaged-2')
  check('未纳管目录连续两轮 0 注入',
    first.messages.length === 1 && second.messages.length === 1,
    `${first.messages.length}/${second.messages.length}`)
  check('未纳管目录绝不创建 .agent/state.db',
    !existsSync(join(ws, '.agent', 'state.db')) && !existsSync(join(ws, '.agent')))

  const ws2 = join(root, 'bad-gitdir')
  mkdirSync(ws2, { recursive: true })
  writeFileSync(join(ws2, '.git'), 'gitdir: Z:\\definitely-missing\\worktrees\\wt\n')
  const bad = resolveWorkspaceRoot(ws2)
  check('gitdir 指向不存在路径时回退 start_dir',
    resolve(bad.root) === resolve(ws2) && bad.resolved_from === null, JSON.stringify(bad))

  const ws3 = join(root, 'garbage-git')
  mkdirSync(ws3, { recursive: true })
  writeFileSync(join(ws3, '.git'), 'this is not a gitdir pointer\n')
  const bad2 = resolveWorkspaceRoot(ws3)
  check('无法解析的 .git 文件回退 start_dir',
    resolve(bad2.root) === resolve(ws3) && bad2.resolved_from === null, JSON.stringify(bad2))

  mkdirSync(join(home, '.agent'), { recursive: true })
  writeFileSync(join(home, '.agent', 'state.db'), '')
  const underHome = join(home, 'plain-child')
  mkdirSync(underHome, { recursive: true })
  const boundary = resolveWorkspaceRoot(underHome)
  check('家目录边界严格中止，不把 home 当工作区根',
    resolve(boundary.root) === resolve(underHome), JSON.stringify(boundary))
}

async function scenarioCorruptRecovery() {
  console.log('\n[13] 损坏内核 / 损坏全局库的降级与自愈')
  const root = newRoot('corrupt')
  const ws = join(root, 'project')
  const home = join(root, 'home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')
  await runCli(ws, envFor(home), ['init'])
  await runCli(ws, envFor(home), ['claim', '--task-id', 'corrupt-task', '--title', '损坏环境',
    '--session', 's-corrupt'])

  writeFileSync(join(home, '.agent', 'global.db'), 'not a sqlite database at all')
  writeFileSync(join(home, '.agent', 'server.py'), 'this is broken python (\n')
  const detected = detectWorkspace(ws)
  check('内核无法解析时插件回退同仓 3.3.0',
    detected !== null && resolve(detected.server) === resolve(join(HERE, '..', '..', '..',
      'server', 'server.py')), detected?.server)

  const resume = await runCli(ws, envFor(home), ['resume'])
  check('全局库损坏时 resume 仍成功并标注 global_db_corrupt',
    resume.ok === true && (resume.warnings ?? []).includes('global_db_corrupt'),
    JSON.stringify(resume.warnings))
  check('全局库损坏时局部快照照常返回',
    Array.isArray(resume.state?.tasks) && resume.state.tasks.some(t => t.id === 'corrupt-task'),
    JSON.stringify(resume.state?.tasks)?.slice(0, 160))

  const { ctx, fire } = makeCtx(ws)
  apply(ctx, { execFile })
  const decision = await fire('sess-corrupt')
  const text = decision.messages[1]?.content?.[0]?.text ?? ''
  check('损坏环境下插件不崩且正常注入局部快照',
    decision.messages.length === 2 && text.includes('corrupt-task'), text.slice(0, 200))

  const home2 = join(root, 'home2')
  const ws2 = join(root, 'project2')
  mkdirSync(home2, { recursive: true })
  mkdirSync(ws2, { recursive: true })
  process.env.USERPROFILE = home2
  process.env.AGENT_GLOBAL_DB = join(home2, '.agent', 'global.db')
  await runCli(ws2, envFor(home2), ['init'])
  writeFileSync(join(home2, '.agent', 'server.py'), 'broken python (\n')
  await runCli(ws2, envFor(home2), ['init'])
  check('ensure_global 自动修复损坏的内核脚本',
    readFileSync(join(home2, '.agent', 'server.py'), 'utf8').slice(0, 512)
      .includes('SERVER_VERSION = "3.3.0"'))
}

async function scenarioIntentFirstRound() {
  console.log('\n[14] 第 1 轮闲聊 → 第 2 轮对话触发建库指引（四态机）')
  const root = newRoot('intent-two-round')
  const ws = join(root, 'git-project')
  const home = join(root, 'home')
  mkdirSync(join(ws, '.git'), { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  const { ctx, fire } = makeCtx(ws)
  apply(ctx, { execFile })
  const first = await fire('sess-intent-round')
  check('第 1 轮闲聊 0 注入（全局懒建但无规则）', first.messages.length === 1,
    String(first.messages.length))
  check('第 1 轮不建局部库', !existsSync(join(ws, '.agent', 'state.db')))
  check('第 1 轮已自动懒建空全局库', existsSync(join(home, '.agent', 'global.db')))

  const second = await fire('sess-intent-round', [
    { role: 'user', content: '给当前项目建立记忆管理' },
  ])
  const text = second.messages[1]?.content?.[0]?.text ?? ''
  check('第 2 轮命中意图注入指引', second.messages.length === 2 && text.startsWith('<workspace-state>'),
    text.slice(0, 120))
  check('指引 ≤300 B 且含精确 init 命令',
    Buffer.byteLength(text, 'utf8') <= 300 && text.includes('init --harness dsh'),
    `${Buffer.byteLength(text, 'utf8')} B`)
  check('指引含语义防误触与续用说明',
    (text.includes('确需') || text.includes('否则忽略'))
    && text.includes('session_id'), text.slice(-120))

  const third = await fire('sess-intent-round', [
    { role: 'user', content: '再帮我建立记忆管理' },
  ])
  check('第 3 轮不再重复注入指引', third.messages.length === 1, String(third.messages.length))
  check('意图命中也不偷建局部库', !existsSync(join(ws, '.agent', 'state.db')))
}

async function scenarioIntentEmptyFolder() {
  console.log('\n[15] 纯空目录首轮直接说“建立记忆管理”')
  const root = newRoot('intent-empty')
  const ws = join(root, 'empty')
  const home = join(root, 'home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')

  const { ctx, fire } = makeCtx(ws)
  apply(ctx, { execFile })
  const first = await fire('sess-empty-intent', [
    { role: 'user', content: '建立记忆管理' },
  ])
  const text = first.messages[1]?.content?.[0]?.text ?? ''
  check('纯空目录首轮也能下发指引',
    first.messages.length === 2 && text.includes('init --harness dsh'), text.slice(0, 160))
  check('指引经同仓回退解析出 server.py',
    text.includes('server.py') && text.includes('--cli'), text.slice(0, 200))
  check('指引 ≤300 B', Buffer.byteLength(text, 'utf8') <= 300,
    `${Buffer.byteLength(text, 'utf8')} B`)

  const initOut = await runCli(ws, envFor(home), ['init', '--harness', 'dsh'])
  check('执行指引后局部库就位', initOut.ok === true && existsSync(join(ws, '.agent', 'state.db')))
  check('执行指引后全局库一并就位', existsSync(join(home, '.agent', 'global.db')))
  check('init 当轮签发 dsh 前缀 session 与 cli_prefix',
    String(initOut.session_id).startsWith('dsh:') && typeof initOut.cli_prefix === 'string',
    `${initOut.session_id} ${initOut.cli_prefix}`)

  const after = await fire('sess-empty-intent-after')
  const afterText = after.messages[1]?.content?.[0]?.text ?? ''
  check('建库后新会话走 managed 存根', after.messages.length === 2
    && afterText.startsWith('managed_empty:'), afterText.slice(0, 120))
}

async function scenarioManagedNoGuidance() {
  console.log('\n[16] 已纳管目录不触发建库指引')
  const root = newRoot('managed-guidance')
  const ws = join(root, 'managed')
  const home = join(root, 'home')
  mkdirSync(ws, { recursive: true })
  mkdirSync(home, { recursive: true })
  process.env.USERPROFILE = home
  process.env.AGENT_GLOBAL_DB = join(home, '.agent', 'global.db')
  await runCli(ws, envFor(home), ['init'])
  await runCli(ws, envFor(home), ['decide', '--key', 'managed.k', '--value', '有数据',
    '--session', 's-managed'])

  const { ctx, fire } = makeCtx(ws)
  apply(ctx, { execFile })
  const decision = await fire('sess-managed', [
    { role: 'user', content: '建立记忆管理' },
  ])
  const text = decision.messages[1]?.content?.[0]?.text ?? ''
  check('已纳管目录走标准注入', decision.messages.length === 2 && text.startsWith('<workspace-state>'),
    text.slice(0, 120))
  check('绝不注入 init_guidance', !text.includes('init_guidance'), text.slice(0, 200))
}

async function main() {
  console.log('='.repeat(72) + '\ndsh-workspace-state 双层端到端验收（v3.2）\n' + '='.repeat(72))
  await scenarioBoth()
  await scenarioGlobalOnly()
  await scenarioNeither()
  scenarioRenderBackCompat()
  await scenarioRepoFallback()
  scenarioKernelPriority()
  await scenarioEmptySilent()
  await scenarioEmptyLocalWithGlobal()
  await scenarioEnsureGlobal()
  await scenarioVersionGuard()
  await scenarioWorkspaceMerge()
  await scenarioUnmanagedAndMalformed()
  await scenarioCorruptRecovery()
  await scenarioIntentFirstRound()
  await scenarioIntentEmptyFolder()
  await scenarioManagedNoGuidance()
  console.log('\n' + '='.repeat(72))
  if (FAILS.length) {
    console.log(`FAILED · ${FAILS.length} 项：`)
    for (const f of FAILS) console.log(`  - ${f}`)
  } else {
    console.log('ALL PASS · 双库 / 仅全局 / 双无 / 向后兼容 / 同仓回退 / 三级优先级 / 空库存根 / 空局部+全局 / ensure-global / 版本防漂移 / Worktree 归并 / 严格只读 / 损坏自愈')
  }
  console.log('='.repeat(72))
  process.exit(FAILS.length ? 1 : 0)
}

main().catch((err) => {
  console.error('\nE2E CRASH:', err)
  process.exit(1)
})
