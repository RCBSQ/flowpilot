import { resolveConfig, readToken, startingPage, errorPage } from './shared.js';

export const name = 'wechat-control-web';
export const inject = ['connection'];

const ALLOWED_OPS = new Set([
  'health',
  'todos',
  'todo_add',
  'todo_update',
  'todo_done',
  'todo_reopen',
  'todo_delete',
  'todo_do',
  'summary_settings',
  'tracking_overview',
  'group_add',
  'group_update',
  'group_delete',
  'tracking_update',
  'pending_digest',
  'digest_confirm',
  'tracked',
  'track',
  'untrack',
  'latest_digest',
  'tasks',
  'missing',
  'messages',
  'ui',
]);

function jsonError(status, message) {
  return new Response(JSON.stringify({ ok: false, error: message }), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8' },
  });
}

function html(body, status = 200) {
  return new Response(body, {
    status,
    headers: {
      'Content-Type': 'text/html; charset=utf-8',
      'Cache-Control': 'no-store',
    },
  });
}

export function apply(ctx, config = {}) {
  const cfg = resolveConfig(config);
  ctx.connection.fetch.register({
    path: '/api/wechat-control',
    methods: ['GET', 'HEAD', 'POST'],
    requestBody: 'buffered',
    async fetch(request) {
      const url = new URL(request.url);
      const op = url.searchParams.get('op') || 'health';
      if (!ALLOWED_OPS.has(op)) {
        return jsonError(403, '不允许的操作');
      }
      const token = readToken(cfg.tokenFile);
      if (!token) {
        if (op === 'ui') return html(startingPage(cfg));
        return jsonError(503, '微信助手服务尚未就绪（缺少控制 token）');
      }

      const target = new URL(cfg.controlUrl);
      target.search = url.search;
      const init = {
        method: request.method,
        headers: { Authorization: `Bearer ${token}` },
      };
      if (request.method === 'POST') {
        init.headers['Content-Type'] = 'application/json';
        init.body = await request.text();
      }

      let response;
      try {
        response = await fetch(target, init);
      } catch {
        if (op === 'ui') return html(startingPage(cfg));
        return jsonError(502, '控制 API 不可达，请确认微信助手服务已启动');
      }

      if (op === 'ui' && !response.ok) {
        return html(errorPage(`控制 API 返回 HTTP ${response.status}`));
      }
      const headers = new Headers(response.headers);
      headers.delete('set-cookie');
      return new Response(response.body, {
        status: response.status,
        headers,
      });
    },
  });
}
