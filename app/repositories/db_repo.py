from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.database.engine import async_session_factory
from app.database.models import (
    CommercialTariff,
    AnalyticsSale,
    DealerLog,
    DealerSubscription,
    DealerTest,
    Order,
    PromoCode,
    PromoRedemption,
    Subscription,
    TrialClaim,
    User,
    utcnow,
)
from app.utils.promo_pricing import discounted_amount, discounted_toman
from app.config import settings
from app.repositories.customer_subscriptions_repo import SubscriptionLimitReached

async def get_or_create_user(telegram_id: int, username: str | None = None) -> User:
    async with async_session_factory() as session:
        result = await session.execute(select(User).where(User.telegram_id == telegram_id))
        user = result.scalar_one_or_none()
        if user is None:
            user = User(telegram_id=telegram_id, username=username)
            session.add(user)
            await session.commit()
            await session.refresh(user)
        elif username and user.username != username:
            user.username = username
            await session.commit()
            await session.refresh(user)
        return user


async def get_user_by_id(user_id: int) -> User | None:
    async with async_session_factory() as session:
        return await session.get(User, user_id)


async def get_user_by_tg(telegram_id: int) -> User | None:
    async with async_session_factory() as session:
        result = await session.execute(select(User).where(User.telegram_id == telegram_id))
        return result.scalar_one_or_none()


async def get_user_by_username(username: str) -> User | None:
    """Ищет уже известного боту пользователя по username, без @."""
    clean = username.lstrip("@").strip().lower()
    if not clean:
        return None
    async with async_session_factory() as session:
        result = await session.execute(
            select(User).where(func.lower(User.username) == clean)
        )
        return result.scalar_one_or_none()


async def set_user_role(telegram_id: int, role: str) -> None:
    async with async_session_factory() as session:
        result = await session.execute(select(User).where(User.telegram_id == telegram_id))
        user = result.scalar_one_or_none()
        if user is not None:
            user.role = role
            await session.commit()


async def set_user_lang(telegram_id: int, lang: str) -> None:
    async with async_session_factory() as session:
        result = await session.execute(select(User).where(User.telegram_id == telegram_id))
        user = result.scalar_one_or_none()
        if user is not None:
            user.lang = lang
            user.lang_selected = True
            await session.commit()


async def set_user_blocked(telegram_id: int, blocked: bool) -> None:
    async with async_session_factory() as session:
        result = await session.execute(select(User).where(User.telegram_id == telegram_id))
        user = result.scalar_one_or_none()
        if user is not None:
            user.is_blocked = blocked
            await session.commit()


async def delete_user_full(telegram_id: int) -> None:
    """Удаляет юзера вместе с подпиской, заказами и логами."""
    async with async_session_factory() as session:
        result = await session.execute(select(User).where(User.telegram_id == telegram_id))
        user = result.scalar_one_or_none()
        if user is None:
            return
        uid = user.id
        promo_ids = [
            value for value in (
                await session.execute(
                    select(PromoCode.id).where(PromoCode.dealer_id == uid)
                )
            ).scalars().all()
        ]
        redemptions = await session.execute(
            select(PromoRedemption).where(
                (PromoRedemption.user_id == uid)
                | (PromoRedemption.promo_id.in_(promo_ids))
            )
        )
        for redemption in redemptions.scalars().all():
            await session.delete(redemption)
        # Orders now reference individual subscription IDs: delete them first.
        for model, column in ((Order, Order.user_id),
                              (Subscription, Subscription.user_id),
                              (DealerSubscription, DealerSubscription.dealer_id),
                              (DealerTest, DealerTest.dealer_id),
                              (PromoCode, PromoCode.dealer_id),
                              (DealerLog, DealerLog.dealer_id)):
            rows = await session.execute(select(model).where(column == uid))
            for row in rows.scalars().all():
                await session.delete(row)
        await session.delete(user)
        await session.commit()


async def list_dealers() -> list[User]:
    async with async_session_factory() as session:
        result = await session.execute(select(User).where(User.role == "dealer"))
        return list(result.scalars().all())


async def change_dealer_balance(user_id: int, delta: float) -> None:
    async with async_session_factory() as session:
        user = await session.get(User, user_id)
        if user is not None:
            user.dealer_balance = float(user.dealer_balance) + delta
            await session.commit()


