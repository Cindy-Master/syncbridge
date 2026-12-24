'use strict';

const { app, BrowserWindow, Menu, Tray, Notification, ipcMain, nativeImage, screen, session, shell, dialog, clipboard } = require('electron');
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { Backend } = require('./backend');
const { createBrowser } = require('./browser');
const { configureLogin } = require('./login');
const { desktopPort, webLink, localPage, permissionAllowed, readBounds, writeBounds, keptUserData, editMenu, zoomKey, folderDialog, pickedFolder, downloadTarget } = require('./logic');

const testing = process.env.SB_DESKTOP_TEST === '1';
const dev = process.env.SB_DESKTOP_DEV === '1';
const title = '同桥';
// 改名前 Electron 按旧名把页面设置、窗口位置放在「SyncBridge 对话台」目录里。固定用它，升级后这些不丢；
// 测试用 --user-data-dir 指定自己的目录时不管。要在单实例锁之前设好。
const keptData = keptUserData(app.getPath('appData'), app.commandLine.hasSwitch('user-data-dir'));
if (keptData) app.setPath('userData', keptData);
const iconPath = path.join(__dirname, 'syncbridge.ico');
const startFile = path.join(__dirname, 'start.html');
const startUrl = pathToFileURL(startFile).href;
const notices = new Set();
let win, tray, backend, backendReady, origin, logFile, boundsFile, icon, browser;
let hidden = process.argv.includes('--hidden');
let ready = false, quitting = false, stopped = false, hintShown = false;
let view = '';

app.commandLine.appendSwitch('disable-background-networking');
app.commandLine.appendSwitch('disable-component-update');
app.commandLine.appendSwitch('no-proxy-server');
if (process.platform === 'win32') {
  // 其他窗口遮住对话台时，通知逻辑仍应把页面视为可见。
  const disabled = new Set(app.commandLine.getSwitchValue('disable-features').split(',').filter(Boolean));
  disabled.add('CalculateNativeWinOcclusion');
  app.commandLine.removeSwitch('disable-features');
  app.commandLine.appendSwitch('disable-features', [...disabled].join(','));
}
// DNS 规则作用于所有分区。正式运行时由 restrictSession 限制对话台出站。
if (testing) app.commandLine.appendSwitch('host-resolver-rules', 'MAP * ~NOTFOUND, EXCLUDE 127.0.0.1');
if (!dev) {
  app.commandLine.removeSwitch('remote-debugging-port');
  app.commandLine.removeSwitch('remote-debugging-pipe');
}

function log(message) {
  try { fs.appendFileSync(logFile, new Date().toISOString() + ' ' + message + '\n'); }
  catch { console.error(message); }
}

function usable(target) {
  return !!target && !target.isDestroyed() && !!target.webContents &&
    !target.webContents.isDestroyed() && !target.webContents.isCrashed();
}

