"""Sign-ins happen in the login browser (docker/login-browser), driven over CDP and shown to the user in /enrich.

Each sign-in gets its own browser context: separate cookies and storage, so users never see each other's
sessions, and disposing the context afterwards erases everything the sign-in left behind. Nothing outlives a
sign-in in the browser, so on Kubernetes it can run only while sign-ins are open (Deployment).
"""

import json
import logging
import re
import socket
import ssl
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

WINDOW = {"width": 1280, "height": 900}
START_TIMEOUT = 120  # seconds for a scaled-down browser to answer CDP: scheduling, an image pull, Chromium's start
log = logging.getLogger(__name__)


def _call(ws_url: str, method: str, params: dict) -> Any:
    with connect(ws_url, max_size=2**24) as ws:
        ws.send(json.dumps({"id": 1, "method": method, "params": params}))
        while (msg := json.loads(ws.recv())).get("id") != 1:
            pass
    if "error" in msg:
        raise RuntimeError(f"CDP {method}: {msg['error'].get('message')}")
    return msg["result"]


def ws_base(cdp_url: str) -> str:
    return cdp_url.replace("http", "ws", 1).rstrip("/")


class Deployment:
    """The login browser's Kubernetes Deployment, at one replica while sign-ins hold it and at zero otherwise.

    Scaled through the API with the pod's service account, which needs `patch` on this Deployment's `scale`.
    """

    API = "https://kubernetes.default.svc"
    ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")

    def __init__(self, name: str, client: httpx.Client | None = None, account: Path = ACCOUNT):
        self.name, self.account = name, account
        self.client = client or httpx.Client(base_url=self.API, timeout=10,
                                             verify=ssl.create_default_context(cafile=account / "ca.crt"))
        self.holds = 0
        self.lock = threading.Lock()

    def scale(self, replicas: int) -> None:
        namespace = (self.account / "namespace").read_text().strip()
        token = (self.account / "token").read_text().strip()  # read every time: the kubelet rotates it
        self.client.patch(f"/apis/apps/v1/namespaces/{namespace}/deployments/{self.name}/scale",
                          content=json.dumps({"spec": {"replicas": replicas}}),
                          headers={"authorization": f"Bearer {token}", "content-type": "application/merge-patch+json"}
                          ).raise_for_status()

    def hold(self, cdp_url: str, timeout: float = START_TIMEOUT) -> None:
        """Starts the browser if needed and returns once CDP answers; raises (holding nothing) if it doesn't."""
        with self.lock:
            self.scale(1)  # every time, not only for the first hold: a Helm upgrade puts the chart's 0 back
            self.holds += 1
        try:
            wait_for_cdp(cdp_url, timeout)
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        with self.lock:
            self.holds -= 1
            if self.holds == 0:
                self.stop()

    def stop(self) -> None:
        try:
            self.scale(0)
        except (httpx.HTTPError, OSError):
            log.exception("could not scale the login browser %s down", self.name)


def wait_for_cdp(cdp_url: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            httpx.get(f"{by_ip(cdp_url)}/json/version", timeout=2).raise_for_status()
            return
        except (httpx.HTTPError, OSError):  # no pod behind the Service yet, or Chromium still starting
            if time.monotonic() > deadline:
                raise TimeoutError(f"the login browser did not answer within {timeout:.0f} s") from None
            time.sleep(1)


def by_ip(cdp_url: str) -> str:
    """Chromium serves CDP (HTTP and websocket) only when Host is an IP or localhost, its DNS-rebinding guard; a
    compose service name like login-browser is neither, so connect by address. ponytail: IPv4 names only."""
    u = urlsplit(cdp_url)
    return u._replace(netloc=socket.gethostbyname(u.hostname or "") + (f":{u.port}" if u.port else "")).geturl()


class LoginTab:
    """One isolated sign-in: a fresh browser context with one tab. close() disposes all of it."""

    def __init__(self, cdp_url: str, url: str):
        self.cdp_url = by_ip(cdp_url)  # resolved per sign-in: the container's address changes when it restarts
        version = httpx.get(f"{self.cdp_url}/json/version", timeout=10)
        browser = version.raise_for_status().json()["webSocketDebuggerUrl"]
        self.browser_ws = re.sub(r"^ws://[^/]+", ws_base(self.cdp_url), browser)  # CDP reports its in-container address
        self.context = _call(self.browser_ws, "Target.createBrowserContext", {})["browserContextId"]
        self.target = _call(self.browser_ws, "Target.createTarget", {"url": url, "browserContextId": self.context, "newWindow": True})["targetId"]
        window = _call(self.browser_ws, "Browser.getWindowForTarget", {"targetId": self.target})["windowId"]
        _call(self.browser_ws, "Browser.setWindowBounds", {"windowId": window, "bounds": {"left": 0, "top": 0, **WINDOW}})

    @property
    def page_ws(self) -> str:
        return f"{ws_base(self.cdp_url)}/devtools/page/{self.target}"

    def alive(self) -> bool:
        """False once the tab is gone, usually because the browser stopped or restarted."""
        try:
            _call(self.browser_ws, "Target.getTargetInfo", {"targetId": self.target})
        except (OSError, RuntimeError, WebSocketException):
            return False
        return True

    def cookies(self, domain_suffix: str) -> list[dict]:
        """This sign-in's cookies (httpOnly included) whose domain ends with domain_suffix: name, value, domain, path."""
        found = _call(self.browser_ws, "Storage.getCookies", {"browserContextId": self.context})["cookies"]
        return [{k: c[k] for k in ("name", "value", "domain", "path")} for c in found if c["domain"].lstrip(".").endswith(domain_suffix)]

    def evaluate(self, expression: str) -> Any:
        """Runs in the tab through a session on the browser connection: the page's own websocket endpoint refuses a
        second client while the live view holds it (HTTP 500)."""
        with connect(self.browser_ws, max_size=2**24) as ws:
            def call(i: int, method: str, params: dict, session: str | None = None) -> dict:
                ws.send(json.dumps({"id": i, "method": method, "params": params} | ({"sessionId": session} if session else {})))
                while (msg := json.loads(ws.recv())).get("id") != i:
                    pass
                if "error" in msg:
                    raise RuntimeError(f"CDP {method}: {msg['error'].get('message')}")
                return msg["result"]

            session = call(1, "Target.attachToTarget", {"targetId": self.target, "flatten": True})["sessionId"]
            try:
                return call(2, "Runtime.evaluate", {"expression": expression, "returnByValue": True}, session)["result"].get("value")
            finally:
                call(3, "Target.detachFromTarget", {"sessionId": session})

    def close(self) -> None:
        _call(self.browser_ws, "Target.disposeBrowserContext", {"browserContextId": self.context})

    def dispose_others(self, keep: set[str]) -> None:
        """Erase sign-ins nobody tracks any more (left behind by a daemon restart)."""
        for ctx in _call(self.browser_ws, "Target.getBrowserContexts", {})["browserContextIds"]:
            if ctx != self.context and ctx not in keep:
                _call(self.browser_ws, "Target.disposeBrowserContext", {"browserContextId": ctx})
