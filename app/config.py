from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Все настройки бота. Читаются из файла .env в корне проекта."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Telegram
    bot_token: str = ""
    admin_ids: str = ""
    support_username: str = "@Orion_Ehsan"

    # База данных
    db_url: str = "sqlite+aiosqlite:///vpn.db"

    # Панель 3x-UI
    xui_host: str = ""
    xui_base_path: str = ""
    xui_username: str = ""
    xui_password: str = ""
    xui_token: str = ""
    xui_inbound_id: int = 1
    xui_inbound_id_de: int = 2
    xui_sub_url: str = ""

    # VPN provider. Keep xui until Remnawave is fully configured and tested.
    vpn_provider: str = "xui"

    # Reserved for the Remnawave adapter; leave blank for now.
    remnawave_api_url: str = ""
    remnawave_api_token: str = ""
    remnawave_subscription_url: str = ""
    remnawave_squad_uuid: str = ""

    # Heleket
    heleket_merchant_id: str = ""
    heleket_api_key: str = ""
    heleket_webhook_url: str = ""
    heleket_enabled: bool = False

    # Курсы / Telegram Stars
    # Розничная цена новых тарифов в USD; туманы для перевода дилеру считаются по курсу.
    rub_per_usd: float = 90.0
    toman_per_usd: float = 150000.0
    stars_reward_usd: float = 0.013

    # Дилер: внутренний баланс всегда в USD
    # 0.5 = дилер покупает за 50% розничной цены, оставшиеся 50% — его маржа.
    dealer_discount: float = 0.5
    dealer_card_number: str = "0000-0000-0000-0000"
    dealer_contact: str = "@Orion_Ehsan"

    # Тестовые ссылки, которые дилер может выдавать потенциальным клиентам
    dealer_test_days: int = 10
    dealer_test_traffic_gb: int = 5
    dealer_test_daily_limit: int = 10
    dealer_test_timezone: str = "Asia/Tehran"

    # Reversible wind-down: stop new sales, keep paid fulfilment and subscriptions.
    sales_closed: bool = False

    # New database-backed storefront. Leave OFF until all payment paths are verified.
    dynamic_catalog_enabled: bool = False
    # Custom limits and Internal Squads must be explicitly approved before sales.
    catalog_custom_issuance_enabled: bool = False
    catalog_max_devices: int = 10
    catalog_max_traffic_gb: int = 1000

    # Max extra personal subscriptions beyond the existing primary VPN.
    max_additional_subscriptions: int = 10

    # Языки и оформление
    available_langs: str = "fa,en,ru"
    use_custom_emoji: bool = False

    # Mini App is served by a separate loopback web service behind HTTPS.
    analytics_webapp_url: str = ""
    analytics_init_data_max_age: int = 3600

    @property
    def admin_list(self) -> list[int]:
        return [int(x) for x in self.admin_ids.split(",") if x.strip().isdigit()]

    @property
    def langs_list(self) -> list[str]:
        return [x.strip() for x in self.available_langs.split(",") if x.strip()]


settings = Settings()
