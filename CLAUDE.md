The spec is SPEC.md; build one phase at a time.

## Status
- Phase 1 (skeleton and pricing core): done.
- Phase 2 (browser and price reading): done 2026-12-07. Amazon reads one product page per item; Walmart reads all items from ONE Walmart List page (`walmart.list_url` in config.yaml) because Walmart's bot check blocks the automated browser on the second product page. SPEC.md records this and the other approved changes.
- Next: Phase 3 (web app: review, items, runs). Runs do not yet compute or store `evaluations`; Phase 3 needs that (pricing math is in `arbiter/pricing/`).

## Working rules
- Ask before deviating from SPEC.md; record approved deviations in SPEC.md.
- Commit and push only when the user asks.
- No stealth or anti-detection in the browser: no hiding automation, no spoofing, no solving bot checks, and no routines that use the user's own visits to get automated runs past a check. On a challenge the store stops for that run.
- Live runs (`arbiter run`, page captures) open Edge on the user's desktop: say so before starting. Keep Walmart page loads to a minimum; prefer offline fixtures.
- `arbiter login` opens a normal, non-automated Edge window on the app profile; the user signs in there.
- Personal data: logs keep only the delivery ZIP. Real pages become fixtures only through `tests/tools/make_fixture.py` with `--replace` for the user's name and address parts (it refuses to write if any remain). Before committing, scan staged files for the user's name, street address, gate code, customer IDs and email. Never write those values into repo files.
- `data/` is git-ignored: `data/arbiter.db` holds the user's 5 real items and runs 1-5; `data/browser-profile` is the signed-in profile.

## Environment
- Windows 11, Python 3.12 in `.venv`, pip (no uv): `.venv/Scripts/python -m pip install -r requirements.txt`
- Tests: `.venv/Scripts/python -m pytest -q` (parser tests load saved pages in headless Edge with JS and network off).
- CLI: `.venv/Scripts/arbiter ...`. In the `!` prompt use forward slashes (Git Bash drops backslashes).
- Writing Python through a bash heredoc mangles regex escapes like `\b` into control characters; write scripts with the Write tool, or check with `grep -c $'\b'`.
- Git: branch `master`, remote `origin` on GitHub.

## Open items
- Walmart block rate is unmeasured; check it once daily runs start (Phase 5).
- Not verified on live pages: Subscribe & Save, coupons, Walmart Cash (waived for Phase 2); Walmart lists over 20 items; a single run that reads both stores.
- Browser profile lives under OneDrive; the user chose not to move it for now.
