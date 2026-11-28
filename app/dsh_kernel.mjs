/**
 * dsh 内核宿主 —— 用**真正的** dsh 服务跑插件。
 *
 * 为什么重写：`dsh_host.mjs` 那套是自己仿的 cordis 骨架 + 桩，插件能"装上"，
 * 但凡是靠 dsh 内部服务干活的功能全是空转（`ctx.llm` 是桩、`ctx.webServer`
 * 是桩）。实测 `dsh-our-free-model` 装进来是这样的：可用=true、贡献=空，
 * 它注册的模型适配器一个都没落地。
 *
 * 这里换个做法：本机装着的 dsh 本身就是一堆可以独立启动的 npm 包
 * （`@deepseek-ai/dsh-llm`、`dsh-tools`、`dsh-host-webserver` …），
 * 我们直接 new 一个 cordis Context，把**真的**服务一个个装进去，再把插件
 * 装进这个真内核。插件看到的 `ctx.llm` 是真的 LlmRuntime，注册的适配器
 * 真的会出现在 `llm.adapters` 里；`ctx.webServer.register` 真的会在
 * 127.0.0.1 上开路由；`ctx.tools.register` 真的会进 ToolRuntime。
 *
 * 协议（每行一个 JSON）：
 *   Python → Node: {id, method, params}
 *   Node → Python: {type:"boot"|"route"|"ready"|"log"} / {id, result} / {id, error}
 *
 * 找不到 dsh 包时进程以 3 退出，Python 那边会退回仿制宿主（dsh_host.mjs）。
 */

import fs from 'node:fs'
import path from 'node:path'
import readline from 'node:readline'
import { pathToFileURL } from 'node:url'

const send = (msg) => {
  try {
    process.stdout.write(JSON.stringify(msg) + '\n')
  } catch {
    /* 宿主已经没了，写不出去就算了 */
  }
}
const log = (message) => send({ type: 'log', message: String(message) })

// ── 参数 ────────────────────────────────────────────────────────────
function argOf(flag, fallback = '') {
  const i = process.argv.indexOf(flag)
  return i > 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback
}

const PACKAGES = argOf('--packages')            // …/node_modules/@deepseek-ai
const ENTRY = argOf('--entry')                  // 插件入口的绝对路径
const PLUGIN_ID = argOf('--id', 'dsh-plugin')
const DATA_HOME = argOf('--data')               // 插件的数据目录（DSH_HOME）
const REQUESTED_PORT = Number(argOf('--port', '0')) || 0

if (!PACKAGES || !ENTRY) {
  console.error('用法：dsh_kernel.mjs --packages <@deepseek-ai 目录> --entry <入口文件>')
  process.exit(2)
}

// dsh 的插件普遍用 resolveDshHome() 决定数据写哪儿；指到本程序自己的目录，
// 免得它把状态写进用户真正的 dsh home（两边共用一份配置会互相打架）。
if (DATA_HOME) {
  process.env.DSH_HOME = DATA_HOME
  fs.mkdirSync(DATA_HOME, { recursive: true })
}

const pkg = (name, sub = 'index.js') => pathToFileURL(path.join(PACKAGES, name, 'lib', sub)).href

async function importPkg(name, sub) {
  return await import(pkg(name, sub))
}

// ── 内核装配表 ──────────────────────────────────────────────────────
// 这些是**插件会伸手去摸**的服务。dsh 的 profile 补丁（dsh-base/cordis.patch.yml）
// 里还有一百多个，但那些是给 dsh 自己的壳用的（桌面窗口、账户、遥测），
// 插件基本不碰。少装一个的代价是那个服务取到 undefined —— 插件按 dsh 的约定
// 本来就要能忍这个（"degrade a feature rather than failing the plugin"）。
const CORE = [
  ['cordis-plugin-timer', undefined],
  ['cordis-plugin-loader', {}],
  ['dsh-host-webserver', { host: '127.0.0.1', port: REQUESTED_PORT, compression: 'none' }],
  ['dsh-llm', {}],
  ['dsh-credentials-local', {}],
  ['dsh-tools', {}],
  ['dsh-commands', {}],
  ['dsh-system-prompt', {}],
]

