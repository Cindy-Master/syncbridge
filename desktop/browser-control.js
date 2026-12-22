'use strict';

const { execFileSync } = require('node:child_process');
const { randomBytes, timingSafeEqual } = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');

const host = '127.0.0.1';
const operations = new Set(['navigate', 'current_url', 'get_text', 'screenshot', 'type', 'click', 'press', 'wait_for',
  'snapshot', 'scroll', 'back']);

class EmptyScreenshotError extends Error {
  constructor() { super('浏览器截图失败，Electron 返回了空图像'); }
}

// 只装我们自己写死的说明，可以原样交给 AI。
class BrowserProblem extends Error {}

// 后台可能先于桌面启动。空文件先去掉继承权限，成功后才写入口令并原子发布。
function publish(state, deskPort, endpoint) {
  fs.mkdirSync(state, { recursive: true });
  const file = path.join(state, 'browser-' + deskPort + '.json');
  const temp = file + '.' + randomBytes(16).toString('hex');
  const fd = fs.openSync(temp, 'wx', 0o600);
  try {
    try {
      if (process.platform === 'win32') {
        const run = (exe, args) => execFileSync(path.join(process.env.SystemRoot, 'System32', exe), args,
          { windowsHide: true, encoding: 'utf8', timeout: 5000 });
        const sid = run('whoami.exe', ['/user', '/fo', 'csv', '/nh']).match(/"(S-1-[\d-]+)"\s*$/)?.[1];
        if (!sid) throw new Error('无法确认当前 Windows 用户');
        run('icacls.exe', [temp, '/inheritance:r', '/grant:r', '*' + sid + ':F']);
      }
      fs.writeFileSync(fd, JSON.stringify(endpoint));
    } finally { fs.closeSync(fd); }
    fs.renameSync(temp, file);
  } finally { fs.rmSync(temp, { force: true }); }
  return () => {
    try {
      if (JSON.parse(fs.readFileSync(file, 'utf8')).token === endpoint.token) fs.unlinkSync(file);
    } catch { /* 文件已移除或替换 */ }
  };
}

async function listen(run, logError) {
  const token = randomBytes(32).toString('hex');
  let busy = false;
  const server = http.createServer({ requestTimeout: 5000, headersTimeout: 5000 }, async (req, res) => {
    const reply = (status, body) => {
      res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', Connection: 'close' });
      res.end(JSON.stringify(body));
    };
    const supplied = req.headers['x-sb-browser'] ?? '';
    if (req.socket.remoteAddress !== host || req.headers.host !== host + ':' + req.socket.localPort ||
        req.headers.origin !== undefined || !/^[a-f0-9]{64}$/.test(supplied) ||
        !timingSafeEqual(Buffer.from(supplied), Buffer.from(token))) return reply(403, {});
    if (req.method !== 'POST' || req.url !== '/browser' || req.headers['content-type'] !== 'application/json')
      return reply(400, {});
    let input;
    try {
      const chunks = [];
      let size = 0;
      for await (const chunk of req) {
        if ((size += chunk.length) > 256 * 1024) return reply(413, {});
        chunks.push(chunk);
      }
      input = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    } catch { return reply(400, {}); }
    if (!operations.has(input?.op)) return reply(400, {});
    const ms = input.timeout_ms ?? 15000;
    if (!Number.isInteger(ms) || ms < 1 || ms > 30000) return reply(400, {});
    if (busy) return reply(409, {});
    busy = true;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), ms);
    try {
      const expired = new Promise((_, reject) => controller.signal.addEventListener('abort', () => reject()));
      const result = await Promise.race([run(input, controller.signal), expired]);
      reply(200, { result });
    } catch (error) {
      // 页面异常、CDP 错误可能带有页面内容。
      if (error instanceof EmptyScreenshotError) {
        logError?.('EMPTY_SCREENSHOT ' + error.message);
        return reply(422, { code: 'EMPTY_SCREENSHOT', error: error.message });
      }
      if (error instanceof BrowserProblem && !controller.signal.aborted)
        return reply(422, { code: 'PROBLEM', error: error.message });
      reply(controller.signal.aborted ? 504 : 422, {});
    } finally {
      clearTimeout(timer);
      busy = false;
    }
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, host, resolve);
  });
  return {
    endpoint: { port: server.address().port, token },
    close() { server.close(); server.closeAllConnections(); }
  };
}

module.exports = { listen, publish, EmptyScreenshotError, BrowserProblem };
