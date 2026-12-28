"""内置浏览器工具: 打开 http(s) URL 并提取可读正文。

仅用 Python 标准库(http.client/urllib + html.parser),不执行 JavaScript、不带登录态。
失败一律结构化返回 ok=False 与真实原因,不编造页面内容。

SSRF / DNS rebinding 防护(safe_fetch_bytes,生图下载共用):
- 直连路径每跳只解析一次域名,校验解析出的全部 IP 均为公网
  (allow_private=True 时放行),然后直连已校验 IP,不再二次解析,
  消除"校验时公网、连接时私网"的 TOCTOU;Host 头、TLS SNI 与
  证书校验仍用原域名。重定向每跳重复同一校验。
- 走环境代理(http_proxy 等且未被 no_proxy 绕过)时由代理解析域名,
  本地不做 DNS 私网判断(Clash 等 fake-IP 198.18.0.0/15 不误杀);
  但字面私网 IP 仍拦截,包括 inet_aton 形式(2130706433、0177.0.0.1)。
  代理路径的 rebinding 防护取决于代理本身,这是已知残留。
- allow_private 且目标为字面私网 IP 时强制直连,不把内网请求交给代理。
确需抓本机/内网页面时由部署配置显式 allow_private=True。
"""
import http.client, ipaddress, re, socket, ssl, time
import urllib.error, urllib.parse, urllib.request
from html.parser import HTMLParser


