/* 启动、登录、路由、轮询与顶栏。 */
(() => {
  'use strict';
  const { $, h, fillIcon, paint, setText, run, toast, api, on, emit, state, data, load, clearData } = App;
  const { num, fixed, pct, dir, yi } = App;

  const VISIBLE_MS = 5000;
  const HIDDEN_MS = 60000;
  const MODE_TEXT = { trading: '盘中监控', burst: '连发跟盯', off_hours: '盘后监控', paused: '已暂停', stopped: '已停止' };

  let active = false;
  let timer = 0;
  let turn = 0;
  let offline = false;
  let pulseAt = 0;
  const scrolls = {};

  for (const svg of document.querySelectorAll('svg[data-icon]')) fillIcon(svg, svg.dataset.icon);

  // ------------------------------------------------------------ 登录

  function showLogin(note) {
    active = false;
    clearTimeout(timer);
    clearData();
    closePop();
    $('app').hidden = true;
    $('login').hidden = false;
    setText($('loginNote'), note || '请输入后台访问密码。');
    $('loginPw').value = '';
    $('loginErr').hidden = true;
    $('loginPw').focus();
    document.title = 'NGA 阿狼监控';
  }

  function showApp() {
    active = true;
    $('login').hidden = true;
    $('app').hidden = false;
    route();
    emit('view', state.view); // 重新登录后还在原来那页，靠这句让停下的刷新接着走
    tick();
  }

  $('loginForm').addEventListener('submit', (ev) => {
    ev.preventDefault();
    const err = $('loginErr');
    err.hidden = true;
    run($('loginBtn'), '正在登录…', async () => {
      try {
        await api('/api/login', { password: $('loginPw').value });
      } catch (e) {
        setText(err, e.message);
        err.hidden = false;
        $('loginPw').select();
        return;
      }
      showApp();
    });
  });
  on('auth-lost', () => active && showLogin('登录已过期，请重新输入密码。'));
  on('logout', (note) => showLogin(note));

  // ------------------------------------------------------------ 路由

  function route() {
    if (!active) return;
    const [, name, arg = ''] = location.hash.split('/');
    const view = App.views[name] ? name : 'posts';
    const changed = state.view !== view;
    const argChanged = state.arg !== arg;
    if (changed && state.view) {
      scrolls[state.view] = window.scrollY;
      const old = App.views[state.view];
      if (old.hide) old.hide();
    }
    state.view = view;
    state.arg = arg;
    for (const sec of document.querySelectorAll('[data-view]')) sec.hidden = sec.dataset.view !== view;
    for (const a of document.querySelectorAll('[data-nav]')) {
      if (a.dataset.nav === view) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    }
    title();
    App.views[view].show(arg);
    if (changed) emit('view', view);
    if (changed) window.scrollTo(0, scrolls[view] || 0);
    else if (argChanged && view === 'settings') window.scrollTo(0, 0);
    refresh();
  }
  window.addEventListener('hashchange', route);

  function title() {
    const v = App.views[state.view];
    document.title = `${App.unread && document.hidden ? '有新发言 - ' : v ? `${v.title} - ` : ''}NGA 阿狼监控`;
  }

  /** 只拉取当前页面用到、且指纹变化的数据。 */
  async function refresh() {
    const view = App.views[state.view];
    const box = $('loading');
    box.hidden = view.needs.every((n) => data[n] !== undefined);
    try {
      await Promise.all(view.needs.map((n) => load(n)));
      if (view === App.views[state.view]) box.hidden = true;
    } catch (err) {
      if (err.status === 401) return;
      if (!box.hidden) paint(box, err.message, () => [err.message, h('div', null, h('button', { class: 'btn', type: 'button', onclick: refresh }, '重试'))]);
    }
  }

  // ------------------------------------------------------------ 轮询

  async function tick() {
    clearTimeout(timer);
    if (!active) return;
    const mine = ++turn;
    try {
      const pulse = await api('/api/pulse');
      if (mine !== turn || !active) return;
      state.pulse = pulse;
      pulseAt = performance.now();
      offline = false;
      emit('pulse', pulse);
      head();
      if (!document.hidden) refresh();
    } catch (err) {
      if (err.status === 401 || mine !== turn) return;
      offline = true;
      head();
    }
    timer = setTimeout(tick, document.hidden ? HIDDEN_MS : VISIBLE_MS);
  }
  document.addEventListener('visibilitychange', () => {
    title();
    if (!document.hidden) tick();
  });

  // ------------------------------------------------------------ 顶栏

  const remaining = () => {
    const sec = state.pulse ? num(state.pulse.status.next_check_sec) : null;
    return sec === null ? null : Math.max(0, Math.round(sec - (performance.now() - pulseAt) / 1000));
  };

  function countdown() {
    const st = state.pulse && state.pulse.status;
    const left = remaining();
    const text = !st || offline || !st.is_running ? '' : left === null ? '' : left === 0 ? '检查中' : `${left} 秒`;
    setText($('statusCount'), text);
    const long = $('popNext');
    if (long) setText(long, left === null ? '--' : left === 0 ? '正在检查' : `${left} 秒后`);
  }
  setInterval(() => !document.hidden && active && countdown(), 1000);

  function head() {
    const p = state.pulse;
    if (!p) return;
    const st = p.status;
    $('statusDot').dataset.mode = offline ? 'offline' : st.status_mode;
    const starting = st.is_running && st.status_mode === 'stopped';
    setText($('statusText'), offline ? '连接中断' : starting ? '正在启动' : MODE_TEXT[st.status_mode] || st.status_text);
    countdown();
    ticker(p.ticker || {});
    banner(st);
    if (!$('statusPop').hidden) pop(st);
    title();
  }

  /** AI 阿狼现在的说法，每一页顶上都有；要动手的才用蓝色。 */
  function wolfTip(w) {
    const act = { 可以买: '做T：可以买', 可以接回: '做T：可以接回', 该卖了: '做T：该卖了', '低位接过的，该卖了': '做T：低位接过的，该卖了' }[w.t] || (w.buy === '到了' && '买入条件到了');
    return h('a', { class: 'wolf-tip', href: '#/alang' }, 'AI 阿狼', h('b', { class: act && 'is-on' }, act || w.t));
  }

  function ticker(t) {
    paint($('ticker'), t, () => {
      const name = (x) => (x.short ? [h('span', { class: 'wide-only' }, x.name), h('span', { class: 'narrow-only num' }, x.short)] : x.name);
      const q = (x) => x && h('span', null, name(x), h('b', { class: 'num' }, fixed(x.price, x.digits)), h('span', { class: `num ${dir(x.chg_pct)}` }, pct(x.chg_pct)));
      return [
        t.alert && h('a', { class: 'alert num', href: '#/market/levels' }, t.alert.message),
        t.wolf && wolfTip(t.wolf),
        q(t.symbol),
        q(t.index),
        t.volume && h('span', null, '两市', h('b', { class: 'num' }, yi(t.volume.total_yi)), num(t.volume.delta_pct) !== null && h('span', { class: 'num' }, `较昨 ${pct(t.volume.delta_pct, 1)}`)),
        q(t.gauge),
        t.regime && h('span', null, '权限', h('b', null, t.regime.label || t.regime.state)),
        !t.symbol && h('span', { class: 'muted' }, '还没有行情数据'),
      ];
    });
  }

  function banner(st) {
    let msg = '';
    let action = null;
    let quiet = false;
    if (offline) msg = '';
    else if (!st.cookie_configured) {
      msg = '还没有填写 NGA 账号，监控无法启动。';
      action = ['去填写', () => (location.hash = '#/settings/account')];
    } else if (st.status_mode === 'paused') {
      msg = `监控已暂停：${st.last_error || 'NGA 登录可能已失效，请检查 UID 与 CID。'}`;
      action = ['检查账号', () => (location.hash = '#/settings/account')];
    } else if (!st.is_running) {
      msg = '监控已停止，不会抓取新发言，也不会推送。';
      action = ['启动监控', (btn) => toggle(btn, true)];
    } else if (st.last_error) {
      msg = `最近一次异常：${st.last_error}`;
      quiet = true;
      action = ['查看日志', () => (location.hash = '#/settings/logs')];
    }
    const box = $('banner');
    box.hidden = !msg;
    box.classList.toggle('is-quiet', quiet);
    paint(box, msg, () => [h('p', null, msg), action && h('button', { class: 'btn', type: 'button', onclick: (ev) => action[1](ev.currentTarget) }, h('span', { class: 'btn-label' }, action[0]))]);
  }

  // ------------------------------------------------------------ 状态面板

  async function toggle(btn, start) {
    await run(btn, start ? '正在启动…' : '正在停止…', async () => {
      const res = await api(start ? '/api/start' : '/api/stop', {});
      toast(res.message);
    });
    tick();
  }

  function pop(st) {
    const post = `https://bbs.nga.cn/read.php?tid=${Number(st.tid) || 0}`;
    paint($('statusPop'), [st.is_running, st.status_text, st.last_checked, st.last_error, st.tid], () => {
      const stop = h('button', { class: 'btn btn-danger', type: 'button' }, h('span', { class: 'btn-label' }, '停止监控'));
      let armed = 0;
      stop.addEventListener('click', () => {
        // 误触会让推送悄悄停掉，所以要点两下
        if (!armed) {
          stop.classList.add('is-armed');
          setText(stop.firstChild, '再点一次停止');
          armed = setTimeout(() => {
            armed = 0;
            stop.classList.remove('is-armed');
            setText(stop.firstChild, '停止监控');
          }, 4000);
          return;
        }
        clearTimeout(armed);
        toggle(stop, false);
      });
      const act = (label, busy, path) => {
        const b = h('button', { class: 'btn', type: 'button' }, h('span', { class: 'btn-label' }, label));
        b.addEventListener('click', () =>
          run(b, busy, async () => {
            toast((await api(path, {})).message);
            tick();
          })
        );
        return b;
      };
      return [
        h('div', { class: 'pop-state' }, h('i', { class: 'dot', data: { mode: st.status_mode } }), st.status_text),
        h(
          'dl',
          { class: 'kv' },
          h('dt', null, '下次检查'),
          h('dd', { class: 'num', id: 'popNext' }, '--'),
          h('dt', null, '上次检查'),
          h('dd', { class: 'num' }, st.last_checked ? App.when(st.last_checked) : '--'),
          h('dt', null, '监控帖子'),
          h('dd', null, h('a', { class: 'num', href: post, target: '_blank', rel: 'noopener noreferrer' }, String(st.tid))),
          st.last_error && [h('dt', null, '最近异常'), h('dd', null, st.last_error)]
        ),
        h(
          'div',
          { class: 'actions' },
          act('立即检查', '正在检查…', '/api/check-now'),
          act('测试推送', '正在发送…', '/api/test-notify'),
          st.is_running ? stop : h('button', { class: 'btn btn-primary', type: 'button', onclick: (ev) => toggle(ev.currentTarget, true) }, h('span', { class: 'btn-label' }, '启动监控'))
        ),
      ];
    });
    countdown();
  }

  function openPop() {
    if (!state.pulse) return;
    $('statusPop').hidden = false;
    $('scrim').hidden = false;
    $('statusBtn').setAttribute('aria-expanded', 'true');
    pop(state.pulse.status);
    $('statusPop').querySelector('button').focus({ preventScroll: true });
  }
  function closePop() {
    if ($('statusPop').hidden) return;
    $('statusPop').hidden = true;
    $('scrim').hidden = true;
    $('statusBtn').setAttribute('aria-expanded', 'false');
    if ($('statusPop').contains(document.activeElement)) $('statusBtn').focus({ preventScroll: true });
  }
  $('statusBtn').addEventListener('click', () => ($('statusPop').hidden ? openPop() : closePop()));
  $('scrim').addEventListener('click', closePop);
  document.addEventListener('keydown', (ev) => ev.key === 'Escape' && closePop());

  // ------------------------------------------------------------ 启动

  api('/api/session')
    .then((res) => (res.authenticated ? showApp() : showLogin()))
    .catch((err) => showLogin(err.message));
})();
