// 两个驱动都只在目标主框架的隔离世界调用此函数。参数走 CDP 值传递。
(function browserPage(input) {
  'use strict';
  let { op, selector, text, key, x, y } = input;
  // 失败一律返回 { error }，文字写死在这里，不带网页内容。
  const fail = error => ({ error });
  const find = s => {
    try { return document.querySelector(s); } catch { return undefined; }
  };
  const missing = el => fail(el === undefined ? 'CSS 选择器写法不对' :
    '找不到这个元素，先用 browser_snapshot 看看页面上有哪些');
  const visible = el => el.checkVisibility({ visibilityProperty: true });
  // 代码编辑器把真正的内容画在别处，输入框只是个收按键的替身，读它的值没有意义。
  const codeEditor = el => el?.closest('.monaco-editor,.cm-editor,.CodeMirror,.ace_editor');
  const visibleText = () => document.body?.checkVisibility({ visibilityProperty: true })
    ? document.body.innerText : '';
  switch (op) {
    case 'ready': return document.readyState !== 'loading';
    case 'get_text': {
      const all = visibleText(), from = input.offset || 0;
      return { text: all.slice(from, from + 20000).toWellFormed(), total: all.length };
    }
    case 'snapshot': {
      const unique = s => document.querySelectorAll(s).length === 1;
      const locate = el => {
        const parts = [];
        for (let e = el; e && e !== document.documentElement; e = e.parentElement) {
          if (e.id && unique('#' + CSS.escape(e.id))) { parts.unshift('#' + CSS.escape(e.id)); break; }
          const same = e.parentElement ? [...e.parentElement.children].filter(c => c.localName === e.localName) : [e];
          parts.unshift(CSS.escape(e.localName) + (same.length > 1 ? `:nth-of-type(${same.indexOf(e) + 1})` : ''));
          if (unique(parts.join(' > '))) break;
        }
        return parts.join(' > ');
      };
      const rows = [];
      let more = 0;
      for (const el of document.querySelectorAll('a[href],button,input,textarea,select,summary,[role=button],' +
          '[role=link],[role=tab],[role=menuitem],[role=checkbox],[role=switch],[role=option],[contenteditable=""],[contenteditable=true]')) {
        if (el.type === 'hidden' || !visible(el)) continue;
        if (rows.length >= 150) { more++; continue; }
        const box = el.getBoundingClientRect();
        // 输入框里已有的内容不列出来，免得把密码之类带走。
        const button = ['button', 'submit', 'reset'].includes(el.type) && el.localName === 'input';
        const name = (el.getAttribute('aria-label') || el.labels?.[0]?.innerText || (button && el.value) ||
          (el.matches('input,textarea,select,[contenteditable]') ? '' : el.innerText) || el.placeholder ||
          el.title || el.name || '').replace(/\s+/g, ' ').trim().slice(0, 80);
        const kind = el.getAttribute('role') || (el.localName === 'input' ? 'input:' + el.type : el.localName);
        const state = [el.disabled && '不可用', el.checked && '已勾选',
          (box.bottom < 0 || box.top > innerHeight) && '在屏幕外'].filter(Boolean);
        rows.push(`[${kind}] ${name || '（没有名字）'}${state.length ? '（' + state.join('、') + '）' : ''} → ${locate(el)}`);
      }
      return (rows.join('\n') + (more ? `\n……还有 ${more} 个没列出` : '')).toWellFormed();
    }
    case 'scroll': {
      let el = selector ? find(selector) : null;
      if (selector && !el) return missing(el);
      const root = document.scrollingElement || document.documentElement;
      const scrollable = e => e.scrollHeight > e.clientHeight + 1 &&
        (e === root || /auto|scroll|overlay/.test(getComputedStyle(e).overflowY));
      while (el && !scrollable(el)) el = el.parentElement;
      // 不少网页整页不滚，只滚中间那一块：没指定时从屏幕正中往外找。
      if (!el && !scrollable(root)) {
        el = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
        while (el && !scrollable(el)) el = el.parentElement;
      }
      el ||= root;
      const page = el.clientHeight * 0.85, end = el.scrollHeight - el.clientHeight;
      const top = { up: el.scrollTop - page, down: el.scrollTop + page, top: 0, bottom: end }[input.direction];
      if (top === undefined) return fail('direction 只能是 up、down、top、bottom');
      el.scrollTo({ top, behavior: 'instant' });
      return { at: Math.round(el.scrollTop), end: Math.max(0, Math.round(end)) };
    }
    case 'wait_for':
      if (selector) {
        const el = find(selector);
        return el === undefined ? missing(el) : !!el && visible(el);
      }
      return visibleText().includes(text);
    case 'click': {
      if (selector) {
        const el = find(selector);
        if (!el) return missing(el);
        if (!visible(el)) return fail('这个元素看不见，点不了');
        el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
        const box = el.getBoundingClientRect();
        x = box.left + box.width / 2;
        y = box.top + box.height / 2;
        if (!el.contains(document.elementFromPoint(x, y)))
          return fail('这个元素被别的东西挡住了（可能有弹窗），先截图看看');
      }
      if (!(x >= 0 && x < innerWidth && y >= 0 && y < innerHeight))
        return fail(`坐标超出可见区域，现在是 ${innerWidth}×${innerHeight}`);
      return { x, y, button: 'left', clickCount: 1 };
    }
    case 'type': {
      // 不给选择器就填到当前光标处，代码编辑器只能这样填。
      if (!selector) {
        const el = document.activeElement;
        return el && el !== document.body ? {} : fail('现在没有光标，先点一下要填的地方，或给出 selector');
      }
      const el = find(selector);
      if (!el) return missing(el);
      if (codeEditor(el))
        return fail('这是代码编辑器：先用 browser_click 点进去，要整篇替换再按 Control+A，然后用 browser_type 只给 text');
      if (el.disabled || el.readOnly) return fail('这个输入框不可用或只读');
      if (!visible(el)) return fail('这个输入框看不见，网页可能用别的控件代替了它，先截图看看');
      if (el.matches('textarea') || (el.matches('input') &&
          ['text', 'url', 'tel', 'search', 'email', 'password', 'number'].includes(el.type))) {
        el.focus();
        el.select();
      } else if (el.isContentEditable) {
        el.focus();
        getSelection().selectAllChildren(el);
      } else return fail('这个元素不能填文字');
      return document.activeElement === el ? {} : fail('光标进不去这个输入框');
    }
    case 'typed': {
      // 只回对没对上，不回内容。
      const el = document.activeElement;
      if (!el || codeEditor(el)) return 'unknown';
      const got = 'value' in el ? el.value : el.isContentEditable ? el.innerText : null;
      if (typeof got !== 'string') return 'unknown';
      const plain = s => s.replace(/\s+/g, '');
      return (selector ? plain(got) === plain(text) : plain(got).includes(plain(text))) ? 'same' : 'different';
    }
    case 'press': {
      if (input.topLevelOnly && document.activeElement?.matches('iframe,frame'))
        return fail('光标在内嵌网页里，按键送不进去');
      const parts = typeof key === 'string' && key.length > 1 && !/^\s+$/.test(key) ? key.split('+') : [key];
      if (parts.length > 1 && parts.at(-1) === '') parts.splice(-2, 2, '+');   // Control++
      key = parts.pop();
      const aliases = { control: 'control', ctrl: 'control', shift: 'shift', alt: 'alt' };
      const modifiers = [...new Set(parts.map(p => aliases[p.trim().toLowerCase()]))];
      if (modifiers.includes(undefined)) return fail('组合键只支持 Control、Shift、Alt，例如 Control+A');
      if (modifiers.includes('control') && /^[cvx]$/i.test(key))
        return fail('不能用复制、剪切、粘贴：剪贴板是用户的。要填文字请用 browser_type');
      const combo = modifiers.includes('control') || modifiers.includes('alt');
      const named = { Enter: 13, Tab: 9, Escape: 27, Backspace: 8, Delete: 46,
        Home: 36, End: 35, ArrowLeft: 37, ArrowUp: 38, ArrowRight: 39, ArrowDown: 40,
        PageUp: 33, PageDown: 34, Space: 32 };
      for (let i = 1; i <= 12; i++) named['F' + i] = 111 + i;
      if (key === ' ') key = 'Space';
      if (Object.hasOwn(named, key)) return {
        key: key === 'Space' ? ' ' : key, code: key, windowsVirtualKeyCode: named[key], modifiers,
        text: combo ? '' : key === 'Enter' ? '\r' : key === 'Space' ? ' ' : ''
      };
      if (typeof key !== 'string' || [...key].length !== 1 || /[\x00-\x1f]/.test(key))
        return fail('不认识这个键：可以用单个字符、Enter、Tab、Escape、方向键、F1 到 F12，或 Control+A 这样的组合');
      if (modifiers.includes('shift') && /^[a-z]$/.test(key)) key = key.toUpperCase();
      const code = /^[A-Za-z]$/.test(key) ? 'Key' + key.toUpperCase() : /^\d$/.test(key) ? 'Digit' + key : '';
      return { key, text: combo ? '' : key, code, modifiers, windowsVirtualKeyCode: code ? key.toUpperCase().charCodeAt(0) : 0 };
    }
  }
  return null;
})