// 起不来也不致命的：各插件按需用，取不到就当没有。
const OPTIONAL = [
  // 会话 / 智能体这一层：插件的 `ctx.sessions` / `ctx.agents` 之所以以前一直
  // 取不到，是因为**服务名根本不是 session/agent**（见 availableServices 的注释）。
  // 这几个装齐之后 sessions / agents / storage / typert 都真的有了。
  ['dsh-storage', {}],
  ['dsh-storage-json', {}],
  ['dsh-typert-registry', {}],
  ['dsh-typert-loader', {}],
  ['dsh-session', {}],
  ['dsh-session-persistence-jsonl', {}],
  ['dsh-agent', {}],
  ['dsh-working-directory', { root: process.cwd() }],
  ['dsh-subagent', {}],
  ['dsh-jobs-local', {}],
]

// ── 记录：插件往真服务里注册了什么 ──────────────────────────────────
// 真服务我们不去改它的行为，只在**外面包一层**，把"谁注册了什么"记下来。
// 这样插件得到的是原生语义（重复注册照样报错、disposer 照样能撤），
// 而本程序能拿到清单去桥接成自己的工具/命令/面板。
const routes = []        // {kind, path}
const toolNames = new Set()
const commands = new Map()   // name → {name, description, handler, definition}
const laserTools = new Map() // 通过 ctx.laser.registerTool 注册的工具（本程序的扩展口）
const prompts = []           // 插件往系统提示词里加的话
const limits = new Set()     // 取到了但没实现的服务（真内核里应该很少）
const adapted = new Set()    // 真接住的能力

function wrapRegister(service, method, onRegister) {
  if (!service || typeof service[method] !== 'function') return
  const original = service[method].bind(service)
  service[method] = (...args) => {
    const result = original(...args)
    try {
      onRegister(...args)
    } catch (e) {
      log(`记录 ${method} 失败：${e && e.message}`)
    }
    return result
  }
}

// ── 启动 ────────────────────────────────────────────────────────────
let ctx = null
let dshLlm = null            // dsh-llm 的模块本身（把 LlmAdapter 基类借给插件）
const loaded = []
const missing = []

