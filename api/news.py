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


def parse_page(raw, ticker):
    tree = HTMLTree()
    tree.feed(raw.decode('utf-8', errors='replace') if isinstance(raw, bytes) else raw)
    tree.close()
    cards = tree.root.all(lambda e: e.has_class('news-feed-content'))
    if not cards:
        raise ValueError('Ticker page has no recognizable news cards; access or layout may have changed')
    results = []
    for card in cards:
        heading = card.find_class('companies-news-title')
        link = heading and heading.find(lambda e: e.tag == 'a' and e.attr('href'))
        stamp = card.find(lambda e: e.tag == 'time' and e.attr('datetime'))
        if link and stamp:
            item = article(link.text(), link.attr('href'), stamp.attr('datetime'), ticker)
            if item:
                results.append(item)
    if not results:
        raise ValueError('No exact-ticker articles with valid publication timestamps could be parsed')
    return results


def get_news(ticker):
    direct = os.environ.get('STOCKTITAN_DIRECT_AUTHORIZED') == '1'
    page = f'{BASE}/news/{quote(ticker, safe="")}/'
    if direct:
        items = parse_page(fetch(page, 'text/html'), ticker)
    else:
        items = parse_rss(fetch(BASE + '/rss', 'application/rss+xml, application/atom+xml, application/xml, text/xml'), ticker)
    unique = {item['url']: item for item in items}
    return {'ticker': ticker, 'news': sorted(unique.values(), key=lambda x: x['publishedAt'], reverse=True)[:50],
            'source': 'StockTitan ticker page' if direct else 'StockTitan RSS',
            'mode': 'direct' if direct else 'rss', 'pageUrl': page,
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
        ticker = parse_qs(urlsplit(self.path).query).get('ticker', [''])[0].strip().upper()
        if not TICKER.fullmatch(ticker):
            return self.reply(400, {'error': 'Enter a valid ticker, e.g. SPAI.'})
        try:
            self.reply(200, get_news(ticker))
        except urllib.error.HTTPError as exc:
            self.reply(502, {'error': f'StockTitan returned HTTP {exc.code}. Open its ticker page directly.'})
        except (TimeoutError, urllib.error.URLError):
            self.reply(502, {'error': 'StockTitan could not be reached. Try again or open its ticker page.'})
        except (ValueError, ET.ParseError) as exc:
            self.reply(502, {'error': f'StockTitan response could not be read: {exc}'})
        except Exception:
            self.reply(502, {'error': 'Unexpected StockTitan response. Open its ticker page directly.'})
