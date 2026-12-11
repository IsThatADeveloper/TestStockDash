"""Modified StockDash: StockTitan-only personal news reader, no dependencies."""
import json
import os
import re
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

BASE = 'https://www.stocktitan.net'
HOSTS = {'www.stocktitan.net', 'stocktitan.net'}
MAX_BYTES = 4 * 1024 * 1024
TICKER = re.compile(r'[A-Z][A-Z0-9.-]{0,9}', re.ASCII)


def valid_url(url):
    p = urlsplit(url)
    return (p.scheme == 'https' and p.hostname in HOSTS and not p.username
            and not p.password and p.port in (None, 443))


class StockTitanRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not valid_url(newurl):
            raise ValueError('Unexpected StockTitan redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, accept):
    if not valid_url(url):
        raise ValueError('Invalid StockTitan URL')
    request = urllib.request.Request(url, headers={
        'User-Agent': 'StockDash Personal News Reader/2.0', 'Accept': accept,
    })
    with urllib.request.build_opener(StockTitanRedirect()).open(request, timeout=8) as response:
        data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError('StockTitan response too large')
        return data


def timestamp(raw):
    try:
        value = datetime.fromisoformat(raw.strip().replace('Z', '+00:00'))
    except (AttributeError, ValueError):
        try:
            value = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None
    # Never guess the timezone of an ambiguous publication timestamp.
    if value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def article(title, link, raw_date, ticker):
    title = re.sub(r'\s+', ' ', title or '').strip()
    url = urljoin(BASE, link or '')
    if not valid_url(url):
        return None
    path = unquote(urlsplit(url).path)
    if not re.fullmatch(r'/news/' + re.escape(ticker) + r'/[^/]+\.html', path, re.I):
        return None
    title = re.sub(r'\s*\|\s*' + re.escape(ticker) + r'\s+Stock News\s*$', '', title, flags=re.I)
    published = timestamp(raw_date)
    if not title or not published:
        return None
    return {'title': title, 'url': BASE + urlsplit(url).path, 'publishedAt': published}


def parse_rss(raw, ticker):
    root = ET.fromstring(raw)
    local = root.tag.rsplit('}', 1)[-1].lower()
    if local not in ('rss', 'feed', 'rdf'):
        raise ValueError('StockTitan did not return an RSS or Atom feed')
    results = []
    for node in root.iter():
        if node.tag.rsplit('}', 1)[-1] not in ('item', 'entry'):
            continue
        fields = {}
        for child in node:
            key = child.tag.rsplit('}', 1)[-1]
            if key == 'link' and child.attrib.get('rel', 'alternate') != 'alternate':
                continue
            fields[key] = child.attrib.get('href', '') or ''.join(child.itertext()).strip()
        title = unescape(fields.get('title', ''))
        item = article(title, fields.get('link', ''), fields.get('pubDate') or fields.get('published') or fields.get('date') or fields.get('updated') or '', ticker)
        if item:
            results.append(item)
    return results


# Direct-page parser is retained only for deployments with StockTitan permission.
# Based on the original project's public HTML parser, reduced to title/date/link.
VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link',
        'meta', 'param', 'source', 'track', 'wbr'}


class Element:
    __slots__ = ('tag', 'attrs', 'children', 'parent')

    def __init__(self, tag='', attrs=(), parent=None):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []
        self.parent = parent

    def attr(self, key):
        return self.attrs.get(key) or ''

    def has_class(self, name):
        return name in self.attr('class').split()

    def walk(self):
        for child in self.children:
            if isinstance(child, Element):
                yield child
                yield from child.walk()

    def find(self, predicate):
        return next((e for e in self.walk() if predicate(e)), None)

    def find_class(self, classname):
        return self.find(lambda e: e.has_class(classname))

    def all(self, predicate):
        return [e for e in self.walk() if predicate(e)]

    def text(self):
        def visit(el):
            for child in el.children:
                if isinstance(child, str):
                    yield child
                elif child.tag not in {'script','style','template'}:
                    yield from visit(child)
        return re.sub(r'\s+', ' ', ''.join(visit(self))).strip()


