# Amazon List Exporter

A browser bookmarklet that exports the items on an Amazon List (the "Arbiter" list
holding every tracked Amazon listing) to a tab-separated values (`.tsv`) file named
`Amazon-List-<date>_<time>.tsv`. The Arbiter web app picks it up from Downloads.

The export contains, for each item:

- ASIN
- Product name
- Price
- Size (when the list shows one)
- Delivery line (for example `$9.95 delivery Tomorrow 6 AM - 8 AM`; empty for normal Prime delivery)
- Coupon (for example `Extra 10% off when you subscribe`)
- Availability (for example `Currently unavailable`)

The list does not show Subscribe & Save prices; the app estimates them from the
last product-page read (`amazon.sns_carry_days`).

## Files

- `export_amazon_list_bookmarklet.js` — readable source code.
- `export_amazon_list_bookmarklet-min.js` — the one-line `javascript:` bookmarklet to paste as the bookmark's URL.
- `build_min.py` — rebuilds both `-min.js` bookmarklets from the readable sources.

## Install the bookmarklet

1. Open your browser's bookmarks manager.
2. Create a new bookmark named **Export Amazon List**.
3. Set its URL to the contents of `export_amazon_list_bookmarklet-min.js` (it begins with `javascript:`).
4. Save the bookmark.

## Use it

1. Sign in to Amazon in your own browser.
2. Open the Arbiter list (`amazon.list_url` in config.yaml).
3. Click the **Export Amazon List** bookmark.
4. Wait while it scrolls to the end of the list (Amazon loads long lists in batches).
5. A `.tsv` file downloads, and a message shows how many items were exported, and
   how many had no price, a delivery charge, or were unavailable.

## How the app uses it

- An item with a delivery charge counts as not available on Amazon that day (its
  usual grocery offer cannot be delivered). When more than half the items show a
  charge, it is treated as a store-wide delivery fee and nothing is marked.
- The day's first export (Amazon or Walmart) starts the day's run; the other
  store's export is added to that run.

## Notes and limitations

- The exporter only reads the list page. It does not add items to the cart or change the list.
- It expects Amazon's current list markup (`li[data-itemid]`, the "End of list"
  marker). Amazon can change its site and break the exporter.
- The download is generated locally in the browser. No list data is sent anywhere.

## Troubleshooting

### "The list did not finish loading"

Scroll to the bottom of the list yourself until "End of list" shows, then run the
bookmarklet again.

### "Open your Amazon List first"

The bookmarklet only runs on a page under `amazon.com/hz/wishlist/ls/`.

## Development

Edit `export_amazon_list_bookmarklet.js`, then rebuild:

    python bookmarklet/build_min.py

and paste the new `-min.js` contents into the bookmark's URL. `tests/test_amazon_list.py`
runs the bookmarklet on a synthetic list page in headless Edge.
