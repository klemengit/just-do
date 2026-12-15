// Boot error banner and client-log reporter. A classic script (not inline) so that the CSP can be script-src 'self'.
(function () {
  // Folder prefix of the app relative to the server root, set on the script tag (data-base).
  var base = (document.currentScript && document.currentScript.getAttribute('data-base')) || '';
  var shown = false;
  function show(msg) {
    if (shown) return;
    shown = true;
    var go = function () {
      var d = document.createElement('div');
      d.style.cssText = 'position:fixed;left:0;right:0;bottom:0;z-index:2147483647;padding:12px 16px;'
        + 'background:#b00020;color:#fff;font:14px system-ui,sans-serif;word-break:break-word';
      d.textContent = 'Error: ' + msg + ' ';
      var a = document.createElement('a');
      a.href = base + 'reset'; a.textContent = 'Reset app'; a.style.cssText = 'color:#fff;font-weight:bold';
      d.appendChild(a);
      document.body.appendChild(d);
    };
    if (document.body) go(); else document.addEventListener('DOMContentLoaded', go);
  }
  function send(o) {
    o.ua = navigator.userAgent;
    o.version = window.__version;
    try {
      var headers = { 'Content-Type': 'application/json' };
      var token = window.__authToken && window.__authToken();  // the public address only takes reports from signed-in devices
      if (token) headers.Authorization = 'Bearer ' + token;
      fetch(base + 'api/client-log', { method: 'POST', keepalive: true, headers: headers, body: JSON.stringify(o) }).catch(function () {});
    } catch (e) { /* ignore */ }
  }
  addEventListener('error', function (e) {
    var m = e.message || String(e.error || 'error');
    send({ msg: m, src: e.filename, line: e.lineno, col: e.colno, stack: e.error && e.error.stack });
    show(m);
  });
  addEventListener('unhandledrejection', function (e) {
    var r = e.reason, m = (r && r.message) || String(r);
    send({ msg: m, stack: r && r.stack });
    show(m);
  });
  setTimeout(function () {
    if (window.__booted) return;
    send({ msg: 'boot timeout' });
    show('boot timeout');
  }, 10000);
})();
