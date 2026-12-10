"""
Website Emergency check: business websites that are broken RIGHT NOW in a way that costs the owner customers -
site gone / down, browser security warning, database or hosting error, hacked, or never-built placeholder.

Only hard evidence is reported. Anything that could be our own network, a bot-block or a slow moment is ignored,
and every problem must show up again on a second visit RECHECK_DELAY seconds later before it is reported.
Mild issues (old design, slow, no viewport) are left to the normal audit - this is for urgent problems only.
"""
import asyncio
import re
from typing import Any, Dict, List, Optional

import httpx
from bs4 import BeautifulSoup

from harvester.web_auditor import HEADERS, _CHALLENGE_MARKERS, _PARKED_MARKERS, our_internet_ok, domain_exists

CRITICAL, HIGH = "critical", "high"
RECHECK_DELAY = 15
# Server errors and outages can last a few minutes (measured: Cloudflare 520s that cleared within minutes), so
# they need a third visit this much later before they are reported
TRANSIENT_CODES = {"SERVER_ERROR", "DOWN"}
LONG_RECHECK_DELAY = 120

# Problems that also happen when the business itself has CLOSED (domain lapsed, store deleted) - those leads are
# tier "verify": confirm the business is still open before pitching. Everything else is tier "hot": the site is
# still paid for and online, so the business is alive and the problem is costing it customers today.
VERIFY_CODES = {"DOMAIN_GONE", "DOWN", "STORE_CLOSED", "DOMAIN_TAKEN"}
_SKIP_HOSTS = (".gov", ".mil", ".edu", ".gov.uk", ".nhs.uk", ".ac.uk", ".gc.ca", ".gov.ae", ".gov.qa")
_STORE_HOSTS = ("myshopify.com", "wixsite.com", "square.site", "weebly.com", "godaddysites.com")

# Server failures a visitor sees as a broken site (503 is left out: firewalls and maintenance pages use it too)
_SERVER_ERRORS = {500, 502, 504, 508, 520, 521, 522, 523, 524, 525, 526}
# Other 4xx codes are usually firewalls answering our checker, not something a normal visitor sees
_BLOCKED_4XX = {401, 403, 405, 406, 429, 432}

_CMS_ERRORS = [
    ("error establishing a database connection",
     "Website shows 'Error establishing a database connection' instead of the site (database down)"),
    ("there has been a critical error on this website",
     "Website shows WordPress 'There has been a critical error on this website' instead of the site"),
]
_PHP_ERROR = re.compile(r"<b>\s*(fatal error|parse error)\s*</b>\s*:.{0,300}?on line\s*<b>\s*\d+", re.I | re.S)
_PHP_WARNING = re.compile(r"<b>\s*(warning|deprecated|notice)\s*</b>\s*:.{0,300}?on line\s*<b>\s*\d+", re.I | re.S)

# Hosting / builder pages shown when the account is suspended or the plan expired
_SUSPENDED = ["suspendedpage.cgi", "this account has been suspended", "account has been suspended",
              "this site has been suspended", "website expired", "this website has expired", "site has expired",
              "isn't connected to a website yet", "domain isn't connected", "this domain is not connected",
              "site is no longer available", "this site is currently unavailable", "hosting account has expired"]
# Placeholder pages: the site was never built (or got wiped)
_PLACEHOLDER_TITLES = ["index of /", "apache2 ubuntu default page", "apache2 debian default page", "welcome to nginx",
                       "iis windows server", "test page for the apache", "default web site page", "coming soon",
                       "under construction", "future home of", "website coming soon", "site under maintenance"]
_PLACEHOLDER_TEXT = ["future home of something quite cool", "this is the default web page for this server",
                     "if you see this page, the nginx web server is successfully installed"]
# Injected spam = hacked site
_SPAM_WORDS = re.compile(r"\b(viagra|cialis|levitra|kamagra|slot gacor|situs slot|togel|judi online|casino online|"
                         r"online casino|replica watches|payday loans?|essay writing service|porn|xxx)\b", re.I)
_JAPANESE = re.compile(r"[぀-ヿ]")  # hiragana + katakana - the "Japanese keyword hack"
# A page TITLE about these (and not mentioning the business) = someone else owns the domain now
_SPAM_TITLE = re.compile(r"\b(casinos?|gambling|betting|slots?|viagra|cialis|porn|xxx|escorts?|payday)\b", re.I)
_NAME_STOP = {"the", "and", "inc", "llc", "ltd", "co", "group", "real", "estate", "realty", "services", "company"}


def _mentions_business(business: str, text: str) -> bool:
    words = [w for w in re.findall(r"[a-z0-9]{3,}", business.lower()) if w not in _NAME_STOP]
    return any(w in text for w in words)


