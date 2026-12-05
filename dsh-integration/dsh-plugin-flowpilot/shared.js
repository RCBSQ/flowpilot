import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_PORT = 8765;

function readJson(file) {
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch {
    return null;
  }
}

function asBool(value, fallback) {
  if (value === undefined || value === null || value === '') return fallback;
  if (typeof value === 'boolean') return value;
  return String(value).toLowerCase() === 'true';
}

function defaultPython(projectRoot) {
  const windows = path.join(projectRoot, '.venv', 'Scripts', 'python.exe');
  if (process.platform === 'win32' || fs.existsSync(windows)) return windows;
  return path.join(projectRoot, '.venv', 'bin', 'python');
}

export function resolveConfig(pluginConfig = {}) {
  const home = process.env.DSH_HOME || path.join(os.homedir(), '.dsh');
  const configFile = process.env.FLOWPILOT_DSH_CONFIG
    || path.join(home, 'flowpilot.json');
  const fileConfig = readJson(configFile) || {};
  const env = process.env;

  let projectRoot = pluginConfig.projectRoot || env.FLOWPILOT_PROJECT
    || fileConfig.projectRoot || '';
  if (!projectRoot) {
    const candidate = path.resolve(HERE, '..', '..');
    if (fs.existsSync(path.join(candidate, 'main.py'))) projectRoot = candidate;
  }

  const python = pluginConfig.python || env.FLOWPILOT_PYTHON
    || fileConfig.python || (projectRoot ? defaultPython(projectRoot) : '');
  const parsedPort = Number(pluginConfig.port ?? env.FLOWPILOT_PORT
    ?? fileConfig.port ?? DEFAULT_PORT);
  const port = Number.isFinite(parsedPort) && parsedPort > 0
    ? parsedPort : DEFAULT_PORT;
  const tokenFile = env.FLOWPILOT_CONTROL_FILE || fileConfig.tokenFile
    || (projectRoot ? path.join(projectRoot, 'data', 'control_token') : '');

  return {
    projectRoot,
    python,
    port,
    tokenFile,
    autoStart: asBool(
      pluginConfig.autoStart ?? fileConfig.autoStart, true),
    autoStop: asBool(
      pluginConfig.autoStop ?? fileConfig.autoStop, true),
    controlUrl: `http://127.0.0.1:${port}/api/flowpilot`,
    configFile,
  };
}

export function readToken(tokenFile) {
  if (!tokenFile) return '';
  try {
    return fs.readFileSync(tokenFile, 'utf8').trim();
  } catch {
    return '';
  }
}

function withTimeout(signal, ms = 15000) {
  if (typeof AbortSignal.timeout !== 'function') return signal;
  const timeout = AbortSignal.timeout(ms);
  if (!signal) return timeout;
  return typeof AbortSignal.any === 'function'
    ? AbortSignal.any([signal, timeout])
    : timeout;
}

export async function controlRequest(cfg, op, options = {}) {
  const token = readToken(cfg.tokenFile);
  if (!token) {
    throw new Error('FlowPilot 服务尚未就绪（缺少控制 token），请稍后重试');
  }
  const url = new URL(cfg.controlUrl);
  url.searchParams.set('op', op);
  for (const [key, value] of Object.entries(options.params || {})) {
    if (value !== undefined && value !== null && value !== '') {
      url.searchParams.set(key, String(value));
    }
  }
  const headers = { Authorization: `Bearer ${token}` };
  const init = {
    method: options.method || 'GET',
    headers,
    signal: withTimeout(options.signal),
  };
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.method = 'POST';
    init.body = JSON.stringify(options.body);
  }
  let response;
  try {
    response = await fetch(url, init);
  } catch (error) {
    throw new Error(`FlowPilot 控制 API 不可达（127.0.0.1:${cfg.port}）：${error.message}`);
  }
  let payload = null;
  try {
    payload = await response.json();
  } catch {
    // fall through to status error
  }
  if (!response.ok || !payload || !payload.ok) {
    const detail = payload && payload.error ? payload.error : `HTTP ${response.status}`;
    throw new Error(`控制 API 失败：${detail}`);
  }
  return payload.data;
}

export async function serviceHealth(cfg, signal) {
  try {
    await controlRequest(cfg, 'health', { signal });
    return true;
  } catch {
    return false;
  }
}

export function startingPage(cfg) {
  return `<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="3">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FlowPilot正在启动</title>
<style>
body{margin:0;background:#f5f5f7;color:#1d1d1f;
font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif}
main{max-width:520px;margin:18vh auto;background:#fff;border-radius:24px;
padding:32px;box-shadow:0 4px 12px rgba(0,0,0,.04)}
h1{margin:0 0 8px;font-size:20px;font-weight:600;letter-spacing:-.01em}
p{margin:6px 0;color:#86868b}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;
background:#0071e3;margin-right:8px}
</style></head><body><main>
<h1>FlowPilot服务正在启动…</h1>
<p><span class="dot"></span>正在检查或启动本地服务</p>
<p>控制 API：127.0.0.1:${cfg.port}</p>
<p>页面每 3 秒自动刷新；若持续失败，请查看 DSH 日志或项目 data/agent.log。</p>
</main></body></html>`;
}

export function errorPage(message) {
  return `<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="5">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FlowPilot服务不可用</title>
<style>
body{margin:0;background:#f5f5f7;color:#1d1d1f;
font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif}
main{max-width:560px;margin:16vh auto;background:#fff;border-radius:24px;
padding:32px;box-shadow:0 4px 12px rgba(0,0,0,.04)}
h1{margin:0 0 8px;font-size:20px;font-weight:600}
p{margin:6px 0;color:#86868b;white-space:pre-wrap}</style></head><body><main>
<h1>FlowPilot服务不可用</h1>
<p>${String(message || '请检查 Python 服务与配置').replace(/[<>&]/g, '')}</p>
<p>页面每 5 秒自动刷新。</p>
</main></body></html>`;
}
