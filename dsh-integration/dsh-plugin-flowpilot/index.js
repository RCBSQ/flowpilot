import fs from 'node:fs';
import path from 'node:path';
import { defineTool } from '@deepseek-ai/dsh-tools';
import { controlRequest, resolveConfig, serviceHealth } from './shared.js';

export const name = 'flowpilot-core';
export const inject = ['tools', 'subprocess'];

const OUTPUT = {
  schema: { type: 'json' },
  render: (_args, value) => [{
    type: 'text',
    text: typeof value === 'string' ? value : JSON.stringify(value, null, 2),
  }],
};

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function tool(registry, state, definition) {
  registry.register(defineTool({
    name: definition.name,
    description: definition.description,
    parameters: definition.parameters || {},
    output: OUTPUT,
    async execute(args, exec) {
      if (state.readyPromise) await state.readyPromise;
      return controlRequest(state.cfg, definition.operation, {
        method: definition.method || 'GET',
        params: definition.params ? definition.params(args) : undefined,
        body: definition.body ? definition.body(args) : undefined,
        signal: exec.signal,
      });
    },
  }));
}

function optionalFields(args, keys) {
  const body = {};
  for (const key of keys) {
    if (args[key] !== undefined && args[key] !== null && args[key] !== '') {
      body[key] = args[key];
    }
  }
  return body;
}

async function ensureService(ctx, cfg, state, log) {
  if (!cfg.projectRoot) {
    log.warn('[flowpilot] 未配置 projectRoot（~/.dsh/flowpilot.json 或 FLOWPILOT_PROJECT）');
    return false;
  }
  if (!cfg.python || !fs.existsSync(cfg.python)) {
    log.warn(`[flowpilot] Python 不可用：${cfg.python || '(未配置)'}`);
    return false;
  }
  if (!fs.existsSync(path.join(cfg.projectRoot, 'main.py'))) {
    log.warn(`[flowpilot] 项目目录缺少 main.py：${cfg.projectRoot}`);
    return false;
  }

  if (await serviceHealth(cfg)) {
    log.info(`[flowpilot] 复用已运行的服务 http://127.0.0.1:${cfg.port}`);
    state.ownsService = false;
    return true;
  }
  if (!cfg.autoStart) {
    log.warn('[flowpilot] 服务未运行，且 autoStart=false');
    return false;
  }

  log.info(`[flowpilot] 启动助手服务：${cfg.python} main.py --watch (${cfg.projectRoot})`);
  try {
    state.child = ctx.subprocess.spawn({
      argv: [cfg.python, 'main.py', '--watch'],
      cwd: cfg.projectRoot,
      stdio: {
        stdin: 'ignore',
        stdout: { maxBytes: 256 * 1024 },
        stderr: { maxBytes: 256 * 1024 },
      },
      env: {
        PYTHONIOENCODING: 'utf-8',
        PYTHONUNBUFFERED: '1',
        CONTROL_API_PORT: String(cfg.port),
      },
      graceMs: 8000,
    });
    state.ownsService = true;
    state.child.done.then(({ exitCode, signal }) => {
      if (!state.disposed) {
        log.warn(`[flowpilot] 助手服务已退出 exitCode=${exitCode} signal=${signal || ''}`);
      }
    }).catch((error) => {
      log.error(`[flowpilot] 助手服务启动失败：${error && error.message ? error.message : error}`);
    });
  } catch (error) {
    log.error(`[flowpilot] 无法启动助手服务：${error && error.message ? error.message : error}`);
    return false;
  }

  const deadline = Date.now() + 45000;
  while (Date.now() < deadline && !state.disposed) {
    if (await serviceHealth(cfg)) {
      log.info(`[flowpilot] 助手服务已就绪 http://127.0.0.1:${cfg.port}`);
      return true;
    }
    await delay(1000);
  }
  if (!state.disposed) {
    log.error('[flowpilot] 助手服务启动超时；请检查微信登录/数据库权限与 data/agent.log');
  }
  return false;
}

