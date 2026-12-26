"""Stop new sales during the Orion wind-down without cancelling paid orders."""
import logging

from aiogram import BaseMiddleware, types

from app.config import settings

log = logging.getLogger(__name__)

NOTICES = {
    "fa": "اطلاعیه: به دلیل استقبال کم، پروژه Orion VPN در حال تعطیلی است. اشتراک‌های فعال تا پایان اعتبارشان کار می‌کنند. خرید، تمدید و افزایش حجم دیگر امکان‌پذیر نیست.",
    "ru": "Из-за низкой активности проект Orion VPN закрывается. Действующие подписки продолжат работать до конца срока. Новые покупки, продления и докупка трафика недоступны.",
    "en": "Due to low activity, Orion VPN is closing. Active subscriptions will work until their expiry. New purchases, renewals and traffic top-ups are unavailable.",
}

def closure_notice(lang: str) -> str:
    return NOTICES.get(lang, NOTICES["fa"])


BLOCKED_EXACT = {
    "menu:buy", "menu:trial", "menu:promo", "cust:add", "back:plans",
    "dealer:buy_sub", "dealer:test_link", "dealer:test:confirm",
    "dealer:promo:new", "dealer:promo:confirm",
}
BLOCKED_PREFIXES = (
    "plan:", "device:", "pay:", "checkout:", "cshop:", "dcat:",
    "cust:renew:", "cust:topup:",
    "dealer:buyplan:", "dealer:buydevices:", "dealer:buyconfirm:",
    "dealer:renew:", "dealer:renewplan:", "dealer:renewdevices:",
    "dealer:renewconfirm:", "dealer:traffic:", "dealer:trafficconfirm:",
    "dealer:test:back:", "dealer:test:extend:",
    "dealer:promo:kind:", "dealer:promo:back:",
    "admin_act:add7:", "admin_topup:",
)
BLOCKED_COMMANDS = {"/testvpn", "/topup"}
BLOCKED_STATES = {
    "Purchase:choosing_plan", "Purchase:choosing_devices",
    "Purchase:choosing_payment", "Purchase:entering_promo",
    "Renew:choosing_payment", "TrafficTopup:choosing_package",
    "TrafficTopup:choosing_payment", "PromoRedeem:code",
    "DealerTestManage:extend_days", "Admin:waiting_topup_amount",
}

def blocks_callback(data: str) -> bool:
    return data in BLOCKED_EXACT or data.startswith(BLOCKED_PREFIXES)

def blocks_message(text: str, state: str | None) -> bool:
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.split() else ""
    if command.startswith("/"):
        return command in BLOCKED_COMMANDS
    return (state in BLOCKED_STATES or
            bool(state and state.startswith(("DealerTestForm:", "DealerPromoForm:"))))

async def _notice_for(event) -> str:
    tg = event.from_user
    lang = (tg.language_code or "").split("-", 1)[0]
    if tg.id in settings.admin_list:
        return closure_notice("ru")
    try:
        from app.repositories.db_repo import get_user_by_tg
        user = await get_user_by_tg(tg.id)
        if user and user.lang_selected:
            lang = user.lang
    except Exception:
        log.warning("Could not read language for closure notice")
    return closure_notice(lang)

class SalesClosureMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if not settings.sales_closed:
            return await handler(event, data)
        if isinstance(event, types.PreCheckoutQuery):
            # New charges, including old unpaid Stars invoices, must be rejected.
            return await event.answer(ok=False, error_message=await _notice_for(event))
        if isinstance(event, types.CallbackQuery) and blocks_callback(event.data or ""):
            return await event.answer(await _notice_for(event), show_alert=True)
        if isinstance(event, types.Message):
            # Never intercept receipts for existing orders or successful payment updates.
            if event.successful_payment:
                return await handler(event, data)
            state = data.get("state")
            current = await state.get_state() if state else None
            if blocks_message(event.text or "", current):
                return await event.answer(await _notice_for(event))
        return await handler(event, data)
