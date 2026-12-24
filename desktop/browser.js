'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { setTimeout: sleep } = require('node:timers/promises');
const { webLink } = require('./logic');
const { listen, publish, EmptyScreenshotError, BrowserProblem } = require('./browser-control');

const partition = 'persist:sb-browser';
const pageFunction = fs.readFileSync(path.join(__dirname, 'browser-page.js'), 'utf8');
const hostFile = path.join(__dirname, 'browser.html');

function allowed(url, blocked = [], testing = false) {
  if (url === 'about:blank') return true;
  const link = webLink(url);
  if (!link) return false;
  const u = new URL(link);
  return (!testing || u.hostname === '127.0.0.1') &&
    !blocked.includes(Number(u.port || (u.protocol === 'https:' ? 443 : 80)));
}

function harden(prefs, params, accept = allowed) {
  // 只保留 Electron 创建 guest 时传入的内部标识，不透传网页指定的 webpreferences。
  for (const key of Object.keys(prefs)) {
    if (!['guestInstanceId', 'embedder', 'type', 'show'].includes(key)) delete prefs[key];
  }
  Object.assign(prefs, {
    partition, sandbox: true, webSecurity: true, contextIsolation: true,
    nodeIntegration: false, nodeIntegrationInSubFrames: false, nodeIntegrationInWorker: false,
    webviewTag: false, allowRunningInsecureContent: false, plugins: false,
    disableDialogs: true, disableHtmlFullscreenWindowResize: true, spellcheck: false,
    devTools: false, backgroundThrottling: false
  });
  for (const key of ['preload', 'webpreferences', 'nodeintegration', 'disablewebsecurity',
    'nodeintegrationinsubframes', 'httpreferrer', 'useragent']) delete params[key];
  params.partition = partition;
  // 让 window.open 到达主进程，下面的窗口处理器始终返回 deny。
  params.allowpopups = true;
  return accept(params.src);
}

function restrictGuestSession(ses, accept) {
  ses.setPermissionCheckHandler(() => false);
  ses.setPermissionRequestHandler((_wc, _name, answer) => answer(false));
  ses.setDevicePermissionHandler(() => false);
  ses.setDisplayMediaRequestHandler((_request, answer) => answer({}));
  ses.on('will-download', e => e.preventDefault());
  ses.webRequest.onBeforeRequest(({ url, resourceType }, done) => {
    const frame = resourceType === 'mainFrame' || resourceType === 'subFrame';
    const permitted = frame ? accept(url) :
      /^(data|blob):/.test(url) || accept(url.replace(/^ws(s?):/, 'http$1:'));
    done({ cancel: !permitted });
  });
}

function audit(file, op, url) {
  const u = webLink(url) && new URL(url);
  fs.appendFileSync(file, JSON.stringify({ time: new Date().toISOString(), op,
    url: u ? u.origin + u.pathname : url === 'about:blank' ? url : '[blocked]' }) + '\n');
}

// 直接截取 guest 的可见区域，隐藏窗口无需等待 CDP 的下一帧。
async function screenshot(wc, signal) {
  let image = await wc.capturePage(undefined, { stayHidden: true });
  signal.throwIfAborted();
  if (image.isEmpty()) throw new EmptyScreenshotError();
  if (image.getSize().width > 1600) {
    image = image.resize({ width: 1600 });
    if (image.isEmpty()) throw new EmptyScreenshotError();
  }
  const png = image.toPNG();
  if (!png.length) throw new EmptyScreenshotError();
  return png.toString('base64');
}

