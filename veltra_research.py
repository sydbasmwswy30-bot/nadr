"""VELTRA's API-free web research engine.

This module deliberately does not pretend to be a generative language model.
It performs bounded public-web search, safe page retrieval, extractive ranking,
and evidence-linked reporting using deterministic code only.
"""
from __future__ import annotations

import concurrent.futures
import html
import ipaddress
import json
import logging
import re
import socket
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Callable, Iterable, Protocol
from urllib.parse import parse_qs, quote_plus, urlencode, urljoin, urlsplit, urlunsplit

import httpx

logger = logging.getLogger("veltra_research")

USER_AGENT = "VELTRA-Research/1.0 (+public-web; contact: operator-configured)"
DEFAULT_TIMEOUT = httpx.Timeout(connect=4.0, read=7.0, write=4.0, pool=3.0)
MAX_SEARCH_BYTES = 1_200_000
MAX_PAGE_BYTES = 650_000
MAX_REDIRECTS = 3
MAX_QUERY_CHARS = 500
MAX_RESULTS = 8


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str = ""
    provider: str = "unknown"
    rank: int = 0


@dataclass(frozen=True)
class PageDocument:
    url: str
    title: str
    text: str
    description: str = ""
    published_at: str = ""
    fetched_at: str = ""
    content_type: str = "text/html"


class SearchProvider(Protocol):
    name: str

    def search(self, query: str, limit: int = 6) -> list[SearchResult]: ...


class _TextCollector(HTMLParser):
    """Small, dependency-free HTML text collector with boilerplate suppression."""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "canvas", "iframe", "nav", "footer", "header", "aside", "form", "button"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        attr = {str(k).lower(): str(v or "") for k, v in attrs if k}
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag == "title":
            self._in_title = True
        if tag == "meta":
            key = (attr.get("name") or attr.get("property") or attr.get("itemprop") or "").strip().lower()
            value = (attr.get("content") or "").strip()
            if key and value:
                self.meta[key] = value[:1000]
        if tag in {"p", "div", "li", "article", "section", "h1", "h2", "h3", "br", "tr"}:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
            return
        if tag == "title":
            self._in_title = False
        if tag in {"p", "div", "li", "article", "section", "h1", "h2", "h3", "br", "tr"}:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        value = _clean_text(data)
        if not value or self._skip_depth:
            return
        if self._in_title:
            self.title_parts.append(value)
        else:
            self.text_parts.append(value)


def _clean_text(value: str) -> str:
    value = html.unescape(str(value or ""))
    value = value.replace("\u200c", " ").replace("\xa0", " ")
    return re.sub(r"\s+", " ", value).strip()


def _tokens(value: str) -> set[str]:
    words = re.findall(r"[\w\u0600-\u06ff]+", str(value or "").casefold())
    stop = {
        "و", "در", "به", "از", "که", "را", "با", "برای", "این", "آن", "یک", "چه", "چگونه",
        "است", "هست", "های", "the", "and", "for", "with", "from", "this", "that", "what", "how",
        "when", "where", "why", "are", "was", "were", "is", "to", "of", "in", "on", "a", "an",
    }
    return {w for w in words if len(w) > 1 and w not in stop}


def _canonical_url(url: str) -> str:
    try:
        p = urlsplit(str(url or "").strip())
        if p.scheme.lower() not in {"http", "https"} or not p.hostname or p.username or p.password:
            return ""
        host = p.hostname.lower().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        path = p.path or "/"
        # Remove tracking and fragment parameters from identity; preserve normal query parameters.
        query_items = []
        for key, values in parse_qs(p.query, keep_blank_values=True).items():
            if key.lower().startswith("utm_") or key.lower() in {"gclid", "fbclid", "ref", "source"}:
                continue
            for value in values:
                query_items.append((key, value))
        query = urlencode(query_items, doseq=True)
        return urlunsplit((p.scheme.lower(), host, path, query, ""))
    except Exception:
        return ""


