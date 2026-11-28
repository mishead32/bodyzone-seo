"""
Bodyzone SEO data job (daily rows, so the dashboard can show any From-To range).

Every run it
  1. downloads daily data from Google Search Console and Google Analytics 4
     (first run: last 180 days; later runs: last 10 days, because Google
     revises the most recent days),
  2. merges it into site/data.json (this file feeds the dashboard),
  3. mirrors the same rows into the Google Sheet (tabs Daily_Summary,
     Daily_Queries, Daily_Pages, Daily_Landing).

Settings (GitHub secrets):
  SHEET_ID      Google Sheet id (optional; skip to leave the sheet alone)
  SC_SITE       Search Console property, e.g. https://www.bodyzonegym.in/
  GA4_PROPERTY  GA4 property id (digits only)
Login: keyless (set up by the GitHub workflow), or GOOGLE_SERVICE_ACCOUNT_JSON.
"""
import json
import os
import sys
from datetime import date, timedelta
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

SCOPES = [
    "https://www.googleapis.com/auth/webmasters.readonly",
    "https://www.googleapis.com/auth/analytics.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]

LEAD_EVENTS = ["generate_lead", "form_start", "phone_calls", "contact_link_click"]
ENQUIRY_EVENTS = ["generate_lead", "phone_calls", "contact_link_click"]  # form_start is only a start
ORGANIC = "Organic Search"
BACKFILL_DAYS = int(os.environ.get("BACKFILL_DAYS", "180"))
REFRESH_DAYS = 10
OUT_DIR = os.environ.get("OUT_DIR", "site")


def need(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Missing setting: {name}. Add it in GitHub, Settings, Secrets and variables, Actions.")
    return value


def call(session, method, url, **kwargs):
    resp = session.request(method, url, timeout=120, **kwargs)
    if resp.status_code >= 400:
        sys.exit(f"Google returned an error ({resp.status_code}) for {url}\n{resp.text[:800]}")
    return resp.json()


def days_between(start, end):
    d = start
    while d <= end:
        yield d.isoformat()
        d += timedelta(days=1)


# ---------------------------------------------------------------- Search Console
def sc_rows(session, site, start, end, dims):
    url = ("https://www.googleapis.com/webmasters/v3/sites/"
           + quote(site, safe="") + "/searchAnalytics/query")
    out, start_row = [], 0
    while True:
        body = {"startDate": str(start), "endDate": str(end), "dimensions": dims,
                "rowLimit": 25000, "startRow": start_row}
        rows = call(session, "POST", url, json=body).get("rows", [])
        out.extend(rows)
        if len(rows) < 25000:
            return out
        start_row += 25000


# --------------------------------------------------------------------- GA4
def ga_rows(session, prop, body):
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{prop}:runReport"
    out, offset = [], 0
    while True:
        data = call(session, "POST", url, json={**body, "limit": 100000, "offset": offset})
        rows = data.get("rows", [])
        out.extend(rows)
        offset += len(rows)
        if not rows or offset >= int(data.get("rowCount", 0)):
            return out


def ga_date(v):  # 20261116 -> 2026-11-16
    return f"{v[0:4]}-{v[4:6]}-{v[6:8]}"


def organic_filter():
    return {"filter": {"fieldName": "sessionDefaultChannelGroup",
                       "stringFilter": {"matchType": "EXACT", "value": ORGANIC}}}


def fetch_window(session, site, prop, start, end):
    rng = [{"startDate": str(start), "endDate": str(end)}]

    # Search Console
    sc_day = {r["keys"][0]: r for r in sc_rows(session, site, start, end, ["date"])}
    queries = [[r["keys"][0], r["keys"][1], int(r["clicks"]), int(r["impressions"]),
                round(r["position"], 1)] for r in sc_rows(session, site, start, end, ["date", "query"])]
    pages = [[r["keys"][0], r["keys"][1], int(r["clicks"]), int(r["impressions"]),
              round(r["position"], 1)] for r in sc_rows(session, site, start, end, ["date", "page"])]

    # GA4 sessions by channel
    organic, total = {}, {}
    for r in ga_rows(session, prop, {
            "dateRanges": rng,
            "dimensions": [{"name": "date"}, {"name": "sessionDefaultChannelGroup"}],
            "metrics": [{"name": "sessions"}, {"name": "totalUsers"}, {"name": "engagedSessions"}]}):
        d = ga_date(r["dimensionValues"][0]["value"])
        ch = r["dimensionValues"][1]["value"]
        m = [int(x["value"]) for x in r["metricValues"]]
        total[d] = total.get(d, 0) + m[0]
        if ch == ORGANIC:
            organic[d] = m

    # GA4 lead events by channel
    ev_org, ev_all = {}, {}
    for r in ga_rows(session, prop, {
            "dateRanges": rng,
            "dimensions": [{"name": "date"}, {"name": "eventName"},
                           {"name": "sessionDefaultChannelGroup"}],
            "metrics": [{"name": "eventCount"}],
            "dimensionFilter": {"filter": {"fieldName": "eventName",
                                           "inListFilter": {"values": LEAD_EVENTS}}}}):
        d = ga_date(r["dimensionValues"][0]["value"])
        ev = r["dimensionValues"][1]["value"]
        ch = r["dimensionValues"][2]["value"]
        n = int(r["metricValues"][0]["value"])
        ev_all.setdefault(d, {}).setdefault(ev, 0)
        ev_all[d][ev] += n
        if ch == ORGANIC:
            ev_org.setdefault(d, {}).setdefault(ev, 0)
            ev_org[d][ev] += n

    # GA4 landing pages (organic): sessions, and enquiries per landing page
    land = {}
    for r in ga_rows(session, prop, {
            "dateRanges": rng,
            "dimensions": [{"name": "date"}, {"name": "landingPagePlusQueryString"}],
            "metrics": [{"name": "sessions"}, {"name": "engagedSessions"}],
            "dimensionFilter": organic_filter()}):
        d = ga_date(r["dimensionValues"][0]["value"])
        p = r["dimensionValues"][1]["value"]
        land[(d, p)] = [int(r["metricValues"][0]["value"]), int(r["metricValues"][1]["value"]), 0]
    for r in ga_rows(session, prop, {
            "dateRanges": rng,
            "dimensions": [{"name": "date"}, {"name": "landingPagePlusQueryString"}],
            "metrics": [{"name": "eventCount"}],
            "dimensionFilter": {"andGroup": {"expressions": [
                organic_filter(),
                {"filter": {"fieldName": "eventName",
                            "inListFilter": {"values": ENQUIRY_EVENTS}}}]}}}):
        d = ga_date(r["dimensionValues"][0]["value"])
        p = r["dimensionValues"][1]["value"]
        row = land.setdefault((d, p), [0, 0, 0])
        row[2] += int(r["metricValues"][0]["value"])
    landing = [[d, p] + v for (d, p), v in sorted(land.items())]

    # one summary row per day
    summary = []
    for d in days_between(start, end):
        sc = sc_day.get(d)
        o = organic.get(d, [0, 0, 0])
        summary.append({
            "date": d,
            "clicks": int(sc["clicks"]) if sc else None,
            "impressions": int(sc["impressions"]) if sc else None,
            "position": round(sc["position"], 1) if sc else None,
            "sessions": o[0], "users": o[1], "engaged": o[2],
            "all_sessions": total.get(d, 0),
            "leads_organic": {e: ev_org.get(d, {}).get(e, 0) for e in LEAD_EVENTS},
            "leads_all": {e: ev_all.get(d, {}).get(e, 0) for e in LEAD_EVENTS},
        })
    return summary, queries, pages, landing


# ------------------------------------------------------------------- merge
def merge(old, new_rows, first, last, date_index=0, is_dict=False):
    """Drop old rows whose date is inside [first, last], then add the fresh rows."""
    def day(r):
        return r["date"] if is_dict else r[date_index]
    kept = [r for r in old if not (first <= day(r) <= last)]
    return sorted(kept + new_rows, key=lambda r: (day(r), "" if is_dict else str(r[1])))


def load_store(path):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except ValueError:
            print("Existing data.json could not be read, starting fresh.")
    return {"summary": [], "queries": [], "pages": [], "landing": []}


# ------------------------------------------------------------------- Sheets
class Sheet:
    def __init__(self, session, sheet_id):
        self.s = session
        self.base = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}"
        meta = call(session, "GET", self.base + "?fields=sheets.properties.title")
        self.tabs = {t["properties"]["title"] for t in meta.get("sheets", [])}

    def rewrite(self, title, header, rows, chunk=5000):
        if title not in self.tabs:
            call(self.s, "POST", self.base + ":batchUpdate",
                 json={"requests": [{"addSheet": {"properties": {"title": title}}}]})
            self.tabs.add(title)
        call(self.s, "POST", f"{self.base}/values/{quote(title)}:clear", json={})
        data = [header] + rows
        for i in range(0, len(data), chunk):
            call(self.s, "POST",
                 f"{self.base}/values/{quote(title)}!A1:append?valueInputOption=USER_ENTERED&insertDataOption=INSERT_ROWS",
                 json={"values": data[i:i + chunk]})


def mirror_to_sheet(session, sheet_id, store):
    sheet = Sheet(session, sheet_id)
    head = ["date", "sc_clicks", "sc_impressions", "sc_avg_position", "organic_sessions",
            "organic_users", "organic_engaged_sessions", "all_sessions"]
    for e in LEAD_EVENTS:
        head += [f"{e}_organic", f"{e}_all"]
    rows = []
    for s in store["summary"]:
        r = [s["date"], s["clicks"], s["impressions"], s["position"], s["sessions"],
             s["users"], s["engaged"], s["all_sessions"]]
        for e in LEAD_EVENTS:
            r += [s["leads_organic"].get(e, 0), s["leads_all"].get(e, 0)]
        rows.append(["" if v is None else v for v in r])
    sheet.rewrite("Daily_Summary", head, rows)
    sheet.rewrite("Daily_Queries", ["date", "query", "clicks", "impressions", "position"], store["queries"])
    sheet.rewrite("Daily_Pages", ["date", "page", "clicks", "impressions", "position"], store["pages"])
    sheet.rewrite("Daily_Landing", ["date", "landing_page", "organic_sessions",
                                    "engaged_sessions", "enquiries"], store["landing"])


def main():
    site = need("SC_SITE")
    prop = need("GA4_PROPERTY")
    sheet_id = os.environ.get("SHEET_ID", "").strip()

    raw_key = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw_key:
        creds = service_account.Credentials.from_service_account_info(
            json.loads(raw_key), scopes=SCOPES)
    else:
        import google.auth
        creds, _ = google.auth.default(scopes=SCOPES)
    session = AuthorizedSession(creds)

    path = os.path.join(OUT_DIR, "data.json")
    store = load_store(path)
    today = date.today()
    end = today - timedelta(days=1)
    days = REFRESH_DAYS if store["summary"] else BACKFILL_DAYS
    start = end - timedelta(days=days - 1)
    print(f"Fetching {start} to {end} ({days} days)")

    summary, queries, pages, landing = fetch_window(session, site, prop, start, end)
    first, last = start.isoformat(), end.isoformat()
    store["summary"] = merge(store["summary"], summary, first, last, is_dict=True)
    store["queries"] = merge(store["queries"], queries, first, last)
    store["pages"] = merge(store["pages"], pages, first, last)
    store["landing"] = merge(store["landing"], landing, first, last)

    sc_dates = [s["date"] for s in store["summary"] if s["clicks"] is not None]
    store["sc_through"] = max(sc_dates) if sc_dates else None
    store["site"] = site
    store["updated"] = today.isoformat()

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(store, f, separators=(",", ":"), ensure_ascii=False)
    print(f"Saved {path}: {len(store['summary'])} days, {len(store['queries'])} query rows, "
          f"{len(store['pages'])} page rows, {len(store['landing'])} landing rows.")

    if sheet_id:
        mirror_to_sheet(session, sheet_id, store)
        print("Google Sheet updated.")
    print("Done.")


if __name__ == "__main__":
    main()
