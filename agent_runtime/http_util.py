import time, urllib.request, urllib.error
RETRYABLE = {408, 429, 500, 502, 503, 504}
DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36 modular-agent-runtime"
class HttpRequestError(RuntimeError):
    """HTTP 请求最终失败(重试耗尽或不可重试): 带 status(无响应为 None)与 attempts。"""
    def __init__(self, message, status=None, attempts=1):
        super().__init__(message); self.status = status; self.attempts = attempts
def _retry_delay(err, backoff_s, attempt):
    delay = backoff_s * (2 ** attempt)
    if isinstance(err, urllib.error.HTTPError):
        ra = err.headers.get("Retry-After") if err.headers else None
        try: delay = max(delay, float(ra))
        except (TypeError, ValueError): pass
    return min(delay, 5.0)
def request_with_retry(url, body, headers, timeout=60, max_retries=2, backoff_s=0.5):
    """POST body(bytes),对 408/429/5xx 与连接/超时错误指数退避重试(尊重 Retry-After,上限5s);
    其余 4xx 不重试。成功返回 (response, attempts),调用方负责读完并关闭 response;
    失败抛 HttpRequestError。流式响应在拿到响应头后即返回,中途断流不在此重试。"""
    attempts = 0
    while True:
        attempts += 1
        h = dict(headers)
        if not any(k.lower() == "user-agent" for k in h): h["User-Agent"] = DEFAULT_UA
        if not any(k.lower() == "accept" for k in h): h["Accept"] = "application/json"
        req = urllib.request.Request(url, data=body, method="POST", headers=h)
        try:
            return urllib.request.urlopen(req, timeout=timeout), attempts
        except urllib.error.HTTPError as e:
            detail = ""
            try: detail = e.read().decode("utf-8", "replace")[:200]
            except Exception: pass
            if e.code in RETRYABLE and attempts <= max_retries:
                time.sleep(_retry_delay(e, backoff_s, attempts - 1)); continue
            raise HttpRequestError(f"HTTP {e.code}: {detail}", status=e.code, attempts=attempts) from e
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if attempts <= max_retries:
                time.sleep(_retry_delay(e, backoff_s, attempts - 1)); continue
            raise HttpRequestError(f"连接失败/超时({timeout}s): {e}", attempts=attempts) from e
