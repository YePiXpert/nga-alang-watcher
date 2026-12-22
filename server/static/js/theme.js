/* 在样式生效前确定外观，避免浅色用户打开时先闪一下深色。 */
(() => {
  'use strict';
  const KEY = 'nga-theme';
  const system = window.matchMedia('(prefers-color-scheme: light)');

  const read = () => {
    try {
      const v = localStorage.getItem(KEY);
      return v === 'light' || v === 'auto' ? v : 'dark';
    } catch (e) {
      return 'dark';
    }
  };

  const apply = () => {
    const choice = read();
    const theme = choice === 'auto' ? (system.matches ? 'light' : 'dark') : choice;
    document.documentElement.dataset.theme = theme;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = theme === 'light' ? '#f4f6f9' : '#16181d';
  };

  window.NgaTheme = {
    get: read,
    set(choice) {
      try {
        localStorage.setItem(KEY, choice);
      } catch (e) {
        /* 隐私模式下无法保存，仅本次生效 */
      }
      apply();
    },
  };
  system.addEventListener('change', apply);
  apply();
})();
