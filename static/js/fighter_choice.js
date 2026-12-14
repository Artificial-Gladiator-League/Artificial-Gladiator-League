/* Which fighter plays: shows the choice (or the missing-fighter notice) inside a dialog.
 *
 * The page only asks for what the signed-in user has. The server decides again when the game is created,
 * so this script never decides anything. Names are fighter names typed by users, so they are only ever
 * set with textContent.
 */
(function () {
  'use strict';

  var URL = window.AGL_FIGHTER_CHOICES_URL;

  function load() {
    if (!URL) return Promise.resolve({});
    return fetch(URL, { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
      .then(function (res) {
        var type = res.headers.get('content-type') || '';
        return res.ok && type.indexOf('json') !== -1 ? res.json() : {};
      })
      .catch(function () { return {}; });
  }

  function el(tag, text, className) {
    var node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function link(href, text) {
    var a = el('a', text, 'underline text-brand');
    a.href = href;
    return a;
  }

  /* Fill `box` for one game. `input` is the hidden field that is sent as "fighter". `submit` is the button to
   * hold back while there is nothing to play with. Returns whether the player can start. */
  function render(box, info, input, submit) {
    box.textContent = '';
    input.value = '';
    var ok = true;
    if (!info) {
      box.classList.add('hidden');
    } else if (info.missing) {
      ok = false;
      box.classList.remove('hidden');
      var note = el('p', info.need + ' ', 'text-sm text-red-300');
      note.appendChild(link(info.builder_url, 'Build a fighter'));
      note.appendChild(document.createTextNode(' or '));
      note.appendChild(link(info.upload_url, 'upload a skill file'));
      note.appendChild(document.createTextNode('.'));
      box.appendChild(note);
    } else if (info.needs_choice) {
      box.classList.remove('hidden');
      box.appendChild(el('span', 'Who plays', 'text-xs uppercase tracking-widest text-gray-500 font-semibold mb-2 block'));
      info.options.forEach(function (option, index) {
        var label = el('label', '', 'flex items-center gap-2 text-sm py-1 cursor-pointer');
        var radio = document.createElement('input');
        radio.type = 'radio';
        radio.name = 'fighter_choice_' + info.game;
        radio.value = option.source;
        radio.checked = index === 0;
        radio.addEventListener('change', function () { input.value = radio.value; });
        label.appendChild(radio);
        label.appendChild(el('span', option.label + ': ' + option.name + ' (version ' + option.version + ')'));
        box.appendChild(label);
      });
      input.value = info.options[0].source;
    } else {
      box.classList.remove('hidden');
      var only = info.options[0];
      input.value = only.source;
      box.appendChild(el('p', 'Plays with your ' + only.label.toLowerCase() + ': ' + only.name + '.', 'text-sm text-gray-300'));
    }
    if (submit) {
      submit.disabled = !ok;
      submit.classList.toggle('opacity-50', !ok);
    }
    return ok;
  }

  window.AGLFighters = { load: load, render: render };
})();
