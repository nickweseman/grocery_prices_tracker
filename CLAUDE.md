The spec is SPEC.md; build one phase at a time. Phase 6 is built and waiting for the user's check (see "Phase 6" below).

## Status
- Phase 1 (skeleton and pricing core): done.
- Phase 2 (browser and price reading): done 2026-12-07. Amazon: one product page per option. Walmart: ONE Walmart List page (`walmart.list_url` in config.yaml), because the automated browser is blocked on a second Walmart page. Walmart shows 20 items per list page, so an automated read gets page 1 only (the user's list has 64 items over 4 pages).
- Phase 3 (web app: review, items, runs): done. Code in `arbiter/web/`; runs store `evaluations` (`arbiter/evaluate.py`, `arbiter evaluate` recomputes). "Upload Walmart List and Run" takes Walmart prices from the TSV the user's bookmarklet exports (`bookmarklet/`, `arbiter/stores/walmart_file.py`, `arbiter run --walmart-file`), covering every list page. Needs-attention notes can be ignored per item and store (`ignored_warnings`).
- Phase 3.5 (size options): done 2026-12-08. Items are `products` with store `options` (`role` preferred/other). Winner, edge and tiers use preferred options only; other sizes are only suggested. Categories: Produce, Frozen, Deli, Bakery, Dairy, Pantry, Beverages.
- Phase 4 (cart plan and filler): done 2026-12-08 (user approved after run 11). `arbiter/filler.py` (pure planner), `arbiter/carts.py`. Review "Add approved to carts" -> confirmation panel (filler moves and extras, with prices and savings) -> "Save plan and show cart links" -> `/runs/<id>/carts`: one cart-add URL per store that the user opens in their own browser, then "mark added" (`cart_plans.added_qty` prevents duplicates). **The app does not fill carts itself**: Walmart's add page refuses the automated browser; the automated add survives only as `arbiter carts --browser` for testing. Amazon "applied at checkout to first order" coupons are S&S-only (`observations.coupon_applies_to_cart`). Estimated savings (`arbiter/savings.py`) count Amazon `cart_plans` rows with `added_ok`; run 11 is the first.
- Phase 5 (schedule and notifications): done 2026-12-08 (the user marked it complete before the three-morning check; see Open items). The 6:00 AM task reads Amazon only (`arbiter run --store amazon --trigger schedule`); the user exports the Walmart List with the bookmarklet; `arbiter serve` watches Downloads (`arbiter/exports.py` `ExportWatcher`, `walmart.export_dir`) and adds the export to that morning's run (`arbiter/attach.py`, also `arbiter attach-walmart`). Review banner while waiting (`_walmart_wait.html`). Blocked Amazon items retry once, 20 minutes later, into the same run (`pricecheck.retry_blocked`, scheduled runs only). Toasts in `arbiter/notify.py`. Scheduled tasks "Arbiter price check" and "Arbiter web app" were installed by the user 2026-12-08 (`arbiter/scheduler.py`, task XML in `data/schedule/`; they run `pythonw`, output in `data/logs/task-*.out`). `arbiter schedule remove` deletes them.
- All of the above is committed and pushed.

## Phase 6 (built 2026-12-08, waiting for the user's check)
- History series (approved 2026-12-08): each run's preferred winner's effective unit price, whichever store won that run (`evaluate.past_points`, `winner_unit_of`). All runs were re-evaluated after the change (backup `data/backups/before-phase-6-history-20261208-153325.db`). Done-when check on run 11: Pepperidge Farm bread (item 1) and Frozen Blackberries (item 2) have n=9, percentile 0.6875, Typical; pickles 0.2143, tortillas 0.7857, Half & Half 0.5714 (all Typical), each matching a hand calculation.
- Item page chart: Chart.js 4.6.3 (`arbiter/web/static/chart.umd.min.js`, pinned, hash in SPEC.md), Amazon blue `#257de0`, Walmart orange `#f47230` (dataviz reference slots 1-2); data from `arbiter/web/charts.py` `item_chart_data`.
- Review sparklines: server-drawn SVG (`charts.sparkline_svg`, approved deviation), 90 days, x by time, the run's own point marked.
- Settings page `/settings` (`arbiter/settings_file.py`): every field, Pydantic validation, "Reset to default" fills the default in the form; saving writes only changed values with ruamel.yaml (keeps comments, `null` and CRLF) and offers "Re-evaluate all runs" for cashback, tiers, history and sizes changes. `web.host` is now limited to 127.0.0.1/localhost.
- Debug cleanup: `arbiter/cleanup.py`; run-id folders under `data/debug` older than 14 days are deleted at the start of each run and by `arbiter clean-debug [--dry-run]`. `data/debug/capture` and `list1` are left alone.
- Node is not installed, so the dataviz palette validator was not run; the two colors are the skill's pre-validated pair.
- Review after Phase 6 (2026-12-08): added the All-time low badge to the item page, refreshed `catalog/items.csv`, removed the PyCharm `main.py`, added README.md.

## Working rules
- Ask before deviating from SPEC.md; record approved deviations in SPEC.md.
- Commit and push only when the user asks.
- No stealth or anti-detection in the browser: no hiding automation, no spoofing, no solving bot checks, and no routines that use the user's own visits to get automated runs past a check. On a challenge the store stops for that run. Bot checks are detected by URL, page text and elements (`challenge` in selectors.yaml; Walmart's press-and-hold by `#px-captcha`, since its dialog can sit past the searched text).
- Live runs (`arbiter run`, page captures) open Edge on the user's desktop: say so and ask before starting. Keep Walmart page loads to a minimum; prefer offline fixtures.
- `arbiter login` opens a normal, non-automated Edge window on the app profile; the user signs in there.
- Personal data: logs keep only the delivery ZIP. Debug pages and screenshots under `data/debug/` show the user's name and address: never copy them into the repo. Real pages become fixtures only through `tests/tools/make_fixture.py` with `--replace` for the user's name and address parts (it refuses to write if any remain). Before committing, scan staged files for the user's name, street address, gate code, customer IDs and email. Never write those values into repo files.
- Data safety: `data/` is git-ignored. `data/arbiter.db` holds the user's real catalog (46 items, 116 store listings, entered by hand: never lose them), runs 1-11 and run 11's cart plan, plus a scheduled run each morning from 2026-12-09. Back it up (`arbiter.db.session.backup_copy`) before any hand edit of the database. `arbiter run` backs it up to `data/backups/` first (keeps 30), and migrations back it up to `data/backups/before-migration-*.db`. Keep the manual backups `data/backups/arbiter-20261207-163437.db` and `data/backups/before-phase-3.5-20261208.db`. `data/browser-profile` is the signed-in profile. `catalog/items.csv` is a committed copy of the items; re-export it when items change and the user asks to commit.
- Jinja templates and selectors.yaml load at server start: after changing them, the user must restart `arbiter serve`. Failed htmx requests show a red note at the top of every page.