def _issue(code: str, severity: str, title: str, evidence: str) -> Dict[str, str]:
    return {"code": code, "severity": severity, "title": title, "evidence": evidence}


def _ssl_problem(err: str) -> Optional[Dict[str, str]]:
    """Only certificate errors every browser shows. 'unable to get local issuer' is often our own missing
    intermediate certificate (browsers fetch it themselves), so it is never reported."""
    e = err.lower()
    if "certificate has expired" in e:
        return _issue("SSL_EXPIRED", CRITICAL, "SSL certificate expired",
                      "Chrome/Safari show 'Your connection is not private' - the security certificate has expired")
    if "hostname mismatch" in e or "doesn't match" in e or "not valid for" in e:
        return _issue("SSL_WRONG_NAME", CRITICAL, "SSL certificate is for a different website",
                      "Browsers show 'Your connection is not private' - the certificate does not belong to this domain")
    if "self-signed" in e or "self signed" in e:
        return _issue("SSL_SELF_SIGNED", CRITICAL, "Invalid (self-signed) SSL certificate",
                      "Browsers show 'Your connection is not private' - the certificate is self-signed")
    return None


async def _get(client_args: Dict[str, Any], url: str) -> httpx.Response:
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, headers=HEADERS, **client_args) as client:
        return await client.get(url)


def _browser_status_sync(url: str) -> Optional[int]:
    import primp
    try:
        return primp.Client(impersonate="random", impersonate_os="windows", verify=False, timeout=20,
                            follow_redirects=True).get(url).status_code
    except Exception:
        return None


async def _browser_status(url: str) -> Optional[int]:
    """Status code seen by a client with a real browser's TLS fingerprint. Cloudflare answers some checkers with
    520 while real visitors get the site (measured), so server errors are only trusted when this agrees."""
    return await asyncio.get_running_loop().run_in_executor(None, _browser_status_sync, url)


def _body_issues(res: httpx.Response, business: str = "") -> List[Dict[str, str]]:
    html = res.text or ""
    low = html.lower()
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.get_text(" ", strip=True) if soup.title else "").lower()
    text = soup.get_text(" ", strip=True)
    short = len(text) < 1500  # near-empty page: generic phrases are only trusted here
    out = []

    for marker, msg in _CMS_ERRORS:
        if marker in low:
            out.append(_issue("SITE_ERROR", CRITICAL, "Website shows an error instead of the site", msg))
            break
    if not out and _PHP_ERROR.search(html):
        out.append(_issue("SITE_ERROR", CRITICAL, "Website shows a programming error",
                          "Homepage shows a PHP 'Fatal error ... on line N' message instead of the site"))
    if any(m in low for m in _SUSPENDED) and (short or "suspendedpage.cgi" in low or "suspendedpage" in str(res.url)):
        out.append(_issue("SUSPENDED", CRITICAL, "Hosting suspended / website plan expired",
                          "Visitors see a hosting 'suspended' or 'website expired' page instead of the business site"))
    if (any(t in title for t in _PLACEHOLDER_TITLES) and short) or any(t in low for t in _PLACEHOLDER_TEXT):
        out.append(_issue("PLACEHOLDER", HIGH, "Website never finished (placeholder page)",
                          f"Homepage is only a placeholder: '{(soup.title.get_text(strip=True) if soup.title else text)[:60]}'"))
    spam = _SPAM_WORDS.findall(text)
    if _SPAM_WORDS.search(title) or (_SPAM_TITLE.search(title) and business and not _mentions_business(business, low)):
        # The whole site is about casinos/pills: the domain lapsed and someone else now owns it
        out.append(_issue("DOMAIN_TAKEN", CRITICAL, "Website address now belongs to a spam site",
                          f"The listed website now shows an unrelated spam site ('{soup.title.get_text(strip=True)[:60]}') - "
                          "the domain was lost or hijacked"))
    elif len(spam) >= 3:
        words = ", ".join(sorted({s.lower() for s in spam})[:3])
        out.append(_issue("HACKED", CRITICAL, "Website appears hacked (spam injected)",
                          f"Spam words found on the homepage ({words}) - typical of a hacked site, Google may flag it"))
    elif len(_JAPANESE.findall(text)) > 150 and not _JAPANESE.search(title):
        # English title but Japanese spam in the page = injected; a Japanese title is simply a Japanese website
        out.append(_issue("HACKED", CRITICAL, "Website appears hacked (Japanese spam)",
                          "Homepage contains hundreds of Japanese spam characters - the 'Japanese keyword hack'"))
    if not any(i["code"] == "SITE_ERROR" for i in out) and len(_PHP_WARNING.findall(html)) >= 1:
        out.append(_issue("PHP_WARNINGS", HIGH, "Error messages visible on the homepage",
                          "PHP 'Warning/Deprecated ... on line N' messages are printed on the page visitors see"))
    return out


