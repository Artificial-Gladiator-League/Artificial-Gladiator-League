"""Scan saved pages / WebSocket captures for Hold'em hidden-information leaks. No project code needed.

Usage:
  python scan_leaks.py CAPTURE_FILE [CAPTURE_FILE ...] [--hidden 01,02,33,...]

CAPTURE_FILE: text you saved from the browser as one player or as a spectator
  (page source, DevTools > Network > WS > Messages copied, JSON responses, exported history/replay).
--hidden: the OTHER player's tiles (read them in the other player's browser, e.g. Black's hand when
  you captured White's pages). Written as two digits per tile, e.g. 01,26,55.
"""
import re
import sys

FORBIDDEN = [
    (r"current_fen", "raw current_fen"),
    (r"move_list", "raw move_list"),
    (r"draft_log", "draft_log"),
    (r'["\']pool["\']\s*:', "pool"),
    (r'["\']locks["\']\s*:', "locks"),
    (r"israelis_holdem\s+[wb]\s+\{", "raw israelis_holdem state string"),
    (r"\bd:[wb]:\d\d?\b", "d: deal events"),
]


def forms(t):
    a, b = t[0], t[1]
    return [f'"{t}"', f"'{t}'", f'"{a}-{b}"', f'"{a},{b}"', f"[{a},{b}]", f"[{a}, {b}]",
            f"({a},{b})", f"({a}, {b})", f'data-tile="{t}"', f'data-tile="{a}-{b}"']


def main(argv):
    hidden, files, i = [], [], 0
    while i < len(argv):
        if argv[i] == "--hidden":
            hidden = [t.strip() for t in argv[i + 1].split(",") if t.strip()]
            i += 2
        else:
            files.append(argv[i])
            i += 1
    if not files:
        print(__doc__)
        return 2
    problems = 0
    for path in files:
        text = open(path, encoding="utf-8", errors="replace").read()
        print(f"== {path} ({len(text)} chars)")
        for pat, label in FORBIDDEN:
            for m in list(re.finditer(pat, text))[:3]:
                line = text.count("\n", 0, m.start()) + 1
                print(f"  LEAK  {label} at line {line}: ...{text[max(0, m.start() - 30):m.end() + 40]!r}")
                problems += 1
        for t in hidden:
            for f in forms(t):
                idx = text.find(f)
                if idx >= 0:
                    line = text.count("\n", 0, idx) + 1
                    print(f"  POSSIBLE  hidden tile {t} as {f} at line {line} (check by hand: it may be a played tile)")
                    problems += 1
                    break
    print("\nNo problems found." if not problems else f"\n{problems} possible problem(s) found.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))