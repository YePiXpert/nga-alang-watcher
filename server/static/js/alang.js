/* AI 阿狼：现在怎么看、在等什么条件、提醒过什么；点开能看到依据的是他哪天的哪句原话。分时图在 alangday.js。
   条件由服务器每 3 秒看一次，这里跟着刷新；页面不可见时停。 */
(() => {
  'use strict';
  const { $, h, icon, paint, setText, syncList, run, toast, api, on, emit, state } = App;
  const { num, pct, dir } = App;

  const LIVE_MS = 3000;
  const IDLE_MS = 60000;
  const STALE_MS = 15000; // 这么久没拿到新的，就说停住了
  const GIVE_UP_MS = 20000; // 一次请求等这么久没回音，不等了，重新要
  let wolf = null;
  let timer = 0;
  let turn = 0;
  let sentAt = 0; // 正在等的那次请求是什么时候发的
  let gotAt = 0; // 上一次拿到数据，或者刚回到这一页
  let edits = 0;
  let saving = 0;
  let offline = false;

  const visible = () => state.view === 'alang' && !document.hidden;
  const day = (at) => `${Number(at.slice(5, 7))}月${Number(at.slice(8, 10))}日`;
  // 盯盘专用的那家今天答了几次；它没答上来的时候，说清是换了人在答
  const fastWords = (f) => (f ? `${f.name} 答了 ${f.calls} 次${f.why ? `（刚才它没答上来：${f.why}，换平时那家答）` : ''}，` : '');

  // ------------------------------------------------------------ 小件

  /** 他的原话，由服务器按楼号取，不经过 AI。 */
  const quote = (q) => q && h('blockquote', { class: 'quote wolf-quote' }, q.q, h('span', { class: 'note num' }, `${day(q.at)} ${q.at.slice(11, 16)}，${q.src}`));

  /** 现在是多少；只有「是、不是」两种的，说满足没满足就够了。 */
  const nowIs = (c) =>
    c.now && h('span', { class: `num${c.ok ? ' is-ok' : ''}` }, c.plain ? (c.ok ? '已满足' : '没满足') : c.ok ? `已满足（${c.now}）` : `现在 ${c.now}`, c.close && !c.ok && '，收盘才算数');
  const cond = (c) => h('span', { class: 'wolf-cond' }, h('span', null, c.text), nowIs(c));

  /** 门槛怎么算是程序定的，和他的话分开写。 */
  const how = (parts) => {
    const notes = parts.filter((c) => c.note);
    return notes.length > 0 && h('div', { class: 'note wolf-how' }, h('p', null, '怎么算是程序定的，不是他说的：'), notes.map((c) => h('p', null, `${c.text}：${c.note}。`)));
  };

  const STATES = [
    ['做T', 't', { 可以买: 'tag-accent', 可以接回: 'tag-accent', 该卖了: 'tag-warn' }],
    ['买入', 'buy', { 到了: 'tag-accent' }],
  ];

  // ------------------------------------------------------------ 现在怎么看

  const risks = () => wolf.risk.map((r) => h('details', { class: 'wolf-why', data: { key: r.name } }, h('summary', { class: 'wolf-risk' }, `小心：${r.name}`, icon('down')), h('p', null, r.note), quote(r.quote)));

  function now(v) {
    if (!v) return [h('p', { class: 'muted' }, '开盘后一分钟给出第一次判断。'), risks()];
    const today = v.at.slice(0, 10) === wolf.today; // 不是今天的，不能看着像现在的
    return [
      !today && h('p', { class: 'note' }, '上一个交易日的判断，开盘后一分钟换新的'),
      h('p', { class: 'wolf-say' }, v.say),
      today && h('dl', { class: 'wolf-states' }, STATES.map(([name, key, tone]) => h('div', null, h('dt', null, name), h('dd', { class: `tag ${tone[v[key]] || ''}` }, v[key])))),
      today && v.note && h('p', { class: 'wolf-miss' }, v.note),
      today && v.miss && h('p', { class: 'wolf-miss' }, `买入还差：${v.miss}`),
      risks(), // 程序自己看到的，AI 今天还没判断也照说
      h(
        'details',
        { class: 'wolf-why', data: { key: 'why' } },
        h('summary', null, `${today ? '' : `${day(v.at)} `}${v.at.slice(11, 16)} 的判断，点开看依据`, icon('down')),
        v.look && h('p', null, v.look),
        v.doubt && h('p', { class: 'flag' }, '这句话里有数字对不上盘面，别照着数字做。'),
        v.quotes.map(quote),
        v.odd.length > 0 && [h('p', { class: 'flag' }, '下面这条和他以前反复说的相反，可能是故意写反的，先没采用：'), v.odd.map(quote)]
      ),
    ];
  }

  // ------------------------------------------------------------ 在等的条件

  const PLAN_STATE = { 到了: 'tag-accent', 没到: '' };
  function plan(p) {
    return h(
      'details',
      { class: p.state === '等着' ? '' : 'is-done' },
      h(
        'summary',
        null,
        h('span', null, p.by && h('b', { class: 'num' }, `${p.by} 前`), p.parts.map(cond), h('span', { class: 'wolf-do' }, p.do)),
        h('span', { class: 'sig-end' }, p.state !== '等着' && h('span', { class: `tag ${PLAN_STATE[p.state]}` }, p.state === '到了' ? `${p.hit} 到了` : '过点没到'), icon('down'))
      ),
      h('div', { class: 'wolf-more' }, p.else && h('p', null, `到点没等到：${p.else}`), quote(p.quote), how(p.parts))
    );
  }

  /** 按「做T买点、做T卖点、买入……」分开，每类前面加一行小标题。 */
  const byKind = (board) => board.flatMap((b, i) => (b.kind && b.kind !== board[i - 1]?.kind ? [{ head: b.kind }, b] : [b]));

  function boardRow(b) {
    if (b.head) return h('h4', null, b.head);
    const one = b.parts.length === 1; // 只有一条的，名字就是条件，不写两遍
    return h(
      'details',
      null,
      h(
        'summary',
        null,
        h('span', null, one ? h('span', { class: 'wolf-cond' }, h('b', null, b.name), !b.parts[0].plain && nowIs(b.parts[0])) : [h('b', null, b.name), b.parts.map(cond)]),
        h('span', { class: 'sig-end' }, h('span', { class: `tag ${b.ok ? 'tag-accent' : ''}` }, b.ok ? '到了' : '没到'), icon('down'))
      ),
      h('div', { class: 'wolf-more' }, one && h('p', null, `程序看的是：${b.parts[0].text}`), b.note && h('p', null, b.note), quote(b.quote), how(b.parts))
    );
  }

  // ------------------------------------------------------------ 提醒过的

  function after(a) {
    const one = (label, v) => num(v) !== null && [label, h('b', { class: `num ${dir(v)}` }, pct(v))];
    const parts = [one('半小时后 170 ', a.half), one('到收盘 ', a.close)].filter(Boolean);
    return parts.length > 0 && h('span', { class: 'wolf-after' }, parts.map((p, i) => [i > 0 && '，', p]));
  }

  const logRow = (r) =>
    h(
      'details',
      null,
      h(
        'summary',
        null,
        h('span', null, h('time', { class: 'num' }, r.at), h('b', null, r.head), h('span', { class: 'wolf-do' }, r.text), after(r.after)),
        h('span', { class: 'sig-end' }, (r.lost || r.quiet) && h('span', { class: `tag ${r.lost ? 'tag-warn' : ''}` }, r.lost ? '没推出去' : '太多了，没推'), icon('down'))
      ),
      h('div', { class: 'wolf-more' }, quote(r.quote))
    );

  // ------------------------------------------------------------ 整块

  function note() {
    if (offline || (wolf && wolf.enabled && wolf.trading && Date.now() - gotAt > STALE_MS)) return [`连不上服务器${wolf && wolf.at ? `，停在 ${wolf.at}` : ''}`, true];
    if (!wolf) return ['', false];
    if (!wolf.enabled) return ['没有打开', false];
    if (!wolf.ready) return ['规矩文件读不了，不能判断。', true];
    if (!wolf.key) return ['还没填 AI 密钥，只盯条件，不做判断。', true];
    if (!wolf.running) return ['监控没有启动，现在不看盘。', true];
    if (wolf.trading && wolf.problem) return [wolf.problem, true];
    if (wolf.live && !wolf.posting) return [`${wolf.at}，盘面照看，他的新发言没在更新，去「设置」里看监控账号`, true];
    if (wolf.live) return [`${wolf.at}，${wolf.checking ? '说法要变，正在复核' : wolf.asking ? '正在重看' : '每 3 秒盯一次'}`, false];
    return [wolf.trading ? '正在读行情…' : '不在交易时间，开盘接着看', false];
  }

  function render() {
    const [text, bad] = note();
    setText($('wolfNote'), text);
    $('wolfNote').classList.toggle('flag-text', bad);
    if (!wolf) return;
    $('wolfOff').hidden = wolf.enabled;
    for (const id of ['wolfNow', 'wolfDay', 'wolfSide']) $(id).hidden = !wolf.enabled;
    $('wolf').classList.toggle('is-off', !wolf.enabled);
    if (!saving) $('wolfPush').checked = wolf.push;
    if (!wolf.enabled) {
      $('wolfBought').hidden = true;
      return;
    }
    const folds = () => [...$('wolfNow').querySelectorAll('details')];
    const open = folds().filter((d) => d.open).map((d) => d.dataset.key); // 正看着依据的，换了新判断也还开着
    if (paint($('wolfNow'), [wolf.view, wolf.today, wolf.risk], () => now(wolf.view))) for (const d of folds()) d.open = open.includes(d.dataset.key);
    const b = wolf.bought;
    $('wolfBought').hidden = !b;
    if (b) paint($('wolfBought'), b, () => [
      `${b.date === wolf.today ? '' : `${day(b.date)} `}${b.at} 提醒过做T买入，当时 170 是 `,
      h('span', { class: 'num' }, b.price.toFixed(3)),
      num(b.gain) !== null && ['，现在 ', h('b', { class: `num ${dir(b.gain)}` }, pct(b.gain))],
    ]);
    syncList($('wolfPlans'), wolf.plans, { key: (p) => p.parts.map((c) => c.text).join(), sig: JSON.stringify, make: plan });
    $('wolfWait').hidden = !wolf.plans.length;
    const done = wolf.board.filter((b) => b.ok).length;
    $('wolfBoardFold').hidden = !wolf.board.length;
    setText($('wolfBoardNote'), wolf.live ? `${done} / ${wolf.board.length} 到了` : '上次看盘时的'); // 没在看盘，到没到都是旧的
    syncList($('wolfBoard'), byKind(wolf.board), { key: (b) => b.head || b.name, sig: JSON.stringify, make: boardRow });
    $('wolfLogFold').hidden = !wolf.log.length;
    setText($('wolfLogNote'), `${wolf.log.length} 次`);
    syncList($('wolfLog'), wolf.log, { key: (r) => r.id, sig: JSON.stringify, make: logRow });
    setText($('wolfCost'), `今天问了 AI ${wolf.spent.calls} 次，${fastWords(wolf.fast)}大约花了 ${wolf.spent.yuan.toFixed(2)} 元。`);
    setText($('wolfFrom'), `依据是他说过的 ${wolf.rules} 条规矩（收到 ${wolf.rules_to ? day(wolf.rules_to) : '--'}）和他最近两周的发言。`);
  }

  async function pull() {
    clearTimeout(timer);
    timer = 0;
    if (!visible() || (sentAt && Date.now() - sentAt < GIVE_UP_MS)) return;
    turn += 1;
    sentAt = Date.now();
    const [mine, edit] = [turn, edits];
    try {
      const res = await api('/api/alang');
      if (mine !== turn) return; // 等太久，已经重新要过了
      if (edit === edits) wolf = res.alang; // 途中拨过开关，这份就是旧的
      gotAt = Date.now();
      offline = false;
    } catch (err) {
      if (mine !== turn || err.status === 401) return;
      offline = true;
    } finally {
      if (mine === turn) sentAt = 0;
    }
    render();
    if (wolf && !offline) emit('wolf', wolf);
    if (visible()) timer = setTimeout(pull, offline || !wolf || (wolf.enabled && wolf.trading) ? LIVE_MS : IDLE_MS);
  }

  async function save(change) {
    edits += 1;
    saving += 1;
    try {
      wolf = (await api('/api/alang', change)).alang;
    } catch (err) {
      if (err.status !== 401) toast(err.message, 'bad');
    }
    saving -= 1;
    render();
    pull();
  }

  $('wolfStart').addEventListener('click', (ev) => run(ev.currentTarget, '正在打开…', () => save({ enabled: true })));
  $('wolfStop').addEventListener('click', (ev) => run(ev.currentTarget, '正在关闭…', () => save({ enabled: false })));
  $('wolfPush').addEventListener('change', (ev) => save({ push: ev.target.checked }));

  const wake = () => {
    if (!visible()) return;
    gotAt = Date.now();
    render();
    if (!timer) pull();
  };
  on('view', wake);
  document.addEventListener('visibilitychange', wake);
  App.wolf = { quote, after };
  App.views = App.views || {};
  App.views.alang = { title: 'AI 阿狼', needs: [], show: render };
  // 请求没有回音时，上面那条链就断了，靠这里发现停住了、再要一次
  setInterval(() => {
    if (!visible() || !wolf || !wolf.enabled || !wolf.trading) return;
    render();
    if (sentAt && Date.now() - sentAt >= GIVE_UP_MS) pull();
  }, 5000);
})();