def _validate_public_https_url(url: str, resolver: Callable = socket.getaddrinfo) -> str:
    """Reject malformed, non-HTTPS, credential-bearing and non-public destinations."""
    p = urlsplit(str(url or "").strip())
    if p.scheme.lower() != "https" or not p.hostname or p.username or p.password:
        raise ValueError("only public HTTPS destinations are permitted")
    if p.port not in (None, 443):
        raise ValueError("non-standard destination port rejected")
    host = p.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".lan")):
        raise ValueError("local destination rejected")
    try:
        literal = ipaddress.ip_address(host)
        addresses = [literal]
    except ValueError:
        try:
            answers = resolver(host, 443, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(item[4][0].split("%", 1)[0]) for item in answers]
        except Exception as exc:
            raise ValueError("destination DNS could not be validated") from exc
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("non-public destination rejected")
    return urlunsplit(("https", p.netloc, p.path or "/", p.query, ""))


class _DuckDuckGoParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.snippets: list[str] = []
        self._active: tuple[str, int] | None = None
        self._active_text: list[str] = []
        self._snippet_depth = 0
        self._snippet_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = {k: v or "" for k, v in attrs if k}
        classes = set((attrs.get("class") or "").split())
        if tag == "a" and ("result__a" in classes or "result-link" in classes):
            self._active = (attrs.get("href", ""), len(self.links))
            self._active_text = []
        if "result__snippet" in classes or "result-snippet" in classes:
            self._snippet_depth += 1
            self._snippet_text = []

    def handle_endtag(self, tag):
        if tag == "a" and self._active is not None:
            href, _ = self._active
            self.links.append((href, _clean_text(" ".join(self._active_text))))
            self._active = None
        if self._snippet_depth and tag in {"a", "div", "td"}:
            self._snippet_depth -= 1
            if self._snippet_depth == 0:
                text_value = _clean_text(" ".join(self._snippet_text))
                if text_value:
                    self.snippets.append(text_value)

    def handle_data(self, data):
        value = _clean_text(data)
        if not value:
            return
        if self._active is not None:
            self._active_text.append(value)
        if self._snippet_depth:
            self._snippet_text.append(value)


class DuckDuckGoHTMLProvider:
    name = "DuckDuckGo HTML"

    def __init__(self, client_factory: Callable = httpx.Client):
        self.client_factory = client_factory

    def search(self, query: str, limit: int = 6) -> list[SearchResult]:
        with self.client_factory(timeout=DEFAULT_TIMEOUT, follow_redirects=False, trust_env=False, headers={"User-Agent": USER_AGENT, "Accept": "text/html"}) as client:
            chunks: list[bytes] = []
            size = 0
            with client.stream("GET", "https://html.duckduckgo.com/html/", params={"q": query}) as response:
                response.raise_for_status()
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_SEARCH_BYTES:
                        raise ValueError("search response exceeds retrieval limit")
                    chunks.append(chunk)
            raw = b"".join(chunks)
        parser = _DuckDuckGoParser()
        parser.feed(raw.decode("utf-8", "replace"))
        output: list[SearchResult] = []
        for idx, (href, title) in enumerate(parser.links[:limit], start=1):
            target = html.unescape(href)
            if target.startswith("//"):
                target = "https:" + target
            parsed = urlsplit(target)
            if parsed.hostname and parsed.hostname.lower().endswith("duckduckgo.com"):
                actual = parse_qs(parsed.query).get("uddg", [""])[0]
                if actual:
                    target = actual
            canonical = _canonical_url(target)
            if not canonical or not title:
                continue
            snippet = parser.snippets[idx - 1] if idx - 1 < len(parser.snippets) else ""
            output.append(SearchResult(title=title[:240], url=canonical, snippet=snippet[:700], provider=self.name, rank=idx))
        return output


class BingHTMLProvider:
    name = "Bing HTML"

    def __init__(self, client_factory: Callable = httpx.Client):
        self.client_factory = client_factory

    def search(self, query: str, limit: int = 6) -> list[SearchResult]:
        with self.client_factory(timeout=DEFAULT_TIMEOUT, follow_redirects=False, trust_env=False, headers={"User-Agent": USER_AGENT, "Accept": "text/html"}) as client:
            chunks: list[bytes] = []
            size = 0
            with client.stream("GET", "https://www.bing.com/search", params={"q": query, "count": min(10, max(1, limit))}) as response:
                response.raise_for_status()
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_SEARCH_BYTES:
                        raise ValueError("search response exceeds retrieval limit")
                    chunks.append(chunk)
            raw = b"".join(chunks).decode("utf-8", "replace")
        blocks = re.findall(r"<li\b[^>]*class=[\"'][^\"']*\bb_algo\b[^\"']*[\"'][^>]*>(.*?)</li>", raw, flags=re.I | re.S)
        output: list[SearchResult] = []
        for idx, block in enumerate(blocks[:limit], start=1):
            link = re.search(r"<h2[^>]*>\s*<a[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", block, flags=re.I | re.S)
            if not link:
                continue
            title = _clean_text(re.sub(r"<[^>]+>", " ", link.group(2)))
            url = _canonical_url(html.unescape(link.group(1)))
            para = re.search(r"<p[^>]*>(.*?)</p>", block, flags=re.I | re.S)
            snippet = _clean_text(re.sub(r"<[^>]+>", " ", para.group(1))) if para else ""
            if url and title:
                output.append(SearchResult(title[:240], url, snippet[:700], self.name, idx))
        return output


