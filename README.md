# Grocery Price Arbiter

A local Windows app that prices each tracked grocery item at Amazon grocery delivery and Walmart
delivery, picks the cheaper store after coupons, Subscribe & Save, Walmart Cash and card cashback,
and builds cart links for the items you approve. Everything runs on this PC; nothing is hosted.

The full design is in [spec.md](spec.md). Notes for working on the code are in [CLAUDE.md](CLAUDE.md).

## Setup

Needs Windows 11, Python 3.12 and Microsoft Edge.

```
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\arbiter db upgrade
.venv\Scripts\arbiter login
.venv\Scripts\arbiter schedule install
```

- `arbiter login` opens the app's own Edge profile (`%LOCALAPPDATA%/arbiter/browser-profile`) in a normal window.
  Sign in to Amazon and Walmart there, set the delivery address, then close the window. Do this
  again whenever the app says a store is signed out.
- `arbiter schedule install` adds three Windows scheduled tasks: "Arbiter price check" (the
  automated Amazon read at 6:00 AM; installed paused while `schedule.amazon_read` is off, as it is
  since 2026-12-12), "Arbiter web app" (starts the web app at logon) and "Arbiter slot check" (one
  Amazon page at set times, to learn when same-day delivery slots are open). `arbiter schedule
  remove` deletes them.
- Install both list export bookmarklets in your own browser:
  [Walmart](bookmarklet/export_walmart_list_bookmarklet_README.md) and
  [Amazon](bookmarklet/export_amazon_list_bookmarklet_README.md).

## Daily routine

1. While Amazon's same-day slots are open (early morning; the Slots page shows when), open your
   Amazon List ("Arbiter") in your own browser and click the Amazon export bookmarklet. The web
   app picks the file up from Downloads and starts today's run with the Amazon prices.
2. Open your Walmart List and click the Walmart export bookmarklet. The Walmart prices are added
   to the same run (either export can come first). Export again later in the day and the app
   makes a new run with the latest file of each store; "Compare two files" on the review page
   compares any pair of files you choose.
3. Open the review at <http://127.0.0.1:8765>, tick what to buy, then "Add approved to carts".
4. Open each store's cart link in your own browser, then click "mark … added" on the cart page.
   The app never checks out or places an order.

## Web app pages

| Page | What it is for |
| --- | --- |
| Review | The latest run: winner, edge and tiers per item, with a 90-day price sparkline; links to both lists, "Compare two files" (a chosen Amazon and Walmart file), and "Run now" under "Read in Edge" |
| Items | The catalog: add, edit, deactivate, delete; CSV import and export |
| Item page | Store listings and sizes, price-history chart, every price seen |
| Runs | Past runs, their logs and estimated savings |
| Savings | Estimated savings against buying everything at Walmart |
| Slots | When Amazon's same-day delivery slots were open, full or charging a fee, by hour and by day |
| Settings | Every `config.yaml` value, with "Reset to default" |

## Commands

| Command | What it does |
| --- | --- |
| `arbiter serve` | Starts the web app on 127.0.0.1 (the scheduled task does this at logon) |
| `arbiter run [--store amazon\|walmart] [--items 3,7] [--walmart-file <tsv>]` | Runs a price check now (opens Edge) |
| `arbiter attach-export <tsv> [--run <id>]` | Adds an Amazon or Walmart List export to today's run (starts one if none is waiting) |
| `arbiter attach-walmart <tsv> [--run <id>]` | Adds a Walmart List export to a run waiting for Walmart |
| `arbiter slots check` / `show` | Checks Amazon same-day slots now (one page, opens Edge) / shows the recorded states |
| `arbiter evaluate [--run <id>] [--all]` | Recomputes winners and tiers from saved prices (after changing tier settings) |
| `arbiter carts --run <id>` | Prints a run's cart plan and cart links |
| `arbiter items list` / `show` / `add` / `edit` / `deactivate` / `activate` / `delete` / `import` / `export` | Manage the catalog; `option-add`, `option-edit`, `option-remove` manage store listings |
| `arbiter clean-debug [--dry-run]` | Deletes debug files older than 14 days (also done at the start of each run) |
| `arbiter login` | Opens the app's Edge profile to sign in |
| `arbiter schedule install` / `remove` | Adds or removes the scheduled tasks |
| `arbiter schedule pause` / `resume` | Turns the automated 6:00 AM Amazon read off or on |
| `arbiter db upgrade` | Applies database migrations |

`--headless` on `arbiter run` (or `browser.headless` in config) is experimental: it is more likely
to trigger the stores' bot checks.

## Files

- `config.yaml`: settings (also editable on the Settings page). `selectors.yaml`: page selectors.
- `data/` (not in git): `arbiter.db` (catalog and every price), `backups/` (a copy before each
  run, newest 30 kept), `logs/`, `debug/` (pages saved when a read fails; these show your name
  and address, so never share them; `debug/slots/` holds the slot check's pages), `uploads/`
  (list exports used).
- `catalog/items.csv`: a committed copy of the catalog. Refresh it with
  `arbiter items export catalog/items.csv`.

## Tests

```
.venv\Scripts\python -m pytest -q
```

No test opens the live sites; parser tests use saved, scrubbed pages in `tests/fixtures/`.
