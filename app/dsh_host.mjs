// dsh 插件宿主：让 DeepSeek Harness 的 cordis 插件能在本程序里跑起来。
//
// ── 为什么是独立子进程 ───────────────────────────────────────────────
// dsh 插件是 Node ESM，本程序是 Python。硬塞进主进程既不可能（语言不同），
// 也不该（插件崩了会带崩整个程序）。所以：Node 子进程 + stdio 行 JSON 通信，
// Python 侧只认"注册工具 / 收事件"两种消息。
//
// ── 兼容到什么程度（这是关键，别夸大）────────────────────────────────
// dsh 插件 = cordis 插件 + dsh 私有服务。这里实现了 cordis 的骨架：
//   ctx.name / ctx.on / ctx.effect / ctx.plugin / ctx.inject / ctx.get / ctx.logger
// 以及本程序自己的扩展：
//   ctx.laser.registerTool / ctx.laser.log
// **没有**实现 dsh 的私有服务（credentials / webServer / session / deepseekAccount …）：
// 访问它们会拿到一个"不可用"的桩 —— 插件如果靠它们干活，就会在调用时报错，
// 并且这个"用到了哪个服务"会回传给 Python，界面上标出来。
//
// 换句话说：**工具型、事件型插件能用；依赖 dsh 界面/账户/会话的插件用不了。**
// 这不是偷懒，是那两个程序的数据模型本来就不同（dsh 有 Web 前端与账户体系，
// 本程序没有），硬凑一个假的只会让用户以为装上了、其实什么都没发生。
//
// ── 协议 ─────────────────────────────────────────────────────────────
// 每行一个 JSON。Python → Node：{id, method, params}；Node → Python：
//   {type:"register_tool", name, description, params}    插件注册了一个工具
//   {type:"register_command", name, description}         插件注册了一个 /命令
//   {type:"add_prompt", text, name}                      插件往提示词里加了一段
//   {type:"adapter", name}                               本程序接管了插件的某项能力
//   {type:"limit", service, prop}                        插件用了未实现的能力
//   {type:"log", message}
//   {id, result} / {id, error}                           对请求的应答
//
// 方法：load / call_tool / call_command / event / shutdown。

import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";
import { existsSync } from "node:fs";
import path from "node:path";

const send = (obj) => {
  try {
    process.stdout.write(JSON.stringify(obj) + "\n");
  } catch {
    // stdout 关了就算了，不能因此抛出
  }
};

const log = (message) => send({ type: "log", message: String(message) });

// 已实现 / 未实现的 dsh 服务清单。写在常量里而不是散落在代码中，
// 是为了 Python 侧能把"这个插件需要什么"提前告诉用户。
const DSH_SERVICES = [
  "credentials", "webServer", "connection", "session", "subagent",
  "deepseekAccount", "database", "http", "console", "server", "timer",
];

const seenLimits = new Set();

// 给 `@deepseek-ai/*` 桩用（见 app/market.py 生成的 node_modules 桩）。
// 那些桩是**文件**，拿不到这里的闭包，所以走一个全局回调把"用到了什么"传回来。
// service 固定写 "dsh"：桩本身就是"dsh 的内部包"，具体包名在 prop 里。
globalThis.__laserLimit = (service, prop) => {
  const key = `${service}.${String(prop)}`;
  if (seenLimits.has(key)) return;
  seenLimits.add(key);
  send({ type: "limit", service: String(service), prop: String(prop) });
};

