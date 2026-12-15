"""
Checks every company configured in monitor.py and tries CANDIDATES to discover new ones.

For each company it prints: status, total postings, postings in India, and India postings whose
title fits your profile ("fit"). Companies with fit=0 for weeks are safe to remove.
    python check_slugs.py
Run it locally or from the "Check Job Slugs" workflow. Never touches Telegram or seen_jobs.json.
"""
import os
from concurrent.futures import ThreadPoolExecutor

import monitor as m

# Slug guesses to try on Greenhouse, Lever, Ashby and SmartRecruiters (lowercase, no spaces).
# A hit with india > 0 can be copied into the matching dictionary in monitor.py.
CANDIDATES = [
    "postman", "browserstack", "chargebee", "razorpay", "juspay", "zepto", "zomato", "dream11",
    "sharechat", "rippling", "atlassian", "flipkart", "myntra", "zerodha", "upstox", "slice",
    "jupiter", "navi", "smallcase", "innovaccer", "icertis", "sprinklr", "clevertap", "moengage",
    "darwinbox", "leadsquared", "hasura", "appsmith", "setu", "cashfree", "pinelabs", "confluent",
    "cohesity", "nutanix", "thoughtspot", "uniphore", "gupshup", "acko", "spinny", "urbancompany",
]

FETCHERS = {"greenhouse": m.fetch_greenhouse, "lever": m.fetch_lever,
            "ashby": m.fetch_ashby, "smartrecruiters": m.fetch_smartrecruiters}


def check(platform: str, slug: str) -> dict:
    res = {"platform": platform, "slug": slug, "status": "ERROR", "total": 0, "india": 0, "fit": 0}
    try:
        jobs = FETCHERS[platform](slug, slug)
    except Exception as e:
        code = getattr(getattr(e, "response", None), "status_code", None)
        res["status"] = f"HTTP {code}" if code else f"ERROR {type(e).__name__}"
        return res
    india = [j for j in jobs if m.in_india(j)]
    res.update(status="OK" if jobs else "EMPTY", total=len(jobs), india=len(india),
               fit=sum(1 for j in india if m.classify_title(j["title"])))
    return res


def check_workday(cfg) -> dict:
    """India filter + first page only (a full read is slow and Workday rate-limits)."""
    name, host, tenant, site = cfg
    res = {"platform": "workday", "slug": name, "status": "ERROR", "total": 0, "india": 0, "fit": 0}
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    try:
        facets = m.workday_india_facets(url)
        data = m.workday_post(url, {"appliedFacets": facets, "limit": 20, "offset": 0,
                                    "searchText": "" if facets else "India"})
    except Exception as e:
        code = getattr(getattr(e, "response", None), "status_code", None)
        res["status"] = f"HTTP {code}" if code else f"ERROR {type(e).__name__}"
        return res
    titles = [j.get("title") or "" for j in data.get("jobPostings") or []]
    res.update(status="OK" if facets else "OK (text search)", total=data.get("total") or 0,
               india=data.get("total") or 0, fit=sum(1 for t in titles if m.classify_title(t)))
    return res


def line(r: dict) -> str:
    return (f"{r['platform']:<16} {r['slug']:<32} {r['status']:<17} "
            f"total={r['total']:<5} india={r['india']:<5} fit={r['fit']}")


def main():
    configured = ([("greenhouse", s) for s in m.GREENHOUSE] + [("lever", s) for s in m.LEVER]
                  + [("ashby", s) for s in m.ASHBY] + [("smartrecruiters", s) for s in m.SMARTRECRUITERS])
    with ThreadPoolExecutor(12) as ex:
        current = list(ex.map(lambda a: check(*a), configured))
    with ThreadPoolExecutor(3) as ex:  # Workday: gentle
        current += list(ex.map(check_workday, m.WORKDAY))
    out = ["== CONFIGURED COMPANIES (all should be OK; fit = India postings with a matching title,"
           " first page only for Workday) =="]
    out += [line(r) + ("" if r["status"].startswith("OK") else "   <-- CHECK THIS") for r in current]

    known = {slug.lower() for _, slug in configured}
    tries = [(p, c) for c in CANDIDATES if c.lower() not in known for p in FETCHERS]
    with ThreadPoolExecutor(12) as ex:
        found = [r for r in ex.map(lambda a: check(*a), tries) if r["status"] == "OK"]
    out.append("\n== DISCOVERED (candidates that answered; add the ones with india > 0) ==")
    out += [line(r) for r in sorted(found, key=lambda r: (-r["fit"], -r["india"]))] or ["(none)"]
    hit = {r["slug"] for r in found}
    missing = [c for c in CANDIDATES if c not in hit and c.lower() not in known]
    out.append("\nNo public board found for: " + (", ".join(missing) or "-"))
    out.append("(they use another platform, a different slug, or their own careers site)")

    text = "\n".join(out)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("```\n" + text + "\n```\n")


if __name__ == "__main__":
    main()
