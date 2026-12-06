// Login page: POST /api/login {"pin"} with X-Control: 1, then go to ?next= (same-origin path) or /.
(function () {
  'use strict';
  var form = document.getElementById('form');
  var pin = document.getElementById('pin');
  var err = document.getElementById('err');
  var btn = document.getElementById('submit');
  var showCb = document.getElementById('show');
  var params = new URLSearchParams(location.search);
  var next = params.get('next') || '/';
  // only a same-origin absolute path, never another host: "//evil" and "/\evil" (browsers read "\" as "/") are refused
  if (!/^\/(?![\/\\])/.test(next)) next = '/';
  var busy = false;

  function setError(msg) {
    err.textContent = msg || '';
    pin.setAttribute('aria-invalid', msg ? 'true' : 'false');
    if (msg) {
      pin.focus();
      pin.select();
    }
  }

  showCb.addEventListener('change', function () {
    pin.type = showCb.checked ? 'text' : 'password';
    pin.focus();
  });

  pin.addEventListener('input', function () {
    // digits only; the numeric keyboard can still offer punctuation on some phones
    var clean = pin.value.replace(/\D+/g, '').slice(0, 8);
    if (clean !== pin.value) pin.value = clean;
    if (err.textContent) setError('');
  });

  form.addEventListener('submit', function (e) {
    e.preventDefault();
    if (busy) return;
    var v = pin.value.trim();
    if (!/^\d{4,8}$/.test(v)) {
      setError('The PIN is 4 to 8 digits.');
      return;
    }
    busy = true;
    btn.classList.add('busy');
    btn.disabled = true;
    var ctl = new AbortController();
    var t = setTimeout(function () { ctl.abort(); }, 15000);
    fetch('/api/login', {
      method: 'POST',
      cache: 'no-store',
      credentials: 'same-origin',
      signal: ctl.signal,
      headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-Control': '1' },
      body: JSON.stringify({ pin: v }),
    }).then(function (res) {
      return res.text().then(function (text) {
        var body = null;
        try { body = text ? JSON.parse(text) : null; } catch (_) { body = null; }
        if (res.ok && body && body.ok !== false) {
          location.replace(next);
          return;
        }
        if (res.status === 429) setError('Too many wrong PINs — wait 10 minutes and try again.');
        else if (res.status === 401 || res.status === 403) setError((body && body.error) || 'Wrong PIN.');
        else setError((body && body.error) || ('Login failed (' + res.status + ').'));
        finish();
      });
    }).catch(function (e2) {
      setError(e2 && e2.name === 'AbortError' ? 'The PC did not answer — is it awake and on the same Wi-Fi?' : 'Cannot reach the PC — check the Wi-Fi.');
      finish();
    });
    function finish() {
      clearTimeout(t);
      busy = false;
      btn.classList.remove('busy');
      btn.disabled = false;
    }
  });
})();
