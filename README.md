# PriceScope

PriceScope compares shopping listings across 18 markets and converts prices into your home currency. Search for a product such as an iPhone 17 256GB to see how the offers it finds in India, the US, and other markets compare.

## What you can do

- Search by product name, model, and storage or size.
- See the lowest matching offer found in each selected market, with a link to the listing.
- Compare foreign offers with a home-market price when one is available.
- In the browser, enter an assumed US sales tax, see an estimated duty for purchases brought home to India, and optionally check price and stock information on retailer pages.

## Try it

Use Python 3.10 or later. In the project folder, copy `.env.example` to `.env` and add your SerpApi key as `SERPAPI_KEY`. Then start the browser version:

```powershell
python web_app.py
```

Or run a comparison in the terminal:

```powershell
python cli.py "iPhone 17 256GB" --home IN --countries IN,US
```

The terminal prints the comparison and saves a Markdown report in the `reports/` folder.

## Reading the results

If an offer is ₹10,000 cheaper than the home-market listing, you have ₹10,000 of room for extra costs before the two prices break even. Shipping, taxes, duty, payment fees, and warranty coverage can affect the final decision. Results depend on the listings available at the time of the search.

Shopping results are supplied by [SerpApi](https://serpapi.com/). Exchange rates are supplied by [ExchangeRate-API](https://www.exchangerate-api.com/).
