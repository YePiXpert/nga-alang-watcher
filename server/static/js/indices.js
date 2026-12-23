/* 指数实时对比：几个宽基指数并排，和选定的基准比强弱；下面是突然放量的指数基金。盘中每 3 秒更新，页面不可见时停。 */
(() => {
  'use strict';
  const { $, h, setText, paint, segmented, toast, api, state } = App;
  const { num, fixed, pct, signed, dir, yi } = App;

  const LIVE_MS = 3000;
  const IDLE_MS = 60000;
  const LATEST = 4; // 先列最近几次，更早的收起来
  const box = $('idxRows');
  const nodes = new Map();
  let board = null;
  let byStrength = false;
  let timer = 0;
  let pulling = false;
  let edits = 0;
  let saving = 0;
  let offline = false;

  const visible = () => state.view === 'indices' && !document.hidden;

  // ------------------------------------------------------------ 一行

  function makeRow(code) {
    const v = {};
    const val = (key, cls = 'num') => (v[key] = h('b', { class: cls }));
    const more = (key, label) => h('span', { role: 'cell' }, h('em', null, label), val(key));
    v.bar = h('i');
    v.tag = h('span', { class: 'tag' }, '基准');
    v.late = h('span', { class: 'tag tag-warn' });
    v.set = h('button', { class: 'btn btn-xs', type: 'button', data: { base: code } }, '设为基准');
    v.name = h('span');
    const row = h(
      'div',
      { class: 'idx-row', role: 'row' },
      h('span', { class: 'idx-name', role: 'rowheader' }, v.name, v.tag, v.late),
      h('span', { class: 'idx-price', role: 'cell' }, val('price')),
      h('span', { class: 'idx-chg', role: 'cell' }, val('chg')),
      h('span', { class: 'idx-gap', role: 'cell' }, h('em', null, '比基准'), h('span', { class: 'q-bar', 'aria-hidden': 'true' }, v.bar), val('gap')),
      h('span', { class: 'idx-more', role: 'presentation' }, more('d5', '5日'), more('d20', '20日'), more('ytd', '今年'), more('amount', '成交'), more('ratio', '量比')),
      h('span', { class: 'idx-set', role: 'cell' }, v.set)
    );
    row._v = v;
    return row;
  }

  function fill(row, r, scale) {
    const v = row._v;
    const put = (el, text, value) => {
      setText(el, text);
      el.className = `num ${dir(value)}`.trim();
    };
    const isBase = r.code === board.base;
    row.classList.toggle('is-base', isBase);
    v.tag.hidden = !isBase;
    v.set.hidden = isBase;
    v.late.hidden = !r.late;
    setText(v.late, r.late ? (r.time ? `停在 ${r.time.slice(0, 5)}` : '没取到') : '');
    setText(v.name, r.name);
    const before = row._price;
    if (num(before) !== null && num(r.price) !== null && before !== r.price) {
      // 价格变了就闪一下底色
      const cls = r.price > before ? 'tick-up' : 'tick-down';
      const cell = v.price.parentNode;
      cell.classList.remove('tick-up', 'tick-down');
      void cell.offsetWidth;
      cell.classList.add(cls);
    }
    row._price = r.price;
    setText(v.price, fixed(r.price));
    put(v.chg, pct(r.chg_pct), r.chg_pct);
    put(v.gap, isBase ? '' : signed(r.gap), r.gap);
    v.bar.className = dir(r.gap);
    v.bar.style.setProperty('--w', `${((Math.abs(num(r.gap) || 0) / scale) * 49).toFixed(1)}%`);
    put(v.d5, pct(r.chg_5d, 1), r.chg_5d);
    put(v.d20, pct(r.chg_20d, 1), r.chg_20d);
    put(v.ytd, pct(r.chg_ytd, 1), r.chg_ytd);
    setText(v.amount, yi(r.amount_yi));
    setText(v.ratio, fixed(r.volume_ratio));
  }

  // ------------------------------------------------------------ 整张表

  function lead(rows) {
    const live = rows.filter((r) => num(r.chg_pct) !== null).sort((a, b) => b.chg_pct - a.chg_pct);
    if (live.length < 2) return [];
    const [top, low] = [live[0], live[live.length - 1]];
    const one = (r) => [r.name, ' ', h('b', { class: `num ${dir(r.chg_pct)}` }, pct(r.chg_pct))];
    return ['最强 ', one(top), '，最弱 ', one(low), '，相差 ', h('b', { class: 'num' }, fixed(top.chg_pct - low.chg_pct)), ' 个百分点'];
  }

  function note() {
    if (offline) return ['连不上服务器，数字停在上一次。', true];
    if (!board) return ['正在取行情…', false];
    if (!board.updated_at) return ['行情没取到，稍后自动重试。', true];
    return [board.live ? `${board.updated_at}，每 3 秒更新` : `${board.status}，${board.updated_at}`, false];
  }

  function render() {
    const [text, bad] = note();
    setText($('idxNote'), text);
    $('idxNote').classList.toggle('flag-text', bad);
    if (!board) return;
    renderBursts();
    const rows = byStrength ? [...board.rows].sort((a, b) => (num(b.chg_pct) ?? -99) - (num(a.chg_pct) ?? -99)) : board.rows;
    paint($('idxLead'), rows.map((r) => [r.name, r.chg_pct]), () => lead(rows));
    const base = board.rows.find((r) => r.code === board.base);
    setText($('idxGapHead'), `比${base ? base.name : '基准'}`);
    const scale = Math.max(1, ...rows.map((r) => Math.abs(num(r.gap) || 0)));
    const keep = new Set(rows.map((r) => r.code));
    for (const [code, node] of nodes) {
      if (keep.has(code)) continue;
      node.remove();
      nodes.delete(code);
    }
    rows.forEach((r, i) => {
      if (!nodes.has(r.code)) nodes.set(r.code, makeRow(r.code));
      const node = nodes.get(r.code);
      if (box.children[i] !== node) box.insertBefore(node, box.children[i] || null);
      fill(node, r, scale);
    });
    paint($('idxBase'), [board.base, board.rows.map((r) => r.code)], () =>
      board.rows.map((r) => h('option', { value: r.code, selected: r.code === board.base }, r.name))
    );
    if (!saving) $('idxBase').value = board.base;
    paint($('idxPool'), board.pool, () =>
      board.pool.map((p) => h('button', { class: 'chip', type: 'button', 'aria-pressed': String(p.on), data: { code: p.code } }, p.name))
    );
  }

  // ------------------------------------------------------------ 突然放量的指数基金

  const when = (r) => (r.live ? `${r.from} 起` : r.from === r.to ? r.from : `${r.from}–${r.to}`);

  function burst(r) {
    const bar = h('i');
    bar.style.setProperty('--w', `${num(r.buy_pct) || 0}%`);
    return h(
      'li',
      null,
      h('span', { class: 'burst-name' }, h('b', null, r.name), r.kind && h('span', { class: 'tag' }, r.kind), r.live && h('span', { class: 'tag tag-warn' }, '正在放量')),
      h(
        'span',
        { class: 'burst-more' },
        h('span', { class: 'num' }, when(r)),
        h('span', { class: 'burst-times' }, `平时的 ${r.times} 倍`),
        h('span', { class: 'burst-side' }, num(r.buy_pct) !== null && [h('span', { class: 'share', 'aria-hidden': 'true' }, bar), `主动买 ${r.buy_pct}%`])
      ),
      h('span', { class: 'burst-amount' }, h('em', null, '成交'), h('b', { class: 'num' }, yi(r.amount_yi))),
      h('span', { class: 'burst-move' }, h('em', null, '价格'), h('b', { class: `num ${dir(r.move_pct)}` }, pct(r.move_pct)))
    );
  }

  function burstNote(b) {
    if (b.failed) return ['行情没取到，稍后自动重试。', true];
    if (!b.day) return ['正在读今天的成交…', false];
    const day = b.today ? '今天' : `${Number(b.day.slice(4, 6))} 月 ${Number(b.day.slice(6))} 日`;
    return [b.rows.length ? `盯着 ${b.count} 只，${day} ${b.rows.length} 次` : `盯着 ${b.count} 只，${day}还没有突然放量的`, false];
  }

  function renderBursts() {
    const b = board && board.bursts;
    if (!b) return;
    const [text, bad] = burstNote(b);
    setText($('burstNote'), text);
    $('burstNote').classList.toggle('flag-text', bad);
    const live = b.rows.filter((r) => r.live);
    const older = b.rows.slice(LATEST);
    paint($('burstRows'), b.rows.slice(0, LATEST), () => b.rows.slice(0, LATEST).map(burst));
    paint($('burstOld'), older, () => older.map(burst));
    $('burstFold').hidden = !older.length;
    if (!saving) $('burstPush').checked = b.push;
    setText($('burstMore'), `更早的 ${older.length} 次`);
    $('burstLead').hidden = !live.length;
    paint($('burstLead'), live, () =>
      live.map((r) =>
        h('span', null, h('b', null, r.name), `${r.from} 起突然放量，成交 `, h('b', { class: 'num' }, yi(r.amount_yi)), num(r.buy_pct) === null ? '' : `，${r.buy_pct}% 是主动买`)
      )
    );
  }

  // ------------------------------------------------------------ 取数与操作

  // 收盘后一分钟才取一次；基金异动还没读完时例外，过几秒就再来
  function waitMs() {
    const b = board && board.bursts;
    const unread = b && (b.reading || (!b.day && !b.failed));
    return offline || !board || board.live || unread ? LIVE_MS : IDLE_MS;
  }

  async function pull() {
    clearTimeout(timer);
    timer = 0;
    if (pulling || !visible()) return;
    pulling = true;
    const mine = edits;
    try {
      const res = await api('/api/index-compare');
      if (mine === edits) board = res.board; // 途中改过设置，这份就是旧的
      offline = false;
    } catch (err) {
      if (err.status === 401) return;
      offline = true;
    } finally {
      pulling = false;
    }
    render();
    if (visible()) timer = setTimeout(pull, waitMs());
  }

  async function save(change) {
    edits += 1;
    saving += 1; // 存好之前，刚拨的开关和下拉不要被旧数据弹回去
    try {
      board = (await api('/api/index-compare', change)).board;
    } catch (err) {
      if (err.status !== 401) toast(err.message, 'bad');
    }
    saving -= 1;
    render();
  }

  const wake = () => visible() && !timer && pull();

  $('idxBase').addEventListener('change', (ev) => save({ base: ev.target.value }));
  box.addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-base]');
    if (b) save({ base: b.dataset.base });
  });
  $('burstPush').addEventListener('change', (ev) => save({ burst_push: ev.target.checked }));
  $('idxPool').addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-code]');
    if (!b || !board) return;
    const on = new Set(board.pool.filter((p) => p.on).map((p) => p.code));
    if (!on.delete(b.dataset.code)) on.add(b.dataset.code);
    save({ codes: [...on] });
  });
  segmented($('idxSort'), (v) => {
    byStrength = v === 'strength';
    render();
  });
  document.addEventListener('visibilitychange', wake);

  App.views = App.views || {};
  App.views.indices = {
    title: '指数',
    needs: [],
    show() {
      render();
      pull();
    },
  };
})();
