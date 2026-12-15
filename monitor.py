"""
Job Monitor: Go, Java and full-stack (React) roles in India, delivered to Telegram.

Every hour (GitHub Actions, see .github/workflows/job_monitor.yml) this script:
  1. lists open roles from company job boards (Greenhouse, Lever, Ashby, SmartRecruiters, Workday)
  2. keeps postings from the last few days whose title, location, experience and tech stack fit
     the PROFILE below
  3. sends each match to Telegram with an Apply button, strongest CV matches first
  4. records every posting it has handled in seen_jobs.json, so nothing is sent twice

Preview locally without Telegram (prints what matches today; sends nothing, saves nothing):
    python monitor.py --dry-run
    python monitor.py --dry-run --csv matches.csv
"""
import csv
import html
import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from datetime import date, datetime, timedelta, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:  # optional: keep the two Telegram values in a local .env file
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# =============================================================================================
# 1. PROFILE  (built from the CV: Go / Rust / Java + Spring Boot / React + TypeScript, ~2 years)
# =============================================================================================
MIN_YEARS = 1                    # skip jobs whose MAXIMUM required experience is below this
MAX_YEARS = 3                    # skip jobs whose MINIMUM required experience is above this ("4+ yrs")
ALLOW_UNKNOWN_EXPERIENCE = True  # still alert when a posting doesn't state years of experience
INCLUDE_SENIOR_TITLES = True     # "Senior Software Engineer" passes when its stated years fit MAX_YEARS
MAX_POSTING_AGE_DAYS = 3         # only postings published in the last N days (today counts as 0)
ALLOW_UNKNOWN_POST_DATE = False  # True: also keep postings whose board gives no publish date

# Role families, matched against the job TITLE in this order (first match = the alert's tag).
# needs_stack=True: the title names no language, so the DESCRIPTION must mention your stack
# (Go / Java / Spring / React / TypeScript / Node / Rust) or no language at all. A generic
# "Software Engineer" whose posting only asks for Python or C++ is skipped.
# Delete or comment out a line to stop receiving that family.
ROLE_FAMILIES = [
    # (tag,               title regex,                                                 needs_stack)
    ("Go",                r"\bgolang\b|\bgo\b(?![\s-]+(?:to|live)\b)",                  False),
    ("Java",              r"\bjava\b(?![\s-]*script)|spring[\s-]*boot|\bj2ee\b",         False),
    ("Rust",              r"\brust\b",                                                    False),
    ("React",             r"\breact(?:\.?js)?\b|\bmern\b",                                False),
    ("Full Stack",        r"full[\s-]?stack",                                             True),
    ("Backend",           r"back[\s-]?end",                                               True),
    ("Software Engineer", r"software\s+(?:engineer|developer|development\s+engineer)\b|\bsde\b|\bswe\b|"
                          r"member\s+of\s+technical\s+staff|\bmts\b|product\s+engineer\b|"
                          r"application\s+(?:developer|engineer)\b|"
                          r"^\s*(?:senior\s+|sr\.?\s+)?(?:engineer|developer)\b",          True),
    # Your CV is strong on Kubernetes, Argo CD, CI/CD and AWS, so platform roles are included.
    ("Platform / DevOps", r"platform\s+engineer|\bdevops\b|\bsre\b|site\s+reliability|"
                          r"infrastructure\s+engineer|cloud\s+engineer",                  False),
]

# Titles that are never a fit (other functions, other stacks, entry level).
EXCLUDE_TITLE = (
    r"\b(?:intern|internship|trainee|graduate|fresher|apprentice|junior|entry[\s-]level|new\s+grad|campus|"
    r"sales|pre[\s-]?sales|account\s+(?:executive|manager)|marketing|recruit\w*|talent|counsel|legal|"
    r"payroll|finance|accountant|business\s+(?:analyst|development|intelligence)|analyst|advocate|"
    r"evangelist|writer|designer|customer\s+success|solutions?\s+(?:architect|consultant|engineer)|"
    r"support|implementation|consultant|product\s+owner|program|project|scrum|"
    r"qa|sdet|quality|tests?|testing|automation|"
    r"data\s+(?:scientist|engineer|analyst)|machine\s+learning|ml|scientist|research\w*|"
    r"security\s+engineer|network\s+(?:infrastructure\s+)?engineer|hardware|firmware|embedded|silicon|"
    r"asic|fpga|verification|validation|rtl|ios|android|mobile|flutter|performance\s+engineer\w*|"
    r"system\s+software|gpu|kernel|drivers?|autosar|adas|automotive|semiconductor|(?<!site )reliability|"
    r"salesforce|sap|abap|servicenow|mainframe|cobol)\b"
)
# Titles well above ~2 years of experience. ("Senior" is decided by the experience filter.)
TOO_SENIOR_TITLE = (
    r"\b(?:principal|distinguished|director|vice\s+president|vp|head\s+of|fellow|chief|cto|"
    r"lead|leader|manager|architect|(?<!technical )staff)\b|"
    r"\b(?:engineer|developer|sde|swe|mts)\s*[-–]?\s*(?:iv|v|vi|4|5|6)\b(?!\s*(?:\+|-|–|to\b|years?|yrs?))"
)
SENIOR_TITLE = r"\b(?:senior|sr\.?)(?=\s|$)"

# A title naming another stack (and none of yours) is skipped, e.g. "Python Developer".
OTHER_STACK_TITLE = (
    r"\b(?:python|django|flask|fastapi|ruby|rails|php|laravel|scala|kotlin|swift|elixir|erlang|perl|"
    r"haskell|clojure|dart|angular(?:js)?|vue(?:\.?js)?|apex)\b|"
    r"(?<![\w.#+])(?:c\+\+|c#|\.net|dotnet|asp\.net|vb\.net)(?![\w+#])|"
    r"(?-i:(?<![\w+#.])C(?![\w+#.']))"          # "Backend Developer - C"
)
MY_STACK_TITLE = (
    r"\bgolang\b|\bgo\b(?![\s-]+(?:to|live)\b)|\bjava\b(?![\s-]*script)|spring|\breact|\bnode|"
    r"typescript|\brust\b|\bmern\b"
)

# India only. "Remote" alone is ignored (it is usually "Remote - US"); "Remote - India" matches.
LOCATIONS = (
    r"\b(?:india|bengaluru|bangalore|hyderabad|pune|gurugram|gurgaon|chennai|noida|mumbai|thane|"
    r"delhi|ncr|kolkata|ahmedabad|jaipur|chandigarh|mohali|kochi|cochin|trivandrum|thiruvananthapuram|"
    r"indore|coimbatore|nagpur|bhubaneswar|vadodara|visakhapatnam|mysuru|mysore|"
    r"karnataka|telangana|maharashtra|tamil\s+nadu|haryana|uttar\s+pradesh|kerala|gujarat)\b"
)