async function perform(wc, input, accept, signal, inBackground) {
  const { op, selector, text, x, y } = input;
  const check = value => { if (!value) throw new Error('浏览器请求被拒绝'); };
  const nonempty = s => typeof s === 'string' && s.length > 0;
  signal.throwIfAborted();
  const debug = wc.debugger;
  const checkGuest = () => {
    signal.throwIfAborted();
    check(!wc.isDestroyed() && accept(wc.getURL() || 'about:blank'));
  };
  const send = (method, params = {}) => {
    checkGuest();
    return debug.sendCommand(method, params);
  };
  if (!debug.isAttached()) {
    debug.attach('1.3');
    await send('Page.enable');
    await send('Page.setInterceptFileChooserDialog', { enabled: true });
  }
  const frame = async () => (await send('Page.getFrameTree')).frameTree.frame;
  async function page(args) {
    const { executionContextId } = await send('Page.createIsolatedWorld', {
      frameId: (await frame()).id, worldName: 'sb-browser'
    });
    const result = await send('Runtime.callFunctionOn', {
      executionContextId, functionDeclaration: pageFunction,
      arguments: [{ value: args }], returnByValue: true
    });
    check(!result.exceptionDetails);
    const value = result.result.value;
    if (value?.error) throw new BrowserProblem(value.error);
    return value;
  }
  const pause = () => sleep(100, undefined, { signal });
  switch (op) {
    case 'navigate': {
      check(accept(input.url));
      const nav = await send('Page.navigate', { url: input.url });
      if (nav.isDownload) throw new BrowserProblem('这个网址是下载文件，浏览器工具不下载');
      if (nav.errorText) throw new BrowserProblem('网页打不开：' +
        (/^net::[A-Z_]+$/.test(nav.errorText) ? nav.errorText : '未知原因'));
      while (nav.loaderId && (await frame()).loaderId !== nav.loaderId) await pause();
      while (!await page({ op: 'ready' })) await pause();
      return wc.getURL();
    }
    case 'current_url': return wc.getURL();
    case 'get_text': return page({ op, offset: input.offset });
    case 'snapshot': return page({ op });
    case 'scroll': return page({ op, selector, direction: input.direction });
    case 'back': {
      const { currentIndex, entries } = await send('Page.getNavigationHistory');
      const entry = entries[currentIndex - 1];
      if (!entry || entry.url === 'about:blank') throw new BrowserProblem('没有上一页');
      check(accept(entry.url));
      await send('Page.navigateToHistoryEntry', { entryId: entry.id });
      while ((await send('Page.getNavigationHistory')).currentIndex !== currentIndex - 1) await pause();
      while (!await page({ op: 'ready' })) await pause();
      return wc.getURL();
    }
    case 'wait_for':
      check(nonempty(selector) !== nonempty(text));
      while (!await page({ op, selector, text })) await pause();
      return true;
  }

  // 模拟焦点只影响页面感知。输入直接投给已核验的 guest，避免跟随宿主窗口的焦点。
  const emulate = inBackground || !wc.focusedFrame || !wc.isFocused();
  if (emulate) await send('Emulation.setFocusEmulationEnabled', { enabled: true });
  try {
    if (op === 'click') {
      check(nonempty(selector) || (Number.isFinite(x) && Number.isFinite(y)));
      const pos = await page({ op, selector, x, y });
      check(pos);
      checkGuest();
      const point = { x: Math.floor(pos.x), y: Math.floor(pos.y), button: 'left', clickCount: 1 };
      wc.sendInputEvent({ type: 'mouseDown', ...point });
      wc.sendInputEvent({ type: 'mouseUp', ...point });
    } else if (op === 'type') {
      check(typeof text === 'string');
      await page({ op, selector });
      checkGuest();
      await wc.insertText(text);
      await sleep(50, undefined, { signal });
      return await page({ op: 'typed', selector, text });
    } else if (op === 'press') {
      const key = await page({ op, key: input.key, topLevelOnly: true });
      check(key);
      checkGuest();
      const keyCode = key.key === ' ' ? 'Space' : key.key.replace(/^Arrow/, '');
      // Electron 的 rawKeyDown 负责 keydown，单独的 char 触发默认编辑或表单提交。
      wc.sendInputEvent({ type: 'rawKeyDown', keyCode, modifiers: key.modifiers });
      if (key.text) wc.sendInputEvent({ type: 'char', keyCode: key.text, modifiers: key.modifiers });
      wc.sendInputEvent({ type: 'keyUp', keyCode, modifiers: key.modifiers });
    } else throw new Error('未知浏览器操作');
    return true;
  } finally {
    // 可见标签交还真实焦点。超时后调试器已卸载，绝不重放输入。
    if (emulate && !inBackground && !signal.aborted && !wc.isDestroyed() && debug.isAttached())
      await send('Emulation.setFocusEmulationEnabled', { enabled: false });
  }
}