function unavailable(service) {
  // 用 Proxy：访问任意属性都返回一个"记录 + 返回桩"的函数。
  //
  // 为什么**不抛**（这里改过一次）：插件普遍在 apply 里就 `ctx.webServer.register(...)`
  // 注册设置页路由。一抛，apply 中断，整个插件变成"不可用" —— 用户装十个插件九个红。
  // 返回桩则能走完 apply，插件继续加载，而我们把这个服务记进 limits，
  // 界面上写清楚"它依赖 dsh 的 webServer，在本程序里没有"。
  //
  // 代价是插件拿到的是**假数据**。所以工具调用返回时会带上"依赖未实现"的警告
  // （见 dsh_host.py 的 _make_proxy_tool），不让模型把桩当真结果用。
  const record = (prop) => {
    const key = `${service}.${String(prop)}`;
    if (!seenLimits.has(key)) {
      seenLimits.add(key);
      send({ type: "limit", service, prop: String(prop) });
    }
  };
  // target 必须**是函数**，而不是 `{}` —— Proxy 的 apply trap 只对可调用对象生效。
  // target 是普通对象时，`ctx.webServer.register(...)` 会抛 "not a function"，
  // 那个错看起来像插件写错了，其实是桩的形状不对。
  const stub = function () {
    record("()");
    return unavailable(service);
  };
  return new Proxy(stub, {
    get(_target, prop) {
      if (prop === "then") return undefined; // 别被 await 当成 thenable
      if (prop === "toString") return () => `[dsh 服务 ${service} 未实现]`;
      if (prop === "__esModule") return true;
      if (typeof prop === "symbol") return undefined;
      record(prop);
      // 返回的还是同一个桩（可调用、可继续取属性），不是普通函数 ——
      // 普通函数上没有 .includes/.map，插件写 `bundles.includes(...)` 会报
      // "is not a function"，而这个错看起来像插件的 bug，其实是桩不够深。
      return unavailable(`${service}.${String(prop)}`);
    },
    // `ctx.webServer` 本身被当函数调用时（少见）也给桩
    apply() {
      record("()");
      return unavailable(service);
    },
    has() {
      return true;
    },
  });
}

function makeLogger(pluginId) {
  const emit = (level) => (...args) => {
    const text = args
      .map((a) => (typeof a === "string" ? a : safeJson(a)))
      .join(" ");
    send({ type: "log", message: `[${pluginId}][${level}] ${text}` });
  };
  return {
    info: emit("info"),
    warn: emit("warn"),
    error: emit("error"),
    debug: emit("debug"),
    success: emit("info"),
  };
}

