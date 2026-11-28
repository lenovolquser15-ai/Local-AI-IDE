"""Глобальный веб-поиск: несколько движков и вертикальные базы.

Один поисковик перестал справляться: то отдаёт «anomaly», то пустую выдачу, то капчу.
Здесь движки разных провайдеров опрашиваются параллельно (внутри одного провайдера —
последовательно, чтобы не ловить капчу всем семейством сразу), результаты склеиваются
через reciprocal rank fusion и дедуплицируются, а вертикальные API (Wikipedia,
StackOverflow, GitHub, arXiv, npm, PyPI, Hacker News) добирают выдачу, когда поисковик
молчит. Каждый источник изолирован: его ошибка не роняет поиск, а попадает в отчёт
об источниках. Успешные ответы кэшируются на CACHE_TTL, отказавший движок отдыхает
COOLDOWN_* секунд — повторные запросы агента не добивают rate-limit.
"""
import base64
import copy
import json
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from html import unescape as html_unescape

from . import netio

DEFAULT_TIMEOUT = 20.0

CACHE_TTL = 600.0
CACHE_MAX = 128
COOLDOWN_BLOCKED = 300.0
COOLDOWN_ERROR = 60.0
RRF_K = 60

_state_lock = threading.Lock()
_cache = {}
_cooldown = {}


def reset_state():
    """Сброс кэша и кулдаунов (для тестов)."""
    with _state_lock:
        _cache.clear()
        _cooldown.clear()


def _cache_get(key):
    now = time.monotonic()
    with _state_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return copy.deepcopy(hit[1])
        _cache.pop(key, None)
    return None


def _cache_put(key, result):
    now = time.monotonic()
    with _state_lock:
        for stale in [k for k, v in _cache.items() if v[0] <= now]:
            _cache.pop(stale, None)
        while len(_cache) >= CACHE_MAX:
            _cache.pop(next(iter(_cache)))
        _cache[key] = (now + CACHE_TTL, copy.deepcopy(result))


def _cooldown_left(name):
    with _state_lock:
        return max(0.0, _cooldown.get(name, 0.0) - time.monotonic())


def _cooldown_set(name, exc):
    text = str(exc).lower()
    blocked = any(w in text for w in ("anomaly", "captcha", "капча", "заглушк", "unusual traffic"))
    with _state_lock:
        _cooldown[name] = time.monotonic() + (COOLDOWN_BLOCKED if blocked else COOLDOWN_ERROR)


def _fetch(url, timeout=DEFAULT_TIMEOUT, headers=None, data=None):
    """Единая точка выхода в сеть — её подменяют в тестах."""
    res = netio.request("GET" if data is None else "POST", url, headers=headers, data=data,
                        timeout=timeout, max_bytes=3_000_000)
    if res["status"] >= 400:
        raise RuntimeError("HTTP %s" % res["status"])
    return res.get("text") or ""


