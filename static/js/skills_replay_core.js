/* Replay helpers shared by the fight page (skills_match.js) and the home page board.
   Pure functions: no page elements, no network. Needs chess.js (window.Chess), loaded by base.html. */
(function (root) {
  'use strict';

  // A list of moves like "e2e4" -> the position after every move, and each move in short notation.
  function buildPlies(Chess, uci) {
    var game = new Chess();
    var fens = [game.fen()];
    var plies = [];
    uci.forEach(function (move) {
      var info = { san: move, from: move.slice(0, 2), to: move.slice(2, 4), check: false };
      try {
        var made = game.move({ from: info.from, to: info.to, promotion: move.length > 4 ? move.charAt(4) : undefined });
        if (made) info.san = made.san;
        info.check = game.inCheck();
      } catch (err) { /* keep the raw move text */ }
      plies.push(info);
      fens.push(game.fen());
    });
    return { plies: plies, fens: fens };
  }

  // The skill message for each move, by move number (the "ev" the server wrote).
  function messagesByMove(messages) {
    var why = {};
    (messages || []).forEach(function (message) { why[message.ev] = message; });
    return why;
  }

  // Chess: White moves on even plies. A private fighter's moves say nothing about its skills.
  function noMessage(privateSides, i) {
    return (privateSides || []).indexOf(i % 2) !== -1 ? 'This fighter keeps its skills private.' : 'No skill decided this move.';
  }

  // The key that ties a message to its skill card.
  function cardKey(side, rule) { return side + ':' + rule; }

  root.AglReplay = { buildPlies: buildPlies, messagesByMove: messagesByMove, noMessage: noMessage, cardKey: cardKey };
})(window);
