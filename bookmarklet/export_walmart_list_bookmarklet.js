(async () => {
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const getCurrentPage = () =>
    Number(
      document.querySelector('a[aria-current="page"]')?.textContent.trim()
    ) || 1;

  function getItemsOnCurrentPage() {
    const found = new Map();
    const productLinks = document.querySelectorAll('a[href*="/ip/"]');

    for (const link of productLinks) {
      const productId = new URL(link.href).pathname.match(/\/(\d+)\/?$/)?.[1];

      if (!productId) {
        continue;
      }

      const card = link.closest("li.list-tile");

      if (!card) {
        continue;
      }

      const cardText = card.innerText;
      const lines = cardText
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean);

      const productName = lines.find(
        (line) =>
          line.length > 10 &&
          !/^(Aisle|Multipack Quantity|Out of stock|Item price|Get \$|Manufacturer offer|Remove|Need:|Add to cart|Replace|Rollback|Now \$|\$)/i.test(
            line
          )
      );

      if (!productName) {
        continue;
      }

      const itemPriceLine = lines.find((line) =>
        /^Item price is/i.test(line)
      );

      // "Item price is" is the total for the list's Need quantity, so divide by it to get
      // the price of one. The quantity comes from the Need button: "need 2 of <product>".
      const needLabel = [...card.querySelectorAll("[aria-label]")]
        .map((el) => el.getAttribute("aria-label"))
        .find((label) => /^need \d+ of /i.test(label));
      const needQuantity = Number(needLabel?.match(/^need (\d+) of /i)?.[1]) || 1;

      const linePrice = itemPriceLine?.match(/\$\s?([\d,]+(?:\.\d{2})?)/)?.[1];
      const price = linePrice
        ? `$${(Number(linePrice.replace(/,/g, "")) / needQuantity).toFixed(2)}`
        : "PRICE NOT FOUND";

      const normalizedCardText = cardText.toLowerCase();
      let stockStatus = "STATUS NOT FOUND";

      if (
        /out of stock|currently unavailable/.test(normalizedCardText)
      ) {
        stockStatus = "Out of stock";
      } else if (/add to cart/.test(normalizedCardText)) {
        stockStatus = "In Stock";
      }

      const walmartCashMatch = cardText.match(
        /Get\s*\$([\d,.]+)\s*Walmart Cash/i
      );

      let walmartCash = walmartCashMatch
        ? `$${walmartCashMatch[1]}`
        : "—";

      const purchaseRequirement = cardText.match(/Must buy\s+\d+/i);

      if (walmartCashMatch && purchaseRequirement) {
        walmartCash += ` (${purchaseRequirement[0]})`;
      }

      found.set(productId, {
        name: productName,
        price,
        stockStatus,
        walmartCash,
      });
    }

    return found;
  }

  try {
    if (getCurrentPage() !== 1) {
      throw new Error("Please start on page 1 of your Walmart list.");
    }

    const totalItems = Number(
      document.body.innerText.match(/All items \((\d+)\)/)?.[1]
    );

    if (!totalItems) {
      throw new Error("Open your Walmart list first.");
    }

    const firstPageItems = getItemsOnCurrentPage();

    if (!firstPageItems.size) {
      throw new Error("Couldn't find product cards on this page.");
    }

    const totalPages = Math.ceil(totalItems / firstPageItems.size);
    const allItems = new Map(firstPageItems);

    for (let page = 2; page <= totalPages; page++) {
      let pageLink = document.querySelector(
        `a[aria-label="Go to Page ${page}"]`
      );

      if (!pageLink) {
        pageLink = [...document.querySelectorAll("a")].find((link) => {
          try {
            return (
              new URL(link.href).searchParams.get("page") === String(page)
            );
          } catch {
            return false;
          }
        });
      }

      if (!pageLink) {
        throw new Error(`Couldn't find the link to page ${page}.`);
      }

      pageLink.click();

      for (let attempt = 0; attempt < 80; attempt++) {
        if (getCurrentPage() === page) {
          break;
        }

        await sleep(250);
      }

      if (getCurrentPage() !== page) {
        throw new Error(`Page ${page} didn't load.`);
      }

      // Give the product cards a moment to finish rendering.
      await sleep(700);

      for (const [productId, item] of getItemsOnCurrentPage()) {
        allItems.set(productId, item);
      }
    }

    if (allItems.size !== totalItems) {
      throw new Error(
        `Expected ${totalItems} items but collected ${allItems.size}.`
      );
    }

    const rows = [
      [
        "Walmart ID",
        "Product Name",
        "Price",
        "Stock Status",
        "Walmart Cash",
      ],
      ...[...allItems].map(([productId, item]) => [
        productId,
        item.name,
        item.price,
        item.stockStatus,
        item.walmartCash,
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
    // Local date and time, e.g. Walmart-List-2026-12-07_18-32-05.tsv (no colons: Windows forbids them).
    const now = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const stamp =
      `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}` +
      `_${pad(now.getHours())}-${pad(now.getMinutes())}-${pad(now.getSeconds())}`;
    downloadLink.download = `Walmart-List-${stamp}.tsv`;

    document.body.appendChild(downloadLink);
    downloadLink.click();
    downloadLink.remove();

    setTimeout(() => URL.revokeObjectURL(fileUrl), 5000);

    const collectedItems = [...allItems.values()];
    const missingPrices = collectedItems.filter(
      (item) => item.price === "PRICE NOT FOUND"
    ).length;
    const missingStockStatuses = collectedItems.filter(
      (item) => item.stockStatus === "STATUS NOT FOUND"
    ).length;
    const walmartCashOffers = collectedItems.filter(
      (item) => item.walmartCash !== "—"
    ).length;

    alert(
      `Exported ${allItems.size} items.\n` +
        `Prices missing: ${missingPrices}\n` +
        `Stock statuses missing: ${missingStockStatuses}\n` +
        `Walmart Cash offers: ${walmartCashOffers}`
    );
  } catch (error) {
    alert(`Walmart export stopped: ${error.message}`);
  }
})();
