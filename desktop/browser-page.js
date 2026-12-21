// 两个驱动都只在目标主框架的隔离世界调用此函数。参数走 CDP 值传递。
(function browserPage(input) {
  'use strict';
  let { op, selector, text, key, x, y } = input;
  const visibleText = () => document.body?.checkVisibility({ visibilityProperty: true })
    ? document.body.innerText : '';
  switch (op) {
    case 'ready': return document.readyState !== 'loading';
    case 'get_text': return visibleText().slice(0, 20000).toWellFormed();
    case 'wait_for':
      if (selector) return !!document.querySelector(selector)?.checkVisibility({ visibilityProperty: true });
      return visibleText().includes(text);
    case 'click': {
      if (selector) {
        const el = document.querySelector(selector);
        if (!el) return null;
        el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
        const box = el.getBoundingClientRect();
        x = box.left + box.width / 2;
        y = box.top + box.height / 2;
        if (!el.contains(document.elementFromPoint(x, y))) return null;
      }
      if (!(x >= 0 && x < innerWidth && y >= 0 && y < innerHeight)) return null;
      return { x, y, button: 'left', clickCount: 1 };
    }
    case 'type': {
      const el = document.querySelector(selector);
      if (!el || el.disabled || el.readOnly) return false;
      if (el.matches('textarea') || (el.matches('input') &&
          ['text', 'url', 'tel', 'search', 'email', 'password', 'number'].includes(el.type))) {
        el.focus();
        el.select();
      } else if (el.isContentEditable) {
        el.focus();
        getSelection().selectAllChildren(el);
      } else return false;
      return document.activeElement === el;
    }
    case 'press': {
      if (input.topLevelOnly && document.activeElement?.matches('iframe,frame')) return null;
      const named = { Enter: 13, Tab: 9, Escape: 27, Backspace: 8, Delete: 46,
        Home: 36, End: 35, ArrowLeft: 37, ArrowUp: 38, ArrowRight: 39, ArrowDown: 40,
        PageUp: 33, PageDown: 34, Space: 32 };
      if (key === ' ') key = 'Space';
      if (Object.hasOwn(named, key)) return {
        key: key === 'Space' ? ' ' : key, code: key, windowsVirtualKeyCode: named[key],
        text: key === 'Enter' ? '\r' : key === 'Space' ? ' ' : ''
      };
      if (typeof key !== 'string' || [...key].length !== 1 || /[\x00-\x1f]/.test(key)) return null;
      const code = /^[A-Za-z]$/.test(key) ? 'Key' + key.toUpperCase() : /^\d$/.test(key) ? 'Digit' + key : '';
      return { key, text: key, code, windowsVirtualKeyCode: code ? key.toUpperCase().charCodeAt(0) : 0 };
    }
  }
  return null;
})