async function createBrowser(state, deskPort, testing, { app, session, BrowserWindow, logError } = require('electron')) {
  const ses = session.fromPartition(partition);
  const blocked = [deskPort, Number(app.commandLine.getSwitchValue('remote-debugging-port'))];
  const accept = url => allowed(url, blocked, testing);
  restrictGuestSession(ses, accept);
  const log = path.join(state, 'browser.log');
  let guest, hidden, pending, last, stopped = false;

  // 创建和 did-attach 之间也不许创建新窗口。
  const denyPopup = (_event, wc) => {
    if (wc.getType() === 'webview') wc.setWindowOpenHandler(() => ({ action: 'deny' }));
  };
  app.on('web-contents-created', denyPopup);

  function closeHidden() {
    if (hidden && !hidden.isDestroyed()) hidden.destroy();
    hidden = null;
  }

  function watch(host, fallback = false) {
    host.on('will-attach-webview', (e, prefs, params) => {
      if (!harden(prefs, params, accept) || stopped || (guest && !hidden)) e.preventDefault();
    });
    host.on('did-attach-webview', (_event, wc) => {
      if (stopped || wc.getType() !== 'webview' || wc.session !== ses || wc.hostWebContents !== host ||
          (guest && (!hidden || fallback))) {
        wc.close();
        return;
      }
      if (!fallback) closeHidden();
      guest = wc;
      const remember = (_e, url) => { if (wc === guest && webLink(url) && accept(url)) last = url; };
      wc.on('did-navigate', remember);
      wc.on('did-navigate-in-page', (e, url, main) => { if (main) remember(e, url); });
      const forget = () => { if (guest === wc) guest = null; };
      wc.once('destroyed', forget);
      wc.once('render-process-gone', forget);
      wc.setWindowOpenHandler(({ url, postBody }) => {
        if (!postBody && accept(url)) setImmediate(() => {
          if (!wc.isDestroyed()) wc.loadURL(url).catch(() => {});
        });
        return { action: 'deny' };
      });
      const guard = (e, url) => {
        if (!accept(e.url || url?.url || url)) e.preventDefault();
      };
      for (const name of ['will-navigate', 'will-frame-navigate', 'will-redirect']) wc.on(name, guard);
      wc.on('will-prevent-unload', e => e.preventDefault());
      wc.on('will-attach-webview', e => e.preventDefault());
      if (fallback) wc.setAudioMuted(true);
      // 右栏打开「浏览器」会换成一个新的空白页，后台那页也可能被关掉重开：接着打开刚才的网址。
      wc.once('dom-ready', async () => {
        if (wc !== guest) return;
        const ready = pending;
        if (last && wc.getURL() === 'about:blank') await wc.loadURL(last).catch(() => {});
        ready?.(wc);
      });
    });
  }

  // 隐藏窗口只承载本地静态宿主页。调试器只能从 did-attach-webview 获得目标。
  async function target(signal) {
    if (guest && !guest.isDestroyed() && !guest.isCrashed()) return guest;
    closeHidden();
    // guest 用自己的输入通道。宿主永远不参与 Windows 的前台窗口切换。
    hidden = new BrowserWindow({ show: false, focusable: false, width: 1280, height: 900, skipTaskbar: true,
      webPreferences: { partition: 'sb-browser-host', sandbox: true, webSecurity: true,
        contextIsolation: true, nodeIntegration: false, webviewTag: true, backgroundThrottling: false } });
    const host = hidden.webContents;
    host.session.webRequest.onBeforeRequest(({ url }, done) =>
      done({ cancel: url !== pathToFileURL(hostFile).href }));
    host.on('will-navigate', e => e.preventDefault());
    host.setWindowOpenHandler(() => ({ action: 'deny' }));
    watch(host, true);
    try {
      return await new Promise((resolve, reject) => {
        pending = resolve;
        signal.addEventListener('abort', () => reject(signal.reason), { once: true });
        hidden.loadFile(hostFile).catch(reject);
      });
    } catch (error) {
      closeHidden();
      throw error;
    } finally { pending = null; }
  }

  const control = await listen(async (input, signal) => {
    audit(log, input.op, input.op === 'navigate' ? input.url : guest?.getURL() || 'about:blank');
    if (input.op === 'navigate' && !accept(input.url)) throw new Error('网址被拒绝');
    const wc = await target(signal);
    if (stopped || wc !== guest || wc.session !== ses) throw new Error('浏览器已关闭');
    if (input.op === 'screenshot') {
      signal.throwIfAborted();
      if (wc.isDestroyed() || !accept(wc.getURL() || 'about:blank')) throw new Error('拒绝截取该页面');
      return screenshot(wc, signal);
    }
    const stop = () => {
      if (!wc.isDestroyed() && wc === guest) {
        wc.stop();
        if (wc.debugger.isAttached()) wc.debugger.detach();
      }
    };
    signal.addEventListener('abort', stop, { once: true });
    try { return await perform(wc, input, accept, signal, !!hidden); }
    finally { signal.removeEventListener('abort', stop); }
  }, logError);
  blocked.push(control.endpoint.port);
  let cleanup;
  try { cleanup = publish(state, deskPort, control.endpoint); }
  catch (error) { control.close(); throw error; }
  return {
    watch,
    close() {
      stopped = true;
      app.off('web-contents-created', denyPopup);
      control.close();
      closeHidden();
      cleanup();
    }
  };
}

module.exports = { createBrowser, harden, allowed, restrictGuestSession };
