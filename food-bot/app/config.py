import os
from decimal import Decimal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    database_url: str = "sqlite+aiosqlite:///./foodbot.db"

    whatsapp_provider: str = "evolution"
    evolution_api_url: str = ""
    evolution_api_key: str = ""
    evolution_instance: str = ""
    evolution_webhook_secret: str = ""

    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_verify_token: str = "change-me"
    whatsapp_app_secret: str = ""
    whatsapp_api_version: str = "v21.0"

    delivery_fee: Decimal = Decimal("1000")
    bank_name: str = ""
    bank_account_number: str = ""
    bank_account_name: str = ""

    brand_name: str = "Tofex Grill and More"
    outlet_address: str = "Akute Branch (No 8, Ishashi Rd)"
    outlet_phone: str = "[Outlet phone - to be added]"
    support_phone: str = "+2348129579867"
    refund_timeframe: str = "[timeframe - to be added]"
    maps_region_hint: str = "Lagos, Nigeria"
    checkout_reminder_minutes: int = 10
    checkout_cancel_minutes: int = 30
    address_edit_timeout_minutes: int = 10
    thank_you_delay_minutes: int = 10
    rider_pickup_reminder_minutes: int = 10
    rider_window_warning_hours: int = 23
    overdue_grace_minutes: int = 10
    staff_takeover_minutes: int = 120
    store_hours_enabled: bool = True
    store_open_hour: int = 7
    store_close_hour: int = 21
    store_timezone: str = "Africa/Lagos"
    promo_enabled: bool = True
    promo_name: str = "Launch Promo: Free 1st Delivery"
    promo_min_subtotal: Decimal = Decimal("1000.00")
    promo_duration_days: int = 30
    promo_end_date: str = ""

    moniebook_api_url: str = "https://api.moniebook.moniepoint.com"
    moniebook_api_key: str = ""
    moniebook_api_secret: str = ""
    moniebook_branch_id: str = ""
    moniebook_staff_id: str = ""
    moniebook_payment_method_id: str = ""
    moniebook_sync_interval_seconds: int = 120
    moniebook_push_sales: bool = True

    # Print outgoing messages instead of sending them, and expose /dev/outbox for the simulator.
    dry_run: bool = False
    staff_username: str = "admin"
    staff_password: str = ""
    session_secret: str = ""
    session_max_age_hours: int = 12

    @property
    def is_production(self) -> bool:
        """True when APP_ENV=production OR the app is running on Railway.

        Railway sets RAILWAY_ENVIRONMENT, so forgetting APP_ENV there cannot silently
        switch off the production safety checks.
        """
        return self.app_env.lower() == "production" or bool(os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_ENVIRONMENT_NAME"))

    @property
    def moniebook_configured(self) -> bool:
        return bool(self.moniebook_api_key.strip() and self.moniebook_api_secret.strip())

    @property
    def async_database_url(self) -> str:
        url = self.database_url
        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return url


settings = Settings()
