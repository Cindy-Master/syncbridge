'use strict';

const fs = require('node:fs');
const path = require('node:path').win32;

const name = 'SyncBridgeDesktop';

function loginCommand(env) {
  const launcher = path.join(env.LOCALAPPDATA, 'SyncBridge-app', '启动 SyncBridge.cmd');
  return {
    name,
    path: path.join(env.SystemRoot, 'System32', 'cmd.exe'),
    // Electron 44 会给带空格的参数加引号。call 使 /c 后的命令不以引号开头。
    args: ['/d', '/v:off', '/c', 'call', launcher, '--hidden']
  };
}

function configureLogin(app, testing, log, env = process.env, directory = __dirname, exe = process.execPath) {
  const command = loginCommand(env);
  const launcher = command.args[4];
  // openAtLogin 固定按 AppUserModelID 读取；自定义名称要在指定程序的 launchItems 里查。
  const enabled = program => app.getLoginItemSettings({ path: program }).launchItems.some(
    item => item.scope === 'user' && item.name === name && item.enabled
  );
  const get = () => enabled(command.path);
  const set = on => {
    if (testing || typeof on !== 'boolean') throw new Error('不允许更改开机启动项');
    if (on && !fs.existsSync(launcher)) throw new Error('请先安装 SyncBridge 桌面程序');
    app.setLoginItemSettings({ ...command, openAtLogin: on });
    return get();
  };

  // 只在安装目录内迁移旧版已启用的同名项，绝不替用户打开已关闭的开关。
  const version = path.dirname(directory);
  if (!testing && /^[a-f0-9]{4,64}$/i.test(path.basename(version)) &&
      path.dirname(version).toLowerCase() === path.dirname(launcher).toLowerCase()) {
    try {
      if (enabled(exe) && !get()) log(set(true) ? '已迁移旧版登录启动项' : '登录启动项迁移未生效');
    } catch (err) { log(err.message); }
  }
  return { get, set };
}

module.exports = { loginCommand, configureLogin };
