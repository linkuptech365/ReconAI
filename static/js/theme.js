(function () {
  var STORAGE_KEY = 'fw-theme-pref';
  var PREFS = ['system', 'light', 'dark'];
  var root = document.documentElement;
  var media = window.matchMedia ? window.matchMedia('(prefers-color-scheme: light)') : null;

  function readPref() {
    try {
      var v = localStorage.getItem(STORAGE_KEY);
      return PREFS.indexOf(v) >= 0 ? v : 'system';
    } catch (e) {
      return 'system';
    }
  }

  function resolve(pref) {
    if (pref === 'light' || pref === 'dark') return pref;
    return media && media.matches ? 'light' : 'dark';
  }

  function apply(pref) {
    root.setAttribute('data-theme', resolve(pref));
    root.setAttribute('data-theme-pref', pref);
  }

  function store(pref) {
    try { localStorage.setItem(STORAGE_KEY, pref); } catch (e) {}
  }

  apply(readPref());

  if (media) {
    var onChange = function () { if (readPref() === 'system') apply('system'); };
    if (media.addEventListener) media.addEventListener('change', onChange);
    else if (media.addListener) media.addListener(onChange);
  }

  // 同一浏览器的其他标签页 / iframe 修改偏好时同步
  window.addEventListener('storage', function (e) {
    if (e.key === STORAGE_KEY) apply(readPref());
  });

  window.FWTheme = {
    get: readPref,
    resolved: function () { return resolve(readPref()); },
    set: function (pref) {
      if (PREFS.indexOf(pref) < 0) return Promise.reject(new Error('invalid theme'));
      store(pref);
      apply(pref);
      return fetch('/api/auth/theme', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ theme: pref })
      }).then(function (r) { return r.json(); });
    }
  };

  // 以服务器上保存的个人偏好为准（换电脑登录也能保留），本地缓存只用于防闪烁
  if (location.pathname !== '/login') {
    fetch('/api/auth/theme', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (d && d.success && PREFS.indexOf(d.theme) >= 0 && d.theme !== readPref()) {
          store(d.theme);
          apply(d.theme);
        }
      })
      .catch(function () {});
  }
})();
