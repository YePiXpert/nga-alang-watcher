/* 盘面：持仓与权限、关键价位、市场、信号、AI 研判。 */
(() => {
  'use strict';
  const { $, h, append, icon, paint, setText, syncList, segmented, run, toast, api, on, state, data, load, adopt } = App;
  const { num, fixed, comma, signed, pct, dir, yi, when } = App;

  const STATE_NAME = { UPTREND: '主升', ADJUST: '震荡', RISK: '防守' };
  const pick = (o) => (o && typeof o === 'object' ? o : {});
  const listOf = (v) => (Array.isArray(v) ? v.filter((x) => x && typeof x === 'object') : []);

  let showAll = false;
  let docTab = 'nightly';
  let signalKind = '';
  let signalsMore = false;
  let qa = [];
  try {
    qa = JSON.parse(sessionStorage.getItem('nga-qa') || '[]');
  } catch (e) {
    qa = [];
  }

  const change = (v) => h('span', { class: `num ${dir(v)}` }, pct(v));

  // ------------------------------------------------------------ 顶部：持仓与权限

  const fact = (name, value) => h('div', null, h('dt', null, name), h('dd', { class: 'num' }, value));
  /** 份数与金额：过百万改用「万」，窄屏一行也放得下。 */
  const amount = (v) => (num(v) >= 1e6 ? `${fixed(num(v) / 1e4, 1)}万` : comma(v));

  function heroLeft(s) {
    const snap = pick(s.snapshot);
    const sym = pick(snap.symbol);
    const pos = pick(snap.position);
    const d = pick(s.key_levels).digits ?? 3;
    const held = num(pos.shares) > 0;
    const pnl = pos.total_pnl ?? pos.pnl;
    return h(
      'div',
      null,
      h(
        'div',
        { class: 'hero-top' },
        h(
          'div',
          null,
          h('div', { class: 'hero-name' }, h('span', null, sym.name || '主标的'), h('span', { class: 'num muted' }, sym.short_code || '')),
          h('div', { class: `hero-price num ${dir(sym.chg_pct)}` }, fixed(sym.price, d), h('span', null, pct(sym.chg_pct)))
        ),
        held &&
          h(
            'div',
            { class: `hero-pnl ${dir(pnl)}` },
            h('span', { class: 'k' }, '持仓盈亏'),
            h('b', { class: 'num' }, signed(pnl, 2)),
            h('span', { class: 'p num' }, pct(pos.pnl_pct))
          )
      ),
      h(
        'dl',
        { class: 'facts' },
        held ? [fact('持有（份）', amount(pos.shares)), fact('成本', fixed(pos.cost_price, 4)), fact('市值（元）', amount(pos.total_market_value ?? pos.market_value))] : fact('持仓', '空仓'),
        fact('现金（元）', amount(pos.cash)),
        fact('最高', fixed(sym.high, d)),
        fact('最低', fixed(sym.low, d)),
        fact('成交额', yi(sym.amount_yi)),
        num(sym.turnover) !== null && fact('换手', `${fixed(sym.turnover)}%`)
      )
    );
  }

  function meter(g) {
    const pos = num(g.pos_pct);
    const cap = num(g.cap_pct);
    if (pos === null) return null;
    const clamp = (v) => `${Math.max(0, Math.min(100, v)).toFixed(1)}%`;
    const over = cap !== null && pos > cap;
    const capped = cap !== null && cap < 100;
    const short = (v) => String(Number(num(v).toFixed(1)));
    const money = num(g.over_value) >= 10000 ? `${fixed(g.over_value / 10000, 1)} 万元` : `${comma(g.over_value)} 元`;
    const text = [
      '当前仓位 ',
      h('b', { class: 'num' }, `${short(pos)}%`),
      over ? [`，超出 ${short(g.over_pct)} 个百分点`, num(g.over_value) > 0 && `，约 ${money}`] : capped ? '，在上限以内' : cap !== null && '，当前权限不限制仓位',
    ];
    return h(
      'div',
      { class: 'meter' },
      h(
        'div',
        { class: 'meter-track', role: 'img', 'aria-label': `仓位 ${short(pos)}%${capped ? `，上限 ${cap}%` : ''}` },
        h('i', { vars: { '--w': clamp(over ? cap : pos) } }),
        over && h('i', { class: 'over', vars: { '--from': clamp(cap), '--w': clamp(pos) } }),
        capped && h('div', { class: 'meter-cap', vars: { '--at': clamp(cap) } }, h('span', { class: 'num' }, `上限 ${cap}%`))
      ),
      h('p', { class: 'meter-text' }, text)
    );
  }

  function heroRight(s) {
    const reg = pick(pick(s.snapshot).regime);
    const g = pick(s.position_gauge);
    if (!reg.effective_state) return h('div', null, h('p', { class: 'muted' }, '还没有权限判定，扫描一次盘面后显示。'), meter(g));
    const why = (label, layer, text) =>
      text && h('li', null, h('span', null, label), h('span', null, layer ? `${STATE_NAME[layer] || layer}，` : '', text));
    const same = reg.stage && reg.stage === reg.symbol_stage && reg.index_state === reg.symbol_state;
    return h(
      'div',
      null,
      h(
        'div',
        { class: 'permit' },
        h('b', { data: { state: reg.effective_state } }, reg.state_label || STATE_NAME[reg.effective_state] || reg.effective_state),
        h('span', null, `仓位 ${reg.position_cap || '--'}`)
      ),
      meter(g),
      h(
        'ul',
        { class: 'reasons' },
        why(same ? '指数与标的' : '指数', reg.index_state, reg.stage),
        !same && why('标的', reg.symbol_state, reg.symbol_stage),
        why('风向标', reg.gauge_state, reg.gauge_note),
        num(reg.ma144) > 0 && why('牛熊线', '', ['上证距 MA144（', h('span', { class: 'num' }, fixed(reg.ma144, 1)), '）', h('span', { class: 'num' }, pct(reg.ma144_dist_pct))])
      )
    );
  }

  function extraHoldings(snap) {
    const rows = listOf(snap.extra_holdings);
    if (!rows.length) return null;
    return h(
      'ul',
      { class: 'quotes wide' },
      h('li', { class: 'q-head' }, ['辅助持仓', '盈亏', '现价', '今日'].map((t) => h('span', null, t))),
      rows.map((x) =>
        h(
          'li',
          null,
          h('span', { class: 'q-name' }, x.name || x.short_code),
          h('span', { class: `q-chg num ${dir(x.pnl)}` }, signed(x.pnl, 0)),
          h('span', { class: 'q-price num' }, num(x.price) > 0 ? fixed(x.price, 2) : '--'),
          h('span', { class: `q-chg num ${dir(x.chg_pct)}` }, pct(x.chg_pct)),
          h('span', { class: 'q-note num' }, `${comma(x.shares)} 股，成本 ${fixed(x.cost_price, 2)}${num(x.pnl_pct) === null ? '' : `，盈亏 ${pct(x.pnl_pct)}`}`)
        )
      )
    );
  }

  // ------------------------------------------------------------ 关键价位

  function ladder(s) {
    const t = pick(s.key_levels);
    const levels = listOf(t.levels);
    const box = $('ladder');
    const toggle = $('levelsToggle');
    toggle.hidden = !levels.length;
    if (!levels.length) {
      paint(box, 'none', () => h('li', { class: 'empty' }, '扫描一次盘面后，会把止损、成本、箱体、均线和黄金分割按价格排在这里。'));
      return;
    }
    setText(toggle, showAll ? '只看附近' : `全部 ${levels.length} 档`);
    toggle.setAttribute('aria-pressed', String(showAll));

    const rows = showAll ? levels : levels.filter((l) => l.primary);
    const above = rows.filter((l) => l.price > t.price);
    const below = rows.filter((l) => l.price <= t.price);
    const scale = Math.min(12, Math.max(1, ...rows.map((l) => Math.abs(l.dist_pct))));
    const own = new Set(['stop', 'cost', 'box']);

    paint(box, [t.price, showAll, rows, pick(pick(s.snapshot).symbol).chg_pct], () => {
      // 只有自己设定的线贴近或跌破时才用提醒色，均线贴近是常态
      const row = (l) =>
        h(
          'li',
          { class: own.has(l.kind) ? (l.near || l.broken ? 'own is-near' : 'own') : '' },
          h('span', { class: 'lv-price num' }, l.text),
          h('span', { class: 'lv-name' }, l.labels[0], l.broken && h('span', { class: 'tag tag-warn' }, '已跌破'), l.labels.length > 1 && h('em', null, l.labels.slice(1).join('、'))),
          h('span', { class: 'lv-bar', vars: { '--w': `${Math.max(2, Math.min(100, (Math.abs(l.dist_pct) / scale) * 100)).toFixed(0)}%` } }),
          h('span', { class: 'lv-dist num' }, pct(l.dist_pct))
        );
      return [
        above.map(row),
        h(
          'li',
          { class: 'now' },
          h('span', { class: 'lv-price num' }, fixed(t.price, t.digits)),
          h('span', null, '现价 ', change(pick(pick(s.snapshot).symbol).chg_pct)),
          h('span', { class: 'lv-dist' }, '距现价')
        ),
        below.map(row),
      ];
    });
  }

  /** 箱体、止损、止盈是怎么算的，和最近哪天买的、止损在哪。 */
  function lines(s) {
    const v = pick(s.lines);
    const rows = listOf(v.entries);
    $('linesNote').hidden = !v.note;
    setText($('linesNote'), v.note || '');
    $('linesFold').hidden = !rows.length;
    if (!rows.length) return;
    paint($('lines'), v, () => [
      App.wolf.table(['买进的那天', '止损价', '离现价'], rows.map((e) => [e.when, [e.stop, e.broken && h('span', { class: 'tag tag-warn' }, '已跌破')], pct(e.dist_pct)])),
      h('p', { class: 'note' }, v.how),
      listOf(v.words).map(App.wolf.quote),
    ]);
  }

  // ------------------------------------------------------------ 市场与做 T

  function quotes(s) {
    const snap = pick(s.snapshot);
    const tgt = pick(snap.targets);
    const idx = pick(snap.index);
    const gauge = pick(snap.gauge);
    const mv = pick(snap.market_volume);
    const closed = !!mv.is_closed;
    const drop = (q) => (num(q.pullback_from_high_pct) > 0 ? `日高回撤 ${fixed(q.pullback_from_high_pct)}%` : '');
    const rows = [
      idx.price && { q: idx, note: num(tgt.b_confirm_level) > 0 ? `站稳 ${tgt.b_confirm_level} 第 ${idx.consec_above_days || 0}/3 天` : '' },
      pick(snap.kc50).price && { q: snap.kc50, note: '' },
      gauge.price && {
        q: gauge,
        note: ['风向标', drop(gauge), num(gauge.est_amount_yi) ? `${closed ? '成交' : '预估'} ${yi(gauge.est_amount_yi)}` : ''].filter(Boolean).join('，'),
      },
      ...listOf(snap.weights).map((q) => ({ q, note: drop(q) })),
    ].filter(Boolean);

    const scale = Math.max(3, ...rows.map((r) => Math.abs(num(r.q.chg_pct) || 0)));
    paint($('quotes'), rows, () =>
      rows.length
        ? rows.map(({ q, note }) =>
            h(
              'li',
              null,
              h('span', { class: 'q-name' }, q.name || q.short_code),
              h('span', { class: 'q-bar', 'aria-hidden': 'true' }, h('i', { class: dir(q.chg_pct), vars: { '--w': `${((Math.abs(num(q.chg_pct) || 0) / scale) * 49).toFixed(1)}%` } })),
              h('span', { class: 'q-price num' }, fixed(q.price, 2)),
              h('span', { class: `q-chg num ${dir(q.chg_pct)}` }, pct(q.chg_pct)),
              note && h('span', { class: 'q-note' }, note)
            )
          )
        : h('li', { class: 'empty' }, '暂无行情')
    );
    setText(
      $('volumeNote'),
      num(mv.total_amount_yi)
        ? [`两市 ${yi(mv.total_amount_yi)}`, num(mv.delta_pct) === null ? '' : `较昨 ${pct(mv.delta_pct, 1)}`, mv.est_full_yi ? `预估 ${yi(mv.est_full_yi)}` : '', mv.vol_trend_label || '']
            .filter(Boolean)
            .join('，')
        : ''
    );

    const t = pick(snap.intraday_t);
    const sw = pick(snap.swing_protection);
    const rub = pick(sw.rubbing_line);
    const flag = (text) => h('span', { class: 'flag' }, text);
    const lines = [
      ['权限', t.t_permission && (/禁止|不/.test(t.t_permission) ? flag(t.t_permission) : t.t_permission)],
      ['黄白线', t.yellow_white_label],
      ['缺口', t.gap_note],
      ['禁买', listOf(t.forbid_redlines).map((r) => h('div', null, flag(r.label), r.advice && `，${r.advice}`))],
      ['机会', listOf(t.allow_signals).map((r) => h('div', null, r.label, r.advice && `，${r.advice}`))],
      ['卖点', t.low_open_gap_fail_sell && flag(`低开后 3 根 15 分钟线仍未回补缺口（${t.low_open_gap_fail_target || '标的'}）`)],
      ['追高', t.chase_5pct_redline && flag('当日涨幅已超 5%，禁止追买')],
      ['黄金分割', sw.fib_zone],
      ['利润保护', sw.ma5_profit_breached && flag('盈利单已跌破 5 日线')],
      ['揉搓线', rub.triggered && (rub.detail || rub.label)],
    ].filter(([, v]) => v && (!Array.isArray(v) || v.length));
    setText($('windowNote'), t.window_label || '');
    paint($('intraday'), [t, sw.fib_zone, sw.ma5_profit_breached, rub], () =>
      lines.length ? lines.map(([k, v]) => [h('dt', null, k), h('dd', null, v)]) : h('dd', { class: 'muted' }, '暂无数据')
    );
  }

  // ------------------------------------------------------------ 信号

  function parseAlert(a) {
    const m = /^\[([^\]]+)\]\s*(.*)$/.exec(String(a.title || ''));
    return {
      raw: a,
      kind: m ? m[1] : '提醒',
      title: m ? m[2] : a.title || '',
      body: String(a.body || '').split(/\n*🤖/)[0].trim(),
      ai: String(a.ai_brief || '').trim(),
      strong: a.level === 'timeSensitive',
      time: String(a.time || ''),
    };
  }

  function signals(s) {
    const all = listOf(pick(s.snapshot).alerts_today).map(parseAlert).reverse();
    const count = new Map();
    for (const a of all) count.set(a.kind, (count.get(a.kind) || 0) + 1);
    if (signalKind && !count.has(signalKind)) signalKind = '';
    const kinds = [...count.entries()].filter(([, n]) => n > 1).sort((a, b) => b[1] - a[1]).slice(0, 4);
    const chips = $('signalFilter');
    paint(chips, [signalKind, all.length, kinds], () =>
      kinds.length < 2
        ? []
        : [['', all.length], ...kinds].map(([k, n]) =>
            h('button', { class: 'chip', type: 'button', 'aria-pressed': String(signalKind === k), data: { kind: k } }, k || '全部', h('span', { class: 'num' }, n))
          )
    );

    const box = $('signals');
    const list = signalKind ? all.filter((a) => a.kind === signalKind) : all;
    const shown = signalsMore ? list : list.slice(0, 8);
    const rows = shown.map((a) => ({ a }));
    if (!list.length) rows.push({ note: '今天还没有触发信号。交易日 09:32–14:58 自动检测，同一规则不会反复提醒。' });
    if (list.length > shown.length) rows.push({ more: list.length - shown.length });
    syncList(box, rows, {
      key: (r) => (r.a ? `${r.a.time}${r.a.raw.key || r.a.raw.title}` : r.more ? 'more' : 'note'),
      sig: (r) => (r.a ? `${r.a.title}\u0001${r.a.ai}` : r.more || r.note),
      make: (r) => {
        if (r.note) return h('p', { class: 'empty' }, r.note);
        if (r.more) return h('button', { class: 'btn btn-quiet', type: 'button', data: { more: '1' } }, `再显示 ${r.more} 条`);
        const a = r.a;
        return h(
          'details',
          null,
          h(
            'summary',
            { class: a.strong ? 'is-strong' : '' },
            h('time', { class: 'num muted' }, a.time.length > 8 ? a.time.slice(11, 16) : a.time.slice(0, 5)),
            h('span', { class: 'sig-title' }, h('span', { class: 'sig-kind' }, a.kind), a.title),
            h('span', { class: 'sig-end' }, a.ai && h('span', { class: 'tag tag-accent', title: '附带 AI 研判' }, 'AI'), icon('down'))
          ),
          h('div', { class: 'sig-body' }, a.body, a.ai && h('div', { class: 'sig-ai' }, a.ai))
        );
      },
    });
  }

  // ------------------------------------------------------------ AI 文档

  const pairList = (rows) =>
    h(
      'dl',
      { class: 'checks' },
      rows.map(([k, v, tag]) => h('div', null, h('dt', null, k), h('dd', null, tag && h('span', { class: 'tag tag-warn' }, tag), v)))
    );

  const foldList = (title, body) => h('details', { class: 'fold' }, h('summary', null, title, icon('down')), body);

  function candList(title, items, note) {
    if (!items.length) return null;
    return [
      h('h3', { class: 'cands-title' }, `${title} ${items.length} 只`),
      note && h('p', { class: 'note' }, note),
      h(
        'ul',
        { class: 'cands' },
        items.map((c) =>
          h(
            'li',
            null,
            h('h4', null, c.name, h('span', { class: 'num muted' }, c.short_code), c.days && h('span', { class: 'tag' }, `等第${c.days === 1 ? '二' : '三'}天开板`)),
            h('p', { class: 'num lead' }, `收盘 ${fixed(c.close)}，次日跌停价 ${fixed(c.next_dt_price)}`),
            pairList([
              ...listOf(c.checks).map((k, i) => [`${i + 1} ${k.label}`, k.text, k.ok === null && '你来定']),
              ['参考', [`换手 ${fixed(c.turnover)}%`, c.kind].filter(Boolean).join('，')],
              ...(c.lhb_brief ? [['龙虎榜', c.lhb_brief]] : []),
            ])
          )
        )
      ),
    ];
  }

  function screenerDoc(r) {
    const full = listOf(r.candidates);
    const ask = listOf(r.to_judge);
    const others = listOf(r.others);
    const unread = others.filter((c) => c.unread).map((c) => c.name);
    const playbook = (r.playbook || []).filter(Array.isArray);
    const original = r.original || [];
    const env = pick(r.sentiment);
    const out = Object.entries(pick(r.rejected)).sort((a, b) => b[1] - a[1]);
    return [
      h(
        'p',
        null,
        `跌停池 ${r.pool_total || 0} 只，`,
        `${full.length ? `符合 ${full.length} 只` : '没有符合的'}${ask.length ? `，要你定 ${ask.length} 只` : ''}。`,
        full.length + ask.length + unread.length === 0 && '次日不用盯。'
      ),
      unread.length > 0 && h('p', { class: 'flag' }, `日K没取到，没核对，自己看一眼：${unread.join('、')}`),
      r.partial_day && h('p', { class: 'flag' }, '还没收盘，今天的量没走完，缩量看着会比实际好，收盘后再看一遍。'),
      env.summary && h('p', { class: 'muted' }, env.summary),
      candList('符合', full),
      candList('你来定', ask, '标出来的那条程序判不了，你看过再决定。其余几条都对上了。'),
      full.length + ask.length > 0 && playbook.length > 0 && [h('h3', { class: 'cands-title' }, '怎么做，他的原话'), pairList(playbook)],
      h(
        'div',
        { class: 'folds' },
        others.length > 0 &&
          foldList(
            `没列出来的 ${others.length} 只，各差在哪`,
            h('ul', { class: 'whynot' }, others.map((c) => h('li', null, h('b', null, c.name), h('span', { class: 'num muted' }, c.short_code), h('span', { class: 'num' }, c.gap))))
          ),
        original.length > 0 && foldList('阿狼的原文', original.map((t, i) => h('p', null, `${i + 1}　${t}`))),
        (r.basis || []).length > 0 && foldList('程序怎么判的', r.basis.map((t) => h('p', null, t)))
      ),
      out.length > 0 && h('div', { class: 'tally' }, out.map(([k, n]) => h('span', null, `${k} `, h('span', { class: 'num' }, `${n} 只`)))),
      h('p', { class: 'note' }, '边缘打野模块，不计入主仓权限。只做机械核对，不构成投资建议。'),
    ];
  }

  const DOCS = {
    nightly: {
      get: (s) => pick(s.nightly_review),
      has: (d) => !!d.content,
      meta: (d) => [d.date && `${App.dayName(d.date)}复盘`, `参考阿狼近 ${d.days || 5} 日 ${d.alang_count || 0} 条发言`, d.model, d.generated_at && `${when(d.generated_at)} 生成`],
      body: (d) => App.doc(d.blocks, d.content),
      empty: (s) => `还没有复盘。交易日 ${pick(s.config).nightly_review_time || '20:30'} 自动生成，也可以现在生成。`,
      make: '生成复盘',
      busy: '正在生成，约需一两分钟…',
      act: (push) => api('/api/sentinel/nightly-review', { push }).then((r) => (adopt('sentinel', r.sentinel), r)),
    },
    digest: {
      get: (s) => pick(s.ai_summary),
      has: (d) => !!d.content,
      meta: (d) => [d.slot, d.sample_count && `${d.sample_count} 条楼友发言`, d.model, d.generated_at && `${when(d.generated_at)} 生成`, d.market_snapshot],
      body: (d) => App.doc(d.blocks, d.content),
      empty: () => '还没有盘中解读。会结合全楼发言、盘面与你的持仓来写。',
      make: '生成解读',
      busy: '正在分析…',
      act: (push) =>
        api('/api/crowd/ai-summary', { push }).then(async (r) => {
          adopt('crowd', r.crowd);
          await load('sentinel', true);
          return r;
        }),
    },
    screener: {
      get: (s) => pick(s.screener),
      has: (d) => !!d.generated_at,
      meta: (d) => [d.date && `${App.dayName(d.date)}`, d.generated_at && `${when(d.generated_at)} 筛选`],
      body: screenerDoc,
      empty: (s) => `还没有筛选结果。交易日 ${pick(s.screener_config).run_time || '20:05'} 自动筛选，也可以现在运行。`,
      make: '运行筛选',
      busy: '正在扫描全市场…',
      act: (push) => api('/api/sentinel/screener', { push }).then((r) => (adopt('sentinel', r.sentinel), r)),
    },
  };

  function docs(s) {
    const D = DOCS[docTab];
    const d = D.get(s);
    const has = D.has(d);
    setText($('docMeta'), has ? D.meta(d).filter(Boolean).join('，') : '');
    paint($('docBody'), [docTab, has, d.generated_at, d.content, has ? '' : D.empty(s)], () => (has ? D.body(d) : h('p', { class: 'empty' }, D.empty(s))));
    paint($('docActions'), [docTab, has], () => {
      const go = (push) => (ev) =>
        run(ev.currentTarget, D.busy, async () => {
          const res = await D.act(push);
          toast(res.message);
        });
      return [
        h('button', { class: 'btn', type: 'button', onclick: go(false) }, h('span', { class: 'btn-label' }, has ? '重新生成' : D.make)),
        h('button', { class: 'btn', type: 'button', onclick: go(true) }, h('span', { class: 'btn-label' }, '生成并推手机')),
      ];
    });
  }

  // ------------------------------------------------------------ 问 AI

  function quickPrompts(s) {
    const snap = pick(s.snapshot);
    const names = [pick(snap.position).shares > 0 && (pick(snap.symbol).short_code || pick(snap.symbol).name), ...listOf(snap.extra_holdings).map((x) => x.name || x.short_code)].filter(Boolean);
    return ['现在是真突破还是圣诞树？', names.length ? `${names.join('和')} 现在该怎么动？` : '现在适合建仓吗？', '结合阿狼最新发言，点评当前盘面与风向标'];
  }

  function renderQa() {
    syncList($('askLog'), qa.slice().reverse(), {
      key: (x) => x.id,
      sig: (x) => `${x.q}${x.at || ''}${x.error || ''}`,
      make: (x) =>
        h(
          'article',
          null,
          h('h3', null, x.q),
          x.error ? h('p', { class: 'flag' }, x.error) : x.answer ? [App.doc(x.blocks, x.answer), h('p', { class: 'note' }, [x.model, when(x.at)].filter(Boolean).join('，'))] : h('p', { class: 'muted' }, '正在分析盘面与近几日发言…')
        ),
    });
  }

  function ask(question) {
    const q = question.trim();
    if (!q) {
      $('askInput').focus();
      return;
    }
    run($('askBtn'), '思考中…', async () => {
      const item = { id: Date.now(), q };
      qa.push(item);
      renderQa();
      try {
        const res = await api('/api/sentinel/ask', { question: q });
        Object.assign(item, { answer: res.reply.answer, blocks: res.reply.blocks, model: res.reply.model, at: res.reply.asked_at });
        $('askInput').value = '';
      } catch (err) {
        item.error = err.message;
        if (err.status === 401) throw err;
      }
      qa = qa.slice(-10);
      try {
        sessionStorage.setItem('nga-qa', JSON.stringify(qa.filter((x) => x.answer)));
      } catch (e) {
        /* 存不下就只留在本页 */
      }
      renderQa();
    });
  }

  // ------------------------------------------------------------ 组装

  /** 快照时间：盘中长时间没更新时提醒。 */
  function snapNote(s) {
    const at = String(pick(s.snapshot).updated_at || '');
    const el = $('snapNote');
    if (!at) {
      setText(el, '还没有盘面数据');
      return;
    }
    const st = state.pulse ? state.pulse.status : {};
    const toMs = (x) => Date.parse(`${String(x).replace(' ', 'T')}+08:00`);
    const age = Math.max(0, (toMs(st.server_time || at) - toMs(at)) / 60000);
    const live = st.status_mode === 'trading' || st.status_mode === 'burst';
    const stale = live && age > 5;
    setText(el, `更新于 ${when(at)}${stale ? `，已 ${Math.round(age)} 分钟没有更新` : ''}`);
    el.classList.toggle('flag-text', stale);
  }

  function render() {
    const s = data.sentinel;
    if (!s) return;
    const snap = pick(s.snapshot);
    snapNote(s);
    const heroSig = [snap.symbol, snap.position, snap.regime, snap.extra_holdings, s.position_gauge];
    paint($('hero'), heroSig, () =>
      num(pick(snap.symbol).price) > 0
        ? [heroLeft(s), heroRight(s), extraHoldings(snap)]
        : h('p', { class: 'empty wide' }, pick(s.config).enabled === false ? '盘面哨兵已关闭，可以在「设置 → 盘中提醒」打开。' : '还没有盘面数据，点「重新扫描」获取一次。')
    );
    ladder(s);
    lines(s);
    quotes(s);
    signals(s);
    docs(s);
    paint($('askQuick'), quickPrompts(s), () => quickPrompts(s).map((q) => h('button', { class: 'chip', type: 'button', data: { ask: q } }, q)));
    renderQa();
  }

  $('levelsToggle').addEventListener('click', () => {
    showAll = !showAll;
    if (data.sentinel) ladder(data.sentinel);
  });
  $('signalFilter').addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-kind]');
    if (!b) return;
    signalKind = b.dataset.kind;
    signalsMore = false;
    signals(data.sentinel);
  });
  $('signals').addEventListener('click', (ev) => {
    if (!ev.target.closest('[data-more]')) return;
    signalsMore = true;
    signals(data.sentinel);
  });
  $('askForm').addEventListener('submit', (ev) => {
    ev.preventDefault();
    ask($('askInput').value);
  });
  $('askQuick').addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-ask]');
    if (b) ask(b.dataset.ask);
  });
  $('scanBtn').addEventListener('click', (ev) =>
    run(ev.currentTarget, '正在扫描…', async () => {
      const res = await api('/api/sentinel/refresh', {});
      adopt('sentinel', res.sentinel);
      toast(res.message);
    })
  );
  const docSeg = segmented($('docTabs'), (v) => {
    docTab = v;
    docs(data.sentinel);
  });
  const partSeg = segmented($('marketTabs'), (v) => {
    location.replace(`#/market/${v}`);
  });

  on('sentinel', () => state.view === 'market' && render());
  on('pulse', () => state.view === 'market' && data.sentinel && snapNote(data.sentinel));

  App.views = App.views || {};
  App.views.market = {
    title: '盘面',
    needs: ['sentinel'],
    show(arg) {
      const part = ['levels', 'market', 'signals', 'ai'].includes(arg) ? arg : 'levels';
      $('marketGrid').dataset.tab = part;
      partSeg.set(part);
      docSeg.set(docTab);
      render();
    },
  };
})();