function safeJson(value) {
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

/** dsh 工具定义的 `parameters` 是标准 JSON Schema，翻成本程序的 params 形状。
 *
 * 本程序只需要"每个参数的名字 / 类型 / 说明 / 必填"，因为参数模型是 pydantic
 * 动态建的（见 app/plugins.py 的 `_build_args_model`）。嵌套对象/数组退化成
 * `dict`/`list`，够模型用；再花哨的 schema 模型也表达不出来。
 */
function jsonSchemaToParams(schema) {
  const out = {};
  const src = schema && typeof schema === "object" ? schema : {};
  const props = src.properties && typeof src.properties === "object" ? src.properties : {};
  const required = new Set(Array.isArray(src.required) ? src.required : []);
  for (const [key, spec] of Object.entries(props)) {
    const item = spec && typeof spec === "object" ? spec : {};
    const raw = String(item.type || "string");
    const type = raw === "integer" || raw === "number" ? "float"
      : raw === "boolean" ? "bool"
        : raw === "array" ? "list"
          : raw === "object" ? "dict" : "str";
    out[key] = {
      type,
      desc: String(item.description || item.title || ""),
      required: required.has(key),
    };
  }
  return out;
}

/** 给 dsh 工具用的执行环境。没有真会话，给一个宽容的壳。 */
function fakeExec() {
  return {
    signal: {
      aborted: false,
      reason: undefined,
      addEventListener() {},
      removeEventListener() {},
      throwIfAborted() {},
    },
    callId: `laser-${Date.now().toString(36)}`,
    nesting: 0,
    // agent/session 是 dsh 的会话模型，本程序没有 —— 用桩，让插件自己决定怎么降级
    agent: unavailable("agent"),
  };
}

/** dsh 工具的返回值 → 一段文本。 */
function renderToolValue(def, args, value) {
  try {
    const render = def && def.output && def.output.render;
    if (typeof render === "function") {
      const blocks = render(args, value);
      if (Array.isArray(blocks)) {
        const text = blocks
          .filter((b) => b && b.type === "text" && typeof b.text === "string")
          .map((b) => b.text)
          .join("\n");
        if (text.trim()) return text;
      }
    }
  } catch (error) {
    log(`工具 ${def && def.name} 的 render 失败：${error && error.message ? error.message : error}`);
  }
  return typeof value === "string" ? value : safeJson(value);
}

/** 把插件工具的返回值统一成 `{ok, summary, data}`（Python 侧按字段读）。 */
function normalizeResult(raw) {
  if (raw && typeof raw === "object" && ("ok" in raw || "summary" in raw)) return raw;
  if (typeof raw === "string") return { ok: true, summary: raw, data: { result: raw } };
  return { ok: true, summary: safeJson(raw), data: { result: raw } };
}

/** dsh 命令的 outcome → 一段文本。 */
function outcomeText(out) {
  if (out === undefined || out === null) return "";
  if (typeof out === "string") return out;
  if (typeof out === "object") {
    if (typeof out.text === "string") {
      return out.kind === "error" ? `（失败）${out.text}` : out.text;
    }
    for (const key of ["message", "content", "summary"]) {
      if (typeof out[key] === "string") return out[key];
    }
    if (Array.isArray(out.blocks)) {
      const text = out.blocks.map((b) => (b && typeof b.text === "string" ? b.text : "")).join("\n");
      if (text.trim()) return text;
    }
  }
  return safeJson(out);
}


function makeContext(pluginId, config) {
  const disposers = [];
  const handlers = new Map();
  const tools = new Map();
  const commands = new Map();
  const prompts = [];

  const ctx = {
    name: pluginId,
    logger: makeLogger(pluginId),

    /** 订阅事件，返回取消订阅函数（cordis 的约定）。 */
    on(event, handler) {
      if (typeof handler !== "function") return () => {};
      if (!handlers.has(event)) handlers.set(event, []);
      handlers.get(event).push(handler);
      return () => {
        const list = handlers.get(event) || [];
        const i = list.indexOf(handler);
        if (i >= 0) list.splice(i, 1);
      };
    },

    /** 注册一个"随插件销毁而清理"的副作用。 */
    effect(fn) {
      try {
        const dispose = fn();
        if (typeof dispose === "function") disposers.push(dispose);
        return dispose;
      } catch (error) {
        log(`effect 执行失败：${error && error.message ? error.message : error}`);
        return () => {};
      }
    },

    /** 挂子插件（简化版：直接 apply，不等依赖）。 */
    plugin(plugin, cfg) {
      try {
        const applyFn =
          typeof plugin === "function"
            ? plugin
            : plugin && typeof plugin.apply === "function"
              ? plugin.apply.bind(plugin)
              : plugin && typeof plugin.default === "function"
                ? plugin.default
                : null;
        if (applyFn) applyFn(ctx, cfg);
      } catch (error) {
        log(`子插件加载失败：${error && error.message ? error.message : error}`);
      }
    },

    /** cordis 的依赖注入，回调形式要真的执行。
     *
     * dsh 插件大量写成 `ctx.inject(["webServer"], (sub) => {...})`：**插件的主要逻辑
     * 在回调里**。早期实现直接 `return ctx` 把回调丢掉，结果是插件加载成功、日志安静、
     * 然后什么都不发生 —— 这正是"装上了但没反应"最难查的形态。
     *
     * 现在：依赖视为就绪，回调一定执行；`sub` 是一个只含被声明服务的子上下文
     * （有真实现给真实现，没有的给桩）。回调抛错只记日志，不拖垮 apply。
     */
    inject(deps, callback) {
      if (typeof callback !== "function") return ctx;
      const names = Array.isArray(deps) ? deps : (deps ? [deps] : []);
      const sub = Object.create(null);
      for (const name of names) {
        const key = String(name);
        // 只填**真的实现了**的服务。没实现的不设置（读到 undefined）——
        // cordis 里 inject 的语义是"依赖就绪才回调"，而插件普遍写
        // `const xs = sub.profileContext?.startedBundles; if (xs !== undefined) …`。
        // 给桩会让它以为服务在，走进一条本程序没有的分支，然后在 `.includes` 上崩。
        if (key in ctx) sub[key] = ctx[key];
      }
      // 子上下文也要有 effect/on/logger —— 插件在回调里正常会接着用它们
      sub.effect = ctx.effect;
      sub.on = ctx.on;
      sub.logger = ctx.logger;
      sub.laser = ctx.laser;
      sub.get = () => undefined;
      try {
        return callback(sub);
      } catch (error) {
        log(`inject 回调执行失败：${error && error.message ? error.message : error}`);
        return undefined;
      }
    },

    /** 取服务（cordis 语义）。**不是读配置** —— 配置走 `ctx.config`。
     *
     * 为什么这里返回 undefined 而不是桩：插件普遍写
     * `const conn = ctx.get('connection'); if (conn === undefined) {...降级...}`，
     * 返回桩会让它以为服务在，然后走进一条本程序没有的分支。
     * 属性访问（`ctx.connection`）才给桩 —— 那是"我确定要用它"的语气，崩了更难看。
     */
    get(key) {
      if (key === undefined) return ctx;
      const name = String(key);
      return name in ctx ? ctx[name] : undefined;
    },

    set(key, value) {
      if (config && typeof config === "object") config[String(key)] = value;
    },

    /** dsh 的配置对象（只读快照）。 */
    config: config && typeof config === "object" ? config : {},

    // ── dsh 的三个服务：真的接到本程序的能力上 ──────────────────
    //
    // 这三个不是桩，是**适配器**：插件的调用会被翻译成本程序的扩展点。
    // 判断标准很简单 —— 这件事本程序有没有对应物：
    //   命令 → 有（`/斜杠命令`）    工具 → 有（模型工具清单）
    //   提示词段 → 有（规划提示词末尾）  路由/会话/账户/模型 → 没有，仍是桩
    // 每接管一个都会上报 adapter，界面上显示"已接管"，不再是清一色的"缺 N 项能力"。

    /**
     * `ctx.commands.register({name, description, handler})` → 本程序的 `/命令`。
     *
     * 不用 dsh 的 outcome 结构：本程序的命令只返回一段文本给界面。
     */
    commands: {
      register(spec) {
        const name = String((spec && spec.name) || "").trim().replace(/^\//, "");
        const handler = spec && spec.handler;
        if (!name || typeof handler !== "function") {
          log(`commands.register 缺 name/handler，跳过（${safeJson(spec).slice(0, 120)}）`);
          return () => {};
        }
        const description = String((spec && spec.description) || "");
        commands.set(name, { description, handler });
        send({ type: "register_command", name, description });
        return () => commands.delete(name);
      },
      list() {
        return [...commands.keys()];
      },
      has(name) {
        return commands.has(String(name || "").replace(/^\//, ""));
      },
    },

    /**
     * `ctx.tools.register(definition)` → 本程序的工具清单。
     *
     * dsh 的工具定义是 `{name, description, parameters(JSON Schema), output:{render}, execute}`。
     * 参数直接从 JSON Schema 翻成本程序的 params 形状（见 jsonSchemaToParams）；
     * 结果是 `output.render(args, value)` 给出的 ContentBlock[]，取其中的 text。
     */
    tools: {
      register(definition) {
        const name = String((definition && definition.name) || "").trim();
        if (!name) {
          log("tools.register 缺 name，跳过");
          return () => {};
        }
        if (tools.has(name)) {
          // dsh 自己也是这个语义（重复注册抛错，插件用 try/catch 认领已有注册）
          throw new Error(`tool ${name} already registered`);
        }
        if (typeof definition.execute !== "function") {
          log(`tool ${name} 没有 execute，跳过`);
          return () => {};
        }
        tools.set(name, { kind: "dsh", def: definition });
        send({
          type: "register_tool",
          name,
          description: String(definition.description || ""),
          params: jsonSchemaToParams(definition.parameters),
        });
        return () => tools.delete(name);
      },
      list() {
        return [...tools.keys()];
      },
      has(name) {
        return tools.has(String(name || ""));
      },
      get(name) {
        const item = tools.get(String(name || ""));
        return item ? item.def : undefined;
      },
    },

    /**
     * `ctx.systemPrompt.context({name, order, text})` → 规划提示词末尾的一段。
     *
     * `text` 可能是字符串，也可能是 `() => string`（插件用它做开关：关掉就返回空串）。
     * 这里在注册时求值一次 —— 本程序的提示词是每次规划拼一次的静态文本，
     * 没有"运行时快照"那套机制，求值一次已经能覆盖绝大多数用法。
     */
    systemPrompt: {
      context(spec) {
        const raw = spec && (spec.text ?? spec.content ?? spec.value);
        let text = "";
        try {
          text = typeof raw === "function" ? raw() : raw;
        } catch (error) {
          log(`systemPrompt.context 的 text() 求值失败：${error && error.message ? error.message : error}`);
        }
        if (typeof text === "string" && text.trim()) {
          prompts.push({ name: String((spec && spec.name) || ""), text: text.trim() });
          send({ type: "add_prompt", text: text.trim(), name: String((spec && spec.name) || "") });
        }
        return () => {};
      },
      // 老写法/别名的宽容处理：插件写 add/register/section 也能接住
      add(text, name = "") {
        return ctx.systemPrompt.context({ text, name });
      },
      register(text, name = "") {
        return ctx.systemPrompt.context({ text, name });
      },
      section(spec) {
        return ctx.systemPrompt.context(spec);
      },
    },

    // ── 本程序自己的扩展 ────────────────────────────────────────
    laser: {
      /**
       * 注册一个工具给模型用。
       * spec = { name, description, params: {k:{type,desc,required}}, handler }
       * handler(args) 可以是 async，返回值任意（会被 JSON 化）。
       */
      registerTool(spec) {
        const name = String((spec && spec.name) || "").trim();
        if (!name) throw new Error("registerTool 缺少 name");
        if (tools.has(name)) throw new Error(`工具 ${name} 重复注册`);
        const handler = spec.handler;
        if (typeof handler !== "function") throw new Error(`工具 ${name} 缺少 handler`);
        tools.set(name, { kind: "laser", handler });
        send({
          type: "register_tool",
          name,
          description: String(spec.description || ""),
          params: spec.params || {},
        });
        return name;
      },
      on(event, handler) {
        return ctx.on(event, handler);
      },
      log: (message) => log(`[${pluginId}] ${message}`),
      config: () => (config && typeof config === "object" ? { ...config } : {}),
    },
  };

  // 没实现的 dsh 服务：一律给"记录 + 桩"，并记一次 limit
  for (const service of DSH_SERVICES) {
    if (!(service in ctx)) ctx[service] = unavailable(service);
  }

  ctx.__invoke = async (name, args) => {
    const item = tools.get(String(name || ""));
    if (!item) throw new Error(`没有名为 ${name} 的工具`);
    const argv = args && typeof args === "object" ? args : {};
    if (item.kind === "laser") {
      return normalizeResult(await item.handler(argv));
    }
    // dsh 工具：execute 返回的是"规范化值"，要用它自己的 render 转成文本块
    const def = item.def;
    const value = await def.execute(argv, fakeExec());
    return { ok: true, summary: renderToolValue(def, argv, value), data: { value } };
  };
  ctx.__command = async (name, arg) => {
    const item = commands.get(String(name || "").replace(/^\//, ""));
    if (!item) throw new Error(`没有名为 ${name} 的命令`);
    // 插件的 handler 期待 dsh 的 invocation；本程序只有一段参数字符串，
    // 把它同时放在常见的几个字段上，插件取哪个都能拿到。
    const invocation = {
      args: arg, argument: arg, text: arg, raw: arg, input: arg,
      sessionId: undefined,
      agent: unavailable("agent"),
    };
    return outcomeText(await item.handler(invocation));
  };
  ctx.__fire = async (event, data) => {
    const list = handlers.get(event) || [];
    for (const handler of list) {
      try {
        await handler(data);
      } catch (error) {
        log(`事件 ${event} 处理出错：${error && error.message ? error.message : error}`);
      }
    }
  };
  ctx.__dispose = async () => {
    for (const dispose of disposers.reverse()) {
      try {
        await dispose();
      } catch {
        // 清理失败不影响退出
      }
    }
  };
  // 兜底：插件访问**任何**没实现的属性（ctx.llm / ctx.tools / ctx.systemPrompt …）
  // 都得到一个"记录 + 桩"，而不是 undefined。
  //
  // 为什么要兜这一层：真实插件报的错是 `Cannot read properties of undefined
  // (reading 'register')` —— 它用了 DSH_SERVICES 里没列的服务，访问到 undefined，
  // 一个 `.register` 就把 apply 打断，整个插件变成"不可用"。
  // 白名单永远列不全（dsh 每版都在加服务），所以这里反过来做：**默认给桩**。
  //
  // `in` 仍然按真实情况回答（不伪造存在性）：插件里 `"xxx" in ctx` 这种能力探测
  // 要拿到诚实的答案，否则它会以为自己能用某个服务。
  return new Proxy(ctx, {
    get(target, prop) {
      if (typeof prop === "symbol") return target[prop];
      if (prop in target) return target[prop];
      if (prop === "then" || prop === "toJSON") return undefined;   // 别被 await/JSON 拽进桩
      return unavailable(String(prop));
    },
    has(target, prop) {
      return prop in target;
    },
  });
}

let current = null;

async function loadPlugin(params) {
  const entry = String((params && params.entry) || "");
  if (!entry || !existsSync(entry)) throw new Error(`找不到插件入口：${entry}`);

  const pluginId = String((params && params.pluginId) || "dsh-plugin");
  const ctx = makeContext(pluginId, (params && params.config) || {});
  current = ctx;

  const mod = await import(pathToFileURL(entry).href);
  const applyFn =
    typeof mod.apply === "function"
      ? mod.apply
      : mod.default && typeof mod.default.apply === "function"
        ? mod.default.apply.bind(mod.default)
        : typeof mod.default === "function"
          ? mod.default
          : null;

  if (!applyFn) {
    throw new Error("这个模块既没有 export function apply(ctx)，也没有 default.apply");
  }

  await applyFn(ctx, (params && params.options) || {});
  return { ok: true, name: String(mod.name || pluginId) };
}

const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on("line", async (line) => {
  const text = String(line || "").trim();
  if (!text) return;
  let msg;
  try {
    msg = JSON.parse(text);
  } catch {
    return; // 不是 JSON 就忽略（可能有人往 stdin 里打了别的东西）
  }
  const id = msg.id;
  const method = String(msg.method || "");
  const params = msg.params || {};

  try {
    if (method === "load") {
      const result = await loadPlugin(params);
      if (id !== undefined) send({ id, result });
      return;
    }
    if (method === "call_tool") {
      if (!current) throw new Error("插件还没加载完");
      const value = await current.__invoke(String(params.name || ""), params.args || {});
      if (id !== undefined) send({ id, result: { ok: true, data: value } });
      return;
    }
    if (method === "call_command") {
      if (!current) throw new Error("插件还没加载完");
      const text = await current.__command(String(params.name || ""), String(params.arg || ""));
      if (id !== undefined) send({ id, result: { ok: true, text } });
      return;
    }
    if (method === "event") {
      if (current) await current.__fire(String(params.name || ""), params.data || {});
      if (id !== undefined) send({ id, result: { ok: true } });
      return;
    }
    if (method === "shutdown") {
      if (current) await current.__dispose();
      if (id !== undefined) send({ id, result: { ok: true } });
      process.exit(0);
    }
    if (id !== undefined) send({ id, error: `不认识的方法：${method}` });
  } catch (error) {
    const message = error && error.message ? error.message : String(error);
    log(`处理 ${method} 失败：${message}`);
    if (id !== undefined) send({ id, error: message });
  }
});

rl.on("close", () => {
  // 父进程走了，子进程也该走 —— 否则会留一堆孤儿 node
  process.exit(0);
});

// 兜底：未捕获异常不能让宿主整个静默退出
process.on("uncaughtException", (error) => {
  log(`未捕获异常：${error && error.message ? error.message : error}`);
});
process.on("unhandledRejection", (reason) => {
  log(`未处理的 Promise 拒绝：${reason && reason.message ? reason.message : reason}`);
});

send({ type: "ready", node: process.versions.node });
