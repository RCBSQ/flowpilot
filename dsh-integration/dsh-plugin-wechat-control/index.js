import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const CONTROL_URL = 'http://127.0.0.1:8765/api/wechat-control';
const HERE = path.dirname(fileURLToPath(import.meta.url));
const TOKEN_FILE = process.env.WECHAT_CONTROL_FILE
  || path.join(HERE, '..', '..', 'data', 'control_token');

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

function readToken() {
  return fs.readFileSync(TOKEN_FILE, 'utf8').trim();
}

function jsonError(status, message) {
  return new Response(JSON.stringify({ ok: false, error: message }), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8' },
  });
}

export const name = 'wechat-control';
export const inject = ['connection'];

export function apply(ctx) {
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
      let token;
      try {
        token = readToken();
      } catch {
        return jsonError(503, '控制 API token 不存在，请先启动微信工作助手服务');
      }
      const target = new URL(CONTROL_URL);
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
        return jsonError(502, '控制 API 不可达，请确认助手服务正在运行');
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
