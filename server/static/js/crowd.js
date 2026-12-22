/* 全楼：楼友发言、情绪与关注名单。 */
(() => {
  'use strict';
  const { $, h, append, paint, setText, syncList, segmented, run, toast, api, on, state, data, adopt } = App;
  const { num, when } = App;

  let filter = 'all';
  let keyword = '';

  const pick = (o) => (o && typeof o === 'object' ? o : {});
  const watched = () => new Set((pick(data.crowd).watch_authors || []).map(Number));

  function visible() {
    const c = pick(data.crowd);
    const set = watched();
    const kw = keyword.toLowerCase();
    let list = (c.posts || []).slice();
    if (filter === 'hot') {
      const min = Math.min(3, Math.max(2, num(c.high_score_threshold) || 8));
      list = list.filter((p) => (num(p.score) || 0) >= min).sort((a, b) => (num(b.score) || 0) - (num(a.score) || 0));
    } else if (filter === 'watch') {
      list = list.filter((p) => set.has(Number(p.author_id)));
    } else if (filter === 'long') {
      list = list.filter((p) => String(p.body_text || '').length >= 45 || (p.image_urls || []).length > 0);
    }
    if (kw) list = list.filter((p) => `${p.author_name || ''}\n${p.quote_text || ''}\n${p.body_text || ''}`.toLowerCase().includes(kw));
    return list;
  }

  function postNode({ p, on: isWatched, primary }) {
    const date = String(p.post_date || '');
    const link = App.httpUrl(p.url);
    const hasImages = (p.image_urls || []).length > 0;
    const body = hasImages ? String(p.body_text || '').replace(/\s*\[图片\]\s*/g, '\n').trim() : p.body_text;
    return h(
      'article',
      { class: 'post is-named' },
      h('time', { class: 'post-when num' }, date.slice(11, 16), date.slice(0, 10) !== App.today() && h('small', null, date.slice(5, 10))),
      h(
        'div',
        null,
        h(
          'div',
          { class: 'post-meta' },
          h('span', { class: 'who' }, p.author_name || `UID ${p.author_id}`),
          h('span', { class: 'num' }, `#${p.lou}`),
          h('span', { class: 'when-narrow num' }, when(date)),
          num(p.score) > 0 && h('span', { class: 'tag tag-warn num' }, `${p.score} 赞`),
          h(
            'span',
            { class: 'more' },
            !primary &&
              h(
                'button',
                { class: 'btn btn-quiet btn-xs', type: 'button', 'aria-pressed': String(isWatched), data: { watchUid: String(p.author_id), watchName: p.author_name || '' } },
                isWatched ? '取消关注' : '关注'
              ),
            link && h('a', { href: link, target: '_blank', rel: 'noopener noreferrer' }, '原帖')
          )
        ),
        p.quote_text && h('blockquote', { class: 'quote' }, h('b', null, `${p.quote_author || '楼友'}：`), App.rich(p.quote_text, keyword)),
        body && h('div', { class: 'post-body' }, App.rich(body, keyword)),
        App.thumbs(p.image_urls)
      )
    );
  }

  function side(c) {
    const s = pick(c.summary);
    const m = pick(s.sentiment);
    paint($('crowdMood'), [s.total_count, s.unique_authors, s.updated_at, m], () => {
      if (!num(s.total_count)) return h('p', { class: 'muted' }, '还没有全楼数据，点「刷新」抓取一次。');
      const bull = num(m.bull_pct) ?? 50;
      return [
        h('div', { class: 'mood-label' }, m.label || '观望'),
        h('div', { class: 'split', role: 'img', 'aria-label': `乐观 ${bull}%，谨慎 ${100 - bull}%` }, h('i', { vars: { '--w': `${bull}%` } }), h('i')),
        h('div', { class: 'split-legend num' }, h('span', null, `乐观 ${bull}%`), h('span', null, `谨慎 ${100 - bull}%`)),
        h('p', { class: 'note' }, `${s.unique_authors || 0} 人的 ${s.total_count} 条发言，${s.updated_at || '--'} 更新`),
      ];
    });
    const topics = (s.hot_topics || []).filter((t) => t && t.topic);
    $('crowdTopics').parentElement.hidden = !topics.length;
    paint($('crowdTopics'), [topics, keyword], () =>
      topics.map((t) => {
        const kw = String(t.topic).split('/')[0];
        return h('button', { class: 'chip', type: 'button', 'aria-pressed': String(kw === keyword), data: { topic: kw } }, t.topic, h('span', { class: 'num' }, t.count));
      })
    );
    const names = pick(c.watch_author_names);
    const list = c.watch_authors || [];
    paint($('crowdWatch'), [list, names], () =>
      list.length
        ? list.map((uid) => {
            const nm = names[String(uid)] || `UID ${uid}`;
            return h('li', null, nm, h('button', { class: 'btn btn-quiet btn-xs', type: 'button', data: { watchUid: String(uid), watchName: nm } }, '取消关注'));
          })
        : h('li', { class: 'muted' }, '还没有关注楼友。点发言右侧的「关注」，之后 TA 发言会推到手机。')
    );
    setText($('watchNote'), list.length ? `${list.length} 人` : '');
    const ai = pick(c.ai_summary);
    $('crowdDigest').hidden = !ai.content;
    setText($('digestNote'), ai.content && ai.generated_at ? `${when(ai.generated_at)} 生成` : '');
    paint($('digestBody'), [ai.generated_at, ai.content], () => (ai.content ? [App.doc(ai.blocks, ai.content), h('p', { class: 'note' }, h('a', { href: '#/market/ai' }, '去「盘面 → 研判」重新生成'))] : []));
  }

  function render() {
    const c = data.crowd;
    if (!c) return;
    side(c);
    const set = watched();
    const primary = Number(c.primary_author_id) || 0;
    const items = visible().map((p) => ({ p, on: set.has(Number(p.author_id)), primary: Number(p.author_id) === primary }));
    const list = $('crowdList');
    App.keepPlace(list, () => syncList(list, items, {
      key: (x) => x.p.pid,
      sig: (x) => [x.on, x.primary, keyword, App.today(), x.p.score, x.p.author_name, x.p.body_text].join('\u0001'),
      make: postNode,
    }));
    const empty = $('crowdEmpty');
    empty.hidden = items.length > 0;
    if (!items.length) {
      empty.replaceChildren();
      append(empty, [
        (c.posts || []).length
          ? filter === 'watch' && !set.size
            ? '关注名单还是空的。'
            : '没有符合条件的发言。'
          : '还没有全楼发言。交易时段会自动抓取，也可以点「刷新」。',
        (c.posts || []).length > 0 &&
          h(
            'div',
            null,
            h(
              'button',
              {
                class: 'btn',
                type: 'button',
                onclick: () => {
                  filter = 'all';
                  seg.set('all');
                  search('');
                },
              },
              '清除筛选'
            )
          ),
      ]);
    }
  }

  function search(value) {
    keyword = value;
    if ($('crowdSearch').value.trim() !== value) $('crowdSearch').value = value;
    render();
  }

  const seg = segmented($('crowdFilter'), (v) => {
    filter = v;
    render();
  });
  $('crowdSearch').addEventListener('input', (ev) => {
    keyword = ev.target.value.trim();
    render();
  });
  $('crowdTopics').addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-topic]');
    if (b) search(b.dataset.topic === keyword ? '' : b.dataset.topic);
  });
  $('crowdRefresh').addEventListener('click', (ev) =>
    run(ev.currentTarget, '正在抓取…', async () => {
      const res = await api('/api/crowd/refresh', {});
      adopt('crowd', res.crowd);
      toast(res.message);
    })
  );
  document.querySelector('[data-view="crowd"]').addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-watch-uid]');
    if (!b) return;
    run(b, '', async () => {
      const res = await api('/api/crowd/watch-author', { author_id: Number(b.dataset.watchUid), author_name: b.dataset.watchName });
      adopt('crowd', res.crowd);
      toast(res.message);
    });
  });

  // 宽屏侧栏有地方，默认展开；窄屏默认收起，先看到发言
  for (const el of document.querySelectorAll('[data-view="crowd"] .fold')) el.open = window.matchMedia('(min-width: 961px)').matches;

  on('crowd', () => state.view === 'crowd' && render());

  App.views = App.views || {};
  App.views.crowd = { title: '全楼', needs: ['crowd'], show: render };
})();
