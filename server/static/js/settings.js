/* 设置：由字段表生成表单，逐项跟踪修改，只提交改过的内容。 */
(() => {
  'use strict';
  const { $, h, append, icon, setText, segmented, run, toast, api, on, emit, state, data, load, adopt, num } = App;

  const S = 'sentinel';
  const C = 'config';
  const f = (src, key, label, opt) => ({ src, key, label, type: 'text', ...opt });
  const n = (src, key, label, opt) => f(src, key, label, { type: 'num', ...opt });
  const keyNote = (url, key) => () =>
    isDirty(`config:${url}`) && !isDirty(`config:${key}`) ? '换了接口地址后需要重新填写 Key；直接保存会清空原来的 Key，避免它被发到新地址。' : '';
  const sw = (src, key, label, hint, opt) => f(src, key, label, { type: 'switch', hint, ...opt });

  // 箱体、止损、上证防线：自动算的时候不用填，藏起来
  const ownLines = () => !ctrls.get(`${S}:levels_auto`).get();
  /** 刚关掉自动的，把现在这几条线填进去当起点，悬浮窗里自己设过价的那一边填自己的；又打开了，恢复原样。 */
  function startLines() {
    const auto = ctrls.get(`${S}:levels_auto`);
    const now = (auto.base && !auto.get() && data.sentinel?.snapshot?.targets) || {};
    for (const key of ['box_low', 'box_high', 'stop_loss', 'index_support']) {
      const c = ctrls.get(`${S}:${key}`);
      const start = num(now.own?.[key]) || num(now[key]);
      c.set(start > 0 ? start : c.base);
    }
  }

  const SECTIONS = [
    {
      id: 'position',
      title: '持仓与价位',
      note: '保存后立即用于盈亏、仓位判断和提醒，并同步到桌面悬浮窗。',
      groups: [
        {
          title: '主仓',
          fields: [
            f(S, 'symbol', '标的代码', { check: 'code', placeholder: 'sh588170' }),
            n(S, 'position_shares', '持有份数', { unit: '份', int: true }),
            n(S, 'cost_price', '摊薄成本'),
            n(S, 'cash_available', '可用现金', { unit: '元' }),
          ],
        },
        { title: '辅助持仓', fields: [f(S, 'extra_holdings', '', { type: 'holdings', full: true })] },
        {
          title: '价位',
          rows: [sw(S, 'levels_auto', '跟着行情自动算', '箱体是最近 5 个交易日的最高价和最低价，止损线在箱体下沿再往下 3%，上证防线是 20 日线。关掉就用你自己填的。', { changed: startLines })],
          fields: [
            { type: 'pair', label: '箱体区间', of: [n(S, 'box_low', '箱体下沿'), n(S, 'box_high', '箱体上沿')], hint: '靠近下沿提示低吸，靠近上沿提示高抛。', when: ownLines },
            n(S, 'stop_loss', '止损价', { hint: '跌到这里会触发风控提醒。', when: ownLines }),
            n(S, 'index_support', '上证防线', { hint: '跌破时提醒控制仓位。', when: ownLines }),
            n(S, 'b_confirm_level', '上证确认线', { hint: '连续 3 天收在上方才算站稳。' }),
          ],
        },
        {
          title: '核心大局观',
          fields: [f(S, 'core_premises', '当前的判断前提与失效条件', { type: 'area', full: true, rows: 5, hint: '会写进盘中研判和晚间复盘的提示词。' })],
        },
      ],
    },
    {
      id: 'alerts',
      title: '盘中提醒',
      note: '交易日 09:32–14:58 自动检测，同一规则不会反复提醒。',
      groups: [
        {
          rows: [
            sw(S, 'enabled', '开启盘面哨兵', '关闭后不再扫描行情，也不会产生信号。'),
            sw(S, 'push_alerts', '信号推送到手机'),
            sw(S, 'enable_ai_alert_brief', '信号附带 AI 研判', '每条信号会调用一次 AI 接口。'),
          ],
        },
        {
          title: '提醒类型',
          rows: [
            sw(S, 'enable_market_volume_alert', '两市量能切换', '放量与缩量来回切换时比较频繁，嫌多可以关掉。'),
            sw(S, 'enable_ma55_alerts', '15 / 60 分钟 MA20、55、233'),
            sw(S, 'enable_t_window_alerts', '黄白线禁买红线与低开缺口卖点'),
            sw(S, 'enable_profit_guard_alert', '盈利单跌破 5 日线'),
            sw(S, 'enable_dive_warning', '权重先跌的跳水预警'),
            sw(S, 'enable_volume_fade', '急跌后放量转缩量'),
          ],
        },
        {
          title: '触发阈值',
          fields: [
            n(S, 'surge_pct_5m', '5 分钟急拉急杀', { unit: '%' }),
            n(S, 'gauge_pullback_pct', '风向标冲高回落', { unit: '%' }),
            n(S, 'gauge_shrink_yi', '风向标缩量线', { unit: '亿', hint: '他的原话（#2582）：「我的130E是非常精确的」。填 0 就不提醒。' }),
            n(S, 'poll_interval_sec', '扫描间隔', { unit: '秒', int: true, min: 20, hint: '最低 20 秒。' }),
          ],
        },
      ],
    },
    {
      id: 'review',
      title: '复盘与筛选',
      groups: [
        {
          title: '晚间复盘',
          rows: [sw(S, 'nightly_review_enabled', '交易日自动生成'), sw(S, 'nightly_review_push', '完成后推送到手机')],
          fields: [
            f(S, 'nightly_review_time', '生成时间', { type: 'time' }),
            n(S, 'nightly_review_days', '回看发言天数', { unit: '天', int: true, min: 1, max: 14 }),
            f(S, 'nightly_review_model', '专用模型', { placeholder: '留空则与 AI 接口一致', full: true }),
          ],
        },
        {
          title: '双跌停筛选',
          rows: [sw(S, 'screener_enabled', '交易日自动筛选'), sw(S, 'screener_push', '完成后推送到手机')],
          fields: [f(S, 'screener_time', '筛选时间', { type: 'time' })],
        },
      ],
    },
    {
      id: 'account',
      title: '监控账号',
      note: 'UID 与 CID 只保存在你自己的服务器上，用来读取帖子。',
      groups: [
        {
          fields: [
            f(C, 'nga_uid', 'NGA UID', { placeholder: 'ngaPassportUid', inputmode: 'numeric' }),
            f(C, 'nga_cid', 'NGA CID', { type: 'secret', placeholder: 'ngaPassportCid' }),
            n(C, 'tid', '帖子 TID', { int: true, min: 1, required: true }),
            n(C, 'author_id', '作者 UID', { int: true, min: 1, required: true }),
          ],
          after: '获取方法：在电脑浏览器登录 bbs.nga.cn，按 F12 打开开发者工具，在 Application（应用）→ Cookies → https://bbs.nga.cn 里复制 ngaPassportUid 与 ngaPassportCid。',
        },
        {
          title: '检查频率（随机取区间内的秒数）',
          fields: [
            { type: 'pair', label: '交易时段', unit: '秒', of: [n(C, 'polling.trading_interval_min_sec', '交易时段最短间隔', { int: true, min: 10, required: true }), n(C, 'polling.trading_interval_max_sec', '交易时段最长间隔', { int: true, min: 10, required: true })], hint: '最短不低于 10 秒。' },
            { type: 'pair', label: '非交易时段', unit: '秒', of: [n(C, 'polling.off_hours_interval_min_sec', '非交易时段最短间隔', { int: true, min: 60, required: true }), n(C, 'polling.off_hours_interval_max_sec', '非交易时段最长间隔', { int: true, min: 60, required: true })], hint: '最短不低于 60 秒。' },
            { type: 'pair', label: '连发跟盯', unit: '秒', of: [n(C, 'polling.burst_interval_min_sec', '连发时最短间隔', { int: true, min: 8, required: true }), n(C, 'polling.burst_interval_max_sec', '连发时最长间隔', { int: true, min: 8, required: true })], hint: '刚抓到新发言后临时加快，最短不低于 8 秒。' },
            n(C, 'polling.burst_duration_sec', '连发跟盯持续', { unit: '秒', int: true, hint: '填 0 关闭。' }),
          ],
        },
        {
          title: '监控行为',
          rows: [
            sw(C, 'web.auto_start', '服务器重启后自动开始监控'),
            sw(C, 'features.detect_edits', '检查原楼的补充编辑'),
            sw(C, 'features.check_new_thread', '留意作者新开的主题帖'),
          ],
          fields: [
            n(C, 'features.new_thread_interval_min', '新帖巡检间隔', { unit: '分钟', int: true, min: 10 }),
            n(C, 'features.error_alert_threshold', '连续失败几次后告警', { unit: '次', int: true, min: 1 }),
          ],
        },
      ],
    },
    {
      id: 'push',
      title: '推送渠道',
      note: '填了哪个就推哪个，留空即关闭。',
      groups: [
        {
          fields: [
            f(C, 'notify.bark_url', 'Bark（iPhone）', { placeholder: 'https://api.day.app/你的Key', full: true }),
            f(C, 'notify.bark_urgent_sound', 'Bark 重点铃声', { placeholder: '留空用系统默认，例如 bell' }),
            f(C, 'notify.serverchan_sendkey', 'Server酱 SendKey', { type: 'secret', placeholder: 'scx-… / sctp… / SCT… 或完整地址' }),
            f(C, 'notify.feishu_webhook', '飞书机器人', { placeholder: 'https://open.feishu.cn/…', full: true }),
            f(C, 'notify.dingtalk_webhook', '钉钉机器人', { placeholder: 'https://oapi.dingtalk.com/…', full: true, hint: '安全关键词请填「阿狼」。' }),
            f(C, 'notify.wecom_webhook', '企业微信机器人', { placeholder: 'https://qyapi.weixin.qq.com/…', full: true }),
            f(C, 'notify.pushplus_token', 'PushPlus Token', { type: 'secret' }),
          ],
          extra: 'testPush',
        },
        {
          title: '推送内容',
          rows: [
            sw(C, 'mute_chat_push', '闲聊类发言不推送', '仍会写入存档，网页上照常显示。'),
            sw(C, 'features.attach_market_quote', '附带当时的行情与两市成交额'),
          ],
          fields: [
            f(C, 'urgent_keywords', '重点关键词', { type: 'list', full: true, hint: '发言命中任意一个就算重点，Bark 会穿透专注模式。用逗号分隔。' }),
            f(C, 'features.market_quote_codes', '附带行情的代码', { type: 'list', placeholder: 'sh000688,sh588170' }),
            n(C, 'features.batch_merge_threshold', '积压几条后合并推送', { unit: '条', int: true, hint: '填 0 则逐条推送。' }),
          ],
        },
      ],
    },
    {
      id: 'crowd',
      title: '全楼与简报',
      groups: [
        {
          rows: [
            sw(C, 'crowd.enabled', '采集全楼发言'),
            sw(C, 'crowd.push_watch_authors', '关注的楼友发言时推送'),
            sw(C, 'crowd.push_high_score', '高赞发言推送'),
            sw(C, 'crowd.high_score_require_market', '高赞只推与盘面有关的'),
            sw(C, 'crowd.digest_enabled', '交易日定时推送全楼简报'),
          ],
        },
        {
          title: '采集与阈值',
          fields: [
            n(C, 'crowd.poll_interval_sec', '采集间隔', { unit: '秒', int: true, min: 30 }),
            n(C, 'crowd.fetch_pages', '每次抓取末尾几页', { unit: '页', int: true, min: 1, max: 3 }),
            n(C, 'crowd.high_score_threshold', '高赞阈值', { unit: '赞', int: true, min: 2 }),
            n(C, 'crowd.high_score_min_chars', '高赞最少字数', { unit: '字', int: true, hint: '不带图的短句低于这个字数不推送。' }),
            f(C, 'crowd.digest_times', '简报时间点', { type: 'list', check: 'times', placeholder: '10:30,11:32,14:40,15:08', full: true }),
            f(C, 'crowd.watch_authors', '关注的楼友 UID', { type: 'list', check: 'ids', full: true, hint: '也可以在「全楼」页直接点关注。' }),
          ],
        },
      ],
    },
    {
      id: 'ai',
      title: 'AI 接口',
      note: '兼容 OpenAI 格式的接口都可以用。不填 Key 时，全楼简报使用免费的关键词规则。',
      groups: [
        {
          rows: [sw(C, 'ai.enabled', '启用 AI 解读'), sw(C, 'ai.use_in_digest', '定时简报使用 AI', '调用失败时自动退回关键词规则。')],
          fields: [
            f(C, 'ai.base_url', '接口地址', { placeholder: 'https://api.deepseek.com/v1', full: true }),
            f(C, 'ai.api_key', 'API Key', { type: 'secret', placeholder: 'sk-…', full: true, warn: keyNote('ai.base_url', 'ai.api_key') }),
            f(C, 'ai.model', '模型名称', { placeholder: 'deepseek-chat' }),
            f(C, 'ai.custom_prompt', '补充要求', { type: 'area', rows: 3, full: true, placeholder: '例如：重点留意 588170 与中际旭创的量能讨论' }),
          ],
        },
        {
          title: 'AI 阿狼盯盘专用（可以不填）',
          fields: [
            f(C, 'ai.live_base_url', '接口地址', { placeholder: 'https://api.fireworks.ai/inference/v1', full: true }),
            f(C, 'ai.live_api_key', 'API Key', { type: 'secret', placeholder: 'fw_…', full: true, warn: keyNote('ai.live_base_url', 'ai.live_api_key') }),
            f(C, 'ai.live_model', '模型名称', { placeholder: 'accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast', full: true }),
          ],
          after: '三项都填了，盯盘就先问这家，它没答上来会马上换回上面的接口。提问、简报和复盘不走这里。',
        },
      ],
    },
    {
      id: 'security',
      title: '外观与安全',
      groups: [
        { title: '外观', extra: 'theme' },
        {
          title: '后台密码',
          fields: [
            f(C, 'web.new_password', '新密码', { type: 'secret', autocomplete: 'new-password', placeholder: '不修改请留空', hint: '至少 6 位。修改后所有设备都要重新登录，桌面悬浮窗也要在「设置 → 云端」重新连接。' }),
          ],
        },
        { title: '登录', extra: 'logout' },
      ],
    },
    { id: 'logs', title: '运行日志', custom: 'logs' },
  ];

  // ------------------------------------------------------------ 控件

  const ctrls = new Map();
  const gated = []; // [格子, 什么时候才显示]
  let built = false;
  let current = SECTIONS[0].id;
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const isDirty = (id) => {
    const c = ctrls.get(id);
    return !!c && c.base !== undefined && !same(c.get(), c.base);
  };
  const dirtyCtrls = () => [...ctrls.values()].filter((c) => c.base !== undefined && !same(c.get(), c.base));

  const splitList = (s) => String(s || '').split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean);
  const CODE = /^(sh|sz|bj)?\d{6}$/i;
  const CHECKS = {
    code: (v) => (CODE.test(v) ? '' : '代码应为 6 位数字，可带 sh / sz / bj 前缀。'),
    times: (v) => (v.every((t) => /^([01]?\d|2[0-3]):[0-5]\d$/.test(t)) ? '' : '时间格式应为 HH:MM。'),
    ids: (v) => (v.every((t) => /^\d+$/.test(t)) ? '' : 'UID 只能是数字。'),
  };

  function register(def, id, box, impl) {
    const c = { def, id: `${def.src}:${def.key}`, inputId: id, box, base: undefined, error: '', ...impl };
    ctrls.set(c.id, c);
    return c;
  }

  function checkNum(def, raw) {
    if (raw === '') return def.required ? '请填写数字。' : '';
    const v = num(raw);
    if (v === null) return '请填写数字。';
    if (def.int && !Number.isInteger(v)) return '请填写整数。';
    if (v < (def.min ?? 0)) return `不能小于 ${def.min ?? 0}。`;
    if (def.max !== undefined && v > def.max) return `不能大于 ${def.max}。`;
    return '';
  }

  /** 单个输入框（带单位或显隐按钮）。 */
  function control(def, box, labelled) {
    const id = `f-${def.src}-${def.key.replace(/\W+/g, '-')}`;
    const common = { id, name: def.key, placeholder: def.placeholder, autocomplete: def.autocomplete || 'off', 'aria-label': labelled ? def.label : undefined };
    if (def.type === 'area') {
      const el = h('textarea', { ...common, rows: def.rows || 4 });
      register(def, id, box, { get: () => el.value.trim(), set: (v) => (el.value = v || '') });
      return el;
    }
    if (def.type === 'num') {
      // 用文本框加数字键盘：避免鼠标滚轮误改持仓数字
      const el = h('input', { ...common, type: 'text', inputmode: def.int ? 'numeric' : 'decimal' });
      const clean = () => el.value.replace(/[,，\s]/g, '');
      register(def, id, box, {
        get: () => (clean() === '' ? 0 : num(clean()) ?? el.value),
        set: (v) => (el.value = v === null || v === undefined ? '' : String(v)),
        check: () => checkNum(def, clean()),
      });
      return def.unit ? h('div', { class: 'with-unit' }, el, h('span', { class: 'unit' }, def.unit)) : el;
    }
    if (def.type === 'secret') {
      const el = h('input', { ...common, type: 'password', spellcheck: 'false' });
      const btn = h('button', { class: 'icon-btn', type: 'button', 'aria-label': `显示${def.label}`, 'aria-pressed': 'false' }, icon('eye'));
      btn.addEventListener('click', () => {
        const show = el.type === 'password';
        el.type = show ? 'text' : 'password';
        btn.setAttribute('aria-pressed', String(show));
      });
      register(def, id, box, {
        get: () => el.value.trim(),
        set: (v) => (el.value = v || ''),
        check: () => (def.key === 'web.new_password' && el.value.trim() && el.value.trim().length < 6 ? '至少 6 位。' : ''),
      });
      return h('div', { class: 'with-unit' }, el, btn);
    }
    const el = h('input', { ...common, type: def.type === 'time' ? 'time' : 'text', inputmode: def.inputmode, spellcheck: 'false' });
    if (def.type === 'list') {
      register(def, id, box, {
        get: () => splitList(el.value).map(String),
        set: (v) => (el.value = (v || []).join(', ')),
        check: () => (def.check ? CHECKS[def.check](splitList(el.value)) : ''),
      });
    } else {
      register(def, id, box, {
        get: () => el.value.trim(),
        set: (v) => (el.value = v || ''),
        check: () => (def.check ? CHECKS[def.check](el.value.trim()) : def.type === 'time' && !el.value ? '请选择时间。' : ''),
      });
    }
    return el;
  }

  function holdings(def, box) {
    const list = h('div', { class: 'holdings' });
    const row = (x = {}) => {
      const cell = (key, label, value, mode) => {
        const id = `hold-${key}-${Math.random().toString(36).slice(2, 8)}`;
        return h('div', null, h('label', { for: id }, label), h('input', { id, type: 'text', data: { k: key }, value: value ?? '', inputmode: mode, autocomplete: 'off', spellcheck: 'false' }));
      };
      const el = h(
        'div',
        { class: 'holding' },
        cell('code', '代码', x.code),
        cell('name', '名称', x.name),
        cell('shares', '股数', x.shares, 'numeric'),
        cell('cost_price', '成本价', x.cost_price, 'decimal'),
        h('button', { class: 'btn', type: 'button', onclick: () => (el.remove(), refreshDirty()) }, '移除')
      );
      return el;
    };
    const read = () =>
      [...list.children].map((r) => {
        const v = (k) => r.querySelector(`[data-k="${k}"]`).value.trim();
        return { code: v('code').toLowerCase(), name: v('name'), shares: num(v('shares')) ?? v('shares'), cost_price: num(v('cost_price')) ?? 0 };
      });
    const used = () => read().filter((x) => x.code || x.name || x.shares);
    register(def, 'holdings', box, {
      get: used,
      set: (v) => list.replaceChildren(...(v || []).map(row)),
      check: () => {
        const bad = used().find((x) => !CODE.test(x.code) || !(num(x.shares) > 0));
        return bad ? `「${bad.name || bad.code || '未命名'}」需要 6 位代码和大于 0 的股数。` : '';
      },
      norm: (v) => (Array.isArray(v) ? v : []).map((x) => ({ code: x.code || '', name: x.name || '', shares: num(x.shares) ?? 0, cost_price: num(x.cost_price) ?? 0 })),
    });
    const add = h('button', { class: 'btn', type: 'button' }, '添加一只');
    add.addEventListener('click', () => {
      const r = row();
      list.append(r);
      r.querySelector('input').focus();
    });
    return [list, add];
  }

  function fieldNode(def) {
    const box = h('div', { class: 'field' + (def.full ? ' full' : '') });
    if (def.type === 'pair') {
      const [a, b] = def.of;
      append(box, [
        h('span', { class: 'label' }, def.label, def.unit && h('span', { class: 'muted' }, `（${def.unit}）`)),
        h('div', { class: 'pair' }, control(a, box, true), '至', control(b, box, true)),
      ]);
      // 两端要成对校验：下限不能高于上限
      const lo = ctrls.get(`${a.src}:${a.key}`);
      const hi = ctrls.get(`${b.src}:${b.key}`);
      const own = lo.check;
      lo.check = () => own() || (num(lo.get()) > 0 && num(hi.get()) > 0 && num(lo.get()) > num(hi.get()) ? '前一个数不能大于后一个数。' : '');
    } else if (def.type === 'holdings') {
      append(box, [holdings(def, box)]);
    } else {
      const el = control(def, box);
      append(box, [h('label', { for: ctrls.get(`${def.src}:${def.key}`).inputId }, def.label), el]);
    }
    if (def.hint) box.append(h('p', { class: 'hint' }, def.hint));
    if (def.when) gated.push([box, def.when]);
    return box;
  }

  function rowNode(def) {
    const box = h('div', { class: 'row' });
    const id = `f-${def.src}-${def.key.replace(/\W+/g, '-')}`;
    const el = h('input', { id, class: 'switch', type: 'checkbox', role: 'switch', oninput: def.changed });
    register(def, id, box, { get: () => el.checked, set: (v) => (el.checked = !!v) });
    append(box, [h('label', { for: id }, def.label), el, def.hint && h('p', { class: 'hint' }, def.hint)]);
    return box;
  }

  // ------------------------------------------------------------ 附加区块

  const EXTRAS = {
    testPush() {
      const btn = h('button', { class: 'btn', type: 'button' }, h('span', { class: 'btn-label' }, '发送测试推送'));
      btn.addEventListener('click', () =>
        run(btn, '正在发送…', async () => {
          if (dirtyCtrls().length && !(await save())) return;
          toast((await api('/api/test-notify', {})).message);
        })
      );
      return h('div', { class: 'field full' }, btn, h('p', { class: 'hint' }, '有未保存的修改时会先保存。'));
    },
    theme() {
      const box = h(
        'div',
        { class: 'seg', role: 'group', 'aria-label': '外观' },
        [['dark', '深色'], ['light', '浅色'], ['auto', '跟随系统']].map(([v, t]) => h('button', { type: 'button', data: { value: v }, 'aria-pressed': 'false' }, t))
      );
      segmented(box, (v) => window.NgaTheme.set(v)).set(window.NgaTheme.get());
      return h('div', { class: 'field full' }, box, h('p', { class: 'hint' }, '只影响这台设备。'));
    },
    logout() {
      const btn = h('button', { class: 'btn', type: 'button' }, h('span', { class: 'btn-label' }, '退出登录'));
      btn.addEventListener('click', () =>
        run(btn, '', async () => {
          await api('/api/logout', {});
          emit('logout');
        })
      );
      return h('div', { class: 'field full' }, btn);
    },
  };

  let logsOnlyBad = false;
  let logLines = [];
  function logsPage() {
    const seg = h(
      'div',
      { class: 'seg', role: 'group', 'aria-label': '筛选日志' },
      h('button', { type: 'button', data: { value: 'all' }, 'aria-pressed': 'true' }, '全部'),
      h('button', { type: 'button', data: { value: 'bad' }, 'aria-pressed': 'false' }, '只看异常')
    );
    segmented(seg, (v) => {
      logsOnlyBad = v === 'bad';
      renderLogs(true);
    });
    return [h('h2', null, '运行日志'), h('p', null, '最近 250 条，每 5 秒更新。往上翻时不会自动跳到底部。'), h('div', { class: 'set-group' }, seg), h('div', { id: 'logBox', class: 'logs', tabindex: '0', role: 'log', 'aria-label': '运行日志' })];
  }
  function renderLogs(jump) {
    const box = $('logBox');
    if (!box) return;
    const stick = jump || box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    const lines = logsOnlyBad ? logLines.filter((l) => l.level !== 'INFO' && l.level !== 'DEBUG') : logLines;
    App.paint(box, [logsOnlyBad, lines.length, lines[lines.length - 1], lines[0]], () =>
      lines.length ? lines.map((l) => h('div', { data: { level: l.level } }, l.text)) : h('div', { class: 'muted' }, logsOnlyBad ? '没有异常。' : '暂无日志。')
    );
    if (stick) box.scrollTop = box.scrollHeight;
  }
  async function pullLogs(jump) {
    logLines = (await api('/api/logs')).logs || [];
    renderLogs(jump);
  }

  // ------------------------------------------------------------ 组装

  function build() {
    built = true;
    const form = $('setForm');
    const nav = $('setNav');
    for (const sec of SECTIONS) {
      nav.append(h('a', { href: `#/settings/${sec.id}`, data: { sec: sec.id } }, sec.title, h('i', { class: 'dirty', hidden: true }, h('span', { class: 'sr-only' }, '有未保存的修改'))));
      const page = h('div', { class: 'set-page', data: { sec: sec.id }, hidden: true });
      if (sec.custom === 'logs') append(page, [logsPage()]);
      else {
        append(page, [h('h2', null, sec.title), sec.note && h('p', null, sec.note)]);
        for (const g of sec.groups) {
          append(page, [
            h(
              'fieldset',
              { class: 'set-group' },
              g.title && h('legend', null, g.title),
              g.rows && h('div', { class: 'rows' }, g.rows.map(rowNode)),
              (g.fields || g.extra) && h('div', { class: 'fields' + (g.rows ? ' after-rows' : '') }, (g.fields || []).map(fieldNode), g.extra && EXTRAS[g.extra]()),
              g.after && h('p', { class: 'note after' }, g.after)
            ),
          ]);
        }
      }
      form.append(page);
    }
    form.addEventListener('input', refreshDirty);
    form.addEventListener('submit', (ev) => {
      ev.preventDefault();
      run($('saveBtn'), '正在保存…', save);
    });
    $('saveBtn').addEventListener('click', () => run($('saveBtn'), '正在保存…', save));
    $('discardBtn').addEventListener('click', () => {
      for (const c of dirtyCtrls()) c.set(c.base);
      refreshDirty();
    });
  }

  function sectionOf(ctrl) {
    return ctrl.box.closest('.set-page').dataset.sec;
  }

  function showError(c, message) {
    let el = c.box.querySelector(`.error[data-for="${c.id}"]`);
    if (!message) {
      if (el) el.remove();
      $(c.inputId)?.removeAttribute('aria-invalid');
      return;
    }
    if (!el) c.box.append((el = h('p', { class: 'error', role: 'alert', data: { for: c.id } })));
    setText(el, message);
    $(c.inputId)?.setAttribute('aria-invalid', 'true');
  }

  function refreshDirty() {
    const dirty = dirtyCtrls();
    const boxes = new Set(dirty.map((c) => c.box));
    const secs = new Set(dirty.map(sectionOf));
    for (const c of ctrls.values()) {
      c.box.classList.toggle('is-dirty', boxes.has(c.box));
      if (c.error && !(c.check && c.check())) {
        c.error = '';
        showError(c, '');
      }
      if (c.def.warn) {
        let el = c.box.querySelector('.warn-note');
        const msg = c.def.warn();
        if (!el && msg) c.box.append((el = h('p', { class: 'warn-note', role: 'status' })));
        if (el) {
          setText(el, msg);
          el.hidden = !msg;
        }
      }
    }
    for (const [box, when] of gated) box.hidden = !when();
    for (const a of $('setNav').children) a.querySelector('.dirty').hidden = !secs.has(a.dataset.sec);
    $('saveBar').hidden = !dirty.length;
    setText($('saveNote'), dirty.length ? `${dirty.length} 项修改未保存` : '');
  }

  const dig = (obj, path) => path.split('.').reduce((o, k) => (o === null || o === undefined ? undefined : o[k]), obj);

  /** 载入服务器的值：没动过的字段跟随更新，正在编辑的字段保持原样。 */
  function fill(src, values) {
    for (const c of ctrls.values()) {
      if (c.def.src !== src) continue;
      const raw = c.def.key === 'web.new_password' ? '' : dig(values, c.def.key);
      let v = raw;
      if (c.norm) v = c.norm(raw);
      else if (c.def.type === 'num') v = num(raw) ?? 0;
      else if (c.def.type === 'switch') v = !!raw;
      else if (c.def.type === 'list') v = (raw || []).map(String);
      else v = String(raw ?? '').trim();
      const editing = c.base !== undefined && !same(c.get(), c.base);
      c.base = v;
      if (!editing) c.set(v);
    }
    refreshDirty();
  }
  function fillSentinel(s) {
    const sc = s.screener_config || {};
    fill(S, { ...(s.config || {}), screener_enabled: sc.enabled, screener_push: sc.push, screener_time: sc.run_time });
  }

  async function save() {
    const dirty = dirtyCtrls();
    if (!dirty.length) return true;
    const bad = dirty.map((c) => [c, c.check ? c.check() : '']).filter(([, msg]) => msg);
    for (const [c, msg] of bad) {
      c.error = msg;
      showError(c, msg);
    }
    if (bad.length) {
      location.hash = `#/settings/${sectionOf(bad[0][0])}`;
      setTimeout(() => $(bad[0][0].inputId)?.focus(), 0);
      toast(`有 ${bad.length} 处填写有误，未保存。`, 'bad');
      return false;
    }

    const sentinel = dirty.filter((c) => c.def.src === S);
    const config = dirty.filter((c) => c.def.src === C);
    // 以提交时的值为新起点：服务器补全过的写法（如 588170 → sh588170）会回填，保存期间又改的内容不丢
    const settle = (list) => {
      const sent = list.map((c) => [c, c.get()]);
      return () => sent.forEach(([c, v]) => (c.base = v));
    };
    if (sentinel.length) {
      const done = settle(sentinel);
      const res = await api('/api/sentinel/config', Object.fromEntries(sentinel.map((c) => [c.def.key, c.get()])));
      done();
      adopt('sentinel', res.sentinel);
    }
    const newPassword = config.some((c) => c.def.key === 'web.new_password');
    if (config.length) {
      // 这三项服务器要求每次都带上，否则会被当成清空
      const body = {};
      for (const key of ['nga_uid', 'nga_cid', 'mute_chat_push']) body[key] = ctrls.get(`${C}:${key}`).get();
      for (const c of config) {
        const path = c.def.key.split('.');
        const last = path.pop();
        const into = path.reduce((o, k) => (o[k] = o[k] || {}), body);
        into[last] = c.get();
      }
      const done = settle(config);
      await api('/api/config', body);
      done();
      if (newPassword) {
        const pw = ctrls.get(`${C}:web.new_password`);
        pw.base = '';
        pw.set('');
        refreshDirty();
        emit('logout', '密码已修改，请用新密码登录。桌面悬浮窗也需要在「设置 → 云端」重新连接。');
        return true;
      }
      await load('config', true);
    }
    toast('已保存');
    return true;
  }

  on('config', (c) => built && fill(C, c));
  on('sentinel', (s) => built && fillSentinel(s));
  on('pulse', () => state.view === 'settings' && current === 'logs' && pullLogs().catch(() => {}));
  window.addEventListener('beforeunload', (ev) => {
    if (built && dirtyCtrls().length) ev.preventDefault();
  });

  App.views = App.views || {};
  App.views.settings = {
    title: '设置',
    needs: ['config', 'sentinel'],
    show(arg) {
      if (!built) {
        build();
        if (data.config) fill(C, data.config);
        if (data.sentinel) fillSentinel(data.sentinel);
      }
      current = SECTIONS.some((s) => s.id === arg) ? arg : SECTIONS[0].id;
      for (const p of $('setForm').children) p.hidden = p.dataset.sec !== current;
      for (const a of $('setNav').children) {
        if (a.dataset.sec === current) {
          a.setAttribute('aria-current', 'true');
          a.scrollIntoView({ block: 'nearest', inline: 'center' });
        } else a.removeAttribute('aria-current');
      }
      if (current === 'logs') pullLogs(true).catch((err) => err.status !== 401 && toast(err.message, 'bad'));
    },
  };
})();
