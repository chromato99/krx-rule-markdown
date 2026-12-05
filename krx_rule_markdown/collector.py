from __future__ import annotations

from html.parser import HTMLParser
from http.cookiejar import CookieJar
from pathlib import Path
from urllib import error, parse, request
import json
import mimetypes
import re
import time

from .attachment_policy import is_excluded_current_rule_attachment
from .assets import MAX_ASSET_BYTES
from .contracts import CONVERTER_VERSION
from .html import attr_value, element_by_id, element_by_tag, elements_by_class, first_match, html_to_markdown, strip_tags
from .models import (
    ATTACHMENT_PENDING,
    DOCUMENT_NOTICE,
    DOCUMENT_RULE,
    Attachment,
    Document,
    Item,
    first_non_empty,
    hash_bytes,
    hash_text,
    now_utc,
    slug,
)

DEFAULT_BASE_URL = "https://rule.krx.co.kr"
MAX_FILE_NAME_BYTES = 180
MAX_RESPONSE_BYTES = 64 * 1024 * 1024


class RuleRevisionError(RuntimeError):
    """The returned rule cannot be bound to the advertised revision."""


class SameHostRedirectHandler(request.HTTPRedirectHandler):
    def __init__(self, allowed_host: str, allowed_scheme: str) -> None:
        self.allowed_host = (allowed_host or "").lower()
        self.allowed_scheme = (allowed_scheme or "").lower()

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = parse.urlparse(newurl)
        if target.scheme.lower() != self.allowed_scheme or (target.hostname or "").lower() != self.allowed_host:
            raise error.HTTPError(newurl, code, "redirect target is outside the configured KRX host", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Client:
    def __init__(self, base_url: str = DEFAULT_BASE_URL, rate_limit: float = 0.7) -> None:
        self.base_url = base_url.rstrip("/")
        self.rate_limit = rate_limit
        self.last_request = 0.0
        self._rule_catalog: dict[str, list[Item]] | None = None
        self.csrf = ""
        self.csrf_header = "X-CSRF-TOKEN"
        base = parse.urlparse(self.base_url)
        if base.scheme not in {"http", "https"} or not base.hostname:
            raise ValueError("base_url must be an absolute HTTP(S) URL")
        opener = request.build_opener(
            request.HTTPCookieProcessor(CookieJar()),
            SameHostRedirectHandler(base.hostname, base.scheme),
        )
        self.opener = opener

    def bootstrap(self) -> None:
        body = self.get("/out/index.do").decode("utf-8", errors="replace")
        self.update_csrf(body)

    def current_rule_items(self, limit: int = 0) -> list[Item]:
        catalog = self.rule_catalog()
        return [self.listed_rule(book) for book in list(catalog)[:limit or None]]

    def rule_catalog(self) -> dict[str, list[Item]]:
        if self._rule_catalog is None:
            self.ensure_session()
            try:
                # A later branch may repeat the book, even for --limit 1.
                rows = self.walk_tree("0", [], 0)
            except Exception as exc:
                raise RuleRevisionError(f"cannot verify current rule listing: {exc}") from exc
            catalog: dict[str, list[Item]] = {}
            for row in sorted(rows, key=lambda r: r.effective_date, reverse=True):
                catalog.setdefault(row.book_id, []).append(row)
            self._rule_catalog = catalog
        return self._rule_catalog

    def listed_rule(self, book_id: str) -> Item:
        rows = self.rule_catalog().get(book_id, [])
        histories = {row.state_history_id for row in rows}
        if not rows:
            raise RuleRevisionError(f"book {book_id}: absent from the current rule listing")
        if "" in histories:
            raise RuleRevisionError(f"book {book_id}: missing revision in the current rule listing")
        if len(histories) != 1:
            raise RuleRevisionError(f"book {book_id}: conflicting listing revisions: {sorted(histories)}")
        return rows[0]

    def recent_items(self) -> list[Item]:
        self.ensure_session()
        body = self.get("/out/index.do").decode("utf-8", errors="replace")
        self.update_csrf(body)
        return parse_recent_items(body)

    def fetch_document(self, item: Item) -> Document:
        if item.document_type == DOCUMENT_NOTICE:
            return self.fetch_notice(item)
        return self.fetch_rule(item)

    def fetch_rule(self, item: Item) -> Document:
        self.ensure_session()
        endpoint = "/out/regulation/regulationViewPop.do"
        book_id = first_non_empty(item.book_id, item.id)
        listed = item
        if not item.state_history_id:  # Recent and single-ID inputs carry no listing history.
            listed = self.listed_rule(book_id)
        params = {"bookid": book_id, "noformyn": first_non_empty(listed.noformyn, "N")}
        expected = listed.state_history_id
        response = self.post_form(endpoint, {**params, "_csrf": self.csrf})
        body = response.decode("utf-8", errors="replace")
        observed = extract_rule_identity(body)
        if observed is None or observed != (book_id, expected):
            # The default popup can silently serve a different book and edition.
            params["oldyn"] = "N"
            try:
                response = self.post_form(endpoint, {**params, "_csrf": self.csrf})
            except Exception as exc:
                raise RuleRevisionError(f"book {params['bookid']}: expected history {expected!r}, "
                                        f"default returned {observed!r}; scheduled lookup failed: {exc}") from exc
            body = response.decode("utf-8", errors="replace")
            scheduled = extract_rule_identity(body)
            if scheduled is None or scheduled != (book_id, expected):
                raise RuleRevisionError(f"book {params['bookid']}: expected history {expected!r}, "
                                        f"default returned {observed!r}, scheduled returned {scheduled!r}")
            observed = scheduled
        doc = parse_rule_document(body, listed, self.base_url)
        expected_articles, expected_supplements = rule_inventory(body)
        stored_articles, stored_supplements = rule_inventory(doc.source_content_html)
        if not expected_articles or stored_articles != expected_articles:
            raise RuleRevisionError(f"book {book_id}: article inventory is absent or differs from the full response "
                                    f"(response {len(expected_articles)}, extracted {len(stored_articles)})")
        if stored_supplements != expected_supplements:
            raise RuleRevisionError(f"book {book_id}: supplementary headings or clause text differ from the full response")
        item.state_history_id = observed[1]  # Used by the subsequent English file lookup.
        doc.source_response_hash = hash_bytes(response)
        doc.source_request = {
            **doc.source_request,
            "endpoint": endpoint,
            **params,
            "listed_statehistoryid": expected,
            "statehistoryid": observed[1],
            "source_content_hash": doc.source_content_hash,
        }
        return doc

    def fetch_notice(self, item: Item) -> Document:
        self.ensure_session()
        response = self.post_form(
            "/out/pds/pdsViewPop.do",
            {"BBSID": item.id, "Menuid": first_non_empty(item.menu_id, "10000016"), "_csrf": self.csrf},
        )
        body = response.decode("utf-8", errors="replace")
        doc = parse_notice_document(body, item, self.base_url)
        doc.source_response_hash = hash_bytes(response)
        doc.source_request = {
            "endpoint": "/out/pds/pdsViewPop.do",
            "BBSID": item.id,
            "Menuid": first_non_empty(item.menu_id, "10000016"),
            "source_content_hash": doc.source_content_hash,
        }
        return doc

    def download_attachment(self, att: Attachment) -> tuple[Attachment, bytes]:
        self.ensure_session()
        if att.source_url == "/web/regulation/downloadRuleFile.do":
            att = self.resolve_rule_attachment(att)
        token_body = self.post_form("/login/getData.do", {})
        csrf = self.csrf
        try:
            csrf = json.loads(token_body.decode("utf-8")).get("data", {}).get("_csrf") or csrf
        except json.JSONDecodeError:
            pass
        body = self.post_form(
            "/Download.do",
            {
                "Serverfile": att.server_file,
                "Pcfilename": att.file_name,
                "folder": att.folder,
                "_csrf": csrf,
            },
            referer=attachment_referer(att),
        )
        validate_download(att, body)
        return att, body

    def download_rule_file(self, item: Item, filecd: str, title: str) -> tuple[Attachment, bytes]:
        self.ensure_session()
        state_history_id = first_non_empty(item.state_history_id)
        if not state_history_id:
            raise RuntimeError("statehistoryid is required to download a rule file")
        body = self.post_form(
            "/web/regulation/downloadRuleFile.do",
            {
                "bookid": first_non_empty(item.book_id, item.id),
                "statehistoryid": state_history_id,
                "filecd": filecd,
                "_csrf": self.csrf,
            },
        )
        data = json.loads(body.decode("utf-8"))
        file_map = data.get("fileMap")
        if not file_map:
            raise FileNotFoundError(f"stored rule file {filecd} is not available")
        att = Attachment(
            id=slug(f"{first_non_empty(item.book_id, item.id)}-{filecd.lower()}"),
            title=title,
            file_name=file_map.get("PCFILENAME", ""),
            server_file=file_map.get("SERVERFILE", ""),
            folder="ATTACH",
            source_url="/Download.do",
            status=ATTACHMENT_PENDING,
        )
        return self.download_attachment(att)

    def resolve_rule_attachment(self, att: Attachment) -> Attachment:
        values = dict(parse.parse_qsl(att.server_file))
        values["_csrf"] = self.csrf
        body = self.post_form("/web/regulation/downloadRuleFile.do", values)
        data = json.loads(body.decode("utf-8"))
        file_map = data.get("fileMap")
        if not file_map:
            raise RuntimeError("stored rule attachment not available")
        att.file_name = file_map.get("PCFILENAME", att.file_name)
        att.server_file = file_map.get("SERVERFILE", att.server_file)
        att.folder = "ATTACH"
        return att

    def walk_tree(self, node: str, parents: list[str], limit: int) -> list[Item]:
        nodes = self.tree_nodes(node)
        items: list[Item] = []
        for item in nodes:
            title = first_non_empty(str(item.get("title", "")), str(item.get("text", "")))
            if item.get("leaf") and int(item.get("bookid") or 0) > 0:
                book_id = str(item.get("bookid"))
                items.append(
                    Item(
                        id=book_id,
                        title=title,
                        category=" / ".join(parents),
                        book_id=book_id,
                        noformyn=first_non_empty(str(item.get("noformyn", "")), "N"),
                        effective_date=normalize_date(str(item.get("startdt", ""))),
                        published_date=normalize_date(str(item.get("promuldt", ""))),
                        catalog_promuldt=str(item.get("promuldt") or ""),
                        catalog_startdt=str(item.get("startdt") or ""),
                        document_type=DOCUMENT_RULE,
                        state_history_id=str(item.get("statehistoryid") or ""),
                    )
                )
                if limit and len(items) >= limit:
                    return items
                continue
            items.extend(self.walk_tree(str(item.get("id")), [*parents, title], limit))
            if limit and len(items) >= limit:
                return items[:limit]
        return items

    def tree_nodes(self, node: str) -> list[dict[str, object]]:
        body = self.post_form(
            "/out/regulation/getTreeNode.do",
            {
                "node": node,
                "statecd": "현행",
                "mtype": "htree",
                "Menucd": "BYLAW",
                "webgbn": "OUT",
                "gbnid": "0",
                "gbn2": "out",
                "_csrf": self.csrf,
            },
        )
        return json.loads(body.decode("utf-8"))

    def get(self, path: str) -> bytes:
        return self.do("GET", path, None)

    def download_inline_asset(self, source_url: str) -> tuple[bytes, str]:
        source = parse.urlparse(source_url)
        base = parse.urlparse(self.base_url)
        if source.scheme.lower() != base.scheme.lower() or (source.hostname or "").lower() != (base.hostname or "").lower():
            raise ValueError("inline asset URL is outside the configured KRX host")
        if not source.path.startswith("/dataFile/law/img/"):
            raise ValueError("inline asset URL is outside the allowed KRX image path")
        target = source.path + (("?" + source.query) if source.query else "")
        body, content_type = self.do_response("GET", target, None, max_response_bytes=MAX_ASSET_BYTES)
        return body, content_type

    def post_form(self, path: str, values: dict[str, str], referer: str = "") -> bytes:
        return self.do("POST", path, parse.urlencode(values).encode("utf-8"), referer=referer)

    def do(self, method: str, path: str, data: bytes | None, referer: str = "") -> bytes:
        return self.do_response(method, path, data, referer=referer)[0]

    def do_response(
        self,
        method: str,
        path: str,
        data: bytes | None,
        referer: str = "",
        *,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> tuple[bytes, str]:
        last_error: Exception | None = None
        for attempt in range(4):
            self.throttle()
            req = request.Request(self.base_url + path, data=data, method=method)
            req.add_header("User-Agent", "krx-rule-markdown/0.1")
            if data is not None:
                req.add_header("Content-Type", "application/x-www-form-urlencoded")
            if self.csrf:
                req.add_header(self.csrf_header, self.csrf)
            if referer:
                req.add_header("Referer", self.base_url + referer)
            try:
                with self.opener.open(req, timeout=40) as resp:
                    content_length = resp.headers.get("Content-Length")
                    if content_length and int(content_length) > max_response_bytes:
                        raise RuntimeError(f"response exceeds {max_response_bytes} bytes")
                    body = resp.read(max_response_bytes + 1)
                    if len(body) > max_response_bytes:
                        raise RuntimeError(f"response exceeds {max_response_bytes} bytes")
                    content_type = str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    return body, content_type
            except error.HTTPError as exc:
                if exc.code not in {429, 500, 502, 503, 504}:
                    raise
                last_error = exc
            except error.URLError as exc:
                last_error = exc
            if attempt < 3:
                time.sleep(min(8.0, 0.8 * (2**attempt)))
        if last_error:
            raise last_error
        raise RuntimeError("request failed without an exception")

    def throttle(self) -> None:
        if self.rate_limit <= 0:
            return
        elapsed = time.monotonic() - self.last_request
        if self.last_request and elapsed < self.rate_limit:
            time.sleep(self.rate_limit - elapsed)
        self.last_request = time.monotonic()

    def ensure_session(self) -> None:
        if not self.csrf:
            self.bootstrap()

    def update_csrf(self, body: str) -> None:
        token = first_match(r'<meta\b[^>]*name=["\']_csrf["\'][^>]*content=["\']([^"\']+)["\']', body)
        header = first_match(r'<meta\b[^>]*name=["\']_csrf_header["\'][^>]*content=["\']([^"\']+)["\']', body)
        if not token:
            raise RuntimeError("csrf token not found")
        self.csrf = token
        self.csrf_header = header or "X-CSRF-TOKEN"


def parse_recent_items(body: str) -> list[Item]:
    items: list[Item] = []
    for board in elements_by_class(body, "div", "boardA"):
        heading = strip_tags(first_match(r"<strong\b[^>]*>(.*?)</strong>", board))
        document_type = DOCUMENT_NOTICE if "예고" in heading else DOCUMENT_RULE
        for li in re.findall(r"<li\b[^>]*>.*?</li>", board, flags=re.I | re.S):
            p = first_match(r"(<p\b[^>]*>.*?</p>)", li)
            title = first_non_empty(attr_value(p, "title"), strip_tags(p))
            onclick = attr_value(p, "onclick")
            date = normalize_date(strip_tags(first_match(r"<span\b[^>]*>(.*?)</span>", li)))
            args = parse_js_args(onclick)
            if not title or len(args) < 2:
                continue
            if document_type == DOCUMENT_NOTICE:
                items.append(Item(id=args[0], title=title, menu_id=args[1], published_date=date, document_type=document_type))
            else:
                items.append(
                    Item(
                        id=args[0],
                        book_id=args[0],
                        noformyn=args[1],
                        title=title,
                        effective_date=date,
                        document_type=document_type,
                    )
                )
    return items


class _RuleArticleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []
        self.supplements: list[tuple[str, str]] = []
        self.seen_heading = False
        self.block_tag = ""
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == 'p' and 'buchik_title' in (fields.get('class') or '').split():
            self.seen_heading = True
            self.block_tag, self.depth = tag, 1
            self.supplements.append(('heading', ''))
        elif self.seen_heading and tag == 'div' and fields.get('id') == 'jo':
            self.block_tag, self.depth = tag, 1
            self.supplements.append(('clause', ''))
        elif tag == self.block_tag:
            self.depth += 1
        if tag == "a":
            name = fields.get("name") or ""
            if re.fullmatch(r"(?:bon|buc)[0-9]+(?:bu[0-9]+)*", name):
                self.ids.append(name)
            if self.block_tag == 'p' and name:
                self.supplements.append(('anchor', name))

    def handle_endtag(self, tag):
        if tag == self.block_tag:
            self.depth -= 1
            if self.depth == 0:
                self.block_tag = ''

    def handle_data(self, data):
        if self.block_tag and (text := ' '.join(data.split())) and not self.cdata_elem:
            self.supplements.append(('text', text))


def rule_inventory(html: str) -> tuple[list[str], list[tuple[str, str]]]:
    parser = _RuleArticleParser()
    parser.feed(html)
    parser.close()
    return parser.ids, parser.supplements


def parse_rule_document(body: str, item: Item, base_url: str) -> Document:
    title = strip_tags(first_match(r"<p\b[^>]*class=[\"'][^\"']*\btitle\b[^\"']*[\"'][^>]*>(.*?)</p>", body)) or item.title
    inner = element_by_id(body, "innerbody")
    if not inner:
        raise RuleRevisionError(f"book {item.id}: missing, empty or unclosed rule body")
    source_content = sanitize_source_html(inner)
    body_md = html_to_markdown(source_content, base_url=base_url)
    # Strip markup before decoding the portal's literal &lt;시행일 : ...&gt;.
    header = re.search(r"<p\b[^>]*class=[\"'][^\"']*\bjang\b[^\"']*[\"'][^>]*>(.*?)</p>", body, re.I | re.S)
    jang = strip_tags(header.group(1)) if header else ""
    listed_effective = "" if item.effective_date == "9999-12-31" else item.effective_date
    effective = first_non_empty(extract_effective_date(jang), listed_effective)
    published = first_non_empty(extract_promul_date(jang), item.published_date)
    attachments = parse_rule_attachments(body, item)
    doc = Document(
        id=first_non_empty(item.book_id, item.id),
        title=title,
        category=item.category,
        source_url=base_url + "/out/regulation/regulationViewPop.do",
        effective_date=effective,
        published_date=published,
        source_request={k: v for k, v in (("catalog_promuldt", item.catalog_promuldt),
                                          ("catalog_startdt", item.catalog_startdt),
                                          ("detail_date_header", jang)) if v},
        collected_at=now_utc(),
        attachments=attachments,
        document_type=DOCUMENT_RULE,
        body=body_md,
        source_content_html=source_content,
        source_content_hash=hash_text(source_content),
        converter_version=CONVERTER_VERSION,
    )
    doc.content_hash = hash_text(doc.title + "\n" + doc.body)
    return doc


# Match the portal's literal file-download request, not an arbitrary occurrence
# of a history ID. Consume JS comments and strings whole so examples are inert.
_JS_LITERALS_AND_COMMENTS = re.compile(r'''
    (?://|<!--|-->)[^\r\n]* | /\* .*? (?:\*/|\Z)
  | "(?:\\.|[^"\\])*+(?:"|\Z) | '(?:\\.|[^'\\])*+(?:'|\Z) | `(?:\\.|[^`\\])*+(?:`|\Z)
''', re.VERBOSE | re.DOTALL)
_RULE_STRING = re.compile(r'[0-9]*|\.goRdoc|POST|/web/regulation/downloadRuleFile\.do|(?i:statehistoryid)')


def _mask_rule_script(match: re.Match[str]) -> str:
    token = match[0]
    if token[0] in "\"'" and token[-1] == token[0]:
        value = token[1:-1]
        return f'"{value}"' if _RULE_STRING.fullmatch(value) else '"?"'
    return '"?"' if token[0] == '`' else ' '


_RULE_SCRIPT = re.compile(r'''
    (?<![\w$.]) \$\(\s*"\.goRdoc"\s*\)\.click\(\s*function\(\s*\)\s*\{\s*
    \$\.ajax\(\s*\{\s* type\s*:\s*"POST"\s*,\s*
    url\s*:\s*"/web/regulation/downloadRuleFile\.do"\s*,\s* data\s*:\s*\{\s*
    bookid\s*:\s*"(?P<book>[0-9]+)"\s*,\s*statehistoryid\s*:\s*"(?P<history>[0-9]+)"\s*,\s*
    filecd\s*:\s*this\.name\s*\}
  | (?<![\w$.]) (?:obj\.put\(\s*"statehistoryid"\s*, | name\s*:\s*"(?i:statehistoryid)"\s*,\s*value\s*: |
                    statehistoryid\s*:) \s* "(?P<other>[0-9]*|\?)"
''', re.VERBOSE)


class _RuleIdentityParser(HTMLParser):
    inert_tags = {"template", "noscript", "textarea", "title", "iframe", "xmp", "noembed", "noframes", "plaintext"}

    def __init__(self) -> None:
        super().__init__()
        self.inert_depth = 0
        self.inline_script = False
        self.identities: set[tuple[str, str]] = set()
        self.histories: set[str] = set()

    def handle_starttag(self, tag, attrs):
        if tag in self.inert_tags:
            self.inert_depth += 1
        elif tag == "script" and not self.inert_depth:
            # Only the classic inline script used by the popup is evidence.
            attrs = dict(attrs)
            script_type = (attrs.get("type") or "").strip().lower()
            language = (attrs.get("language") or "").strip().lower()
            self.inline_script = ("src" not in attrs and "nomodule" not in attrs
                                  and script_type in {"", "text/javascript", "application/javascript"}
                                  and language in {"", "javascript"})

    def handle_endtag(self, tag):
        if tag in self.inert_tags and self.inert_depth:
            self.inert_depth -= 1
        elif tag == "script":
            self.inline_script = False

    def handle_data(self, data):
        if self.inline_script and "statehistoryid" in data.lower():
            code = _JS_LITERALS_AND_COMMENTS.sub(_mask_rule_script, data)
            for match in _RULE_SCRIPT.finditer(code):
                if match["book"] is not None:
                    self.identities.add((match["book"], match["history"]))
                elif match["other"] is not None:
                    self.histories.add(match["other"])


def extract_rule_identity(body: str) -> tuple[str, str] | None:
    parser = _RuleIdentityParser()
    parser.feed(body)
    parser.close()
    if len(parser.identities) == 1:
        identity, = parser.identities
        if not parser.histories - {identity[1]}:
            return identity
    return None


def extract_state_history_id(body: str) -> str:
    identity = extract_rule_identity(body)
    return identity[1] if identity else ""


def parse_notice_document(body: str, item: Item, base_url: str) -> Document:
    pop = first_match(r"<[^>]*class=[\"'][^\"']*\bpopTT\b[^\"']*[\"'][^>]*>(.*?)</[^>]+>", body)
    title = item.title or strip_tags(re.sub(r"<a\b[^>]*>.*?</a>", " ", pop, flags=re.I | re.S))
    content = ""
    for header in re.finditer(r"<th\b[^>]*>(.*?)</th>\s*(?=<td\b)", body, flags=re.I | re.S):
        if "내용" in strip_tags(header.group(1)):
            # Notice editors can place an entire table inside the content cell.
            # Match its closing boundary structurally so nested cells cannot
            # truncate the saved source or its converted body.
            content = element_by_tag(body[header.end():], "td")
            break
    source_content = sanitize_source_html(content)
    doc = Document(
        id=item.id,
        title=title,
        category="규정 제·개정예고",
        source_url=base_url + "/out/pds/pdsViewPop.do",
        published_date=item.published_date,
        collected_at=now_utc(),
        attachments=parse_notice_attachments(body, item),
        document_type=DOCUMENT_NOTICE,
        body=html_to_markdown(source_content, base_url=base_url),
        source_content_html=source_content,
        source_content_hash=hash_text(source_content),
        converter_version=CONVERTER_VERSION,
    )
    doc.content_hash = hash_text(doc.title + "\n" + doc.body)
    return doc


def sanitize_source_html(value: str) -> str:
    text = value or ""
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>", "", text, flags=re.I | re.S)
    text = re.sub(
        r"<meta\b(?=[^>]*\bname=[\"']_csrf(?:_header)?[\"'])[^>]*>",
        "",
        text,
        flags=re.I | re.S,
    )
    text = re.sub(
        r"<input\b(?=[^>]*\bname=[\"']_csrf[\"'])[^>]*>",
        "",
        text,
        flags=re.I | re.S,
    )
    return text.strip()


def parse_rule_attachments(body: str, item: Item) -> list[Attachment]:
    attachments: list[Attachment] = []
    seen: set[tuple[str, str]] = set()
    for att in parse_direct_download_attachments(body, item):
        key = (att.server_file, att.folder)
        if key in seen:
            continue
        seen.add(key)
        attachments.append(att)
    for tag in elements_by_class(body, "li", "filename") + elements_by_class(body, "span", "filename"):
        args = parse_js_args(attr_value(tag, "onclick"))
        if len(args) >= 3:
            title = strip_tags(tag)
            if is_excluded_current_rule_attachment(title, args[0], args[1]):
                continue
            key = (args[1], args[2])
            if key in seen:
                continue
            seen.add(key)
            attachments.append(
                Attachment(
                    id=slug(f"{first_non_empty(item.book_id, item.id)}-{args[1]}"),
                    title=title,
                    file_name=args[0],
                    server_file=args[1],
                    folder=args[2],
                    source_url="/Download.do",
                    status=ATTACHMENT_PENDING,
                )
            )
    return attachments


def parse_direct_download_attachments(body: str, item: Item) -> list[Attachment]:
    attachments: list[Attachment] = []
    doc_id = first_non_empty(item.book_id, item.id)
    for tag in onclick_tags(body, "downFile"):
        onclick = attr_value(tag, "onclick")
        if "downFileView" in onclick:
            continue
        args = parse_js_args(onclick)
        if len(args) < 3:
            continue
        title = strip_tags(tag)
        if is_excluded_current_rule_attachment(title, args[0], args[1]):
            continue
        attachments.append(
            Attachment(
                id=slug(f"{doc_id}-{args[1]}"),
                title=title,
                file_name=args[0],
                server_file=args[1],
                folder=args[2],
                source_url="/Download.do",
                status=ATTACHMENT_PENDING,
            )
        )
    return attachments


def onclick_tags(body: str, function_name: str) -> list[str]:
    out: list[str] = []
    for tag in ("span", "a", "li", "p"):
        pattern = rf"<{tag}\b[^>]*onclick=[\"'][^\"']*\b{re.escape(function_name)}\s*\([^>]*>.*?</{tag}>"
        out.extend(re.findall(pattern, body, flags=re.I | re.S))
    return out


def parse_notice_attachments(body: str, item: Item) -> list[Attachment]:
    attachments: list[Attachment] = []
    for tag in elements_by_class(body, "li", "filename"):
        args = parse_js_args(attr_value(tag, "onclick"))
        if len(args) < 3:
            continue
        attachments.append(
            Attachment(
                id=slug(f"{item.id}-{args[1]}"),
                title=strip_tags(tag),
                file_name=args[0],
                server_file=args[1],
                folder=args[2],
                source_url="/out/pds/pdsViewPop.do",
                status=ATTACHMENT_PENDING,
            )
        )
    return attachments


def safe_base(name: str, fallback: str = "") -> str:
    base = Path(name or fallback or "attachment.bin").name
    if not Path(base).suffix:
        suffix = Path(parse.urlparse(fallback).path).suffix
        if suffix:
            base += suffix
    return truncate_file_name(base)


def truncate_file_name(name: str, max_bytes: int = MAX_FILE_NAME_BYTES) -> str:
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    suffix = Path(name).suffix
    stem = name[: -len(suffix)] if suffix else name
    budget = max(1, max_bytes - len(suffix.encode("utf-8")))
    out: list[str] = []
    used = 0
    for ch in stem:
        ch_len = len(ch.encode("utf-8"))
        if used + ch_len > budget:
            break
        out.append(ch)
        used += ch_len
    shortened = "".join(out).rstrip(" ._-")
    return (shortened or "attachment") + suffix


def attachment_referer(att: Attachment) -> str:
    if att.folder == "BBS" or "/pds/" in att.source_url:
        return "/out/pds/pdsViewPop.do"
    return "/out/regulation/regulationViewPop.do"


def validate_download(att: Attachment, body: bytes) -> None:
    trimmed = body.strip()
    lower = trimmed[:128].decode("utf-8", errors="ignore").lower()
    if lower.startswith("<script") or lower.startswith("<html") or "alert(" in lower:
        raise RuntimeError("download returned HTML error response")
    suffix = Path(att.file_name).suffix.lower()
    if suffix == ".pdf" and not trimmed.startswith(b"%PDF-"):
        raise RuntimeError("downloaded file is not a PDF")
    if suffix == ".hwp" and not trimmed.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise RuntimeError("downloaded file is not an HWP OLE container")
    if suffix == ".hwpx" and not trimmed.startswith(b"PK\x03\x04"):
        raise RuntimeError("downloaded file is not an HWPX ZIP container")


def normalize_date(raw: str) -> str:
    raw = raw.strip().strip(".")
    match = re.search(r"([0-9]{4})\s*[.\-/]\s*([0-9]{1,2})\s*[.\-/]\s*([0-9]{1,2})", raw)
    if not match:
        return raw if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw) else ""
    year, month, day = match.groups()
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"


def extract_effective_date(text: str) -> str:
    return normalize_date(first_match(r"시행일\s*:\s*([0-9]{4}\s*[.\-/]\s*[0-9]{1,2}\s*[.\-/]\s*[0-9]{1,2})", text))


def extract_promul_date(text: str) -> str:
    return normalize_date(first_match(r"(?:공포일?|제정|개정|폐지)\s*[:：]?\s*"
                                      r"([0-9]{4}\s*[.\-/]\s*[0-9]{1,2}\s*[.\-/]\s*[0-9]{1,2})", text))


def parse_js_args(call: str) -> list[str]:
    inner = js_call_inner(call)
    if not inner:
        return re.findall(r"'([^']*)'", call or "")
    args: list[str] = []
    current: list[str] = []
    quote = ""
    depth = 0
    for ch in inner:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in {"'", '"'}:
            quote = ch
            current.append(ch)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        if ch == "," and depth == 0:
            args.append(eval_string_concat("".join(current)))
            current = []
            continue
        current.append(ch)
    if current:
        args.append(eval_string_concat("".join(current)))
    return args


def js_call_inner(call: str) -> str:
    call = call or ""
    start = call.find("(")
    if start < 0:
        return ""
    quote = ""
    depth = 0
    for idx in range(start, len(call)):
        ch = call[idx]
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in {"'", '"'}:
            quote = ch
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return call[start + 1 : idx]
    return call[start + 1 :]


def eval_string_concat(expr: str) -> str:
    parts = re.findall(r"'([^']*)'|\"([^\"]*)\"", expr or "")
    if not parts:
        return expr.strip()
    return "".join(left or right for left, right in parts)


def guess_mime_type(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or ""