# Your languages / frameworks, searched in title + description. Shown as "Stack" in the alert.
MY_STACK = {
    "Go": r"(?i:\bgolang\b)|(?<![\w-])Go(?![\w-])(?=\s*[,/)&(]|\s+(?:programming|language|lang|developer|"
          r"engineer|services|microservices|backend|code)\b)|(?:[,/(&]\s*|\b(?:in|use|uses|using|with|like|as|"
          r"and|or|of)\s+)Go(?![\w-])",
    "Java": r"(?i:\bjava\b(?![\s-]*script))",
    "Spring Boot": r"(?i:spring[\s-]*boot|spring\s+(?:framework|cloud|mvc))",
    "React": r"\bReact(?:\.?js)?\b|(?i:\breactjs\b)",
    "TypeScript": r"(?i:\btypescript\b)",
    "Node.js": r"(?i:\bnode\.?js\b)",
    "Rust": r"(?i:\brust\b)",
}
# Other stacks: a generic-title posting that mentions only these (none of yours) is skipped.
OTHER_STACK = (
    r"(?i:\b(?:python|django|flask|fastapi|php|laravel|scala|kotlin|elixir|erlang|perl|haskell|clojure|"
    r"ocaml|angular(?:js)?|vue(?:\.?js)?|apex|abap|cobol|objective-c|flutter)\b)|"
    r"\b(?:Ruby|Rails|Swift|Dart)\b|"
    r"(?<![\w.#+])(?i:c\+\+|c#|\.net|dotnet|asp\.net|vb\.net)(?![\w+#])|"
    # C / embedded / systems work: "C programming", "low-level driver", "AUTOSAR", ...
    r"(?i:\bembedded\s+c\b|\bc\s+(?:programming|language)\b|low[\s-]level|device\s+drivers?|firmware|"
    r"\brtos\b|autosar|misra|microcontroller|\bcuda\b|verilog|vhdl|bare[\s-]metal)|"
    r"\b(?:in|using|with|of)\s+C\b(?![+#])"
)
# Skills from the CV. Matches are listed in the alert and raise its "fit" rank.
CV_SKILLS = {
    "Kubernetes": r"\bkubernetes\b|\bk8s\b|\beks\b",
    "Docker": r"\bdocker\b",
    "AWS": r"\baws\b|amazon\s+web\s+services",
    "gRPC": r"\bgrpc\b|\bprotobuf\b|protocol\s+buffers",
    "Kafka": r"\bkafka\b",
    "NATS": r"\bnats\b",
    "PostgreSQL": r"\bpostgres(?:ql)?\b",
    "MongoDB": r"\bmongo(?:db)?\b",
    "Redis": r"\bredis\b",
    "Microservices": r"micro[\s-]?services?",
    "Distributed systems": r"distributed\s+systems?",
    "Event-driven": r"event[\s-]driven|event\s+sourcing",
    "CI/CD": r"\bci\s*/\s*cd\b|continuous\s+(?:integration|delivery|deployment)",
    "GitOps / Argo CD": r"\bgitops\b|\bargo\s*cd\b",
    "Helm": r"\bhelm\b",
    "Payments / Fintech": r"\bpayments?\b|\bfintech\b|\bledger\b",
    "LLM / RAG": r"\bllms?\b|\brag\b|langchain|langgraph",
}
STRONG_FIT, GOOD_FIT = 9, 5      # score = 3 per stack match + 1 per CV skill + 2 if Go/Java is in the title

# =============================================================================================
# 2. COMPANIES  (slug -> display name). check_slugs.py verifies these and finds new ones.
# =============================================================================================
GREENHOUSE = {
    "stripe": "Stripe", "anthropic": "Anthropic", "databricks": "Databricks", "mongodb": "MongoDB",
    "twilio": "Twilio", "razorpaysoftwareprivatelimited": "Razorpay", "groww": "Groww", "okta": "Okta",
    "rubrik": "Rubrik", "gitlab": "GitLab", "elastic": "Elastic", "airbnb": "Airbnb",
    "coinbase": "Coinbase", "datadog": "Datadog", "observeai": "Observe.AI", "figma": "Figma",
    "scaleai": "Scale AI", "coupang": "Coupang", "ethoslife": "Ethos", "zscaler": "Zscaler",
    "samsara": "Samsara", "newrelic": "New Relic", "legion": "Legion", "cleoindia": "Cleo",
    "superapp": "SuperApp", "coursera": "Coursera",
    # added: strong India engineering hiring (checked Dec 2026)
    "purestorage": "Pure Storage", "pubmatic": "PubMatic", "zetaglobal": "Zeta Global",
    "highradius": "HighRadius", "toast": "Toast", "agoda": "Agoda", "glance": "Glance",
    "harnessinc": "Harness", "druva": "Druva", "inmobi": "InMobi", "netskope": "Netskope",
    "sumologic": "Sumo Logic", "zenoti": "Zenoti", "bitgo": "BitGo",
    "towerresearchcapital": "Tower Research", "cloudsek": "CloudSEK",
}
LEVER = {
    "cred": "CRED", "meesho": "Meesho", "zeta": "Zeta", "hevodata": "Hevo Data", "paytm": "Paytm",
    "fampay": "FamPay", "mindtickle": "Mindtickle",
}
ASHBY = {
    "openai": "OpenAI", "sarvam": "Sarvam AI", "snowflake": "Snowflake", "notion": "Notion",
    "composio": "Composio", "aiprise": "AiPrise", "elevenlabs": "ElevenLabs", "Kognitos": "Kognitos",
    "harvey": "Harvey", "supa": "Supa", "overview": "Overview",
    "tekion": "Tekion", "signoz": "SigNoz", "headout": "Headout", "spotdraft": "SpotDraft",
    "atlan": "Atlan", "airwallex": "Airwallex",
}
SMARTRECRUITERS = {
    "SWIGGY": "Swiggy", "Freshworks": "Freshworks", "grab": "Grab", "unacademy": "Unacademy",
    "cars24": "Cars24", "PHONEPELIMITED": "PhonePe", "BoschGroup": "Bosch",
    "NielsenIQ": "NielsenIQ", "Experian": "Experian", "ixigo": "ixigo", "wise": "Wise",
}
# (Display name, host, tenant, site). India is selected with Workday's own location filter,
# discovered automatically per company. A few companies are read per run, oldest first.
WORKDAY = [
    ("NVIDIA", "nvidia.wd5.myworkdayjobs.com", "nvidia", "NVIDIAExternalCareerSite"),
    ("Salesforce", "salesforce.wd12.myworkdayjobs.com", "salesforce", "External_Career_Site"),
    ("Mastercard", "mastercard.wd1.myworkdayjobs.com", "mastercard", "CorporateCareers"),
    ("Workday", "workday.wd5.myworkdayjobs.com", "workday", "Workday"),
    ("Walmart", "walmart.wd504.myworkdayjobs.com", "walmart", "WalmartExternal"),
    ("Intel", "intel.wd1.myworkdayjobs.com", "intel", "External"),
    ("PayPal", "paypal.wd1.myworkdayjobs.com", "paypal", "jobs"),
    ("Adobe", "adobe.wd5.myworkdayjobs.com", "adobe", "external_experienced"),
    ("Target", "target.wd5.myworkdayjobs.com", "target", "targetcareers"),
    ("Cisco", "cisco.wd5.myworkdayjobs.com", "cisco", "Cisco_Careers"),
    ("JioStar", "jiostar.wd102.myworkdayjobs.com", "jiostar", "JioStar"),
    ("Sabre", "sabre.wd1.myworkdayjobs.com", "sabre", "confidential"),
    ("BlackLine", "blackline.wd108.myworkdayjobs.com", "blackline", "blacklinecareers"),
    ("Vertex", "vertexinc.wd1.myworkdayjobs.com", "vertexinc", "VertexInc"),
    ("Visa", "visa.wd5.myworkdayjobs.com", "visa", "Visa"),
    ("Morgan Stanley", "ms.wd5.myworkdayjobs.com", "ms", "private"),
    # added: large India tech centres hiring Java / Go / full-stack
    ("Wells Fargo", "wf.wd1.myworkdayjobs.com", "wf", "WellsFargoJobs"),
    ("CrowdStrike", "crowdstrike.wd5.myworkdayjobs.com", "crowdstrike", "crowdstrikecareers"),
    ("Motorola Solutions", "motorolasolutions.wd5.myworkdayjobs.com", "motorolasolutions", "Careers"),
    ("Thomson Reuters", "thomsonreuters.wd5.myworkdayjobs.com", "thomsonreuters", "External_Career_Site"),
    ("Broadcom", "broadcom.wd1.myworkdayjobs.com", "broadcom", "External_Career"),
    ("State Street", "statestreet.wd1.myworkdayjobs.com", "statestreet", "Global"),
    ("HPE", "hpe.wd5.myworkdayjobs.com", "hpe", "Jobsathpe"),
    ("Equifax", "equifax.wd5.myworkdayjobs.com", "equifax", "External"),
    ("TransUnion", "transunion.wd5.myworkdayjobs.com", "transunion", "TransUnion"),
    ("BlackRock", "blackrock.wd1.myworkdayjobs.com", "blackrock", "BlackRock_Professional"),
    ("LSEG", "lseg.wd3.myworkdayjobs.com", "lseg", "Careers"),
    ("S&P Global", "spgi.wd5.myworkdayjobs.com", "spgi", "SPGI_Careers"),
    ("Broadridge", "broadridge.wd5.myworkdayjobs.com", "broadridge", "Careers"),
    ("Fidelity", "fmr.wd1.myworkdayjobs.com", "fmr", "FidelityCareers"),
    ("Ciena", "ciena.wd5.myworkdayjobs.com", "ciena", "Careers"),
    ("Sprinklr", "sprinklr.wd1.myworkdayjobs.com", "sprinklr", "careers"),
    ("Medtronic", "medtronic.wd1.myworkdayjobs.com", "medtronic", "MedtronicCareers"),
]

