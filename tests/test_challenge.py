import pytest

from arbiter.browser.challenge import detect_challenge
from arbiter.stores.base import load_selectors

SEL = load_selectors()


@pytest.mark.parametrize(
    "store,url,text,kind",
    [
        ("amazon", "https://www.amazon.com/errors/validateCaptcha?x=1", "", "captcha"),
        ("amazon", "https://www.amazon.com/dp/B0", "Enter the characters you see below", "captcha"),
        ("amazon", "https://www.amazon.com/dp/B0", "Check the box to continue. I am human", "captcha"),
        ("amazon", "https://www.amazon.com/checkpoint/validate", "", "captcha"),
        ("amazon", "https://www.amazon.com/ap/signin?openid=1", "", "signin_wall"),
        ("amazon", "https://www.amazon.com/dp/B0", "Great Value Milk $3.48", None),
        ("walmart", "https://www.walmart.com/blocked?url=abc", "", "captcha"),
        ("walmart", "https://www.walmart.com/ip/1", "Robot or human? Activate and hold the button", "captcha"),
        ("walmart", "https://www.walmart.com/ip/1", "PRESS & HOLD to confirm you are a human", "captcha"),
        ("walmart", "https://www.walmart.com/account/login?r=1", "", "signin_wall"),
        ("walmart", "https://www.walmart.com/ip/1", "Great Value Whole Milk", None),
    ],
)
def test_detect(store, url, text, kind):
    assert detect_challenge(url, text, SEL[store]["challenge"]) == kind