async def _probe(url: str, business: str = "") -> Dict[str, Any]:
    """One visit. Returns {'issues': [...], 'inconclusive': reason or '', 'url': final url}."""
    host = httpx.URL(url).host
    exists = await domain_exists(host)
    if exists is False:
        alt = host[4:] if host.startswith("www.") else "www." + host
        alt_exists = await domain_exists(alt)
        if alt_exists is True:
            host, url = alt, f"https://{alt}/"
        elif alt_exists is False:
            if not await our_internet_ok():
                return {"issues": [], "inconclusive": "our internet/DNS failed", "url": url}
            return {"issues": [_issue("DOMAIN_GONE", CRITICAL, "Website address no longer exists",
                                      f"{host} does not exist anymore (domain expired or DNS broken) - "
                                      "anyone clicking the website on Google/Maps gets 'This site can't be reached'")],
                    "inconclusive": "", "url": url}
    if exists is None:
        return {"issues": [], "inconclusive": "could not check DNS", "url": url}

    issues: List[Dict[str, str]] = []
    res = None
    try:
        res = await _get({"verify": True}, f"https://{host}/")
    except httpx.ConnectError as e:
        msg = str(e)
        if "certificate" in msg.lower() or "ssl" in msg.lower():
            ssl_issue = _ssl_problem(msg)
            if ssl_issue:
                issues.append(ssl_issue)
            try:
                res = await _get({"verify": False}, f"https://{host}/")
            except Exception:
                res = None
    except (httpx.TimeoutException, httpx.RemoteProtocolError):
        res = None
    except Exception as e:
        return {"issues": [], "inconclusive": f"{type(e).__name__}", "url": url}

    if res is None and not issues:
        # HTTPS did not answer at all - does plain HTTP work? Then browsers mark the site "Not Secure".
        try:
            res = await _get({}, f"http://{host}/")
            if not str(res.url).startswith("https://") and res.status_code < 400:
                issues.append(_issue("NO_HTTPS", HIGH, "No working HTTPS (browser says 'Not Secure')",
                                     "The secure https:// address does not answer; the site only opens on http:// "
                                     "and Chrome labels it 'Not Secure'"))
        except Exception:
            res = None

    if res is None:
        if issues:  # certificate problem already proven
            return {"issues": issues, "inconclusive": "", "url": url}
        if not await our_internet_ok():
            return {"issues": [], "inconclusive": "our internet failed", "url": url}
        return {"issues": [_issue("DOWN", CRITICAL, "Website is down",
                                  "The website did not respond at all (https and http, 20 seconds each)")],
                "inconclusive": "", "url": url}

    final = str(res.url)
    if res.status_code in _SERVER_ERRORS:
        seen = await _browser_status(final)
        if seen is None or seen < 500:
            return {"issues": issues, "inconclusive": "" if issues else
                    f"HTTP {res.status_code} only for our checker (browser got {seen})", "url": final}
        issues.append(_issue("SERVER_ERROR", CRITICAL, f"Website shows server error {res.status_code}",
                             f"The homepage returns HTTP {res.status_code} (server error) - visitors see an error page"))
        return {"issues": issues, "inconclusive": "", "url": final}
    if res.status_code in (404, 410):
        seen = await _browser_status(final)
        if seen is not None and seen < 400:
            return {"issues": issues, "inconclusive": "" if issues else
                    f"HTTP {res.status_code} only for our checker (browser got {seen})", "url": final}
        final_host = httpx.URL(final).host.lower()
        if final_host.endswith("business.site"):
            issues.append(_issue("GOOGLE_SITE_GONE", CRITICAL, "Google shut down this business's website",
                                 "The listed website is a Google 'business.site' page - Google switched all of those "
                                 "off in 2024, so the website link on the listing now shows an error"))
        elif final_host.endswith(_STORE_HOSTS):
            issues.append(_issue("STORE_CLOSED", HIGH, "Website/store on a builder no longer exists",
                                 f"The listed {final_host} page returns 'not found' - the builder site was deleted or unpublished"))
        else:
            issues.append(_issue("HOME_404", CRITICAL, "Homepage not found (404)",
                                 f"The homepage itself returns 'page not found' (HTTP {res.status_code})"))
        return {"issues": issues, "inconclusive": "", "url": final}
    if res.status_code in _BLOCKED_4XX or res.status_code >= 400:
        return {"issues": issues, "inconclusive": "" if issues else f"blocked our checker (HTTP {res.status_code})", "url": final}

    low = (res.text or "").lower()
    if res.status_code == 202 or any(m in low for m in _CHALLENGE_MARKERS):
        return {"issues": issues, "inconclusive": "" if issues else "bot-challenge page", "url": final}
    if any(m in low for m in _PARKED_MARKERS):
        # A for-sale page means the listed address may not be this business's site at all - don't claim anything
        return {"issues": [], "inconclusive": "parked / for-sale domain", "url": final}
    issues += _body_issues(res, business)
    return {"issues": issues, "inconclusive": "", "url": final}


