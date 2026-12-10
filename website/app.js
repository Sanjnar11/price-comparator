"use strict";

const $ = (id) => document.getElementById(id);
const defaults = ["IN", "US", "AE"];
let markets = {};
let active = null;
let selected = null;
let filter = "all";
let chartMode = "bars";
let browseQuery = "";

function validProduct(query) {
  const characters = Array.from(query.toLowerCase().replace(/[^\p{L}\p{N}]/gu, ""));
  return /\p{L}/u.test(query) && characters.length >= 2 && new Set(characters).size > 1;
}

function googleSearchUrl(query) {
  const url = new URL("https://www.google.com/search");
  url.searchParams.set("q", query);
  return url.href;
}

function offerGoogleSearch(query) {
  browseQuery = query;
  $("browse-description").textContent = `PriceScope found no comparable listings for “${query}”. Would you like to browse Google for it?`;
  $("browse-answer").value = "";
  $("browse-error").textContent = "";
  $("browse-dialog").showModal();
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function money(amount, currency) {
  return new Intl.NumberFormat(currency === "INR" ? "en-IN" : "en", {
    style: "currency", currency, currencyDisplay: "code", minimumFractionDigits: 2, maximumFractionDigits: 2,
  }).format(amount);
}

function boxes() { return [...$("markets").querySelectorAll("input")]; }
function checkedMarkets() { return boxes().filter((box) => box.checked).map((box) => box.value); }

function updateCount() {
  for (const box of boxes()) {
    box.disabled = box.value === $("home").value;
    if (box.disabled) box.checked = true;
  }
  $("market-count").textContent = `${checkedMarkets().length} selected`;
}

function choose(codes) {
  for (const box of boxes()) box.checked = codes.includes(box.value);
  updateCount();
}

function status(text, error = false) {
  $("status").textContent = text;
  $("status").classList.toggle("error", error);
}

function metric(label, value, caption, accent = false) {
  const card = element("article", undefined, "card metric");
  card.append(element("span", label, "label"), element("strong", value, accent ? "accent" : ""), element("p", caption, "subtle"));
  return card;
}

function empty(title, text) {
  $("empty-title").textContent = title;
  $("empty-copy").textContent = text;
  $("empty").hidden = false;
  $("table-wrap").hidden = true;
}

function showDetails(offer, currency) {
  const details = $("details");
  details.replaceChildren();
  if (!offer) {
    details.append(element("p", "Select a result to see the retailer and price breakdown.", "subtle"));
    return;
  }
  details.append(element("h3", `${markets[offer.country][0]} · ${offer.seller}`),
    element("p", money(offer.total, currency), "detail-price"),
    element("p", offer.title, "subtle"));
  const facts = element("dl");
  const rows = [
    ["Original listing", money(offer.amount, offer.currency)],
    ["Converted price", money(offer.price, currency)],
    ["Estimated duty", money(offer.total - offer.price, currency)],
  ];
  for (const [label, value] of rows) {
    const row = element("div");
    row.append(element("dt", label, "subtle"), element("dd", value));
    facts.append(row);
  }
  details.append(facts);
  if (offer.check) details.append(element("p", offer.check, "callout"));
  const link = element("a", "Open listing");
  link.href = offer.link;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  details.append(link);
}

function chartPart(className, width, left) {
  const bar = element("span", undefined, className);
  bar.style.width = `${width}%`;
  if (left !== undefined) bar.style.left = `${left}%`;
  return bar;
}

function chartDot(className, position) {
  const dot = element("span", undefined, `point ${className}`);
  dot.style.left = `clamp(6px, ${position}%, calc(100% - 6px))`;
  return dot;
}

function chartRow(offer, track, value) {
  const row = element("div", undefined, "chart-row");
  track.setAttribute("aria-hidden", "true");
  row.append(element("span", markets[offer.country][0]), element("strong", value), track);
  return row;
}

function showCharts(offers, local, currency) {
  $("charts").hidden = !offers.length;
  const scatter = chartMode === "dots";
  $("cost-bars").hidden = scatter;
  $("cost-duty").hidden = scatter;
  $("cost-dots").hidden = !scatter;
  const max = Math.max(1, ...offers.map((offer) => offer.total));
  $("cost").replaceChildren(...offers.map((offer) => {
    const track = element("div", undefined, scatter ? "track point-track" : "track");
    if (scatter) track.append(chartDot("listed", offer.total / max * 100));
    else track.append(chartPart("listed", offer.price / max * 100), chartPart("duty", (offer.total - offer.price) / max * 100));
    if (local) track.append(chartPart("marker", 0.4, Math.min(99.6, local.total / max * 100)));
    return chartRow(offer, track, money(offer.total, currency));
  }));
  const comparison = local && offers.length > 1 ? offers : [];
  const scale = Math.max(1, ...comparison.map((offer) => Math.abs(local.total - offer.total)));
  $("savings-chart").hidden = !comparison.length;
  $("savings").replaceChildren(...comparison.map((offer) => {
    const diff = local.total - offer.total;
    const width = Math.abs(diff) / scale * 50;
    const track = element("div", undefined, scatter ? "track split point-track" : "track split");
    const color = diff < 0 ? "loss" : diff > 0 ? "saving" : "baseline";
    if (scatter) track.append(chartDot(color, 50 + diff / scale * 50));
    else if (diff !== 0) track.append(chartPart(color, width, diff < 0 ? 50 - width : 50));
    return chartRow(offer, track, `${diff < 0 ? "−" : diff > 0 ? "+" : ""}${money(Math.abs(diff), currency)}`);
  }));
}

function render() {
  if (!active) return;
  const { result, offers } = active;
  const currency = markets[result.home][1];
  const local = offers.find((offer) => offer.country === result.home);
  const best = offers[0];
  const visible = offers.filter((offer) => filter !== "foreign" || offer.country !== result.home);
  if ($("sort").value === "market") visible.sort((a, b) => markets[a.country][0].localeCompare(markets[b.country][0]));
  if (!visible.some((offer) => offer.country === selected)) selected = visible[0]?.country ?? null;

  $("metrics").replaceChildren(
    metric("Lowest estimated total", best ? money(best.total, currency) : "—", best ? markets[best.country][0] : "No comparable listing", true),
    metric("Home price", local ? money(local.total, currency) : "—", markets[result.home][0]),
    metric("Estimated savings", local && best ? money(local.total - best.total, currency) : "—",
      local && best ? `Compared with buying in ${markets[result.home][0]}` : "Requires a home-market price"),
  );
  $("metrics").hidden = false;
  $("result-caption").textContent = `${result.product} · Listings in ${offers.length} of ${result.searched} markets`;
  $("rows").replaceChildren(...visible.map((offer) => {
    const row = element("tr", undefined, selected === offer.country ? "selected" : "");
    const market = element("td");
    const button = element("button", markets[offer.country][0], "row-button");
    button.type = "button";
    button.dataset.market = offer.country;
    button.setAttribute("aria-pressed", String(selected === offer.country));
    market.append(button);
    const price = element("td", undefined, "price");
    price.append(element("strong", money(offer.total, currency)));
    if (offer.country !== result.home) price.append(element("small", money(offer.amount, offer.currency)));
    row.append(market, element("td", offer.seller), price);
    return row;
  }));
  $("empty").hidden = Boolean(visible.length);
  $("table-wrap").hidden = !visible.length;
  if (!visible.length) empty(offers.length ? "No international listings" : "No comparable listings found",
    offers.length ? "Choose All listings to see the home result." : "Try the product’s full name or choose different markets.");
  $("missing-wrap").hidden = !result.missing.length;
  $("missing").replaceChildren(...result.missing.map(([code, reason]) => element("li", `${markets[code][0]} · ${reason}`)));
  $("download").hidden = false;
  showDetails(visible.find((offer) => offer.country === selected), currency);
  showCharts(offers, local, currency);
}

function resetView(title, text) {
  active = null;
  selected = null;
  for (const id of ["download", "metrics", "charts", "missing-wrap"]) $(id).hidden = true;
  $("result-caption").textContent = "";
  $("rows").replaceChildren();
  empty(title, text);
  showDetails(null);
}

$("search").addEventListener("submit", async (event) => {
  event.preventDefault();
  if ($("submit").disabled) return;
  const product = $("product").value.trim();
  $("search-alert").textContent = "";
  $("product").removeAttribute("aria-invalid");
  if (!validProduct(product)) {
    $("search-alert").textContent = "Enter a recognizable product name, such as Sony WH-1000XM5.";
    $("product").setAttribute("aria-invalid", "true");
    $("product").focus();
    return;
  }
  const home = $("home").value;
  const laptop = $("laptop").checked && home === "IN";
  const payload = { product, home, markets: checkedMarkets(), storage: $("storage").value.trim(),
    us_tax: $("tax").value, check_pages: $("check").checked };
  $("submit").disabled = true;
  $("submit").textContent = "Comparing…";
  resetView("Searching selected markets", "Offers will appear here when the comparison is ready.");
  status(`Searching ${payload.markets.length} markets…`);
  try {
    const response = await fetch("/api/compare", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "The comparison failed.");
    const offers = result.offers.map((offer) => ({
      ...offer, price: Number(offer.converted), total: Number(laptop ? offer.converted : offer.after_duty),
    })).sort((a, b) => a.total - b.total);
    active = {result, offers, report: result.report + (laptop ? "\n\nLaptop exemption applied on screen: no duty added." : "")};
    render();
    status(offers.length ? `Comparison complete. ${offers.length} markets have comparable listings.` : "");
    if (!offers.length) {
      const searchCompleted = result.missing.some(([, reason]) => /Google returned|unusually low/i.test(reason));
      $("search-alert").textContent = searchCompleted
        ? "No listings matched this search. Check the product name or browse Google."
        : "PriceScope could not complete the retailer lookup. Check the market messages below.";
      if (searchCompleted) offerGoogleSearch(result.product || product);
    }
  } catch (error) {
    resetView("Could not complete the comparison", "Check the message above and try again.");
    status(error instanceof TypeError ? "Could not reach PriceScope. Check that web_app.py is running." : error.message, true);
  } finally {
    $("submit").disabled = false;
    $("submit").textContent = "Compare prices";
  }
});

$("chart-mode").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-mode]");
  if (!button) return;
  chartMode = button.dataset.mode;
  for (const option of $("chart-mode").querySelectorAll("button")) {
    option.setAttribute("aria-pressed", String(option === button));
  }
  render();
});
$("product").addEventListener("input", () => {
  $("search-alert").textContent = "";
  $("product").removeAttribute("aria-invalid");
});
function browseOnGoogle() {
  window.open(googleSearchUrl(browseQuery), "_blank", "noopener,noreferrer");
  $("browse-dialog").close();
}