async function boot() {
  let Context
  try {
    ;({ Context } = await importPkg('cordis'))
  } catch (e) {
    console.error(`找不到 dsh 运行时：${e && e.message}`)
    process.exit(3)
  }

  ctx = new Context()

  for (const [name, config] of [...CORE, ...OPTIONAL]) {
    const optional = OPTIONAL.some(([n]) => n === name)
    try {
      const mod = await importPkg(name)
      if (name === 'dsh-llm') dshLlm = mod
      ctx.plugin(mod.default ?? mod, config)
      loaded.push(name)
    } catch (e) {
      if (optional) {
        // 可选服务缺了就缺了，插件会自己降级
        continue
      }
      throw new Error(`服务 ${name} 起不来：${e && e.message}`)
    }
  }

  // 本程序自己的扩展口 `ctx.laser`。dsh 里没有这个服务，但已有插件
  // （包括仓库自带的 dsh-example）在用它 —— 内核模式下也得留着，
  // 否则那批插件会从"能用"退化成"apply 第一行就抛"。
  ctx.plugin({
    name: 'laser-ext',
    apply(c) {
      let adapterBase = null
      c.provide('laser', {
        version: '1.0',
        // 插件写模型适配器时最省事的办法是继承 dsh 的 LlmAdapter（它把
        // providerRetryPolicy / resolveModel 这些默认实现都给了）。插件目录里
        // 没有 @deepseek-ai/dsh-llm，所以从这里借一个 —— 少写一百行，
        // 也少踩"少实现一个方法就注册不上"的坑。
        get LlmAdapter() {
          if (adapterBase === null) {
            try {
              adapterBase = dshLlm?.LlmAdapter ?? null
            } catch {
              adapterBase = null
            }
          }
          return adapterBase
        },
        registerTool(spec) {
          const name = String(spec?.name || '').trim()
          if (!name) throw new Error('registerTool 缺少 name')
          laserTools.set(name, spec)
          return name
        },
      })
    },
  })

  // 等 cordis 把服务挂上去（apply 是异步的）
  await settle(1500)

  const webServer = ctx.get('webServer')
  const tools = ctx.get('tools')
  const commandRuntime = ctx.get('commands')

  if (webServer) {
    wrapRegister(webServer, 'register', (route) => {
      if (!route || typeof route.path !== 'string') return
      routes.push({ kind: route.kind || 'prefix', path: route.path })
      send({ type: 'route', kind: route.kind || 'prefix', path: route.path })
    })
    adapted.add('webServer')
  }
  if (tools) {
    wrapRegister(tools, 'register', (definition) => {
      const name = definition && (definition.name || definition.id)
      if (name) toolNames.add(String(name))
    })
    adapted.add('tools')
  }
  if (commandRuntime) {
    wrapRegister(commandRuntime, 'register', (definition) => {
      if (!definition || !definition.name) return
      commands.set(String(definition.name), {
        name: String(definition.name),
        description: String(definition.description || ''),
        handler: definition.handler,
      })
    })
    adapted.add('commands')
  }
  const systemPrompt = ctx.get('systemPrompt')
  if (systemPrompt) {
    // 提示词段：`ctx.systemPrompt.context({name, text})`。text 允许是函数，
    // 注册时求一次值 —— 求值失败不能把插件带崩，那只是一段提示词。
    const take = (item) => {
      try {
        const text = typeof item?.text === 'function' ? item.text() : item?.text
        if (text) prompts.push({ name: String(item?.name || ''), text: String(text) })
      } catch (e) {
        log(`提示词段取不到内容：${e && e.message}`)
      }
    }
    wrapRegister(systemPrompt, 'context', take)
    wrapRegister(systemPrompt, 'section', take)
    adapted.add('systemPrompt')
  }
  if (ctx.get('llm')) adapted.add('llm')
  if (ctx.get('credentials')) adapted.add('credentials')

  const port = webServer ? webServer.port : 0
  send({
    type: 'boot',
    services: loaded,
    port,
    adapted: [...adapted],
  })

  // 插件要一个 http 上的 OpenAI 兼容门面，才能被本程序当模型用
  if (webServer) mountFacade(webServer)

  return port
}

