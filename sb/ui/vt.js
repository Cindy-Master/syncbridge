// Classic script: new SyncBridgeVT.TerminalView(container, new SyncBridgeVT.Terminal(80, 24)).
// Call view.write(chunk) / view.resize(cols, rows), or batch model writes then view.render().
// Input is opt-in: send terminal.encodeKey(event) / encodePaste(text) through the host.
(function () {
  'use strict';

  const ESC = '\x1b';
  const CSI = ESC + '[';
  const HISTORY = 5000;
  const clamp = (n, min, max) => Math.min(max, Math.max(min, n));
  const normal = { fg: null, bg: null, bold: false, italic: false, underline: false, inverse: false };
  // Colors are null (theme default), 0..255 (palette) or an RGB string.
  // Cells are replaced, never mutated, so runs of blanks can share a cell.
  const blank = bg => ({ ...normal, bg, char: ' ', width: 1 });
  const line = (cols, bg = null) => Object.assign(Array(cols).fill(blank(bg)), { revision: 0 });

  function screen(cols, rows) {
    return {
      lines: Array.from({ length: rows }, () => line(cols)),
      x: 0, y: 0, top: 0, bottom: rows - 1, pending: false,
      style: normal, saved: null
    };
  }

  // A wide glyph owns a leading cell and a zero-width continuation. Break
  // both halves if an edit boundary would leave one behind.
  function splitWide(row, at, space) {
    if (row[at]?.width === 0) row[at - 1] = row[at] = space;
  }

  function erase(row, start, end, space) {
    splitWide(row, start, space);
    splitWide(row, end, space);
    row.fill(space, start, end);
    row.revision++;
  }

  function charWidth(ch) {
    const n = ch.codePointAt(0);
    if (n < 128) return 1;
    if (/[\p{Mark}\p{Cf}\p{Emoji_Modifier}]/u.test(ch)) return 0;
    if ((n >= 0x1100 && n <= 0x115f) || (n >= 0x2e80 && n <= 0xa4cf && n !== 0x303f) ||
        (n >= 0xac00 && n <= 0xd7a3) || (n >= 0xf900 && n <= 0xfaff) ||
        (n >= 0xfe10 && n <= 0xfe19) || (n >= 0xfe30 && n <= 0xfe6f) ||
        (n >= 0xff01 && n <= 0xff60) || (n >= 0xffe0 && n <= 0xffe6) ||
        (n >= 0x17000 && n <= 0x18dff) || (n >= 0x1b000 && n <= 0x1b2ff) ||
        (n >= 0x20000 && n <= 0x3fffd) || /\p{Emoji_Presentation}/u.test(ch)) return 2;
    return 1;
  }

  function sgr(style, params) {
    const next = { ...style };
    for (let i = 0; i < params.length; i++) {
      const parts = params[i].split(':').map(Number);
      const code = parts[0];
      if (code === 38 || code === 48 || code === 58) {
        // Accept both 38;2;r;g;b and 38:2::r:g:b. Consume unsupported
        // underline colors too, so their components cannot turn on styles.
        const colon = parts.length > 1;
        const type = colon ? parts[1] : Number(params[++i]);
        const count = type === 5 ? 1 : type === 2 ? 3 : 0;
        if (!count) continue;
        const values = colon ? parts.slice(type === 2 && parts.length === 6 ? 3 : 2)
          : params.slice(i + 1, i + 1 + count).map(Number);
        if (!colon) i += count;
        if (code === 58 || values.length !== count || !values.every(v => v >= 0 && v <= 255)) continue;
        next[code === 38 ? 'fg' : 'bg'] = count === 1 ? values[0] : 'rgb(' + values.join(',') + ')';
      } else if (code === 0) Object.assign(next, normal);
      else if (code === 1 || code === 22) next.bold = code === 1;
      else if (code === 3 || code === 23) next.italic = code === 3;
      else if (code === 4 || code === 24) next.underline = code === 4 && parts[1] !== 0;
      else if (code === 7 || code === 27) next.inverse = code === 7;
      else if (code >= 30 && code <= 37) next.fg = code - 30;
      else if (code >= 40 && code <= 47) next.bg = code - 40;
      else if (code >= 90 && code <= 97) next.fg = code - 90 + 8;
      else if (code >= 100 && code <= 107) next.bg = code - 100 + 8;
      else if (code === 39) next.fg = null;
      else if (code === 49) next.bg = null;
    }
    return next;
  }

  class Terminal {
    constructor(cols = 80, rows = 24) {
      checkSize(cols, rows);
      this.cols = cols;
      this.rows = rows;
      this.main = this.active = screen(cols, rows);
      this.alt = null;
      this.scrollback = [];
      this.scrolled = 0;
      this.cursorVisible = this.wrap = true;
      this.applicationCursor = this.bracketedPaste = false;
      this.title = '';
      this.bells = 0;
      this.state = 'text';
      this.buffer = this.surrogate = '';
    }

    // Public coordinates are zero-based. Read the active grid as screen[y][x].
    get screen() { return this.active.lines; }
    get x() { return this.active.x; }
    get y() { return this.active.y; }
    get alternate() { return this.active !== this.main; }
    encodeKey(event) { return encodeKey(event, this.applicationCursor); }
    encodePaste(text) { return encodePaste(text, this.bracketedPaste); }

    resize(cols, rows) {
      checkSize(cols, rows);
      if (cols === this.cols && rows === this.rows) return;
      // Keep the cursor in view when shrinking. Only move necessary top
      // rows into history, and discard surplus rows below the cursor.
      for (const s of [this.main, this.alt]) {
        if (!s) continue;
        const shift = Math.max(0, s.y - rows + 1);
        const removed = s.lines.splice(0, shift);
        if (s === this.main) for (const row of removed) this.remember(row);
        s.lines.length = Math.min(s.lines.length, rows);
        s.y -= shift;
        s.x = Math.min(s.x, cols - 1);
        if (s.saved) {
          s.saved.y = clamp(s.saved.y - shift, 0, rows - 1);
          s.saved.x = Math.min(s.saved.x, cols - 1);
          s.saved.pending = false;
        }
        s.pending = false;
        s.top = 0;
        s.bottom = rows - 1;
        while (s.lines.length < rows) s.lines.push(line(cols));
      }
      if (cols !== this.cols) {
        const space = blank(null);
        for (const group of [this.scrollback, this.main.lines, this.alt?.lines || []]) {
          for (const row of group) {
            splitWide(row, cols, space);
            const old = row.length;
            row.length = cols;
            if (old < cols) row.fill(space, old);
            row.revision++;
          }
        }
      }
      this.cols = cols;
      this.rows = rows;
    }

    remember(row) {
      this.scrolled++;
      this.scrollback.push(row);
      if (this.scrollback.length > HISTORY) this.scrollback.shift();
    }

    scroll(amount, top = this.active.top, history = false) {
      const { lines, bottom, style } = this.active;
      const n = Math.min(Math.abs(amount), bottom - top + 1);
      if (n <= 0) return;
      if (history && amount > 0 && !this.alternate && top === 0 && bottom === this.rows - 1) {
        for (let i = 0; i < n; i++) this.remember(lines[i]);
      }
      if (amount > 0) lines.copyWithin(top, top + n, bottom + 1);
      else lines.copyWithin(top + n, top, bottom + 1 - n);
      const start = amount > 0 ? bottom - n + 1 : top;
      for (let i = 0; i < n; i++) lines[start + i] = line(this.cols, style.bg);
    }

    move(x, y) {
      this.active.x = clamp(x, 0, this.cols - 1);
      this.active.y = clamp(y, 0, this.rows - 1);
      this.active.pending = false;
    }

    index(direction) {
      const s = this.active;
      s.pending = false;
      if (s.y === (direction > 0 ? s.bottom : s.top)) this.scroll(direction, s.top, true);
      else this.move(s.x, s.y + direction);
    }

    print(ch) {
      const s = this.active;
      const width = charWidth(ch);
      if (!width) {
        const row = s.lines[s.y];
        let pos = s.pending ? s.x : s.x - 1;
        if (row[pos]?.width === 0) pos--;
        if (pos >= 0 && row[pos].char.length < 64) {
          row[pos] = { ...row[pos], char: row[pos].char + ch };
          row.revision++;
        }
        return;
      }
      if (width > this.cols) return;
      // Wrapping is deferred until the next printable character. CR, BS,
      // cursor movement and erasure can cancel it before then.
      if (s.pending || s.x + width > this.cols) {
        if (!this.wrap) return;
        s.x = 0;
        this.index(1);
      }
      const row = s.lines[s.y];
      const x = s.x;
      if (row[x].width === 0 || row[x + width]?.width === 0) {
        const space = blank(s.style.bg);
        splitWide(row, x, space);
        splitWide(row, x + width, space);
      }
      row[x] = { ...s.style, char: ch, width };
      if (width === 2) row[x + 1] = { ...s.style, char: '', width: 0 };
      row.revision++;
      s.x = Math.min(this.cols - 1, x + width);
      s.pending = this.wrap && x + width === this.cols;
    }

    save() {
      const { x, y, pending, style } = this.active;
      this.active.saved = { x, y, pending, style };
    }

    restore() {
      const s = this.active;
      if (s.saved) Object.assign(s, s.saved);
      else this.move(0, 0);
      if (!this.wrap) s.pending = false;
    }

    mode(code, on) {
      switch (code) {
        case 1: this.applicationCursor = on; break;
        case 7:
          this.wrap = on;
          if (!on) this.active.pending = false;
          break;
        case 25: this.cursorVisible = on; break;
        case 2004: this.bracketedPaste = on; break;
        case 47: case 1047: case 1049:
          if (this.alternate === on) return;
          // Separate screens also preserve the main cursor and its saved slot.
          if (on) {
            if (!this.alt || code === 1049) this.alt = screen(this.cols, this.rows);
            this.active = this.alt;
          } else {
            this.active = this.main;
            if (code === 1047) this.alt = null;
          }
          if (!this.wrap) this.active.pending = false;
          break;
      }
    }

    csi(raw, final) {
      if ((final === 'h' || final === 'l') && /^\?[\d;]+$/.test(raw)) {
        for (const param of raw.slice(1).split(';')) this.mode(Number(param), final === 'h');
        return;
      }
      const s = this.active;
      if (final === 'm' && /^[\d;:]*$/.test(raw)) {
        s.style = sgr(s.style, raw.split(';'));
        return;
      }
      if (!/^[\d;]*$/.test(raw)) return;
      const [p, q] = raw.split(';').map(Number);
      const n = p || 1;
      const { x, y, top, bottom, lines } = s;
      const row = lines[y];
      switch (final) {
        case 'A': case 'F':
          return this.move(final === 'F' ? 0 : x, Math.max(y >= top ? top : 0, y - n));
        case 'B': case 'E':
          return this.move(final === 'E' ? 0 : x, Math.min(y <= bottom ? bottom : this.rows - 1, y + n));
        case 'C': return this.move(x + n, y);
        case 'D': return this.move(x - n, y);
        case 'G': return this.move(n - 1, y);
        case 'd': return this.move(x, n - 1);
        case 'H': case 'f': return this.move((q || 1) - 1, n - 1);
        case 's': return this.save();
        case 'u': return this.restore();
        case 'r': {
          const last = Math.min(q || this.rows, this.rows);
          if (n < last) {
            s.top = n - 1;
            s.bottom = last - 1;
            this.move(0, 0);
          }
          return;
        }
        case 'S': case 'T':
          s.pending = false;
          return this.scroll(final === 'S' ? n : -n, top, true);
        case 'L': case 'M':
          if (y < top || y > bottom) return;
          this.move(0, y);
          return this.scroll(final === 'L' ? -n : n, y);
        case 'J': case 'K': {
          if (p === 3 && final === 'J') {
            if (!this.alternate) this.scrollback.length = 0;
            return;
          }
          if (p > 2) return;
          s.pending = false;
          const first = final === 'K' || p === 0 ? y : 0;
          const last = final === 'K' || p === 1 ? y : this.rows - 1;
          const space = blank(s.style.bg);
          for (let i = first; i <= last; i++) {
            erase(lines[i], i === y && p === 0 ? x : 0, i === y && p === 1 ? x + 1 : this.cols, space);
          }
          return;
        }
        case 'X': case '@': case 'P': {
          s.pending = false;
          const count = Math.min(this.cols - x, n);
          const space = blank(s.style.bg);
          if (final === 'X') return erase(row, x, x + count, space);
          splitWide(row, x, space);
          if (final === '@') {
            splitWide(row, this.cols - count, space);
            row.copyWithin(x + count, x, this.cols - count);
            row.fill(space, x, x + count);
          } else {
            splitWide(row, x + count, space);
            row.copyWithin(x, x + count);
            row.fill(space, this.cols - count);
          }
          row.revision++;
          return;
        }
      }
    }

    write(chunk) {
      if (!chunk) return;
      const data = this.surrogate + chunk;
      const last = data.charCodeAt(data.length - 1);
      this.surrogate = last >= 0xd800 && last <= 0xdbff ? data.slice(-1) : '';
      for (const ch of this.surrogate ? data.slice(0, -1) : data) this.consume(ch);
    }

    start(state) {
      this.state = state;
      this.buffer = '';
    }

    consume(ch) {
      if (ch === '\x18' || ch === '\x1a') return this.start('text'); // CAN / SUB
      if (this.state === 'osc' || this.state === 'ignore') {
        if (ch === ESC) {
          this.state = this.state === 'osc' ? 'oscEscape' : 'ignoreEscape';
        } else if (ch === '\x9c' || (ch === '\x07' && this.state === 'osc')) {
          this.endString();
        } else if (this.state === 'osc' && this.buffer !== null && ch >= ' ' && !(ch >= '\x7f' && ch <= '\x9f')) {
          // Keep scanning to the terminator after overflow, without retaining the payload.
          if (this.buffer.length >= 4096) this.buffer = null;
          else this.buffer += ch;
        }
        return;
      }
      if (this.state === 'oscEscape' || this.state === 'ignoreEscape') {
        if (ch === '\\') return this.endString();
        this.start('escape'); // an unrelated ESC cancels an unfinished string
      }
      switch (ch) {
        case ESC: return this.start('escape');
        case '\x9b': return this.start('csi');
        case '\x9d': return this.start('osc');
        case '\x90': case '\x98': case '\x9e': case '\x9f': return this.start('ignore');
        case '\x9c': return this.start('text');
        case '\r': return this.move(0, this.y);
        case '\n': case '\v': case '\f': return this.index(1);
        case '\b': return this.move(this.x - 1, this.y);
        case '\t': return this.move(this.x + 8 - this.x % 8, this.y);
        case '\x07': this.bells++; return;
      }
      if (ch < ' ' || (ch >= '\x7f' && ch <= '\x9f')) return;
      if (this.state === 'text') return this.print(ch);
      if (ch > '~') {
        this.start('text');
        return this.print(ch);
      }
      if (this.state === 'csi') {
        if (ch >= '@') {
          if (this.buffer !== null) this.csi(this.buffer, ch);
          this.start('text');
        } else if (this.buffer !== null) {
          this.buffer = this.buffer.length < 256 ? this.buffer + ch : null;
        }
        return;
      }
      if (ch < '0') return this.start('intermediate');
      const direct = this.state === 'escape';
      this.start('text');
      if (!direct) return;
      switch (ch) {
        case '[': return this.start('csi');
        case ']': return this.start('osc');
        case 'P': case 'X': case '^': case '_': return this.start('ignore');
        case '7': return this.save();
        case '8': return this.restore();
        case 'D': return this.index(1);
        case 'E': this.move(0, this.y); return this.index(1);
        case 'M': return this.index(-1);
      }
    }

    endString() {
      if ((this.state === 'osc' || this.state === 'oscEscape') && this.buffer && /^[02];/.test(this.buffer)) {
        this.title = this.buffer.slice(2);
      }
      this.start('text');
    }
  }

  function checkSize(cols, rows) {
    if (!Number.isSafeInteger(cols) || !Number.isSafeInteger(rows) || cols < 1 || rows < 1) {
      throw new RangeError('Expected positive integer terminal dimensions');
    }
  }

  const cursorKeys = new Map(Object.entries({
    ArrowUp: 'A', ArrowDown: 'B', ArrowRight: 'C', ArrowLeft: 'D', Home: 'H', End: 'F',
    F1: 'P', F2: 'Q', F3: 'R', F4: 'S'
  }));
  const tildeKeys = new Map(Object.entries({
    Insert: 2, Delete: 3, PageUp: 5, PageDown: 6,
    F5: 15, F6: 17, F7: 18, F8: 19, F9: 20, F10: 21, F11: 23, F12: 24
  }));

  function encodeKey({ key, ctrlKey, altKey, shiftKey, metaKey, isComposing }, applicationCursor = false) {
    if (isComposing || metaKey || !key) return '';
    const mod = 1 + (shiftKey ? 1 : 0) + (altKey ? 2 : 0) + (ctrlKey ? 4 : 0);
    if (cursorKeys.has(key)) {
      const prefix = mod > 1 ? CSI + '1;' + mod : applicationCursor || key.startsWith('F') ? ESC + 'O' : CSI;
      return prefix + cursorKeys.get(key);
    }
    if (tildeKeys.has(key)) return CSI + tildeKeys.get(key) + (mod > 1 ? ';' + mod : '') + '~';
    const prefix = altKey ? ESC : '';
    switch (key) {
      case 'Enter': return prefix + '\r';
      case 'Backspace': return prefix + '\x7f';
      case 'Tab': return prefix + (shiftKey ? CSI + 'Z' : '\t');
      case 'Escape': return prefix + ESC;
    }
    if ([...key].length !== 1) return '';
    if (ctrlKey) {
      if (key === ' ') return prefix + '\0';
      if (key === '?') return prefix + '\x7f';
      if (/^[a-z@-_]$/.test(key)) return prefix + String.fromCharCode(key.charCodeAt(0) & 31);
      return '';
    }
    return prefix + key;
  }

  function encodePaste(text, bracketed = false) {
    return bracketed ? CSI + '200~' + text + CSI + '201~' : text;
  }

  const dark = [
    '#82828c', '#f57878', '#73c991', '#dfb55c', '#79a6fa', '#d995e6', '#58c4cd', '#cecfd6',
    '#a3a4ae', '#ff9991', '#97eda0', '#ffe088', '#a1caff', '#f5b2ff', '#88eef1', '#ffffff'
  ];
  const light = [
    '#17171c', '#a51f30', '#166230', '#765000', '#164d9a', '#812795', '#00616d', '#545462',
    '#40404c', '#d72739', '#14803b', '#996800', '#2366d6', '#aa38bc', '#007f8c', '#71717b'
  ];
  const foreground = 'var(--text, #e8e8ec)';
  const background = 'var(--bg, #0b0b0d)';

  function color(value, palette, fallback) {
    if (value === null) return fallback;
    if (typeof value === 'string') return value;
    if (value < 16) return palette[value];
    if (value >= 232) {
      const g = 8 + 10 * (value - 232);
      return 'rgb(' + [g, g, g].join(',') + ')';
    }
    const n = value - 16;
    const levels = [0, 95, 135, 175, 215, 255];
    return 'rgb(' + [levels[Math.floor(n / 36)], levels[Math.floor(n / 6) % 6], levels[n % 6]].join(',') + ')';
  }

  function sameStyle(a, b) {
    return a.fg === b.fg && a.bg === b.bg && a.bold === b.bold && a.italic === b.italic &&
      a.underline === b.underline && a.inverse === b.inverse;
  }

  class TerminalView {
    constructor(container, terminal = new Terminal()) {
      this.terminal = terminal;
      this.container = container;
      this.offset = 0;
      this.lastScroll = terminal.scrolled;
      this.cache = [];
      const doc = container.ownerDocument;
      this.span = () => doc.createElement('span');
      this.grid = this.span();
      Object.assign(this.grid.style, {
        display: 'block', position: 'relative', width: 'max-content', minWidth: '100%',
        whiteSpace: 'pre', userSelect: 'text', cursor: 'text', direction: 'ltr',
        fontFamily: 'var(--mono, Consolas, monospace)', fontVariantLigatures: 'none',
        lineHeight: '1.4', color: foreground, backgroundColor: background
      });
      this.cursor = this.span();
      Object.assign(this.cursor.style, {
        position: 'absolute', zIndex: '1', pointerEvents: 'none', userSelect: 'none',
        width: '1ch', height: '1.4em', backgroundColor: 'var(--sub, #a0a0a8)', opacity: '0.75'
      });
      this.grid.appendChild(this.cursor);
      container.appendChild(this.grid);
      this.blink = this.cursor.animate?.([{ opacity: 0.75 }, { opacity: 0 }, { opacity: 0 }], {
        duration: 1100, easing: 'steps(2, end)', iterations: Infinity
      });
      this.media = doc.defaultView?.matchMedia?.('(prefers-color-scheme: light)');
      this.onTheme = () => this.render();
      this.media?.addEventListener('change', this.onTheme);
      this.onWheel = event => {
        if (event.ctrlKey || !event.deltaY || terminal.alternate || !terminal.scrollback.length) return;
        const unit = event.deltaMode === 2 ? terminal.rows : event.deltaMode === 1 ? 1 : 1 / 32;
        const delta = Math.sign(event.deltaY) * Math.ceil(Math.abs(event.deltaY) * unit);
        this.offset = clamp(this.offset - delta, 0, terminal.scrollback.length);
        event.preventDefault();
        this.render();
      };
      container.addEventListener('wheel', this.onWheel, { passive: false });
      this.render();
    }

    write(chunk) {
      this.terminal.write(chunk);
      this.render();
    }

    resize(cols, rows) {
      this.terminal.resize(cols, rows);
      this.render();
    }

    scrollToBottom() {
      this.offset = 0;
      this.render();
    }

    render() {
      const t = this.terminal;
      const palette = this.media?.matches ? light : dark;
      // Anchor the visible lines while output arrives, even when history is full.
      if (this.offset) this.offset = Math.min(t.scrollback.length, this.offset + t.scrolled - this.lastScroll);
      this.lastScroll = t.scrolled;
      const offset = t.alternate ? 0 : this.offset;
      while (this.cache.length > t.rows) this.cache.pop().node.remove();
      for (let y = 0; y < t.rows; y++) {
        const index = y - offset;
        const row = index < 0 ? t.scrollback[t.scrollback.length + index] : t.screen[index];
        let entry = this.cache[y];
        if (!entry) {
          const node = this.span();
          Object.assign(node.style, { display: 'block', height: '1.4em' });
          this.grid.appendChild(node);
          this.cache.push(entry = { node });
        }
        if (entry.row === row && entry.revision === row.revision && entry.palette === palette) continue;
        this.drawRow(entry.node, row, palette);
        Object.assign(entry, { row, revision: row.revision, palette });
      }
      // Keep the animated overlay separate so blinking and movement never
      // replace selected text or dirty the previous cursor row.
      const visible = t.cursorVisible && t.y + offset < t.rows;
      this.cursor.style.display = visible ? 'block' : 'none';
      this.cursor.style.left = t.x + 'ch';
      this.cursor.style.top = (t.y + offset) * 1.4 + 'em';
    }

    drawRow(node, row, palette) {
      node.textContent = '';
      for (let x = 0; x < row.length;) {
        const cell = row[x];
        if (!cell.width) { x++; continue; }
        let text = cell.char;
        x += cell.width;
        // Group ASCII runs, but reserve an explicit grid width for fallback
        // fonts (especially Chinese) regardless of their natural advance.
        if (/^[ -~]$/.test(text)) {
          while (x < row.length && /^[ -~]$/.test(row[x].char) && sameStyle(cell, row[x])) {
            text += row[x++].char;
          }
        }
        const run = this.span();
        const fg = color(cell.fg, palette, foreground);
        const bg = color(cell.bg, palette, background);
        Object.assign(run.style, {
          color: cell.inverse ? bg : fg,
          backgroundColor: cell.inverse ? fg : bg,
          fontWeight: cell.bold ? 'bold' : 'normal',
          fontStyle: cell.italic ? 'italic' : 'normal',
          textDecoration: cell.underline ? 'underline' : 'none'
        });
        if (!/^[ -~]+$/.test(text)) {
          Object.assign(run.style, {
            display: 'inline-block', width: cell.width + 'ch', textAlign: 'center', verticalAlign: 'top'
          });
        }
        run.textContent = text;
        node.appendChild(run);
      }
    }

    dispose() {
      this.container.removeEventListener('wheel', this.onWheel);
      this.media?.removeEventListener('change', this.onTheme);
      this.blink?.cancel();
      this.grid.remove();
    }
  }

  if (typeof module !== 'undefined' && module.exports) {
    module.exports.Terminal = Terminal;
    module.exports.TerminalView = TerminalView;
    module.exports.encodeKey = encodeKey;
    module.exports.encodePaste = encodePaste;
  } else {
    globalThis.SyncBridgeVT = { Terminal, TerminalView, encodeKey, encodePaste };
  }
})();
