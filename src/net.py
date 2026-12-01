"""HTTP for the Discord and Trello APIs: JSON requests that wait out rate limits instead of hitting them."""
import collections
import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from out import die

UA = "DiscordBot (https://github.com/riesegarder/flow-ctx, ctx)"


class ApiError(Exception):
    def __init__(self, service, status, path, body):
        self.status = status
        self.path = path
        self.body = body if isinstance(body, dict) else {}
        self.code = self.body.get("code")
        msg = self.body.get("message") or (body if isinstance(body, str) else "") or ""
        super().__init__(f"{service} {status} on {path}: {str(msg)[:200]}")


def urllib_send(url, headers, method="GET", data=None, timeout=60):
    """(status, headers, body bytes). Never raises for HTTP status codes."""
    req = urllib.request.Request(url, headers=headers, method=method, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b""


def decode(raw):
    try:
        return json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw.decode("utf-8", "replace")


class Client:
    """Shared by threads. `send` is replaceable for tests."""

    service = "api"
    base = ""
    retries = 6

    def __init__(self, send=None, sleep=time.sleep, clock=time.monotonic):
        self.send = send or urllib_send
        self.sleep = sleep
        self.clock = clock
        self.calls = 0
        self.waited = 0.0
        self.lock = threading.Lock()

    def headers(self):
        return {"User-Agent": UA}

    def wait(self, seconds):
        if seconds > 0:
            with self.lock:
                self.waited += seconds
            self.sleep(seconds)

    def url(self, path, params):
        q = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        return self.base + path + ("?" + q if q else "")

    def get(self, path, **params):
        return self.request("GET", path, params=params)

    def request(self, method, path, body=None, content_type="application/json", params=None):
        """body: a dict (sent as JSON) or bytes (sent as content_type)."""
        url = self.url(path, params)
        headers = self.headers()
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body
            headers = {**headers, "Content-Type": content_type}
        failures = 0
        while True:
            self.before(path)
            with self.lock:
                self.calls += 1
            try:
                status, headers_, raw = (self.send(url, headers) if method == "GET" else self.send(url, headers, method, data))
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                failures += 1
                if failures > self.retries:
                    die(f"{self.service}: no connection ({getattr(e, 'reason', e)}); run again to continue where it stopped")
                self.wait(min(60, 2 ** failures) + random.random())
                continue
            answer = decode(raw)
            self.after(path, headers_)
            if status == 429:
                failures += 1
                if failures > 20:
                    die(f"{self.service}: still rate limited after 20 waits; try again later")
                self.wait(self.retry_after(path, headers_, answer))
                continue
            if status >= 500:
                failures += 1
                if failures > self.retries:
                    raise ApiError(self.service, status, path, answer)
                self.wait(min(60, 2 ** failures) + random.random())
                continue
            if status >= 400:
                raise ApiError(self.service, status, path, answer)
            return answer

    # rate limiting, per service
    def before(self, path):
        pass

    def after(self, path, headers):
        pass

    def retry_after(self, path, headers, body):
        try:
            return float(headers.get("retry-after") or 5)
        except ValueError:
            return 5.0


class Discord(Client):
    """Follows Discord's per-route buckets (X-RateLimit-* headers) and the global limit."""

    service = "Discord"
    base = "https://discord.com/api/v10"
    per_second = 40  # global limit is 50/s per bot

    def __init__(self, token, **kw):
        super().__init__(**kw)
        self.token = token
        self.routes = {}  # route -> bucket hash
        self.buckets = {}  # bucket -> [remaining, reset_at]
        self.global_until = 0.0
        self.recent = collections.deque()

    def headers(self):
        return {"User-Agent": UA, "Authorization": f"Bot {self.token}"}

    def before(self, path):
        while True:
            with self.lock:
                now = self.clock()
                pause = self.global_until - now
                while self.recent and now - self.recent[0] >= 1:
                    self.recent.popleft()
                if pause <= 0 and len(self.recent) >= self.per_second:
                    pause = 1 - (now - self.recent[0])
                b = self.buckets.get(self.routes.get(path))
                if pause <= 0 and b:
                    if now >= b[1]:
                        b[0] = max(b[0], 1)
                    elif b[0] <= 0:
                        pause = b[1] - now
                if pause <= 0:
                    self.recent.append(now)
                    if b:
                        b[0] -= 1
                    return
            self.wait(pause + 0.05)

    def after(self, path, headers):
        bucket = headers.get("x-ratelimit-bucket")
        if not bucket:
            return
        try:
            remaining = int(headers.get("x-ratelimit-remaining", 1))
            reset_after = float(headers.get("x-ratelimit-reset-after", 0))
        except ValueError:
            return
        key = bucket + ":" + path  # buckets are shared per top-level resource, which is in the path
        with self.lock:
            self.routes[path] = key
            self.buckets[key] = [remaining, self.clock() + reset_after]

    def retry_after(self, path, headers, body):
        wait = float((body or {}).get("retry_after") or headers.get("retry-after") or 1) if isinstance(body, dict) else 1.0
        if (isinstance(body, dict) and body.get("global")) or headers.get("x-ratelimit-scope") == "global":
            with self.lock:
                self.global_until = self.clock() + wait
        return wait + 0.1


class Trello(Client):
    """Keeps under Trello's 100 calls per 10 s per token. Key and token go in a header, never the URL."""

    service = "Trello"
    base = "https://api.trello.com/1"
    window = 10.0
    per_window = 80

    def __init__(self, key, token, **kw):
        super().__init__(**kw)
        self.key = key
        self.token = token
        self.recent = collections.deque()

    def headers(self):
        return {"User-Agent": UA, "Accept": "application/json",
                "Authorization": f'OAuth oauth_consumer_key="{self.key}", oauth_token="{self.token}"'}

    def before(self, path):
        while True:
            with self.lock:
                now = self.clock()
                while self.recent and now - self.recent[0] >= self.window:
                    self.recent.popleft()
                if len(self.recent) < self.per_window:
                    self.recent.append(now)
                    return
                pause = self.window - (now - self.recent[0])
            self.wait(pause + 0.05)

    def retry_after(self, path, headers, body):
        return super().retry_after(path, headers, body) if headers.get("retry-after") else 10.0