/** cordis 的 apply 可能是异步的，给一点时间让服务就位。 */
function settle(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

// ── 加载插件 ────────────────────────────────────────────────────────
function availableServices() {
  // **服务名不等于包名**，而且很容易猜错：dsh-session 提供的是 `sessions`、
  // dsh-agent 是 `agents`、dsh-subagent 是 `subagents`。早期这份清单写成单数，
  // 结果插件声明的 `inject: ['sessions']` 被当成"本程序没有"整个剔掉，
  // 界面上就显示成"这个插件缺 1 个服务" —— 其实服务一直在。
  //
  // 所以不再手写清单：cordis 把"当前提供了哪些服务"放在 `reflect.props` 里，
  // 直接问它。手写清单永远会漏。
  const names = new Set()
  for (const key of Object.keys(ctx.reflect?.props || {})) names.add(key)
  // `laser` 是我们自己 provide 的，正常也在 props 里；兜一层以防版本差异
  names.add('laser')
  return names
}

async function loadPlugin() {
  let mod
  try {
    mod = await import(pathToFileURL(ENTRY).href)
  } catch (e) {
    return { ok: false, error: `插件入口导入失败：${e && e.message}` }
  }

  const apply = mod.apply ?? (typeof mod.default === 'function' ? mod.default : mod.default?.apply)
  if (typeof apply !== 'function') {
    return { ok: false, error: '入口里没有 apply()，不是 cordis 插件' }
  }

  const provided = availableServices()
  const declared = Array.isArray(mod.inject) ? mod.inject : []
  // 只保留**真的存在**的依赖：cordis 的语义是"缺依赖就一直挂起"，
  // 挂起在本程序里等于"装了没反应"，比降级更难查。缺的那些记下来告诉用户。
  const usable = declared.filter((d) => provided.has(String(d)))
  // dsh 的插件是从 loader 里长出来的，所以它们习惯直接写 `ctx.loader` /
  // `ctx.setTimeout`（后者来自 timer）。这里把本内核**确实有**的那几个补进
  // 依赖表，否则插件一碰就报 `cannot get property "loader" without inject`。
  // 只补真的存在的：补一个不存在的会让整个插件一直挂起（apply 永不执行）。
  for (const extra of ['loader', 'timer', 'laser']) {
    if (provided.has(extra) && !usable.includes(extra)) usable.push(extra)
  }
  const dropped = declared.filter((d) => !provided.has(String(d)))
  for (const d of dropped) limits.add(`${d}`)

  // apply 在 cordis 里是异步跑的，异常**不会**冒到 ctx.plugin() 这一句 ——
  // 不自己兜住的话，插件就像"加载成功但什么都没注册"，最难查。
  let applyError = ''
  const wrapped = {
    name: mod.name || PLUGIN_ID,
    inject: usable,
    async apply(c, config) {
      try {
        await apply(c, config)
      } catch (e) {
        applyError = String((e && e.message) || e)
        log(`插件 apply 抛错：${applyError}`)
        throw e
      }
    },
  }
  try {
    ctx.plugin(wrapped, {})
  } catch (e) {
    return { ok: false, error: `插件 apply 抛错：${e && e.message}` }
  }
  await settle(1200)

  if (applyError) return { ok: false, error: `插件 apply 抛错：${applyError}` }
  return { ok: true, dropped }
}

// ── 能力清单 ────────────────────────────────────────────────────────
function toolSpecs() {
  const tools = ctx.get('tools')
  if (!tools) return []
  let schemas = []
  try {
    schemas = tools.schemas ? tools.schemas() : []
  } catch (e) {
    log(`取工具清单失败：${e && e.message}`)
  }
  const out = []
  for (const s of schemas || []) {
    const name = s?.name || s?.id
    if (!name) continue
    out.push({
      name: String(name),
      description: String(s.description || ''),
      params: s.parameters || s.inputSchema || {},
    })
  }
  for (const [name, spec] of laserTools) {
    if (!out.some((t) => t.name === name)) {
      out.push({
        name,
        description: String(spec?.description || ''),
        params: spec?.params || {},
      })
    }
  }
  // 注册过、但 schemas() 没给的（有的工具要 scope 才可见）：至少把名字报上去
  for (const name of toolNames) {
    if (!out.some((t) => t.name === name)) out.push({ name, description: '', params: {} })
  }
  return out
}

function commandSpecs() {
  return [...commands.values()].map((c) => ({ name: c.name, description: c.description }))
}

async function modelSpecs() {
  const llm = ctx.get('llm')
  if (!llm || !llm.adapters) return []
  const out = []
  for (const [provider, entry] of llm.adapters) {
    const info = { provider, name: entry?.provider?.name || provider, models: [] }
    try {
      const models = await llm.listModels(provider)
      for (const m of models || []) {
        info.models.push({
          id: String(m.id || m.model || ''),
          name: String(m.name || m.displayName || m.id || ''),
          contextWindow: m.contextWindow || m.contextLength || 0,
          reasoning: Boolean(m.reasoning),
          vision: Boolean(m.vision || m.modalities?.includes?.('image')),
        })
      }
    } catch (e) {
      info.error = String(e && e.message).slice(0, 200)
    }
    out.push(info)
  }
  return out
}

// ── OpenAI 兼容门面 ─────────────────────────────────────────────────
// 插件注册的模型适配器说的是 dsh 的流式协议（text-delta / reasoning-delta …），
// 本程序的模型调用走 OpenAI 协议。中间这一层把两者对上：
// 本程序把内核当"一个 OpenAI 接口"，插件提供的模型就能直接选、直接用。
function mountFacade(webServer) {
  const llm = ctx.get('llm')
  if (!llm) return

  const json = (res, code, body) => {
    const text = JSON.stringify(body)
    res.writeHead(code, {
      'content-type': 'application/json; charset=utf-8',
      'content-length': Buffer.byteLength(text),
    })
    res.end(text)
  }

  webServer.register({
    kind: 'prefix',
    path: '/__laser/v1',
    handler: async (req, res) => {
      const url = new URL(req.url || '/', 'http://127.0.0.1')
      log(`facade ${req.method} ${url.pathname}`)

      if (url.pathname.endsWith('/models')) {
        const providers = await modelSpecs()
        const data = providers.flatMap((p) =>
          p.models.map((m) => ({ id: `${p.provider}/${m.id}`, object: 'model', owned_by: p.provider })))
        return json(res, 200, { object: 'list', data })
      }

      if (!url.pathname.endsWith('/chat/completions')) {
        return json(res, 404, { error: { message: 'not found' } })
      }

      let body = ''
      try {
        for await (const chunk of req) body += chunk
      } catch (e) {
        log(`读 body 失败：${e && e.message}`)
      }
      log(`body ${body.length} 字节`)
      let payload
      try {
        payload = JSON.parse(body || '{}')
      } catch {
        return json(res, 400, { error: { message: 'body 不是 JSON' } })
      }

      log(`payload.model=${payload.model} adapters=${[...llm.adapters.keys()].join('|')}`)
      const wanted = String(payload.model || '')
      const [provider, ...rest] = wanted.includes('/') ? wanted.split('/') : ['', wanted]
      const model = rest.join('/')

      if (!provider || !llm.adapters.has(provider)) {
        return json(res, 400, {
          error: { message: `没有 provider「${provider}」，可用：${[...llm.adapters.keys()].join(', ')}` },
        })
      }

      const messages = (payload.messages || []).map(toDshMessage)
      const tools = Array.isArray(payload.tools) && payload.tools.length
        ? payload.tools.map((t) => ({
          name: t?.function?.name || t?.name || '',
          description: t?.function?.description || t?.description || '',
          parameters: t?.function?.parameters || t?.parameters || {},
        })).filter((t) => t.name)
        : undefined

      // 默认**非流式**：OpenAI SDK 不带 `stream` 时等的是一个 JSON，
      // 我们要是回了 SSE，它会把整段文本当"内容"解析成一坨怪东西（实测报
      // `'str' object has no attribute 'choices'`，很难看出是这里的问题）。
      const stream = payload.stream === true
      const controller = new AbortController()
      req.on('close', () => controller.abort())

      // prepareCall 会把这份配置绑到这次调用上，之后 stream() 必须逐字相同 ——
      // 第一次踩的坑就是这里：prepare 只给了 provider/model，stream 又补了
      // messages/tools，结果报 "prepared LLM call config changed before adapter dispatch"。
      const callConfig = {
        provider,
        model,
        messages,
        ...(payload.system ? { system: String(payload.system) } : {}),
        ...(tools ? { tools } : {}),
        ...(payload.temperature !== undefined ? { temperature: payload.temperature } : {}),
        ...(payload.max_tokens !== undefined ? { maxTokens: payload.max_tokens } : {}),
      }
      let base = null
      try {
        if (llm.prepareCall) base = await llm.prepareCall(callConfig, controller.signal)
        log(`prepareCall ok=${Boolean(base)}`)
      } catch (e) {
        log(`prepareCall 失败：${e && e.message}`)
        return json(res, 502, { error: { message: `准备调用失败：${e && e.message}` } })
      }

      let iterate
      try {
        // 必须把 prepareCall 归一化后的那份配置原样递回去：它内部会
        // 深比较 options 与 resolvedConfig，差一个默认值就拒绝派发。
        iterate = base
          ? base.stream(base.config)
          : llm.stream(callConfig, controller.signal)
      } catch (e) {
        log(`stream 起不来：${e && e.stack ? e.stack.split('\n').slice(0, 3).join(' | ') : e}`)
        return json(res, 502, { error: { message: `调用失败：${e && e.message}` } })
      }

      const id = `chatcmpl-${Date.now().toString(36)}`
      if (!stream) {
        let text = ''
        let failure = null
        const seen = []
        try {
          for await (const chunk of iterate) {
            seen.push(chunk.type)
            if (chunk.type === 'finish' && chunk.reason && chunk.reason.kind === 'error') {
              failure = chunk.reason.failure || { message: '未知错误' }
            }
            if (chunk.type === 'text-delta') text += chunk.text || ''
          }
          log(`chunks: ${seen.slice(0, 12).join(',')} 共 ${seen.length}`)
        } catch (e) {
          return json(res, 502, { error: { message: String(e && e.message) } })
        }
        // 适配器把上游失败包在 finish.reason 里而不是抛出来 —— 不认它就会
        // 回一个"成功但内容为空"的响应，模型那边只会看到一片空白。
        if (failure) {
          return json(res, 502, {
            error: { message: `插件模型调用失败：${failure.message || failure.code || '未知原因'}`, code: failure.code },
          })
        }
        return json(res, 200, {
          id, object: 'chat.completion', created: Math.floor(Date.now() / 1000), model: wanted,
          choices: [{ index: 0, message: { role: 'assistant', content: text }, finish_reason: 'stop' }],
        })
      }

      // 先偷偷拉第一块，确认这次调用**没有在开头就失败**，再决定发什么响应。
      //
      // 为什么要提前看：适配器把上游错误放在 `finish.reason` 里，而不是抛异常。
      // 一旦先写了 200 + SSE 头，错误就只能当成正文喂给调用方 —— 本程序那边会
      // 把它当"模型回了一段话"，再去 JSON 解析，最后报
      // 「模型连续 2 次没有返回合法 JSON」。真正的原因（缺 Bun / 限流 / 鉴权）
      // 全被这句话盖住了。这里先看一眼：开头就失败的话，直接回 502 + 真实原因。
      const iterator = iterate[Symbol.asyncIterator]()
      let head = null
      try {
        head = await iterator.next()
      } catch (e) {
        log(`流一开始就抛了：${e && e.message}`)
        return json(res, 502, { error: { message: `插件模型调用失败：${e && e.message}` } })
      }
      const firstFailure = head && !head.done && head.value?.type === 'finish'
        && head.value.reason?.kind === 'error' ? head.value.reason.failure || {} : null
      if (firstFailure) {
        log(`上游直接失败：${firstFailure.message || firstFailure.code}`)
        return json(res, 502, {
          error: {
            message: `插件模型调用失败：${String(firstFailure.message || firstFailure.code || '未知原因').slice(0, 400)}`,
            code: firstFailure.code,
          },
        })
      }

      res.writeHead(200, {
        'content-type': 'text/event-stream; charset=utf-8',
        'cache-control': 'no-cache',
        connection: 'keep-alive',
      })
      const emit = (delta, finish = null) => {
        const frame = {
          id, object: 'chat.completion.chunk', created: Math.floor(Date.now() / 1000), model: wanted,
          choices: [{ index: 0, delta, finish_reason: finish }],
        }
        res.write(`data: ${JSON.stringify(frame)}\n\n`)
      }
      emit({ role: 'assistant', content: '' })
      // 第一块已经在上面拿过了，先把它按正常流程发出去，再接着往下拉
      const handle = (chunk) => {
        if (chunk.type === 'text-delta') emit({ content: chunk.text || '' })
        if (chunk.type === 'finish' && chunk.reason && chunk.reason.kind === 'error') {
          const f = chunk.reason.failure || {}
          emit({ content: `\n\n[插件模型出错：${String(f.message || f.code || '未知').slice(0, 300)}]` })
        }
      }
      try {
        if (head && !head.done) handle(head.value)
        while (true) {
          const next = await iterator.next()
          if (next.done) break
          handle(next.value)
        }
      } catch (e) {
        emit({ content: `\n\n[插件模型出错：${String(e && e.message).slice(0, 300)}]` })
      }
      emit({}, 'stop')
      res.write('data: [DONE]\n\n')
      res.end()
    },
  })
}

/** OpenAI 的 message → dsh 的 RequestMessage。 */
function toDshMessage(message) {
  const role = message.role === 'assistant' ? 'assistant' : message.role === 'system' ? 'system' : 'user'
  const content = message.content
  const blocks = Array.isArray(content)
    ? content.map((part) => (typeof part === 'string'
      ? { type: 'text', text: part }
      : { type: 'text', text: String(part?.text || '') }))
    : [{ type: 'text', text: String(content ?? '') }]
  return { role, content: blocks }
}

// ── 执行 ────────────────────────────────────────────────────────────
// 直调工具时"替谁执行"。dsh 的 agent loop 会传一个真 Agent 进来，本程序没有
// 那一层，所以给一个只有 id 的替身：插件拿它做作用域/缓存键，不依赖它的行为。
const laserAgent = {
  id: 'laser-agent',
  session: { id: `laser-${process.pid}` },
  name: 'LAser',
}

async function callTool(name, args, session) {
  // 本程序的扩展口注册的工具：不经过 dsh 的 ToolRuntime（它们本来就不是
  // dsh 的工具），直接调 handler，返回形状统一成 {data, summary}
  if (laserTools.has(name)) {
    const out = await laserTools.get(name).handler(args || {})
    if (out && typeof out === 'object' && (out.ok !== undefined || out.summary !== undefined)) {
      return { data: out.data ?? out, summary: String(out.summary || ''), error: out.error }
    }
    return { data: out, summary: typeof out === 'string' ? out : '' }
  }
  const tools = ctx.get('tools')
  if (!tools || typeof tools.execute !== 'function') {
    throw new Error('内核里没有 tools 服务')
  }
  const controller = new AbortController()
  const result = await tools.execute({
    callId: `laser-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`,
    name,
    arguments: args || {},
    // 有些工具要"替谁执行"才知道上下文（billion-context 的 acp_status 读
    // `exec.agent?.session?.id`，没有就直接抛 "requires an owning agent session"）。
    // dsh 的 agent loop 会填这个字段，本程序是直调工具，没有 loop —— 补一个
    // 最小的替身，让这类工具至少能跑起来（它只用 id 做作用域键）。
    // 同一进程里不同对话必须拿到不同的 session.id：插件常拿它做键。
    agent: session ? { ...laserAgent, session: { id: String(session) } } : laserAgent,
    signal: controller.signal,
  })
  return normalizeToolResult(result)
}

/** ToolExecutionResult → 本程序认识的 {data, summary}。 */
function normalizeToolResult(result) {
  if (result === undefined || result === null) return { data: null, summary: '' }
  const content = result.content ?? result.value ?? result.data
  if (Array.isArray(content)) {
    const text = content
      .map((b) => (typeof b === 'string' ? b : b?.text || (b?.type === 'json' ? JSON.stringify(b.value) : '')))
      .filter(Boolean)
      .join('\n')
    return {
      data: result.structured ?? result.value ?? { text },
      summary: text.slice(0, 4000),
      error: result.isError ? text : undefined,
    }
  }
  if (typeof content === 'string') {
    return { data: result.structured ?? { text: content }, summary: content.slice(0, 4000) }
  }
  return { data: content ?? result, summary: '' }
}

async function callCommand(name, argument) {
  const entry = commands.get(name)
  if (!entry || typeof entry.handler !== 'function') {
    // 命令不是我们从 register 里记的（可能是运行时自带的），退回真 runtime
    const runtime = ctx.get('commands')
    if (!runtime) throw new Error(`没有命令 /${name}`)
    throw new Error(`命令 /${name} 需要 agent 上下文，本程序暂不支持这一类命令`)
  }
  const text = String(argument || '')
  const invocation = {
    name,
    // dsh 的 CommandInvocation 用 `args`；本程序早期用的是 `argument`。
    // 两个都给 —— 插件作者写哪个都能拿到，省得"命令能跑但参数总是空"。
    args: text,
    argument: text,
    rawInput: `/${name}${text ? ' ' + text : ''}`,
    agent: undefined,
    signal: new AbortController().signal,
  }
  const result = await entry.handler(invocation)
  return textOfCommandResult(result)
}

function textOfCommandResult(result) {
  if (result === undefined || result === null) return ''
  if (typeof result === 'string') return result
  if (typeof result.text === 'string') return result.text
  if (typeof result.message === 'string') return result.message
  if (Array.isArray(result.content)) {
    return result.content.map((b) => (typeof b === 'string' ? b : b?.text || '')).filter(Boolean).join('\n')
  }
  return JSON.stringify(result).slice(0, 4000)
}

// ── 主流程 ──────────────────────────────────────────────────────────
async function main() {
  let port = 0
  try {
    port = await boot()
  } catch (e) {
    console.error(String((e && e.message) || e))
    process.exit(4)
  }

  const loadResult = await loadPlugin()
  if (!loadResult.ok) {
    send({ type: 'ready', ok: false, error: loadResult.error, tools: [], commands: [], models: [] })
    return
  }

  const [tools, models] = await Promise.all([toolSpecs(), modelSpecs()])
  send({
    type: 'ready',
    ok: true,
    tools,
    commands: commandSpecs(),
    prompts,
    models,
    routes: routes.slice(),
    limits: [...limits],
    adapted: [...adapted],
    dropped: loadResult.dropped || [],
    port,
  })

  // 插件注册路由可能比 ready 晚（它在异步里做），补报一次
  setTimeout(() => {
    if (routes.length) send({ type: 'routes', routes: routes.slice() })
  }, 3000)

  const rl = readline.createInterface({ input: process.stdin })
  rl.on('line', async (line) => {
    const text = String(line || '').trim()
    if (!text) return
    let msg
    try {
      msg = JSON.parse(text)
    } catch {
      return
    }
    const { id, method, params } = msg
    try {
      let result
      switch (method) {
        case 'ping':
          result = { ok: true, port }
          break
        case 'env':
          // 只回显**点名要的**几个变量：用来验证 PLUGIN_ENV 真的传到了插件进程，
          // 而不是把整个环境（含各种 Key）摊出来。
          result = {
            env: Object.fromEntries(
              (params?.names || []).map((n) => [String(n), process.env[String(n)] ?? null]),
            ),
          }
          break
        case 'call_tool':
          result = await callTool(String(params?.name || ''), params?.args || {},
                                  String(params?.session || ''))
          break
        case 'call_command':
          result = { text: await callCommand(String(params?.name || ''), params?.arg || '') }
          break
        case 'models':
          result = { providers: await modelSpecs() }
          break
        case 'tools':
          result = { tools: toolSpecs() }
          break
        case 'routes':
          result = { routes: routes.slice() }
          break
        case 'event':
          result = { ok: true }
          break
        default:
          throw new Error(`未知方法 ${method}`)
      }
      if (id !== undefined) send({ id, result })
    } catch (e) {
      if (id !== undefined) send({ id, error: String((e && e.message) || e) })
    }
  })
  rl.on('close', () => process.exit(0))
}

main().catch((e) => {
  console.error(String((e && e.stack) || e))
  process.exit(5)
})
