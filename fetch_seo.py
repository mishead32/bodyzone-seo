"""
Bodyzone weekly SEO data fetch.

Pulls last full week (Monday to Sunday) of data from
  - Google Search Console (clicks, impressions, position, top queries, top pages)
  - Google Analytics 4 (organic visits, lead events, top landing pages)
and appends it to a Google Sheet. Safe to re-run: a week that is already in a
tab is skipped, so nothing is written twice.

Settings come from environment variables (set in GitHub as secrets):
  GOOGLE_SERVICE_ACCOUNT_JSON  full contents of the robot's key file
  SHEET_ID                     id of the Google Sheet
  SC_SITE                      Search Console property, e.g. https://www.bodyzonegym.in/
  GA4_PROPERTY                 GA4 property id (digits only)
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
ORGANIC = "Organic Search"


def need(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Missing setting: {name}. Add it in GitHub, Settings, Secrets and variables, Actions.")
    return value


def week_window(today=None):
    """Last full Monday to Sunday, and the week before it."""
    today = today or date.today()
    last_sunday = today - timedelta(days=today.weekday() + 1)
    start = last_sunday - timedelta(days=6)
    prev_end = start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=6)
    return start, last_sunday, prev_start, prev_end


def call(session, method, url, **kwargs):
    resp = session.request(method, url, timeout=60, **kwargs)
    if resp.status_code >= 400:
        sys.exit(f"Google returned an error ({resp.status_code}) for {url}\n{resp.text[:800]}")
    return resp.json()


# ---------------------------------------------------------------- Search Console
def sc_query(session, site, start, end, dimensions=None, row_limit=250):
    url = ("https://www.googleapis.com/webmasters/v3/sites/"
           + quote(site, safe="") + "/searchAnalytics/query")
    body = {"startDate": str(start), "endDate": str(end), "rowLimit": row_limit}
    if dimensions:
        body["dimensions"] = dimensions
    return call(session, "POST", url, json=body).get("rows", [])


def sc_totals(session, site, start, end):
    rows = sc_query(session, site, start, end)
    if not rows:
        return {"clicks": 0, "impressions": 0, "ctr": 0, "position": 0}
    r = rows[0]
    return {"clicks": r["clicks"], "impressions": r["impressions"],
            "ctr": r["ctr"], "position": r["position"]}


def sc_compare(session, site, dim, start, end, prev_start, prev_end):
    now = sc_query(session, site, start, end, [dim])
    before = {r["keys"][0]: r for r in sc_query(session, site, prev_start, prev_end, [dim])}
    out = []
    for r in now:
        key = r["keys"][0]
        prev = before.get(key)
        prev_clicks = prev["clicks"] if prev else 0
        prev_pos = prev["position"] if prev else ""
        change = round(prev_pos - r["position"], 1) if prev else ""  # positive = moved up
        out.append([key, r["clicks"], r["impressions"], round(r["ctr"], 4),
                    round(r["position"], 1), prev_clicks,
                    round(prev_pos, 1) if prev else "", change])
    return out


# --------------------------------------------------------------------- GA4
def ga_report(session, prop, body):
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{prop}:runReport"
    return call(session, "POST", url, json=body).get("rows", [])


def ga_organic_traffic(session, prop, start, end):
    rows = ga_report(session, prop, {
        "dateRanges": [{"startDate": str(start), "endDate": str(end)}],
        "dimensions": [{"name": "sessionDefaultChannelGroup"}],
        "metrics": [{"name": "sessions"}, {"name": "totalUsers"}, {"name": "engagedSessions"}],
    })
    sessions = users = engaged = 0
    for r in rows:
        if r["dimensionValues"][0]["value"] == ORGANIC:
            m = r["metricValues"]
            sessions, users, engaged = int(m[0]["value"]), int(m[1]["value"]), int(m[2]["value"])
    return sessions, users, engaged


def ga_lead_events(session, prop, start, end):
    """Returns {event: (organic_count, all_count)}"""
    rows = ga_report(session, prop, {
        "dateRanges": [{"startDate": str(start), "endDate": str(end)}],
        "dimensions": [{"name": "eventName"}, {"name": "sessionDefaultChannelGroup"}],
        "metrics": [{"name": "eventCount"}],
        "dimensionFilter": {"filter": {"fieldName": "eventName",
                                       "inListFilter": {"values": LEAD_EVENTS}}},
        "limit": 1000,
    })
    result = {e: [0, 0] for e in LEAD_EVENTS}
    for r in rows:
        event = r["dimensionValues"][0]["value"]
        channel = r["dimensionValues"][1]["value"]
        count = int(r["metricValues"][0]["value"])
        result[event][1] += count
        if channel == ORGANIC:
            result[event][0] += count
    return result


def ga_landing_pages(session, prop, start, end):
    rows = ga_report(session, prop, {
        "dateRanges": [{"startDate": str(start), "endDate": str(end)}],
        "dimensions": [{"name": "landingPagePlusQueryString"}],
        "metrics": [{"name": "sessions"}, {"name": "engagedSessions"}, {"name": "keyEvents"}],
        "dimensionFilter": {"filter": {"fieldName": "sessionDefaultChannelGroup",
                                       "stringFilter": {"matchType": "EXACT", "value": ORGANIC}}},
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
        "limit": 100,
    })
    out = []
    for r in rows:
        m = r["metricValues"]
        out.append([r["dimensionValues"][0]["value"], int(m[0]["value"]),
                    int(m[1]["value"]), float(m[2]["value"])])
    return out


# ------------------------------------------------------------------- Sheets
class Sheet:
    def __init__(self, session, sheet_id):
        self.s = session
        self.id = sheet_id
        self.base = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}"
        meta = call(session, "GET", self.base + "?fields=sheets.properties.title")
        self.tabs = {t["properties"]["title"] for t in meta.get("sheets", [])}

    def ensure_tab(self, title, header):
        if title in self.tabs:
            return
        call(self.s, "POST", self.base + ":batchUpdate",
             json={"requests": [{"addSheet": {"properties": {"title": title}}}]})
        self.tabs.add(title)
        self.append(title, [header])

    def week_done(self, title, week_start):
        data = call(self.s, "GET", f"{self.base}/values/{quote(title)}!A:A")
        return str(week_start) in [v[0] for v in data.get("values", []) if v]

    def append(self, title, rows):
        if not rows:
            return
        call(self.s, "POST",
             f"{self.base}/values/{quote(title)}!A1:append?valueInputOption=USER_ENTERED&insertDataOption=INSERT_ROWS",
             json={"values": rows})


def main():
    sheet_id = need("SHEET_ID")
    site = need("SC_SITE")
    prop = need("GA4_PROPERTY")

    raw_key = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw_key:
        # Key-file login (only if your organisation allows key files)
        creds = service_account.Credentials.from_service_account_info(
            json.loads(raw_key), scopes=SCOPES)
    else:
        # Keyless login set up by the GitHub workflow (no key file needed)
        import google.auth
        creds, _ = google.auth.default(scopes=SCOPES)
    session = AuthorizedSession(creds)

    start, end, prev_start, prev_end = week_window()
    print(f"Week: {start} to {end}  (compared with {prev_start} to {prev_end})")
    wk = [str(start), str(end)]

    sheet = Sheet(session, sheet_id)

    # Weekly summary
    summary_header = ["week_start", "week_end", "sc_clicks", "sc_impressions", "sc_ctr",
                      "sc_avg_position", "organic_sessions", "organic_users",
                      "organic_engaged_sessions"]
    for e in LEAD_EVENTS:
        summary_header += [f"{e}_organic", f"{e}_all"]
    sheet.ensure_tab("Weekly_Summary", summary_header)
    if sheet.week_done("Weekly_Summary", start):
        print("Weekly_Summary already has this week, skipping.")
    else:
        sc = sc_totals(session, site, start, end)
        sessions, users, engaged = ga_organic_traffic(session, prop, start, end)
        leads = ga_lead_events(session, prop, start, end)
        row = wk + [sc["clicks"], sc["impressions"], round(sc["ctr"], 4),
                    round(sc["position"], 1), sessions, users, engaged]
        for e in LEAD_EVENTS:
            row += leads[e]
        sheet.append("Weekly_Summary", [row])
        print("Weekly_Summary written.")

    # Search Console queries and pages
    sc_header = ["week_start", "week_end", "item", "clicks", "impressions", "ctr",
                 "position", "prev_clicks", "prev_position", "position_change_up"]
    for tab, dim in (("SC_Queries", "query"), ("SC_Pages", "page")):
        sheet.ensure_tab(tab, sc_header)
        if sheet.week_done(tab, start):
            print(f"{tab} already has this week, skipping.")
            continue
        rows = [wk + r for r in sc_compare(session, site, dim, start, end, prev_start, prev_end)]
        sheet.append(tab, rows)
        print(f"{tab}: {len(rows)} rows written.")

    # GA4 landing pages
    ga_header = ["week_start", "week_end", "landing_page", "organic_sessions",
                 "engaged_sessions", "key_events"]
    sheet.ensure_tab("GA4_Landing", ga_header)
    if sheet.week_done("GA4_Landing", start):
        print("GA4_Landing already has this week, skipping.")
    else:
        rows = [wk + r for r in ga_landing_pages(session, prop, start, end)]
        sheet.append("GA4_Landing", rows)
        print(f"GA4_Landing: {len(rows)} rows written.")

    print("Done.")


if __name__ == "__main__":
    main()