class HTMLTree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Element('document')
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        el = Element(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(el)
        if tag not in VOID:
            self.stack.append(el)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, text):
        self.stack[-1].children.append(text)


def article_path(link, ticker):
    try:
        url = urljoin(BASE, link)
        if valid_url(url) and re.fullmatch(r'/news/' + re.escape(ticker) + r'/[^/]+\.html', unquote(urlsplit(url).path), re.I):
            return urlsplit(url).path
    except ValueError:
        pass
    return None


def node_stamp(node):
    # Only explicit machine-readable, timezone-aware publication dates.
    # A bare date/time displayed by the site can be localized to the visitor.
    for field in ('datetime', 'data-datetime', 'data-date-published', 'data-published-at'):
        value = node.attr(field)
        if value and timestamp(value):
            return value
    if node.attr('itemprop') == 'datePublished':
        for field in ('content', 'datetime'):
            value = node.attr(field)
            if value and timestamp(value):
                return value
    return None


def parse_page(raw, ticker):
    tree = HTMLTree()
    tree.feed(raw.decode('utf-8', errors='replace') if isinstance(raw, bytes) else raw)
    tree.close()
    root = tree.root
    title = root.find(lambda e: e.tag == 'title')
    page_title = title.text() if title else ''
    if re.search(r'just a moment|access denied|attention required|verify you are human|request blocked', page_title, re.I):
        raise ValueError('StockTitan returned an access restriction page')
    candidates = root.all(lambda e: e.tag == 'a' and article_path(e.attr('href'), ticker) and e.text())
    results = {}
    # Match headlines by the exact ticker URL; search outward for the nearest
    # container with one distinct ticker article and one unambiguous timestamp.
    # Never take a timestamp from a sibling news article or a page-wide header.
    for link in candidates:
        path = article_path(link.attr('href'), ticker)
        node = link.parent
        for _ in range(8):
            if not node or node.tag in ('body', 'html', 'document', 'main'):
                break
            paths = {article_path(a.attr('href'), ticker) for a in node.walk() if a.tag == 'a'} - {None}
            if paths != {path}:
                break
            stamps = {timestamp(v): v for e in [node, *node.walk()] if (v := node_stamp(e))}
            if len(stamps) > 1:
                break
            if len(stamps) == 1:
                item = article(link.text(), link.attr('href'), next(iter(stamps.values())), ticker)
                if item and (path not in results or len(item['title']) > len(results[path]['title'])):
                    results[path] = item
                break
            node = node.parent
    # Structured NewsArticle objects, when included in the public page, provide
    # a second class-independent source for exact article URLs and dates.
    def visit(value):
        if isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, dict):
            kind = value.get('@type', [])
            if isinstance(kind, str):
                kind = [kind]
            if any(k in ('NewsArticle', 'Article', 'PressRelease', 'ReportageNewsArticle') for k in kind if isinstance(k, str)):
                link = value.get('url') or value.get('mainEntityOfPage') or value.get('@id')
                if isinstance(link, dict):
                    link = link.get('@id') or link.get('url')
                heading = value.get('headline') or value.get('name')
                date = value.get('datePublished')
                if all(isinstance(v, str) for v in (link, heading, date)):
                    item = article(heading, link, date, ticker)
                    if item:
                        results[urlsplit(item['url']).path] = item
            for child in value.values():
                if isinstance(child, (list, dict)):
                    visit(child)
    for script in root.all(lambda e: e.tag == 'script' and e.attr('type').lower() == 'application/ld+json'):
        try:
            visit(json.loads(''.join(x for x in script.children if isinstance(x, str))))
        except (ValueError, TypeError, RecursionError):
            continue
    if not results:
        raise ValueError(f'Ticker page returned {len(candidates)} matching article links but no usable headline/date pairs; layout or access may have changed')
    # If a headline in the listing had no parseable date, report the coverage
    # gap instead of claiming that the parsed items are necessarily the latest.
    headline_paths = set()
    for link in candidates:
        node = link.parent
        for _ in range(3):
            if not node:
                break
            if node.tag in ('h1', 'h2', 'h3', 'h4') or node.has_class('companies-news-title'):
                headline_paths.add(article_path(link.attr('href'), ticker))
                break
            node = node.parent
    if headline_paths - set(results):
        raise ValueError('Some ticker headlines have no unambiguous publication time; complete listing could not be verified')
    return list(results.values())