def _clean(text, limit=400):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html_unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _norm_url(url):
    """Ключ для дедупа: без схемы, www и завершающего слэша."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    host = (parsed.netloc or "").lower().replace("www.", "")
    path = (parsed.path or "/").rstrip("/") or "/"
    return host + path + (("?" + parsed.query) if parsed.query else "")


def _item(title, url, snippet="", source=""):
    return {"title": _clean(title, 300) or url, "url": url,
            "snippet": _clean(snippet, 500), "source": source}


def _bing_url(href):
    """Bing прячет адрес в base64-параметре u=a1<base64url> редиректа ck/a."""
    if "bing.com/ck/a" not in href:
        return href
    match = re.search(r"[?&]u=a1([A-Za-z0-9_\-]+)", href)
    if not match:
        return href
    raw = match.group(1)
    try:
        padded = raw + "=" * (-len(raw) % 4)
        return base64.urlsafe_b64decode(padded).decode("utf-8", "replace")
    except Exception:
        return href


# ---------- поисковики ----------

STOPWORDS = {
    "что", "как", "где", "кто", "это", "для", "или", "а", "и", "не", "в", "на", "с", "по",
    "the", "and", "for", "what", "how", "why", "when", "which", "with", "you", "are",
    "does", "into", "from", "your", "can", "best", "near", "mean", "use", "using",
}

EOL_PRODUCTS = {
    "python": "python", "nodejs": "nodejs", "node": "nodejs", "django": "django",
    "laravel": "laravel", "php": "php", "ruby": "ruby", "rails": "rails",
    "openjdk": "openjdk", "jdk": "openjdk", "java": "openjdk", "mysql": "mysql",
    "postgresql": "postgresql", "postgres": "postgresql", "mongodb": "mongodb",
    "ubuntu": "ubuntu", "debian": "debian", "dotnet": "dotnet", "nginx": "nginx",
    "apache": "apache-http-server", "elasticsearch": "elasticsearch", "redis": "redis",
    "kubernetes": "kubernetes", "docker": "docker", "terraform": "terraform",
    "gcc": "gcc", "chromium": "chromium", "chrome": "chromium", "firefox": "firefox",
    "windows": "windows", "android": "android", "ios": "ios", "macos": "macos",
}


CONVERSATIONAL_PREFIXES = (
    r"^(?:пожалуйста|плиз|please)[,\s]+",
    r"^(?:найди|поищи|поискать|глянь|посмотри|проверь|пробей)\s+(?:в|по)?\s*(?:гугл[еа]?|яндекс[еа]?|интернет[еа]?|сет[ие]|поиск[еа]?)?[,\s:]*",
    r"^(?:погугли|загугли|прогугли)[,\s:]*",
    r"^(?:найди|поищи)\s+(?:мне|нам|для меня)?[,\s:]*",
    r"^(?:search\s+for|find\s+me|find|google\s+for|google)[,\s:]*",
    r"^(?:подскажи|расскажи|скажи|объясни)[,\s:]+(?:как|что|где|почему)?\s*",
    r"^(?:как\s+исправить\s+ошибку|как\s+исправить|как\s+починить|как\s+решить\s+проблему\s+с|как\s+решить)[,\s:]*",
    r"^(?:ошибка|error)[,\s:]+",
)


def clean_query(q):
    """Очищает поисковый запрос от разговорных фраз ('найди в гугле', 'пожалуйста', 'как исправить ошибку')."""
    orig = (q or "").strip()
    cur = orig
    changed = True
    while changed:
        changed = False
        for pat in CONVERSATIONAL_PREFIXES:
            sub = re.sub(pat, "", cur, flags=re.I).strip()
            if sub and sub != cur:
                cur = sub
                changed = True
    cur = re.sub(r"[\?!.,:;]+$", "", cur).strip()
    return cur if len(cur) >= 2 else orig


def _tokens(query):
    """Значимые слова запроса: длинные или заглавные аббревиатуры, без служебных."""
    out = []
    for raw_word in re.findall(r"\w+", query or ""):
        word = raw_word.lower()
        if len(word) < 3 and not (len(raw_word) == 2 and raw_word.isupper()):
            continue
        if word in STOPWORDS:
            continue
        out.append(word)
    return out


def _words(text):
    return re.findall(r"\w+", (text or "").lower())


def _hit(token, words):
    """Совпадает ли значимое слово запроса со словом выдачи."""
    t_len = len(token)
    for word in words:
        if word == token:
            return True
        w_len = len(word)
        min_len = min(t_len, w_len)
        max_len = max(t_len, w_len)
        if max_len - min_len <= 3 and min_len >= 4:
            stem_len = max(4, min_len - (1 if min_len <= 5 else 2))
            if token[:stem_len] == word[:stem_len]:
                return True
        elif t_len >= 6 and w_len >= 4:
            if word[:5] == token[:5]:
                return True
    return False


def _relevant(items, query):
    """Отсекает выдачу, не относящуюся к запросу, и ставит точные совпадения выше."""
    tokens = _tokens(query)
    if not tokens:
        return items
    scored = []
    for item in items:
        strong = _words(item.get("title"))
        try:
            parsed = urllib.parse.urlsplit(item.get("url") or "")
            host = (parsed.netloc or "").lower().replace("www.", "")
        except Exception:
            host = ""
        strong += _words(host)
        weak = _words(item.get("snippet"))
        score = 0
        for token in tokens:
            if _hit(token, strong):
                score += 2
            elif _hit(token, weak):
                score += 1
        if score:
            scored.append((score, item))
    scored.sort(key=lambda pair: -pair[0])
    return [item for _, item in scored]


def _blocked(html):
    """DuckDuckGo на частые запросы отдаёт страницу-заглушку с фальшивыми результатами."""
    low = (html or "").lower()
    return "anomaly" in low or "captcha" in low or "unusual traffic" in low


def duckduckgo(query, count=8, timeout=DEFAULT_TIMEOUT):
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query, "kl": "wt-wt"})
    html = _fetch(url, timeout)
    if _blocked(html):
        html = _fetch("https://duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query}), timeout)
    if _blocked(html):
        raise RuntimeError("duckduckgo отдал заглушку (anomaly) — запрос для него слишком частый")
    results = []
    for match in re.finditer(
        r'<a[^>]+class="result__a"[^>]*href="(?P<href>[^"]+)"[^>]*>(?P<title>.*?)</a>'
        r'(?P<rest>.*?)(?=<a[^>]+class="result__a"|<div class="nav-link|$)',
        html, re.S,
    ):
        href = html_unescape(match.group("href"))
        target = href
        if "uddg=" in href:
            found = re.search(r"[?&]uddg=([^&]+)", href)
            if found:
                target = urllib.parse.unquote(found.group(1))
        snippet = ""
        snip = re.search(r'class="result__snippet"[^>]*>(.*?)</(?:a|div)>', match.group("rest") or "", re.S)
        if snip:
            snippet = html_unescape(snip.group(1))
        if target.startswith("//"):
            target = "https:" + target
        if target.startswith("http"):
            results.append(_item(match.group("title"), target, snippet, "duckduckgo"))
        if len(results) >= count:
            break
    if not results:
        raise RuntimeError("duckduckgo не вернул результатов")
    return results


def ddg_lite(query, count=8, timeout=DEFAULT_TIMEOUT):
    html = _fetch("https://lite.duckduckgo.com/lite/?" + urllib.parse.urlencode({"q": query}), timeout)
    if _blocked(html):
        raise RuntimeError("duckduckgo lite отдал заглушку (anomaly)")
    results = []
    for match in re.finditer(r"<a\b[^>]*>(?P<title>.*?)</a>(?P<rest>.*?)(?=<a\b[^>]*class=['\"]result-link|\Z)",
                             html, re.S | re.I):
        tag = match.group(0)[:match.group(0).find(">") + 1]
        if "result-link" not in tag:
            continue
        href = re.search(r"href=['\"]([^'\"]+)['\"]", tag)
        if not href:
            continue
        target = html_unescape(href.group(1))
        if "uddg=" in target:
            found = re.search(r"[?&]uddg=([^&]+)", target)
            if found:
                target = urllib.parse.unquote(found.group(1))
        if target.startswith("//"):
            target = "https:" + target
        snippet = ""
        snip = re.search(r"class=['\"]result-snippet['\"][^>]*>(.*?)</td>", match.group("rest") or "", re.S)
        if snip:
            snippet = html_unescape(snip.group(1))
        if target.startswith("http"):
            results.append(_item(match.group("title"), target, snippet, "ddg_lite"))
        if len(results) >= count:
            break
    if not results:
        raise RuntimeError("duckduckgo lite не вернул результатов")
    return results


def bing(query, count=8, timeout=DEFAULT_TIMEOUT):
    url = "https://www.bing.com/search?" + urllib.parse.urlencode({"q": query, "count": max(10, count)})
    html = _fetch(url, timeout)
    results = []
    for block in re.findall(r'<li class="b_algo".*?(?=<li class="b_algo"|</ol>|\Z)', html, re.S):
        head = re.search(r"<h2>(.*?)</h2>", block, re.S)
        if not head:
            continue
        link = re.search(r'<a[^>]+href="([^"]+)"', head.group(1))
        if not link:
            continue
        target = _bing_url(html_unescape(link.group(1)))
        title = re.sub(r"<[^>]+>", "", head.group(1))
        snippet = ""
        snip = re.search(r'<p[^>]*>(.*?)</p>', block, re.S)
        if snip:
            snippet = snip.group(1)
        if target.startswith("http"):
            results.append(_item(title, target, snippet, "bing"))
        if len(results) >= count:
            break
    if not results:
        raise RuntimeError("bing не вернул результатов")
    return results


def rightdao(query, count=8, timeout=DEFAULT_TIMEOUT):
    """Right Dao — независимый индекс, не блокирует по частоте запросов."""
    html = _fetch("https://rightdao.com/search?" + urllib.parse.urlencode({"q": query}), timeout)
    results = []
    for block in re.findall(r'<div class="item".*?(?=<div class="item"|<div class="niche"|\Z)', html, re.S):
        head = re.search(r'<div class="title">.*?<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not head:
            continue
        target = html_unescape(head.group(1))
        title = re.sub(r"<[^>]+>", " ", head.group(2))
        snippet = ""
        desc = re.search(r'<div class="description">(.*?)</div>', block, re.S)
        if desc:
            snippet = desc.group(1)
        if target.startswith("http"):
            results.append(_item(title, target, snippet, "rightdao"))
        if len(results) >= count:
            break
    if not results:
        raise RuntimeError("rightdao не вернул результатов")
    return results


CAMOUFOX_JS = """(() => Array.from(document.querySelectorAll('.result')).slice(0, 25)
  .map((row) => {
    const link = row.querySelector('.result__a');
    if (!link) return null;
    const snip = row.querySelector('.result__snippet');
    return {title: link.textContent.trim(), url: link.href,
            snippet: snip ? snip.textContent.trim() : ''};
  }).filter(Boolean))()"""


def _ddg_target(href):
    if "uddg=" in href:
        found = re.search(r"[?&]uddg=([^&]+)", href)
        if found:
            href = urllib.parse.unquote(found.group(1))
    if href.startswith("//"):
        href = "https:" + href
    return href


def camoufox(query, count=8, timeout=DEFAULT_TIMEOUT):
    """Stealth-браузер Camoufox: открывает DuckDuckGo настоящим Firefox с подменённым
    отпечатком. Последний запасной движок, когда обычные запросы ловят капчу или 403."""
    from . import camoufox_browser
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query, "kl": "wt-wt"})
    try:
        session = camoufox_browser.get_session()
        session.open(url, cfg={"camoufox_headless": True})
        raw = session.evaluate(CAMOUFOX_JS) or {}
    except ImportError as exc:
        raise RuntimeError("Camoufox не установлен: pip install camoufox playwright (%s)" % exc)
    rows = raw.get("result") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise RuntimeError("camoufox: не удалось разобрать выдачу")
    results = []
    for row in rows:
        target = _ddg_target(str(row.get("url") or ""))
        if target.startswith("http"):
            results.append(_item(row.get("title") or "", target,
                                 row.get("snippet") or "", "camoufox"))
        if len(results) >= count:
            break
    if not results:
        raise RuntimeError("camoufox: выдача пустая (капча или блокировка DuckDuckGo)")
    return results


OBSCURA_BING_JS = """(() => {
    const out = [];
    for (const el of document.querySelectorAll('li.b_algo')) {
        const a = el.querySelector('h2 a');
        if (!a) continue;
        const p = el.querySelector('.b_caption p, p');
        out.push({
            title: (a.textContent || '').trim(),
            url: a.getAttribute('href') || '',
            snippet: p ? (p.textContent || '').trim() : ''
        });
    }
    return out;
})()"""


def obscura(query, count=8, timeout=DEFAULT_TIMEOUT, cfg=None):
    """Легковесный Rust stealth-браузер Obscura (CDP, --stealth): мгновенный старт,
    рандомизация отпечатков и обход блокировок без тяжелого Chromium/Firefox."""
    from . import obscura_browser
    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query, "kl": "wt-wt"})
    session = obscura_browser.get_session()
    session.open(url, cfg=cfg or {})
    raw = session.evaluate(CAMOUFOX_JS, cfg=cfg or {}) or {}
    rows = raw.get("result") if isinstance(raw, dict) else raw
    results = []
    if isinstance(rows, list):
        for row in rows:
            target = _ddg_target(str(row.get("url") or ""))
            if target.startswith("http"):
                results.append(_item(row.get("title") or "", target,
                                     row.get("snippet") or "", "obscura"))
            if len(results) >= count:
                break

    if not results:
        # Резервный проход через Bing внутри того же stealth-инстанса Obscura
        bing_url = "https://www.bing.com/search?" + urllib.parse.urlencode({"q": query, "count": count})
        session.open(bing_url, cfg=cfg or {})
        raw_b = session.evaluate(OBSCURA_BING_JS, cfg=cfg or {}) or {}
        rows_b = raw_b.get("result") if isinstance(raw_b, dict) else raw_b
        if isinstance(rows_b, list):
            for row in rows_b:
                target = _bing_url(str(row.get("url") or ""))
                if target.startswith("http"):
                    results.append(_item(row.get("title") or "", target,
                                         row.get("snippet") or "", "obscura"))
                if len(results) >= count:
                    break

    if not results:
        raise RuntimeError("obscura: выдача пустая (капча или блокировка)")
    return results


def _obscura_engine(cfg):
    def _obscura(query, count=8, timeout=DEFAULT_TIMEOUT):
        return obscura(query, count=count, timeout=timeout, cfg=cfg)
    _obscura.__name__ = "obscura"
    return _obscura


def find_system_browser():
    """Найти любой установленный Chromium/системный браузер на устройстве (Chrome, Edge, Brave, Yandex, Opera, Chromium)."""
    import os
    import shutil
    for cmd in ("chrome", "google-chrome", "msedge", "brave", "chromium", "chromium-browser", "opera"):
        found = shutil.which(cmd)
        if found:
            return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    prog_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    prog_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    candidates = [
        os.path.join(prog_files, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(prog_x86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(prog_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(prog_files, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(local_app, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        os.path.join(prog_files, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        os.path.join(local_app, "Yandex", "YandexBrowser", "Application", "browser.exe"),
        os.path.join(local_app, "Programs", "Opera", "opera.exe"),
        os.path.join(local_app, "Chromium", "Application", "chrome.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _parse_browser_search_html(html_text, count=8, source="system_browser"):
    """Извлекает результаты поиска из DOM-выдачи DuckDuckGo или Bing."""
    results = []
    if not html_text:
        return results
    # 1. DuckDuckGo HTML / Lite / React DOM
    for match in re.finditer(
        r'<a[^>]+(?:class="[^"]*result__a[^"]*"|data-testid="result-title-a")[^>]*href="(?P<href>[^"]+)"[^>]*>(?P<title>.*?)</a>',
        html_text, re.S | re.I,
    ):
        href = html_unescape(match.group("href"))
        target = href
        if "uddg=" in href:
            found = re.search(r"[?&]uddg=([^&]+)", href)
            if found:
                target = urllib.parse.unquote(found.group(1))
        if target.startswith("http") and "duckduckgo.com" not in target:
            results.append(_item(match.group("title"), target, "", source))
        if len(results) >= count:
            return results
    # 2. Bing DOM (<li class="b_algo"><h2><a href="...">)
    for match in re.finditer(
        r'<li[^>]+class="[^"]*b_algo[^"]*"[^>]*>.*?<h2[^>]*>\s*<a[^>]+href="(?P<href>[^"]+)"[^>]*>(?P<title>.*?)</a>(.*?)</li>',
        html_text, re.S | re.I,
    ):
        target = _bing_url(html_unescape(match.group("href")))
        snip_m = re.search(r"<p[^>]*>(.*?)</p>", match.group(3), re.S | re.I)
        snippet = snip_m.group(1) if snip_m else ""
        if target.startswith("http"):
            results.append(_item(match.group("title"), target, snippet, source))
        if len(results) >= count:
            return results
    return results


def system_browser(query, count=8, timeout=DEFAULT_TIMEOUT):
    """Вторичный эшелон поиска: любой установленный браузер на устройстве (Chrome / Edge / Brave / Yandex / Opera)."""
    import os
    import subprocess
    exe = find_system_browser()
    if not exe:
        raise RuntimeError("системный браузер (Chrome/Edge/Brave/Yandex) не найден на устройстве")
    flags = 0x08000000 if os.name == "nt" else 0
    urls = [
        "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query, "kl": "wt-wt"}),
        "https://www.bing.com/search?" + urllib.parse.urlencode({"q": query, "count": count}),
    ]
    last_err = ""
    for url in urls:
        try:
            cmd = [
                exe,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--dump-dom",
                url,
            ]
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=max(10.0, min(float(timeout or 15.0), 25.0)),
                creationflags=flags,
            )
            html_out = (proc.stdout or b"").decode("utf-8", "replace")
            if html_out and not _blocked(html_out):
                items = _parse_browser_search_html(html_out, count=count, source="system_browser")
                if items:
                    return items
        except Exception as exc:
            last_err = str(exc)
    raise RuntimeError("system_browser (%s): пустая выдача%s" % (os.path.basename(exe), (": " + last_err) if last_err else ""))


def searxng(query, count=8, timeout=DEFAULT_TIMEOUT, base_url="http://127.0.0.1:8080"):
    """Свой инстанс SearXNG: агрегирует десятки движков с твоего IP, без общих лимитов.
    Включается галочкой в настройках; инстанс должен отдавать JSON (search.formats)."""
    url = (base_url or "").rstrip("/") + "/search?" + urllib.parse.urlencode({
        "q": query, "format": "json", "pageno": 1})
    text = _fetch(url, timeout)
    try:
        data = json.loads(text)
    except ValueError:
        raise RuntimeError("searxng вернул не JSON — включи search.formats: [html, json] в settings.yml инстанса")
    results = []
    for row in data.get("results") or []:
        if row.get("url"):
            results.append(_item(row.get("title") or "", row["url"], row.get("content") or "", "searxng"))
        if len(results) >= count:
            break
    if not results:
        raise RuntimeError("searxng не вернул результатов")
    return results


def _searxng_engine(base_url):
    def fn(query, count=8, timeout=DEFAULT_TIMEOUT):
        return searxng(query, count, timeout, base_url=base_url)
    fn.__name__ = "searxng"
    return fn


# ---------- вертикальные базы ----------

def ddg_ia(query, count=5, timeout=DEFAULT_TIMEOUT):
    """Instant Answer API DuckDuckGo — короткий ответ и смежные темы.
    Работает, когда HTML-выдача отдаёт заглушку."""
    url = "https://api.duckduckgo.com/?" + urllib.parse.urlencode({
        "q": query, "format": "json", "no_html": 1, "skip_disambig": 1})
    data = json.loads(_fetch(url, timeout))
    results = []
    abstract = (data.get("AbstractText") or "").strip()
    if abstract:
        link = data.get("AbstractURL") or "https://duckduckgo.com/?q=%s" % urllib.parse.quote(query)
        results.append(_item(data.get("Heading") or query, link, abstract, "duckduckgo:ia"))
    for key, label in (("Definition", "definition"), ("Answer", "answer")):
        text = (data.get(key) or "").strip()
        if text:
            link = data.get(key + "URL") or "https://duckduckgo.com/?q=%s" % urllib.parse.quote(query)
            results.append(_item("%s: %s" % (label, text[:120]), link, text, "duckduckgo:ia"))
    for topic in data.get("RelatedTopics") or []:
        if topic.get("FirstURL"):
            results.append(_item(topic.get("Text") or "", topic["FirstURL"], "", "duckduckgo:ia"))
        for sub in topic.get("Topics") or []:
            if sub.get("FirstURL"):
                results.append(_item(sub.get("Text") or "", sub["FirstURL"], "", "duckduckgo:ia"))
        if len(results) >= count:
            break
    if not results:
        raise RuntimeError("duckduckgo (instant answer) не нашёл ничего")
    return results[:count]


def versions(query, count=5, timeout=DEFAULT_TIMEOUT):
    """Версии и сроки поддержки продуктов (endoflife.date): «последняя версия Python»."""
    words = re.findall(r"\w+", (query or "").lower().replace(".", " ").replace("_", " "))
    product = None
    for name in sorted(EOL_PRODUCTS, key=len, reverse=True):
        if all(part in words for part in name.split()):
            product = EOL_PRODUCTS[name]
            break
    if not product:
        raise RuntimeError("не понял, о каком продукте спросили версию")
    data = json.loads(_fetch("https://endoflife.date/api/%s.json" % product, timeout))
    results = []
    for row in data[:count]:
        latest = row.get("latest") or row.get("cycle")
        title = "%s %s" % (product, latest)
        parts = []
        if row.get("releaseDate"):
            parts.append("вышел %s" % row["releaseDate"])
        if row.get("eol"):
            parts.append("поддержка до %s" % row["eol"])
        if row.get("lts"):
            parts.append("LTS")
        results.append(_item(title, "https://endoflife.date/%s" % product,
                             ", ".join(parts), "versions"))
    if not results:
        raise RuntimeError("endoflife.date не знает такого продукта")
    return results


def habr(query, count=5, timeout=DEFAULT_TIMEOUT):
    """Поиск по Хабру (habr.com) через официальную RSS-ленту поиска."""
    url = "https://habr.com/ru/rss/search/?" + urllib.parse.urlencode({"q": query, "fl": "ru"})
    xml = _fetch(url, timeout)
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(xml)
    except Exception as exc:
        raise RuntimeError("ошибка разбора habr rss: %s" % exc)
    results = []
    for item in root.findall(".//item"):
        title = item.find("title").text if item.find("title") is not None else ""
        link = item.find("link").text if item.find("link") is not None else ""
        desc = item.find("description").text if item.find("description") is not None else ""
        if not title or not link:
            continue
        clean_url = link.split("?")[0]
        results.append(_item(title, clean_url, desc, "habr"))
        if len(results) >= count:
            break
    if not results:
        raise RuntimeError("habr не нашёл ничего")
    return results


def wikipedia(query, count=5, timeout=DEFAULT_TIMEOUT):
    results = []
    for lang in ("ru", "en"):
        url = "https://%s.wikipedia.org/w/api.php?" % lang + urllib.parse.urlencode({
            "action": "query", "list": "search", "srsearch": query, "format": "json",
            "srlimit": count, "utf8": 1})
        try:
            data = json.loads(_fetch(url, timeout))
        except Exception:
            continue
        for item in (data.get("query") or {}).get("search") or []:
            title = item.get("title") or ""
            link = "https://%s.wikipedia.org/wiki/%s" % (lang, urllib.parse.quote(title.replace(" ", "_")))
            results.append(_item(title, link, item.get("snippet") or "", "wikipedia:" + lang))
        if results:
            break
    if not results:
        raise RuntimeError("wikipedia не нашла ничего")
    return results


def stackexchange(query, count=5, timeout=DEFAULT_TIMEOUT):
    url = "https://api.stackexchange.com/2.3/search/advanced?" + urllib.parse.urlencode({
        "order": "desc", "sort": "relevance", "q": query, "site": "stackoverflow",
        "pagesize": count, "filter": "default"})
    data = json.loads(_fetch(url, timeout))
    results = []
    for item in data.get("items") or []:
        results.append(_item(item.get("title") or "", item.get("link") or "",
                             item.get("body") or "", "stackoverflow"))
    if not results:
        raise RuntimeError("stackoverflow не нашёл ничего")
    return results


def github(query, count=5, timeout=DEFAULT_TIMEOUT):
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode({
        "q": query, "per_page": count})
    text = _fetch(url, timeout, headers={"accept": "application/vnd.github+json"})
    data = json.loads(text)
    results = []
    for item in data.get("items") or []:
        snippet = item.get("description") or ""
        if item.get("stargazers_count"):
            snippet = "%s ★%s" % (snippet, item["stargazers_count"])
        results.append(_item(item.get("full_name") or "", item.get("html_url") or "",
                             snippet, "github"))
    if not results:
        raise RuntimeError("github не нашёл ничего")
    return results


def arxiv(query, count=5, timeout=DEFAULT_TIMEOUT):
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode({
        "search_query": "all:%s" % query, "max_results": count})
    xml = _fetch(url, timeout)
    results = []
    for entry in re.findall(r"<entry>(.*?)</entry>", xml, re.S):
        title = re.search(r"<title>(.*?)</title>", entry, re.S)
        link = re.search(r'<id>(.*?)</id>', entry, re.S)
        summary = re.search(r"<summary>(.*?)</summary>", entry, re.S)
        if not title or not link:
            continue
        results.append(_item(title.group(1), link.group(1).strip(), summary.group(1) if summary else "", "arxiv"))
        if len(results) >= count:
            break
    if not results:
        raise RuntimeError("arxiv не нашёл ничего")
    return results


def npm(query, count=5, timeout=DEFAULT_TIMEOUT):
    url = "https://registry.npmjs.org/-/v1/search?" + urllib.parse.urlencode({
        "text": query, "size": count})
    data = json.loads(_fetch(url, timeout))
    results = []
    for obj in data.get("objects") or []:
        pkg = obj.get("package") or {}
        links = (pkg.get("links") or obj.get("links") or {})
        url = links.get("npm") or ("https://www.npmjs.com/package/%s" % pkg.get("name") or "")
        results.append(_item(pkg.get("name") or "", url,
                             "%s %s" % (pkg.get("description") or "", pkg.get("version") or ""), "npm"))
    if not results:
        raise RuntimeError("npm не нашёл ничего")
    return results


def pypi(query, count=5, timeout=DEFAULT_TIMEOUT):
    name = re.sub(r"[^A-Za-z0-9._-]", "", (query or "").strip().split()[0] if query else "")
    if not name:
        raise RuntimeError("пустое имя пакета")
    try:
        data = json.loads(_fetch("https://pypi.org/pypi/%s/json" % name, timeout))
    except Exception:
        return [_item(query, "https://pypi.org/search/?q=%s" % urllib.parse.quote(query),
                      "Поиск пакетов на PyPI", "pypi")]
    info = data.get("info") or {}
    results = [_item(info.get("name") or name, info.get("package_url") or
                     "https://pypi.org/project/%s/" % name,
                     "%s %s" % (info.get("summary") or "", info.get("version") or ""), "pypi")]
    for url in (info.get("project_urls") or {}).values():
        if isinstance(url, str) and url.startswith("http"):
            results.append(_item(info.get("name") or name, url, info.get("summary") or "", "pypi"))
            break
    return results


def hackernews(query, count=5, timeout=DEFAULT_TIMEOUT):
    url = "https://hn.algolia.com/api/v1/search?" + urllib.parse.urlencode({
        "query": query, "hitsPerPage": count})
    data = json.loads(_fetch(url, timeout))
    results = []
    for hit in data.get("hits") or []:
        link = hit.get("url") or ("https://news.ycombinator.com/item?id=%s" % hit.get("objectID"))
        snippet = hit.get("story_text") or ""
        if hit.get("points"):
            snippet = "%s ★%s" % (snippet, hit["points"])
        results.append(_item(hit.get("title") or hit.get("story_title") or "", link, snippet, "hackernews"))
    if not results:
        raise RuntimeError("hackernews не нашёл ничего")
    return results


# 3-уровневая иерархия поиска LocalHarness:
# 1-й сорт (основные): специализированные агентные браузеры Camoufox и Obscura
# 2-й сорт (вторичные): любой установленный браузер на устройстве (Chrome / Edge / Brave / Yandex / Opera)
# 3-й сорт (резерв): HTTP-движки без браузера (DuckDuckGo, Bing, RightDao) и вертикальные API
PRIMARY_BROWSERS = [camoufox, obscura]
SECONDARY_BROWSERS = [system_browser]
GENERAL = [duckduckgo, ddg_lite, bing, rightdao]
STEALTH = [obscura, camoufox]
VERTICALS = [ddg_ia, versions, habr, wikipedia, stackexchange, github, hackernews, arxiv, npm, pypi]
ENGINES = {fn.__name__: fn for fn in PRIMARY_BROWSERS + SECONDARY_BROWSERS + GENERAL + VERTICALS}
ALIASES = {"ddg": "duckduckgo", "duckduckgo_html": "duckduckgo", "lite": "ddg_lite",
           "so": "stackexchange", "stack": "stackexchange", "stackoverflow": "stackexchange",
           "wiki": "wikipedia", "hn": "hackernews", "pypi": "pypi", "npm": "npm",
           "github": "github", "arxiv": "arxiv", "bing": "bing", "rightdao": "rightdao",
           "ddg_ia": "ddg_ia", "ia": "ddg_ia", "versions": "versions", "eol": "versions",
           "version": "versions", "habr": "habr", "хабр": "habr", "habrahabr": "habr",
           "obscura": "obscura", "обскура": "obscura", "rustbrowser": "obscura",
           "camoufox": "camoufox", "stealth": "camoufox", "firefox": "camoufox",
           "камофокс": "camoufox",
           "system_browser": "system_browser", "browser": "system_browser",
           "chrome": "system_browser", "edge": "system_browser", "браузер": "system_browser"}


def engine_names():
    return sorted(ENGINES)


def _norm_engine(name):
    """«Right Dao», «right-dao», «DDG Lite», «Хабр» — одно и то же имя движка."""
    return re.sub(r"[^a-z0-9а-яё]+", "", (name or "").lower())


ENGINES_NORM = {_norm_engine(key): fn for key, fn in ENGINES.items()}
ALIASES_NORM = {_norm_engine(key): value for key, value in ALIASES.items()}


def _run(fn, query, count, timeout):
    return fn(query, count, timeout) or []


# Один провайдер — одна очередь: html и lite DuckDuckGo делят rate-limit,
# одновременный запрос к обоим ловит капчу быстрее.
PROVIDERS = {"duckduckgo": "ddg", "ddg_lite": "ddg", "ddg_ia": "ddg"}


def _run_group(fns, query, count, timeout, errors, relevance, respect_cooldown=True):
    got = []
    for fn in fns:
        name = fn.__name__
        if respect_cooldown:
            left = _cooldown_left(name)
            if left:
                errors[name] = "cooldown: пропущен, отдохнёт ещё %.0f с" % left
                continue
        try:
            items = _run(fn, query, count, timeout)
        except Exception as exc:
            errors[name] = str(exc)[:200]
            _cooldown_set(name, exc)
            continue
        if relevance:
            items = _relevant(items, query)
            if not items:
                errors[name] = "выдача не относится к запросу"
                continue
        got.append((name, items))
        if sum(len(part) for _, part in got) >= count:
            break
    return got


def _run_parallel(groups, query, count, timeout, errors, relevance):
    if len(groups) == 1:
        return _run_group(groups[0][1], query, count, timeout, errors, relevance)
    with ThreadPoolExecutor(max_workers=len(groups)) as pool:
        futures = [pool.submit(_run_group, fns, query, count, timeout, errors, relevance)
                   for _, fns in groups]
        return [pair for fut in futures for pair in fut.result()]


def _rrf(lists):
    """Reciprocal rank fusion: результат, который несколько движков поставили высоко,
    обгоняет одиночного фаворита. Дедуп по URL; при равенстве — порядок плана."""
    fused = {}
    for idx, (_, items) in enumerate(lists):
        for rank, item in enumerate(items):
            key = _norm_url(item.get("url") or "")
            if not key:
                continue
            entry = fused.get(key)
            if entry is None:
                fused[key] = [1.0 / (RRF_K + rank + 1), idx, rank, item]
            else:
                entry[0] += 1.0 / (RRF_K + rank + 1)
                if (idx, rank) < (entry[1], entry[2]):
                    entry[1], entry[2], entry[3] = idx, rank, item
    return [e[3] for e in sorted(fused.values(), key=lambda e: (-e[0], e[1], e[2]))]


def _groups(plan):
    groups = []
    for fn in plan:
        provider = PROVIDERS.get(fn.__name__, fn.__name__)
        if groups and groups[-1][0] == provider:
            groups[-1][1].append(fn)
        else:
            groups.append((provider, [fn]))
    return groups


def search(query, count=8, engine="auto", timeout=DEFAULT_TIMEOUT, searxng_url=None, obscura_cfg=None):
    """Ищет по нескольким источникам. engine='auto' — параллельно с RRF-слиянием.
    searxng_url — включённый в настройках свой инстанс; опрашивается первым.
    obscura_cfg — конфиг Obscura; при search_obscura=True опрашивается приоритетно."""
    orig_query = (query or "").strip()
    if not orig_query:
        return {"query": "", "engine": engine, "results": [], "sources": [], "errors": {}}
    cleaned = clean_query(orig_query)
    query = cleaned if cleaned else orig_query
    count = max(1, min(int(count or 8), 25))
    raw_name = (engine or "auto").strip()
    name = _norm_engine(raw_name)
    if name != "auto":
        name = ALIASES_NORM.get(name, name)

    primary = list(PRIMARY_BROWSERS)
    secondary = list(SECONDARY_BROWSERS)
    general = list(GENERAL)
    engines_norm = dict(ENGINES_NORM)
    obscura_enabled = bool(obscura_cfg and obscura_cfg.get("search_obscura"))
    if obscura_cfg:
        obscura_fn = _obscura_engine(obscura_cfg)
        engines_norm["obscura"] = obscura_fn
        primary = [obscura_fn if fn.__name__ == "obscura" else fn for fn in primary]
        if obscura_enabled:
            # Если Obscura явно включён в настройках, ставим его первым в Tier 1 перед Camoufox
            primary = [obscura_fn] + [fn for fn in primary if fn.__name__ != "obscura"]
    if obscura_cfg is not None and not obscura_enabled:
        # Не дёргаем Obscura в auto-режиме и не засоряем errors, если бинарник не установлен и CDP не поднят
        try:
            from . import obscura_browser as _ob_mod
            _ob_ready = bool(
                _ob_mod.find_executable(obscura_cfg)
                or _ob_mod.is_cdp_alive(_ob_mod._cdp_url(obscura_cfg), timeout=0.2)
            )
        except Exception:
            _ob_ready = False
        if not _ob_ready:
            primary = [fn for fn in primary if fn.__name__ != "obscura"]
    if searxng_url:
        searxng_fn = _searxng_engine(searxng_url)
        primary.insert(0, searxng_fn)
        engines_norm["searxng"] = searxng_fn

    if name != "auto" and name not in engines_norm:
        if name == "searxng":
            err = "searxng не включён: отметь галочку в настройках и укажи URL своего инстанса"
        else:
            err = "неизвестный движок. Доступны: %s" % ", ".join(
                engine_names() + (["searxng"] if searxng_url else []))
        return {"query": orig_query, "engine": raw_name, "results": [], "sources": [],
                "errors": {raw_name: err}}

    obscura_flag = bool(obscura_cfg and obscura_cfg.get("search_obscura"))
    key = (query.lower(), count, name, searxng_url or "", obscura_flag)
    cached = _cache_get(key)
    if cached is not None:
        cached["cached"] = True
        return cached

    errors = {}
    browser_and_general_names = {fn.__name__ for fn in primary + secondary + general}

    def _merge_unique(existing, incoming, limit):
        seen = {_norm_url(r.get("url") or "") for r in existing}
        out = list(existing)
        for item in incoming:
            if len(out) >= limit:
                break
            k = _norm_url(item.get("url") or "")
            if k and k not in seen:
                seen.add(k)
                out.append(item)
        return out

    if name != "auto":
        fn = engines_norm[name]
        lists = _run_group([fn], query, count, timeout, errors,
                           relevance=fn.__name__ in browser_and_general_names,
                           respect_cooldown=False)
        results = _rrf(lists)
        sources = [n for n, items in lists if items]
    else:
        results = []
        sources = []
        # Tier 1: Основные агентные браузеры (Camoufox + Obscura, + SearXNG если задан)
        t1_lists = _run_group(primary, query, count, timeout, errors, relevance=True)
        sources += [n for n, items in t1_lists if items]
        results = _merge_unique(results, _rrf(t1_lists), count)

        # Tier 2: Вторичные — любой установленный системный браузер на устройстве (Chrome/Edge/Brave/Yandex)
        if len(results) < count:
            t2_lists = _run_group(secondary, query, count, timeout, errors, relevance=True)
            sources += [n for n, items in t2_lists if items]
            results = _merge_unique(results, _rrf(t2_lists), count)

        # Tier 3: Третий сорт — HTTP-движки (DuckDuckGo, Bing, RightDao) и вертикальные API
        if len(results) < count:
            t3_lists = _run_parallel(_groups(general), query, count, timeout, errors, relevance=True)
            sources += [n for n, items in t3_lists if items]
            results = _merge_unique(results, _rrf(t3_lists), count)

        if len(results) < count:
            vlists = _run_parallel(_groups(VERTICALS), query, count, timeout, errors, relevance=False)
            sources += [n for n, items in vlists if items]
            results = _merge_unique(results, _rrf(vlists), count)

    # Если выдача пустая, а в запросе были кавычки или спецсимволы — автоматически перезапускаем без них
    if not results and any(ch in orig_query for ch in ('"', "'", '«', '»', '“', '”', '+')):
        relaxed = re.sub(r'["\'«»“”\+]', ' ', orig_query).strip()
        relaxed = re.sub(r'\s+', ' ', relaxed)
        if relaxed and relaxed.lower() != orig_query.lower() and relaxed.lower() != query.lower():
            retry_res = search(relaxed, count=count, engine=raw_name, timeout=timeout,
                               searxng_url=searxng_url, obscura_cfg=obscura_cfg)
            if retry_res.get("results"):
                retry_res["query"] = orig_query
                return retry_res

    res = {"query": orig_query, "engine": name, "count": count, "results": results[:count],
           "sources": sources, "errors": errors}
    if res["results"]:
        _cache_put(key, res)
    return res