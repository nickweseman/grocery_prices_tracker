# Grocery Price Arbiter — App Specification

Dec 7, 2026 · @Nick Weseman

## Overview

Grocery Price Arbiter is a local Windows 11 app that prices each tracked grocery item at Amazon grocery delivery and Walmart delivery, picks the cheaper store after card cashback, and fills both carts once the user approves. It reads Amazon unattended at 6:00 AM; Walmart prices come from the user's one-click export of their Walmart List in their own browser, which the app picks up by itself, so the review screen is complete moments after that export. It can also be started by hand.

**Goals**

- Compare every in-scope item across both stores on a cents-per-ounce (or cents-per-count) basis, after coupons, Subscribe & Save, Walmart Cash and card cashback.
- Rate each item on two independent axes: cross-store edge (which store wins and by how much) and historical value (how today's price compares to this item's own past prices).
- Present everything on a review screen; add only approved items to the Amazon and Walmart carts.
- Run a filler pass so the Amazon cart clears $25 and the Walmart cart clears $35, or flag the shortfall.
- Store every observed price so the historical axis improves with each run.

**Non-goals**

- Never click checkout, place an order, enter payment details or change account settings.
- Never create or modify Subscribe & Save subscriptions; S&S winners are listed for the user to handle by hand.
- No store pickup pricing, delivery-fee math or tip math (delivery costs are already paid separately).
- No paid data services (no Keepa) and no cloud hosting.
- Single user, single machine; no accounts, auth or multi-household support.

## Architecture and tech stack

Everything runs on the user's Windows 11 PC: a scheduled Python job reads prices through a signed-in Edge profile, stores them in SQLite, and a local web app shows the review screen and drives the cart step through the same browser.

&#91;embedded content: system architecture · 9 parts\]

The price check and the cart step are separate jobs; the cart step only runs after approval on the web app.

| Layer | Choice |
| --- | --- |
| Language | Python 3.12 in a project `.venv`, dependencies installed with pip from `requirements.txt` (pinned) and `pyproject.toml` |
| Browser automation | Playwright for Python, Microsoft Edge with a persistent profile |
| Storage | SQLite, SQLAlchemy 2, Alembic |
| Web app | FastAPI, Jinja2, HTMX, Chart.js |
| CLI | Typer |
| Config | YAML validated with Pydantic |
| Scheduling | Windows Task Scheduler via `schtasks` |
| Notifications | Windows toast (`windows-toasts` package) |
| Tests | pytest |

Walmart is read locally too rather than through an AI connector: one pipeline is simpler to keep working than two, and a connector would not see the user's local delivery prices or carts.

## Data model and item catalog

The catalog is a list of products, each with explicit store listings (options) the user chose; nothing is ever matched by product name. A product has at most one preferred option per store and may have other sizes the app suggests but never picks on its own (see Size options, approved 2026-12-08 as Phase 3.5). Each store listing belongs to exactly one product. The pages and this spec call a product an "item". All data lives in one SQLite file, `data/arbiter.db`, accessed through SQLAlchemy with Alembic migrations.

Backups (approved 2026-12-07): before each run, `arbiter run` copies the database to `data/backups/before-run-<timestamp>.db` (SQLite backup API, safe while the web app is open) and writes the items as `.csv` beside it. It keeps the newest 30 pairs and never deletes other files in that folder. If the backup fails, the run goes ahead with a warning, since a run only adds prices. The item catalog is also committed to the repo as `catalog/items.csv` (a public export the user chose to keep in git); refresh it with `arbiter items export catalog/items.csv`.

**Tables**

