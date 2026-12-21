'use strict';

const { spawn } = require('node:child_process');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { createInterface } = require('node:readline');
const { setTimeout: sleep } = require('node:timers/promises');
const { findPython } = require('./logic');

const root = path.dirname(__dirname);

// 固定回环地址，不走代理、不跟随重定向，超时覆盖整个响应。
function request(port, route, timeout, token) {
  return new Promise((resolve, reject) => {
    const req = http.request({
      host: '127.0.0.1', port, path: route, agent: false,
      method: token ? 'POST' : 'GET',
      headers: token ? { 'X-SB-Token': token, 'Content-Type': 'application/json' } : {}
    }, res => {
      if (res.statusCode !== 200) {
        req.destroy(new Error('本机服务返回 HTTP ' + res.statusCode));
        return;
      }
      let body = '';
      res.setEncoding('utf8');
      res.on('error', reject);
      res.on('data', chunk => {
        body += chunk;
        if (body.length > 2_000_000) req.destroy(new Error('本机服务响应过大'));
      });
      res.once('end', () => resolve(body));
    });
    const timer = setTimeout(() => req.destroy(Object.assign(new Error('本机服务响应超时'), { code: 'ETIMEDOUT' })), timeout);
    req.once('error', reject);
    req.once('close', () => clearTimeout(timer));
    req.end(token ? '{}' : undefined);
  });
}

async function identify(port, deadline) {
  const remaining = () => Math.max(1, Math.min(1500, deadline - Date.now()));
  const ping = await request(port, '/api/ping', remaining());
  if (JSON.parse(ping)?.app !== 'syncbridge') throw new Error('端口被其他程序占用');
  const html = await request(port, '/', remaining());
  const token = /const TOKEN = "([A-Za-z0-9_-]+)"/.exec(html)?.[1];
  if (!token) throw new Error('未找到 SyncBridge 首页口令');
  return token;
}

class Backend {
  constructor(port, lab, log) {
    this.port = port;
    this.lab = lab;
    this.log = log;
  }

  launch() {
    if (!fs.existsSync(path.join(root, 'bin', 'syncthing.exe')))
      throw new Error('缺少 bin\\syncthing.exe，请补齐同步引擎后再启动。');
    const args = [path.join(root, 'syncbridge.py'), '--no-browser', '--port', String(this.port)];
    if (this.lab) args.push('--home', path.join(this.lab, 'home'), '--state', path.join(this.lab, 'state'));
    const child = spawn(findPython(process.env.PATH || ''), args, {
      cwd: root, windowsHide: true, stdio: 'pipe',
      env: { ...process.env, PYTHONIOENCODING: 'utf-8', SB_DESKTOP_CHILD: '1' }
    });
    this.child = child;
    this.closed = new Promise(resolve => child.once('close', code => {
      this.ended = true;
      this.log('后台已退出，退出码 ' + code);
      resolve(code);
    }));
    child.on('error', err => this.log(err.message));
    child.stdin.on('error', err => this.log(err.message));
    createInterface({ input: child.stdout }).on('line', line => {
      if (line.startsWith('SB_OWNER ')) this.owner = line.slice(9);
      else this.log(line);
    });
    child.stderr.setEncoding('utf8').on('data', this.log);
  }

  async start() {
    const deadline = Date.now() + 60000;
    try {
      await identify(this.port, deadline);
      return; // 已有后台始终由原启动者管理。
    } catch (err) {
      if (err.code !== 'ECONNREFUSED') throw new Error('无法确认本机端口上的服务。' + err.message);
    }
    if (this.stopping) return;
    this.launch();
    while (!this.stopping && Date.now() < deadline) {
      if (this.ended) throw new Error('后台在启动过程中退出。');
      if (this.owner) {
        try {
          const token = await identify(this.port, deadline);
          if (createHash('sha256').update(token).digest('hex') !== this.owner)
            throw new Error('端口上的服务与启动的后台不匹配。');
          this.token = token;
          return;
        } catch (err) {
          if (err.code !== 'ECONNREFUSED' && err.code !== 'ETIMEDOUT') throw err;
        }
      }
      await sleep(Math.min(150, deadline - Date.now()));
    }
    if (!this.stopping) throw new Error('等待后台就绪超过 60 秒。');
  }

  async stop() {
    this.stopping = true;
    if (!this.child || this.ended) return;
    if (this.token) {
      try {
        await request(this.port, '/api/quit', 5000, this.token);
        this.log('后台已接受退出请求');
      } catch (err) {
        this.log('退出请求失败，改用父进程管道。' + err.message);
      }
    }
    this.child.stdin.end();
    // 启动中退出、HTTP 失败时也由 Python 调用 app.stop()，给同步引擎留出收尾时间。
    const timer = setTimeout(() => this.log('后台仍在收尾，请检查同步引擎日志。'), 60000);
    try { await this.closed; } finally { clearTimeout(timer); }
  }
}

module.exports = { Backend };