function focusWindow() {
  if (quitting) return;
  hidden = false;
  if (!tray) return; // 初始化尚未完成，首次创建时会显示。
  if (!usable(win)) createWindow();
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

function selectView(hash) {
  view = hash;
  focusWindow();
  if (!ready || quitting) return;
  if (!localPage(win.webContents.getURL(), origin)) return;
  const url = new URL(win.webContents.getURL());
  if (url.hash === (hash ? '#' + hash : '')) return;
  url.hash = hash;
  win.loadURL(url.href).catch(err => log(err.message));
}

function openDesk() { selectView(''); }

// 窗口在「本机」和「远程控制另一台电脑」之间切。切换本身由页面去做（它知道绑定了没有、连上了没有）。
function toggleRemote() {
  openDesk();
  if (!ready || quitting || !localPage(win.webContents.getURL(), origin)) return;
  win.webContents.send('sb:remote-toggle');
}

function notify(subject, body, onClick) {
  if (!Notification.isSupported()) return;
  const note = new Notification({ title: subject, body, icon });
  notices.add(note);
  const forget = () => notices.delete(note);
  note.once('close', forget);
  note.once('failed', (_event, reason) => { forget(); log(reason); });
  note.once('click', () => { forget(); if (!quitting) onClick(); });
  note.show();
}

function installBridge(login) {
  function handle(channel, action) {
    ipcMain.handle(channel, (event, ...args) => {
      if (quitting || !usable(win) || event.sender !== win.webContents ||
          !event.senderFrame || event.senderFrame !== win.webContents.mainFrame ||
          !localPage(event.senderFrame.url, origin)) throw new Error('拒绝来自其他页面的请求');
      return action(...args);
    });
  }

  handle('sb:auto-get', login.get);
  handle('sb:auto-set', login.set);
  // 系统自带的选择文件夹窗口，挂在主窗口上；里面能新建文件夹。测试时不弹窗，回一个固定的结果。
  handle('sb:pick-folder', async start => {
    const options = folderDialog(start, p => { try { return fs.statSync(p).isDirectory(); } catch { return false; } });
    if (testing && process.env.SB_DESKTOP_TEST_PICK !== undefined)
      return pickedFolder({ canceled: false, filePaths: [process.env.SB_DESKTOP_TEST_PICK] });
    return pickedFolder(await dialog.showOpenDialog(win, options));
  });
  // 远程控制另一台电脑时，页面把那台电脑上的文件取过来交给这里存下（窗口本身不许下载，见 will-download）。
  handle('sb:save-download', async (name, data) => {
    if (!(data instanceof ArrayBuffer) || data.byteLength > 64 * 1024 * 1024) throw new Error('文件太大，没存下来');
    const folder = testing ? path.join(process.env.SB_DESKTOP_LAB, 'downloads') : path.join(app.getPath('downloads'), '同桥');
    await fs.promises.mkdir(folder, { recursive: true });
    const target = downloadTarget(folder, name, fs.existsSync);
    await fs.promises.writeFile(target.file, Buffer.from(data), { flag: 'wx' });
    if (!testing) {
      if (target.open) shell.openPath(target.file).then(problem => { if (problem) shell.showItemInFolder(target.file); });
      else shell.showItemInFolder(target.file);
    }
    return target.file;
  });
  handle('sb:notify', (subject, body, id) => {
    if (win.isFocused() || typeof subject !== 'string' || typeof body !== 'string' ||
        typeof id !== 'string' || !/^[\w-]{1,128}$/.test(id)) return;
    notify(subject.slice(0, 80), body.slice(0, 300), () => {
      focusWindow();
      const target = win;
      const send = () => {
        if (target === win && usable(target) && localPage(target.webContents.getURL(), origin))
          target.webContents.send('sb:thread', id);
      };
      if (ready) send();
      else target.once('desk-ready', send);
    });
  });
  if (testing) {
    handle('sb:test-close', () => win.close());
    handle('sb:test-minimize', () => win.minimize());
    handle('sb:test-minimized', () => win.isMinimized());
    handle('sb:test-restore', () => win.restore());
    handle('sb:test-visible', () => win.isVisible());
    handle('sb:test-open', openDesk);
    handle('sb:test-quit', () => {
      // 先把测试调用的结果交回 CDP，再走与托盘相同的退出路径。
      setTimeout(quit, 250);
      return true;
    });
  }
}

function restrictWindow(contents) {
  const guard = (event, url) => {
    if (!localPage(event.url || url?.url || url, origin)) event.preventDefault();
  };
  contents.on('will-navigate', guard);
  contents.on('will-frame-navigate', guard);
  contents.on('will-redirect', guard);
  contents.setWindowOpenHandler(({ url }) => {
    const link = webLink(url);
    if (link && localPage(contents.getURL(), origin)) shell.openExternal(link).catch(err => log(err.message));
    return { action: 'deny' };
  });
}

function restrictSession(session) {
  const scripts = pathToFileURL(path.join(__dirname, 'start.js')).href;
  session.webRequest.onBeforeRequest((details, done) => {
    const { url, resourceType } = details;
    const splash = resourceType === 'mainFrame' && url.split('?')[0] === startUrl;
    const script = resourceType === 'script' && url === scripts;
    const image = resourceType === 'image' && url.startsWith('data:image/');
    done({ cancel: !(localPage(url, origin) || splash || script || image) });
  });
  session.setPermissionRequestHandler((sender, name, callback, details) => {
    callback(usable(win) && sender === win.webContents && localPage(details.requestingUrl, origin) && permissionAllowed(name, details));
  });
  session.setPermissionCheckHandler((sender, name, url, details) =>
    usable(win) && sender === win.webContents && localPage(url, origin) && permissionAllowed(name, details));
  session.on('will-download', event => event.preventDefault());
}

function remember() {
  if (!win || win.isDestroyed() || win.isMinimized()) return;
  try { writeBounds(boundsFile, win.getNormalBounds()); } catch (err) { log(err.message); }
}

function quit() { app.quit(); }

async function shutdown() {
  remember();
  if (win && !win.isDestroyed()) win.hide();
  browser?.close();
  await backend?.stop();
  tray?.destroy();
  stopped = true;
  app.quit();
}

function setupTray() {
  tray = new Tray(icon);
  tray.setToolTip(title);
  tray.on('click', focusWindow);
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: '打开对话台', click: openDesk },
    { label: '同步设置', click: () => selectView('sync') },
    { label: '切换本机 / 远程', click: toggleRemote },
    { type: 'separator' },
    { label: '退出（停止同步）', click: quit }
  ]));
}

async function start() {
  app.setAppUserModelId(process.execPath);
  Menu.setApplicationMenu(null);
  const data = app.getPath('userData');
  logFile = path.join(data, 'desktop.log');
  boundsFile = path.join(data, 'window.json');
  const port = desktopPort(process.env.SB_DESKTOP_PORT);
  origin = new URL('http://127.0.0.1:' + port).origin;
  const lab = testing ? process.env.SB_DESKTOP_LAB : undefined;
  if (testing && (process.env.SYNCBRIDGE_ISOLATED_LAB !== '1' || !lab || port === 8765 ||
      path.dirname(path.resolve(lab)) !== path.resolve(__dirname, '../testlab'))) {
    throw new Error('测试必须使用独立实验目录和端口。');
  }
  icon = nativeImage.createFromPath(iconPath);
  if (icon.isEmpty()) icon = await app.getFileIcon(process.execPath);
  backend = new Backend(port, lab, log);
  installBridge(configureLogin(app, testing, log));
  restrictSession(session.defaultSession);
  const state = lab ? path.join(lab, 'state') : path.join(process.env.LOCALAPPDATA, 'SyncBridge');
  browser = await createBrowser(state, port, testing, { app, session, BrowserWindow, logError: log });
  if (quitting) { browser.close(); return; }
  setupTray();
  createWindow();
  if (!hidden) focusWindow();
}

