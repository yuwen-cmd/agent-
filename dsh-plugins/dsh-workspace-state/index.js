/**
 * dsh-workspace-state — 会话开场自动唤醒 workspace-state 状态板（v3.3 四态版）。
 *
 * 状态机（每个 dshSessionId 一份）：
 *   unmanaged   : 已确认无局部库且未命中全局规则（0 Token 放行），后续轮只做意图预筛
 *   global_only : 已注入命中的全局规则（无局部库），后续轮只做意图预筛
 *   init_guided : 已下发一次性局部建库指引，本会话不再重复
 *   managed     : 局部库已存在且完成注入（含 managed_empty 存根），本会话锁定
 *
 * 未纳管工作区只做“最后一条用户消息”的轻量正则意图预筛：未命中零子进程、零 Token；
 * 命中则下发 ≤300 B 建库指引，由用户确认后显式 init，绝不偷偷创建局部库。
 *
 * 内核解析：工作区 `.agent/mcp-state-server/server.py` 最高优先；否则在
 * `~/.agent/server.py` 与同仓 `server/server.py` 之间按 SERVER_VERSION 择优。
 */
import { execFile } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { existsSync, readFileSync, statSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, isAbsolute, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const LOCAL_SERVER_REL = join('.agent', 'mcp-state-server', 'server.py')
const LOCAL_DB_REL = join('.agent', 'state.db')
const GLOBAL_DB_REL = join('.agent', 'global.db')
const GLOBAL_SERVER_REL = join('.agent', 'server.py')
const NO_GLOBAL_REL = join('.agent', 'no-global')

const STATE_UNMANAGED = 'unmanaged'
const STATE_GLOBAL_ONLY = 'global_only'
const STATE_INIT_GUIDED = 'init_guided'
const STATE_MANAGED = 'managed'

// D1：第三回退——插件同仓的零依赖内核（零配置、零拷贝）。
const PLUGIN_DIR = dirname(fileURLToPath(import.meta.url))
const REPO_SERVER = join(PLUGIN_DIR, '..', '..', 'server', 'server.py')

// 与 server.py 的 ENGINEERING_MARKERS 保持一致
const ENGINEERING_MARKERS = [
  join('.agent', 'state.db'), '.git', 'package.json', 'pyproject.toml',
  'requirements.txt', 'Cargo.toml', 'go.mod', 'pom.xml', 'Makefile', 'CMakeLists.txt',
]

export function hasEngineeringFingerprint(cwd) {
  if (typeof cwd !== 'string' || cwd === '') return false
  return ENGINEERING_MARKERS.some((m) => existsSync(join(cwd, m)))
}

function versionTuple(text) {
  const match = /SERVER_VERSION\s*=\s*["']([0-9]+(?:\.[0-9]+)*)/.exec(String(text ?? ''))
  if (!match) return null
  return match[1].split('.').map((n) => Number(n))
}

function cmpVersion(a, b) {
  const size = Math.max(a.length, b.length)
  for (let i = 0; i < size; i += 1) {
    const left = a[i] ?? 0
    const right = b[i] ?? 0
    if (left !== right) return left - right
  }
  return 0
}

/** 只读文件头 512 B 解析 SERVER_VERSION；缺失/不可解析返回 null。 */
export function readServerVersion(file) {
  try {
    return versionTuple(readFileSync(file, { encoding: 'utf8' }).slice(0, 512))
  } catch {
    return null
  }
}

function worktreeMainRoot(gitFile) {
  let text = ''
  try {
    text = readFileSync(gitFile, { encoding: 'utf8' })
  } catch {
    return null
  }
  const match = /gitdir:\s*(.+)/i.exec(text)
  if (!match) return null
  let raw = match[1].trim().replace(/^["']|["']$/g, '')
  let gitdir = isAbsolute(raw) ? resolve(raw) : resolve(dirname(gitFile), raw)
  if (!existsSync(gitdir)) return null
  const commonFile = join(gitdir, 'commondir')
  if (!existsSync(commonFile)) return null
  let rel = '../..'
  try {
    rel = readFileSync(commonFile, { encoding: 'utf8' }).trim() || '../..'
  } catch { return null }
  const common = isAbsolute(rel) ? resolve(rel) : resolve(gitdir, rel)
  if (!existsSync(common)) return null
  return dirname(common)
}

/** 与 server.py 的 resolve_workspace_root 行为一致：祖先局部库 → Git 主仓 → 原地。 */
export function resolveWorkspaceRoot(startDir, allowMerge = true) {
  const start = resolve(String(startDir ?? '.'))
  if (allowMerge === false) return { root: start, resolved_from: null }
  const home = resolve(homedir())

  let cur = start
  while (cur !== home) {
    if (existsSync(join(cur, LOCAL_DB_REL))) {
      return { root: cur, resolved_from: cur !== start ? 'ancestor' : null }
    }
    const parent = dirname(cur)
    if (parent === cur) break
    cur = parent
  }

  cur = start
  while (cur !== home) {
    const git = join(cur, '.git')
    if (existsSync(git)) {
      let isDir = false
      try { isDir = statSync(git).isDirectory() } catch { /* 按文件处理 */ }
      if (isDir) return { root: cur, resolved_from: cur !== start ? 'git_root' : null }
      const main = worktreeMainRoot(git)
      if (main !== null) return { root: main, resolved_from: 'worktree' }
      return { root: start, resolved_from: null }
    }
    const parent = dirname(cur)
    if (parent === cur) break
    cur = parent
  }
  return { root: start, resolved_from: null }
}

const RULE = '日常状态变更（claim/decide/event/complete/search）一律用 '
  + '.\\s.cmd <子命令> --session <session_id> 写局部库；确认是跨项目通用习惯或本机环境坑时，'
  + '追加 --global --tags "<标签>" 写入全局库，或用 '
  + '.\\s.cmd promote --type <decide|event> --id <key_or_id> 升格。'
  + '严禁要求用户手动执行 cd 或 s.cmd。'

function pickServer(root) {
  const localServer = join(root, LOCAL_SERVER_REL)
  const homeServer = join(homedir(), GLOBAL_SERVER_REL)
  if (existsSync(localServer)) return localServer
  if (existsSync(homeServer) && existsSync(REPO_SERVER)) {
    const homeVer = readServerVersion(homeServer)
    const repoVer = readServerVersion(REPO_SERVER)
    if (homeVer === null && repoVer === null) return homeServer
    if (homeVer === null) return REPO_SERVER
    if (repoVer === null) return homeServer
    return cmpVersion(repoVer, homeVer) > 0 ? REPO_SERVER : homeServer
  }
  if (existsSync(homeServer)) return homeServer
  if (existsSync(REPO_SERVER)) return REPO_SERVER
  return null
}

/**
 * 探测工作区是否有可用的状态板。
 * 无局部库、无全局库、无工程指纹 → null（no-op，不启动子进程）。
 */
export function detectWorkspace(cwd) {
  if (typeof cwd !== 'string' || cwd === '') return null
  const { root, resolved_from } = resolveWorkspaceRoot(cwd)
  const localDb = join(root, LOCAL_DB_REL)
  const hasLocal = existsSync(localDb)
  const globalDb = join(homedir(), GLOBAL_DB_REL)
  const noGlobal = existsSync(join(root, NO_GLOBAL_REL))
  const hasGlobal = !noGlobal && existsSync(globalDb)
  const fingerprint = hasEngineeringFingerprint(root)
  if (!hasLocal && !hasGlobal && !(fingerprint && !noGlobal)) return null

  const server = pickServer(root)
  if (server === null) return null

  // 有局部库或工程指纹（且未 no-global）时，允许首轮顺手确保全局库存在
  const ensureGlobal = !noGlobal && (hasLocal || fingerprint)

  return { cwd, root, resolved_from, server, db: localDb, localDb, globalDb,
    hasLocal, hasGlobal, noGlobal, fingerprint, ensureGlobal }
}

const INIT_INTENT_PATTERNS = [
  /(建立|开启|启用|初始化|创建|新建|打开)[^\n。！？]{0,6}(记忆管理|记忆库|局部记忆|项目记忆)/,
  /(记忆管理|记忆库)[^\n。！？]{0,4}(建立|开启|启用|初始化)/,
  /\b(init|initialize|enable|setup|create)\s+(workspace\s+)?memory(\s+management)?\b/i,
]

/** 只取最后一条“用户”消息的纯文本（兼容 string 与 content parts；跳过自身注入）。 */
export function extractLastUserText(messages) {
  if (!Array.isArray(messages)) return ''
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i]
    if (!message || message.role !== 'user') continue
    if (message.source && message.source.kind === 'workspace-state') continue
    if (typeof message.content === 'string') return message.content
    if (Array.isArray(message.content)) {
      return message.content
        .filter((part) => part && part.type === 'text' && typeof part.text === 'string')
        .map((part) => part.text)
        .join('\n')
    }
  }
  return ''
}

/** 轻量开启意图正则：中英文兼容，仅用于未纳管工作区。 */
export function matchInitIntent(text) {
  const raw = String(text ?? '')
  if (raw === '') return false
  return INIT_INTENT_PATTERNS.some((pattern) => pattern.test(raw))
}

/** 一次性建库指引（≤300 B）：精确命令 + 语义防误触 + 当轮续用说明。 */
export function buildInitGuidance(root, serverPath) {
  const prefix = existsSync(join(root, 's.cmd'))
    ? '.\\s.cmd'
    : `python -X utf8 "${serverPath}" --cli`
  const command = `${prefix} init --harness dsh`
  const main = [
    '<workspace-state>',
    'init_guidance: 确需开启本项目记忆管理时执行：',
    command,
    '否则忽略；用返回的 session_id/cli_prefix 继续。',
    '</workspace-state>',
  ].join('\n')
  if (Buffer.byteLength(main, 'utf8') <= 300) return main
  const compact = [
    '<workspace-state>',
    'init_guidance: 确需记忆管理时执行：',
    command,
    '否则忽略；用返回的 session_id 继续。',
    '</workspace-state>',
  ].join('\n')
  if (Buffer.byteLength(compact, 'utf8') <= 300) return compact
  return [
    '<workspace-state>',
    'init_guidance: 确需记忆管理时执行：',
    command,
    '否则忽略。',
    '</workspace-state>',
  ].join('\n')
}

function mergeGuidance(globalText, guidance) {
  const closing = '</workspace-state>'
  const head = String(globalText).trimEnd()
  if (!head.endsWith(closing)) return guidance
  const body = guidance
    .replace(/^<workspace-state>\n/, '')
    .replace(/\n<\/workspace-state>$/, '')
  return `${head.slice(0, -closing.length).trimEnd()}\n${body}\n${closing}`
}

/** 用 resume 的返回体拼注入文本；抛错表示这份 payload 不可用。 */
export function renderInjection(resume) {
  if (resume === null || typeof resume !== 'object') throw new Error('resume payload is not an object')
  const sessionId = String(resume.session_id ?? '')
  if (sessionId === '') throw new Error('resume payload has no session_id')

  const localEmpty = resume.local_empty === true
  let localJson = null
  if (!localEmpty) {
    const state = resume.state
    if (state === null || typeof state !== 'object') throw new Error('resume payload has no state')
    localJson = JSON.stringify(state)
    if (localJson.length > 2048 * 3) throw new Error('state snapshot unexpectedly large')
  }

  const lines = ['<workspace-state>', `session_id: ${sessionId}`]
  lines.push('write_scope: 默认写局部；跨项目通用习惯或本机环境坑用 --global --tags "..." 写入全局，'
    + '或用 promote 升格。')
  const detected = resume?.tags?.detected
  if (Array.isArray(detected) && detected.length > 0) lines.push(`tags: ${detected.join(',')}`)
  const global = (resume.global !== null && typeof resume.global === 'object') ? resume.global : null
  if (global && Array.isArray(global.decisions) && global.decisions.length > 0) {
    lines.push(`global: ${JSON.stringify(global)}`)
  }
  const stub = typeof resume.stub_line === 'string' ? resume.stub_line : ''
  if (localEmpty && stub !== '') lines.push(stub)
  if (localJson !== null) lines.push(`local: ${localJson}`)
  if (typeof resume.cold_index === 'string' && resume.cold_index !== '') {
    lines.push(resume.cold_index)
  }
  if (typeof resume.budget_line === 'string' && resume.budget_line !== '') {
    lines.push(resume.budget_line)
  }
  lines.push('', RULE, '</workspace-state>')
  return lines.join('\n')
}

/** 构造一条注入用的 user 消息（source 用插件自己的 kind，避免与 runtime-context 的协调逻辑冲突）。 */
export function createInjectionMessage(text) {
  return {
    id: randomUUID(),
    role: 'user',
    content: [{ type: 'text', text }],
    source: { kind: 'workspace-state', form: 'instructions' },
  }
}

/** 在目标工作区跑一次 `--cli resume`，返回解析后的 JSON。 */
export function resumeWorkspace(workspace, options = {}) {
  const execFileImpl = options.execFile ?? execFile
  const python = options.python ?? 'python'
  const timeoutMs = options.timeoutMs ?? 3000
  const harness = options.harness ?? 'dsh'
  return new Promise((resolve, reject) => {
    const args = ['-X', 'utf8', workspace.server, '--cli', 'resume',
      '--harness', harness, '--no-create-local']
    if (options.ensureGlobal === true) args.push('--ensure-global')
    args.push('--role', options.role ?? 'dev')
    execFileImpl(
      python,
      args,
      { cwd: workspace.cwd, timeout: timeoutMs, windowsHide: true, maxBuffer: 1 << 20, encoding: 'utf8' },
      (error, stdout) => {
        if (error) {
          reject(error)
          return
        }
        try {
          resolve(JSON.parse(String(stdout).trim()))
        } catch (parseError) {
          reject(parseError)
        }
      },
    )
  })
}

export function apply(ctx, config = {}) {
  const options = {
    role: config.role ?? 'dev',
    harness: config.harness ?? 'dsh',
    timeoutMs: Number(config.timeoutMs ?? 3000),
    python: config.python ?? 'python',
    execFile: config.execFile,          // 测试注入点
  }
  /** dsh session id -> { state, agentSessionId, injectedAt } */
  const seen = new Map()

  ctx.on('agent/pre-step', async (payload, next) => {
    const decision = await next()
    if (decision === undefined || decision.kind === 'reject') return decision
    const dshSessionId = String(payload?.agent?.id ?? payload?.agent?.session?.id ?? '')
    if (dshSessionId === '') return decision
    const record = seen.get(dshSessionId)
    if (record && (record.state === STATE_MANAGED || record.state === STATE_INIT_GUIDED)) {
      return decision
    }

    try {
      const cwd = await resolveCwd(ctx, payload.agent, payload.signal)
      const { root } = resolveWorkspaceRoot(cwd)
      const hasLocal = existsSync(join(root, LOCAL_DB_REL))
      const lastUser = extractLastUserText(payload?.messages ?? decision.messages)

      if (!hasLocal && matchInitIntent(lastUser)) {
        // 同轮若已有命中全局规则，先输出全局段，再追加建库指引
        let globalText = ''
        const workspace = detectWorkspace(cwd)
        let serverPath = workspace === null ? pickServer(root) : workspace.server
        if (workspace !== null) {
          try {
            const resume = await resumeWorkspace(workspace, {
              ...options,
              ensureGlobal: workspace.ensureGlobal === true,
            })
            if (resume.local_empty === true && resume.global_empty !== true) {
              globalText = renderInjection(resume)
              if (resume.session_id) serverPath = serverPath ?? workspace.server
            }
          } catch { /* 全局段失败不阻断建库指引 */ }
        }
        if (serverPath === null) return decision
        const guidance = buildInitGuidance(root, serverPath)
        const text = globalText === '' ? guidance : mergeGuidance(globalText, guidance)
        seen.set(dshSessionId, { state: STATE_INIT_GUIDED, injectedAt: Date.now() })
        try {
          ctx.logger?.info?.('workspace-state: init guidance injected (%d B)', text.length)
        } catch { /* ignore */ }
        return { ...decision, messages: [...decision.messages, createInjectionMessage(text)] }
      }

      // unmanaged / global_only 已判定：后续轮只做意图预筛，不再重跑 resume
      if (record && !hasLocal
          && (record.state === STATE_UNMANAGED || record.state === STATE_GLOBAL_ONLY)) {
        return decision
      }

      const workspace = detectWorkspace(cwd)
      if (workspace === null) {
        seen.set(dshSessionId, { state: STATE_UNMANAGED, injectedAt: Date.now() })
        return decision
      }
      const resume = await resumeWorkspace(workspace, {
        ...options,
        ensureGlobal: workspace.ensureGlobal === true,
      })

      // 未纳管目录（无局部库 + 无全局命中）：0 Token
      if (workspace.hasLocal === false && resume.global_empty === true) {
        seen.set(dshSessionId, { state: STATE_UNMANAGED, injectedAt: Date.now() })
        return decision
      }
      // 无局部库但命中全局规则：只注入全局段
      if (workspace.hasLocal === false) {
        const text = renderInjection(resume)
        seen.set(dshSessionId, { state: STATE_GLOBAL_ONLY, injectedAt: Date.now() })
        try {
          ctx.logger?.info?.('workspace-state: global-only injected %s (%d B)',
            resume.session_id, text.length)
        } catch { /* ignore */ }
        return { ...decision, messages: [...decision.messages, createInjectionMessage(text)] }
      }
      // 已纳管且全空：只注入单行存根
      if (resume.local_empty === true && resume.global_empty === true) {
        seen.set(dshSessionId, { state: STATE_MANAGED, injectedAt: Date.now() })
        const stub = String(resume.stub_line ?? '')
        if (stub === '') return decision
        return { ...decision, messages: [...decision.messages, createInjectionMessage(stub)] }
      }
      const text = renderInjection(resume)
      seen.set(dshSessionId, { state: STATE_MANAGED, injectedAt: Date.now() })
      try {
        ctx.logger?.info?.('workspace-state: injected %s (%d B)', resume.session_id, text.length)
      } catch { /* ignore */ }
      return { ...decision, messages: [...decision.messages, createInjectionMessage(text)] }
    } catch (error) {
      if (!seen.has(dshSessionId)) {
        seen.set(dshSessionId, { state: STATE_UNMANAGED, injectedAt: Date.now() })
      }
      try { ctx.logger?.warn?.('workspace-state: skipped (%s)', String(error)) } catch { /* ignore */ }
      return decision
    }
  })
}

async function resolveCwd(ctx, agent, signal) {
  try {
    const service = ctx.get?.('workingDirectory')
    if (service !== undefined && typeof service.ensure === 'function') {
      const cwd = await service.ensure(agent, signal)
      if (typeof cwd === 'string' && cwd !== '') return cwd
    }
  } catch { /* 退回 session header */ }
  const headerCwd = agent?.session?.header?.cwd
  if (typeof headerCwd === 'string' && headerCwd !== '') return headerCwd
  return process.cwd()
}
