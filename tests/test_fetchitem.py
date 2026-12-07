"""The Add form's one-time fetch: turning offers into pre-filled values (no browser)."""
from arbiter.fetchitem import FetchResult, StoreFetch, fetch_with_page, from_offer
from arbiter.config import Settings, Walmart
from arbiter.stores.base import Blocked, Offer
from tests.conftest import D


def test_from_offer_parses_size_and_coupon():
    f = from_offer(Offer("amazon", True, list_price=D("5.49"), coupon_type="pct", coupon_value=D("0.15"),
                         raw_size_text="32 Fl Oz (Pack of 1)", title="Pickles"))
    assert (f.size, f.unit, f.list_price, f.coupon) == ("32", "fl_oz", "5.49", "15% off")


def test_from_offer_falls_back_to_title_then_warns():
    f = from_offer(Offer("walmart", True, list_price=D("4.32"), raw_size_text="9.063 x 4.000 x 5.375 in",
                         title="Butter Bread, 22 oz Bag"))
    assert (f.size, f.unit) == ("22", "oz")
    f = from_offer(Offer("walmart", True, list_price=D("1"), raw_size_text="Bananas", title="Bananas"))
    assert f.size is None and any("enter it by hand" in w for w in f.warnings)


def test_result_roundtrip_and_prefill():
    r = FetchResult("B00EXAMPL1", "111", StoreFetch(ok=True, title="Amazon title", size="16", unit="oz"),
                    StoreFetch(ok=True, title="Walmart name", size="1", unit="count"))
    r2 = FetchResult.from_dict(r.to_dict())
    assert r2 == r and r2.name == "Walmart name" and r2.unit_conflict and r2.size_unit is None


class FakePage:
    def wait_for_timeout(self, ms):
        pass


def test_fetch_reports_each_store_separately(monkeypatch):
    from arbiter.stores import amazon, walmart_list

    class ListRead:
        offers = {"111": Offer("walmart", True, list_price=D("3.76"), raw_size_text="Blackberries, 16 oz",
                               title="Blackberries, 16 oz")}

    monkeypatch.setattr(walmart_list.WalmartListAdapter, "read_list", lambda self: ListRead())

    def blocked(self, item):
        raise Blocked("captcha")
    monkeypatch.setattr(amazon.AmazonAdapter, "get_offer", blocked)
    settings = Settings(walmart=Walmart(list_url="https://www.walmart.com/lists/WL/x"))
    sel = {"amazon": {}, "walmart": {}}
    r = fetch_with_page(FakePage(), settings, sel, "B00EXAMPL1", "111")
    assert r.walmart.size == "16" and r.walmart.list_price == "3.76"
    assert "bot check" in r.amazon.error
    r = fetch_with_page(FakePage(), settings, sel, "B00EXAMPL1", "999")
    assert "not on your Walmart list" in r.walmart.error
    r = fetch_with_page(FakePage(), Settings(), sel, "B00EXAMPL1", "111")
    assert "walmart.list_url" in r.walmart.error
