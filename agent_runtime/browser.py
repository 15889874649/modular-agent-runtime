"""内置浏览器工具: 打开 http(s) URL 并提取可读正文。

仅用 Python 标准库(urllib + html.parser),不执行 JavaScript、不带登录态。
默认拒绝解析到私网/回环/保留地址的目标,降低本地服务被当作 SSRF 跳板的风险;
确需抓本机/内网页面时由部署配置显式 allow_private=True。
失败一律结构化返回 ok=False 与真实原因,不编造页面内容。
"""
import ipaddress, re, socket, time
import urllib.error, urllib.parse, urllib.request
from html.parser import HTMLParser


class BrowserError(Exception):
    def __init__(self, message, status=502, kind="fetch_failed"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.kind = kind


class _TextExtractor(HTMLParser):
    """提取标题、正文块与链接;跳过 script/style/noscript/svg/template。"""
    SKIP = {"script", "style", "noscript", "svg", "template", "iframe"}
    BLOCK = {"p", "div", "section", "article", "main", "header", "footer",
             "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "blockquote", "pre"}

    def __init__(self, base_url):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title_parts = []
        self.parts = []
        self.links = []
        self._skip_depth = 0
        self._in_title = False
        self._link = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in self.SKIP:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "title":
            self._in_title = True
        elif tag == "a" and attrs.get("href"):
            self._link = {"url": urllib.parse.urljoin(self.base_url, attrs["href"]),
                          "text_parts": []}
        elif tag == "br":
            self.parts.append("\n")
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tag == "title":
            self._in_title = False
        elif tag == "a" and self._link is not None:
            text = " ".join("".join(self._link["text_parts"]).split())
            url = self._link["url"]
            if url.startswith(("http://", "https://")) and len(self.links) < 100:
                self.links.append({"text": text[:200], "url": url})
            self._link = None
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        if data.strip():
            self.parts.append(data)
            if self._link is not None:
                self._link["text_parts"].append(data)

    def result(self):
        title = " ".join("".join(self.title_parts).split())
        lines = []
        for raw in "".join(self.parts).splitlines():
            line = " ".join(raw.split())
            if line and (not lines or lines[-1] != line):
                lines.append(line)
        return title, "\n".join(lines), self.links


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class BrowserTool:
    """eyes/browser 工具: fetch(url) -> {ok,url,final_url,title,text,links,...}。"""

    def __init__(self, config=None):
        cfg = config or {}
        self.timeout = float(cfg.get("timeout", 15))
        self.max_bytes = int(cfg.get("max_bytes", 2 * 1024 * 1024))
        self.max_chars = int(cfg.get("max_chars", 30000))
        self.max_redirects = int(cfg.get("max_redirects", 5))
        self.allow_private = bool(cfg.get("allow_private", False))
        self.user_agent = cfg.get(
            "user_agent", "agent-runtime-browser/0.1 (+stdlib urllib)")

    def _validate_url(self, url):
        if not isinstance(url, str) or not url.strip():
            raise BrowserError("url 必填", 400, "invalid_url")
        url = url.strip()
        # 地址栏友好:没写协议时按 https 处理;显式非 http(s) 仍拒绝。
        if "://" not in url:
            url = "https://" + url
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise BrowserError("只支持 http/https URL", 400, "invalid_url")
        if parsed.username or parsed.password:
            raise BrowserError("URL 不得内嵌账号密码", 400, "invalid_url")
        try:
            port = parsed.port
        except ValueError:
            raise BrowserError("URL 端口不合法", 400, "invalid_url")
        if not self.allow_private:
            self._reject_private(parsed.hostname, port or (443 if parsed.scheme == "https" else 80),
                                 scheme=parsed.scheme)
        return url

    @staticmethod
    def _is_blocked_ip(ip):
        return (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified)

    @classmethod
    def _reject_private(cls, hostname, port, scheme="https"):
        # 字面 IP 永远拦截(代理也一样,防 http://127.0.0.1/ 直达本机)。
        try:
            literal = ipaddress.ip_address(hostname)
        except ValueError:
            literal = None
        if literal is not None:
            if cls._is_blocked_ip(literal):
                raise BrowserError(
                    "目标是私网/回环/保留地址,已拒绝"
                    "(本地部署确需抓内网时配置 browser.allow_private=true)",
                    403, "blocked_private")
            return
        # 走环境代理时由代理解析域名:本地 DNS 可能是 fake-IP
        # (Clash 等 198.18.0.0/15),拿它判私网会误杀全部公网域名。
        proxies = urllib.request.getproxies()
        if (proxies.get(scheme) or proxies.get("all")) \
                and not urllib.request.proxy_bypass(hostname):
            return
        try:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except socket.gaierror as e:
            raise BrowserError(f"域名解析失败: {e}", 502, "dns_failed")
        if not infos:
            raise BrowserError("域名解析无结果", 502, "dns_failed")
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if cls._is_blocked_ip(ip):
                raise BrowserError(
                    "目标解析到私网/回环/保留地址,已拒绝"
                    "(本地部署确需抓内网时配置 browser.allow_private=true)",
                    403, "blocked_private")

    def fetch(self, url, timeout=None, max_chars=None):
        started = time.monotonic()
        try:
            current = self._validate_url(url)
            timeout = min(max(float(timeout or self.timeout), 1), 60)
            max_chars = min(max(int(max_chars or self.max_chars), 500), 100000)
            opener = urllib.request.build_opener(_NoRedirect)
            redirects = []
            for _ in range(self.max_redirects + 1):
                req = urllib.request.Request(current, headers={
                    "User-Agent": self.user_agent,
                    "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1",
                })
                try:
                    resp = opener.open(req, timeout=timeout)
                except urllib.error.HTTPError as e:
                    if e.code in (301, 302, 303, 307, 308):
                        location = e.headers.get("Location")
                        e.close()
                        if not location:
                            raise BrowserError(f"HTTP {e.code} 重定向无 Location",
                                               502, "http_error")
                        target = urllib.parse.urljoin(current, location)
                        redirects.append({"status": e.code, "from": current, "to": target})
                        current = self._validate_url(target)
                        continue
                    detail = ""
                    try:
                        detail = e.read(300).decode("utf-8", "replace").strip()
                    except Exception:
                        pass
                    raise BrowserError(
                        f"HTTP {e.code} {e.reason}" + (f": {detail}" if detail else ""),
                        502, "http_error")
                except (TimeoutError, socket.timeout) as e:
                    raise BrowserError(f"抓取超时({timeout:g}s): {e}", 504, "timeout")
                except urllib.error.URLError as e:
                    reason = e.reason
                    if isinstance(reason, (TimeoutError, socket.timeout)):
                        raise BrowserError(f"抓取超时({timeout:g}s): {reason}",
                                           504, "timeout")
                    raise BrowserError(f"抓取失败: {reason}", 502, "fetch_failed")
                with resp:
                    status = resp.status
                    headers = resp.headers
                    content_type = headers.get_content_type()
                    if content_type not in ("text/html", "application/xhtml+xml",
                                            "text/plain", "application/json"):
                        raise BrowserError(
                            f"不支持的内容类型 {content_type}(内置浏览器只提取 HTML/文本正文)",
                            415, "unsupported_content_type")
                    declared = headers.get("Content-Length")
                    if declared and declared.isdigit() and int(declared) > self.max_bytes:
                        raise BrowserError(
                            f"页面过大({declared}B,上限 {self.max_bytes}B)",
                            413, "too_large")
                    raw = resp.read(self.max_bytes + 1)
                    if len(raw) > self.max_bytes:
                        raise BrowserError(
                            f"页面过大(>{self.max_bytes}B,已截断拒绝)",
                            413, "too_large")
                    charset = headers.get_content_charset() or "utf-8"
                    try:
                        body = raw.decode(charset, "replace")
                    except LookupError:
                        body = raw.decode("utf-8", "replace")
                    final_url = resp.geturl() or current
                if content_type in ("text/html", "application/xhtml+xml"):
                    parser = _TextExtractor(final_url)
                    parser.feed(body)
                    parser.close()
                    title, text, links = parser.result()
                else:
                    title, text, links = "", body.strip(), []
                truncated = len(text) > max_chars
                return {
                    "ok": True,
                    "url": url.strip() if isinstance(url, str) else url,
                    "final_url": final_url,
                    "status": status,
                    "content_type": content_type,
                    "title": title,
                    "text": text[:max_chars],
                    "links": links,
                    "redirects": redirects,
                    "bytes": len(raw),
                    "truncated": truncated,
                    "latency_ms": round((time.monotonic() - started) * 1000),
                    "note": "静态抓取正文,未执行 JavaScript、未使用登录态",
                }
            raise BrowserError(f"重定向次数超过上限 {self.max_redirects}",
                               502, "too_many_redirects")
        except BrowserError as e:
            return {"ok": False, "error": e.message, "error_kind": e.kind,
                    "status": e.status,
                    "latency_ms": round((time.monotonic() - started) * 1000)}
        except Exception as e:  # 如实报,不让工具层把异常吞成空正文
            return {"ok": False, "error": f"抓取失败: {str(e)[:300]}",
                    "error_kind": "fetch_failed", "status": 502,
                    "latency_ms": round((time.monotonic() - started) * 1000)}
