(async () => {
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const clean = (text) => (text || "").replace(/\s+/g, " ").trim();

  const itemCards = () =>
    [...document.querySelectorAll("li[data-itemid]")];

  // Amazon loads a long list in batches as the page scrolls; "End of list" marks the last one.
  async function loadWholeList() {
    let lastCount = -1;
    let quietRounds = 0;

    for (let round = 0; round < 80; round++) {
      if (document.querySelector("#endOfListMarker")) {
        return true;
      }

      window.scrollTo(0, document.body.scrollHeight);
      await sleep(1200);

      const count = itemCards().length;

      if (count === lastCount) {
        quietRounds++;

        if (quietRounds >= 6) {
          return false;
        }
      } else {
        quietRounds = 0;
        lastCount = count;
      }
    }

    return false;
  }

  function asinOf(card) {
    const params = card.getAttribute("data-reposition-action-params") || "";
    const fromParams = params.match(/ASIN:([A-Z0-9]{10})/)?.[1];

    if (fromParams) {
      return fromParams;
    }

    const link = card.querySelector('a[href*="/dp/"]');
    return link?.href.match(/\/dp\/([A-Z0-9]{10})/)?.[1] || "";
  }

  function priceOf(card) {
    const value = Number(card.getAttribute("data-price"));

    if (Number.isFinite(value) && value > 0) {
      return `$${value.toFixed(2)}`;
    }

    const shown = card.querySelector('[id^="itemPrice_"] .a-offscreen');
    return clean(shown?.textContent) || "";
  }

  function itemOf(card) {
    const nameLink = card.querySelector('a[id^="itemName_"]');
    const name = clean(nameLink?.getAttribute("title") || nameLink?.textContent);
    const size = clean(card.querySelector('[id="twisterText"]')?.textContent);
    const delivery = clean(
      card.querySelector(".wl-grocery-item-delivery-message, .wl-item-delivery-badge")?.textContent
    );
    const couponLink = card.querySelector('[id^="coupon-message_"]');
    const coupon = clean(couponLink?.closest("div")?.textContent);
    const cardText = card.textContent.replace(/[ \t]+/g, " ");
    const availability =
      cardText.match(
        /(Currently unavailable[^\n]*|No longer available[^\n]*|Available from these sellers[^\n]*|cannot be shipped[^\n]*)/i
      )?.[1] || "";

    return {
      asin: asinOf(card),
      name,
      price: priceOf(card),
      size,
      delivery,
      coupon,
      availability: clean(availability),
    };
  }

  try {
    if (!/\/hz\/wishlist\/ls\//.test(location.pathname)) {
      throw new Error("Open your Amazon List (the Arbiter list) first.");
    }

    const complete = await loadWholeList();

    if (!complete) {
      throw new Error(
        "The list did not finish loading (no 'End of list'). Scroll to the bottom and try again."
      );
    }

    const items = new Map();

    for (const card of itemCards()) {
      const item = itemOf(card);

      if (item.asin && !items.has(item.asin)) {
        items.set(item.asin, item);
      }
    }

    if (!items.size) {
      throw new Error("Couldn't find any items on this page.");
    }

    const dash = (value) => value || "—";
    const rows = [
      ["ASIN", "Product Name", "Price", "Size", "Delivery", "Coupon", "Availability"],
      ...[...items.values()].map((item) => [
        item.asin,
        item.name,
        dash(item.price),
        dash(item.size),
        dash(item.delivery),
        dash(item.coupon),
        dash(item.availability),
      ]),
    ];

    const tsv = rows
      .map((row) =>
        row
          .map((value) => String(value).replace(/\t/g, " "))
          .join("\t")
      )
      .join("\r\n");

    const fileUrl = URL.createObjectURL(
      new Blob([tsv], {
        type: "text/tab-separated-values;charset=utf-8",
      })
    );

    const downloadLink = document.createElement("a");
    downloadLink.href = fileUrl;
    // Local date and time, e.g. Amazon-List-2026-12-12_06-05-41.tsv (no colons: Windows forbids them).
    const now = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const stamp =
      `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}` +
      `_${pad(now.getHours())}-${pad(now.getMinutes())}-${pad(now.getSeconds())}`;
    downloadLink.download = `Amazon-List-${stamp}.tsv`;

    document.body.appendChild(downloadLink);
    downloadLink.click();
    downloadLink.remove();

    setTimeout(() => URL.revokeObjectURL(fileUrl), 5000);

    const all = [...items.values()];
    const noPrice = all.filter((item) => !item.price).length;
    const withFee = all.filter((item) => /\$\s*\d+(\.\d{2})?\s*delivery/i.test(item.delivery)).length;
    const unavailable = all.filter((item) => item.availability).length;

    alert(
      `Exported ${items.size} items.\n` +
        `Prices missing: ${noPrice}\n` +
        `With a delivery charge: ${withFee}\n` +
        `Unavailable: ${unavailable}`
    );
  } catch (error) {
    alert(`Amazon export stopped: ${error.message}`);
  }
})();
