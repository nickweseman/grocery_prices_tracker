The spec is SPEC.md; build one phase at a time. Now: **Phase 5** code built 2026-12-08 (not committed), waiting on the user's acceptance check (see "Phase 5 notes" below).

## Status
- Phase 1 (skeleton and pricing core): done.
- Phase 2 (browser and price reading): done 2026-12-07. Amazon: one product page per option. Walmart: ONE Walmart List page (`walmart.list_url` in config.yaml), because the automated browser is blocked on a second Walmart page. Walmart shows 20 items per list page, so an automated read gets page 1 only (the user's list has 64 items over 4 pages).
- Phase 3 (web app: review, items, runs): done. Code in `arbiter/web/`; runs store `evaluations` (`arbiter/evaluate.py`, `arbiter evaluate` recomputes). "Upload Walmart List and Run" takes Walmart prices from the TSV the user's bookmarklet exports (`bookmarklet/`, `arbiter/stores/walmart_file.py`, `arbiter run --walmart-file`), covering every list page. Needs-attention notes can be ignored per item and store (`ignored_warnings`).
- Phase 3.5 (size options): done 2026-12-08. Items are `products` with store `options` (`role` preferred/other). Winner, edge and tiers use preferred options only; other sizes are only suggested. Categories: Produce, Frozen, Deli, Bakery, Dairy, Pantry, Beverages.
- Phase 4 (cart plan and filler): done 2026-12-08 (user approved after run 11). `arbiter/filler.py` (pure planner), `arbiter/carts.py`. Review "Add approved to carts" -> confirmation panel (filler moves and extras, with prices and savings) -> "Save plan and show cart links" -> `/runs/<id>/carts`: one cart-add URL per store that the user opens in their own browser, then "mark added" (`cart_plans.added_qty` prevents duplicates). **The app does not fill carts itself**: Walmart's add page refuses the automated browser; the automated add survives only as `arbiter carts --browser` for testing. Amazon "applied at checkout to first order" coupons are S&S-only (`observations.coupon_applies_to_cart`). Estimated savings (`arbiter/savings.py`) count Amazon `cart_plans` rows with `added_ok`; run 11 is the first.
- All of the above is committed and pushed.

## Phase 5 notes (start here)
- Built 2026-12-08: `arbiter/attach.py` (attach to a waiting run; `arbiter attach-walmart`), `arbiter/exports.py` (`ExportWatcher`, a thread started by `arbiter serve`; Downloads via the Windows known-folder API, which finds the user's moved folder), `arbiter/notify.py` (toasts), `arbiter/scheduler.py` (task XML + `schtasks`), `pricecheck.retry_blocked` (scheduled runs only, same run), the review banner (`_walmart_wait.html`, polls `/runs/<id>/walmart-wait`). Export notes (attached / ignored / failed) live in the run log. Tests: `tests/test_attach.py`, `tests/test_schedule.py`, banner tests in `tests/test_web.py`.
- Scheduled tasks installed by the user 2026-12-08 (first price check 2026-12-09 6:00 AM). Still to do: restart `arbiter serve`, confirm the first toast and the export pickup, then the three-morning acceptance check (check `data/logs/task-run.out` and `data/logs/export-watcher.log` if something is off).
- Read in SPEC.md first: the Phase 5 entry under "Build phases" (rewritten and approved 2026-12-08), "Walmart export pickup" under "Reading prices", "Challenge handling", "Running: CLI, schedule and headed mode" (CLI table, Scheduled tasks, Concurrency) and `schedule:` / `walmart:` under "Configuration".
- Why the design changed: live test 2026-12-08, clicking "Go to Page 2" on the Walmart list in the automated browser brought a press-and-hold, and `?pageSize=100` is ignored. So no unattended Walmart read. The user approved: the 6:00 AM task reads **Amazon only**; the user clicks the bookmarklet in their own browser; the web app picks the export up from the Downloads folder and adds it to that morning's run.
- To build:
  1. `arbiter attach-walmart <tsv> [--run N]`: add an export's Walmart prices to an existing run that read Amazon but not Walmart (default: today's latest such run, local date), then re-evaluate that run. No browser, no new run. Reuse `walmart_file.py` parsing and the upload rules; copy the file to `data/uploads/`; log the file name in the run log. Only the first export per run is used.
  2. Export pickup in the web app: poll `walmart.export_dir` (new config field; null = the Windows Downloads folder) every few seconds for `Walmart-List-*.tsv` saved after the waiting run started; on start-up, pick up a file saved while the app was down.
  3. Review banner while today's run waits for the Walmart export.
  4. `arbiter schedule install` / `remove` (`arbiter/scheduler.py`, `schtasks`): "Arbiter price check" daily at `schedule.daily_at` running `arbiter run --store amazon --trigger schedule` ("Run only when user is logged on"); "Arbiter web app" running `arbiter serve` at logon.
  5. Amazon blocked retry: once, `schedule.blocked_retry_min` (20) later, scheduled runs only.
  6. Toasts (`windows-toasts`, not yet in requirements.txt): "Amazon prices ready … export your Walmart list"; "Review ready: N Strong Buys, M Buys" after the export is added; a signed-out reminder to run `arbiter login`. Clicking opens the review.
- Already in place: `Run.trigger` (schedule | manual) and `arbiter run --trigger` (hidden option); `Schedule` config (`daily_at`, `blocked_retry_min`) in `arbiter/config.py` and config.yaml; run statuses completed / partial / timed_out (`pricecheck.summarize`), 60-minute run cap; `RunLock`; the web app starts browser work as separate `arbiter` processes (`arbiter/web/jobs.py` `Launcher`); `FileListAdapter` in `walmart_file.py` is how `run --walmart-file` reads an export.
- Done when (SPEC.md): three mornings in a row with the Amazon read and its toast finished by 7:30 AM, and the review showing both stores within a minute of the user's export, without clicking upload.
- Installing scheduled tasks changes the user's Windows setup: show the exact `schtasks` commands and ask before running `schedule install` for real.

## Working rules
- Ask before deviating from SPEC.md; record approved deviations in SPEC.md.
- Commit and push only when the user asks.
- No stealth or anti-detection in the browser: no hiding automation, no spoofing, no solving bot checks, and no routines that use the user's own visits to get automated runs past a check. On a challenge the store stops for that run. Bot checks are detected by URL, page text and elements (`challenge` in selectors.yaml; Walmart's press-and-hold by `#px-captcha`, since its dialog can sit past the searched text).
- Live runs (`arbiter run`, page captures) open Edge on the user's desktop: say so and ask before starting. Keep Walmart page loads to a minimum; prefer offline fixtures.
- `arbiter login` opens a normal, non-automated Edge window on the app profile; the user signs in there.
- Personal data: logs keep only the delivery ZIP. Debug pages and screenshots under `data/debug/` show the user's name and address: never copy them into the repo. Real pages become fixtures only through `tests/tools/make_fixture.py` with `--replace` for the user's name and address parts (it refuses to write if any remain). Before committing, scan staged files for the user's name, street address, gate code, customer IDs and email. Never write those values into repo files.
- Data safety: `data/` is git-ignored. `data/arbiter.db` holds the user's real catalog (46 items, 116 store listings, entered by hand: never lose them), runs 1-11 and run 11's cart plan. Back it up (`arbiter.db.session.backup_copy`) before any hand edit of the database. `arbiter run` backs it up to `data/backups/` first (keeps 30), and migrations back it up to `data/backups/before-migration-*.db`. Keep the manual backups `data/backups/arbiter-20261207-163437.db` and `data/backups/before-phase-3.5-20261208.db`. `data/browser-profile` is the signed-in profile. `catalog/items.csv` is a committed copy of the items; re-export it when items change and the user asks to commit.
- Jinja templates and selectors.yaml load at server start: after changing them, the user must restart `arbiter serve`. Failed htmx requests show a red note at the top of every page.

## Environment
- Windows 11, Python 3.12 in `.venv`, pip (no uv): `.venv/Scripts/python -m pip install -r requirements.txt`
- Tests: `.venv/Scripts/python -m pytest -q` (342 pass; parser tests load saved pages in headless Edge with JS and network off).
- CLI: `.venv/Scripts/arbiter ...`; database migrations: `arbiter db upgrade`. In the `!` prompt use forward slashes (Git Bash drops backslashes).
- Writing Python through a bash heredoc mangles regex escapes like `\b` into control characters; write scripts with the Write tool, or check with `grep -c $'\b'`.
- Git: branch `master`, remote `origin` on GitHub.

## Open items
- Manual one-store re-runs are their own run, so their review shows the other store as "not checked" (Phase 5's export pickup covers the daily case).
- Phase 6 still owes the item-detail price chart and the review sparklines.
- Measure Amazon's block rate from the daily runs (the scheduled run no longer opens Walmart).
- Not verified on live pages: Walmart Cash; clipping an Amazon coupon (the user now clips by hand from the cart results page).
- Browser profile lives under OneDrive; the user chose not to move it for now.