| Table | Purpose | Key columns |
| --- | --- | --- |
| `products` | One row per thing the user buys | `id`, `name`, `category`, `active` (bool), `size_unit` (`oz`, `fl_oz`, `count`), `suggest_larger_threshold`, `suggest_smaller_threshold` (nullable; config defaults when empty), `notes`, `created_at` |
| `options` | One listing at one store for a product | `id`, `product_id`, `store`, `listing_id` (ASIN or Walmart item ID; unique per store), `size` (in the product's `size_unit`), `qty`, `role` (`preferred` or `other`), `active` (bool), `created_at` |
| `runs` | One row per job run | `id`, `started_at`, `finished_at`, `trigger` (`schedule` or `manual`), `status`, `error_summary` |
| `observations` | Every price seen, never overwritten | `id`, `run_id`, `option_id`, `store` (copied from the option), `available` (bool), `list_price`, `sns_price`, `coupon_type` (`pct`, `amount`, none), `coupon_value` (`pct` stored as a fraction: 0.15 = 15%), `coupon_applies_to_sns` (bool, Amazon only: the page shows the coupon also applies to the S&S price), `coupon_applies_to_cart` (bool, Amazon only, migration 0006: False for a Subscribe & Save-only coupon; empty means it applies to the cart price), `walmart_cash`, `sold_by`, `raw_size_text`, `scraped_at`, `parse_warnings` |
| `evaluations` | Derived result per product per run | `run_id`, `product_id`, `amazon_option_id`, `walmart_option_id` (the preferred options compared), `amazon_effective_unit`, `walmart_effective_unit`, `winner`, `winner_channel` (`cart` or `sns`), `edge_pct`, `cross_tier`, `suggest_larger_option_id`, `suggest_larger_pct`, `suggest_smaller_option_id`, `suggest_smaller_pct` (nullable: no suggestion), `hist_percentile`, `hist_tier`, `hist_n` |
| `cart_plans` | What the user approved and where it went | `run_id`, `option_id`, `store` (copied from the option), `qty`, `source` (`approved` or `filler`), `added_qty` (how much of `qty` the app has put in the cart; added 2026-12-08, migration 0005), `added_ok`, `added_at`, `error` |
| `ignored_warnings` | "Needs attention" notes the user ignored (added 2026-12-07) | `option_id`, `message`, `created_at` |

Sizes are stored in a base unit: weight in ounces, liquid in fluid ounces, multipacks as total count. Each product has one `size_unit` for all its options, and the user enters every option's size in that unit. Comparisons always use the catalog sizes the user confirmed. When a run reads a size or unit from a page that differs from the catalog, the item is still compared and the difference is listed under "Needs attention" (approved 2026-12-07: product titles often mention both a count and a weight, so excluding such items would drop good comparisons).

`evaluations` is keyed by (`run_id`, `product_id`), `cart_plans` by (`run_id`, `option_id`) and `ignored_warnings` by (`option_id`, `message`); none has a separate `id` column. A run's cart plan holds at most one option per product. Money, sizes and rates are stored as exact decimals.

**Adding and editing items**

- The Items page has an Add form: item name and size unit, then the preferred Amazon URL or ASIN and the preferred Walmart URL or item ID, and optionally other sizes at either store. The app extracts the IDs from URLs, reads each Amazon product page once, and pre-fills the name, Amazon sizes and current Amazon prices. Walmart is not opened: the user types the Walmart sizes, and the next run checks them against the Walmart List (approved 2026-12-07: Walmart's bot check blocks the automated browser even on the list page). Details can also be entered entirely by hand.
- An item may have a preferred option at only one store; the other store then shows "not sold there" and the item compares as "only option".
- Options can be added to, switched between preferred and other, or removed from an existing item at any time, on the item's page (`arbiter items option-add`, `option-edit`, `option-remove` on the command line). The size of a listing added there is typed by hand; nothing is fetched. Making a listing preferred turns the store's previous preferred listing into an other size. A listing already used by another item is refused, naming that item; an item's last listing cannot be removed (delete the item instead).
- The user confirms or corrects the parsed sizes before saving; sizes are never trusted silently.
- Items and options can be deactivated (kept with their history) or deleted (history removed after a confirm).
- Import and export as CSV, one row per option with its item's fields (`product_id`, `name`, `category`, `active`, `size_unit`, `suggest_larger_threshold`, `suggest_smaller_threshold`, `notes`, `option_id`, `store`, `listing_id`, `size`, `qty`, `role`, `option_active`), so the catalog can be edited in a spreadsheet. On import, rows with the same `product_id` (or, for new items, the same name) form one item.

**One-time seeding**

The user exports or copies the Walmart Reorder list, finds the matching Amazon ASIN for each, and imports the CSV. Expected size: up to roughly 40 items.

Every active Walmart option, other sizes included, must also be on the user's Walmart List (see Price collection); an option missing from the list is recorded as "not on the Walmart list" for that run.

## Size options

Approved 2026-12-08 (Phase 3.5). Each item is compared and bought at its preferred size: the size the user usually buys, which may be the smaller or the larger one (sweet potatoes: one each at Walmart; ham: the 16 oz). Other sizes are tracked so the review screen can suggest one, but the app never switches size on its own. A larger size is suggested only when it is clearly cheaper per unit; a smaller size whenever it costs the same or less per unit, since buying less at no extra cost per unit is never worse.

**Example: frozen blueberries**

| Option | Store | Size | Role |
| --- | --- | --- | --- |
| A | Amazon | 16 oz | preferred |
| B | Walmart | 16 oz | preferred |
| C | Amazon | 48 oz | other |
| D | Walmart | 40 oz | other |
| E | Walmart | 48 oz | other |

**How a row is decided**

1. Every option read in the run gets its effective unit price by the pricing math below, using its own size.
2. Winner, edge and cross-store tier come from the preferred options only (A against B), exactly as in Pricing math.
3. Suggestions, from the available other-size options at either store, each compared with the preferred winner. Discount = 1 − (option's unit price ÷ winner's unit price).
   - Larger size (option size above the winner's): take the cheapest per unit; suggest it when the discount is at least `sizes.suggest_larger_threshold` (default 25%), for example "Larger size: Amazon 48 oz, 29% cheaper per oz, +$5.10".
   - Smaller or equal size: take the cheapest per unit; suggest it when the discount is at least `sizes.suggest_smaller_threshold` (default 0%, so the same or cheaper per unit), for example "Smaller size: Walmart 9 oz, 3% cheaper per oz, −$2.40".
   - A row can show one suggestion of each kind. Both thresholds can be overridden per item. The cost difference is the option's price minus the winner's, at each one's own quantity.
4. The row still approves the preferred winner. The user can switch the row to any available option of the item (a suggested one or any other); the cart then gets that option at its own `qty`, and never two options of one item.

**Rules**

- The cross-store tier and the historical tier always describe the preferred comparison; switching a row's option changes what goes in the cart, not the badges.
- If no preferred option is available at either store, the item is listed under "Not available today", with any in-stock other sizes and their prices named so the user can switch to one.
- History: the item's series is the preferred winner's effective unit price, one point per run; other sizes never enter it. Each option's own prices are kept and shown on the item page.
- An item with only preferred options behaves exactly like the item pairs of Phases 1–3.
- Each listing is read once per run, however it was used before.

**Migration from the Phase 1–3 tables**

- Done by one Alembic migration (0004) driven by `catalog/product-groups.csv`, a file the user approves first. It lists every current item id with the product it joins and, for each store, whether the item's listing becomes the preferred option, an other size, or is `shared` (the same listing as another row of that product). Items not grouped become a product of their own with both listings preferred. Each product keeps the id of its first item, so existing item links still work. Items grouped into one product must use the same unit.
- The database is backed up first: any migration of an existing database copies it to `data/backups/before-migration-<timestamp>.db` (never deleted automatically). Done 2026-12-08 on the user's data: 65 items became 46 products with 116 options; 411 observations kept, 42 repeat reads removed; evaluations of ungrouped items identical before and after.
- Each item's listing at each store becomes one option, with the item's size for that store and `default_qty` as the option's `qty`. A listing shared by several items becomes one option.
- Observations are re-pointed to the option for their item's listing at that store. Where a run read the same shared listing more than once, the first read is kept and the others are removed; the migration reports how many. Every other observation is kept.
- `ignored_warnings` move to the matching option; evaluations are rebuilt with `arbiter evaluate --all`. `cart_plans` is empty before Phase 4.
- The migration checks before and after counts and stops, changing nothing, if they do not add up.

## Price collection and bot-detection strategy

Prices are read by driving a real, headed Microsoft Edge (or Chrome) window through Playwright, using a dedicated persistent browser profile that the user has signed into Amazon and Walmart once. Because grocery prices are local, both sessions must be signed in with the user's delivery address selected; every page read happens in that context.

**Browser setup**

- Playwright `launch_persistent_context` with `channel="msedge"` and `user_data_dir=%LOCALAPPDATA%/arbiter/browser-profile`, a profile used only by this app. (Approved deviation 2026-12-12: moved from `data/browser-profile` out of OneDrive, because Edge deleting old built-in extension versions set off OneDrive's "Delete these items?" prompt.)
- Edge's disk cache goes to `%LOCALAPPDATA%\arbiter\browser-cache` (`--disk-cache-dir`, on both the automated runs and `arbiter login`), outside OneDrive, so cache churn does not set off OneDrive's "Delete these items?" prompt (added 2026-12-09 at the user's request).
- Headed by default; `--headless` flag exists but is off. Normal window size (e.g. 1400×900), real locale `en-US`, timezone `America/Chicago`.
- No stealth plugins, spoofed user agents or fingerprint tricks: the profile is a genuine, long-lived, signed-in browser, which is the main defense.
- A `login` command opens the profile in an ordinary Edge window (started directly, not under Playwright automation) and waits until the user closes it. The user signs in to both sites, sets the delivery address, and clears any bot check by hand there. Sessions are expected to last weeks.
- Playwright runs keep the browser sandbox on (`chromium_sandbox=True`).

**Human-like pacing**

- One store at a time, one tab, Walmart first (its bot check is the strictest, so it gets the freshest session), then Amazon; Amazon items in random order each run.
- Random wait of 6–15 seconds between product pages, with a 30–90 second pause after every 8–12 pages.
- Scroll the page a little and wait for the price block before reading it.
- Hard cap per run: 200 product pages per store (raised from 60 on 2026-12-07, approved: 65 items plus retries hit 60). It is a safety ceiling, not a target. Typical run length: about 20 minutes for 65 Amazon product pages; Walmart is one list page or an uploaded list file.

**Reading prices**

- Amazon: one product page per active Amazon option (each ASIN once) through `stores/amazon.py`, exposing `get_offer(option) -> Offer`.
- Walmart: **one list page per run.** Testing on 2026-12-07 showed Walmart's bot check blocks the automated browser on the second product page every time. So the user keeps one Walmart List holding every tracked item (`walmart.list_url` in config), and `stores/walmart_list.py` reads every item's price from that single page's embedded data (`shoppingListDetails`). Items are matched by Walmart item ID. Walmart shows 20 items per list page and the list is paginated (numbered pages, not infinite scroll), so an automated read gets page 1 only; the run warns when fewer items were read than the list holds. Reading the other pages would cost more Walmart page loads, so longer lists use the upload below. The per-product-page Walmart adapter (`stores/walmart.py`) remains as a fallback when no list URL is set. Since Phase 5 (approved 2026-12-08) the scheduled run does not read Walmart at all: pages 2+ of the list bring a press-and-hold in the automated browser, so Walmart prices come from the export below. A manual run can still read list page 1.
- Walmart List upload (approved 2026-12-07). The user exports their Walmart List with their own bookmarklet (`bookmarklet/`), in their own browser, as a tab-separated file named like `Walmart-List-2026-12-07_18-32-05.tsv` (local date and time of the export; older files carry the UTC date only) with the columns Walmart ID, Product Name, Price, Stock Status and Walmart Cash, covering every page of the list. "Upload Walmart List and Run" on the review page opens a file picker, then starts a run whose Walmart prices come from the file (`arbiter run --walmart-file <path>`). With "Both stores" Edge opens for Amazon only; with "Walmart only" the browser is not opened at all. `stores/walmart_file.py` parses the file into the same result as a list-page read, so evaluation and review are unchanged. Rules:
  - Items are matched by Walmart ID only. Tracked items missing from the file are recorded as "not on the Walmart list" and listed on upload.
  - "Out of stock" means unavailable. A line whose price or stock status the bookmarklet could not find ("PRICE NOT FOUND") counts as unavailable, with a warning.
  - Walmart Cash with a multi-buy condition ("$0.75 (Must buy 2)") is not applied to the price; it is shown as a warning. Unconditional Walmart Cash is applied.
  - A file whose name carries a date other than today (local, or UTC, which the bookmarklet uses) is used with a warning on the run. The uploaded file is kept in `data/uploads/`.
  - The product name is checked against the catalog size, as with the list page.
- **Walmart export pickup (Phase 5, approved 2026-12-08).** The web app watches the user's downloads folder (`walmart.export_dir`, default the Windows Downloads folder) for a new `Walmart-List-*.tsv`, checking every few seconds while it runs. A file is picked up when it was saved after the run it belongs to started. It attaches to the latest run started today (local date) that is waiting for Walmart: one that read Amazon but not Walmart (every scheduled run; a manual "Amazon only" run too). Its Walmart prices are added to that run with the same parsing and rules as an upload, and the run is re-evaluated: no new run, no browser, Amazon is not read again. The file is copied to `data/uploads/` and its name is written to the run log. Only the first export for a run is used; a later one is ignored, with a note on the review page that "Upload Walmart List and Run" starts a fresh run. If the web app was not running when the file was saved, the file is picked up when it starts. "Upload Walmart List and Run" stays as the manual way.
- **Staged automated Walmart List export (approved 2026-12-21).** Live probing confirmed that loading `walmart.list_url?page=N` directly as the single page of a fresh Playwright session succeeds without triggering `#px-captcha` (whereas paginating from page 1 to page 2 in the same session gets blocked). Task `"Arbiter walmart export"` runs `arbiter export-walmart` (`arbiter/walmart_export.py`) at `walmart.export_times` (default `04:15`, `05:15`, `06:15`, `07:15`, `08:15`, `09:15`): each invocation loads at most one uncollected page into `data/walmart-export-state.json` (keyed by local date), writes `Walmart-List-YYYY-MM-DD_HH-MM-SS.tsv` atomically into Downloads once all pages are collected for `ExportWatcher` to pick up, and exits without opening Edge on any remaining spare slots that day. On `#px-captcha` or sign-out, it stops immediately, saves debug HTML to `data/debug/walmart-export/<YYYYMMDD>/` (cleaned after 14 days), and leaves that page uncollected for the next scheduled slot. The bookmarklet remains available for manual exports anytime.
- **Adding Walmart prices to a chosen run (requested 2026-12-11).** A finished run that read Amazon but has no Walmart prices (for example a manual Amazon re-run after a blocked morning run) shows a panel on its review page with two ways to add them, neither of which reads anything again or starts a new run: "Copy Walmart prices" from another finished run within 7 days that has them (newest first; the copies keep the time they were read; only the items the run covered are copied; written to the run log as `walmart_copied`), or "Add a Walmart export file to this run" (the same rules as the export pickup). The run is then re-evaluated. CLI: `arbiter copy-walmart --from <id> --run <id>` and `arbiter attach-walmart <tsv> --run <id>`. A run's duration notes when it includes the wait before the blocked-Amazon retry.
- **Amazon List export (approved 2026-12-12).** Amazon's bot check stopped the automated 6:00 AM read on page 3 three mornings running (2026-12-11 to 12-12), so Amazon prices now come the same way as Walmart's: the user keeps every tracked Amazon listing on one Amazon List ("Arbiter", `amazon.list_url`) and exports it with a bookmarklet (`bookmarklet/export_amazon_list_bookmarklet.js`) in their own browser, as `Amazon-List-<local date>_<time>.tsv` with the columns ASIN, Product Name, Price, Size, Delivery, Coupon and Availability. The bookmarklet scrolls until the list shows "End of list" (Amazon loads long lists in batches). `stores/amazon_file.py` parses it into the same result as a list read, matched by ASIN. Rules:
  - An item whose list entry shows a delivery charge of its own ("$9.95 delivery Tomorrow 6 AM - 8 AM": its usual grocery offer cannot be delivered, and only a pricier one is left) is not available on Amazon that run, with a note. When more than half the priced items show a charge it is a store-wide delivery fee (2026-12-11: $4.99 on every grocery item): nothing is marked, and the run says so.
  - Coupons on the list are used: "Extra 10% off when you subscribe" is a Subscribe & Save coupon (not the cart); "Save 15%" or "Save $1.00" is a cart coupon.
  - The list has no Subscribe & Save price. The S&S discount (a share of the list price; 5% on every S&S item so far) is taken from the listing's latest product-page read within `amazon.sns_carry_days` (30) and applied to the list price; the review shows it as "S&S $x (estimated: 5% off, as on the <date> product page)". A carried price is never the source of another carry.
  - A size is checked only when the list shows one in the catalog's unit (Amazon's list size labels are loose, such as "Bite" or "0.5 PT" for 6 oz). Tracked listings missing from the file are "not on the Amazon list".
- **Exports start the day's run (approved 2026-12-12).** The export pickup watches for `Amazon-List-*.tsv` as well as `Walmart-List-*.tsv`. An export is added to today's run that has the other store's prices but not this store's. With no such run, and no run today that already has this store's prices, today's first export (saved today, and after every run of today started) starts a run with that store only (trigger `export`, shown as "from your exports"; no browser), which then waits for the other store's export; the review banner names the store it waits for and links its list. A later export of either store (approved 2026-12-12) starts a new run with that file's prices; the other store's prices are copied into it from today's latest run that has them (only today's runs; the run log has `<store>_copied` with the source run), so every run after the first pair is a complete comparison of the latest Amazon and latest Walmart file of the day, and earlier runs are never changed. A file already used is not used again. A store stopped by a bot check does not count as having prices. **Compare two files** (review page, approved 2026-12-12): the user picks one Amazon export and one Walmart export, of any date, and a new run compares exactly those two (`attach.compare_files`, `/exports/compare`): nothing is copied, no browser, and no slot state is recorded from them. The run log names each file (`<store>_attached`, with `started_run` for the export that started it). A run with one store's prices can take the other's from a file on its review page (`/runs/<id>/<store>/upload`). CLI: `arbiter attach-export <tsv> [--run <id>]` (either store; starts a run when none is waiting).
- **Amazon same-day delivery slots (approved 2026-12-12).** Amazon releases the day's same-day grocery delivery slots overnight (about 8–10 PM) or early morning (6 AM or earlier). While they last, prices and orders are normal; once they run out (some time between about 10 AM and 2 PM) Amazon charges for delivery ("$4.99 delivery in 3 hours"), says "Sorry, our same-day delivery windows are currently full", or a product page still shows the price and "In Stock" but says "This item cannot be shipped to your selected delivery location" (seen 2026-12-12 10:50). Prices read then cannot be ordered. So:
  - The product-page reader treats "cannot be shipped to your selected delivery location" or "delivery windows are currently full" in the buy box's delivery message (`delivery_block`, `undeliverable_text` in selectors.yaml) as not available, with a note.
  - **Slot check.** `arbiter slots check` loads ONE Amazon product page (default: round-robin through active Amazon listings in Produce, Dairy, Deli and Frozen — changed 2026-12-12 at the user's request from checking one item every hour — skipping any ASIN that has returned 30-minute delivery unless every candidate has, or falling back to all active Amazon listings if the catalog has none in those categories; `slots.probe_asin` can still pin one ASIN) and records the state its delivery message shows: open, free next day ("FREE delivery Tomorrow ...": today's slots are gone), delivery fee, full, 30-min delivery ("Arrives in 18 minutes": Amazon's separate 30-minute service, which says nothing about the slots and is left out of the by-hour counts), or unclear; or bot check, signed out, failed. The "Arbiter slot check" task runs it at `slots.times` (default hourly 5 AM to 3 PM, then 8 PM, 10 PM, 11 PM, midnight and 1 AM; 11 PM to 1 AM added 2026-12-12 at the user's request). A bot check or sign-in page ends that check; it is recorded, never worked around, and the next timed check tries again (changed 2026-12-12 at the user's request: it used to stop the checks for the rest of the day, but a check an hour after a bot check loaded normally). This applies only to the slot check; price reads keep their own bot-check handling. The page is saved to `data/debug/slots/<date>/<HHMM>-<ASIN>-<state>.html` (kept 14 days) so the classification can be checked. Items differ: on 2026-12-12 strawberries said "Arrives in 18 minutes" (30-minute delivery) while sweet potatoes could not be shipped, so any item seen returning 30-minute delivery is automatically skipped on later rounds.
  - Toasts (requested 2026-12-12, `slots.notify`): when a timed check's slot state differs from the last timed check that saw the slots, a toast says "Free slots available", "Free slots available (next day)", "$4.99 slots only" (the fee shown) or "No slots available"; clicking it opens the Slots page. Bot checks, failures, 30-min delivery and exports neither toast nor count as the previous state.
  - Each Amazon export records the state its list shows (a store-wide fee: delivery fee; any item showing a free delivery window such as "Overnight 7 AM - 10 AM": open, or free next day if all say tomorrow, even when a few items show a delivery charge of their own (changed 2026-12-13: the berries show "$9.95 delivery" from a Whole Foods offer while slots are open); items with a delivery charge and no free window: full; else open), and a run from an export taken while slots looked gone says prices may not be orderable.
  - Table `slot_checks` (checked_at, source check|export, state, asin, detail). The Slots page shows each day's checks and, per hour of day, how often each state was seen, to learn when slots open and run out.
- Prefer structured data where present (embedded JSON state, `application/ld+json`), then fall back to CSS selectors. Selectors live in a config file so they can be fixed without code changes.
- Captured per item: availability, list price, Subscribe & Save price (Amazon), coupon type and value, Walmart Cash amount, sold-by (Amazon only; the Walmart list does not show it), displayed size text. Amazon's price is the "price to pay", never the strike-through typical price or the per-unit price. When a page has no size field, the size is read from the product title (Walmart: from the list item's name).
- Each read's size is checked against the catalog size; a different size or unit is recorded as a warning on that observation.
- Amazon grocery-delivery items are read from the grocery storefront that matches the user's address; if a product page shows both a grocery-delivery offer and a regular shipped offer, the grocery offer is used.

**Challenge handling**

- Detect CAPTCHA, "press and hold", sign-in walls and "robot check" pages by URL and page text.
- On detection: stop that store immediately, never attempt to solve it, mark remaining items `blocked`, and continue with the other store.
- If a scheduled run is blocked, retry that store once 20 minutes later (since Phase 5 the scheduled run reads Amazon only, so this is Amazon; Walmart comes from the export). The retry reads only the listings the check stopped, into the same run (the run shows as running again while it reads), then the run's status is worked out again and it is re-evaluated. The "Amazon prices ready" toast comes after the retry. If still blocked, the review screen shows a banner asking the user to open the browser profile (`arbiter login`), clear the challenge by hand, and re-run that store. A Walmart re-run is a single page. On 2026-12-07 one-page Walmart re-runs got through several times without the user ever seeing a press-and-hold (the user only signed in or browsed normally in between), and were blocked other times; what decides it is not known. The app must not rely on a manual visit to get automated runs past the check.

**Coupons**

When an approved Amazon item has an unclipped coupon, the app clicks "Clip coupon" during the cart step, with the same pacing. The user has approved this action.

## Pricing math

Every comparison uses effective cents per base unit: the price actually paid after coupons, Subscribe & Save and Walmart Cash, minus card cashback, divided by the listing's size. Amazon wins every tie.

**Step 1: net price per store**

- Amazon cart price = list price − clipped coupon.
- Amazon S&S price = S&S price − clipped coupon (when the page shows the coupon applies to S&S).
- Amazon net = the lower of the two; record which one won as `winner_channel` (`cart` or `sns`). If they are equal, the regular cart price wins.
- Walmart net = price − Walmart Cash − any Walmart coupon.
- Percentage coupons apply to the price they sit on; dollar coupons subtract directly. A net price can never go below zero.

**Step 2: card cashback**

```latex
\text{effective}_{A} = 0.95 \cdot \text{net}_{A}
```

```latex
\text{effective}_{W} = 0.97375 \cdot \text{net}_{W}
```

Cashback rates are config values (`amazon_cashback: 0.05`, `walmart_cashback: 0.02625`), applied to every item at that store.

**Step 3: unit price**

```latex
\text{unit} = \frac{\text{effective}}{\text{size in base units}}
```

When both listings have the same size, this reduces to comparing effective prices. For same-size items the rule is equivalent to: Amazon wins when its net price is at most 2.5% above Walmart's (0.97375 ÷ 0.95 = 1.025).

**Step 4: winner and edge**

- Winner = Amazon if `unit_A <= unit_W`, otherwise Walmart.
- Edge = how much cheaper the winner is, as a share of the loser's unit price.

```latex
\text{edge} = \frac{\text{unit}_{\text{loser}} - \text{unit}_{\text{winner}}}{\text{unit}_{\text{loser}}}
```

**Rules and edge cases**

- Sales tax is ignored: both stores tax the same base at the same Houston rate, so it scales both sides equally.
- Delivery fees and tips are ignored; they are paid separately.
- If one store is unavailable, out of stock, blocked or not checked in this run (`--store`), the other wins by default, edge is shown as "only option", and the cross-store tier is Neutral.
- If both are unavailable, the item is listed under "Not available today".
- All money math uses Python `Decimal`; unit prices are kept to 4 decimal places of a cent and displayed as ¢/oz (or ¢/ct) to 2 decimals.
- S&S winners appear in the review screen with a "Subscribe & Save" badge and are not added to the cart; they also do not count toward the $25 Amazon minimum.

## Recommendation tiers

Each item gets two badges shown side by side: a cross-store tier from today's edge, and a historical tier from this item's own price history. All thresholds are config values the user can change from the Settings page.

**Cross-store tier (which store, and by how much)**

| Tier | Edge after cashback | Default |
| --- | --- | --- |
| Strong Buy | edge ≥ `strong_buy_edge` | 10% |
| Buy | `buy_edge` ≤ edge < `strong_buy_edge` | 4% |
| Neutral | edge < `buy_edge` | below 4% |

There is no dollar minimum: a 10% edge on a $2 item is a Strong Buy.

**Historical tier (is this a good price for this item)**

- Series used: the winning store's effective unit price for this item, one point per run in which it was available. Each run contributes its own winner's price, whichever store won that run (clarified and approved 2026-12-08), so the series is the price the user would have paid in each run.
- Hidden (badge shows "Building history, n/8") until the series has `hist_min_obs` points (default 8); n counts today's point plus past points in the window.
- Percentile = (past points above today's price + half of past points equal to today's price) ÷ number of past points. Today's point is not part of the comparison set. Ties count half so a price that never changes lands at 50% (Typical), not Great or High.

| Tier | Today's price vs. history | Default |
| --- | --- | --- |
| Great price | in the cheapest `hist_great_pct` of past prices | bottom 20% |
| Typical | between the two cutoffs | 20–80% |
| High price | in the most expensive `hist_high_pct` | top 20% |

- An "All-time low" marker appears when today's unit price is strictly lower than every unit price ever recorded for that item at either store. Matching the previous low does not count, so a price that never changes never shows the marker, and the first observation never does.
- History uses a rolling window of `hist_window_days` (default 365) so stale prices age out.

**Sorting**

The review screen sorts by cross-store tier (Strong Buy first), then historical tier (Great price first), then edge descending. The user can re-sort by any column.

## Review screen and approval flow

Every evaluated item appears on one review screen; nothing reaches a cart until the user ticks it and clicks "Add approved to carts". The screen opens on the latest completed run.

**Header**

- Run time, trigger (scheduled or manual), duration, and any warnings (blocked store, parse failures, signed-out session).
- Running totals of approved items per store, with progress toward the $25 Amazon and $35 Walmart minimums.

**Item table (one row per item)**

| Column | Content |
| --- | --- |
| Approve | Checkbox; pre-ticked for Strong Buy and Buy, unticked otherwise (configurable) |
| Item | Name, links to both product pages; a size suggestion when one applies (see Size options) |
| Winner | Amazon, Walmart, or Amazon S\&S; user can override per row, or switch the row to another size of the item |
| Amazon | Net price, size, ¢/oz, coupon and S&S notes |
| Walmart | Net price, size, ¢/oz, Walmart Cash note |
| Edge | Percent, after cashback |
| Cross-store | Strong Buy, Buy or Neutral badge |
| History | Great, Typical, High, All-time low or "Building history" badge, with a 90-day sparkline (a small SVG drawn by the server, not Chart.js: approved 2026-12-08) |
| Qty | Defaults to the chosen option's `qty`; editable |

**Sections below the table**

- Subscribe & Save picks: items where Amazon S&S is the winner, with links, for the user to subscribe by hand. These are never added to the cart.
- Not available today: items out of stock or blocked at both stores.
- Needs attention: unit mismatches, failed parses, price changes over 50% since the last run (likely a wrong listing). Out-of-stock items are listed as not available, not here.
- Ignoring notes (approved 2026-12-07): each Needs attention row has an Ignore checkbox; "Ignore checked" stores the note in `ignored_warnings`, and it never shows again for that option (one listing at one store), on any run. A note is matched on its exact text, so a different problem (a new page size, another price jump) still shows. An unticked note keeps showing on every run until the item is fixed or the note ignored. The review page counts hidden notes; each item's page lists its ignored notes with "Show again".

**Approval flow**

1. User ticks items, adjusts quantities or overrides winners.
2. User clicks "Add approved to carts".
3. The app runs the free-shipping filler pass (next section) and, if filler is needed, shows the proposed moves and suggested extra items on a confirmation panel.
4. User confirms the final plan.
5. The app opens the browser, clips coupons, and adds items to each cart.
6. A results panel lists what was added, what failed, final cart subtotals, and links to open each cart.

## Estimated savings

Approved 2026-12-07. Savings are measured against the user's old habit of buying everything at Walmart (`arbiter/savings.py`).

- An item counts once the cart step adds it to the Amazon cart (a `cart_plans` row for Amazon with `added_ok`), and is assumed bought. Items added to the Walmart cart are the baseline and save nothing.
- Per item: Walmart's price for the same amount (the item's preferred Walmart option, scaled from its size to the size of the Amazon option bought) minus the Amazon one-time cart price, both after coupons, Walmart Cash and card cashback, times the quantity, rounded half up to the cent. Prices are that run's observations.
- Negative when Amazon cost more (a filler move or a manual winner override). $0, with a note, when Walmart had no price that day or the units do not compare.
- Computed from saved data when shown, not stored, so `arbiter evaluate` or a fixed catalog size changes past figures too.
- Shown on a Savings page (total to date, by month, by run with a running total), a Saved column on Runs, a per-item table on each run's page, and "Saved to date" on the review page. Nothing counts until the cart step (Phase 4) adds items.

## Cart building and free-shipping filler pass

After approval, the filler pass tries to get the Amazon cart to at least $25 and the Walmart cart to at least $35, first by moving near-tie items between stores, then by suggesting extra items, and flags any cart it cannot fill. Both minimums and the near-tie tolerance (default 1% edge) are config values.

**Subtotals**

- Measured on pre-tax item prices after coupons and Walmart Cash, times quantity, before card cashback.
- The plan is made from the approved items alone; the app does not open either cart before adding (approved 2026-12-08: everything to add is known before the add). Items the user already put in a cart by hand are not counted toward the minimum.
- Amazon S&S picks are excluded from the Amazon subtotal.

**Algorithm**

1. Compute each store's planned subtotal. If both clear their minimum, skip to adding items.
2. If exactly one store is short, look for moves: approved items currently assigned to the other store whose edge is within `filler_tolerance` and whose preferred option at the short store is available. A move switches the item to that preferred option.
3. Pick the move set that covers the shortfall with the lowest total extra cost (the sum of each moved item's edge in dollars), breaking ties by fewest moves. No move may push the giving store below its own minimum. With 30 or fewer candidates, search every subset of up to 4 moves.
4. If still short (or both stores are short), suggest extras for each short store, in this order: raise the quantity of an approved item at that store; switch an approved item to a larger size at that store, shown with the added cost (for example "Take the 48 oz blueberries instead of the 16 oz, +$5.10"); add an unapproved near-tie item; add an unapproved item whose winner is already that store. Rank by smallest overshoot of the minimum.
5. Show moves and suggestions on the confirmation panel. Moves of approved items are pre-selected; extra items and quantity bumps are not, and are added only if the user ticks them.
6. If a cart is still short after the user's choices, show a flag such as "Walmart cart is $6.40 short of $35" on the results panel and in the run log.

**Details settled 2026-12-08 (approved by the user)**

- A store with nothing planned has no order, so it has no minimum: it is never "short" and gets no suggestions.
- Moves are proposed only when a move set fully covers the shortfall; otherwise only extras are suggested.
- When an item moves to another store or switches size, its quantity is scaled to buy about the same amount (rounded half up, at least 1): 2 × 48 oz becomes 6 × 16 oz.
- Items the app already added for a run are locked: their store and size cannot change and their quantity can only rise (the review page and confirmation panel say so). Unticking one leaves it in the plan with a note to remove it from the cart by hand.
- Extras: at most 5 of each kind, in the order above; within a kind, those that reach the minimum come first by smallest overshoot, then the rest by how close they get. Subscribe & Save picks are never suggested.
- `cart_plans.added_qty` records what the app put in the cart, so a second add for the run sends only `qty − added_qty`.

**Approved 2026-12-08 after the run 11 test (user feedback)**

- The review's Buy menu shows each listing's cart price and cents per unit; each suggested extra and size switch shows both prices, cents per unit (after card cashback) and the dollar saving or extra cost for the same amount.
- Default quantities are the listings' usual quantity (`options.qty`): Banana (Walmart, each) 15, Sweet Potatoes (Walmart, each) 5.
- An Amazon coupon whose text says "applied at checkout to first order" is a Subscribe & Save coupon (its Terms popup, seen by the user on WHEAT THINS: "Save 10% on your Subscribe & Save subscription … 10% extra savings on the first order"). It never lowers the cart price and is counted on the S&S price (user's choice B: counted, even though it applies to the first subscription order only). Stored as `coupon_applies_to_cart = False`; runs 8–11 were corrected and re-evaluated. Nothing is clipped for it in the cart step.
- Walmart's cart-add page can answer "Unable to add to Cart. Sorry! We're having a technical issue." (seen 2026-12-08 in the automated browser). The app then marks nothing added and shows the URL for the user to open in their own browser.

**Adding to carts**

- **Changed 2026-12-08 (the user's decision, after three live tests): the app does not open the stores to fill the carts.** In the automated browser Walmart's cart-add page answered "Unable to add to Cart … technical issue" twice (it works in the user's own browser), and the user chose the same for Amazon. "Save plan and show cart links" saves the plan and opens the cart results page, which shows each store's cart-add URL for what is not in the cart yet. The user opens it in their own browser (on Amazon, then clicks Add to Cart on the confirmation page), then clicks "mark these … items added". Amazon items with a coupon to clip are listed first with links to their product pages. `arbiter carts --run N` prints the same URLs; the automated add below is kept only behind `--browser`, for testing. The bullets below describe that automated add.
- Walmart (approved 2026-12-08, the user's instruction): add every Walmart item with ONE cart-add URL, never product pages: `https://www.walmart.com/sc/cart/addToCart?items=<id>,<id>_<qty>,…`. Each entry is the Walmart item ID (the option's `listing_id`), with `_<qty>` when the quantity is above 1 (no suffix means 1). The user tested it on 2026-12-08: it works, with up to 65 items in one URL. The app opens it once in the automated browser. On a bot check it stops, as everywhere (never solved), and the results panel shows the same URL as a link for the user to open in their own browser; the user then marks the Walmart items as added. The URL is always shown on the results panel so the user can re-open it.
- Amazon (verified by the user 2026-12-08): one cart-add URL the same way, `https://www.amazon.com/gp/aws/cart/add.html?AssociateTag=YOUR_TAG&ASIN.1=<asin>&Quantity.1=<n>&ASIN.2=…`. The `AssociateTag` parameter is required: without it the confirmation page's add button adds nothing. `YOUR_TAG` is a placeholder that credits nobody. The app opens the URL once and clicks the add button on the confirmation page; a line counts as added only when the page after the add shows it as an active cart item. On a bot check, or for any line not confirmed, the results panel shows the URL for the user to open in their own browser and mark the items added. Items with an unclipped coupon get their product page first, to clip the coupon before adding.
- No extra cart page loads to verify. If the page the cart-add URL lands on shows the cart, its subtotal is read from that page; otherwise the results panel links to each cart for the user to check.
- The cart-add URLs add blindly (the user checked: opening the Walmart URL twice doubles every item). Re-running is made safe by the app's own records, not by reading the cart: once a run's items are added at a store (`cart_plans.added_ok`), a second add for that run adds only lines not yet added (or the extra quantity of a raised quantity), and the page says which lines were already added.
- Dry run: builds the plan and shows both cart-add URLs, adding nothing.
- The cart step never proceeds past the cart page.

## Running: CLI, schedule and headed mode

The price check runs daily at 6:00 AM through Windows Task Scheduler and can be started any time from the command line or the web app's "Run now" button. Both paths call the same job code. Since 2026-12-12 the daily automated Amazon read is paused (`schedule.amazon_read: false`, approved): Amazon prices come from the user's Amazon List export, and the day's run starts from the first export (see Price collection).

**CLI commands** (installed as `arbiter`)

| Command | What it does |
| --- | --- |
| `arbiter login` | Opens the dedicated browser profile so the user can sign in and set the delivery address |
| `arbiter run [--store amazon\|walmart] [--headless] [--items 3,7] [--walmart-file <tsv>]` | Runs a price check; all stores and items by default. `--walmart-file` takes Walmart prices from an exported Walmart List instead of the browser |
| `arbiter serve [--port 8765]` | Starts the local web app on `127.0.0.1` only |
| `arbiter evaluate [--run <id>] [--all]` | Computes `evaluations` from saved observations (runs do this when they finish; use it for older runs or after changing tiers) |
| `arbiter carts --run <id>` | Prints a run's saved cart plan and cart-add URLs to open in the user's own browser (`--browser`: test-only automated add) |
| `arbiter items import <file.csv>` / `export` | Bulk item management (one CSV row per listing) |
| `arbiter items option-add <item> --store --listing --size [--qty] [--role]` / `option-edit <option>` / `option-remove <option>` | Manage an item's store listings |
| `arbiter schedule install [--dry-run]` / `remove` | Creates or removes the Windows scheduled tasks (`--dry-run` prints the `schtasks` commands and writes the task files only) |
| `arbiter attach-walmart <tsv> [--run <id>]` | Adds an exported Walmart List to a run waiting for Walmart (what the export pickup does; default: today's latest waiting run) |
| `arbiter copy-walmart --from <id> --run <id>` | Copies one run's Walmart prices into a run that read Amazon but not Walmart (nothing is read again) |
| `arbiter attach-export <tsv> [--run <id>]` | Adds an Amazon or Walmart list export to a run waiting for that store, or starts a run with it |
| `arbiter schedule pause` / `resume` | Turns the daily automated Amazon read off or on (`schedule.amazon_read` and the task) |
| `arbiter slots check` / `show [--days 7]` | One Amazon same-day slot check (one product page) / the recorded slot states |

**Scheduled tasks**

- "Arbiter price check": daily at 6:00 AM, runs `arbiter run --store amazon --trigger schedule` (Amazon only since Phase 5; Walmart comes from the user's export). Installed disabled while `schedule.amazon_read` is off (since 2026-12-12).
- "Arbiter slot check" (approved 2026-12-12): at each of `slots.times`, runs `arbiter slots check` (one Amazon product page; 15-minute limit). Not installed when `slots.enabled` is off. Set to "Run only when user is logged on" because a headed browser needs the interactive desktop; a locked screen is fine.
- "Arbiter web app": runs `arbiter serve` at user logon, so the review screen is always at `http://127.0.0.1:8765`. Restartable (added 2026-12-11): `arbiter serve` stops an earlier `arbiter serve` still listening on the port (found with `netstat`, checked by its command line) and takes the port; any other program on the port is left alone and reported. The task stops its running instance when started again (`MultipleInstancesPolicy` StopExisting), so "Run" in Task Scheduler restarts the web app.
- How they are registered (`arbiter/scheduler.py`): `schtasks /Create /TN <name> /XML <file> /F` with task files written to `data/schedule/`, because only the XML can say: also run on battery, no time limit for the web app (schtasks' default stops a task after 72 hours; the price check gets 3 hours for the 60-minute cap plus the blocked retry), and a 6:00 AM run missed while the computer was asleep or off starts as soon as it can. Both tasks start `.venv\Scripts\pythonw.exe -m arbiter.cli …` in the project folder, so no console window opens; their output goes to `data/logs/task-<command>.out`.
- When the scheduled Amazon read finishes, a Windows toast says so and asks for the Walmart export (for example "Amazon prices ready (Amazon blocked: 0). Export your Walmart list to finish today's review"). Until the export arrives the review page shows a banner with the same request. When the export has been added, a second toast shows the counts (for example "Review ready: 3 Strong Buys, 5 Buys"). Clicking either toast opens the review screen.
- A toast also reminds the user to run `arbiter login` when a run finds a store signed out.

**Concurrency and limits**

- A lock file prevents two runs at once; a manual run during a scheduled run is rejected with a message.
- A run that exceeds 60 minutes is stopped and marked `timed_out`.
- The cart step and the price check never run at the same time, since they share one browser profile.

**Headed vs. headless**

Headed is the default and the only tested mode for now. `--headless` (or `headless: true` in config) is supported but documented as experimental, since it is more likely to trigger bot checks.

## Web app pages

The web app is a small FastAPI server with server-rendered Jinja2 pages, HTMX for in-page actions and Chart.js for charts; no build step and no JavaScript framework. It binds to `127.0.0.1` only, answers only to `127.0.0.1`/`localhost` host names, and refuses state-changing requests from other websites. (Approved deviation 2026-12-19: it also answers to the host names listed in the git-ignored `data/allowed_hosts.txt`, used for a Cloudflare Tunnel hostname that Cloudflare Access protects, so the review can be opened from a phone. The app itself still has no login and still binds to `127.0.0.1`; Access is the only gate. Through such a hostname the actions that open Edge on this computer (`POST /runs/start`, `POST /login`, and the Add form's fetch when it would open Edge) answer 403 "Only from this PC" and their buttons are hidden; entering an item's details by hand still works.) (Approved deviation 2026-12-21: the app also serves a stateless Streamable HTTP MCP endpoint at `/mcp` with full read/write tools — no browser-launching actions — protected by dual auth: static `scrypt`-hashed bearer token in Windows Credential Manager OR OAuth 2.1 Authorization Code + PKCE `S256` with RFC 9728/8414 metadata, rate-limited/capped RFC 7591 DCR, optional static client fallback, server-enforced `grocery:read`/`grocery:write` scopes, audience-bound HS256 JWTs, and rotating SHA-256-hashed refresh tokens with family-wide reuse revocation. Whole-host Cloudflare Access One-time PIN continues to gate all web pages and `/oauth/authorize`, while Cloudflare Access bypass policies cover `/mcp`, `/.well-known/oauth-*`, `/oauth/token`, and `/oauth/register`.) HTMX and Chart.js (4.6.3, `chart.umd.min.js`, SHA-256 `aa7281a46b2bee72d57d87f710ff7d4e085b6c44681b0eb79556dd2513c96ea8`) are served from the app's own static files.

Browser work started from the web app ("Run now", the Add form's fetch, "Open browser profile") runs as a separate `arbiter` process that takes the same run lock as the CLI, so the web app, the CLI and the scheduled task never drive the browser profile at once.

| Page | Purpose |
| --- | --- |
| Review (home) | Latest run's item table, S&S picks, unavailable items, warnings and "Add approved to carts" (described above). Header (changed 2026-12-12, approved): "Open Amazon List" and "Open Walmart List" links, a line explaining that new exports in Downloads are compared automatically (latest Amazon and latest Walmart file of today), "Compare two files" (folded: one Amazon and one Walmart file chosen by hand, compared as a new run), and "Run now" folded under "Read in Edge" (default Walmart list page 1; Amazon reads every product page). "Upload Walmart List and Run" was removed (`arbiter run --walmart-file` remains). |
| Cart results | Per-item add results, coupon clips, final subtotals vs. minimums, links to open each cart |
| Items | Catalog list with search and active filter; Add, Edit, Deactivate, Delete; CSV import and export |
| Item detail | Price-history chart (effective ¢/oz at each store over time), current tiers, all observations, product links |
| Runs | List of past runs with status, duration, counts per tier, estimated savings, and the log and savings for each |
| Savings | Estimated savings against buying at Walmart: total to date, by month, by run (see Estimated savings) |
| Slots | Amazon same-day delivery slot states over the last 14 days: by hour of day and by day (approved 2026-12-12) |
| Settings | Every config value from the next section, editable, with a "Reset to default" per field. Saving writes only the changed values into `config.yaml` with ruamel.yaml so its comments and layout stay (approved 2026-12-08), and offers "Re-evaluate all runs" when a change affects winners, tiers or size suggestions |

Live progress: while a run is in progress, the Review page shows a progress bar (store, item n of N) fed by polling a `/runs/current` endpoint every 3 seconds.

## Configuration

All tunable values live in `config.yaml` at the project root, validated with Pydantic on load; the Settings page reads and writes the same file. Store selectors live separately in `selectors.yaml` so a site change can be fixed without touching code.

```yaml
cashback:
  amazon: 0.05
  walmart: 0.02625

minimums:
  amazon: 25.00
  walmart: 35.00

tiers:
  strong_buy_edge: 0.10
  buy_edge: 0.04
  preselect: [strong_buy, buy]

history:
  min_obs: 8
  great_pct: 0.20
  high_pct: 0.20
  window_days: 365

filler:
  tolerance: 0.01        # edge at or below this counts as a near-tie
  max_moves: 4

browser:
  channel: msedge
  profile_dir: "%LOCALAPPDATA%/arbiter/browser-profile"
  headless: false
  page_delay_sec: [6, 15]
  burst_pause_sec: [30, 90]
  burst_every_pages: [8, 12]
  max_pages_per_store: 200

schedule:
  amazon_read: false     # the daily automated Amazon read (paused 2026-12-12)
  daily_at: "06:00"
  blocked_retry_min: 20

web:
  host: 127.0.0.1
  port: 8765

sanity:
  max_price_jump: 0.50   # flag changes over 50% since last run

sizes:
  suggest_larger_threshold: 0.25   # suggest a larger size when it is this much cheaper per unit
  suggest_smaller_threshold: 0.0   # suggest a smaller size when it is the same or cheaper per unit

walmart:
  list_url: "https://www.walmart.com/lists/WL/<list-id>"   # one list holding every tracked item
  export_dir: null   # folder the bookmarklets' exports land in (both stores); null = the Windows Downloads folder

amazon:
  list_url: "https://www.amazon.com/hz/wishlist/ls/<list-id>"   # one list holding every tracked listing
  sns_carry_days: 30   # S&S discount from a product-page read at most this old
  export_enabled: true # daily automated export of the Amazon List to Downloads (added 2026-12-17, task "Arbiter amazon export")
  export_at: "07:30"   # 24-hour HH:MM; takes effect after `arbiter schedule install`

slots:
  enabled: true
  notify: true         # toast when the slot state changes
  times: ["05:00", "06:00", "07:00", "08:00", "09:00", "10:00", "11:00", "12:00", "13:00", "14:00", "15:00", "20:00", "22:00", "23:00", "00:00", "01:00"]  # 23:00-01:00 added 2026-12-12 at the user's request
  probe_asin: null     # pin one ASIN, or null = round-robin grocery listings (Produce, Dairy, Deli, Frozen)
```

## Errors, logging and testing

One bad page never stops a run: each item is read in isolation, failures are recorded on that item, and the run carries on.

**Error handling**

- Per-item failure (timeout, missing price, unparseable size): retry once after the normal delay, then record `parse_warnings` and move on.
- Signed-out session: detected by the account header; stop that store and show "Sign in again" with a button that runs `arbiter login`.
- Bot challenge: as in the price-collection section; never solved automatically.
- Selector drift: if more than 30% of a store's items fail to parse in one run, flag "Store layout may have changed" and save the page HTML for debugging.

**Logging**

- Structured JSON logs per run in `data/logs/run-<id>.jsonl`, plus a readable summary in the Runs page.
- On any per-item failure, save a screenshot and the page HTML to `data/debug/<run-id>/`; keep debug files for 14 days. Run folders whose newest file is older than that are deleted at the start of each run and by `arbiter clean-debug` (`--dry-run` lists them); other folders under `data/debug` and the rest of `data/` are never touched.
- Logs never contain cookies, passwords or full account pages. Of the delivery address, only the ZIP code is logged.
- Saved pages used as test fixtures are scrubbed with `tests/tools/make_fixture.py`: scripts other than JSON data removed, Walmart page data cut down to the product and list items, session/CSRF tokens and customer IDs blanked, and the user's name and address replaced. The tool refuses to write a fixture that still contains a replaced value.

**Testing**

- Unit tests (pytest) for all pricing math: cashback, coupons of both kinds, S&S selection, unit conversion, tie-to-Amazon, edge and tier boundaries.
- Unit tests for the filler algorithm with fixed fixtures: one store short, both short, no possible moves, move would break the giving store.
- Parser tests against saved HTML fixtures of real Amazon and Walmart product pages (captured during setup), so selector changes are caught offline.
- A `--dry-run` flag on the cart step that plans and logs every action without clicking.
- No automated tests hit the live sites.

## Build phases and acceptance criteria

Build in seven phases, each ending in something the user can run and check; do not start a phase until the previous one passes its check. Phase 3.5 was added on 2026-12-08.

- **Phase 1: Skeleton and pricing core.** Project layout, config loading, SQLite schema and migrations, item CRUD via CLI, CSV import/export, and the full pricing and tier math with unit tests. Done when: all pricing and tier tests pass and a 5-item CSV imports cleanly.
- **Phase 2: Browser and price reading.** `arbiter login`, persistent Edge profile, both store adapters, pacing, challenge detection, observations saved per run. Done when: a manual run over 5 real items records correct prices, sizes, coupons and S&S at both stores, matching what the user sees in the browser.
- **Phase 3: Web app: review, items, runs.** FastAPI pages for Review, Items (with the Add form that pre-fills from product pages), Item detail and Runs; "Run now" with live progress. Done when: the user can add an item by pasting two URLs and see a full run on the review screen.
- **Phase 3.5: Size options.** Products and options in place of item pairs, migrated from the user's approved `catalog/product-groups.csv`; each listing read once per run; size suggestions and the row's size switch on the review screen; options on the Add form, item page and CSV; ignored notes and savings by option. Done when: the migration keeps every item, option and observation (apart from the reported duplicate reads) and `arbiter evaluate --all` matches the old winners for ungrouped items; unit tests cover larger and smaller suggestions at, just below and above their thresholds (a smaller size at the same unit price is suggested), per-item thresholds, preferred size unavailable at both stores, an item with no other sizes and an item sold at one store only; a full run shows one row per item and a grouped item (frozen blueberries) can be switched to another size.
- **Phase 4: Cart step and filler pass.** Approval flow, filler algorithm (including size-switch suggestions) and confirmation panel, coupon clipping, add-to-cart for both stores, cart read-back, dry-run mode. Done when: a dry run produces the expected plan, then a live run puts exactly the approved items in both carts with no duplicates on a second run. **Done 2026-12-08** (approved by the user on run 11). Since the carts are filled from links the user opens, coupon clipping and cart read-back are done by the user (see "Adding to carts").
- **Phase 5: Schedule and notifications** (rewritten 2026-12-08, approved: Walmart's bot check rules out an unattended Walmart read). `arbiter schedule install` / `remove`, the 6:00 AM Amazon-only task, the web app at logon, the Amazon blocked retry, the Walmart export pickup (adds the user's bookmarklet export to that morning's run; `arbiter attach-walmart`), the waiting-for-Walmart banner, toasts (Amazon ready, review ready, signed out). Done when: on three consecutive mornings the scheduled Amazon read has finished with its toast by 7:30 AM, and each morning, after the user's bookmarklet export, the review shows both stores within one minute with no upload click. **Done 2026-12-08** (the user marked it complete once built and installed, to move on to Phase 6; the three-morning check is still to be watched in daily use).
- **Phase 6: History and polish.** Historical tiers, sparklines and charts, All-time low marker, Settings page, debug-file cleanup. Done when: an item with 8 or more observations shows a historical tier that matches a hand calculation.

**Suggested project layout**

```
arbiter/
  cli.py            # Typer commands
  config.py         # Pydantic settings from config.yaml
  items.py          # catalog CRUD (products and options), CSV import/export, ID extraction from URLs
  db/               # SQLAlchemy models, Alembic migrations
  pricing/          # net, cashback, unit, edge, tiers, history
  filler.py         # free-shipping filler planner
  browser/          # profile, pacing, challenge detection
  stores/           # amazon.py, walmart_list.py (Walmart list page), walmart.py (fallback)
  pricecheck.py     # the price-check job: stores, retries, observations
  carts.py          # cart step (clip, add, verify)
  web/              # FastAPI app, Jinja2 templates, static
  scheduler.py      # Windows Task Scheduler install/remove
tests/
  fixtures/         # saved product-page HTML
config.yaml
selectors.yaml
pyproject.toml      # package metadata, `arbiter` entry point
requirements.txt    # pinned dependencies for `pip install -r`
alembic.ini         # for generating new migrations
catalog/items.csv   # committed export of the item catalog (one row per option from Phase 3.5)
catalog/product-groups.csv  # the user-approved grouping the Phase 3.5 migration applies
catalog/Walmart-List-*.tsv  # Walmart List exports kept by the user
bookmarklet/        # the user's Walmart List export bookmarklet (readable source, minified, README)
data/               # arbiter.db, logs, debug, backups (git-ignored); browser profile is in %LOCALAPPDATA%/arbiter
```

Target Python 3.12. Set up with `python -m venv .venv`, then `.venv\Scripts\python -m pip install -r requirements.txt`. uv is not used.

## Risks and things to verify during implementation

The biggest risk is that either store blocks or changes its pages; the design limits the damage (one store failing never blocks the other) but cannot remove it. These items must be checked against the live sites in phase 2 or 4.

| Item to verify | Why it matters | Fallback |
| --- | --- | --- |
| Amazon grocery-delivery product pages show the local price, S&S and coupon for the signed-in address | The whole comparison depends on reading the price the user actually pays | Read prices from the grocery storefront search result instead of the product page |
| Amazon cart-add URL (`/gp/aws/cart/add.html?AssociateTag=YOUR_TAG&ASIN.1=…&Quantity.1=…`) works for grocery-delivery items | One page for the whole Amazon cart instead of one per item | 2026-12-08: without `AssociateTag` it adds nothing (automated browser and the user's own); with it, it works in the user's own browser and in the automated browser (same day: the confirmation page's "Add To Cart" button added Baby Carrots, and the page listed Gala Apples as "currently unavailable", which was correctly left not added). One earlier automated load got the "I am human" check. Still to check: how often the check appears, and coupon clipping |
| Walmart cart-add URL (`/sc/cart/addToCart?items=<id>,<id>_<qty>`) works for delivery orders | One Walmart page load for the whole cart | Verified by the user 2026-12-08 (up to 65 items). It adds blindly (opening it twice doubles every item), so re-runs rely on `cart_plans`. In the automated browser 2026-12-08: no bot check, but Walmart answered "Unable to add to Cart … technical issue"; the app now treats that as not added and the user opens the URL |
| Whether the $25 and $35 minimums count coupons and Walmart Cash | The filler pass could under- or over-fill | Read the store's own "add $X for free delivery" message from the cart page and use it as the source of truth |
| Walmart Cash and Walmart coupons show on the Walmart list page | Needed for the net Walmart price | None seen yet on the 5 test items; the list item's `rewards` and `promoDiscount` fields are read and their raw values logged as warnings so the format can be confirmed. Until then, a known gap |
| How often each store shows challenges at the chosen pacing | Determines whether runs finish unattended | Amazon: no challenges over 5-page runs; a 65-item run on 2026-12-07 got an "I am human" checkbox page (form posting to `/checkpoint/validate`) 3 times in 60 pages (one item's retry then loaded normally; another got it on both tries). That page is detected as a block, never clicked, so Amazon stops for the run. Walmart: blocks the automated browser after one page and, over repeated runs, sometimes on the first; hence the one-list-page design. Since Phase 5 the scheduled run does not open Walmart, so the Walmart block rate is no longer measured; Amazon's is, from the daily runs. If the list page is blocked most mornings, switch Walmart to reading a list page the user saves by hand from a normal browser window (the list parser works on saved pages) |
| Walmart lists are paginated at 20 items | An automated run reads page 1 only | Confirmed 2026-12-07 (65 items, 4 pages). The run warns when items are missing; the Walmart List upload covers every page. 2026-12-08: `?pageSize=100` is ignored (user checked), and clicking "Go to Page 2" in the automated browser brought Walmart's "Robot or human? PRESS & HOLD" check (live test, stopped there). So an unattended run cannot read pages 2+. The check's dialog was at the end of a 185k-character page, past the searched text; Walmart blocks are now also detected by the `#px-captcha` element |
| How long signed-in sessions last | Determines how often `arbiter login` is needed | Toast reminder when a session expires |

**Terms of service**

Both stores restrict automated access in their terms. This app reads only the user's own account at a slow, personal-use pace and never checks out, but the user accepts the risk that a store could restrict the account.
