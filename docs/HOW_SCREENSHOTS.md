# Refreshing the how-it-works pictures

The no-code path in "How Artificial Gladiator League works" (home page) shows three pictures:
the builder, a replay with a lit skill card, and the arena. Each has a phone and a desktop WebP
file in `static/img/how/` (`builder-`, `replay-`, `arena-` + `phone` or `desktop`, each under 100 KB).

Run again after the builder, replay or arena looks different:

    .\.venv\Scripts\python.exe tools\how_screenshots.py

It needs Playwright in `.venv` only (not in `requirements.txt`):

    .\.venv\Scripts\python.exe -m pip install playwright
    .\.venv\Scripts\python.exe -m playwright install chromium

What it does: makes a temporary database (set by `AGL_TEST_DB_FILE`, used only by `settings_test.py`),
adds made-up demo data (`demo_coach`, `demo_rival`, three chess fighters, one finished fight), starts a
throwaway server on port 8765, takes the pictures at 390 px and 1280 px wide, then stops the server and
deletes the database. It never touches the real database, `user_models/` or Hugging Face.
It sets `agladiator.settings_test` itself and refuses to run if `AGL_TEST_DB_FILE` is already set. The script
lives in `tools/` (not `apps/`) so the no-code isolation tests never scan it.

Options: `--out FOLDER` (another folder), `--port N`.
Then run `python manage.py collectstatic` on the server as usual. The coder path uses drawn pictures from
`templates/core/home.html` (`#pic1` to `#pic3`), not files.
