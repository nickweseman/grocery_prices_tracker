import random

import pytest

from arbiter.browser.pacing import PageCapReached, Pacer
from arbiter.config import Browser


def make(cfg=None, seed=1):
    slept = []
    return Pacer(cfg or Browser(), random.Random(seed), sleep=slept.append), slept


def test_first_page_has_no_wait():
    p, slept = make()
    assert p.before_page() == 0 and slept == []


def test_delays_in_range_and_bursts():
    cfg = Browser()
    p, slept = make(cfg)
    for _ in range(40):
        p.before_page()
    assert len(slept) == 39
    bursts = [s for s in slept if s >= 30]
    normal = [s for s in slept if s < 30]
    assert all(6 <= s <= 15 for s in normal)
    assert all(30 <= s <= 90 for s in bursts)
    # 40 pages with a burst every 8-12 pages -> 3 or 4 burst pauses
    assert 3 <= len(bursts) <= 4


def test_burst_spacing_follows_config():
    cfg = Browser(burst_every_pages=[3, 3], page_delay_sec=[1, 1], burst_pause_sec=[50, 50])
    p, slept = make(cfg)
    for _ in range(10):
        p.before_page()
    assert slept == [1, 1, 50, 1, 1, 50, 1, 1, 50]


def test_page_cap():
    p, _ = make(Browser(max_pages_per_store=2))
    p.before_page()
    p.before_page()
    assert p.remaining == 0
    with pytest.raises(PageCapReached):
        p.before_page()
