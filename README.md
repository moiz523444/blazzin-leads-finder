# Blazzin Leads Finder

Finds local businesses in the **US, UK, Canada, UAE and Qatar** that show real evidence of needing
web / digital services, with their verified phone number, and writes an outreach pitch for each.

## Where leads come from

**Verified Local Businesses** (default channel, [harvester/local_business.py](harvester/local_business.py)):

1. Picks states / provinces / emirates from [harvester/regions.py](harvester/regions.py) - every state of all
   5 countries. "Rotate" mode picks different ones every scan; you can also pick one state.
2. Pulls business listings for the chosen niche from map data:
   - **TomTom Search API** when `TOMTOM_API_KEY` is set (free, recommended), otherwise
   - **OpenStreetMap Overpass** (free, no key, but the public servers are slow and often busy).
3. Keeps only independent businesses (chains removed) with a phone number that is valid for that country.
   WhatsApp is only filled when the number is a confirmed mobile or the business published a wa.me link.
4. Keeps a business only if there is evidence it needs you:
   - **No website**: none on its listing and no live website for its name (checked after confirming our own
     internet connection works), or only a Facebook/Instagram page; or
   - **Website problems actually observed**: broken/down, no HTTPS, invalid SSL, not mobile-friendly,
     outdated WordPress/jQuery, old copyright year, poor Google PageSpeed mobile score (with `PAGESPEED_API_KEY`).
5. Emails come only from the business's own listing or website.

The older search-engine channels (website revamp, e-commerce, zero-website, app store, social) are still
available as checkboxes; their fake App Store "fallbacks" and invented pain points have been removed.

## Setup

```powershell
pip install -r requirements.txt
copy .env.example .env   # then paste your free keys into .env
python -m uvicorn app:app --host 127.0.0.1 --port 8000 --reload
```

Open http://127.0.0.1:8000

### Free keys (optional but strongly recommended)

| Key | Where | Free limit |
|---|---|---|
| `TOMTOM_API_KEY` | https://developer.tomtom.com - sign up, Dashboard -> Keys | 2,500 Search requests/month, no card |
| `PAGESPEED_API_KEY` | Google Cloud console -> enable "PageSpeed Insights API" -> Credentials -> API key | 25,000/day |
| `USPTO_API_KEY` | https://account.uspto.gov/api-manager/ | 60 trademark lookups/minute (30/minute without a key) |
| `TINYFISH_API_KEY` | https://tinyfish.ai | Web search for the search-based sources and for finding a map business's real website before calling it "no website" (DuckDuckGo now blocks automated searches). Daily free allowance; falls back to DuckDuckGo when used up |

A scan uses about 2 TomTom requests per city searched (roughly 10-20 per scan).

## Scans

A scan runs in the background ([scan_jobs.py](scan_jobs.py)) until the **target number of new leads** is
reached: each round searches ~10 new cities, every verified lead is saved immediately, and the dashboard shows
`found / target`, an estimated time remaining (from the live rate) and a Stop button. Safety limits: 25 minutes,
12 rounds, or 3 rounds in a row with nothing new (the niche/area is used up).

## Trademark leads (USPTO)

The **📜 Fetch Trademark Leads** button ([trademark_jobs.py](trademark_jobs.py), [harvester/trademark.py](harvester/trademark.py))
reads brand-new USPTO trademark applications, newest first, and keeps the ones filed **without an attorney**
("Attorney of Record - None"). Each lead carries the owner's name, address, the phone and e-mail from the public
record, the mark, the goods/services and a link to the USPTO case. Leads are saved with source `trademark`, so
the dashboard filter, CSV export and call-time features work as for map leads. The map scan is untouched.

- Speed: 30 records/minute without a key (faster gets HTTP 403), 60/minute with `USPTO_API_KEY`.
- About 1 in 10 new applications is a US pro-se filing, so 100 leads take roughly 1,000 records (~35 min without a key).
- Serial numbers already read are stored in the `tm_checked` table and never fetched twice.
- Outreach: the records are public, but say you are not affiliated with the USPTO, honour opt-out requests
  (CAN-SPAM) and don't auto-dial or text mobile numbers without consent (TCPA).

## Website Emergency leads

The **🚨 Find Broken Websites** button ([emergency_jobs.py](emergency_jobs.py), [harvester/site_health.py](harvester/site_health.py))
re-checks the websites of saved map-scan businesses (not trademark filers) and keeps the ones broken **right now**:
expired / wrong / self-signed SSL certificate, no working HTTPS, server error, homepage 404, database or PHP error,
hosting suspended, placeholder page, hacked (spam injected), Google `business.site` page switched off, or the domain gone.
Results go to the `site_health` table; **Emergency Leads CSV** has the evidence, the call window and an opening line.

- **HOT** = site still online but broken (the business pays for hosting, so it is alive). **VERIFY** = domain gone,
  site down or taken over - also happens when a business closed, so confirm it is open before pitching.
- Every problem is seen twice, 15 s apart; server errors and outages a third time 2 min later. Server errors and 404s
  must also show for a client with a real browser fingerprint (Cloudflare answers some checkers with 520s).
- Bot-challenge pages, firewall 4xx answers, parked domains and .gov/.edu sites are never reported.
- A website checked in the last 7 days is not checked again.

## Best time to call

Every lead stores the business's **time zone** and, when TomTom lists them, its **opening hours**. Each lead
card shows the business's local time and `🟢 Open now`, `🔴 Closed · opens 9:00 AM = 7:00 PM your time`, or
`🟡 Usually open` (no hours listed: Mon-Fri 9-5 assumed). The **📞 filter** shows only businesses you can call
right now, open ones first. Leads saved before this feature: run `python backfill_hours.py` once
(one TomTom request per lead).

## Data

Leads are stored in `leads.db` (SQLite, git-ignored). Scans add new leads and skip ones already saved,
so contacted status is kept. **Export Last Scan** downloads only the new leads from the most recent scan;
**All** downloads everything. "Clear" in the dashboard deletes everything.

## Troubleshooting

- **Few or no leads without a TomTom key**: the free OpenStreetMap servers were too busy - scan again or add the key.
- **Random "connection failed" errors**: if your internet's DNS is unreliable, set Windows DNS to `1.1.1.1` / `8.8.8.8`.
- Cold outreach in the UK/EU (PECR/GDPR), Canada (CASL) and UAE has rules - include an opt-out in your messages.
