"""Alpaca paper broker client. Paper only, no network in tests.

Only the paper base URL is accepted: any other URL (a live one included)
raises at construction and again on every request. Keys come from the
environment (APCA_API_KEY_ID, APCA_API_SECRET_KEY) and are read at request
time by the default credentials function. They are never logged or stored.

Reads (orders, positions, fills) are public. Placing or cancelling an order is
not: the client only does either for the one gate that bound it, by presenting
the key the gate generated (see gate.py). A client no gate has bound refuses
both, and a client can be bound once.
"""
import hmac
import json
import os
import urllib.parse
import urllib.error
import urllib.request

PAPER_BASE_URL = "https://paper-api.alpaca.markets"


class BrokerError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class OrderRefused(BrokerError):
    """The client refused to place an order (unbound client or wrong key)."""


def env_credentials():
    """Read the paper key pair from the environment at call time."""
    key = os.environ.get("APCA_API_KEY_ID")
    secret = os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        raise BrokerError("paper API keys are not set in the environment")
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def urllib_transport(method, url, headers, body):
    """Default transport: returns (status, parsed JSON). Never follows redirects."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers=dict(headers))
    if data is not None:
        req.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=15) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except ValueError:
            return e.code, None


class PaperClient:
    def __init__(self, transport=urllib_transport, credentials=env_credentials,
                 base_url=PAPER_BASE_URL):
        self._check_url(base_url)
        self._base = base_url
        self._transport = transport
        self._credentials = credentials
        self._order_key = None

    @staticmethod
    def _check_url(url):
        if url != PAPER_BASE_URL:
            raise BrokerError("only the paper endpoint %s is allowed" % PAPER_BASE_URL)

    def _request(self, method, path, body=None):
        url = self._base + path
        if not url.startswith(PAPER_BASE_URL + "/"):
            raise BrokerError("only the paper endpoint is allowed")
        status, data = self._transport(method, url, self._credentials(), body)
        return status, data

    def _bind(self, key):
        """Called once by a Gate. Later calls fail, so a gate cannot be displaced."""
        if self._order_key is not None:
            raise BrokerError("client is already bound to a gate")
        self._order_key = key

    # read back

    def _get(self, path):
        status, data = self._request("GET", path)
        if status != 200:
            raise BrokerError("GET %s failed with status %s" % (path, status), status)
        return data

    def get_account(self):
        return self._get("/v2/account")

    def list_orders(self, status="all"):
        return self._get("/v2/orders?status=%s&nested=true" % status)

    def get_order_by_client_id(self, client_order_id):
        # nested=true asks for an OCO's legs. UNCONFIRMED that this endpoint
        # honours it; without legs the gate does not treat an exit as protective.
        status, data = self._request(
            "GET", "/v2/orders:by_client_order_id?client_order_id=%s&nested=true" % urllib.parse.quote(str(client_order_id), safe=""))
        if status == 404:
            return None
        if status != 200:
            raise BrokerError("order lookup failed with status %s" % status, status)
        return data

    def list_positions(self):
        return self._get("/v2/positions")

    def list_fills(self):
        return self._get("/v2/account/activities/FILL")

    # order placement and cancel, gate only

    def _require_gate(self, key):
        if self._order_key is None or not isinstance(key, str) \
                or not hmac.compare_digest(self._order_key, key):
            raise OrderRefused("orders are accepted only through the gate")

    def cancel_order(self, order_id, key):
        """True if accepted (204), False if no longer cancelable (422)."""
        self._require_gate(key)
        status, _ = self._request(
            "DELETE", "/v2/orders/%s" % urllib.parse.quote(str(order_id), safe=""))
        if status == 204:
            return True
        if status == 422:
            return False
        raise BrokerError("cancel failed with status %s" % status, status)

    def place_order(self, order, key):
        self._require_gate(key)
        status, data = self._request("POST", "/v2/orders", order)
        if status in (200, 201):
            return data
        if status == 422:
            return None  # duplicate client_order_id, or another rejection: caller re-reads
        raise BrokerError("order rejected with status %s" % status, status)
