import json
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from urllib.error import HTTPError, URLError

class ServiceError(RuntimeError):
    def __init__(self, service, status):
        super().__init__(f"{service}: {status}")

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

def request(url, service, body=None, headers=None, raw=False, timeout=22, *, direct=False):
    headers = {"User-Agent":"NHL-Digest-Coursework/1.0", **(headers or {})}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode()
    try:
        req = Request(url, data=data, headers=headers)
        handlers = (NoRedirect, ProxyHandler({})) if direct else (NoRedirect,)
        with build_opener(*handlers).open(req, timeout=timeout) as response:
            result = response.read(4_000_001)
        if len(result) > 4_000_000:
            raise ServiceError(service, "ответ слишком большой")
        try:
            return result if raw else json.loads(result)
        except (ValueError, UnicodeError):
            raise ServiceError(service, "неверный формат ответа") from None
    except HTTPError as exc:
        exc.close()
        raise ServiceError(service, f"HTTP {exc.code}") from None
    except (TimeoutError, URLError, OSError, ValueError):
        raise ServiceError(service, "запрос не выполнен") from None
