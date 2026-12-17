/* Builder page: tabs, live summary, copy button and the upload drop zone.
   The page works as plain forms without this file; this adds the live parts. */
(function () {
  'use strict';
  var page = document.getElementById('sk-page');
  if (!page) return;
  var maxSkills = parseInt(page.dataset.maxSkills, 10);
  var maxBytes = parseInt(page.dataset.maxBytes, 10);

  // ── Tabs ─────────────────────────────────────────────
  var tabs = Array.prototype.slice.call(document.querySelectorAll('.sk-tab'));
  tabs.forEach(function (tab) {
    tab.addEventListener('click', function (event) {
      event.preventDefault();
      tabs.forEach(function (other) {
        var on = other === tab;
        other.setAttribute('aria-selected', on ? 'true' : 'false');
        document.getElementById(other.dataset.panel).hidden = !on;
      });
    });
  });

  // ── Builder ──────────────────────────────────────────
  var form = document.getElementById('sk-form');
  var cards = Array.prototype.slice.call(form.querySelectorAll('.sk-card'));
  var nameInput = document.getElementById('sk-name-input');
  var summary = document.getElementById('sk-summary');
  var count = document.getElementById('sk-count');

  // Same wording as strength_phrase() in apps/skills/builder.py
  function phrase(w) {
    if (w === 0) return 'Ignore it (0)';
    var a = Math.abs(w);
    var amount = a <= 3 ? 'a little' : a <= 6 ? 'a fair amount' : a <= 8 ? 'a lot' : 'more than anything';
    return (w > 0 ? 'Do it ' : 'Avoid it ') + amount + ' (' + (w > 0 ? '+' : '') + w + ')';
  }

  function describe(card) {
    var parts = [card.querySelector('.sk-sentence').textContent.trim()];
    card.querySelectorAll('[data-kind]').forEach(function (field) {
      if (field.dataset.kind === 'bool') {
        if (field.checked) parts.push(field.dataset.sentence);
      } else if (field.value !== '') {
        parts.push(field.dataset.sentence.replace(/\.$/, '') + ': ' + field.value + '.');
      }
    });
    return parts.join(' ');
  }

  function element(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function update() {
    var chosen = [];
    cards.forEach(function (card) {
      var box = card.querySelector('.sk-use-input');
      var range = card.querySelector('.sk-range');
      var weight = parseFloat(range.value) || 0;
      card.querySelector('.sk-strength-out').textContent = phrase(weight);
      range.setAttribute('aria-valuetext', phrase(weight));
      if (box.checked) chosen.push({ card: card, weight: weight });
    });
    cards.forEach(function (card) {
      var box = card.querySelector('.sk-use-input');
      box.disabled = !box.checked && chosen.length >= maxSkills;
      card.classList.toggle('is-locked', box.disabled);
    });
    count.textContent = chosen.length + ' of ' + maxSkills + ' chosen';

    summary.textContent = '';
    if (!chosen.length) {
      summary.appendChild(element('p', 'sk-sum-lead', 'Add a skill and your fighter appears here.'));
      return;
    }
    var lead = element('p', 'sk-sum-lead');
    lead.appendChild(element('strong', '', nameInput.value.trim() || 'This fighter'));
    lead.appendChild(document.createTextNode(' plays ' + page.dataset.gameLabel + ' with ' + chosen.length +
      (chosen.length === 1 ? ' skill' : ' skills') + ', strongest first.'));
    summary.appendChild(lead);
    var list = element('ul', 'sk-sum-list');
    chosen.sort(function (a, b) { return Math.abs(b.weight) - Math.abs(a.weight); }).forEach(function (item) {
      var row = element('li', item.weight < 0 ? 'is-avoid' : item.weight > 0 ? 'is-do' : '');
      row.appendChild(element('span', 'sk-sum-text', describe(item.card)));
      row.appendChild(element('span', 'sk-sum-strength', phrase(item.weight)));
      list.appendChild(row);
    });
    summary.appendChild(list);
  }
  form.addEventListener('input', update);
  form.addEventListener('change', update);
  update();

  // ── Copy instructions ────────────────────────────────
  var copyText = function (text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise(function (resolve, reject) {
      var area = document.createElement('textarea');
      area.value = text;
      area.setAttribute('readonly', '');
      area.style.position = 'fixed';
      area.style.opacity = '0';
      document.body.appendChild(area);
      area.select();
      var ok = false;
      try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
      document.body.removeChild(area);
      ok ? resolve() : reject();
    });
  };

  // Loads a text once, enables the button when it is ready and copies it on click.
  var wireCopy = function (button, status, loadFailed, copied, copyFailed) {
    var loaded = null;
    fetch(button.dataset.src, { credentials: 'same-origin' })
      .then(function (response) { if (!response.ok) throw new Error(); return response.text(); })
      .then(function (text) { loaded = text; button.disabled = false; })
      .catch(function () { status.textContent = loadFailed; });
    button.addEventListener('click', function () {
      copyText(loaded).then(function () { status.textContent = copied; },
                            function () { status.textContent = copyFailed; });
    });
  };

  var copyButton = document.getElementById('sk-copy');
  if (copyButton) {
    wireCopy(copyButton, document.getElementById('sk-copy-status'),
      'The instructions did not load. Use the link below to open them as text.',
      'Copied. Now paste it into your assistant.',
      'Your browser did not allow copying. Open the instructions as text with the link below and copy them there.');
  }
  var specButton = document.getElementById('sk-copy-spec');
  if (specButton) {
    wireCopy(specButton, document.getElementById('sk-copy-spec-status'),
      'skills.md did not load. Use the link to open it as text.',
      'Copied. Now paste it into your assistant.',
      'Your browser did not allow copying. Open skills.md as text with the link and copy it there.');
  }

  // ── Upload drop zone ─────────────────────────────────
  var drop = document.getElementById('sk-drop');
  if (drop) {
    var input = document.getElementById('sk-file');
    var fileName = document.getElementById('sk-file-name');
    var fileError = document.getElementById('sk-file-error');
    var problem = function (file) {
      if (!/\.json$/i.test(file.name)) return 'Choose a file that ends in .json. That is the small text file a fighter is saved in.';
      if (file.size > maxBytes) return 'That file is too large. A fighter file is under ' + page.dataset.maxSize + '. Make sure you picked the fighter file.';
      return '';
    };
    var show = function () {
      var file = input.files && input.files[0];
      fileName.textContent = file ? file.name : '';
      fileError.textContent = file ? problem(file) : '';
    };
    input.addEventListener('change', show);
    ['dragenter', 'dragover'].forEach(function (type) {
      drop.addEventListener(type, function (event) { event.preventDefault(); drop.classList.add('is-over'); });
    });
    ['dragleave', 'drop'].forEach(function (type) {
      drop.addEventListener(type, function () { drop.classList.remove('is-over'); });
    });
    drop.addEventListener('drop', function (event) {
      event.preventDefault();
      if (event.dataTransfer && event.dataTransfer.files.length) {
        input.files = event.dataTransfer.files;
        show();
      }
    });
    document.getElementById('sk-upload-form').addEventListener('submit', function (event) {
      var file = input.files && input.files[0];
      if (file && problem(file)) event.preventDefault();
    });
  }
})();