def _parse_date(value: str) -> str:
    value = _clean_text(value)
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except Exception:
            return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def extract_document(raw: bytes, url: str, content_type: str = "text/html") -> PageDocument:
    parser = _TextCollector()
    parser.feed(raw.decode("utf-8", "replace"))
    title = _clean_text(" ".join(parser.title_parts)) or parser.meta.get("og:title", "")
    description = parser.meta.get("description") or parser.meta.get("og:description", "")
    date_value = (
        parser.meta.get("article:published_time")
        or parser.meta.get("datepublished")
        or parser.meta.get("date")
        or parser.meta.get("pubdate")
        or parser.meta.get("last-modified")
    )
    text_value = _clean_text(" ".join(parser.text_parts))
    return PageDocument(
        url=url,
        title=title[:300],
        text=text_value[:120_000],
        description=_clean_text(description)[:1200],
        published_at=_parse_date(date_value),
        fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        content_type=content_type.split(";", 1)[0].strip().lower(),
    )


def fetch_public_page(url: str, *, timeout: httpx.Timeout = DEFAULT_TIMEOUT, max_bytes: int = MAX_PAGE_BYTES,
                      resolver: Callable = socket.getaddrinfo, client_factory: Callable = httpx.Client) -> PageDocument:
    current = _validate_public_https_url(url, resolver)
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1"}
    with client_factory(timeout=timeout, follow_redirects=False, trust_env=False, headers=headers) as client:
        for redirect_count in range(MAX_REDIRECTS + 1):
            current = _validate_public_https_url(current, resolver)
            with client.stream("GET", current) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location", "")
                    if redirect_count >= MAX_REDIRECTS or not location:
                        raise ValueError("page redirect limit reached")
                    current = urljoin(current, location)
                    continue
                response.raise_for_status()
                content_type = response.headers.get("content-type", "text/html").lower()
                if not ("text/html" in content_type or "application/xhtml+xml" in content_type or "text/plain" in content_type):
                    raise ValueError("unsupported page content type")
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError("page exceeds the configured retrieval limit")
                    chunks.append(chunk)
                raw = b"".join(chunks)
                return extract_document(raw, str(response.url), content_type)
    raise ValueError("page could not be retrieved")


def _result_score(query_tokens: set[str], item: SearchResult) -> float:
    haystack = _tokens(item.title + " " + item.snippet)
    overlap = len(query_tokens & haystack) / max(1, len(query_tokens))
    position = 1.0 / max(1, item.rank)
    host = (urlsplit(item.url).hostname or "").lower()
    domain_bonus = 0.08 if host.endswith((".gov", ".edu")) else 0.0
    return overlap * 0.72 + position * 0.18 + domain_bonus


def _split_sentences(text: str) -> list[str]:
    pieces = re.split(r"(?<=[.!?؟؛])\s+|[\r\n]+", str(text or ""))
    return [_clean_text(p) for p in pieces if len(_clean_text(p)) >= 45]


def _select_evidence(query: str, result: SearchResult, document: PageDocument | None, limit: int = 3) -> list[str]:
    query_tokens = _tokens(query)
    text_value = " ".join(x for x in ((document.text if document else ""), result.snippet, document.description if document else "") if x)
    candidates = _split_sentences(text_value)
    scored = []
    for index, sentence in enumerate(candidates):
        terms = _tokens(sentence)
        overlap = len(query_tokens & terms) / max(1, len(query_tokens))
        if overlap > 0:
            scored.append((overlap, -index, sentence))
    scored.sort(reverse=True)
    selected: list[str] = []
    seen: set[str] = set()
    for _, _, sentence in scored:
        key = sentence.casefold()
        if key in seen:
            continue
        seen.add(key)
        selected.append(sentence[:560])
        if len(selected) >= limit:
            break
    if not selected and result.snippet:
        selected.append(result.snippet[:560])
    return selected