$("browse-yes").addEventListener("click", browseOnGoogle);
$("browse-cancel").addEventListener("click", () => $("browse-dialog").close());
$("browse-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const answer = $("browse-answer").value.trim().toLowerCase();
  if (answer === "no") {
    $("browse-dialog").close();
  } else if (answer === "yes" || !answer) {
    browseOnGoogle();
  } else {
    $("browse-error").textContent = "Type yes to search Google, or choose a button below.";
    $("browse-answer").focus();
  }
});

$("new").addEventListener("click", () => {
  $("search-card").scrollIntoView({block:"start"});
  $("product").focus({preventScroll:true});
  $("product").select();
});
$("home").addEventListener("change", updateCount);
$("markets").addEventListener("change", updateCount);
$("all").addEventListener("click", () => choose(Object.keys(markets)));
$("reset").addEventListener("click", () => choose(defaults));
$("sort").addEventListener("change", render);
$("filters").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-filter]");
  if (!button) return;
  filter = button.dataset.filter;
  for (const tab of $("filters").querySelectorAll("button")) tab.setAttribute("aria-pressed", String(tab === button));
  render();
});
$("rows").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-market]");
  if (!button) return;
  selected = button.dataset.market;
  render();
  $("rows").querySelector(`[data-market="${selected}"]`)?.focus({preventScroll:true});
});
$("download").addEventListener("click", () => {
  if (!active) return;
  const href = URL.createObjectURL(new Blob([active.report], {type:"text/markdown;charset=utf-8"}));
  Object.assign(element("a"), {href, download:"price-comparison.md"}).click();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
});

async function loadMarkets() {
  try {
    const response = await fetch("/api/markets");
    if (!response.ok) throw new Error();
    markets = await response.json();
    for (const [code, [name, currency]] of Object.entries(markets)) {
      $("home").add(new Option(`${name} (${currency})`, code));
      const label = element("label");
      label.append(Object.assign(element("input"), {type:"checkbox", value:code}), name);
      $("markets").append(label);
    }
    $("home").value = "IN";
    choose(defaults);
    $("submit").disabled = false;
  } catch {
    status("Could not load the markets. Refresh the page to try again.", true);
  }
}

loadMarkets();
