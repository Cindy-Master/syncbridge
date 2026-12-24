'use strict';

const fs = require('node:fs');
const path = require('node:path');

function desktopPort(value = '8765') {
  if (!/^[1-9]\d{0,4}$/.test(value) || Number(value) > 65535)
    throw new Error('SB_DESKTOP_PORT 必须是 1 到 65535 之间的端口号');
  return Number(value);
}

function webLink(value) {
  if (typeof value !== 'string' || !/^https?:\/\/[^/\\\s]/i.test(value) ||
      /[\x00-\x1f\\]/.test(value)) return null;
  try {
    const url = new URL(value);
    return url.username || url.password ? null : url.href;
  } catch {
    return null;
  }
}

function localPage(value, origin) {
  const link = webLink(value);
  return link !== null && new URL(link).origin === origin;
}

function permissionAllowed(name, details = {}) {
  if (name === 'notifications') return true;
  // 页面上的「复制」按钮要写剪贴板；只放「写（浏览器会先清洗内容）」，读剪贴板仍不给
  if (name === 'clipboard-sanitized-write') return true;
  if (name !== 'media') return false;
  const types = details.mediaTypes ?? [details.mediaType];
  return Array.isArray(types) && types.length > 0 &&
    types.every(t => t === 'audio' || t === 'video');
}

function findPython(searchPath, isFile = file => fs.statSync(file, { throwIfNoEntry: false })?.isFile()) {
  const dirs = searchPath.split(';').map(s => s.trim().replace(/^"(.*)"$/, '$1'))
    .filter(s => /^[a-z]:[\\/]/i.test(s) && !/[\\/]WindowsApps[\\/]?$/i.test(s));
  for (const exe of ['pythonw.exe', 'python.exe']) {
    for (const dir of dirs) {
      const file = path.win32.join(dir, exe);
      try { if (isFile(file)) return file; } catch { /* 继续查找可访问的目录 */ }
    }
  }
  throw new Error('在 PATH 中找不到 pythonw.exe 或 python.exe，请安装 Python 3.11 或更新版本。');
}

function readBounds(file, areas) {
  try {
    const { x, y, width, height } = JSON.parse(fs.readFileSync(file, 'utf8'));
    if ([x, y, width, height].every(Number.isSafeInteger) && width >= 480 && height >= 320 &&
        areas.some(a => x >= a.x && y >= a.y && x + width <= a.x + a.width &&
                        y + height <= a.y + a.height)) return { x, y, width, height };
  } catch { /* 首次运行或记录损坏 */ }
  return { width: Math.min(1220, areas[0].width), height: Math.min(840, areas[0].height) };
}

function writeBounds(file, { x, y, width, height }) {
  fs.writeFileSync(file + '.tmp', JSON.stringify({ x, y, width, height }));
  fs.renameSync(file + '.tmp', file);
}

// 软件改名「同桥」之前用的数据目录名。不跟着 productName 变，免得升级后丢掉页面设置和窗口位置。
const KEPT_DATA_DIR = 'SyncBridge 对话台';

function keptUserData(appData, overridden) {
  return overridden ? null : path.join(appData, KEPT_DATA_DIR);
}

// 右键菜单：只放编辑类的几项（不带「检查元素」之类）。没选中文字、也不在输入框里时不弹。
// 去掉菜单栏后 Ctrl+= / Ctrl+- / Ctrl+0 缩放也跟着没了，这里认出这几个键。返回 +1 / -1 / 0，别的键返回 null。
function zoomKey(input = {}) {
  if (input.type !== 'keyDown' || !(input.control || input.meta) || input.alt) return null;
  const key = String(input.key || '');
  if (key === '=' || key === '+' || input.code === 'NumpadAdd') return 1;
  if ((key === '-' || input.code === 'NumpadSubtract') && !input.shift) return -1;
  if ((key === '0' || input.code === 'Numpad0') && !input.shift) return 0;
  return null;
}

function editMenu(params = {}) {
  const flags = params.editFlags || {};
  const items = [];
  if (params.isEditable) {
    items.push({ role: 'cut', label: '剪切', enabled: !!flags.canCut },
      { role: 'copy', label: '复制', enabled: !!flags.canCopy },
      { role: 'paste', label: '粘贴', enabled: !!flags.canPaste },
      { type: 'separator' }, { role: 'selectAll', label: '全选' });
  } else if (params.selectionText && params.selectionText.trim()) {
    items.push({ role: 'copy', label: '复制' });
  }
  const link = webLink(params.linkURL);
  if (link) {
    if (items.length) items.push({ type: 'separator' });
    items.push({ copyLink: link, label: '复制链接地址' });
  }
  return items;
}

// 选项目文件夹：和 Antigravity 的「Open workspace」一样用系统自带的选择文件夹窗口，
// 能在里面新建文件夹（createDirectory 在 macOS 上才要写明，Windows 的窗口本来就有这个按钮）。
// 页面传来的起始位置只在是本机已有的文件夹时才用。
function folderDialog(start, isDir) {
  const options = { title: '选择项目文件夹', properties: ['openDirectory', 'createDirectory'] };
  if (typeof start === 'string' && start.length <= 1024 && !start.includes('\0') &&
      path.win32.isAbsolute(start) && !/^[\\/]{2}/.test(start) && isDir(start)) options.defaultPath = start;
  return options;
}

function pickedFolder(result) {
  const picked = result && !result.canceled && Array.isArray(result.filePaths) ? result.filePaths[0] : '';
  return typeof picked === 'string' && !picked.includes('\0') && path.win32.isAbsolute(picked) ? picked : '';
}

// 远程时从另一台电脑取过来的文件：存进「下载\同桥」。名字只留文件名本身，Windows 不认的字符和保留名都换掉；重名就加 (2)、(3)…
// 存好以后：文档、图片、网页这些直接用默认程序打开；别的（程序、脚本、压缩包）只在文件夹里标出来，不替用户运行。
const OPENS_AFTER_DOWNLOAD = new Set(['.txt', '.md', '.log', '.csv', '.json', '.pdf', '.html', '.htm', '.png', '.jpg', '.jpeg', '.gif', '.webp',
  '.svg', '.bmp', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.mp3', '.wav', '.mp4', '.mov', '.webm']);
function downloadTarget(folder, name, exists) {
  let base = typeof name === 'string' ? name.split(/[\\/]/).pop() : '';
  base = base.replace(/[\x00-\x1f<>:"|?*]/g, '_').replace(/[. ]+$/, '').slice(0, 120);
  if (!base || /^(con|prn|aux|nul|com\d|lpt\d)(\.|$)/i.test(base)) base = '文件' + (base ? '-' + base : '');
  const ext = path.win32.extname(base), stem = base.slice(0, base.length - ext.length);
  let file = path.win32.join(folder, base);
  for (let n = 2; exists(file) && n < 1000; n++) file = path.win32.join(folder, `${stem} (${n})${ext}`);
  return { file, open: OPENS_AFTER_DOWNLOAD.has(ext.toLowerCase()) };
}

module.exports = { desktopPort, webLink, localPage, permissionAllowed, findPython, readBounds, writeBounds, keptUserData, editMenu, zoomKey, folderDialog, pickedFolder, downloadTarget };