def classify_query(query: str) -> str:
    text = _clean_text(query).casefold()
    if re.fullmatch(r"(?:سلام|درود|hi|hello|hey|صبح بخیر|وقت بخیر|شب بخیر|خوبی؟?|چطوری؟?)[!.؟ ]*", text):
        return "greeting"
    # Deterministic calculator is restricted to arithmetic syntax; no eval/exec.
    candidate = text
    for prefix in ("حساب کن", "محاسبه کن", "calculate", "what is", "چند میشه", "چقدر میشه"):
        if candidate.startswith(prefix):
            candidate = candidate[len(prefix):].strip(" :؟?")
            break
    if re.fullmatch(r"[0-9۰-۹٠-٩\s()+\-*/%.^]+", candidate) and re.search(r"\d", candidate) and re.search(r"[+*/^%-]", candidate):
        return "calculation"
    return "research"


def safe_calculate(expression: str) -> str:
    """Evaluate arithmetic AST nodes only; never evaluate arbitrary Python."""
    import ast
    import operator
    normalized = str(expression or "")
    for src, dst in zip("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"):
        normalized = normalized.replace(src, dst)
    for token in ("حساب کن", "محاسبه کن", "calculate", "what is", "چند میشه", "چقدر میشه"):
        if normalized.casefold().startswith(token):
            normalized = normalized[len(token):]
    normalized = normalized.strip(" =؟?؛;:")
    normalized = normalized.replace("^", "**")
    if len(normalized) > 100:
        raise ValueError("عبارت محاسباتی بیش از حد طولانی است.")
    try:
        tree = ast.parse(normalized, mode="eval")
    except SyntaxError as exc:
        raise ValueError("عبارت محاسباتی معتبر نیست.") from exc
    ops = {
        ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod, ast.Pow: operator.pow,
    }
    def visit(node):
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            if abs(node.value) > 10**12:
                raise ValueError("عدد ورودی بیش از محدوده مجاز است.")
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            val = visit(node.operand)
            return val if isinstance(node.op, ast.UAdd) else -val
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Pow) and (abs(right) > 8 or abs(left) > 10**6):
                raise ValueError("توان خارج از محدوده مجاز است.")
            result = ops[type(node.op)](left, right)
            if not isinstance(result, (int, float)) or abs(result) > 10**18:
                raise ValueError("نتیجه خارج از محدوده مجاز است.")
            return result
        raise ValueError("فقط محاسبات پایه پشتیبانی می‌شود.")
    try:
        result = visit(tree)
    except ZeroDivisionError as exc:
        raise ValueError("تقسیم بر صفر مجاز نیست.") from exc
    if isinstance(result, float):
        return format(result, ".12g")
    return str(result)


