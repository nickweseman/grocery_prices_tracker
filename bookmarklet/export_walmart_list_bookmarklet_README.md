# Walmart List Exporter

A browser bookmarklet that exports the items in a Walmart list to a tab-separated
values (`.tsv`) file.

The export contains:

- Walmart product ID
- Product name
- Price of one item (Walmart's line price divided by the list's Need quantity)
- Stock status
- Walmart Cash offer (including a visible “Must buy N” requirement)

## Files

- `export_walmart_list_bookmarklet.js` — readable, non-minified source code.
- `export_walmart_list_bookmarklet-min.js` — the one-line `javascript:` bookmarklet to paste as the bookmark's URL.
- `export_walmart_list_bookmarklet_README.md` — installation and usage instructions.
- `build_min.py` — rebuilds the `-min.js` bookmarklet from the readable source.

## Install the bookmarklet

1. Open your browser's bookmarks manager.
2. Create a new bookmark.
3. Give it a name, such as **Export Walmart List**.
4. Set its URL/location to the contents of `export_walmart_list_bookmarklet-min.js`.
   - The bookmarklet URL must begin with `javascript:`.
   - A normal `.js` source file cannot be selected as the bookmark's URL.
5. Save the bookmark.

Keep the readable `.js` file in this repository as the source of truth. The
bookmark itself contains the one-line bookmarklet version of that source.

## Use it

1. Sign in to Walmart.
2. Open the list you want to export.
3. Make sure you are on **page 1** of the list.
4. Click the **Export Walmart List** bookmark.
5. Wait while the bookmarklet visits each page.
6. A `.tsv` file will download when the export completes.

The TSV can be opened in Excel, Google Sheets, or another spreadsheet program.
It can also be imported into most data tools that support tab-separated files.

## Notes and limitations

- The exporter reads information displayed in Walmart's list page. It does not
  add items to the cart, change quantities, or modify the list.
- The exporter expects Walmart's current list-page markup, including product
  cards using `li.list-tile` and pagination links labelled `Go to Page N`.
  Walmart can change its site and break the exporter.
- A price is reported as `PRICE NOT FOUND` when the list card does not expose a
  matching “Item price is $...” line.
- A stock status is reported as `STATUS NOT FOUND` when the card does not show
  either an out-of-stock message or an “Add to cart” control. Unknown stock
  status is not treated as an error.
- Walmart Cash is reported only when a visible “Get $... Walmart Cash” offer is
  present. A visible “Must buy N” requirement is included with the offer.
- The exporter checks that the number of unique products collected matches the
  total item count shown by Walmart before downloading the file.
- The download is generated locally in the browser. No list data is sent to an
  external service by this bookmarklet.

## Troubleshooting

### “Please start on page 1”

Return to page 1 of the Walmart list and run the bookmarklet again.

### “Couldn't find the link to page N” or “Page N didn't load”

Walmart may have changed its pagination or may not have finished rendering.
Reload the list, return to page 1, and try again.

### The download does not start

Check whether the browser blocked the download. Allow downloads from
`walmart.com` and run the bookmarklet again.

### The exporter reports missing prices or stock statuses

Those fields are read from the visible product card. If Walmart does not expose
the relevant text in the card, the exporter leaves the field as unknown rather
than guessing.

## Development

Edit `export_walmart_list_bookmarklet.js`, then rebuild
`export_walmart_list_bookmarklet-min.js` from it:

    python bookmarklet/build_min.py

and paste the new contents into the bookmark's URL. The `.js` file is intentionally formatted for readability and review;
it is not itself the bookmarklet URL.
