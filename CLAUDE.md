The spec is SPEC.md; build one phase at a time.

## Status
- Phase 1 (skeleton and pricing core): done.
- Phase 2 (browser and price reading): done 2026-12-07. Amazon reads one product page per item; Walmart reads all items from ONE Walmart List page (`walmart.list_url` in config.yaml) because Walmart's bot check blocks the automated browser on the second product page. SPEC.md records this and the other approved changes.
- Phase 3 (web app: review, items, runs): built 2026-12-07, waiting for the user's live check (add an item by pasting two URLs, then a full run on the review screen). Web code is in `arbiter/web/`; runs now store `evaluations` (`arbiter/evaluate.py`); `arbiter evaluate` backfills older runs. The Add form's fetch reads the Amazon page only; the Walmart size is typed by hand. "Upload Walmart List and Run" (review page) takes Walmart prices from the TSV the user's bookmarklet exports (`arbiter/stores/walmart_file.py`, `arbiter run --walmart-file`); the user's list has 65 items over 4 pages, and an automated list read gets page 1 only.
- Estimated savings (2026-12-07, `arbiter/savings.py`, Savings page): against buying at Walmart, counted from Amazon `cart_plans` rows with `added_ok`. Always $0 until Phase 4 writes those rows.
- Needs attention notes can be ignored per item and store (`ignored_warnings`, migration 0003); undo on the item page.
- Phase 3.5 (size options): done 2026-12-08 (user approved after a successful live run). Items are now `products` with store `options` (`role` preferred/other; one listing belongs to one product). Winner, edge and tiers use the preferred options only; other sizes are suggested (larger at 25% cheaper per unit, smaller at the same or cheaper; per-item overrides), never switched automatically. Migration 0004 applied `catalog/product-groups.csv`; any future migration backs the db up to `data/backups/before-migration-*.db` first. `data/backups/before-phase-3.5-20261208.db` is a manual pre-migration backup to keep. Items 14-16 (fresh berries) were switched from fl_oz to oz at the user's request.
- All 46 items have a category (2026-12-08): Produce, Frozen, Deli, Bakery, Dairy, Pantry, Beverages.
- Phase 3.5, the category fill and the Phase 4 cart decisions are committed (2026-12-08).
- Next: Phase 4 (cart step and filler pass). See "Phase 4 notes" below.

## Phase 4 notes
- Read in SPEC.md first: "Review screen and approval flow" (Approval flow), "Cart building and free-shipping filler pass" (Subtotals, Algorithm, Adding to carts), the Phase 4 entry under "Build phases", and the cart rows under "Risks".
- Already in place: the review page renders the approve boxes, the Buy select (any available listing of the item, `select.choice` named `option-<product id>`, value = option id) and quantity inputs, and `review.js` keeps the totals live; nothing saves them yet. `cart_plans` is keyed by (run_id, option_id) with `store`, `qty`, `source`, `added_ok`. `arbiter/savings.py` counts Amazon `cart_plans` rows with `added_ok`. Other-size listings come from `Product.options`; the filler's "switch to a larger size" step can use `arbiter/evaluate.py` `cart_unit()`.
- Walmart cart add: the user's explicit instruction. Add all Walmart items with ONE URL, never product pages: `https://www.walmart.com/sc/cart/addToCart?items=672666564,10543665_2` (item ID = the option's `listing_id`; `_<qty>` only when qty > 1; no suffix = 1). The user tested it with up to 65 items. Open it once in the automated browser; on a bot check stop (never solve it) and show the same URL on the results panel for the user to open in their own browser, then let them mark the Walmart items added. Always show the URL on the results panel.
- Amazon cart add: try the one-URL equivalent first, `https://www.amazon.com/gp/aws/cart/add.html?ASIN.1=<asin>&Quantity.1=<n>&ASIN.2=...` (it shows a confirm page with an add button). Unverified: test it live with the user (ask first; it opens Edge) and check that grocery items land in the normal cart. Fall back to product pages. Coupons must be clipped on the product page before adding.
- Settled with the user 2026-12-08 (recorded in SPEC.md): (1) the Walmart URL adds blindly: opening it twice doubles every item, so duplicates are prevented by `cart_plans.added_ok` (a second add for a run sends only lines not yet added, or only the extra quantity); (2) neither cart is opened before adding: the plan uses the approved items only, and items already in a cart by hand don't count toward the minimum; no extra page load to verify afterwards (read the subtotal only if the URL's landing page shows the cart); (3) the dry run shows both cart-add URLs and adds nothing.

## Working rules
- Ask before deviating from SPEC.md; record approved deviations in SPEC.md.
- Commit and push only when the user asks.
- No stealth or anti-detection in the browser: no hiding automation, no spoofing, no solving bot checks, and no routines that use the user's own visits to get automated runs past a check. On a challenge the store stops for that run.
- Live runs (`arbiter run`, page captures) open Edge on the user's desktop: say so before starting. Keep Walmart page loads to a minimum; prefer offline fixtures.
- `arbiter login` opens a normal, non-automated Edge window on the app profile; the user signs in there.
- Personal data: logs keep only the delivery ZIP. Real pages become fixtures only through `tests/tools/make_fixture.py` with `--replace` for the user's name and address parts (it refuses to write if any remain). Before committing, scan staged files for the user's name, street address, gate code, customer IDs and email. Never write those values into repo files.
- `data/` is git-ignored: `data/arbiter.db` holds the user's real catalog (46 items, 116 store listings, entered by hand, a lot of work: never lose them) and runs 1-10; `data/browser-profile` is the signed-in profile. `arbiter run` backs the database up to `data/backups/` first (keeps 30); `data/backups/arbiter-20261207-163437.db` is a manual backup to keep. `catalog/items.csv` is a committed copy of the items; re-export it when items change and the user asks to commit.

## Environment
- Windows 11, Python 3.12 in `.venv`, pip (no uv): `.venv/Scripts/python -m pip install -r requirements.txt`
- Tests: `.venv/Scripts/python -m pytest -q` (parser tests load saved pages in headless Edge with JS and network off).
- CLI: `.venv/Scripts/arbiter ...`. In the `!` prompt use forward slashes (Git Bash drops backslashes).
- Writing Python through a bash heredoc mangles regex escapes like `\b` into control characters; write scripts with the Write tool, or check with `grep -c $'\b'`.
- Git: branch `master`, remote `origin` on GitHub.

## Open items
- A one-store re-run (e.g. Walmart after a block) is its own run, so its review shows the other store as "not checked". Not yet decided whether the review should combine it with the same morning's other store.
- Phase 6 still owes the item-detail price chart and the review sparklines.
- Walmart block rate is unmeasured; check it once daily runs start (Phase 5).
- Not verified on live pages: Subscribe & Save, coupons, Walmart Cash (waived for Phase 2); Walmart List upload on a real run; a single run that reads both stores.
- Browser profile lives under OneDrive; the user chose not to move it for now.
