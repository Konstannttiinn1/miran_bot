import pytest
from app.middlewares.sales_closure import blocks_callback, blocks_message, closure_notice

@pytest.mark.parametrize("callback", [
    "menu:buy", "menu:trial", "menu:promo", "cust:add", "cust:renew:12",
    "cust:topup:12", "plan:month1", "device:month1", "pay:stars",
    "pay:heleket", "pay:dealer", "cshop:choose:1", "checkout:promo",
    "dealer:buy_sub", "dealer:buyconfirm:month1", "dealer:renewconfirm:1:month1:0",
    "dealer:trafficconfirm:1:0", "dcat:buyok:1", "dcat:renewok:1",
    "dealer:test:confirm", "admin_topup:123", "admin_act:add7:123",
])
def test_closed_sales_callbacks(callback):
    assert blocks_callback(callback)

@pytest.mark.parametrize("callback", [
    "menu:my_vpn", "menu:get_link", "menu:reset_link:confirm", "menu:support",
    "cust:link:1", "cust:card:1", "back:main", "dealer:balance",
    "dealer:history", "dealer_ok:123", "dealer_no:123", "dealer:income:123:0",
])
def test_existing_customer_and_order_actions(callback):
    assert not blocks_callback(callback)

def test_sales_state_and_commands():
    assert blocks_message("code", "PromoRedeem:code")
    assert blocks_message("10", "DealerTestForm:days")
    assert blocks_message("/testvpn@orion_bot", None)
    assert not blocks_message("/start", "Purchase:choosing_payment")
    assert not blocks_message("", "Purchase:waiting_receipt")
    assert not blocks_message("/paysupport", None)

def test_notices_fit_telegram_alert():
    for lang in ("fa", "ru", "en", "unknown"):
        assert 0 < len(closure_notice(lang)) <= 200