def get_news(ticker):
    direct = os.environ.get('STOCKTITAN_DIRECT_AUTHORIZED') == '1'
    page = f'{BASE}/news/{quote(ticker, safe="")}/'
    warning = None
    mode = 'rss'
    if direct:
        try:
            items = parse_page(fetch(page, 'text/html'), ticker)
            mode = 'direct'
        except (ValueError, urllib.error.URLError, TimeoutError, RecursionError) as exc:
            warning = f'Direct ticker page unavailable ({exc}). Showing StockTitan RSS instead; ticker history may be incomplete.'
    if mode == 'rss':
        # Optional exact company RSS URL template copied from StockTitan.
        # Global RSS is the documented default; no unverified endpoint guessed.
        template = os.environ.get('STOCKTITAN_RSS_URL_TEMPLATE', '').strip()
        feed = template.replace('{ticker}', quote(ticker, safe='')) if template else BASE + '/rss'
        if not valid_url(feed):
            raise ValueError('StockTitan RSS URL must be an HTTPS StockTitan URL')
        try:
            items = parse_rss(fetch(feed, 'application/rss+xml, application/atom+xml, application/xml, text/xml'), ticker)
        except (ValueError, ET.ParseError, urllib.error.URLError, TimeoutError) as exc:
            if warning:
                raise ValueError(warning + f' RSS also unavailable ({exc}). Open the ticker page.') from exc
            raise
    unique = {item['url']: item for item in items}
    return {'ticker': ticker, 'news': sorted(unique.values(), key=lambda x: x['publishedAt'], reverse=True)[:50],
            'source': 'StockTitan ticker page' if mode == 'direct' else 'StockTitan RSS (fallback)' if warning else 'StockTitan RSS',
            'mode': mode, 'warning': warning, 'pageUrl': page,
            'checkedAt': datetime.now(timezone.utc).isoformat()}


class handler(BaseHTTPRequestHandler):
    def reply(self, status, body):
        payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store, max-age=0')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        params = parse_qs(urlsplit(self.path).query)
        if params.get('health') == ['1']:
            return self.reply(200, {'ok': True, 'version': '3-diagnostics', 'mode': 'direct' if os.environ.get('STOCKTITAN_DIRECT_AUTHORIZED') == '1' else 'rss', 'customRssConfigured': bool(os.environ.get('STOCKTITAN_RSS_URL_TEMPLATE', '').strip())})
        ticker = params.get('ticker', [''])[0].strip().upper()
        if not TICKER.fullmatch(ticker):
            return self.reply(400, {'error': 'Enter a valid ticker, e.g. SPAI.'})
        try:
            data = get_news(ticker)
            print(f'StockDash ticker={ticker} mode={data["mode"]} count={len(data["news"])} fallback={bool(data["warning"])}', flush=True)
            self.reply(200, data)
        except urllib.error.HTTPError as exc:
            print(f'StockDash ticker={ticker} upstream_http={exc.code}', flush=True)
            self.reply(502, {'error': f'StockTitan returned HTTP {exc.code}. Open its ticker page directly.'})
        except (TimeoutError, urllib.error.URLError) as exc:
            print(f'StockDash ticker={ticker} upstream_error={type(exc).__name__}', flush=True)
            self.reply(502, {'error': 'StockTitan could not be reached. Try again or open its ticker page.'})
        except (ValueError, ET.ParseError) as exc:
            print(f'StockDash ticker={ticker} parse_error={type(exc).__name__}', flush=True)
            self.reply(502, {'error': f'StockTitan response could not be read: {exc}'})
        except Exception as exc:
            print(f'StockDash ticker={ticker} unexpected={type(exc).__name__}', flush=True)
            self.reply(502, {'error': 'Unexpected StockTitan response. Open its ticker page directly.'})
