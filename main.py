import asyncio
import logging

from app.bot import bot, dp
from app.database.engine import init_db
from app.middlewares.sales_closure import SalesClosureMiddleware
from app.handlers.admin import router as admin_router
from app.handlers.broadcast import router as broadcast_router
from app.handlers.commercial_catalog import router as catalog_router
from app.handlers.commercial_checkout import router as commercial_checkout_router
from app.handlers.dealer_catalog import router as dealer_catalog_router
from app.handlers.client import router as client_router
from app.handlers.customer_subscriptions import router as customer_router
from app.handlers.dealer import router as dealer_router
from app.handlers.dealer_tools import router as dealer_tools_router
from app.handlers.migration import router as migration_router
from app.handlers.start import router as start_router
from app.services.payment_checker import payment_checker_loop
from app.services.reminder import reminder_loop
from app.services.monthly_traffic import monthly_traffic_loop

logging.basicConfig(level=logging.INFO)


async def main():
    await init_db()
    closure = SalesClosureMiddleware()
    dp.callback_query.outer_middleware(closure)
    dp.message.outer_middleware(closure)
    dp.pre_checkout_query.outer_middleware(closure)
    dp.include_router(start_router)
    dp.include_router(broadcast_router)
    dp.include_router(catalog_router)
    dp.include_router(commercial_checkout_router)
    dp.include_router(dealer_catalog_router)
    dp.include_router(migration_router)
    dp.include_router(client_router)
    dp.include_router(customer_router)
    dp.include_router(dealer_tools_router)
    dp.include_router(dealer_router)
    dp.include_router(admin_router)
    asyncio.create_task(payment_checker_loop())
    asyncio.create_task(reminder_loop())
    asyncio.create_task(monthly_traffic_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