export function apply(ctx, config = {}) {
  const log = ctx.logger || console;
  const cfg = resolveConfig(config);
  const state = {
    cfg,
    child: null,
    ownsService: false,
    disposed: false,
    readyPromise: null,
  };

  ctx.effect(() => () => {
    state.disposed = true;
    if (state.ownsService && cfg.autoStop && state.child) {
      try {
        state.child.terminate();
      } catch {
        // best effort
      }
      state.child.waitForExit().catch(() => {});
    }
  });

  tool(ctx.tools, state, {
    name: 'flowpilot_health',
    description: '查看 FlowPilot 服务健康状态：QQ 连接、待办统计、追踪数量。',
    operation: 'health',
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_list_todos',
    description: '列出待办。status 可选 open/done/all，默认 open。',
    operation: 'todos',
    parameters: {
      status: {
        type: 'string',
        enum: ['open', 'done', 'all'],
        description: 'open 未完成、done 已完成、all 全部',
      },
    },
    params: (args) => ({ status: args.status || 'open' }),
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_add_todo',
    description: '新增一条待办。title 必填；deadline 建议绝对 ISO 时间。',
    operation: 'todo_add',
    method: 'POST',
    parameters: {
      title: { type: 'string', required: true, description: '待办标题' },
      category: { type: 'string', description: '类别，默认其他' },
      deadline: { type: 'string', description: '绝对时间 ISO+08:00' },
      detail: { type: 'string', description: '详情' },
      course: { type: 'string', description: '课程' },
      action: { type: 'string', description: '下一步' },
    },
    body: (args) => {
      const body = optionalFields(args, ['category', 'deadline', 'detail', 'course', 'action']);
      body.title = args.title;
      if (!body.category) body.category = '其他';
      return body;
    },
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_update_todo',
    description: '修改待办字段。只需传要修改的字段。',
    operation: 'todo_update',
    method: 'POST',
    parameters: {
      id: { type: 'string', required: true, description: '待办 ID，如 T1' },
      title: { type: 'string' },
      deadline: { type: 'string' },
      detail: { type: 'string' },
      category: { type: 'string' },
      course: { type: 'string' },
      action: { type: 'string' },
    },
    body: (args) => {
      const body = optionalFields(args, ['title', 'deadline', 'detail', 'category', 'course', 'action']);
      body.id = args.id;
      return body;
    },
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_delete_todo',
    description: '删除待办（软删除，可从删除记录恢复）。',
    operation: 'todo_delete',
    method: 'POST',
    parameters: { id: { type: 'string', required: true } },
    body: (args) => ({ id: args.id }),
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_mark_done',
    description: '把待办标记完成。',
    operation: 'todo_done',
    method: 'POST',
    parameters: { id: { type: 'string', required: true } },
    body: (args) => ({ id: args.id }),
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_reopen',
    description: '把已完成的待办恢复为未完成。',
    operation: 'todo_reopen',
    method: 'POST',
    parameters: { id: { type: 'string', required: true } },
    body: (args) => ({ id: args.id }),
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_list_tracked_chats',
    description: '列出当前追踪的会话（微信只读监听范围）。',
    operation: 'tracked',
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_track_chat',
    description: '开始追踪一个微信群或联系人（按群名、备注或 username）。',
    operation: 'track',
    method: 'POST',
    parameters: { query: { type: 'string', required: true } },
    body: (args) => ({ query: args.query }),
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_untrack_chat',
    description: '停止追踪一个会话；历史消息、附件和待办保留。',
    operation: 'untrack',
    method: 'POST',
    parameters: { query: { type: 'string', required: true } },
    body: (args) => ({ query: args.query }),
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_latest_digest',
    description: '读取最新一次生成的摘要 Markdown。',
    operation: 'latest_digest',
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_attachment_missing',
    description: '查看未归档附件清单与统计。',
    operation: 'missing',
  });
  tool(ctx.tools, state, {
    name: 'flowpilot_recent_messages',
    description: '读取追踪会话最近消息（hours 默认 24，limit 最大 200）。',
    operation: 'messages',
    parameters: {
      chat: { type: 'string', required: true, description: '群/联系人 username 或显示名' },
      hours: { type: 'number', description: '回溯小时数，默认 24' },
      limit: { type: 'number', description: '返回条数上限，默认 50' },
    },
    params: (args) => ({
      chat: args.chat,
      hours: args.hours ?? 24,
      limit: args.limit ?? 50,
    }),
  });

  state.readyPromise = ensureService(ctx, cfg, state, log)
    .catch((error) => {
      log.error(`[flowpilot] 服务初始化失败：${error && error.message ? error.message : error}`);
      return false;
    });
}