# =============================================================================================
# 3. RUN LIMITS  (sized so an hourly run finishes in under 2 minutes; see README)
# =============================================================================================
RUN_BUDGET_SECONDS = int(os.environ.get("RUN_BUDGET_SECONDS") or 75)  # whole script, wall clock
MAX_ALERTS_PER_RUN = 25          # Telegram messages per run; the rest wait in the queue
SEND_GAP_SECONDS = 1.0           # pause between messages (Telegram allows ~1/s per chat)
MAX_DESC_FETCHES_PER_RUN = 300   # job descriptions downloaded per run; the rest wait for next run
MAX_RETRIES = 3                  # give up on a posting whose description keeps failing to load
FAIL_ALERT_AFTER = 3             # Telegram warning when a company fails this many runs in a row
PRUNE_AFTER_DAYS = 45            # forget postings that have been gone this long
QUEUE_MAX_DAYS = 10              # drop unsent alerts older than this (the backlog is too big)
WORKDAY_MAX_JOBS = 200           # newest India postings read per Workday company
WORKDAY_DELAY = 1.5              # seconds between Workday requests (it rate-limits shared IPs)
BACKFILL_EXISTING = True         # True: also send matching roles that were open before the bot started
DAILY_SUMMARY = True             # one short Telegram summary per day (proves the bot is alive)

STATE_FILE = "seen_jobs.json"
STATE_VERSION = 2                # bump when filters change so that old "seen" decisions are dropped
HTTP_TIMEOUT = (6, 20)           # (connect, read) seconds
IST = timezone(timedelta(hours=5, minutes=30))

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip().strip("\"'")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip().strip("\"'")

# ---------- compiled patterns ----------
FAMILIES_RE = [(tag, re.compile(rx, re.I), needs) for tag, rx, needs in ROLE_FAMILIES]
EXCLUDE_RE = re.compile(EXCLUDE_TITLE, re.I)
TOO_SENIOR_RE = re.compile(TOO_SENIOR_TITLE, re.I)
SENIOR_RE = re.compile(SENIOR_TITLE, re.I)
OTHER_STACK_TITLE_RE = re.compile(OTHER_STACK_TITLE, re.I)
MY_STACK_TITLE_RE = re.compile(MY_STACK_TITLE, re.I)
LOCATION_RE = re.compile(LOCATIONS, re.I)
MULTI_LOCATION_RE = re.compile(r"^\d+\s+locations?$", re.I)  # Workday shows "3 Locations"
MY_STACK_RE = {k: re.compile(v) for k, v in MY_STACK.items()}
OTHER_STACK_RE = re.compile(OTHER_STACK)
CV_SKILLS_RE = {k: re.compile(v, re.I) for k, v in CV_SKILLS.items()}
HASHTAGS = {"Go": "#golang", "Java": "#java", "Spring Boot": "#springboot", "React": "#react",
            "TypeScript": "#typescript", "Node.js": "#nodejs", "Rust": "#rust", "Full Stack": "#fullstack",
            "Backend": "#backend", "Software Engineer": "#swe", "Platform / DevOps": "#devops"}

# ---------- HTTP sessions ----------
session = requests.Session()
session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; PersonalJobMonitor/2.0)"})
session.mount("https://", HTTPAdapter(pool_maxsize=32, max_retries=Retry(
    total=2, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=frozenset(["GET", "POST"]), respect_retry_after_header=False)))
# Workday: 429 is handled by hand (one short wait, then give up for this run).
wd_session = requests.Session()
wd_session.headers.update({**session.headers, "Accept": "application/json"})
wd_session.mount("https://", HTTPAdapter(max_retries=Retry(
    total=1, backoff_factor=1, status_forcelist=[500, 502, 503, 504],
    allowed_methods=frozenset(["GET", "POST"]))))


class RateLimited(Exception):
    """The site answered 429. Not a failure: the company is retried on a later run."""
    def __init__(self, msg, jobs=None):
        super().__init__(msg)
        self.jobs = jobs or []


