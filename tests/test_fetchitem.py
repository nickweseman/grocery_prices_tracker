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


def test_result_roundtrip():
    r = FetchResult("B00EXAMPL1", "111", StoreFetch(ok=True, title="Amazon title", size="16", unit="oz"))
    assert FetchResult.from_dict(r.to_dict()) == r


class FakePage:
    def wait_for_timeout(self, ms):
        pass


def test_fetch_reads_amazon_only(monkeypatch):
    from arbiter.stores import amazon, walmart_list

    def no_walmart(self):
        raise AssertionError("the Add form must not load Walmart")
    monkeypatch.setattr(walmart_list.WalmartListAdapter, "read_list", no_walmart)
    monkeypatch.setattr(amazon.AmazonAdapter, "get_offer", lambda self, item: Offer(
        "amazon", True, list_price=D("2.17"), raw_size_text="Eggs, 12 Ct", title="Eggs, 12 Ct"))
    settings = Settings(walmart=Walmart(list_url="https://www.walmart.com/lists/WL/x"))
    r = fetch_with_page(FakePage(), settings, {"amazon": {}, "walmart": {}}, "B00EXAMPL1", "111")
    assert (r.walmart_item_id, r.amazon.size, r.amazon.unit, r.amazon.list_price) == ("111", "12", "count", "2.17")

    def blocked(self, item):
        raise Blocked("captcha")
    monkeypatch.setattr(amazon.AmazonAdapter, "get_offer", blocked)
    r = fetch_with_page(FakePage(), settings, {"amazon": {}, "walmart": {}}, "B00EXAMPL1", "111")
    assert "bot check" in r.amazon.error
