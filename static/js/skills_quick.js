/* Quick Challenge pages: the countdown, the automatic send at 0, the copy button and the wait for the friend.
   The server keeps every deadline; this file only shows them. The clock counts from the seconds the server sent
   with the page, so a wrong clock in the browser changes nothing. The pages work without this file. */
(function () {
  'use strict';
  var POLL_MS = 2000;
  var MAX_POLL_ERRORS = 5;

  var clock = document.getElementById('qc-clock');
  var form = document.getElementById('sk-form');
  var wait = document.getElementById('qc-wait');
  var deadline = null;

  function format(seconds) {
    var m = Math.floor(seconds / 60), s = seconds % 60;
    return m + ':' + (s < 10 ? '0' : '') + s;
  }

  function setLeft(seconds) {
    deadline = performance.now() + seconds * 1000;
    tick();
  }

  function tick() {
    if (!clock || deadline === null) return;
    var left = Math.max(0, Math.ceil((deadline - performance.now()) / 1000));
    clock.textContent = format(left);
    if (form && left === 0 && !form.dataset.sent) {
      form.dataset.sent = '1';
      document.getElementById('qc-auto').value = '1';
      form.submit();
    }
  }

  if (clock) {
    var start = parseInt(clock.dataset.secondsLeft, 10);
    if (!isNaN(start)) {
      setLeft(start);
      setInterval(tick, 500);
    }
  }

  // ── Copy the link ───────────────────────────────────────
  var copy = document.getElementById('qc-copy');
  if (copy) {
    var link = document.getElementById('qc-link');
    var note = document.getElementById('qc-copy-status');
    link.addEventListener('focus', function () { link.select(); });
    copy.addEventListener('click', function () {
      var done = function () { note.textContent = 'Copied. Send it to your friend.'; };
      var fail = function () { link.select(); note.textContent = 'Press Ctrl+C to copy the link.'; };
      if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(link.value).then(done, fail);
      else { link.select(); try { document.execCommand('copy') ? done() : fail(); } catch (e) { fail(); } }
    });
  }

  // ── Waiting for the friend ──────────────────────────────
  if (wait) {
    var errors = 0;
    var poll = function () {
      fetch(wait.dataset.statusUrl, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
        .then(function (response) { if (!response.ok) throw new Error('not ok'); return response.json(); })
        .then(function (body) {
          errors = 0;
          if (body.phase !== wait.dataset.phase) { window.location.reload(); return; }
          if (typeof body.seconds_left === 'number') setLeft(body.seconds_left);
          setTimeout(poll, POLL_MS);
        })
        .catch(function () {
          errors += 1;
          if (errors < MAX_POLL_ERRORS) setTimeout(poll, POLL_MS);
        });
    };
    setTimeout(poll, POLL_MS);
  }
})();