def redact(text) -> str:
    """Never let the bot token reach the logs."""
    return str(text).replace(TELEGRAM_BOT_TOKEN, "***") if TELEGRAM_BOT_TOKEN else str(text)


# =============================================================================================
# FILTERS
# =============================================================================================
def classify_title(title: str):
    """(family tag, needs_stack) if the title is a role you want, else None."""
    if EXCLUDE_RE.search(title) or TOO_SENIOR_RE.search(title):
        return None
    if not INCLUDE_SENIOR_TITLES and SENIOR_RE.search(title):
        return None
    if OTHER_STACK_TITLE_RE.search(title) and not MY_STACK_TITLE_RE.search(title):
        return None
    for tag, rx, needs in FAMILIES_RE:
        if rx.search(title):
            return tag, needs
    return None


def in_india(job: dict) -> bool:
    return bool(job.get("india")) or bool(LOCATION_RE.search(job.get("location") or ""))


def too_old(job: dict, cutoff: str) -> bool:
    """True if the posting was published before cutoff (ISO date). Workday's "30+ days ago" is
    always too old; a missing date follows ALLOW_UNKNOWN_POST_DATE."""
    d = job.get("date") or ""
    if not re.match(r"\d{4}-\d\d-\d\d$", d):
        return bool(d) or not ALLOW_UNKNOWN_POST_DATE
    return d < cutoff


def to_text(raw) -> str:
    s = html.unescape(raw or "")
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
              "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
_WORD_RE = re.compile(r"\b(" + "|".join(_NUM_WORDS) + r")\b(?=[\s-]*(?:\+|plus)?[\s-]*(?:years?|yrs?)\b)", re.I)
_EXP_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|—|to)\s*(\d{1,2}))?\s*\+?\s*(?:years?|yrs?)\b", re.I)
_TITLE_RANGE_RE = re.compile(r"\(\s*(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\s*\)", re.I)
_OPTIONAL_RE = re.compile(
    r"prefer|nice[\s-]to[\s-]have|bonus|a\s+plus|desirable|good\s+to\s+have|added\s+advantage", re.I)


def _range(lo, hi):
    lo, hi = int(lo), int(hi if hi is not None else lo)
    return (lo, hi) if 0 <= lo <= 15 and hi >= lo else None


def years_in_title(title: str):
    """'Software Engineer (2 to 4 Years)' -> (2, 4). Titles are the most reliable source."""
    m = _EXP_RE.search(title) or _TITLE_RANGE_RE.search(title)
    return _range(m.group(1), m.group(2)) if m else None


def years_required(text: str):
    """(low, high) of the first REQUIRED 'N years' mention near the word 'experience', or None.
    Mentions marked preferred / nice to have are ignored."""
    if not text:
        return None
    text = _WORD_RE.sub(lambda m: str(_NUM_WORDS[m.group(1).lower()]), text)
    for m in _EXP_RE.finditer(text):
        window = text[max(0, m.start() - 100): m.end() + 100].lower()
        if "experience" not in window and "exp." not in window:
            continue
        rng = _range(m.group(1), m.group(2))
        if rng is None:  # e.g. "25 years of experience" in a company blurb
            continue
        before = re.split(r"[.;•|]", text[max(0, m.start() - 40): m.start()])[-1]
        after = re.split(r"[.;,•|]", text[m.end(): m.end() + 30])[0]
        if _OPTIONAL_RE.search(before) or _OPTIONAL_RE.search(after):
            continue
        return rng
    return None


def judge(job: dict, desc: str):
    """Experience + stack check. Returns ('ok', details) or ('skip', reason)."""
    title = job["title"]
    rng = years_in_title(title) or years_required(desc)
    if rng is None:
        if not ALLOW_UNKNOWN_EXPERIENCE:
            return "skip", "experience not stated"
        exp = "not specified"
    else:
        lo, hi = rng
        if lo > MAX_YEARS or hi < MIN_YEARS:
            return "skip", "experience out of range"
        exp = f"{lo}-{hi} years" if hi != lo else f"{lo}+ years"
    text = f"{title} {desc or ''}"
    stack = [k for k, rx in MY_STACK_RE.items() if rx.search(text)]
    if job.get("needs_stack") and not stack and OTHER_STACK_RE.search(text):
        return "skip", "different tech stack"
    skills = [k for k, rx in CV_SKILLS_RE.items() if rx.search(text)]
    score = 3 * len(stack) + len(skills) + (2 if job.get("family") in ("Go", "Java") else 0)
    return "ok", {"exp": exp, "stack": stack, "skills": skills, "score": score}


# =============================================================================================
# FETCHERS  (each returns a list of job dicts; "desc" present = no extra download needed)
# =============================================================================================
def _date_from_ms(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError):
        return ""


def fetch_greenhouse(slug, name):
    r = session.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    return [{
        "id": f"gh:{slug}:{j['id']}", "company": name, "title": j.get("title") or "",
        "location": (j.get("location") or {}).get("name") or "Unknown",
        "url": j.get("absolute_url") or "",
        "date": (j.get("first_published") or j.get("updated_at") or "")[:10],
        "meta": ["gh", slug, j["id"]],
    } for j in r.json().get("jobs", [])]