class BrowserError(Exception):
    def __init__(self, message, status=502, kind="fetch_failed"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.kind = kind


_BLOCKED_MSG = ("目标是私网/回环/保留地址,已拒绝"
                "(本地部署确需抓内网时配置 browser.allow_private=true)")
# inet_aton 接受的数值主机形式:2130706433 / 0x7f000001 / 0177.0.0.1 / 127.1
_NUMERIC_HOST = re.compile(r"[0-9][0-9a-fA-FxX.]*\Z")
_REDIRECT_CODES = (301, 302, 303, 307, 308)


def _is_blocked_ip(ip):
    if (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified):
        return True
    if isinstance(ip, ipaddress.IPv6Address):
        # 内嵌 IPv4 的形式(::ffff:127.0.0.1、6to4、Teredo)按内嵌地址判
        embedded = [ip.ipv4_mapped, ip.sixtofour]
        if ip.teredo:
            embedded.append(ip.teredo[1])
        return any(e is not None and _is_blocked_ip(e) for e in embedded)
    return False


def _literal_ip(hostname):
    """主机名本身是 IP 字面量时返回 ip 对象(含 inet_aton 数值形式),否则 None。"""
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        pass
    if _NUMERIC_HOST.match(hostname):
        try:
            return ipaddress.ip_address(socket.inet_aton(hostname))
        except OSError:
            pass
    return None


def _parse_http_url(url):
    if not isinstance(url, str) or not url.strip():
        raise BrowserError("url 必填", 400, "invalid_url")
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        hostname, port = parsed.hostname, parsed.port
    except ValueError:
        raise BrowserError("URL 不合法", 400, "invalid_url")
    if parsed.scheme not in ("http", "https") or not hostname:
        raise BrowserError("只支持 http/https URL", 400, "invalid_url")
    if parsed.username or parsed.password:
        raise BrowserError("URL 不得内嵌账号密码", 400, "invalid_url")
    return parsed, port or (443 if parsed.scheme == "https" else 80)


def _default_resolver(hostname, port):
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise BrowserError(f"域名解析失败: {e}", 502, "dns_failed")
    except UnicodeError as e:
        raise BrowserError(f"域名不合法: {e}", 400, "invalid_url")
    return [(info[0], info[4]) for info in infos]


def _normalize_candidates(raw, port):
    """resolver 结果统一成 [(family, sockaddr, ip)];接受 IP 字符串或 (family, sockaddr)。"""
    out, seen = [], set()
    for item in raw or []:
        if isinstance(item, str):
            ip = ipaddress.ip_address(item)
            family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
            sockaddr = (str(ip), port, 0, 0) if ip.version == 6 else (str(ip), port)
        else:
            family, sockaddr = item
            ip = ipaddress.ip_address(sockaddr[0])
        if (family, sockaddr) not in seen:
            seen.add((family, sockaddr))
            out.append((family, sockaddr, ip))
    return out


def _default_connector(family, sockaddr, timeout):
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(sockaddr)  # 直连已校验 IP,不经域名二次解析
    except BaseException:
        sock.close()
        raise
    return sock


class _Response:
    """统一 http.client 响应与 urllib 响应/HTTPError 的最小接口。"""

    def __init__(self, status, reason, headers, read, close):
        self.status, self.reason, self.headers = status, reason, headers
        self.read, self._close = read, close

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_once(url, *, timeout, headers, allow_private,
               resolver=None, connector=None, ssl_context=None):
    """打开一跳(不跟随重定向),返回 _Response;连接时校验见模块 docstring。

    resolver(hostname, port) / connector(family, sockaddr, timeout) 为依赖注入
    钩子(自测用);注入任一即强制直连,不走环境代理。
    """
    parsed, port = _parse_http_url(url)
    hostname = parsed.hostname
    literal = _literal_ip(hostname)
    if literal is not None and not allow_private and _is_blocked_ip(literal):
        raise BrowserError(_BLOCKED_MSG, 403, "blocked_private")

    use_proxy = False
    if resolver is None and connector is None:
        # allow_private 的字面私网目标直连:代理够不到本机/内网,也不该把请求给代理
        if not (literal is not None and _is_blocked_ip(literal)):
            proxies = urllib.request.getproxies()
            if (proxies.get(parsed.scheme) or proxies.get("all")) \
                    and not urllib.request.proxy_bypass(hostname):
                use_proxy = True
    if use_proxy:
        # 代理解析域名:本地 DNS 可能是 fake-IP,拿它判私网会误杀公网域名
        req = urllib.request.Request(url, headers=headers)
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            resp = opener.open(req, timeout=timeout)
            return _Response(resp.status, resp.reason, resp.headers,
                             resp.read, resp.close)
        except urllib.error.HTTPError as e:  # 含重定向:交回上层统一处理
            return _Response(e.code, e.reason, e.headers, e.read, e.close)
        except (TimeoutError, socket.timeout) as e:
            raise BrowserError(f"抓取超时({timeout:g}s): {e}", 504, "timeout")
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise BrowserError(f"抓取超时({timeout:g}s): {e.reason}",
                                   504, "timeout")
            raise BrowserError(f"抓取失败: {e.reason}", 502, "fetch_failed")
        except (ssl.SSLError, OSError) as e:
            raise BrowserError(f"抓取失败: {e}", 502, "fetch_failed")

    # 直连:解析一次 -> 全部 IP 校验 -> 钉已校验 IP 连接
    if literal is not None:
        host_ascii = str(literal)  # 规范形式作 Host/SNI(数值形式不进证书校验)
        candidates = _normalize_candidates([str(literal)], port)
    else:
        try:
            host_ascii = hostname.encode("idna").decode("ascii")
        except UnicodeError:
            raise BrowserError("域名不合法", 400, "invalid_url")
        raw = (resolver or _default_resolver)(host_ascii, port)
        try:
            candidates = _normalize_candidates(raw, port)
        except (ValueError, TypeError, IndexError) as e:
            raise BrowserError(f"域名解析结果不合法: {e}", 502, "dns_failed")
    if not candidates:
        raise BrowserError("域名解析无结果", 502, "dns_failed")
    if not allow_private:
        for _family, _sockaddr, ip in candidates:
            if _is_blocked_ip(ip):
                raise BrowserError(_BLOCKED_MSG, 403, "blocked_private")

    deadline = time.monotonic() + timeout
    sock, last_err = None, None
    for family, sockaddr, _ip in candidates:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            sock = (connector or _default_connector)(family, sockaddr, remaining)
            break
        except (TimeoutError, socket.timeout) as e:
            last_err = BrowserError(f"连接超时({timeout:g}s): {e}", 504, "timeout")
        except OSError as e:
            last_err = BrowserError(f"连接失败: {e}", 502, "fetch_failed")
    if sock is None:
        raise last_err or BrowserError(f"连接超时({timeout:g}s)", 504, "timeout")

    conn = None
    try:
        sock.settimeout(timeout)
        if parsed.scheme == "https":
            ctx = ssl_context or ssl.create_default_context()
            # SNI 与证书校验用原域名,连接的却是已校验 IP
            sock = ctx.wrap_socket(sock, server_hostname=host_ascii)
        conn = http.client.HTTPConnection(host_ascii, port, timeout=timeout)
        conn.sock = sock  # 已连接的钉 IP socket,http.client 不再解析域名
        target = urllib.parse.quote(parsed.path or "/",
                                     safe="/%:@!$&'()*+,;=~-._")
        if parsed.query:
            target += "?" + urllib.parse.quote(
                parsed.query, safe="/?%:@!$&'()*+,;=~-._")
        conn.request("GET", target, headers=headers)  # Host 头由 host_ascii 生成
        resp = conn.getresponse()
    except (TimeoutError, socket.timeout) as e:
        if conn is not None:
            conn.close()
        sock.close()
        raise BrowserError(f"抓取超时({timeout:g}s): {e}", 504, "timeout")
    except (ssl.SSLError, http.client.HTTPException, OSError) as e:
        if conn is not None:
            conn.close()
        sock.close()
        raise BrowserError(f"抓取失败: {e}", 502, "fetch_failed")

    def _close():
        resp.close()
        conn.close()

    return _Response(resp.status, resp.reason, resp.headers, resp.read, _close)


def safe_fetch_bytes(url, *, timeout=15, max_bytes=2 * 1024 * 1024, headers=None,
                     allow_private=False, max_redirects=5, resolver=None,
                     connector=None, ssl_context=None, on_response=None):
    """安全抓取 http(s) URL 全文,返回 {status,headers,body,final_url,redirects}。

    每跳(含重定向)都走 _open_once 的连接时校验;非 2xx、超限、重定向超限
    抛 BrowserError。on_response(status, headers) 在读 body 前回调,可抛
    BrowserError 提前拒绝(如内容类型不符)。
    """
    hdrs = {}
    for k, v in (headers or {}).items():
        if k.lower() == "host":
            continue  # Host 必须与校验过的域名一致,不许调用方覆盖
        if "\r" in str(v) or "\n" in str(v):
            raise BrowserError("请求头不合法", 400, "invalid_url")
        hdrs[k] = v
    hdrs.setdefault("Accept-Encoding", "identity")
    hdrs.setdefault("Connection", "close")

    current = url.strip() if isinstance(url, str) else url
    redirects = []
    for _ in range(max_redirects + 1):
        resp = _open_once(current, timeout=timeout, headers=hdrs,
                          allow_private=allow_private, resolver=resolver,
                          connector=connector, ssl_context=ssl_context)
        with resp:
            if resp.status in _REDIRECT_CODES:
                location = resp.headers.get("Location")
                if not location:
                    raise BrowserError(f"HTTP {resp.status} 重定向无 Location",
                                       502, "http_error")
                target = urllib.parse.urljoin(current, location)
                redirects.append({"status": resp.status,
                                  "from": current, "to": target})
                current = target
                continue
            if not 200 <= resp.status < 300:
                detail = ""
                try:
                    detail = resp.read(300).decode("utf-8", "replace").strip()
                except Exception:
                    pass
                raise BrowserError(
                    f"HTTP {resp.status} {resp.reason}"
                    + (f": {detail}" if detail else ""), 502, "http_error")
            if on_response is not None:
                on_response(resp.status, resp.headers)
            declared = resp.headers.get("Content-Length")
            if declared and declared.strip().isdigit() \
                    and int(declared) > max_bytes:
                raise BrowserError(
                    f"响应过大({declared}B,上限 {max_bytes}B)", 413, "too_large")
            try:
                raw = resp.read(max_bytes + 1)
            except (TimeoutError, socket.timeout) as e:
                raise BrowserError(f"抓取超时({timeout:g}s): {e}",
                                   504, "timeout")
            except (ssl.SSLError, http.client.HTTPException, OSError) as e:
                raise BrowserError(f"抓取失败: {e}", 502, "fetch_failed")
            if len(raw) > max_bytes:
                raise BrowserError(f"响应过大(>{max_bytes}B,已截断拒绝)",
                                   413, "too_large")
            return {"status": resp.status, "headers": resp.headers, "body": raw,
                    "final_url": current, "redirects": redirects}
    raise BrowserError(f"重定向次数超过上限 {max_redirects}",
                       502, "too_many_redirects")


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
        # 依赖注入钩子(仅程序化配置,JSON 配置里不存在):自测注入解析/连接/TLS
        self.resolver = cfg.get("resolver") if callable(cfg.get("resolver")) else None
        self.connector = cfg.get("connector") if callable(cfg.get("connector")) else None
        self.ssl_context = cfg.get("ssl_context") \
            if hasattr(cfg.get("ssl_context"), "wrap_socket") else None

    @staticmethod
    def _is_blocked_ip(ip):
        return _is_blocked_ip(ip)

    def _validate_url(self, url):
        # 语法校验+协议补全+首跳私网预检(早拒);权威校验在 safe_fetch_bytes
        # 每跳连接时对实际连接的 IP 做,预检与连接之间解析翻转也由连接时校验兜底。
        if not isinstance(url, str) or not url.strip():
            raise BrowserError("url 必填", 400, "invalid_url")
        url = url.strip()
        # 地址栏友好:没写协议时按 https 处理;显式非 http(s) 仍拒绝。
        if "://" not in url:
            url = "https://" + url
        parsed, port = _parse_http_url(url)
        if not self.allow_private:
            literal = _literal_ip(parsed.hostname)
            if literal is not None:
                if _is_blocked_ip(literal):
                    raise BrowserError(_BLOCKED_MSG, 403, "blocked_private")
            elif self.resolver is None and self.connector is None:
                # 注入解析/连接时跳过预检,保证全程只解析一次并钉 IP;
                # 走代理时由代理解析,本地 fake-IP 不误杀。
                proxies = urllib.request.getproxies()
                proxied = (proxies.get(parsed.scheme) or proxies.get("all")) \
                    and not urllib.request.proxy_bypass(parsed.hostname)
                if not proxied:
                    try:
                        host_ascii = parsed.hostname.encode("idna").decode("ascii")
                    except UnicodeError:
                        raise BrowserError("域名不合法", 400, "invalid_url")
                    candidates = _normalize_candidates(
                        _default_resolver(host_ascii, port), port)
                    if not candidates:
                        raise BrowserError("域名解析无结果", 502, "dns_failed")
                    if any(_is_blocked_ip(ip) for _f, _s, ip in candidates):
                        raise BrowserError(_BLOCKED_MSG, 403, "blocked_private")
        return url

    def fetch(self, url, timeout=None, max_chars=None):
        started = time.monotonic()
        try:
            current = self._validate_url(url)
            timeout = min(max(float(timeout or self.timeout), 1), 60)
            max_chars = min(max(int(max_chars or self.max_chars), 500), 100000)

            def _check_content_type(status, headers):
                content_type = headers.get_content_type()
                if content_type not in ("text/html", "application/xhtml+xml",
                                        "text/plain", "application/json"):
                    raise BrowserError(
                        f"不支持的内容类型 {content_type}(内置浏览器只提取 HTML/文本正文)",
                        415, "unsupported_content_type")

            got = safe_fetch_bytes(
                current, timeout=timeout, max_bytes=self.max_bytes,
                headers={"User-Agent": self.user_agent,
                         "Accept": "text/html,application/xhtml+xml,"
                                   "text/plain;q=0.9,*/*;q=0.1"},
                allow_private=self.allow_private,
                max_redirects=self.max_redirects,
                resolver=self.resolver, connector=self.connector,
                ssl_context=self.ssl_context, on_response=_check_content_type)
            headers, raw = got["headers"], got["body"]
            status, final_url = got["status"], got["final_url"]
            content_type = headers.get_content_type()
            charset = headers.get_content_charset() or "utf-8"
            try:
                body = raw.decode(charset, "replace")
            except LookupError:
                body = raw.decode("utf-8", "replace")
            if content_type in ("text/html", "application/xhtml+xml"):
                parser = _TextExtractor(final_url)
                parser.feed(body)
                parser.close()
                title, text, links = parser.result()
            else:
                title, text, links = "", body.strip(), []
            truncated = len(text) > max_chars
            # 内置浏览器预览:站点是否允许被 iframe 嵌入(X-Frame-Options/CSP)
            xfo=(headers.get("X-Frame-Options") or "").strip().upper()
            csp=headers.get("Content-Security-Policy") or ""
            fa=""
            for part in csp.split(";"):
                if part.strip().lower().startswith("frame-ancestors"):
                    fa=part.strip().lower()
            embeddable=True; frame_reason=""
            if xfo in ("DENY","SAMEORIGIN"):
                embeddable=False; frame_reason=f"站点禁止嵌入(X-Frame-Options: {xfo})"
            elif fa and "*" not in fa:
                embeddable=False; frame_reason="站点禁止嵌入(CSP frame-ancestors)"
            return {
                "ok": True,
                "url": url.strip() if isinstance(url, str) else url,
                "final_url": final_url,
                "status": status,
                "content_type": content_type,
                "title": title,
                "text": text[:max_chars],
                "links": links,
                "redirects": got["redirects"],
                "bytes": len(raw),
                "truncated": truncated,
                "latency_ms": round((time.monotonic() - started) * 1000),
                "embeddable": embeddable, "frame_block_reason": frame_reason,
                "note": "静态抓取正文,未执行 JavaScript、未使用登录态",
            }
        except BrowserError as e:
            return {"ok": False, "error": e.message, "error_kind": e.kind,
                    "status": e.status,
                    "latency_ms": round((time.monotonic() - started) * 1000)}
        except Exception as e:  # 如实报,不让工具层把异常吞成空正文
            return {"ok": False, "error": f"抓取失败: {str(e)[:300]}",
                    "error_kind": "fetch_failed", "status": 502,
                    "latency_ms": round((time.monotonic() - started) * 1000)}
