/* 公共部分：DOM 构造、按键值增量更新、接口调用、数据仓库、格式化。
   页面只用 textContent 写入数据，任何地方都不拼 HTML 字符串，论坛内容无法变成标签。 */
window.App = (() => {
  'use strict';

  const $ = (id) => document.getElementById(id);

  // ------------------------------------------------------------ DOM

  function append(el, kids) {
    for (const kid of kids.flat(Infinity)) {
      if (kid === null || kid === undefined || kid === false || kid === '') continue;
      el.append(kid.nodeType ? kid : String(kid));
    }
    return el;
  }

  /** h('div', {class, data, vars, onclick, ...attrs}, ...children) */
  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k === 'class') el.className = v;
      else if (k === 'data') Object.assign(el.dataset, v);
      else if (k === 'vars') for (const [name, val] of Object.entries(v)) el.style.setProperty(name, val);
      else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? '' : v);
    }
    return append(el, kids);
  }

  const ICONS = {
    posts: 'M4 5.5h16v10.5h-9l-4.5 3.8v-3.8H4z|M8 9h8M8 12.3h5',
    alang: 'M4.2 4.4l4.9 3.4h5.8l4.9-3.4.4 8-4.6 5.4-3.6 2.6-3.6-2.6-4.6-5.4z|M8.5 12.4l2 1M15.5 12.4l-2 1',
    market: 'M4 19.5h16|M5 15l4.3-4.2 3.4 2.6L19 6.5|M14.8 6.5H19v4.2',
    indices: 'M5 19.5V12|M12 19.5V5|M19 19.5v-4.5',
    crowd: 'M9 11.2a3.2 3.2 0 1 0 0-6.4 3.2 3.2 0 0 0 0 6.4z|M3.2 19c.4-3.2 2.7-5 5.8-5s5.4 1.8 5.8 5|M15.6 5.2a3 3 0 0 1 0 5.7M17.2 14.3c2.1.6 3.3 2.2 3.6 4.7',
    settings: 'M4 7.5h9M17.5 7.5H20M4 16.5h2.5M11 16.5h9|M15.3 9.8a2.3 2.3 0 1 0 0-4.6 2.3 2.3 0 0 0 0 4.6z|M8.7 18.8a2.3 2.3 0 1 0 0-4.6 2.3 2.3 0 0 0 0 4.6z',
    search: 'M10.5 17a6.5 6.5 0 1 0 0-13 6.5 6.5 0 0 0 0 13z|M15.3 15.3L20 20',
    refresh: 'M19.5 11a7.5 7.5 0 0 0-13.6-3.3L4 10|M4 5v5h5|M4.5 13a7.5 7.5 0 0 0 13.6 3.3L20 14|M20 19v-5h-5',
    download: 'M12 4v11M7.5 10.8L12 15.3l4.5-4.5|M5 19.5h14',
    external: 'M13.5 5H19v5.5|M19 5l-8 8|M17 14v4.5H5.5V7H10',
    down: 'M6 9.5l6 6 6-6',
    eye: 'M2.8 12S6 5.8 12 5.8 21.2 12 21.2 12 18 18.2 12 18.2 2.8 12 2.8 12z|M12 14.8a2.8 2.8 0 1 0 0-5.6 2.8 2.8 0 0 0 0 5.6z',
  };

  function fillIcon(svg, name) {
    svg.setAttribute('viewBox', '0 0 24 24');
    for (const d of (ICONS[name] || '').split('|')) {
      const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      p.setAttribute('d', d);
      svg.append(p);
    }
    return svg;
  }

  function icon(name, cls = 'icon icon-s') {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', cls);
    svg.setAttribute('aria-hidden', 'true');
    return fillIcon(svg, name);
  }

  /** 只在文字真的变化时写入，保住用户正在选中的文本。 */
  function setText(el, text) {
    const s = String(text ?? '');
    if (el.textContent !== s) el.textContent = s;
  }

  /** 签名没变就不重建，轮询时已展开、已选中、已滚动的内容都原样保留。 */
  function paint(el, sig, build) {
    const s = typeof sig === 'string' ? sig : JSON.stringify(sig);
    if (el._sig === s) return false;
    el._sig = s;
    el.replaceChildren();
    append(el, [build()]);
    return true;
  }

  /** 带键列表的增量更新：未变化的节点不动，只增删改有差异的部分。 */
  function syncList(box, items, { key, sig, make }) {
    const old = box._nodes || new Map();
    const next = new Map();
    let prev = null;
    for (const item of items) {
      let k = String(key(item));
      while (next.has(k)) k += '+';
      const s = String(sig(item));
      let node = old.get(k);
      if (!node || node._sig !== s) {
        const fresh = make(item);
        fresh._sig = s;
        if (node) {
          if (node.tagName === 'DETAILS' && node.open) fresh.open = true;
          node.replaceWith(fresh);
        }
        node = fresh;
      }
      const want = prev ? prev.nextSibling : box.firstChild;
      if (node !== want) box.insertBefore(node, want);
      next.set(k, node);
      prev = node;
    }
    const keep = new Set(next.values());
    for (const node of [...box.children]) if (!keep.has(node)) node.remove();
    box._nodes = next;
  }

  /** 单选按钮组：返回当前值，点击时回调。 */
  function segmented(box, onPick) {
    const set = (value) => {
      for (const b of box.querySelectorAll('button')) b.setAttribute('aria-pressed', String(b.dataset.value === value));
    };
    box.addEventListener('click', (ev) => {
      const b = ev.target.closest('button[data-value]');
      if (!b) return;
      set(b.dataset.value);
      onPick(b.dataset.value);
    });
    return { set };
  }

  // ------------------------------------------------------------ 提示与忙碌状态

  function toast(message, kind) {
    if (!message) return;
    const el = h('div', { class: 'toast' + (kind === 'bad' ? ' is-bad' : '') }, message);
    const close = () => el.remove();
    el.addEventListener('click', close);
    const box = $('toasts');
    while (box.children.length > 2) box.firstChild.remove();
    box.append(el);
    setTimeout(close, kind === 'bad' ? 9000 : 4200);
  }

  /** 执行一个动作：按钮转圈、防重复点击，失败时把原因告诉用户。 */
  async function run(btn, busyText, fn) {
    if (btn.getAttribute('aria-busy') === 'true') return undefined;
    const label = btn.querySelector('.btn-label') || btn;
    const before = label.textContent;
    btn.setAttribute('aria-busy', 'true');
    if (busyText) label.textContent = busyText;
    try {
      return await fn();
    } catch (err) {
      if (err.status !== 401) toast(err.message || '操作失败', 'bad');
      return undefined;
    } finally {
      btn.removeAttribute('aria-busy');
      if (busyText && label.textContent === busyText) label.textContent = before;
    }
  }

  // ------------------------------------------------------------ 接口

  class ApiError extends Error {
    constructor(message, status) {
      super(message);
      this.status = status;
    }
  }

  async function api(path, body) {
    const opts = { method: body === undefined ? 'GET' : 'POST', credentials: 'same-origin', headers: {} };
    if (body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    let resp;
    try {
      resp = await fetch(path, opts);
    } catch (e) {
      throw new ApiError('连不上服务器，请检查网络后重试。', 0);
    }
    const data = await resp.json().catch(() => null);
    if (resp.status === 401) {
      emit('auth-lost');
      throw new ApiError('登录已过期，请重新登录。', 401);
    }
    if (!data) {
      const slow = resp.status === 502 || resp.status === 504;
      throw new ApiError(slow ? '服务器处理时间较长，完成后结果会自动出现在页面上。' : `服务器返回异常（${resp.status}）。`, resp.status);
    }
    if (!resp.ok || data.ok === false) throw new ApiError(data.message || `请求失败（${resp.status}）。`, resp.status);
    return data;
  }

  // ------------------------------------------------------------ 数据仓库

  const listeners = {};
  function on(name, fn) {
    (listeners[name] = listeners[name] || []).push(fn);
  }
  function emit(name, value) {
    for (const fn of listeners[name] || []) fn(value);
  }

  const SOURCES = {
    posts: { path: '/api/posts', pick: (r) => r.posts || [] },
    crowd: { path: '/api/crowd', pick: (r) => r.crowd || {} },
    sentinel: { path: '/api/sentinel', pick: (r) => r.sentinel || {} },
    config: { path: '/api/config', pick: (r) => r.config || {} },
  };
  const state = { pulse: null, view: '', arg: '' };
  const data = {};
  const revs = {};
  const inflight = {};

  function put(name, value, rev) {
    data[name] = value;
    revs[name] = rev;
    emit(name, value);
  }

  /** 按需拉取：指纹没变就用现成的。 */
  function load(name, force) {
    const rev = state.pulse && state.pulse.revs ? state.pulse.revs[name] : undefined;
    if (!force && data[name] !== undefined) {
      if (revs[name] === 'adopt') revs[name] = rev;
      if (revs[name] === rev) return Promise.resolve(data[name]);
    }
    if (!inflight[name]) {
      inflight[name] = api(SOURCES[name].path)
        .then((res) => {
          put(name, SOURCES[name].pick(res), res.rev);
          return data[name];
        })
        .finally(() => {
          delete inflight[name];
        });
    }
    return inflight[name];
  }

  /** 动作接口已经带回完整数据时直接采用，下一次心跳不再重复下载。 */
  function adopt(name, value) {
    if (value && Object.keys(value).length) put(name, value, 'adopt');
  }

  function clearData() {
    state.pulse = null;
    for (const k of Object.keys(data)) delete data[k];
    for (const k of Object.keys(revs)) delete revs[k];
  }

  // ------------------------------------------------------------ 格式化

  /** 数字或 null；0 是有效值，空串与 null 不是。 */
  function num(v) {
    if (v === null || v === undefined || v === '') return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }
  const minus = (s) => s.replace('-', '−');
  const fixed = (v, d = 2) => (num(v) === null ? '--' : minus(num(v).toFixed(d)));
  const comma = (v, d = 0) =>
    num(v) === null ? '--' : minus(num(v).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d }));
  const signed = (v, d = 2, unit = '') => {
    const n = num(v);
    if (n === null) return '--';
    const body = Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
    return (n > 0 ? '+' : n < 0 ? '−' : '') + body + unit;
  };
  const pct = (v, d = 2) => signed(v, d, '%');
  const dir = (v) => {
    const n = num(v);
    return n > 0 ? 'up' : n < 0 ? 'down' : '';
  };
  /** 以亿元为单位的成交额。 */
  const yi = (v) => {
    const n = num(v);
    if (n === null) return '--';
    if (n >= 10000) return `${(n / 10000).toFixed(2)} 万亿`;
    return `${n.toFixed(n < 100 ? 1 : 0)} 亿`;
  };
  const httpUrl = (u) => (/^https?:\/\//i.test(String(u || '').trim()) ? String(u).trim() : '');

  const WEEK = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
  const today = () => (state.pulse ? state.pulse.status.server_time : new Date().toISOString()).slice(0, 10);
  function dayName(date) {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(date || '');
    if (!m) return date || '未知日期';
    const utc = (s) => Date.UTC(+s.slice(0, 4), +s.slice(5, 7) - 1, +s.slice(8, 10));
    const gap = Math.round((utc(today()) - utc(date)) / 86400000);
    const label = `${+m[2]}月${+m[3]}日 ${WEEK[new Date(utc(date)).getUTCDay()]}`;
    if (gap === 0) return `今天 ${label}`;
    if (gap === 1) return `昨天 ${label}`;
    return label;
  }
  /** 「2026-12-22 20:10:53」→ 当天只留时刻，否则带上月日。 */
  function when(s) {
    const t = String(s || '');
    if (t.length < 16) return t;
    return t.slice(0, 10) === today() ? t.slice(11, 16) : `${+t.slice(5, 7)}月${+t.slice(8, 10)}日 ${t.slice(11, 16)}`;
  }

  // ------------------------------------------------------------ 富文本（始终按纯文本处理）

  /** 弱化 NGA 表情码、识别网址、标出搜索词。 */
  function rich(text, keyword) {
    const out = [];
    const mark = (s) => {
      if (!keyword) return [s];
      const parts = [];
      const low = s.toLowerCase();
      const kw = keyword.toLowerCase();
      let i = 0;
      for (let at = low.indexOf(kw); at !== -1; at = low.indexOf(kw, i)) {
        parts.push(s.slice(i, at), h('mark', null, s.slice(at, at + kw.length)));
        i = at + kw.length;
      }
      parts.push(s.slice(i));
      return parts;
    };
    const re = /(https?:\/\/[^\s\u4e00-\u9fff，。；、）)】\]]+)|(\[[^\[\]\s]{1,8}\])/g;
    const src = String(text || '');
    let last = 0;
    for (let m = re.exec(src); m; m = re.exec(src)) {
      out.push(...mark(src.slice(last, m.index)));
      if (m[1]) out.push(h('a', { href: m[1], target: '_blank', rel: 'noopener noreferrer' }, m[1]));
      else out.push(h('span', { class: 'emo' }, m[2]));
      last = m.index + m[0].length;
    }
    out.push(...mark(src.slice(last)));
    return out;
  }

  /** 服务端切好的 AI 文本分块 → 小标题、段落与列表。 */
  function doc(blocks, fallback) {
    const box = h('div', { class: 'doc' });
    if (!blocks || !blocks.length) return append(box, [h('p', null, fallback || '')]);
    let list = null;
    for (const b of blocks) {
      if (b.type !== 'li') list = null;
      const lead = b.lead ? h('b', { class: 'lead' }, b.lead) : null;
      if (b.type === 'h') box.append(h('h4', null, b.text));
      else if (b.type === 'note') box.append(h('p', { class: 'fine' }, b.text));
      else if (b.type === 'li') {
        if (!list) box.append((list = h('ul')));
        list.append(h('li', { data: { mark: b.mark || '•' } }, h('span', null, lead, b.text)));
      } else box.append(h('p', null, lead, b.text));
    }
    return box;
  }

  /** 帖子配图：缩略图点开后在页内查看原图。 */
  function thumbs(urls) {
    const list = (Array.isArray(urls) ? urls : []).map(httpUrl).filter(Boolean);
    if (!list.length) return null;
    return h(
      'div',
      { class: 'thumbs' },
      list.map((u, i) => {
        const img = h('img', { src: u, alt: `配图 ${i + 1}`, loading: 'lazy', decoding: 'async', referrerpolicy: 'no-referrer' });
        const btn = h('button', { type: 'button', onclick: () => openImage(u) }, img);
        img.addEventListener('error', () => btn.replaceChildren('图片打不开'));
        return btn;
      })
    );
  }

  function openImage(url) {
    const box = $('lightbox');
    const close = () => box.close();
    box.replaceChildren(
      h('img', { src: url, alt: '原图', referrerpolicy: 'no-referrer' }),
      h(
        'div',
        { class: 'actions' },
        h('a', { class: 'btn', href: url, target: '_blank', rel: 'noopener noreferrer' }, '在新窗口打开'),
        h('button', { class: 'btn btn-primary', type: 'button', onclick: close }, '关闭')
      )
    );
    box.onclick = (ev) => {
      if (ev.target === box) close();
    };
    box.showModal();
  }

  const nearTop = () => window.scrollY < 160;

  /** 更新列表时让正在读的那一条停在原处。吸顶的日期标题位置恒定，不能拿来当参照。 */
  function keepPlace(list, update) {
    const line = document.querySelector('.topbar').getBoundingClientRect().bottom + 48;
    const anchor = window.scrollY > 0 ? [...list.querySelectorAll('.post')].find((n) => n.getBoundingClientRect().bottom > line) : null;
    const before = anchor ? anchor.getBoundingClientRect().top : 0;
    update();
    if (!anchor || !anchor.isConnected) return;
    const shift = anchor.getBoundingClientRect().top - before;
    if (Math.abs(shift) > 1) window.scrollBy({ top: shift, behavior: 'instant' });
  }

  return {
    $, h, append, icon, fillIcon, setText, paint, syncList, segmented, toast, run,
    api, on, emit, state, data, load, adopt, clearData,
    num, fixed, comma, signed, pct, dir, yi, httpUrl, today, dayName, when, rich, doc, thumbs, nearTop, keepPlace,
  };
})();
