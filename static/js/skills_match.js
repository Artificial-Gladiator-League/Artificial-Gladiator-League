/* Fight page: waits for the worker, then plays the match back on a board.
   Chess uses Chessground and chess.js (loaded once by base.html, like the lobby and ShiRi pages).
   Breakthrough is drawn by skills_boards.js. Israelis and Israelis Hold'em use the site's own tile boards
   (IsraelisUI / IsraelisHoldemUI), which the page includes. One driver per game turns the data from the
   server into rows for the move list and a draw(position) function; everything else is shared.
   Everything from the server is put on the page with textContent, never as HTML. */
(function () {
  'use strict';
  var root = document.getElementById('fm');
  if (!root) return;

  var POLL_MS = 1500;
  var MAX_POLL_ERRORS = 5;
  var LIBS_WAIT_MS = 8000;
  var SPEEDS = { slow: 2000, normal: 1000, fast: 500, faster: 250 };
  var reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  var waitBox = document.getElementById('fm-wait');
  var failBox = document.getElementById('fm-fail');
  var replayBox = document.getElementById('fm-replay');
  var $ = function (id) { return document.getElementById(id); };

  function show(which) {
    waitBox.hidden = which !== 'wait';
    failBox.hidden = which !== 'fail';
    replayBox.hidden = which !== 'replay';
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  // ── Waiting for the worker ──────────────────────────────────────────────
  var pollErrors = 0;
  function poll() {
    fetch(root.dataset.statusUrl, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
      .then(function (response) {
        if (!response.ok) throw new Error('not ok');
        return response.json();
      })
      .then(function (body) {
        pollErrors = 0;
        if (body.state === 'done') whenBoardReady(function () { start(body.replay, body.watch); });
        else if (body.state === 'failed') show('fail');
        else setTimeout(poll, POLL_MS);
      })
      .catch(function () {
        pollErrors += 1;
        if (pollErrors >= MAX_POLL_ERRORS) show('fail');
        else setTimeout(poll, POLL_MS);
      });
  }

  // Only chess needs a library from the network; the other boards are drawn by the site's own code.
  function whenBoardReady(callback) {
    if (root.dataset.game !== 'chess' || (window.Chessground && window.Chess)) return callback();
    var done = false;
    function go() { if (!done) { done = true; callback(); } }
    window.addEventListener('cg-ready', go, { once: true });
    setTimeout(function () { if (!done) { done = true; show('fail'); } }, LIBS_WAIT_MS);
  }

  // ── One driver per game ─────────────────────────────────────────────────
  // A driver returns { rows: [{ text, side, quiet }], draw(position) }. Row i is the move that leads to
  // position i + 1. "quiet" rows (a new deal, the end of a turn) are never decided by a skill.
  function chessDriver(data, bottomSide) {
    var built = window.AglReplay.buildPlies(window.Chess, data.moves);
    var board = window.Chessground($('fm-board'), {
      fen: built.fens[0], orientation: bottomSide === 0 ? 'white' : 'black', viewOnly: true, coordinates: true,
      highlight: { lastMove: true, check: true },
      animation: { enabled: !reduceMotion, duration: 250 },
      drawable: { enabled: false }
    });
    return {
      rows: built.plies.map(function (ply, i) {
        return { text: (Math.floor(i / 2) + 1) + (i % 2 ? '...' : '.') + ' ' + ply.san, side: i % 2, quiet: false };
      }),
      draw: function (pos) {
        var last = pos > 0 ? built.plies[pos - 1] : null;
        board.set({ fen: built.fens[pos], check: last ? last.check : false, lastMove: last ? [last.from, last.to] : undefined });
      }
    };
  }

  function breakthroughDriver(data, bottomSide) {
    var built = window.AglBoards.btBuild(data.moves);
    var host = $('fm-board');
    return {
      rows: built.plies.map(function (ply, i) {
        return { text: (Math.floor(i / 2) + 1) + (i % 2 ? '...' : '.') + ' ' + ply.text, side: i % 2, quiet: false };
      }),
      draw: function (pos) {
        var last = pos > 0 ? built.plies[pos - 1] : null;
        window.AglBoards.btDraw(host, built.grids[pos], last ? [last.from, last.to] : null, bottomSide === 1);
      }
    };
  }

  // The boards for Israelis come from the server, one after every move.
  function israelisDriver(data, bottomSide, names) {
    var UI = data.game === 'israelis_holdem' ? window.IsraelisHoldemUI : window.IsraelisUI;
    if (!UI || !data.frames || data.frames.length !== data.moves.length + 1) throw new Error('no board');
    var ui = UI.create($('fm-board'), { readOnly: true, myColor: null, orientation: bottomSide === 0 ? 'w' : 'b', names: { w: names[0], b: names[1] } });
    return {
      rows: data.moves.map(function (event) { return window.AglBoards.israelisRow(event, names); }),
      draw: function (pos) { ui.render(data.frames[pos]); }
    };
  }

  var DRIVERS = { chess: chessDriver, breakthrough: breakthroughDriver, israelis: israelisDriver, israelis_holdem: israelisDriver };

  // ── Replay ──────────────────────────────────────────────────────────────
  // With `watch` (a Quick Challenge) the server's clock decides which move is on the board, so both players see the
  // same move at the same time: watch = { elapsed_ms, limit_ms, step_ms } says how long ago the replay began, when the
  // viewing ends (the result is shown then) and how long each move stays. Any control pauses the live view.
  function start(data, watch) {
    var total = (data.moves || []).length;
    var why = window.AglReplay.messagesByMove(data.messages);
    var privateSides = data.private_sides || [];

    var names = data.fighters.map(function (fighter) { return fighter.name; });
    var you = data.you === null || data.you === undefined ? 0 : data.you;
    var bottomSide = you;
    var topSide = 1 - you;
    $('fm-top').textContent = names[topSide] + ' (' + (topSide === 0 ? 'White' : 'Black') + ')';
    $('fm-bottom').textContent = names[bottomSide] + ' (' + (bottomSide === 0 ? 'White' : 'Black') + ')';

    var driver;
    try {
      driver = DRIVERS[data.game](data, bottomSide, names);
    } catch (err) {
      show('fail');
      return;
    }

    function noMessage(row) {
      if (row.quiet || row.side === null) return '';
      return privateSides.indexOf(row.side) !== -1 ? 'This fighter keeps its skills private.' : 'No skill decided this move.';
    }

    // Move list
    var list = $('fm-moves');
    var rows = driver.rows.map(function (row, i) {
      var item = el('li');
      var button = el('button', 'fm-move');
      button.type = 'button';
      button.dataset.i = String(i);
      button.appendChild(el('span', 'fm-san', row.text));
      var message = why[i];
      var detail = message ? message.text : noMessage(row);
      if (detail) button.appendChild(el('span', 'fm-why', detail));
      button.addEventListener('click', function () { pause(); goTo(i + 1); });
      item.appendChild(button);
      list.appendChild(item);
      return button;
    });

    // Skill cards
    var handBox = $('fm-hands');
    var cardNodes = {};
    (data.cards || []).forEach(function (cards, side) {
      if (!cards.length) return;
      var hand = el('section', 'fm-hand');
      hand.appendChild(el('h3', 'fm-hand-title', side === data.you ? 'Your skills: ' + names[side] : names[side] + "'s skills"));
      var ul = el('ul', 'fm-cards');
      cards.forEach(function (card) {
        var li = el('li', 'fm-card');
        li.appendChild(el('span', 'fm-card-text', card.text));
        li.appendChild(el('span', 'fm-card-strength', card.strength));
        li.appendChild(el('span', 'fm-card-fired', 'Used on this move'));
        cardNodes[window.AglReplay.cardKey(side, card.rule)] = li;
        ul.appendChild(li);
      });
      hand.appendChild(ul);
      handBox.appendChild(hand);
    });

    var now = $('fm-now');
    var result = $('fm-result');
    $('fm-result-title').textContent = data.outcome.title;
    $('fm-result-detail').textContent = data.outcome.detail;
    result.className = 'fm-result fm-result--' + data.outcome.kind;

    var pos = 0;
    var timer = null;
    var following = false;
    var speed = $('fm-speed');
    var playButton = $('fm-play');
    var buttons = { first: $('fm-first'), prev: $('fm-prev'), next: $('fm-next'), last: $('fm-last') };

    function goTo(target) {
      pos = Math.max(0, Math.min(total, target));
      driver.draw(pos);
      Object.keys(cardNodes).forEach(function (key) { cardNodes[key].classList.remove('is-fired'); });
      rows.forEach(function (row, i) {
        if (i === pos - 1) row.setAttribute('aria-current', 'step'); else row.removeAttribute('aria-current');
      });
      if (pos === 0) {
        now.textContent = total ? 'Start of the game. Press play to watch the fight.' : 'No moves were played.';
      } else {
        var current = driver.rows[pos - 1];
        var message = why[pos - 1];
        var plain = noMessage(current);
        now.textContent = message ? message.text : (plain ? 'Move ' + pos + ': ' + plain.charAt(0).toLowerCase() + plain.slice(1) : current.text + '.');
        var firedCard = message && cardNodes[window.AglReplay.cardKey(message.side, message.rule)];
        if (firedCard) firedCard.classList.add('is-fired');
        var row = rows[pos - 1];
        if (row.offsetTop < list.scrollTop || row.offsetTop + row.offsetHeight > list.scrollTop + list.clientHeight) {
          list.scrollTop = row.offsetTop - list.clientHeight / 2;
        }
      }
      buttons.first.disabled = buttons.prev.disabled = pos === 0;
      buttons.next.disabled = buttons.last.disabled = pos === total;
      result.hidden = pos !== total;
    }

    function tick() {
      if (pos >= total) return pause();
      goTo(pos + 1);
      timer = setTimeout(tick, SPEEDS[speed.value] || SPEEDS.normal);
    }
    function play() {
      if (watch) { following = true; goTo(liveTarget()); label(); return; }
      if (!total) return;
      if (pos >= total) goTo(0);
      playButton.textContent = 'Pause';
      playButton.setAttribute('aria-pressed', 'true');
      timer = setTimeout(tick, SPEEDS[speed.value] || SPEEDS.normal);
    }
    function pause() {
      clearTimeout(timer);
      timer = null;
      following = false;
      label();
    }
    function label() {
      var on = !!timer || following;
      playButton.textContent = on ? 'Pause' : (watch ? 'Follow live' : 'Play');
      playButton.setAttribute('aria-pressed', on ? 'true' : 'false');
    }

    // Quick Challenge: the position the server's clock says it is now.
    var startedAt = watch ? performance.now() - watch.elapsed_ms : 0;
    function liveTarget() {
      var elapsed = Math.min(watch.limit_ms, performance.now() - startedAt);
      return elapsed >= watch.limit_ms ? total : Math.min(total, Math.floor(elapsed / Math.max(1, watch.step_ms)));
    }

    playButton.addEventListener('click', function () { if (timer || following) pause(); else play(); });
    buttons.first.addEventListener('click', function () { pause(); goTo(0); });
    buttons.prev.addEventListener('click', function () { pause(); goTo(pos - 1); });
    buttons.next.addEventListener('click', function () { pause(); goTo(pos + 1); });
    buttons.last.addEventListener('click', function () { pause(); goTo(total); });
    speed.addEventListener('change', function () { if (timer) { pause(); play(); } });
    replayBox.addEventListener('keydown', function (event) {
      if (event.target.tagName === 'SELECT' || event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.key === 'ArrowLeft') { event.preventDefault(); pause(); goTo(pos - 1); }
      else if (event.key === 'ArrowRight') { event.preventDefault(); pause(); goTo(pos + 1); }
    });

    show('replay');
    if (watch) {
      var finished = false;
      var follow = function () {
        var target = liveTarget();
        if (target >= total && Math.min(watch.limit_ms, performance.now() - startedAt) >= watch.limit_ms && !finished) {
          finished = true;      // the viewing time is over: everyone jumps to the result
          pause();
          goTo(total);
        } else if (following && target !== pos) {
          goTo(target);
        }
      };
      following = true;
      goTo(liveTarget());
      label();
      follow();
      setInterval(follow, 250);
      return;
    }
    goTo(0);
    if (!reduceMotion) setTimeout(play, 600);
  }

  poll();
})();