async def claim_dealer_order(order_id: int, dealer_id: int) -> tuple[str, Order | None]:
    """Атомарно резервирует заказ за дилером и списывает его внутренний баланс."""
    async with async_session_factory() as session:
        async with session.begin():
            order = (
                await session.execute(
                    select(Order).where(Order.id == order_id).with_for_update()
                )
            ).scalar_one_or_none()
            if order is None or order.status != "pending_dealer":
                return "processed", order
            if order.order_type.startswith("managed_traffic:") and order.user_id != dealer_id:
                return "not_dealer", order

            dealer = (
                await session.execute(
                    select(User).where(User.id == dealer_id).with_for_update()
                )
            ).scalar_one_or_none()
            if dealer is None or dealer.role != "dealer":
                return "not_dealer", order

            price = float(order.amount)
            if float(dealer.dealer_balance) < price:
                return "insufficient", order

            claimed = await session.execute(
                update(Order).where(Order.id == order_id, Order.status == "pending_dealer")
                .values(status="dealer_processing").execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                return "processed", order

            dealer.dealer_balance = float(dealer.dealer_balance) - price
            order.status = "dealer_processing"
            order.dealer_id = dealer_id
            await session.flush()
            return "claimed", order


async def complete_dealer_order(order_id: int, dealer_id: int) -> bool:
    async with async_session_factory() as session:
        async with session.begin():
            order = (
                await session.execute(
                    select(Order).where(Order.id == order_id).with_for_update()
                )
            ).scalar_one_or_none()
            if (
                order is None
                or order.status != "dealer_processing"
                or order.dealer_id != dealer_id
            ):
                return False
            order.status = "paid"
            session.add(
                DealerLog(
                    dealer_id=dealer_id,
                    action="confirm",
                    order_id=order_id,
                    details={"amount": float(order.amount)},
                )
            )
            from app.repositories.analytics_repo import record_order_sale
            await record_order_sale(session, order)
            return True


async def rollback_dealer_order(order_id: int, dealer_id: int) -> bool:
    """Возвращает баланс, если после подтверждения не удалось выдать VPN."""
    async with async_session_factory() as session:
        async with session.begin():
            order = (
                await session.execute(
                    select(Order).where(Order.id == order_id).with_for_update()
                )
            ).scalar_one_or_none()
            if (
                order is None
                or order.status != "dealer_processing"
                or order.dealer_id != dealer_id
            ):
                return False

            dealer = (
                await session.execute(
                    select(User).where(User.id == dealer_id).with_for_update()
                )
            ).scalar_one_or_none()
            if dealer is not None:
                dealer.dealer_balance = float(dealer.dealer_balance) + float(order.amount)

            order.status = "failed"
            await release_failed_order_promo(session, order_id)
            session.add(
                DealerLog(
                    dealer_id=dealer_id,
                    action="rollback",
                    order_id=order_id,
                    details={"amount": float(order.amount)},
                )
            )
            return True


async def reject_dealer_order(order_id: int, dealer_id: int) -> Order | None:
    """Первый дилер, отклонивший ещё ожидающий заказ, закрывает его."""
    async with async_session_factory() as session:
        async with session.begin():
            order = (
                await session.execute(
                    select(Order).where(Order.id == order_id).with_for_update()
                )
            ).scalar_one_or_none()
            if order is None or order.status != "pending_dealer":
                return None
            order.status = "failed"
            order.dealer_id = dealer_id
            await release_failed_order_promo(session, order_id)
            # Rejected bank receipts never reached the panel; free the reserved slot.
            if order.subscription_id is not None:
                slot = await session.get(Subscription, order.subscription_id)
                if slot is not None and slot.status == "pending" and not slot.is_primary:
                    slot.status = "cancelled"
            session.add(
                DealerLog(
                    dealer_id=dealer_id,
                    action="reject",
                    order_id=order_id,
                )
            )
            await session.flush()
            return order




async def reserve_dealer_test_slot(
    dealer_id: int,
    daily_limit: int,
    tz_name: str,
    days: int,
    traffic_gb: int,
) -> tuple[str, int | None, int]:
    """Атомарно резервирует один дневной слот на выдачу тестовой ссылки.

    Возвращает (status, log_id, used_after_reservation).
    В лимит входят уже выданные ссылки и незавершённые резервы.
    """
    if daily_limit <= 0:
        return "limit", None, 0

    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc

    now_utc = datetime.now(timezone.utc)
    local_now = now_utc.astimezone(tz)
    local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    local_end = local_start + timedelta(days=1)
    start_utc = local_start.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = local_end.astimezone(timezone.utc).replace(tzinfo=None)

    async with async_session_factory() as session:
        async with session.begin():
            dealer = (
                await session.execute(
                    select(User).where(User.id == dealer_id).with_for_update()
                )
            ).scalar_one_or_none()
            if dealer is None or dealer.role != "dealer":
                return "not_dealer", None, 0

            used = (
                await session.execute(
                    select(func.count(DealerLog.id)).where(
                        DealerLog.dealer_id == dealer_id,
                        DealerLog.action.in_(["test_link_reserved", "test_link_issued"]),
                        DealerLog.created_at >= start_utc,
                        DealerLog.created_at < end_utc,
                    )
                )
            ).scalar_one()

            if int(used) >= daily_limit:
                return "limit", None, int(used)

            entry = DealerLog(
                dealer_id=dealer_id,
                action="test_link_reserved",
                details={"days": days, "traffic_gb": traffic_gb},
            )
            session.add(entry)
            await session.flush()
            return "reserved", entry.id, int(used) + 1


async def complete_dealer_test_slot(log_id: int, xui_email: str) -> bool:
    """Помечает зарезервированный слот успешно выданным, не сохраняя subId."""
    async with async_session_factory() as session:
        async with session.begin():
            entry = (
                await session.execute(
                    select(DealerLog).where(DealerLog.id == log_id).with_for_update()
                )
            ).scalar_one_or_none()
            if entry is None or entry.action != "test_link_reserved":
                return False
            details = dict(entry.details or {})
            details["xui_email"] = xui_email
            entry.details = details
            entry.action = "test_link_issued"
            return True


async def fail_dealer_test_slot(log_id: int, error: str) -> bool:
    """Освобождает дневной лимит после ошибки 3x-UI, сохраняя запись для аудита."""
    async with async_session_factory() as session:
        async with session.begin():
            entry = (
                await session.execute(
                    select(DealerLog).where(DealerLog.id == log_id).with_for_update()
                )
            ).scalar_one_or_none()
            if entry is None or entry.action != "test_link_reserved":
                return False
            details = dict(entry.details or {})
            details["error"] = str(error)[:200]
            entry.details = details
            entry.action = "test_link_failed"
            return True


async def reserve_dealer_subscription_purchase(
    dealer_id: int,
    plan: str,
    amount: float,
    *, catalog_tariff_id: int | None = None,
    catalog_expected_revision: int | None = None,
    request_key: str | None = None,
) -> tuple[str, DealerSubscription | None]:
    """Списывает дилерскую цену и создаёт pending-запись отдельной подписки."""
    if amount <= 0:
        return "invalid", None

    async with async_session_factory() as session:
        async with session.begin():
            dealer = (
                await session.execute(
                    select(User).where(User.id == dealer_id).with_for_update()
                )
            ).scalar_one_or_none()
            if dealer is None or dealer.role != "dealer":
                return "not_dealer", None
            if request_key:
                if not isinstance(request_key, str) or len(request_key) > 64:
                    return "invalid", None
                existing = await session.scalar(
                    select(DealerSubscription).where(
                        DealerSubscription.dealer_id == dealer_id,
                        DealerSubscription.request_key == request_key,
                    )
                )
                if existing is not None:
                    return "duplicate", existing
            catalog_snapshot = None
            if catalog_tariff_id is not None:
                if not settings.dynamic_catalog_enabled:
                    return "invalid", None
                from app.repositories.commercial_catalog_repo import (
                    provision_plan, supports_issuance, _allowed_squad,
                )
                from app.services.catalog_wholesale import wholesale_usd
                offer = await session.scalar(
                    select(CommercialTariff).where(
                        CommercialTariff.id == catalog_tariff_id,
                        CommercialTariff.status == "published",
                    ).with_for_update()
                )
                if (offer is None or offer.revision != catalog_expected_revision
                        or not supports_issuance(offer)
                        or not await _allowed_squad(session, offer.internal_squad_uuid)
                        or provision_plan(offer) != plan):
                    return "changed", None
                amount = wholesale_usd(offer.period_days, offer.devices, offer.traffic_gb)
                catalog_snapshot = {
                    "sku": offer.sku, "revision": offer.revision,
                    "title_fa": offer.name_fa, "title_ru": offer.name_ru,
                    "title_en": offer.name_en, "period_days": offer.period_days,
                    "devices": offer.devices, "traffic_gb": offer.traffic_gb,
                    "internal_squad_uuid": offer.internal_squad_uuid,
                    "base_retail_toman": offer.retail_toman,
                    "wholesale_usd": amount,
                }
            if float(dealer.dealer_balance) < amount:
                return "insufficient", None

            dealer.dealer_balance = float(dealer.dealer_balance) - amount
            sub = DealerSubscription(
                dealer_id=dealer_id,
                client_name="",
                xui_email=f"dsub-{dealer_id}-{uuid4().hex[:12]}",
                plan=plan,
                traffic_limit_gb=0,
                status="pending",
                price_paid_usd=amount,
                catalog_tariff_id=catalog_tariff_id,
                catalog_snapshot=catalog_snapshot,
                request_key=request_key,
            )
            session.add(sub)
            await session.flush()
            sub.client_name = f"اشتراک #{sub.id}"
            await session.flush()
            return "reserved", sub


async def complete_dealer_subscription_purchase(
    sub_id: int,
    dealer_id: int,
    expire_at: datetime,
    traffic_gb: int,
) -> DealerSubscription | None:
    async with async_session_factory() as session:
        async with session.begin():
            sub = (
                await session.execute(
                    select(DealerSubscription)
                    .where(
                        DealerSubscription.id == sub_id,
                        DealerSubscription.dealer_id == dealer_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if sub is None or sub.status != "pending":
                return None
            sub.expire_at = expire_at
            sub.traffic_limit_gb = traffic_gb
            sub.status = "active"
            entry = DealerLog(
                    dealer_id=dealer_id,
                    action="dealer_sub_purchase",
                    details={
                        "managed_subscription_id": sub.id,
                        "plan": sub.plan,
                        "amount_usd": float(sub.price_paid_usd),
                    },
            )
            session.add(entry)
            await session.flush()
            from app.repositories.analytics_repo import dealer_log_key, record_managed_sale
            await record_managed_sale(session, sub, dealer_id, sub.price_paid_usd, dealer_log_key(entry))
            return sub


async def rollback_dealer_subscription_purchase(
    sub_id: int,
    dealer_id: int,
    error: str,
) -> bool:
    async with async_session_factory() as session:
        async with session.begin():
            sub = (
                await session.execute(
                    select(DealerSubscription)
                    .where(
                        DealerSubscription.id == sub_id,
                        DealerSubscription.dealer_id == dealer_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if sub is None or sub.status != "pending":
                return False
            dealer = (
                await session.execute(
                    select(User).where(User.id == dealer_id).with_for_update()
                )
            ).scalar_one_or_none()
            if dealer is not None:
                dealer.dealer_balance = (
                    float(dealer.dealer_balance) + float(sub.price_paid_usd)
                )
            sub.status = "failed"
            session.add(
                DealerLog(
                    dealer_id=dealer_id,
                    action="dealer_sub_purchase_rollback",
                    details={
                        "managed_subscription_id": sub.id,
                        "amount_usd": float(sub.price_paid_usd),
                        "error": str(error)[:200],
                    },
                )
            )
            return True


async def list_dealer_subscriptions(
    dealer_id: int,
    page: int = 0,
    per_page: int = 5,
) -> tuple[list[DealerSubscription], int]:
    page = max(0, page)
    async with async_session_factory() as session:
        where = (
            DealerSubscription.dealer_id == dealer_id,
            DealerSubscription.status != "failed",
        )
        total = (
            await session.execute(
                select(func.count(DealerSubscription.id)).where(*where)
            )
        ).scalar_one()
        result = await session.execute(
            select(DealerSubscription)
            .where(*where)
            .order_by(DealerSubscription.id.desc())
            .limit(per_page)
            .offset(page * per_page)
        )
        return list(result.scalars().all()), int(total)


async def get_dealer_subscription(
    dealer_id: int,
    sub_id: int,
) -> DealerSubscription | None:
    async with async_session_factory() as session:
        result = await session.execute(
            select(DealerSubscription).where(
                DealerSubscription.id == sub_id,
                DealerSubscription.dealer_id == dealer_id,
                DealerSubscription.status != "failed",
            )
        )
        return result.scalar_one_or_none()


async def rename_dealer_subscription(
    dealer_id: int,
    sub_id: int,
    client_name: str,
) -> bool:
    clean = " ".join(client_name.split()).strip()
    if not clean:
        return False
    async with async_session_factory() as session:
        async with session.begin():
            sub = (
                await session.execute(
                    select(DealerSubscription)
                    .where(
                        DealerSubscription.id == sub_id,
                        DealerSubscription.dealer_id == dealer_id,
                        DealerSubscription.status != "failed",
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if sub is None:
                return False
            sub.client_name = clean[:64]
            return True


async def search_dealer_subscriptions(
    dealer_id: int,
    query: str,
    limit: int = 10,
) -> list[DealerSubscription]:
    clean = query.strip().lstrip("#")
    async with async_session_factory() as session:
        base = [
            DealerSubscription.dealer_id == dealer_id,
            DealerSubscription.status != "failed",
        ]
        if clean.isdigit():
            stmt = select(DealerSubscription).where(
                *base,
                DealerSubscription.id == int(clean),
            )
        else:
            stmt = select(DealerSubscription).where(
                *base,
                DealerSubscription.client_name.ilike(f"%{clean}%"),
            )
        result = await session.execute(
            stmt.order_by(DealerSubscription.id.desc()).limit(limit)
        )
        return list(result.scalars().all())


async def reserve_dealer_subscription_renewal(
    dealer_id: int,
    sub_id: int,
    plan: str,
    amount: float,
    *, catalog_tariff_id: int | None = None,
    catalog_expected_revision: int | None = None,
) -> tuple[str, DealerSubscription | None, int | None]:
    """Атомарно резервирует деньги на продление конкретной подписки."""
    if amount <= 0:
        return "invalid", None, None
    async with async_session_factory() as session:
        async with session.begin():
            sub = (
                await session.execute(
                    select(DealerSubscription)
                    .where(
                        DealerSubscription.id == sub_id,
                        DealerSubscription.dealer_id == dealer_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if sub is None or sub.status == "failed":
                return "not_found", None, None
            if sub.status in {"pending", "renew_processing"}:
                return "processing", sub, None

            dealer = (
                await session.execute(
                    select(User).where(User.id == dealer_id).with_for_update()
                )
            ).scalar_one_or_none()
            if dealer is None or dealer.role != "dealer":
                return "not_dealer", sub, None
            catalog_snapshot = None
            if catalog_tariff_id is not None:
                if not settings.dynamic_catalog_enabled:
                    return "invalid", sub, None
                from app.repositories.commercial_catalog_repo import (
                    provision_plan, supports_issuance, _allowed_squad,
                )
                from app.services.catalog_wholesale import wholesale_usd
                offer = await session.scalar(
                    select(CommercialTariff).where(
                        CommercialTariff.id == catalog_tariff_id,
                        CommercialTariff.status == "published",
                    ).with_for_update()
                )
                if (offer is None or offer.revision != catalog_expected_revision
                        or not supports_issuance(offer)
                        or not await _allowed_squad(session, offer.internal_squad_uuid)
                        or provision_plan(offer) != plan):
                    return "changed", sub, None
                amount = wholesale_usd(offer.period_days, offer.devices, offer.traffic_gb)
                catalog_snapshot = {
                    "sku": offer.sku, "revision": offer.revision,
                    "title_fa": offer.name_fa, "title_ru": offer.name_ru,
                    "title_en": offer.name_en, "period_days": offer.period_days,
                    "devices": offer.devices, "traffic_gb": offer.traffic_gb,
                    "internal_squad_uuid": offer.internal_squad_uuid,
                    "base_retail_toman": offer.retail_toman,
                    "wholesale_usd": amount,
                }
            if float(dealer.dealer_balance) < amount:
                return "insufficient", sub, None

            dealer.dealer_balance = float(dealer.dealer_balance) - amount
            sub.status = "renew_processing"
            entry = DealerLog(
                dealer_id=dealer_id,
                action="dealer_sub_renew_reserved",
                details={
                    "managed_subscription_id": sub.id,
                    "plan": plan,
                    "amount_usd": amount,
                    "catalog_tariff_id": catalog_tariff_id,
                    "catalog_snapshot": catalog_snapshot,
                },
            )
            session.add(entry)
            await session.flush()
            return "reserved", sub, entry.id


async def complete_dealer_subscription_renewal(
    dealer_id: int,
    sub_id: int,
    log_id: int,
    plan: str,
    expire_at: datetime,
    traffic_gb: int | None,
) -> bool:
    async with async_session_factory() as session:
        async with session.begin():
            sub = (
                await session.execute(
                    select(DealerSubscription)
                    .where(
                        DealerSubscription.id == sub_id,
                        DealerSubscription.dealer_id == dealer_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            entry = (
                await session.execute(
                    select(DealerLog).where(DealerLog.id == log_id).with_for_update()
                )
            ).scalar_one_or_none()
            if (
                sub is None
                or sub.status != "renew_processing"
                or entry is None
                or entry.action != "dealer_sub_renew_reserved"
            ):
                return False
            sub.plan = plan
            if (entry.details or {}).get("catalog_snapshot"):
                sub.catalog_snapshot = entry.details["catalog_snapshot"]
                sub.catalog_tariff_id = entry.details.get("catalog_tariff_id")
            sub.expire_at = expire_at
            if traffic_gb is not None:
                sub.traffic_limit_gb = traffic_gb
            sub.status = "active"
            entry.action = "dealer_sub_renew"
            from app.repositories.analytics_repo import dealer_log_key, record_managed_sale
            await record_managed_sale(session, sub, dealer_id, (entry.details or {})["amount_usd"], dealer_log_key(entry))
            return True


async def set_dealer_subscription_traffic(dealer_id: int, sub_id: int, traffic_gb: int) -> None:
    async with async_session_factory() as session:
        await session.execute(update(DealerSubscription).where(
            DealerSubscription.id == sub_id, DealerSubscription.dealer_id == dealer_id,
        ).values(traffic_limit_gb=traffic_gb))
        await session.commit()


async def rollback_dealer_subscription_renewal(
    dealer_id: int,
    sub_id: int,
    log_id: int,
    error: str,
) -> bool:
    async with async_session_factory() as session:
        async with session.begin():
            sub = (
                await session.execute(
                    select(DealerSubscription)
                    .where(
                        DealerSubscription.id == sub_id,
                        DealerSubscription.dealer_id == dealer_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            entry = (
                await session.execute(
                    select(DealerLog).where(DealerLog.id == log_id).with_for_update()
                )
            ).scalar_one_or_none()
            if (
                sub is None
                or sub.status != "renew_processing"
                or entry is None
                or entry.action != "dealer_sub_renew_reserved"
            ):
                return False

            dealer = (
                await session.execute(
                    select(User).where(User.id == dealer_id).with_for_update()
                )
            ).scalar_one_or_none()
            amount = float((entry.details or {}).get("amount_usd", 0))
            if dealer is not None:
                dealer.dealer_balance = float(dealer.dealer_balance) + amount
            sub.status = "active"
            details = dict(entry.details or {})
            details["error"] = str(error)[:200]
            entry.details = details
            entry.action = "dealer_sub_renew_rollback"
            return True


async def create_dealer_log(dealer_id: int, action: str, order_id: int | None = None, details: dict | None = None) -> None:
    async with async_session_factory() as session:
        session.add(DealerLog(dealer_id=dealer_id, action=action, order_id=order_id, details=details))
        await session.commit()


async def list_dealer_logs(dealer_id: int, limit: int = 10) -> list[DealerLog]:
    async with async_session_factory() as session:
        result = await session.execute(
            select(DealerLog)
            .where(DealerLog.dealer_id == dealer_id)
            .order_by(DealerLog.id.desc())
            .limit(limit)
        )
        return list(result.scalars().all())


async def list_recent_logs(limit: int = 20) -> list[DealerLog]:
    async with async_session_factory() as session:
        result = await session.execute(
            select(DealerLog).order_by(DealerLog.id.desc()).limit(limit)
        )
        return list(result.scalars().all())


async def count_users() -> int:
    from sqlalchemy import func
    async with async_session_factory() as session:
        return (await session.execute(select(func.count(User.id)))).scalar_one()


def _has_active_broadcast_subscription(now: datetime | None):
    return (
        select(Subscription.id)
        .where(
            Subscription.user_id == User.id,
            Subscription.status == "active",
            Subscription.expire_at > (now if now is not None else utcnow()),
        )
        .exists()
    )


async def count_broadcast_audiences(*, now: datetime | None = None) -> dict[str, int]:
    """Count the same eligible users as the sender in a single database snapshot."""
    active_sub = _has_active_broadcast_subscription(now)
    query = (
        select(func.count(), func.count(case((active_sub, 1))))
        .select_from(User)
        .where(User.is_blocked.is_(False))
    )
    async with async_session_factory() as session:
        total, active = (await session.execute(query)).one()
    return {"all": total, "active": active, "inactive": total - active}


async def list_broadcast_recipients(audience: str, *, now: datetime | None = None) -> list[int]:
    """Eligible Telegram users, at most one row per account."""
    query = select(User.telegram_id).where(User.is_blocked.is_(False))
    if audience in {"active", "inactive"}:
        has_active = _has_active_broadcast_subscription(now)
        query = query.where(has_active if audience == "active" else ~has_active)
    elif audience != "all":
        raise ValueError(f"Unknown broadcast audience: {audience}")
    async with async_session_factory() as session:
        return list((await session.scalars(query.order_by(User.telegram_id))).all())


async def list_users_page(page: int, per_page: int = 10) -> list[User]:
    async with async_session_factory() as session:
        result = await session.execute(
            select(User).order_by(User.id).limit(per_page).offset(page * per_page)
        )
        return list(result.scalars().all())


async def user_has_order(user_id: int, plan: str) -> bool:
    async with async_session_factory() as session:
        result = await session.execute(
            select(Order.id).where(Order.user_id == user_id, Order.plan == plan).limit(1)
        )
        return result.scalar_one_or_none() is not None


async def can_claim_test(user_id: int) -> bool:
    async with async_session_factory() as session:
        user = await session.get(User, user_id)
        if user is None or user.is_blocked:
            return False
        if await session.get(TrialClaim, user.telegram_id) is not None:
            return False
        has_history = await session.scalar(
            select(Order.id).where(Order.user_id == user_id, Order.plan == "test").limit(1)
        )
        if has_history is not None:
            return False
        active = await session.scalar(
            select(Subscription.id).where(
                Subscription.user_id == user_id,
                Subscription.expire_at > utcnow(),
            ).limit(1)
        )
        return active is None


async def claim_test_order(user_id: int, telegram_id: int) -> Order | None:
    """Резервирует тест и заказ одной транзакцией ДО обращения к панели.

    Уникальный Telegram ID в trial_claims защищает и от параллельных
    запросов из разных процессов. Ошибка/таймаут панели не освобождает
    резерв: VPN мог быть создан до потери ответа.
    """
    async with async_session_factory() as session:
        async with session.begin():
            user = await session.get(User, user_id)
            if user is None or user.telegram_id != telegram_id or user.is_blocked:
                return None
            if await session.scalar(
                select(Order.id).where(Order.user_id == user_id, Order.plan == "test").limit(1)
            ) is not None:
                return None
            if await session.scalar(
                select(Subscription.id).where(
                    Subscription.user_id == user_id,
                    Subscription.expire_at > utcnow(),
                ).limit(1)
            ) is not None:
                return None

            dialect = session.get_bind().dialect.name
            if dialect == "postgresql":
                insert = pg_insert
            elif dialect == "sqlite":
                insert = sqlite_insert
            else:
                raise RuntimeError(f"Unsupported trial database: {dialect}")
            claimed = await session.scalar(
                insert(TrialClaim)
                .values(telegram_id=telegram_id, created_at=utcnow())
                .on_conflict_do_nothing(index_elements=[TrialClaim.telegram_id])
                .returning(TrialClaim.telegram_id)
            )
            if claimed is None:
                return None

            order = Order(
                user_id=user_id, plan="test", amount=0,
                currency="test", status="test_processing",
            )
            session.add(order)
            await session.flush()
        return order


async def get_subscription(user_id: int) -> Subscription | None:
    async with async_session_factory() as session:
        return await session.scalar(
            select(Subscription).where(
                Subscription.user_id == user_id,
                Subscription.is_primary.is_(True),
            )
        )


# Алиас для совместимости с payment_checker.py
get_subscription_by_user_id = get_subscription


async def upsert_subscription(
    user_id: int, xui_email: str, expire_at,
    traffic_limit_gb: int | None = 0, *, only_extend: bool = False,
) -> Subscription:
    """Atomically update only the primary VPN, preserving independent extra rows."""
    async with async_session_factory() as session:
        dialect = session.get_bind().dialect.name
        if dialect not in {"postgresql", "sqlite"}:
            raise RuntimeError(f"Unsupported subscription database: {dialect}")
        insert = pg_insert if dialect == "postgresql" else sqlite_insert
        later = expire_at > Subscription.expire_at
        statement = insert(Subscription).values(
            user_id=user_id, xui_email=xui_email, expire_at=expire_at,
            is_primary=True, status="active",
            traffic_limit_gb=traffic_limit_gb or 0,
        ).on_conflict_do_update(
            index_elements=[Subscription.user_id],
            index_where=text("is_primary = TRUE"),
            set_={
                "expire_at": case((later, expire_at), else_=Subscription.expire_at) if only_extend else expire_at,
                "traffic_limit_gb": traffic_limit_gb if traffic_limit_gb is not None else Subscription.traffic_limit_gb,
                "notified_3d": case((later, False), else_=Subscription.notified_3d),
                "notified_1d": case((later, False), else_=Subscription.notified_1d),
                "status": "active",
            },
            where=Subscription.xui_email == xui_email,
        ).returning(Subscription)
        result = (await session.execute(statement)).scalar_one_or_none()
        if result is None:
            raise RuntimeError("Primary VPN identity cannot be silently replaced")
        await session.commit()
        return result


async def update_subscription(user_id: int, **fields) -> None:
    """Обновляет поля подписки (expire_at, traffic_limit_gb и т.д.)."""
    async with async_session_factory() as session:
        result = await session.execute(
            select(Subscription).where(
                Subscription.user_id == user_id,
                Subscription.is_primary.is_(True),
            )
        )
        sub = result.scalar_one_or_none()
        if sub is not None:
            for key, value in fields.items():
                setattr(sub, key, value)
            await session.commit()


async def get_active_purchase_promo(user_id: int) -> PromoCode | None:
    """Return the latest activated, not-yet-bound subscription discount."""
    async with async_session_factory() as session:
        return (
            await session.execute(
                select(PromoCode)
                .join(PromoRedemption, PromoRedemption.promo_id == PromoCode.id)
                .where(
                    PromoRedemption.user_id == user_id,
                    PromoRedemption.order_id.is_(None),
                    PromoCode.kind.in_(("discount", "days_discount")),
                    PromoCode.discount_percent > 0,
                    PromoCode.is_active.is_(True),
                    PromoCode.expire_at > utcnow(),
                )
                .order_by(PromoRedemption.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def create_order(
    user_id: int, plan: str, amount: float, currency: str,
    order_type: str = "purchase", *, retail_toman: int | None = None,
    apply_promo: bool = False, subscription_id: int | None = None,
    new_subscription: bool = False, promo_code: str | None = None,
    catalog_tariff_id: int | None = None,
    catalog_expected_revision: int | None = None,
) -> Order:
    """Lock an activated discount coupon to exactly one checkout.

    The original amount is authoritative unless this is a customer subscription
    purchase. The discounted amount and bank quote are saved together.
    """
    if settings.sales_closed:
        raise ValueError("New sales are closed")
    async with async_session_factory() as session:
        async with session.begin():
            # Validate and reprice the published catalogue product INSIDE the
            # order transaction, before any invoice or promo reservation.
            catalog_snapshot = None
            if catalog_tariff_id is not None:
                if not settings.dynamic_catalog_enabled or order_type != "purchase" or plan == "test":
                    raise ValueError("Dynamic catalogue checkout is disabled")
                item = await session.scalar(
                    select(CommercialTariff).where(
                        CommercialTariff.id == catalog_tariff_id,
                        CommercialTariff.status == "published",
                    ).with_for_update()
                )
                from app.repositories.commercial_catalog_repo import supports_issuance, _allowed_squad
                from app.services.catalog_pricing import retail_amount
                from app.repositories.commercial_catalog_repo import provision_plan
                if (catalog_expected_revision is not None and
                        (isinstance(catalog_expected_revision, bool) or
                         item is None or item.revision != catalog_expected_revision)):
                    raise ValueError("Catalogue price changed before checkout")
                if (item is None or not supports_issuance(item) or plan != provision_plan(item)
                        or not await _allowed_squad(session, item.internal_squad_uuid)):
                    raise ValueError("Catalogue selection was changed or disabled")
                catalog_snapshot = {
                    "sku": item.sku, "title_fa": item.name_fa,
                    "title_ru": item.name_ru, "title_en": item.name_en,
                    "revision": item.revision, "period_days": item.period_days,
                    "devices": item.devices, "traffic_gb": item.traffic_gb,
                    "base_retail_toman": item.retail_toman,
                    "internal_squad_uuid": item.internal_squad_uuid,
                }
                # Never trust a price submitted by the chat/FSM. The locked
                # product row is authoritative. Capture the exact currency quote.
                retail_toman = item.retail_toman
                amount = retail_amount(
                    retail_toman, currency, rate=settings.toman_per_usd,
                    stars_reward=settings.stars_reward_usd,
                    dealer_discount=settings.dealer_discount,
                )
            if new_subscription:
                if subscription_id is not None or order_type != "purchase" or plan == "test":
                    raise ValueError("A new slot is available only for a paid subscription")
                # Serialise the capacity check across simultaneous invoice requests.
                owner = await session.scalar(
                    select(User).where(User.id == user_id).with_for_update()
                )
                if owner is None or owner.is_blocked:
                    raise ValueError("Customer is unavailable")
                primary = await session.scalar(
                    select(Subscription.id).where(
                        Subscription.user_id == user_id,
                        Subscription.is_primary.is_(True),
                    )
                )
                if primary is None:
                    raise ValueError("Purchase the primary subscription first")
                active_slots = await session.scalar(
                    select(func.count()).select_from(Subscription).where(
                        Subscription.user_id == user_id,
                        Subscription.is_primary.is_(False),
                        Subscription.status != "cancelled",
                    )
                )
                limit = max(0, min(int(settings.max_additional_subscriptions), 100))
                if int(active_slots or 0) >= limit:
                    raise SubscriptionLimitReached("Additional subscription limit reached")
                slot = Subscription(
                    user_id=user_id,
                    xui_email=f"cs-{user_id}-{uuid4().hex[:20]}",
                    expire_at=utcnow(), traffic_limit_gb=0,
                    plan=plan, label="", is_primary=False, status="pending",
                )
                session.add(slot)
                await session.flush()
                subscription_id = slot.id
            elif subscription_id is not None:
                selected = await session.scalar(
                    select(Subscription).where(
                        Subscription.id == subscription_id,
                        Subscription.user_id == user_id,
                        Subscription.status == "active",
                    )
                )
                if selected is None:
                    raise ValueError("Selected subscription does not belong to the customer")

            coupon = None
            promo = None
            reserve_new_redemption = False
            if apply_promo and order_type == "purchase" and currency.lower() in {"xtr", "usd", "usdt"}:
                if promo_code:
                    # Lock the promo itself, not only an existing redemption, so
                    # two requests cannot exceed the activation count on PostgreSQL.
                    promo = await session.scalar(
                        select(PromoCode).where(
                            func.upper(PromoCode.code) == promo_code.strip().upper()
                        ).with_for_update()
                    )
                    if (promo is None or promo.kind not in {"discount", "days_discount"}
                            or not promo.is_active or promo.expire_at <= utcnow()
                            or promo.discount_percent <= 0):
                        raise ValueError("Promo code is no longer valid")
                    redemption = await session.scalar(
                        select(PromoRedemption).where(
                            PromoRedemption.user_id == user_id,
                            PromoRedemption.promo_id == promo.id,
                        ).with_for_update()
                    )
                    if redemption is not None:
                        if redemption.order_id is not None:
                            raise ValueError("Promo code has already been used")
                        coupon = redemption
                    else:
                        if promo.uses_count >= promo.max_uses:
                            raise ValueError("Promo code has reached its limit")
                        reserve_new_redemption = True
                else:
                    row = await session.execute(
                        select(PromoRedemption, PromoCode)
                        .join(PromoCode, PromoRedemption.promo_id == PromoCode.id)
                        .where(
                            PromoRedemption.user_id == user_id,
                            PromoRedemption.order_id.is_(None),
                            PromoCode.kind.in_(("discount", "days_discount")),
                            PromoCode.discount_percent > 0,
                            PromoCode.is_active.is_(True),
                            PromoCode.expire_at > utcnow(),
                        )
                        .order_by(PromoRedemption.id.desc())
                        .limit(1)
                        .with_for_update(of=PromoRedemption)
                    )
                    found = row.first()
                    if found is not None:
                        coupon, promo = found
                if promo is not None:
                    amount = discounted_amount(amount, promo.discount_percent, currency)
                    if retail_toman is not None:
                        retail_toman = discounted_toman(retail_toman, promo.discount_percent)

            order = Order(
                user_id=user_id, plan=plan, amount=amount,
                currency=currency, order_type=order_type,
                subscription_id=subscription_id,
                catalog_tariff_id=catalog_tariff_id,
                catalog_snapshot=catalog_snapshot,
            )
            session.add(order)
            await session.flush()
            if reserve_new_redemption:
                promo.uses_count += 1
                session.add(PromoRedemption(
                    user_id=user_id, promo_id=promo.id, order_id=order.id,
                ))
            elif coupon is not None:
                # An activated coupon is bound exactly once at invoice creation.
                claim = await session.execute(
                    update(PromoRedemption)
                    .where(
                        PromoRedemption.id == coupon.id,
                        PromoRedemption.order_id.is_(None),
                    )
                    .values(order_id=order.id)
                )
                if claim.rowcount != 1:
                    raise RuntimeError("Promo code already bound to another checkout")
            if retail_toman is not None:
                from app.repositories.analytics_repo import save_quote
                await save_quote(session, order, retail_toman)
        await session.refresh(order)
        return order


async def get_order_promo_bonus_days(order_id: int) -> int:
    """Bonus days are added only to the paid subscription in this order."""
    async with async_session_factory() as session:
        days = await session.scalar(
            select(PromoCode.days)
            .join(PromoRedemption, PromoRedemption.promo_id == PromoCode.id)
            .where(
                PromoRedemption.order_id == order_id,
                PromoCode.kind == "days_discount",
            )
        )
        return max(0, int(days or 0))


async def get_order_retail_toman(order_id: int) -> int | None:
    from app.database.models import OrderPriceSnapshot
    from app.repositories.analytics_repo import order_key
    async with async_session_factory() as session:
        order = await session.get(Order, order_id)
        if order is None:
            return None
        snapshot = await session.get(OrderPriceSnapshot, order_key(order))
        return snapshot.retail_toman if snapshot is not None else None


async def release_failed_order_promo(session, order_id: int) -> None:
    """Unbind a coupon when checkout was cancelled before payment."""
    redemption = await session.scalar(
        select(PromoRedemption).where(PromoRedemption.order_id == order_id).with_for_update()
    )
    if redemption is not None:
        redemption.order_id = None


async def get_order(order_id: int) -> Order | None:
    async with async_session_factory() as session:
        return await session.get(Order, order_id)


async def list_user_orders(
    user_id: int, page: int = 0, per_page: int = 5,
) -> tuple[list[Order], int, int]:
    """Read one user's non-trial orders, newest first, and clamp stale pages."""
    per_page = max(1, min(per_page, 20))
    filters = (Order.user_id == user_id, Order.plan != "test")
    async with async_session_factory() as session:
        total = int(await session.scalar(select(func.count()).select_from(Order).where(*filters)) or 0)
        page = max(0, min(page, max(0, (total - 1) // per_page)))
        result = await session.execute(
            select(Order).where(*filters)
            .order_by(Order.created_at.desc(), Order.id.desc())
            .offset(page * per_page).limit(per_page)
        )
        return list(result.scalars().all()), total, page


async def claim_payment_order(order_id: int, status: str, external_id: str | None = None) -> bool:
    """A payment is fulfilled once even with duplicate events or two workers."""
    values = {"status": status}
    if external_id is not None:
        values["external_id"] = external_id
    async with async_session_factory() as session:
        result = await session.execute(
            update(Order).where(Order.id == order_id, Order.status == "pending").values(**values)
        )
        if result.rowcount == 1 and status in ("stars_paid_processing", "crypto_paid_processing"):
            from app.repositories.analytics_repo import record_order_sale
            await record_order_sale(session, await session.get(Order, order_id))
        await session.commit()
        return result.rowcount == 1


async def update_order(order_id: int, **fields) -> None:
    async with async_session_factory() as session:
        order = await session.get(Order, order_id)
        if order is not None:
            if fields.get("status") == "failed" and order.status in {"pending", "pending_dealer"}:
                await release_failed_order_promo(session, order_id)
                if order.subscription_id is not None:
                    sub = await session.get(Subscription, order.subscription_id)
                    if sub is not None and sub.status == "pending" and not sub.is_primary:
                        sub.status = "cancelled"
            for key, value in fields.items():
                setattr(order, key, value)
            await session.commit()


async def list_pending_crypto_orders() -> list[Order]:
    async with async_session_factory() as session:
        result = await session.execute(
            select(Order).where(
                Order.status == "pending",
                Order.currency.in_(["usdt", "ton", "btc"]),
                Order.external_id.isnot(None),
            )
        )
        return list(result.scalars().all())


async def latest_managed_sale_id(dealer_id: int, sub_id: int) -> int | None:
    """Find latest confirmed managed sale scoped to dealer ownership."""
    async with async_session_factory() as session:
        dealer = await session.get(User, dealer_id)
        if dealer is None or dealer.role != "dealer" or dealer.is_blocked:
            return None
        owner = await session.scalar(select(DealerSubscription.id).where(
            DealerSubscription.id == sub_id,
            DealerSubscription.dealer_id == dealer_id,
        ))
        if owner is None:
            return None
        return await session.scalar(select(AnalyticsSale.id).where(
            AnalyticsSale.dealer_telegram_id == dealer.telegram_id,
            AnalyticsSale.managed_subscription_id == sub_id,
            AnalyticsSale.kind == "subscription",
            AnalyticsSale.actual_received_toman.is_(None),
        ).order_by(AnalyticsSale.id.desc()).limit(1))


async def record_manual_dealer_receipt(
    dealer_id: int, sub_id: int, received_toman: int, *, sale_id: int | None = None,
) -> bool:
    """Set actual proceeds once for the dealer's most recent confirmed sale.

    The offered retail_toman and USD cost remain immutable. Subsequent changes
    require explicit administrator reconciliation, not dealer overwrites.
    """
    if (not isinstance(received_toman, int) or isinstance(received_toman, bool)
            or not 0 <= received_toman <= 1_000_000_000_000):
        raise ValueError("Invalid customer payment amount")
    async with async_session_factory() as session:
        async with session.begin():
            dealer = await session.get(User, dealer_id)
            if dealer is None or dealer.role != "dealer" or dealer.is_blocked:
                return False
            owned = await session.scalar(select(DealerSubscription.id).where(
                DealerSubscription.id == sub_id,
                DealerSubscription.dealer_id == dealer_id,
                DealerSubscription.status != "failed",
            ))
            if owned is None:
                return False
            query = select(AnalyticsSale).where(
                AnalyticsSale.dealer_telegram_id == dealer.telegram_id,
                AnalyticsSale.managed_subscription_id == sub_id,
                AnalyticsSale.kind == "subscription",
            )
            if sale_id is not None:
                query = query.where(AnalyticsSale.id == sale_id)
            sale = await session.scalar(
                query.order_by(AnalyticsSale.id.desc()).limit(1).with_for_update()
            )
            if sale is None or sale.actual_received_toman is not None:
                return False
            sale.actual_received_toman = received_toman
            session.add(DealerLog(
                dealer_id=dealer_id, action="dealer_manual_receipt_recorded",
                details={"sale_id": sale.id, "managed_subscription_id": sub_id,
                         "actual_received_toman": received_toman},
            ))
            return True
