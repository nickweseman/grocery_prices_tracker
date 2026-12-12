# AGENTS.md

The spec is SPEC.md (tracked as `spec.md`); build one phase at a time and record approved deviations there. All six phases are built; Phase 6 is waiting for the user's check. Since 2026-12-12 prices come from the user's list exports, not automated reads (see "How a day works now"). Everything below is committed and pushed (last: `9456fa8`, 2026-12-12).

## How a day works now (since 2026-12-12)
- The user opens each store's list in their own Edge and clicks an export bookmarklet: Amazon "Arbiter" List (`amazon.list_url`, `bookmarklet/export_amazon_list_bookmarklet.js`, parsed by `arbiter/stores/amazon_file.py`) and Walmart List (`walmart.list_url`, `bookmarklet/export_walmart_list_bookmarklet.js`, `arbiter/stores/walmart_file.py`). Files: `Amazon-List-YYYY-MM-DD_HH-MM-SS.tsv`, `Walmart-List-....tsv` in Downloads (`walmart.export_dir`, default the Windows Downloads folder, found by its known-folder ID). `bookmarklet/build_min.py` builds the `-min.js` files.
- `arbiter serve` (task "Arbiter web app") runs `ExportWatcher` (`arbiter/exports.py`, log `data/logs/export-watcher.log`). Rules (`arbiter/attach.py`):
  - The day's first export starts a run (trigger `export`, `start_export_run`); it waits for the other store (review banner `_walmart_wait.html`, generalized by store), and that store's export attaches to it (`attach_export`).
  - Any later export of either store starts a NEW run with that file's prices; the other store's prices are copied from today's latest run that has them (`latest_priced_run`, `_copy_prices`, run-log event `<store>_copied` with `from_run`/`from_started`). Only today's runs are copied from (the user's choice). Earlier runs never change. A file already used is not used again; files saved before today's latest run started, or on another day, are not used.
  - A store stopped by a bot check or sign-out does not count as priced (`stores_priced`, `STOPPED_NOTES`; this bug made the 11:21 export on 2026-12-12 "not used" until fixed).
  - CLI equivalent: `arbiter attach-export <tsv> [--run <id>]` (`attach.add_export`: auto-detects the store).
- Review page header: "Open Amazon List", "Open Walmart List", a line explaining the automatic flow, "Compare two files" (fold-out: one Amazon + one Walmart file of any date -> a new run from exactly those, `/exports/compare`, `attach.compare_files`; nothing copied, no browser, no slot state recorded), and "Run now" folded under "Read in Edge" (default Walmart list page 1; Amazon = every product page, which gets bot-checked). "Upload Walmart List and Run" and the single "Add export file" button were removed. A run lacking a store can still take it on its review page: upload (`/runs/<id>/<store>/upload`) or copy Walmart from another run (`attach.copy_walmart`, `arbiter copy-walmart`).
- Amazon export rules: an item showing its own delivery charge ("$9.95 delivery ...") = unavailable today, unless more than half of priced items show one (store-wide fee: warning, nothing marked). S&S price = the last product-page read's S&S discount rate (within `amazon.sns_carry_days`, 30) applied to today's list price (`pricecheck.carry_sns`, note "S&S estimated"). List coupons that mention subscribe apply to S&S only.
- The automated 6:00 AM Amazon read is OFF: `schedule.amazon_read: false` (default) and task "Arbiter price check" is disabled (`arbiter schedule pause` / `resume`). Reason: Amazon's bot check blocked it on page 3 three mornings running (runs 14-16).

## Same-day delivery slots (built 2026-12-12; the user wants to learn the timing)
- Amazon releases same-day grocery slots overnight (~8-10 PM) or by ~6 AM; they run out ~10 AM-2 PM, then only "$4.99 3-hour" delivery or "same-day delivery windows are currently full". Prices are only useful while slots are open.
- `arbiter/slots.py`, table `slot_checks` (migration 0007, applied), task "Arbiter slot check" at `slots.times` (05:00-15:00 hourly, 20:00, 22:00; next run seen 2026-12-12 13:00) runs `arbiter slots check`: loads ONE product page, sweet potatoes B079M54HW4 (`slots.probe_asin`), classifies the delivery text (`classify_delivery`: full -> express -> fee -> next day -> open), saves the page to `data/debug/slots/YYYYMMDD/HHMM-state.html`. A bot check or sign-out is recorded and the next timed check tries again (the stop-for-the-day rule was removed 2026-12-12; a check an hour after a block loaded fine). States: open, open_next_day, fee, full, express (30-minute "Arrives in N minutes", not slots), unknown, blocked, signed_out, error.
- Each Amazon export also records a slot state (`export_state`, source `export`) and a warning on the run if slots looked closed.
- Toasts on state change (`toast_text`, `slots.notify`): "Free slots available", "Free slots available (next day)", "$X.XX slots only", "No slots available". The user confirmed the toast works.
- Slots page `/slots`: by hour, by day, 14-day timeline. `arbiter slots show` in the CLI.
- The product reader treats "cannot be shipped to your selected delivery location" / "delivery windows are currently full" as unavailable (`selectors.yaml` amazon `delivery_block`, `undeliverable_text`).

## Phase history
- Phase 1 (skeleton and pricing core): done.
- Phase 2 (browser and price reading): done 2026-12-07. Amazon: one product page per option. Walmart: ONE Walmart List page (`walmart.list_url`), because the automated browser is blocked on a second Walmart page; an automated read gets page 1 only (20 items; the user's list has 64 over 4 pages).
- Phase 3 (web app: review, items, runs): done. `arbiter/web/`; runs store `evaluations` (`arbiter/evaluate.py`, `arbiter evaluate` recomputes). `arbiter run --walmart-file` still takes a Walmart export. Needs-attention notes can be ignored per item and store (`ignored_warnings`).
- Phase 3.5 (size options): done 2026-12-08. Items are `products` with store `options` (`role` preferred/other). Winner, edge and tiers use preferred options only. Categories: Produce, Frozen, Deli, Bakery, Dairy, Pantry, Beverages.
- Phase 4 (cart plan and filler): done 2026-12-08. `arbiter/filler.py` (pure planner), `arbiter/carts.py`. Review "Add approved to carts" -> confirmation panel -> "Save plan and show cart links" -> `/runs/<id>/carts`: one cart-add URL per store the user opens in their own browser, then "mark added" (`cart_plans.added_qty`). **The app does not fill carts itself** (`arbiter carts --browser` only for testing). Amazon "applied at checkout to first order" coupons are S&S-only. Savings (`arbiter/savings.py`) count Amazon `cart_plans` rows with `added_ok`.
- Phase 5 (schedule and notifications): done 2026-12-08. Tasks via XML (`arbiter/scheduler.py`, files in `data/schedule/`, `pythonw`, output `data/logs/task-*.out`): "Arbiter price check" (disabled, see above), "Arbiter web app", "Arbiter slot check". `arbiter schedule install --yes` (re)creates all three (price check created disabled while `amazon_read` is false); `arbiter schedule remove` deletes them. Toasts in `arbiter/notify.py`. Blocked Amazon items retry once 20 minutes later on scheduled runs (`pricecheck.retry_blocked`).
- Phase 6 (built 2026-12-08, waiting for the user's check):
  - History series: each run's preferred winner's effective unit price (`evaluate.past_points`, `winner_unit_of`). Done-when check on run 11 matched hand calculations (bread and blackberries n=9, percentile 0.6875, Typical).
  - Item page chart: Chart.js 4.6.3 (`arbiter/web/static/chart.umd.min.js`, pinned, hash in SPEC.md), Amazon `#257de0`, Walmart `#f47230`; data from `arbiter/web/charts.py`.
  - Review sparklines: server-drawn SVG (`charts.sparkline_svg`), 90 days.
  - Settings page `/settings` (`arbiter/settings_file.py`): ruamel.yaml writes only changed values (keeps comments, `null`, CRLF); offers "Re-evaluate all runs". `web.host` limited to 127.0.0.1/localhost.
  - Debug cleanup (`arbiter/cleanup.py`, `arbiter clean-debug [--dry-run]`): run-id folders and `data/debug/slots/<date>` folders older than 14 days; `data/debug/capture` and `list1` are kept.
  - Node is not installed, so the dataviz palette validator was not run.

## Working rules
- Ask before deviating from SPEC.md; record approved deviations in SPEC.md.
- Commit and push only when the user asks. Leave the `.idea/` changes out of commits.
- No stealth or anti-detection in the browser: no hiding automation, no spoofing, no solving bot checks, and no routines that use the user's own visits to get automated runs past a check. On a challenge the store stops for that run. Bot checks are detected by URL, page text and elements (`challenge` in selectors.yaml; Walmart's press-and-hold by `#px-captcha`).
- Live runs (`arbiter run`, `arbiter slots check`, page captures) open Edge on the user's desktop: say so and ask before starting. Amazon blocks around the 3rd automated page in ~20 minutes; keep page loads to a minimum and prefer offline fixtures.
- `arbiter login` opens a normal, non-automated Edge window on the app profile; the user signs in there.
- Personal data: logs keep only the delivery ZIP. Debug pages and screenshots under `data/debug/` show the user's name and address: never copy them into the repo. Real pages become fixtures only through `tests/tools/make_fixture.py` with `--replace` for the user's name and address parts. Before committing, scan staged files for the user's name, street address, gate code, customer IDs and email. Never write those values into repo files.
- Data safety: `data/` is git-ignored. `data/arbiter.db` holds the user's real catalog (46 items, 116 store listings, entered by hand: never lose them), runs 1-17 (run 11 has the first cart plan; run 17 is the first from an Amazon export) and `slot_checks`. Back it up (`arbiter.db.session.backup_copy`) before any hand edit. `arbiter run` backs it up to `data/backups/` (keeps 30); migrations back up to `data/backups/before-migration-*.db`. Keep the manual backups `arbiter-20261207-163437.db`, `before-phase-3.5-20261208.db`, `before-phase-6-history-20261208-153325.db`, `before-slot-cleanup-20261212-112105.db`. Uploaded/used export files are saved under `data/uploads/`.
- Browser profile: `%LOCALAPPDATA%/arbiter/browser-profile` (moved out of OneDrive 2026-12-12 because Edge extension updates deleted ~700 files and set off OneDrive's "Delete these items?" prompt; sign-in carried over). Disk cache: `%LOCALAPPDATA%/arbiter/browser-cache` (`profile.cache_args`).
- `catalog/items.csv` is a committed copy of the items; re-export it when items change and the user asks to commit.
- Jinja templates and selectors.yaml load at server start: after changing them, the user must restart `arbiter serve` (Run on the "Arbiter web app" task, or `arbiter serve` again: it stops the old server on the port, `arbiter/serverctl.py`). Failed htmx requests show a red note at the top of every page.

## Environment
- Windows 11, Python 3.12 in `.venv`, pip (no uv): `.venv/Scripts/python -m pip install -r requirements.txt`
- Tests: `.venv/Scripts/python -m pytest -q` (401 pass, ~75 s; parser tests load saved pages in headless Edge with JS and network off).
- CLI: `.venv/Scripts/arbiter ...`; database migrations: `arbiter db upgrade` (at 0007).
- Shells: Claude Code runs commands in Git Bash (including the `!` prompt), which drops backslashes—use forward slashes there. Antigravity runs commands in Windows PowerShell 5.1 (no `&&` or `||` chaining; use `;` and check `$LASTEXITCODE` or `$?`). Forward-slash paths (`.venv/Scripts/...`) work in both shells.
- Writing scripts: do not write Python through a shell heredoc (bash heredocs mangle regex escapes like `\b` into control characters). Use your file-writing tool (`Write` in Claude Code, `write_file` in Antigravity) instead. To check a file for mangled `\b` escapes: `grep -c $'\b' <file>` in Git Bash, or `Select-String -Pattern "\x08" <file>` in PowerShell.
- Git: branch `master`, remote `origin` on GitHub.

## Open items
- Slot timing (the user's main goal right now): after a few days, read the Slots page and `data/debug/slots/<date>/` with the user: when slots open and run out. The "open" wording on a sweet-potato page has not been seen yet (seen so far: 10:50 and 12:10 "cannot be shipped", 11:09 bot check; the 11:08 "open" file was a strawberry page read before express detection existed): check the first early-morning saved pages and adjust `slots.classify_delivery` if needed.
- Bot-check rate of the hourly slot checks: if they are blocked most days, propose fewer `slots.times`.
- Phase 6 user check is still open.
- Phase 5's original acceptance check (Amazon read by 7:30 AM) no longer applies since the read is paused; what remains to watch is the review showing both stores within a minute of the user's exports, without clicks.
- Not verified on live pages: Walmart Cash; clipping an Amazon coupon (the user clips by hand from the cart results page).
- Capping Edge's cache size (`--disk-cache-size`) was offered, not done.
- If something fails: `data/logs/export-watcher.log`, `data/logs/task-*.out`, the run log `data/logs/run-<id>.jsonl`; `schtasks /Query /TN "<task name>" /V /FO LIST` shows a task's last result.
