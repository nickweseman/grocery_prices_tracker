"""Human-like pacing: random delays between pages, longer pauses in bursts, a page cap."""
from __future__ import annotations

import random
import time
from typing import Callable

from arbiter.config import Browser


class PageCapReached(Exception):
    pass


class Pacer:
    """Call before_page() before every product-page load for one store.

    - First page loads at once; later pages wait page_delay_sec (random in range).
    - After every burst_every_pages pages (random in range, re-drawn each burst),
      wait burst_pause_sec instead.
    - Raises PageCapReached once max_pages_per_store pages have loaded.
    """

    def __init__(self, cfg: Browser, rng: random.Random | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.cfg = cfg
        self.rng = rng or random.Random()
        self.sleep = sleep
        self.pages = 0
        self._since_burst = 0
        self._next_burst = self._draw_burst()

    def _draw_burst(self) -> int:
        lo, hi = self.cfg.burst_every_pages
        return self.rng.randint(lo, hi)

    def before_page(self) -> float:
        """Wait as needed; return the seconds waited."""
        if self.pages >= self.cfg.max_pages_per_store:
            raise PageCapReached(f"page cap of {self.cfg.max_pages_per_store} reached")
        waited = 0.0
        if self.pages > 0:
            if self._since_burst >= self._next_burst:
                waited = self.rng.uniform(*self.cfg.burst_pause_sec)
                self._since_burst = 0
                self._next_burst = self._draw_burst()
            else:
                waited = self.rng.uniform(*self.cfg.page_delay_sec)
            self.sleep(waited)
        self.pages += 1
        self._since_burst += 1
        return waited

    @property
    def remaining(self) -> int:
        return self.cfg.max_pages_per_store - self.pages
