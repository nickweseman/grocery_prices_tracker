// Review page: running totals of approved items per store, and click-to-sort columns.
(function () {
  const table = document.getElementById("review-table");
  const totals = document.getElementById("totals");
  if (!table || !totals) return;
  const tbody = table.tBodies[0];
  const mins = { amazon: parseFloat(totals.dataset.minAmazon), walmart: parseFloat(totals.dataset.minWalmart) };

  // The row's Buy select: each option carries its store and one unit's cart price.
  function rowChoice(tr) {
    const sel = tr.querySelector("select.choice");
    return sel && sel.selectedOptions.length ? sel.selectedOptions[0] : null;
  }

  function updateTotals() {
    const sum = { amazon: 0, walmart: 0 };
    for (const tr of tbody.rows) {
      const box = tr.querySelector("input[name='approve']");
      if (!box || !box.checked) continue;
      const choice = rowChoice(tr);
      if (!choice) continue;
      const store = choice.dataset.store;
      const price = parseFloat(choice.dataset.price);
      const qty = parseInt(tr.querySelector("input.qty").value, 10) || 0;
      if (!isNaN(price)) sum[store] += price * qty;
    }
    for (const store of ["amazon", "walmart"]) {
      document.getElementById("total-" + store).textContent = "$" + sum[store].toFixed(2);
      const bar = document.getElementById("bar-" + store);
      const share = mins[store] > 0 ? Math.min(1, sum[store] / mins[store]) : 1;
      bar.firstElementChild.style.width = (share * 100).toFixed(1) + "%";
      bar.classList.toggle("met", sum[store] >= mins[store]);
    }
  }

  function sortValue(tr, key) {
    if (key === "approve") {
      const box = tr.querySelector("input[name='approve']");
      return box && box.checked ? 0 : 1;
    }
    if (key === "qty") return parseInt(tr.querySelector("input.qty").value, 10) || 0;
    const v = tr.dataset["k" + key.charAt(0).toUpperCase() + key.slice(1)];
    if (v === undefined || v === "") return null;
    const n = Number(v);
    return isNaN(n) ? v : n;
  }

  let current = { key: null, dir: 1 };
  table.querySelectorAll("th[data-sort]").forEach((th) => {
    th.addEventListener("click", () => {
      const key = th.dataset.sort;
      // Edge sorts largest first on the first click; everything else smallest / A-Z first.
      const firstDir = key === "edge" ? -1 : 1;
      current = { key, dir: current.key === key ? -current.dir : firstDir };
      const rows = Array.from(tbody.rows);
      rows.sort((a, b) => {
        const x = sortValue(a, key), y = sortValue(b, key);
        if (x === null && y === null) return sortValue(a, "default") - sortValue(b, "default");
        if (x === null) return 1; // blanks last either way
        if (y === null) return -1;
        const c = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y));
        return c * current.dir || sortValue(a, "default") - sortValue(b, "default");
      });
      rows.forEach((r) => tbody.appendChild(r));
      table.querySelectorAll("th").forEach((h) => h.classList.remove("sorted-asc", "sorted-desc"));
      th.classList.add(current.dir === 1 ? "sorted-asc" : "sorted-desc");
    });
  });

  // Switching to another size puts that option's usual quantity in the Qty box.
  table.addEventListener("change", (e) => {
    if (e.target.matches("select.choice")) {
      const qty = e.target.closest("tr").querySelector("input.qty");
      if (qty) qty.value = e.target.selectedOptions[0].dataset.qty || 1;
    }
    updateTotals();
  });
  table.addEventListener("input", updateTotals);
  updateTotals();
})();
