// dsh 插件示例：一个能直接放进 DeepSeek Harness、也能在本程序里跑的 cordis 插件。
//
// ── 为什么这个文件能"两边都跑" ─────────────────────────────────────
// dsh 和本程序对插件的约定是同一个：`export function apply(ctx)`。
// 本程序实现的是 cordis 的骨架（ctx.on / effect / plugin / get / logger），
// 所以纯逻辑插件不用改一行就能装过来。
//
// 差别在"能碰什么服务"：
//   · dsh 有 credentials / webServer / session / subagent …… 本程序没有；
//   · 本程序另给了 ctx.laser.*（注册工具、写日志）。
// 所以这个示例只用了两边都有的东西 + 一段"探测本程序扩展"的代码 ——
// 它在 dsh 里跑时走 dsh 的分支，在本程序里跑时走 laser 的分支。
//
// ── 装法 ─────────────────────────────────────────────────────────
// 本程序：把目录放进 plugins/，plugin.json 里 "default": true（或从设置里开）
// dsh：   dsh plugin --profile web add link:<这个目录的绝对路径>

export const name = "dsh-example";

export function apply(ctx) {
  const logger = ctx.logger || { info: () => {}, warn: () => {}, error: () => {} };
  logger.info("dsh-example 已加载");

  const state = { runs: 0, lastStatus: "" };

  // ── 1. 生命周期：插件卸载时清理 ──────────────────────────────
  // ctx.effect 是 cordis 的约定：返回的函数会在插件销毁时调用。
  // 定时器、子进程、监听器都该挂在这里，否则重载几次就漏一堆。
  ctx.effect(() => {
    logger.info("dsh-example 开始工作");
    return () => {
      logger.info("dsh-example 已清理");
    };
  });

  // ── 2. 事件：每轮跑完记一笔 ──────────────────────────────────
  // 本程序会发 run_started / plan / step_start / step_end / run_finished / notice_err。
  // dsh 发的是 session/event、subagent/start 这些 —— 名字不同，所以下面两套都订阅，
  // 谁发过来就记谁（找不到对应事件的平台自然收不到，不会报错）。
  const off = ctx.on("run_finished", (data) => {
    state.runs += 1;
    state.lastStatus = String((data && data.status) || "");
    logger.info(`第 ${state.runs} 轮结束：${state.lastStatus}`);
  });
  ctx.effect(() => off);

  // ── 3. 工具：只在支持的工具注册接口上注册 ────────────────────
  // 本程序给的是 ctx.laser.registerTool；dsh 那边如果有对应的工具注册口，
  // 换成那一个即可（这里写成能力探测，而不是硬编码某一个平台）。
  if (ctx.laser && typeof ctx.laser.registerTool === "function") {
    ctx.laser.registerTool({
      name: "dsh_demo_ping",
      description: "dsh 示例插件提供的工具：回一句当前状态（验证跨语言插件通路）",
      params: {
        note: { type: "str", desc: "随便写一句，会原样带回", required: false },
      },
      handler: async (args) => {
        return {
          ok: true,
          summary: `dsh-example 已运行 ${state.runs} 轮，最后一轮状态：${state.lastStatus || "还没跑过"}`,
          data: {
            runs: state.runs,
            lastStatus: state.lastStatus,
            note: (args && args.note) || "",
            node: process.version,
          },
        };
      },
    });
  } else {
    logger.info("这个平台没有 ctx.laser.registerTool，跳过工具注册（不影响其它能力）");
  }

  // ── 4. 一段"依赖 dsh 服务"的代码，用来说明兼容边界 ──────────
  // 下面这段在本程序里会抛错（credentials 是桩），但**不影响插件加载** ——
  // 只是这个能力不可用，界面上会标出"依赖 dsh 的 credentials"。
  // 真实插件里应该用 try/catch 包住这类调用，让它在缺服务的平台优雅降级。
  ctx.effect(() => {
    (async () => {
      try {
        const key = await ctx.credentials.resolve("DEMO_KEY");
        logger.info(`凭据可用：${key ? "已配置" : "未配置"}`);
      } catch (error) {
        logger.warn(
          `凭据服务不可用（这个平台没有 dsh 的 credentials）：${
            error && error.message ? error.message : error
          }`,
        );
      }
    })();
  });
}

// dsh 的 cordis 也认 default 导出，这里一起给上，省得不同加载器挑食。
export default { name, apply };