def research_answer(query: str, *, providers: Iterable[SearchProvider] | None = None,
                    fetcher: Callable[[str], PageDocument] = fetch_public_page,
                    max_results: int = 6, fetch_pages: int = 4) -> dict:
    query = _clean_text(query)
    if not query:
        raise ValueError("پرسش خالی است.")
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError(f"پرسش بیش از {MAX_QUERY_CHARS} نویسه است؛ آن را کوتاه‌تر کن.")
    intent = classify_query(query)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if intent == "greeting":
        return {"intent": intent, "mode": "local", "reply": "سلام! 👋\nمن VELTRA هستم. می‌توانم محاسبه‌های پایه را انجام بدهم و برای پرسش‌های اطلاعاتی، وب را جست‌وجو و منابع قابل‌دسترسی را خلاصه کنم.", "sources": [], "confidence": "high", "generated_at": now, "warnings": []}
    if intent == "calculation":
        result = safe_calculate(query)
        return {"intent": intent, "mode": "local", "reply": f"نتیجه محاسبه: **{result}**", "sources": [], "confidence": "high", "generated_at": now, "warnings": []}

    active_providers = list(providers) if providers is not None else [DuckDuckGoHTMLProvider(), BingHTMLProvider()]
    all_results: list[SearchResult] = []
    provider_errors: list[str] = []
    def run_provider(provider):
        try:
            return provider.search(query, min(MAX_RESULTS, max_results)), None
        except Exception as exc:  # Provider failure is isolated; the other provider may still work.
            logger.info("VELTRA search provider unavailable: %s (%s)", getattr(provider, "name", type(provider).__name__), type(exc).__name__)
            return [], getattr(provider, "name", type(provider).__name__)
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, max(1, len(active_providers)))) as pool:
        for results, failed_provider in pool.map(run_provider, active_providers):
            all_results.extend(results)
            if failed_provider:
                provider_errors.append(failed_provider)

    unique: dict[str, SearchResult] = {}
    for item in all_results:
        canonical = _canonical_url(item.url)
        if canonical and canonical not in unique:
            unique[canonical] = SearchResult(item.title, canonical, item.snippet, item.provider, item.rank)
    query_tokens = _tokens(query)
    ranked = sorted(unique.values(), key=lambda item: _result_score(query_tokens, item), reverse=True)[:max_results]

    documents: dict[str, PageDocument] = {}
    selected_for_fetch = ranked[:max(0, min(fetch_pages, len(ranked)))]
    def fetch_one(item):
        try:
            return item.url, fetcher(item.url), None
        except Exception as exc:
            logger.debug("VELTRA page retrieval failed (%s)", type(exc).__name__)
            return item.url, None, type(exc).__name__
    if selected_for_fetch:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(selected_for_fetch))) as pool:
            for url, document, error_name in pool.map(fetch_one, selected_for_fetch):
                if document:
                    documents[url] = document

    sources = []
    report_lines = ["نتیجه تحقیق وب (بدون مدل زبانی مولد):", ""]
    for index, item in enumerate(ranked, start=1):
        doc = documents.get(item.url)
        title = (doc.title if doc and doc.title else item.title).strip() or "منبع بدون عنوان"
        evidence = _select_evidence(query, item, doc, limit=2)
        if not evidence:
            continue
        host = urlsplit(item.url).hostname or ""
        sources.append({
            "index": index,
            "title": title[:240],
            "url": item.url,
            "domain": host,
            "provider": item.provider,
            "published_at": (doc.published_at if doc else ""),
            "fetched_at": (doc.fetched_at if doc else ""),
            "retrieved_full_page": bool(doc and doc.text),
            "evidence": evidence,
        })
        report_lines.append(f"### {index}. [{title}]({item.url})")
        for sentence in evidence:
            report_lines.append(f"- {sentence}")
        if doc and doc.published_at:
            report_lines.append(f"- تاریخ انتشار ثبت‌شده: {doc.published_at[:10]}")
        report_lines.append("")

    if not sources:
        message = "در حال حاضر نتوانستم نتیجه قابل استنادی از جست‌وجوگرهای عمومی دریافت کنم. ممکن است دسترسی شبکه محدود باشد یا سرویس‌های جست‌وجو پاسخ نداده باشند؛ برای جلوگیری از ساختن اطلاعات، پاسخ قطعی تولید نکردم."
        warnings = ["search providers unavailable or returned no usable sources"]
        if provider_errors:
            warnings.append("unavailable providers: " + ", ".join(provider_errors))
        return {"intent": intent, "mode": "research", "reply": message, "sources": [], "confidence": "none", "generated_at": now, "warnings": warnings}

    report_lines.append("**روش:** صفحات در دسترس واکشی شدند؛ جمله‌های مرتبط با واژه‌های پرسش انتخاب شدند. این خروجی خلاصه‌سازی استخراجی است، نه تحلیل مولد یک مدل زبانی.")
    if provider_errors:
        report_lines.append("**محدودیت دسترسی:** یکی از جست‌وجوگرها در دسترس نبود؛ نتایج از منابع قابل‌دسترسی تهیه شد.")
    confidence = "medium" if len(sources) >= 2 and sum(1 for x in sources if x["retrieved_full_page"]) >= 2 else "low"
    report_lines.append(f"\n**میزان اطمینان عملیاتی:** {'متوسط' if confidence == 'medium' else 'محدود'}؛ این برچسب تعداد/کیفیت شواهد بازیابی‌شده را توصیف می‌کند، نه تضمین صحت محتوا.")
    return {"intent": intent, "mode": "research", "reply": "\n".join(report_lines)[:8800], "sources": sources, "confidence": confidence, "generated_at": now, "warnings": provider_errors}


__all__ = [
    "SearchResult", "PageDocument", "DuckDuckGoHTMLProvider", "BingHTMLProvider",
    "extract_document", "fetch_public_page", "classify_query", "safe_calculate", "research_answer",
]
