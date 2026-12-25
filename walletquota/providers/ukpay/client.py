"""Session-based client for the single UKPAY order-list endpoint."""

from decimal import Decimal
from http.client import HTTPException, IncompleteRead
import json
import math
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


URL = "https://app-api.ukpaycenter.com/app/api/orderOut/searchList"
SESSION_FILE = Path(__file__).resolve().parents[3] / ".local-secrets/spro-deal-session.json"


class PoolError(Exception):
    def __init__(self, category, message):
        super().__init__(message)
        self.category = category


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class UKPayClient:
    def __init__(self, values):
        try:
            path = Path(values.get("UKPAY_SESSION_FILE", SESSION_FILE)).expanduser()
            session = json.loads(path.read_text(encoding="utf-8"))
            self._headers = {k: session[k] for k in ("appToken", "memberCode")}
            self.timeout = float(values.get("UKPAY_TIMEOUT_SECONDS", 30))
            self.delay = int(values.get("UKPAY_REQUEST_DELAY_MS", 1000)) / 1000
            if (not math.isfinite(self.timeout) or self.timeout <= 0 or self.delay < 0
                    or values.get("UKPAY_API_BASE")
                    or not all(isinstance(v, str) and v.strip() and v.isascii()
                               and v.isprintable() for v in self._headers.values())):
                raise ValueError
        except (KeyError, TypeError, ValueError, OSError, OverflowError, RuntimeError):
            raise PoolError("configuration", "Check UKPAY_SESSION_FILE and UKPAY settings") from None
        self._headers.update({
            "packageName": "com.nh.spro.deal", "version": "4.1.1", "versionCode": "51",
            "User-Agent": "WalletQuota/ukpay-readonly/1.0",
            "Accept": "application/json", "Content-Type": "application/json; charset=utf-8",
        })
        self._opener = build_opener(_NoRedirect())
        self.retry_count = 0

    def fetch(self, tab):
        body = json.dumps({"orderAmountRange": str(tab)}, separators=(",", ":"))
        try:
            for attempt in range(2):
                request = Request(URL, data=body.encode("utf-8"), headers=self._headers, method="POST")
                try:
                    with self._opener.open(request, timeout=self.timeout) as response:
                        if getattr(response, "headers", {}).get("needUpdateFlag") == "2":
                            raise PoolError("upgrade", "UKPAY requires a client update")
                        reply = json.load(response, parse_float=Decimal)
                    break
                except (IncompleteRead, ConnectionResetError, TimeoutError):
                    if attempt:
                        raise
                    self.retry_count += 1
                    time.sleep(self.delay)
        except HTTPError as exc:
            if exc.fp is not None:
                exc.close()
            if exc.code == 403:
                raise PoolError("access", "UKPAY denied access (HTTP 403)") from None
            if exc.code == 401:
                raise PoolError("authentication", "Renew UKPAY session") from None
            raise PoolError("api", "UKPAY HTTP request failed") from None
        except (HTTPException, OSError, ValueError, OverflowError):
            raise PoolError("api", "UKPAY list request failed") from None

        if not isinstance(reply, dict):
            raise PoolError("data", "Invalid UKPAY response")
        status = str(reply.get("status"))
        if status in ("401", "403", "601"):
            raise PoolError("authentication", "Renew UKPAY session")
        if status != "200":
            raise PoolError("api", "UKPAY rejected the list request")
        if not isinstance(reply.get("body"), list):
            raise PoolError("data", "UKPAY response has no order list")
        return reply["body"]