## Environment
- Windows 11, Python 3.12 in `.venv`, pip (no uv): `.venv/Scripts/python -m pip install -r requirements.txt`
- Tests: `.venv/Scripts/python -m pytest -q` (355 pass; parser tests load saved pages in headless Edge with JS and network off).
- CLI: `.venv/Scripts/arbiter ...`; database migrations: `arbiter db upgrade`. In the `!` prompt use forward slashes (Git Bash drops backslashes).
- Writing Python through a bash heredoc mangles regex escapes like `\b` into control characters; write scripts with the Write tool, or check with `grep -c $'\b'`.
- Git: branch `master`, remote `origin` on GitHub.

## Open items
- Phase 5's acceptance check is still to be seen in practice (the user closed the phase early): three mornings with the Amazon read and its toast done by 7:30 AM, and the review showing both stores within a minute of the user's export without an upload click. If a morning fails, look at `data/logs/task-run.out`, `data/logs/export-watcher.log` and the run log; `schtasks /Query /TN "Arbiter price check" /V /FO LIST` shows the last result.
- Manual one-store re-runs are their own run, so their review shows the other store as "not checked" (the export pickup covers the daily case).
- Measure Amazon's block rate from the daily runs (the scheduled run no longer opens Walmart).
- Not verified on live pages: Walmart Cash; clipping an Amazon coupon (the user now clips by hand from the cart results page).
- Browser profile lives under OneDrive; the user chose not to move it for now.