def fetch_lever(slug, name):
    r = session.get(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json():
        cats = j.get("categories") or {}
        locs = cats.get("allLocations") or [cats.get("location")]
        parts = [j.get("descriptionPlain") or ""]
        for lst in j.get("lists") or []:
            parts += [lst.get("text") or "", to_text(lst.get("content"))]
        parts.append(j.get("additionalPlain") or "")
        out.append({
            "id": f"lv:{slug}:{j['id']}", "company": name, "title": j.get("text") or "",
            "location": ", ".join(l for l in locs if l) or "Unknown",
            "url": j.get("hostedUrl") or "", "date": _date_from_ms(j.get("createdAt")),
            "india": (j.get("country") or "").upper() == "IN",
            "desc": " ".join(parts),
        })
    return out


def fetch_ashby(slug, name):
    r = session.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location")] + [s.get("location") for s in (j.get("secondaryLocations") or [])]
        country = (((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry") or "")
        out.append({
            "id": f"as:{slug}:{j['id']}", "company": name, "title": j.get("title") or "",
            "location": ", ".join(l for l in locs if l) or "Unknown",
            "url": j.get("jobUrl") or "", "date": (j.get("publishedAt") or "")[:10],
            "india": country.strip().lower() == "india",
            "desc": j.get("descriptionPlain") or to_text(j.get("descriptionHtml")),
        })
    return out


def fetch_smartrecruiters(slug, name):
    out, offset = [], 0
    while offset < 500:
        r = session.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                        params={"limit": 100, "offset": offset, "country": "in"}, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        data = r.json()
        content = data.get("content", [])
        for j in content:
            loc = j.get("location") or {}
            out.append({
                "id": f"sr:{slug}:{j['id']}", "company": name, "title": j.get("name") or "",
                "location": loc.get("fullLocation") or ", ".join(
                    p for p in [loc.get("city"), loc.get("country")] if p) or "India",
                "url": f"https://jobs.smartrecruiters.com/{slug}/{j['id']}",
                "date": (j.get("releasedDate") or "")[:10], "india": True,
                "meta": ["sr", slug, j["id"]],
            })
        offset += 100
        if not content or offset >= data.get("totalFound", 0):
            break
    return out


def _retry_after(r, default):
    try:
        return int(r.headers.get("Retry-After", ""))
    except ValueError:
        return default


def workday_post(url, body):
    for attempt in range(2):
        time.sleep(WORKDAY_DELAY)
        r = wd_session.post(url, json=body, timeout=HTTP_TIMEOUT)
        if r.status_code != 429:
            r.raise_for_status()
            return r.json()
        if attempt == 0:
            time.sleep(min(_retry_after(r, 10), 10))
    raise RateLimited("Workday answered 429")


def workday_india_facets(url) -> dict:
    """Workday's own India filter for this company: the country facet if it has one, else the
    list of Indian city facets. {} means none: fall back to a text search for 'India'."""
    data = workday_post(url, {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
    flat = []
    for f in data.get("facets") or []:
        for v in f.get("values") or []:
            for vv in (v.get("values") if "values" in v else [v]):
                param = v.get("facetParameter") if "values" in v else f.get("facetParameter")
                flat.append((param or "", vv.get("descriptor") or "", vv.get("id"), vv.get("count") or 0))
    for param, desc, fid, _ in flat:
        if param == "locationCountry" and desc.strip().lower() == "india":
            return {"locationCountry": [fid]}
    by_param = {}
    for param, desc, fid, count in flat:
        if "location" in param.lower() and LOCATION_RE.search(desc):
            by_param.setdefault(param, []).append((fid, count))
    if not by_param:
        return {}
    param, vals = max(by_param.items(), key=lambda kv: sum(c for _, c in kv[1]))
    return {param: [fid for fid, _ in vals]}


def _wd_date(text: str, today: date) -> str:
    t = (text or "").lower()
    if "today" in t:
        return today.isoformat()
    if "yesterday" in t:
        return (today - timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)(\+?)\s*days?", t)
    if m and not m.group(2):
        return (today - timedelta(days=int(m.group(1)))).isoformat()
    return "30+ days ago" if m else ""


def fetch_workday(name, host, tenant, site, wst: dict, is_known, today: date):
    """Newest India postings, newest first. After the first complete read of a company, reading
    stops at the first page that ends with an already-known posting (everything after is older)."""
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    if "facets" not in wst or wst.get("facets_day", "") < (today - timedelta(days=7)).isoformat():
        wst["facets"] = workday_india_facets(url)
        wst["facets_day"] = today.isoformat()
    facets = wst["facets"]
    early_stop = bool(facets) and wst.get("complete", False)  # text search isn't date-sorted
    cutoff = (today - timedelta(days=MAX_POSTING_AGE_DAYS)).isoformat()
    out, offset, total, full = [], 0, None, False
    try:
        while offset < WORKDAY_MAX_JOBS:
            body = {"appliedFacets": facets, "limit": 20, "offset": offset,
                    "searchText": "" if facets else "India"}
            try:
                data = workday_post(url, body)
            except requests.HTTPError as e:
                if facets and e.response is not None and e.response.status_code in (400, 422):
                    wst.pop("facets", None)  # stale filter ids: rediscover on the next visit
                raise
            postings = data.get("jobPostings") or []
            if total is None:  # Workday reports "total" reliably only on the first page
                total = data.get("total") or 0
            page = []
            for j in postings:
                path = j.get("externalPath") or ""
                loc = j.get("locationsText") or "Unknown"
                page.append({
                    "id": f"wd:{tenant}:{path}", "company": name, "title": j.get("title") or "",
                    "location": loc, "url": f"https://{host}/{site}{path}",
                    "date": _wd_date(j.get("postedOn"), today),
                    "india": bool(facets) or bool(LOCATION_RE.search(loc) or MULTI_LOCATION_RE.match(loc)),
                    "meta": ["wd", host, tenant, site, path],
                })
            out += page
            offset += 20
            if not postings or offset >= total:
                full = True
                break
            if early_stop and is_known(page[-1]["id"]):
                break
            if facets and all(too_old(p, cutoff) for p in page):
                break  # newest first: every later page is older than MAX_POSTING_AGE_DAYS
        else:
            full = True  # read up to WORKDAY_MAX_JOBS
    except RateLimited as e:
        e.jobs = out
        raise
    if full:
        wst["complete"] = True
    return out, full


def fetch_description(job: dict) -> str:
    m = job.get("meta")
    if not m:
        return ""
    if m[0] == "gh":
        time.sleep(0.2)
        r = session.get(f"https://boards-api.greenhouse.io/v1/boards/{m[1]}/jobs/{m[2]}", timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        return to_text(r.json().get("content"))
    if m[0] == "sr":
        time.sleep(0.2)
        r = session.get(f"https://api.smartrecruiters.com/v1/companies/{m[1]}/postings/{m[2]}",
                        timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        sections = (r.json().get("jobAd") or {}).get("sections") or {}
        return to_text(" ".join((s or {}).get("text", "") for s in sections.values()))
    if m[0] == "wd":
        r = wd_session.get(f"https://{m[1]}/wday/cxs/{m[2]}/{m[3]}{m[4]}", timeout=HTTP_TIMEOUT)
        if r.status_code == 429:
            raise RateLimited("Workday answered 429")
        r.raise_for_status()
        return to_text((r.json().get("jobPostingInfo") or {}).get("jobDescription"))
    return ""


def evaluate(job: dict, deadline: float):
    """Download the description if needed, then judge(). Status: ok | skip | retry | defer."""
    desc = job.get("desc")
    if desc is None:
        if time.monotonic() > deadline:
            return "defer", "out of time"
        try:
            desc = fetch_description(job)
        except RateLimited:
            return "defer", "rate-limited"
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else None
            if code in (404, 410):
                return "skip", "posting closed"
            if code == 429:
                return "defer", "rate-limited"
            print(f"::warning::description failed for {job['company']} - {job['title']}: HTTP {code}")
            return "retry", f"HTTP {code}"
        except requests.exceptions.RetryError:
            return "defer", "rate-limited"
        except Exception as e:
            print(f"::warning::description failed for {job['company']} - {job['title']}: {type(e).__name__}")
            return "retry", type(e).__name__
    return judge(job, desc)


# =============================================================================================
# TELEGRAM
# =============================================================================================
def send_telegram(text: str, button_url: str = "") -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True}
    if button_url.startswith(("https://", "http://")):
        payload["reply_markup"] = {"inline_keyboard": [[{"text": "Apply now ↗", "url": button_url}]]}
    for _ in range(4):
        try:
            r = requests.post(url, json=payload, timeout=15)
        except requests.RequestException as e:
            # `from None` and no str(e): request errors can contain the URL, and with it the token
            raise RuntimeError(f"Telegram request failed: {type(e).__name__}") from None
        if r.status_code == 429:
            try:
                wait = r.json().get("parameters", {}).get("retry_after", 5)
            except ValueError:
                wait = 5
            time.sleep(min(wait, 30) + 1)
            continue
        if r.status_code == 400 and "reply_markup" in payload:  # e.g. a URL Telegram won't accept
            payload.pop("reply_markup")
            continue
        if not r.ok:
            raise RuntimeError(f"Telegram HTTP {r.status_code}: {redact(r.text[:200])}") from None
        return
    raise RuntimeError("Telegram rate-limited")


def fit_label(score: int) -> str:
    if score >= STRONG_FIT:
        return "🔥 Strong match"
    if score >= GOOD_FIT:
        return "✅ Good match"
    return "🔹 Possible match"


def format_alert(a: dict) -> str:
    e = html.escape
    locs = a["locations"]
    loc_text = " · ".join(locs[:3]) + (f" +{len(locs) - 3} more" if len(locs) > 3 else "")
    lines = [
        fit_label(a["score"]),
        f"<b><a href=\"{e(a['url'], quote=True)}\">{e(a['title'])}</a></b>",
        f"🏢 {e(a['company'])}",
        f"📍 {e(loc_text)}",
        f"🎯 Experience: {e(a['exp'])}",
        f"🛠 Stack: {e(', '.join(a['stack']) or 'not stated in posting')}",
    ]
    if a["skills"]:
        more = f" +{len(a['skills']) - 8}" if len(a["skills"]) > 8 else ""
        lines.append(f"📄 From your CV: {e(' · '.join(a['skills'][:8]))}{more}")
    if a.get("date"):
        lines.append(f"📅 Posted: {e(a['date'])}")
    tags = []
    for t in [a["family"]] + a["stack"]:
        tag = HASHTAGS.get(t)
        if tag and tag not in tags:
            tags.append(tag)
    if tags:
        lines.append(" ".join(tags))
    return "\n".join(lines)


def plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


# =============================================================================================
# STATE
# =============================================================================================
def empty_state() -> dict:
    return {"version": STATE_VERSION, "initialized": False, "seen": {}, "backlog": {}, "queue": [],
            "retries": {}, "fail_counts": {}, "baselined": [], "wd": {}, "stats": {}}


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return empty_state()
    with open(STATE_FILE, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
        print("::notice::State is from an older filter setup: starting fresh "
              "(existing matching roles will be sent again).")
        return empty_state()
    for k, v in empty_state().items():
        data.setdefault(k, v)
    return data


def save_state(state: dict) -> None:
    for job in state["backlog"].values():
        job.pop("desc", None)  # only Lever/Ashby carry it, and they are re-listed every run
    state["retries"] = {k: v for k, v in state["retries"].items() if k not in state["seen"]}
    state["seen"] = dict(sorted(state["seen"].items()))
    state["initialized"] = True
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)  # atomic: never leaves a half-written file


# =============================================================================================
# MAIN
# =============================================================================================
def build_sources() -> list:
    s = []
    s += [{"fn": fetch_greenhouse, "args": (k, n), "label": f"gh/{k}", "prefix": f"gh:{k}:"}
          for k, n in GREENHOUSE.items()]
    s += [{"fn": fetch_lever, "args": (k, n), "label": f"lv/{k}", "prefix": f"lv:{k}:"}
          for k, n in LEVER.items()]
    s += [{"fn": fetch_ashby, "args": (k, n), "label": f"as/{k}", "prefix": f"as:{k}:"}
          for k, n in ASHBY.items()]
    s += [{"fn": fetch_smartrecruiters, "args": (k, n), "label": f"sr/{k}", "prefix": f"sr:{k}:"}
          for k, n in SMARTRECRUITERS.items()]
    s += [{"fn": fetch_workday, "args": cfg, "label": f"wd/{cfg[0]}", "prefix": f"wd:{cfg[2]}:",
           "workday": True} for cfg in WORKDAY]
    return s


def run_source(src: dict):
    try:
        return src, src["fn"](*src["args"]), None, True
    except Exception as e:
        return src, None, e, False


class Monitor:
    def __init__(self, dry_run: bool, csv_path: str = ""):
        self.dry_run, self.csv_path = dry_run, csv_path
        self.t0 = time.monotonic()
        self.now = datetime.now(timezone.utc)
        self.today = self.now.date()
        self.today_s = self.today.isoformat()
        self.age_cutoff = (self.today - timedelta(days=MAX_POSTING_AGE_DAYS)).isoformat()
        self.budget = int(os.environ.get("RUN_BUDGET_SECONDS") or (300 if dry_run else RUN_BUDGET_SECONDS))
        self.state = empty_state() if dry_run else load_state()
        self.seen, self.backlog = self.state["seen"], self.state["backlog"]
        self.submitted, self.eval_futs, self.outcomes = set(), [], []
        self.fetches = 0
        self.failed, self.ok_labels, self.full_labels = [], set(), set()
        self.listed = 0
        self.skip_reasons = Counter()

    # ---- listing ----
    def is_known(self, jid: str) -> bool:
        return jid in self.seen or jid in self.backlog

    def drop_if_old(self, jid: str) -> bool:
        """Remove a backlog posting that is now older than MAX_POSTING_AGE_DAYS."""
        if not too_old(self.backlog[jid], self.age_cutoff):
            return False
        self.backlog.pop(jid)
        self.state["retries"].pop(jid, None)
        if jid.startswith("wd:"):
            self.seen[jid] = self.today_s  # Workday's early stop must recognise it
        return True

    def list_workday(self, batch: list, deadline: float) -> list:
        """Workday companies one at a time, least recently checked first. The first company always
        runs; the rest only while time is left. Stops early if Workday starts rate-limiting."""
        results = []
        for i, src in enumerate(batch):
            if i > 0 and time.monotonic() > deadline:
                break
            wst = self.state["wd"].setdefault(src["label"], {})
            try:
                jobs, full = fetch_workday(*src["args"], wst, self.is_known, self.today)
                results.append((src, jobs, None, full))
            except RateLimited as e:
                results.append((src, None, e, False))
                wst["attempt"] = datetime.now(timezone.utc).isoformat()
                break
            except Exception as e:
                results.append((src, None, e, False))
            wst["attempt"] = datetime.now(timezone.utc).isoformat()
        return results

    def handle_listing(self, src, jobs, err, full) -> list:
        """Update state from one company's listing; return its postings that still need judging."""
        label = src["label"]
        fc = self.state["fail_counts"]
        if isinstance(err, RateLimited):
            print(f"::notice::{label} rate-limited, will retry on a later run")
            jobs, full = err.jobs, False
            if not jobs:
                return []
        elif err is not None:
            self.failed.append(src)
            fc[label] = fc.get(label, 0) + 1
            print(f"::warning::{label} failed ({fc[label]} in a row): {type(err).__name__}: {redact(err)}")
            return []
        else:
            fc[label] = 0
            self.ok_labels.add(label)
        if full:
            self.full_labels.add(label)
        self.listed += len(jobs)

        baselined = self.state["baselined"]
        if label not in baselined and not BACKFILL_EXISTING and not self.dry_run:
            for j in jobs:  # first sight of this company: record silently, alert only on new postings
                if j["id"].startswith("wd:") or (classify_title(j["title"]) and in_india(j)):
                    self.seen.setdefault(j["id"], self.today_s)
            baselined.append(label)
            return []
        if label not in baselined:
            baselined.append(label)

        out = []
        for j in jobs:
            jid = j["id"]
            if jid in self.seen:
                self.seen[jid] = self.today_s  # still open: keep it from being pruned
            elif jid in self.backlog:
                self.backlog[jid].update({k: v for k, v in j.items() if k != "added"})
                if not self.drop_if_old(jid):
                    out.append(self.backlog[jid])
            else:
                fam = classify_title(j["title"])
                if fam and in_india(j) and too_old(j, self.age_cutoff):
                    self.skip_reasons[f"posted over {MAX_POSTING_AGE_DAYS} days ago"] += 1
                    fam = None
                if not fam or not in_india(j):
                    # Not a fit. Titles and dates are re-checked every run (cheap), so only Workday
                    # IDs are remembered: its early stop needs to recognise postings already read.
                    if jid.startswith("wd:"):
                        self.seen[jid] = self.today_s
                    continue
                j["family"], j["needs_stack"], j["added"] = fam[0], fam[1], self.today_s
                self.backlog[jid] = j
                out.append(j)
        return out

    # ---- judging ----
    def submit(self, pool, job):
        jid = job["id"]
        if jid in self.submitted:
            return
        if job.get("desc") is not None:
            self.submitted.add(jid)
            self.outcomes.append((job, judge(job, job["desc"])))
            return
        if self.fetches >= MAX_DESC_FETCHES_PER_RUN:
            return
        self.fetches += 1
        self.submitted.add(jid)
        self.eval_futs.append((job, pool.submit(evaluate, job, self.eval_deadline)))

    def workday_pipeline(self, prior: list, batch: list, list_deadline: float):
        """Everything Workday, one request at a time: judge postings left from earlier runs (short
        slice), then list companies. New postings are judged afterwards by evaluate_workday()."""
        done = self.evaluate_workday(prior, self.t0 + 0.2 * self.budget)
        return done, self.list_workday(batch, list_deadline)

    def evaluate_workday(self, jobs: list, until: float) -> list:
        out, limited = [], set()
        for j in jobs:
            host = j["meta"][1]
            if host in limited or time.monotonic() > min(until, self.eval_deadline):
                out.append((j, ("defer", "")))
                continue
            time.sleep(WORKDAY_DELAY)
            res = evaluate(j, self.eval_deadline)
            if res == ("defer", "rate-limited"):
                limited.add(host)
            out.append((j, res))
        return out

    def apply_outcome(self, job, status, info):
        jid, st = job["id"], self.state
        if status in ("ok", "skip"):
            self.seen[jid] = self.today_s
            self.backlog.pop(jid, None)
            st["retries"].pop(jid, None)
        if status == "ok":
            st["queue"].append({
                "id": jid, "company": job["company"], "title": job["title"],
                "location": job["location"], "url": job["url"], "date": job.get("date", ""),
                "family": job.get("family", ""), "queued": self.today_s, **info})
        elif status == "skip":
            self.skip_reasons[info] += 1
        elif status == "retry":
            n = st["retries"].get(jid, 0) + 1
            if n >= MAX_RETRIES:
                self.seen[jid] = self.today_s
                self.backlog.pop(jid, None)
                st["retries"].pop(jid, None)
                print(f"::warning::giving up on {job['company']} - {job['title']} after {n} tries")
            else:
                st["retries"][jid] = n

    # ---- sending ----
    def grouped_queue(self) -> list:
        """Same role listed once per city -> one alert. Best CV fit first, then newest."""
        groups = {}
        for q in self.state["queue"]:
            key = (q["company"], q["title"].strip().lower())
            g = groups.setdefault(key, {**q, "ids": [], "locations": []})
            g["ids"].append(q["id"])
            g["score"] = max(g["score"], q["score"])
            if q["location"] not in g["locations"]:
                g["locations"].append(q["location"])
        iso = lambda d: d if re.match(r"\d{4}-\d\d-\d\d$", d or "") else ""
        return sorted(groups.values(), key=lambda g: (g["score"], iso(g.get("date"))), reverse=True)

    def send_alerts(self) -> int:
        groups, sent = self.grouped_queue(), 0
        done = set()
        hard_stop = self.t0 + self.budget + 5
        for g in groups[:MAX_ALERTS_PER_RUN]:
            if time.monotonic() > hard_stop:
                break
            try:
                send_telegram(format_alert(g), g["url"])
            except Exception as e:
                print(f"::warning::Telegram send failed: {redact(e)}")
                break
            done.update(g["ids"])
            sent += 1
            time.sleep(SEND_GAP_SECONDS)
        self.state["queue"] = [q for q in self.state["queue"] if q["id"] not in done]
        return sent

    def notify(self, text: str):
        if self.dry_run:
            return
        try:
            send_telegram(text)
        except Exception as e:
            print(f"::warning::Telegram send failed: {redact(e)}")

    # ---- the run ----
    def run(self):
        st = self.state
        first_run = not st["initialized"]
        sources = build_sources()
        wd_srcs = [s for s in sources if s.get("workday")]
        others = [s for s in sources if not s.get("workday")]

        # Time plan: judging stops early enough to send a full batch of alerts within the budget.
        reserve = 0 if self.dry_run else 3 + SEND_GAP_SECONDS * MAX_ALERTS_PER_RUN
        self.eval_deadline = self.t0 + max(20, self.budget - reserve)
        wd_deadline = self.t0 + max(25, self.budget * 0.4)
        list_deadline = self.t0 + max(35, self.budget * 0.5)

        for jid in list(self.backlog):  # left over from earlier runs and too old by now
            self.drop_if_old(jid)

        list_pool, eval_pool, wd_pool = ThreadPoolExecutor(16), ThreadPoolExecutor(8), ThreadPoolExecutor(1)
        wd_batch = sorted(wd_srcs, key=lambda s: st["wd"].get(s["label"], {}).get("attempt", ""))
        prior_wd = [j for j in self.backlog.values()
                    if j["id"].startswith("wd:") and j["id"] not in self.seen][:MAX_DESC_FETCHES_PER_RUN]
        self.submitted.update(j["id"] for j in prior_wd)  # Workday judging is bounded by time
        wd_future = wd_pool.submit(self.workday_pipeline, prior_wd, wd_batch, wd_deadline)
        list_futs = {list_pool.submit(run_source, s): s for s in others}

        for job in list(self.backlog.values()):  # left over from earlier runs
            if job["id"] not in self.seen and not job["id"].startswith("wd:"):
                self.submit(eval_pool, job)

        handled = set()
        try:
            for fut in as_completed(list_futs, timeout=max(1.0, list_deadline - time.monotonic())):
                handled.add(fut)
                for job in self.handle_listing(*fut.result()):
                    self.submit(eval_pool, job)
        except FuturesTimeout:
            for fut, src in list_futs.items():
                if fut in handled:
                    continue
                if fut.done():
                    for job in self.handle_listing(*fut.result()):
                        self.submit(eval_pool, job)
                else:
                    self.handle_listing(src, None, TimeoutError("listing took too long"), False)

        wd_prior_done, wd_listing = wd_future.result()
        for res in wd_listing:
            self.handle_listing(*res)
        wd_jobs = [j for j in self.backlog.values() if j["id"].startswith("wd:")
                   and j["id"] not in self.seen and j["id"] not in self.submitted]
        room = max(0, MAX_DESC_FETCHES_PER_RUN - self.fetches)
        wd_eval = wd_pool.submit(self.evaluate_workday, wd_jobs[:room], self.eval_deadline)

        self.outcomes += [(job, fut.result()) for job, fut in self.eval_futs]
        self.outcomes += wd_prior_done + wd_eval.result()
        for pool in (list_pool, eval_pool, wd_pool):
            pool.shutdown(wait=False, cancel_futures=True)
        for job, (status, info) in self.outcomes:
            self.apply_outcome(job, status, info)
        matched = sum(1 for _, (s, _) in self.outcomes if s == "ok")
        self.judged = sum(1 for _, (s, _) in self.outcomes if s in ("ok", "skip"))

        if self.dry_run:
            return self.report_dry_run(matched)

        # housekeeping
        cutoff = (self.today - timedelta(days=PRUNE_AFTER_DAYS)).isoformat()
        long_cutoff = (self.today - timedelta(days=4 * PRUNE_AFTER_DAYS)).isoformat()
        fully_listed = tuple(s["prefix"] for s in sources if s["label"] in self.full_labels)
        self.state["seen"] = self.seen = {
            k: v for k, v in self.seen.items()
            if v >= cutoff or (v >= long_cutoff and not k.startswith(fully_listed))}
        backlog_cutoff = (self.today - timedelta(days=14)).isoformat()
        st["backlog"] = self.backlog = {k: v for k, v in self.backlog.items()
                                        if k not in self.seen and v.get("added", "") >= backlog_cutoff}
        queue_cutoff = (self.today - timedelta(days=QUEUE_MAX_DAYS)).isoformat()
        st["queue"] = [q for q in st["queue"]
                       if q["queued"] >= queue_cutoff and not too_old(q, self.age_cutoff)]

        if first_run:
            self.notify(
                f"👋 <b>Job monitor is live</b>\nWatching {len(sources)} companies for Go, Java, "
                f"full-stack (React) and platform roles in India, {MIN_YEARS}-{MAX_YEARS} years, "
                f"posted in the last {MAX_POSTING_AGE_DAYS} days.\n"
                f"Best CV match first, up to {MAX_ALERTS_PER_RUN} per hour.\n"
                f"🔥 strong · ✅ good · 🔹 possible match")
        sent = self.send_alerts()

        for src in self.failed:  # a company broken for several runs: slug changed, API moved, ...
            if st["fail_counts"][src["label"]] == FAIL_ALERT_AFTER:
                self.notify(f"⚠️ Job monitor: <b>{html.escape(src['label'])}</b> has failed "
                            f"{FAIL_ALERT_AFTER} runs in a row. Check its slug with check_slugs.py.")
        self.daily_summary(sent)
        save_state(st)

        secs = time.monotonic() - self.t0
        summary = (f"Done in {secs:.0f}s. Listed {self.listed} postings from {len(self.ok_labels)} companies "
                   f"({len(self.failed)} failed). Judged {self.judged}, matched {matched}, "
                   f"sent {sent}, waiting to send {len(st['queue'])}, still to judge {len(self.backlog)}.")
        print(summary)
        if self.skip_reasons:
            print("Skipped: " + ", ".join(f"{k} ({v})" for k, v in self.skip_reasons.most_common()))
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
                f.write(summary + "\n")
        if self.failed and len(self.failed) == len(sources):
            raise SystemExit("All sources failed")

    def daily_summary(self, sent: int):
        stats = self.state["stats"]
        day_ist = datetime.now(IST).date().isoformat()
        if DAILY_SUMMARY and stats.get("day") and stats["day"] != day_ist and stats.get("runs"):
            failing = sorted(k for k, v in self.state["fail_counts"].items() if v >= FAIL_ALERT_AFTER)
            self.notify(
                f"📊 <b>Daily summary ({stats['day']})</b>\n{stats.get('sent', 0)} jobs sent across "
                f"{stats['runs']} runs. {len(self.state['queue'])} waiting in the queue.\n"
                + (f"Failing: {html.escape(', '.join(failing))}" if failing else "All companies OK."))
            stats.clear()
        stats["day"] = day_ist
        stats["runs"] = stats.get("runs", 0) + 1
        stats["sent"] = stats.get("sent", 0) + sent

    def report_dry_run(self, matched: int):
        groups = self.grouped_queue()
        for g in groups:
            print("-" * 60)
            print(plain(format_alert(g)))
            print(g["url"])
        secs = time.monotonic() - self.t0
        print("=" * 60)
        print(f"DRY RUN in {secs:.0f}s: {self.listed} postings listed, {self.judged} judged, "
              f"{matched} matched ({len(groups)} alerts after merging cities), "
              f"{len(self.backlog)} not judged (time / download limits), {len(self.failed)} companies failed.")
        if self.skip_reasons:
            print("Skipped: " + ", ".join(f"{k} ({v})" for k, v in self.skip_reasons.most_common()))
        if self.csv_path:
            with open(self.csv_path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["fit", "score", "company", "title", "locations", "experience", "stack",
                            "cv_skills", "posted", "url"])
                for g in groups:
                    w.writerow([fit_label(g["score"])[2:], g["score"], g["company"], g["title"],
                                " | ".join(g["locations"]), g["exp"], ", ".join(g["stack"]),
                                ", ".join(g["skills"]), g.get("date", ""), g["url"]])
            print(f"Saved {len(groups)} rows to {self.csv_path}")


def main():
    args = sys.argv[1:]
    dry_run = "--dry-run" in args
    csv_path = args[args.index("--csv") + 1] if "--csv" in args and args.index("--csv") + 1 < len(args) else ""
    if not dry_run and not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID, or run with --dry-run")
    Monitor(dry_run, csv_path).run()


if __name__ == "__main__":
    main()
