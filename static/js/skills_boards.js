/* Boards and move wording for the fight page, for the games that chess.js and Chessground do not cover.
   Breakthrough: an 8x8 grid worked out from the moves alone, drawn with the lobby's colours and pieces.
   Israelis and Israelis Hold'em: the move list is worded here; the board itself is the site's own
   IsraelisUI / IsraelisHoldemUI (templates/games/partials), fed with the boards the server sends.
   Pure helpers plus DOM drawing; nothing is read from the network, and text goes in with textContent. */
(function (root) {
  'use strict';

  var FILES = 'abcdefgh';

  // ── Breakthrough ────────────────────────────────────────────────────────
  function btStart() {
    var grid = [];
    for (var r = 0; r < 8; r++) grid.push(new Array(8).fill(r < 2 ? 'B' : (r > 5 ? 'W' : '.')));
    return grid;
  }

  function btSquare(name) {
    var col = FILES.indexOf(name.charAt(0));
    var row = 8 - parseInt(name.charAt(1), 10);
    return (col < 0 || row < 0 || row > 7 || isNaN(row)) ? null : { row: row, col: col };
  }

  // Every position after each move ("b2b3"), and each move in plain words.
  function btBuild(moves) {
    var grid = btStart();
    var grids = [grid.map(function (row) { return row.slice(); })];
    var plies = [];
    moves.forEach(function (move) {
      var from = btSquare(move.slice(0, 2)), to = btSquare(move.slice(2, 4));
      var info = { from: move.slice(0, 2), to: move.slice(2, 4), capture: false, text: move };
      if (from && to) {
        info.capture = grid[to.row][to.col] !== '.';
        grid[to.row][to.col] = grid[from.row][from.col];
        grid[from.row][from.col] = '.';
        info.text = info.from + (info.capture ? ' takes ' : ' to ') + info.to;
      }
      plies.push(info);
      grids.push(grid.map(function (row) { return row.slice(); }));
    });
    return { grids: grids, plies: plies };
  }

  function div(className) {
    var node = document.createElement('div');
    node.className = className;
    return node;
  }

  // Draws one position. With flipped, the board is turned round so the viewer's side is at the bottom.
  function btDraw(host, grid, lastMove, flipped) {
    host.replaceChildren();
    var board = div('fm-bt');
    for (var r = 0; r < 8; r++) {
      for (var c = 0; c < 8; c++) {
        var row = flipped ? 7 - r : r, col = flipped ? 7 - c : c;
        var name = FILES.charAt(col) + (8 - row);
        var cell = div('fm-bt-sq ' + ((row + col) % 2 ? 'is-dark' : 'is-light'));
        if (lastMove && (name === lastMove[0] || name === lastMove[1])) cell.classList.add('is-last');
        var piece = grid[row][col];
        if (piece !== '.') cell.appendChild(div('fm-bt-piece fm-bt-piece--' + piece.toLowerCase()));
        board.appendChild(cell);
      }
    }
    host.appendChild(board);
  }

  // ── Israelis and Israelis Hold'em ───────────────────────────────────────
  function tileText(tile) { return '(' + tile.charAt(0) + ',' + tile.charAt(1) + ')'; }
  function placeText(place) {
    return place === 'bar' ? 'the bar' : (place === 'off' ? 'off the board' : 'point ' + place);
  }

  // One event of the public move list: "p:w:35" a tile, "m:w:13:10" a checker step, "x:w" the end of
  // a turn, "n:2" a new deal. side is 0 for White and 1 for Black, or null for a deal.
  function israelisRow(event, names) {
    var part = String(event).split(':');
    var side = part[1] === 'w' ? 0 : (part[1] === 'b' ? 1 : null);
    var who = side === null ? '' : names[side];
    if (part[0] === 'p') {
      return { side: side, text: part[2] === '00' ? who + ' passes (0,0)' : who + ' plays ' + tileText(part[2]), quiet: false };
    }
    if (part[0] === 'm') {
      return { side: side, text: who + ' moves from ' + placeText(part[2]) + ' to ' + placeText(part[3]), quiet: false };
    }
    if (part[0] === 'x') return { side: side, text: who + ' ends the turn', quiet: true };
    if (part[0] === 'n') return { side: null, text: 'New tiles are dealt', quiet: true };
    return { side: null, text: String(event), quiet: true };
  }

  // Profile tab: the game title opens and closes that game's fighter cards.
  document.addEventListener('click', function (e) {
    var toggle = e.target.closest ? e.target.closest('.game-toggle') : null;
    if (!toggle) return;
    e.preventDefault();
    var panel = document.getElementById(toggle.getAttribute('aria-controls'));
    if (!panel) return;
    var open = panel.hidden;
    panel.hidden = !open;
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open) {
      // Calendars rendered while hidden had no width, so jump them to the latest day again.
      panel.querySelectorAll('.heatmap-scroll').forEach(function (s) { s.scrollLeft = s.scrollWidth; });
    }
  });

  root.AglBoards = { btBuild: btBuild, btDraw: btDraw, israelisRow: israelisRow };
})(window);
