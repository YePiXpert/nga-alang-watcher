/* AI 阿狼 的分时图：170 一天的价格和日均线，标上 AI 提醒过的、他本人的买卖、他当时说的话。
   点记号看当时说了什么；在图上左右滑，看每一分钟。跟着 alang.js 的刷新走，自己没有定时器。 */
(() => {
  'use strict';
  const { $, h, append, paint, setText, api, on } = App;
  const { pct, dir } = App;

  const LIVE_MS = 15000;
  const IDLE_MS = 60000;
  const LAST = 241; // 15:00 是第几分钟，中间不算午休
  const TIMES = [[0, '09:30', 'start'], [60, '10:30', 'middle'], [120, '11:30/13:00', 'middle'], [181, '14:00', 'middle'], [LAST, '15:00', 'end']];
  const STEPS = [0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1];
  const BADGE = 11; // 记号的半径
  const box = $('wdayPlot');

  let day = null;
  let wanted = ''; // 选了哪一天，空的是最近一天
  let failed = false;
  let askedAt = 0;
  let turn = 0;
  let known = -1; // 今天提醒过几次；多了就马上重画
  let geo = null; // 这次画图的尺寸和换算
  let spot = null; // 正看着的：{ key } 是一个记号，{ slot } 是一分钟
  let kept = null; // 点过的，鼠标移开以后回到它
  let downX = 0;
  let drawing = false; // 重画时把键盘焦点放回去，不算人在选

  const price = (v) => v.toFixed(3);
  const clock = (slot) => {
    const m = slot <= 120 ? 570 + slot : 780 + slot - 121;
    return `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
  };
  const chg = (v) => (day.prev ? (v / day.prev - 1) * 100 : null);

  function svg(tag, attrs, ...kids) {
    const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined && v !== false) el.setAttribute(k, v);
    return append(el, kids);
  }

  // ------------------------------------------------------------ 要标的记号

  const risky = (call) => call.kind === '程序提醒' && !call.acts.length; // 「小心：……」那几条
  function sign(call) {
    if (call.acts.includes('T进')) return '买';
    if (call.acts.includes('加仓')) return '加';
    if (call.acts.includes('T出')) return '卖';
    return risky(call) ? '!' : '';
  }

  /** 买的标在线下面，别的标在线上面；只说「条件到了」、不叫人动手的，画个小圈。 */
  function marks() {
    const calls = day.calls.map((c) => ({ key: c.id, slot: c.slot, at: c.at, price: c.price, sign: sign(c), tone: risky(c) ? 'warn' : 'ai', call: c }));
    const his = day.his.map((t) => ({ key: `his-${t.at}`, slot: t.slot, at: t.at, price: t.price, sign: t.what.includes('卖') ? '卖' : '买', tone: 'his', trade: t }));
    return [...calls, ...his].map((m) => ({ ...m, below: m.sign === '买' || m.sign === '加' })).sort((a, b) => a.slot - b.slot);
  }

  // ------------------------------------------------------------ 尺寸和换算

  function layout(list) {
    const W = box.clientWidth;
    const wide = W >= 560;
    const H = wide ? 380 : 256;
    const [left, right, top, bottom] = [44, wide ? 54 : 6, 6, 42];
    const drawn = [...day.line.flatMap((p) => [p[1], p[2]]).filter((v) => v !== null), ...list.map((m) => m.price)];
    let [lo, hi] = [Math.min(...drawn), Math.max(...drawn)];
    const near = day.prev && day.prev > lo - (hi - lo) * 0.5 && day.prev < hi + (hi - lo) * 0.5;
    if (near) [lo, hi] = [Math.min(lo, day.prev), Math.max(hi, day.prev)];
    const thin = hi * 0.006 - (hi - lo); // 一天没怎么动的，别放大成大起大落
    if (thin > 0) [lo, hi] = [lo - thin / 2, hi + thin / 2];
    const x = (slot) => left + (slot / LAST) * (W - left - right);

    // 离得近的记号往外错开一层
    const rows = [];
    for (const m of list.filter((one) => one.sign)) {
      m.row = 0;
      while (rows.some((o) => o.below === m.below && o.row === m.row && Math.abs(x(o.slot) - x(m.slot)) < BADGE * 2 + 3)) m.row += 1;
      rows.push(m);
    }
    // 记号不压线：从附近最高（最低）的那一点再往外放；放不下就把线压扁一点
    let [above, under] = [8, 8];
    const y = (v) => top + above + ((hi - v) / (hi - lo)) * (H - top - bottom - above - under);
    const reach = Math.ceil((BADGE + 2) / ((W - left - right) / LAST));
    const place = (m) => {
      const around = day.line.filter((p) => Math.abs(p[0] - m.slot) <= reach).map((p) => y(p[1])).concat(y(m.price));
      const gap = BADGE + 7 + m.row * (BADGE * 2 + 3);
      return m.below ? Math.max(...around) + gap : Math.min(...around) - gap;
    };
    for (let i = 0; i < 6; i += 1) {
      const over = Math.max(0, ...rows.filter((m) => !m.below).map((m) => top + BADGE + 1 - place(m)));
      const out = Math.max(0, ...rows.filter((m) => m.below).map((m) => place(m) + BADGE + 1 - (H - bottom)));
      if (over < 0.5 && out < 0.5) break;
      above += over;
      under += out;
    }
    for (const m of rows) m.y = place(m);
    return { W, H, left, right, top, bottom, lo, hi, x, y, wide, near };
  }

  // ------------------------------------------------------------ 画

  function grid(g) {
    const step = STEPS.find((s) => (g.hi - g.lo) / s <= 5) || 1;
    const out = [];
    for (let v = Math.ceil(g.lo / step - 1e-6) * step; v <= g.hi + 1e-9; v += step) {
      const y = g.y(v);
      out.push(svg('line', { class: 'grid', x1: g.left, x2: g.W - g.right, y1: y, y2: y }), svg('text', { x: g.left - 7, y: y + 4.5, 'text-anchor': 'end' }, price(v)));
      if (g.wide && day.prev) out.push(svg('text', { x: g.W - g.right + 7, y: y + 4.5 }, pct(chg(v))));
    }
    for (const [slot, text, anchor] of TIMES) {
      out.push(svg('text', { x: anchor === 'start' ? g.left : g.x(slot), y: g.H - 6, 'text-anchor': anchor }, text));
      if (anchor === 'middle') out.push(svg('line', { class: 'grid', x1: g.x(slot), x2: g.x(slot), y1: g.top, y2: g.H - g.bottom }));
    }
    if (g.near) out.push(svg('line', { class: 'prev', x1: g.left, x2: g.W - g.right, y1: g.y(day.prev), y2: g.y(day.prev) }));
    return out;
  }

  /** 「昨收」两个字，写在离价格线和日均线最远的那一处。 */
  function prevLabel(g) {
    if (!g.near) return null;
    const line = g.y(day.prev);
    const wide = 30 / ((g.W - g.left - g.right) / LAST); // 两个字占几分钟
    const spots = [0, LAST - wide].flatMap((from) => [line - 5, line + 14].map((y) => ({ from, y })));
    const room = ({ from, y }) => Math.min(...day.line.filter((p) => p[0] >= from && p[0] <= from + wide).flatMap((p) => [p[1], p[2]].filter(Boolean).map((v) => Math.abs(g.y(v) - (y - 4.5)))), 999);
    const best = spots.sort((a, b) => room(b) - room(a))[0];
    return svg('text', { class: 'halo', x: g.x(best.from) + (best.from ? 0 : 4), y: best.y }, '昨收');
  }

  const path = (g, at) =>
    day.line
      .filter((p) => p[at] !== null)
      .map((p, i) => `${i ? 'L' : 'M'}${g.x(p[0]).toFixed(1)} ${g.y(p[at]).toFixed(1)}`)
      .join('');

  function badge(g, m) {
    const [cx, y] = [g.x(m.slot), g.y(m.price)];
    const who = m.trade ? `他本人${m.trade.what}` : `AI 提醒「${m.call.head}」`;
    const body = m.sign
      ? [
          svg('circle', { class: 'badge', cx, cy: m.y, r: BADGE }),
          svg('text', { class: 'sign', x: cx, y: m.y + 4.8, 'text-anchor': 'middle' }, m.sign),
        ]
      : [svg('circle', { class: 'clue', cx, cy: y, r: 5 })];
    const on = spot && spot.key === m.key ? ' is-on' : '';
    return svg(
      'g',
      { class: `mark ${m.tone}${on}`, 'data-key': m.key, role: 'button', tabindex: 0, 'aria-label': `${m.at} ${who}，170 ${price(m.price)}` },
      svg('circle', { class: 'hit', cx, cy: m.sign ? m.y : y, r: 20 }),
      body
    );
  }

  /** 牌子和线之间的那根竖线，全画在牌子底下，挨着的两个才不会互相压住字。 */
  const stem = (g, m) =>
    m.sign && svg('g', { class: `mark ${m.tone}` }, svg('line', { class: 'stem', x1: g.x(m.slot), x2: g.x(m.slot), y1: g.y(m.price), y2: m.y }), svg('circle', { class: 'pin', cx: g.x(m.slot), cy: g.y(m.price), r: 3.5 }));

  function draw() {
    if (!day || !day.date || !box.clientWidth) return;
    const list = marks();
    const g = (geo = { ...layout(list), list });
    const end = day.line[day.line.length - 1];
    const held = box.contains(document.activeElement) ? document.activeElement.dataset.key : ''; // 键盘停在哪个记号上，重画以后还停在那儿
    box.replaceChildren(
      svg(
        'svg',
        { viewBox: `0 0 ${g.W} ${g.H}`, width: g.W, height: g.H, role: 'group', 'aria-label': `170 在 ${Number(day.date.slice(5, 7))} 月 ${Number(day.date.slice(8))} 日的分时图，最后 ${price(end[1])}，${pct(chg(end[1]))}` },
        svg('g', { 'aria-hidden': 'true' }, grid(g), svg('path', { class: 'avg', d: path(g, 2) }), svg('path', { class: 'price', d: path(g, 1) }), svg('circle', { class: 'end', cx: g.x(end[0]), cy: g.y(end[1]), r: 3.5 }), prevLabel(g)),
        svg('g', { class: 'words', 'aria-hidden': 'true' }, day.posts.map((p) => svg('circle', { cx: g.x(p.slot), cy: g.H - g.bottom + 10, r: 3 }))),
        svg('g', { class: 'cross', 'aria-hidden': 'true' }),
        svg('g', { 'aria-hidden': 'true' }, list.map((m) => stem(g, m))),
        list.map((m) => badge(g, m))
      )
    );
    cross();
    if (!held) return;
    drawing = true;
    box.querySelector(`[data-key="${CSS.escape(held)}"]`)?.focus({ preventScroll: true });
    drawing = false;
  }

  // ------------------------------------------------------------ 正看着的那一处

  const pointAt = (slot) => day.line.filter((p) => p[0] <= slot).pop() || day.line[0];
  const marked = () => spot && spot.key && geo.list.find((m) => m.key === spot.key);

  function cross() {
    const layer = box.querySelector('.cross');
    if (!layer) return;
    const m = marked();
    const slot = m ? m.slot : spot && spot.slot;
    for (const el of box.querySelectorAll('.mark')) el.classList.toggle('is-on', Boolean(m) && el.dataset.key === m.key);
    if (slot === null || slot === undefined) return layer.replaceChildren();
    const x = geo.x(slot);
    layer.replaceChildren(svg('line', { x1: x, x2: x, y1: geo.top, y2: geo.H - geo.bottom + 10 }));
    if (!m) layer.append(svg('circle', { cx: x, cy: geo.y(pointAt(slot)[1]), r: 4.5 }));
    return undefined;
  }

  const numbers = (slot) => {
    const [at, now, average] = pointAt(slot);
    return h(
      'p',
      { class: 'wday-line num' },
      h('b', null, clock(at)),
      h('span', null, '170 ', h('b', null, price(now)), ' ', h('span', { class: dir(chg(now)) }, pct(chg(now)))),
      average && h('span', { class: 'muted' }, `日均 ${price(average)}`)
    );
  };
  const title = (m, text) => h('p', { class: 'wday-line' }, h('b', { class: 'num' }, m.at), h('b', null, text), h('span', { class: 'muted num' }, `当时 170 是 ${price(m.price)}`));

  function detail(m) {
    if (m.trade) return [title(m, `他本人${m.trade.what}`), h('p', { class: 'note' }, `看他贴的成交截图记的，${m.trade.src}。`)];
    const c = m.call;
    return [
      title(m, `AI 提醒「${c.head}」`),
      h('p', null, c.text, (c.lost || c.quiet) && h('span', { class: `tag ${c.lost ? 'tag-warn' : ''}` }, c.lost ? '没推出去' : '太多了，没推')),
      App.wolf.after(c.after),
      App.wolf.quote(c.quote),
    ];
  }

  function minute(slot) {
    const reach = Math.max(1, Math.round(6 / ((geo.W - geo.left - geo.right) / LAST)));
    const near = (list) => list.filter((one) => Math.abs(one.slot - slot) <= reach).sort((a, b) => Math.abs(a.slot - slot) - Math.abs(b.slot - slot));
    return [
      numbers(slot),
      near(geo.list).map((m) => h('p', null, h('span', { class: 'num' }, `${m.at} `), m.trade ? `他本人${m.trade.what}` : `AI 提醒「${m.call.head}」`)),
      near(day.posts)
        .slice(0, 2)
        .map((p) => h('blockquote', { class: 'quote wolf-quote' }, p.text, h('span', { class: 'note num' }, `他 ${p.at} 说的，${p.id}`))),
    ];
  }

  function hint() {
    const today = day.date === day.today;
    const n = day.calls.length;
    const said = n ? `AI 提醒了 ${n} 次。` : day.logged ? (today ? '今天 AI 还没提醒过。' : '这天 AI 没提醒过。') : today ? '' : '这天 AI 阿狼还没上线。';
    return h('p', { class: 'note' }, said, geo && geo.list.length > 0 && '点记号看当时说了什么；', '在图上划过去，看每一分钟。');
  }

  function tell() {
    const m = marked();
    paint($('wdayTell'), [day.date, spot, m ? [m.call, m.trade] : [day.line[day.line.length - 1], day.calls.length, day.logged], day.posts.length, geo && geo.W], () => (m ? detail(m) : spot && spot.slot !== undefined ? minute(spot.slot) : hint()));
  }

  function show(at) {
    spot = at;
    cross();
    tell();
  }

  // ------------------------------------------------------------ 整块

  const KEY = [
    ['ai', 'AI 提醒', () => day.calls.some((c) => sign(c) && !risky(c))],
    ['warn', '小心', () => day.calls.some(risky)],
    ['clue', '条件到了', () => day.calls.some((c) => !sign(c))],
    ['his', '他本人的买卖', () => day.his.length > 0],
    ['word', '他说到盘面', () => day.posts.length > 0],
    ['avg', '日均线', () => day.line.some((p) => p[2] !== null)],
  ];

  function render() {
    const stuck = Boolean(failed && day && day.date);
    const note = stuck ? '图没有在更新，正在重试。' : day && day.replay ? '这天它还没上线。AI 的记号是事后重放的，用到了他后来才说的话，对上了不算准，也没真的推送过。' : '';
    setText($('wdayNote'), note);
    $('wdayNote').hidden = !note;
    $('wdayNote').classList.toggle('flag-text', stuck);
    if (!day || !day.date) {
      paint($('wdayTell'), failed, () => h('p', { class: failed ? 'note flag-text' : 'note' }, failed ? '行情没取到，过一会儿自动再试。' : '正在取行情…'));
      return;
    }
    const end = day.line[day.line.length - 1];
    paint($('wdayPrice'), [end, day.prev], () => [h('b', null, price(end[1])), ' ', h('span', { class: dir(chg(end[1])) }, pct(chg(end[1])))]);
    paint($('wdayDays'), [day.dates, day.today], () => day.dates.map((d) => h('button', { type: 'button', data: { value: d } }, d === day.today ? '今天' : `${Number(d.slice(5, 7))}-${Number(d.slice(8))}`)));
    for (const b of $('wdayDays').children) b.setAttribute('aria-pressed', String(b.dataset.value === day.date));
    const key = KEY.filter(([, , has]) => has()).map(([name, text]) => [name, text]);
    paint($('wdayKey'), key, () => key.map(([name, text]) => h('li', null, h('i', { class: name }), text)));
    draw();
    tell();
  }

  async function pull() {
    askedAt = Date.now();
    turn += 1;
    const mine = turn;
    if (!day) render();
    try {
      const got = (await api(`/api/alang/day${wanted ? `?date=${wanted}` : ''}`)).day;
      if (mine !== turn) return;
      failed = got.failed && got.date === (got.dates[0] || ''); // 前几天的图不用更新
      if (got.date || !day) {
        if (got.date !== wanted) wanted = ''; // 太早的那天已经取不到了
        if (!day || got.date !== day.date) spot = kept = null;
        day = got;
      } // 服务器刚重启、行情又取不到时是空的，手上这张图先留着
    } catch (err) {
      if (mine !== turn || err.status === 401) return;
      failed = true;
    }
    render();
  }

  // ------------------------------------------------------------ 操作

  function look(ev) {
    const key = ev.target.closest('[data-key]')?.dataset.key;
    if (key) return { key };
    const slot = Math.round(((ev.clientX - box.getBoundingClientRect().left - geo.left) / (geo.W - geo.left - geo.right)) * LAST);
    return { slot: Math.min(Math.max(slot, 0), day.line[day.line.length - 1][0]) };
  }

  // 手指往下划是在滚页面，图不跟着变；点一下，或者横着划，才是在看图
  box.addEventListener('pointerdown', (ev) => {
    if (ev.target.hasPointerCapture?.(ev.pointerId)) ev.target.releasePointerCapture(ev.pointerId); // 不然手指滑开以后，还当是按着原来那个记号
    downX = ev.clientX;
  });
  box.addEventListener('pointermove', (ev) => {
    const mouse = ev.pointerType === 'mouse';
    if (!geo || (!mouse && Math.abs(ev.clientX - downX) < 8)) return;
    const at = look(ev);
    if (!mouse) kept = at;
    show(at);
  });
  box.addEventListener('pointerleave', (ev) => geo && ev.pointerType === 'mouse' && show(kept));
  box.addEventListener('click', (ev) => geo && show((kept = look(ev))));
  box.addEventListener('focusin', (ev) => {
    const key = ev.target.dataset.key;
    if (key && !drawing) show((kept = { key }));
  });
  $('wdayDays').addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-value]');
    if (!b) return;
    wanted = b.dataset.value;
    pull();
  });
  new ResizeObserver(() => {
    if (!day || !box.clientWidth || (geo && geo.W === box.clientWidth)) return;
    draw();
    tell();
  }).observe(box);

  on('wolf', (w) => {
    if (!w.enabled) return;
    const more = known !== -1 && w.log.length > known;
    known = w.log.length;
    const live = failed || !wanted || wanted === w.today; // 前几天的不会再变
    if (!askedAt || (live && (more || Date.now() - askedAt >= (w.trading ? LIVE_MS : IDLE_MS)))) pull();
  });
})();
