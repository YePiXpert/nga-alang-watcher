/* 发言：按日期分组的阅读流。 */
(() => {
  'use strict';
  const { $, h, append, icon, syncList, segmented, run, toast, api, on, state, data, load } = App;

  const SEEN_KEY = 'nga-seen-post';
  const readSeen = () => {
    try {
      return Number(localStorage.getItem(SEEN_KEY)) || 0;
    } catch (e) {
      return 0;
    }
  };
  const writeSeen = (ts) => {
    try {
      localStorage.setItem(SEEN_KEY, String(ts));
    } catch (e) {
      /* 无法保存时仅本次有效 */
    }
  };

  // 这次开始看之前「已读到哪里」：停留期间保持不变，好让分界线停在原处；离开超过一分钟再回来时更新
  let baseline = readSeen();
  let leftAt = 0;
  let filter = 'all';
  let keyword = '';
  let lastTop = 0;

  const FILTERS = {
    all: () => true,
    market: (p) => p.category !== '闲聊',
    urgent: (p) => p.is_urgent,
    image: (p) => Array.isArray(p.image_urls) && p.image_urls.length > 0,
  };

  const newest = () => (data.posts || []).reduce((m, p) => (p.is_preview ? m : Math.max(m, Number(p.timestamp) || 0)), 0);

  function visible() {
    const kw = keyword.toLowerCase();
    return (data.posts || []).filter(
      (p) =>
        FILTERS[filter](p) &&
        (!kw || `${p.author_name || ''}\n${p.quote_author || ''}\n${p.quote_text || ''}\n${p.body_text || ''}`.toLowerCase().includes(kw))
    );
  }

  /** 发言当时的行情：「科创50 -3.73% | 588170 0.754(-5.87%)」逐段上色，符号保留。 */
  function snapshotLine(text) {
    return String(text)
      .split('|')
      .map((s) => s.trim())
      .filter(Boolean)
      .map((seg) => {
        const m = /^(.*?)([+-]\d+(?:\.\d+)?%)(.*)$/.exec(seg);
        if (!m) return h('span', null, seg);
        const cls = parseFloat(m[2]) > 0 ? 'up' : parseFloat(m[2]) < 0 ? 'down' : '';
        return h('span', null, m[1], h('span', { class: `num ${cls}` }, m[2]), m[3]);
      });
  }

  function postNode({ post: p, fresh }) {
    const link = App.httpUrl(p.url);
    const hasImages = Array.isArray(p.image_urls) && p.image_urls.length > 0;
    const body = hasImages ? String(p.body_text || '').replace(/\s*\[图片\]\s*/g, '\n').trim() : p.body_text;
    const clock = String(p.post_date || '').slice(11, 16);
    return h(
      'article',
      { class: 'post' + (fresh ? ' is-new' : ''), id: `p${p.pid}` },
      h('time', { class: 'post-when num', datetime: String(p.post_date || '').replace(' ', 'T') }, clock),
      h(
        'div',
        null,
        h(
          'div',
          { class: 'post-meta' },
          h('span', { class: 'when-narrow num' }, clock),
          h('span', { class: 'num' }, `#${p.lou}`),
          p.is_preview && h('span', { class: 'tag' }, '预览'),
          p.category === '闲聊' && h('span', { class: 'tag' }, '闲聊'),
          p.is_urgent && h('span', { class: 'tag tag-warn' }, '重点'),
          p.is_edited && h('span', { class: 'tag' }, '补充编辑'),
          link && h('span', { class: 'more' }, h('a', { href: link, target: '_blank', rel: 'noopener noreferrer' }, '原帖'))
        ),
        p.quote_text && h('blockquote', { class: 'quote' }, h('b', null, `${p.quote_author || '楼友'}：`), App.rich(p.quote_text, keyword)),
        body && h('div', { class: 'post-body' }, App.rich(body, keyword)),
        App.thumbs(p.image_urls),
        p.market_snapshot && h('div', { class: 'post-foot' }, snapshotLine(p.market_snapshot))
      )
    );
  }

  function render() {
    if (data.posts === undefined) return;
    const list = $('postList');
    const posts = visible();
    const items = [];
    const days = [];
    let day = '';
    let seenShown = false;
    for (const p of posts) {
      const fresh = baseline > 0 && !p.is_preview && Number(p.timestamp) > baseline;
      // 新旧之间画一条分界线；没有新发言、正在筛选或搜索时不画
      if (!fresh && !seenShown && filter === 'all' && !keyword && !p.is_preview && items.some((x) => x.fresh)) {
        items.push({ type: 'seen' });
        seenShown = true;
      }
      const d = String(p.post_date || '').slice(0, 10);
      if (d !== day) {
        day = d;
        days.push({ date: d, count: 0 });
        items.push({ type: 'day', date: d, meta: days[days.length - 1] });
      }
      days[days.length - 1].count += 1;
      items.push({ type: 'post', post: p, fresh });
    }

    // 上方插入新内容时保持正在读的位置不动
    const draw = () => syncList(list, items, {
      key: (x) => (x.type === 'post' ? `p${x.post.pid}${x.post.is_preview ? 'v' : ''}` : x.type === 'day' ? `d${x.date}` : 'seen'),
      sig: (x) =>
        x.type === 'post'
          ? [x.fresh, keyword, x.post.is_edited, x.post.is_urgent, x.post.category, x.post.lou, x.post.body_text, x.post.market_snapshot].join('\u0001')
          : x.type === 'day'
            ? `${App.dayName(x.date)}${x.meta.count}`
            : '',
      make: (x) => {
        if (x.type === 'post') return postNode(x);
        if (x.type === 'day') return h('h2', { class: 'day', id: `d${x.date}` }, App.dayName(x.date), h('span', null, `${x.meta.count} 条`));
        return h('div', { class: 'seen-line' }, '上次看到这里');
      },
    });
    App.keepPlace(list, draw);

    syncList($('postDates'), days, {
      key: (d) => d.date,
      sig: (d) => `${App.dayName(d.date)}${d.count}`,
      make: (d) =>
        h(
          'button',
          { type: 'button', onclick: () => $(`d${d.date}`).scrollIntoView() },
          h('span', null, App.dayName(d.date)),
          h('span', { class: 'num muted' }, String(d.count))
        ),
    });

    const empty = $('postEmpty');
    empty.hidden = posts.length > 0;
    if (!posts.length) {
      const total = (data.posts || []).length;
      empty.replaceChildren();
      append(empty, [
        total
          ? '没有符合条件的发言。'
          : '还没有抓到发言。监控启动后会自动出现在这里，也可以先拉取最新 5 条确认账号可用。',
        total > 0 && h('div', null, h('button', { class: 'btn', type: 'button', onclick: reset }, '清除筛选')),
      ]);
    }
    noteFresh();
  }

  function reset() {
    filter = 'all';
    keyword = '';
    $('postSearch').value = '';
    seg.set('all');
    render();
  }

  /** 用户不在顶部时，新发言不打断阅读，只给一个可点的提示。 */
  function noteFresh() {
    const top = newest();
    const btn = $('postFresh');
    if (App.nearTop() || !lastTop) lastTop = top;
    const n = (data.posts || []).filter((p) => !p.is_preview && Number(p.timestamp) > lastTop).length;
    btn.hidden = n === 0;
    if (n) App.setText(btn, `${n} 条新发言`);
  }

  function markSeen() {
    if (state.view !== 'posts' || document.hidden) return;
    const top = newest();
    if (top > readSeen()) writeSeen(top);
    badge();
  }

  function badge() {
    const latest = state.pulse && state.pulse.latest_post ? Number(state.pulse.latest_post.timestamp) || 0 : 0;
    const seen = readSeen();
    const unread = seen > 0 && latest > seen;
    $('postsBadge').hidden = !unread || state.view === 'posts';
    App.unread = unread;
  }

  const seg = segmented($('postFilter'), (v) => {
    filter = v;
    render();
  });
  $('postSearch').addEventListener('input', (ev) => {
    keyword = ev.target.value.trim();
    render();
  });
  $('postFresh').addEventListener('click', () => {
    lastTop = newest();
    window.scrollTo({ top: 0 });
    noteFresh();
  });
  window.addEventListener('scroll', () => !$('postFresh').hidden && App.nearTop() && noteFresh(), { passive: true });
  $('previewBtn').addEventListener('click', (ev) =>
    run(ev.currentTarget, '正在拉取…', async () => {
      const res = await api('/api/preview', {});
      toast(res.message);
      await load('posts', true);
      window.scrollTo({ top: 0 });
    })
  );

  const leave = () => {
    leftAt = Date.now();
  };
  const back = () => {
    if (leftAt && Date.now() - leftAt > 60000) baseline = readSeen();
    leftAt = 0;
  };
  document.addEventListener('visibilitychange', () => {
    if (state.view !== 'posts') return;
    if (document.hidden) leave();
    else {
      back();
      render();
    }
  });

  on('posts', () => {
    // 第一次使用没有已读记录，以当前最新一条为起点
    if (!baseline) {
      baseline = newest();
      writeSeen(baseline);
    }
    if (state.view === 'posts') {
      render();
      markSeen();
    }
  });
  on('pulse', badge);

  App.views = App.views || {};
  App.views.posts = {
    title: '发言',
    needs: ['posts'],
    show() {
      back();
      render();
      markSeen();
    },
    hide: leave,
  };
})();