function createWindow() {
  const old = win;
  if (old && !old.isDestroyed()) old.destroy();
  ready = false;
  const areas = screen.getAllDisplays().map(display => display.workArea);
  const target = new BrowserWindow({
    ...readBounds(boundsFile, areas), title, icon, show: false, paintWhenInitiallyHidden: false, autoHideMenuBar: true,
    minWidth: 480, minHeight: 320,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      webviewTag: true,
      contextIsolation: true, sandbox: true, nodeIntegration: false, webSecurity: true,
      spellcheck: false, devTools: dev, additionalArguments: testing ? ['--sb-test-bridge'] : []
    }
  });
  win = target;
  if (testing) {
    for (const name of ['show', 'hide', 'focus', 'blur', 'minimize', 'restore']) {
      target.on(name, () => {
        if (target.isDestroyed()) return;
        log(`主窗口 #${target.id} ${name} visible=${target.isVisible()} ` +
          `focused=${target.isFocused()} minimized=${target.isMinimized()}`);
      });
    }
  }
  restrictWindow(target.webContents);
  browser.watch(target.webContents);
  target.webContents.on('before-input-event', (event, input) => {
    const step = zoomKey(input);
    if (step === null) return;
    event.preventDefault();
    const level = target.webContents.getZoomLevel();
    target.webContents.setZoomLevel(step === 0 ? 0 : Math.max(-3, Math.min(4, level + step * 0.5)));
  });
  target.on('page-title-updated', event => event.preventDefault());
  target.on('moved', remember);
  target.on('resized', remember);
  target.once('closed', () => {
    if (win === target) { win = null; ready = false; }
  });
  target.webContents.on('render-process-gone', (_event, details) => {
    if (quitting || win !== target) return;
    log('渲染进程退出，重新打开时将重建窗口。' + details.reason);
    remember();
    win = null;
    ready = false;
    if (!target.isDestroyed()) target.destroy();
  });
  target.on('close', event => {
    if (stopped) return;
    event.preventDefault();
    remember();
    target.hide();
    if (!hintShown && !quitting) {
      hintShown = true;
      notify(title, '已隐藏到系统托盘，同步仍在继续。要退出，请右键点击托盘图标。', focusWindow);
    }
  });
  loadDesk(target).catch(err => failed(err, target));
}

async function loadDesk(target) {
  await target.loadFile(startFile);
  if (quitting || target !== win) return;
  // 重建只替换窗口；启动中共用同一个 Promise，避免丢失后台所有权。
  backendReady ??= backend.start().catch(err => {
    backend.stop().catch(error => log(error.message));
    throw err;
  });
  await backendReady;
  if (quitting || target !== win) return;
  const initialView = view;
  await target.loadURL(origin + '/' + (initialView ? '#' + initialView : ''));
  if (quitting || target !== win) return;
  ready = true;
  target.emit('desk-ready');
  if (view !== initialView) selectView(view);
  if (dev && !testing) win.webContents.openDevTools();
}

async function failed(error, target) {
  if (quitting || (target && (target !== win || !usable(target)))) return;
  log(error.stack || error.message);
  const message = error.message + '\n日志位置：' + logFile;
  if (target) {
    try { await target.loadFile(startFile, { query: { error: message } }); }
    catch { if (target === win && !quitting) dialog.showErrorBox(title, message); }
  } else {
    dialog.showErrorBox(title, message);
    quit();
  }
}

// 去掉了菜单栏，右键也就没有菜单了：主窗口、内置浏览器里都补一个只有编辑项的右键菜单。
app.on('web-contents-created', (_event, contents) => {
  contents.on('context-menu', (_e, params) => {
    const items = editMenu(params).map(item => item.copyLink
      ? { label: item.label, click: () => clipboard.writeText(item.copyLink) } : item);
    if (!items.length) return;
    const owner = BrowserWindow.fromWebContents(contents.hostWebContents || contents) || undefined;
    Menu.buildFromTemplate(items).popup({ window: owner });
  });
});

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', focusWindow);
  // 沙箱页面自行关闭或崩溃时可能直接销毁最后一个窗口，保留托盘和后台。
  app.on('window-all-closed', () => {});
  app.on('before-quit', event => {
    if (stopped) return;
    event.preventDefault();
    if (quitting) return;
    quitting = true;
    shutdown().catch(err => { log(err.message); app.exit(1); });
  });
  app.whenReady().then(start).catch(failed);
}