async def check_site(url: str, business: str = "") -> Dict[str, Any]:
    """
    Returns {'status': 'emergency' | 'ok' | 'inconclusive', 'severity', 'issues', 'url', 'note'}.
    A problem is only reported when a second visit RECHECK_DELAY seconds later shows the same problem
    (server errors / outages: also a third visit LONG_RECHECK_DELAY seconds later).
    """
    url = (url or "").strip()
    if not url:
        return {"status": "inconclusive", "severity": "", "issues": [], "url": "", "note": "no website"}
    if not url.startswith("http"):
        url = "https://" + url
    if httpx.URL(url).host.lower().endswith(_SKIP_HOSTS):
        return {"status": "inconclusive", "severity": "", "tier": "", "issues": [], "url": url,
                "note": "government / education site - not a sales prospect"}
    first = await _probe(url, business)
    if not first["issues"]:
        return {"status": "inconclusive" if first["inconclusive"] else "ok", "severity": "", "tier": "", "issues": [],
                "url": first["url"], "note": first["inconclusive"]}
    await asyncio.sleep(RECHECK_DELAY)
    second = await _probe(url, business)
    again = {i["code"] for i in second["issues"]}
    confirmed = [i for i in first["issues"] if i["code"] in again]
    if any(i["code"] in TRANSIENT_CODES for i in confirmed):
        await asyncio.sleep(LONG_RECHECK_DELAY)
        third = {i["code"] for i in (await _probe(url, business))["issues"]}
        confirmed = [i for i in confirmed if i["code"] not in TRANSIENT_CODES or i["code"] in third]
    if not confirmed:
        return {"status": "ok", "severity": "", "tier": "", "issues": [], "url": first["url"],
                "note": "problem seen once but not on the re-check - not reported"}
    severity = CRITICAL if any(i["severity"] == CRITICAL for i in confirmed) else HIGH
    tier = "verify" if all(i["code"] in VERIFY_CODES for i in confirmed) else "hot"
    return {"status": "emergency", "severity": severity, "tier": tier, "issues": confirmed, "url": first["url"], "note": ""}


def opening_line(business: str, site: str, issue: Dict[str, str]) -> str:
    """A first sentence for the call/e-mail, built only from the confirmed problem."""
    host = httpx.URL(site if site.startswith("http") else "https://" + site).host if site else "your website"
    lines = {
        "DOMAIN_GONE": f"I tried to open {host} from your Google/Maps listing and it says 'This site can't be reached' - "
                       f"customers who click your website hit a dead end.",
        "DOWN": f"I tried to visit {host} a few times today and it doesn't load at all.",
        "SSL_EXPIRED": f"When I open {host}, Chrome shows a big 'Your connection is not private' warning - "
                       f"your security certificate has expired, so most visitors turn back.",
        "SSL_WRONG_NAME": f"When I open {host}, Chrome shows a 'Your connection is not private' warning - "
                          f"the security certificate is set up for a different site.",
        "SSL_SELF_SIGNED": f"When I open {host}, Chrome shows a 'Your connection is not private' warning.",
        "NO_HTTPS": f"{host} only opens as 'Not Secure' in Chrome - the secure https version isn't working.",
        "SERVER_ERROR": f"{host} is showing a server error page instead of your website right now.",
        "HOME_404": f"Your homepage {host} shows 'page not found' instead of your website.",
        "GOOGLE_SITE_GONE": f"The website on your Google listing ({host}) no longer works - Google shut down all "
                            f"business.site websites, so customers clicking 'Website' get an error.",
        "STORE_CLOSED": f"The website link on your listing ({host}) shows 'page not found'.",
        "DOMAIN_TAKEN": f"The website on your Google/Maps listing ({host}) now opens a casino/spam site - "
                        f"it looks like the domain was lost, and customers clicking it see that instead of you.",
        "SITE_ERROR": f"{host} is showing an error message instead of your website right now.",
        "SUSPENDED": f"{host} is showing a hosting 'suspended / expired' page instead of your website.",
        "PLACEHOLDER": f"{host} only shows a placeholder page - there's no real website there yet.",
        "HACKED": f"I noticed spam content (casino/pharma links) on {host} - it looks like the site has been hacked, "
                  f"and Google can flag or drop sites like that.",
        "PHP_WARNINGS": f"{host} is printing technical error messages at the top of the page visitors see.",
    }
    return f"Hi, is this {business}? {lines.get(issue['code'], issue['evidence'])} I fix this kind of problem quickly - can I help?"
