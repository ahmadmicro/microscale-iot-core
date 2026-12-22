"""The hub tells the cloud where its LAN dashboard is (hub/cloud_link.py `_report_lan`): after it
logs in, when its address changes, and every few hours; never while it has no token."""
import sys

from conftest import ROOT

sys.path.insert(0, str(ROOT))

import hub.cloud_link as cl  # noqa: E402
from hub.cloud_link import CloudLink  # noqa: E402

API = "http://api.test"


class FakeCloud:
    def __init__(self):
        self.lan: list[dict] = []
        self.status = 200

    def __call__(self, method, url, body, headers):
        path = url[len(API):]
        if path == "/token":
            return 200, {"site": "shop-a", "device": "hub-abc234", "username": "u", "token": "jwt",
                         "role": "hub", "expires_in": 86400}
        if (method, path) == ("PUT", "/hub/lan"):
            assert headers["Authorization"] == "Bearer jwt"
            self.lan.append(body)
            return self.status, {}
        raise AssertionError(f"unexpected {method} {path}")


def _link(tmp_path, cloud, clock):
    code = tmp_path / "lan.code"
    code.write_text("abcdef-123\n")
    cfg = {"hub": {"api": API, "key": "msk_test"}, "state_dir": str(tmp_path / "data"),
           "local_api": {"key": "lk"}, "local_broker": {"password": "pw"},
           "lan": {"host": "hub-abc234.local", "code_file": str(code)}}
    link = CloudLink(cfg, http=cloud, clock=clock)
    link.session.login()
    return link


def test_reports_after_login_on_change_and_every_few_hours(tmp_path, monkeypatch):
    now = [1000.0]
    cloud = FakeCloud()
    link = _link(tmp_path, cloud, lambda: now[0])
    addr = ["192.168.1.23"]
    monkeypatch.setattr(link, "_lan_addresses", lambda: list(addr))

    link._report_lan()
    assert cloud.lan == [{"host": "hub-abc234.local", "addresses": ["192.168.1.23"], "code": "abcdef-123"}]
    link._report_lan()                                   # checked again too soon: nothing
    now[0] += cl.LAN_CHECK_S
    link._report_lan()                                   # same report, not stale: nothing
    assert len(cloud.lan) == 1

    addr[:] = ["192.168.1.40"]                           # the router gave it a new address
    now[0] += cl.LAN_CHECK_S
    link._report_lan()
    assert cloud.lan[-1]["addresses"] == ["192.168.1.40"]

    now[0] += cl.LAN_EVERY_S                             # unchanged for hours: sent again
    link._report_lan()
    assert len(cloud.lan) == 3


def test_a_refused_report_is_tried_again(tmp_path, monkeypatch):
    now = [1000.0]
    cloud = FakeCloud()
    cloud.status = 503
    link = _link(tmp_path, cloud, lambda: now[0])
    monkeypatch.setattr(link, "_lan_addresses", lambda: ["10.0.0.5"])
    link._report_lan()
    cloud.status = 200
    now[0] += cl.LAN_CHECK_S
    link._report_lan()
    assert len(cloud.lan) == 2


def test_nothing_without_a_token(tmp_path):
    cloud = FakeCloud()
    link = _link(tmp_path, cloud, lambda: 1000.0)
    link.session.token = None
    link._report_lan()
    assert cloud.lan == []


def test_the_address_is_never_loopback(tmp_path):
    link = _link(tmp_path, FakeCloud(), lambda: 1000.0)
    assert all(not a.startswith("127.") for a in link._lan_addresses())
