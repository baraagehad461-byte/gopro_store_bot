# -*- coding: utf-8 -*-
"""GoPro Store Bot modular extensions package."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from telebot.apihelper import ApiTelegramException
from button_styles import delivery_copy_markup

from .analytics import AnalyticsService
from .central_wallet import CentralWalletService
from .exported_api import ExportedAPIService, create_exported_api_blueprint
from .fulfillment import BackgroundReconciler, FulfillmentEngine
from .referrals import ReferralService
from .storage import ExtensionsStorage
from .telegram_ui import ExtensionTelegramUI


@dataclass
class ExtensionRegistry:
    storage: ExtensionsStorage
    central_wallet: CentralWalletService
    fulfillment: FulfillmentEngine
    reconciler: BackgroundReconciler
    exported_api: ExportedAPIService
    analytics: AnalyticsService
    referrals: ReferralService
    telegram_ui: Optional[ExtensionTelegramUI] = None


def initialize_extensions(
    *,
    bot: Any = None,
    get_store_data_fn: Callable[[], Dict[str, Any]],
    get_user_roles_fn: Callable[[], Dict[str, Any]],
    parse_price_fn: Optional[Callable[[str], Any]] = None,
    send_message_fn: Optional[Callable[..., Any]] = None,
    get_admin_ids_fn: Optional[Callable[[], List[int]]] = None,
    wallet_credit_fn: Optional[Callable[[int, float, str, str], Any]] = None,
    is_admin_fn: Optional[Callable[[int], bool]] = None,
    admin_action_states: Optional[Dict[int, Dict[str, Any]]] = None,
    safe_callback_decorator: Optional[Callable[[Callable[..., Any]], Callable[..., Any]]] = None,
    safe_edit_fn: Optional[Callable[..., Any]] = None,
    proceed_to_wallet_fn: Optional[Callable[..., Any]] = None,
    user_states: Optional[Dict[int, Dict[str, Any]]] = None,
    save_user_state_fn: Optional[Callable[[int, Dict[str, Any]], None]] = None,
    format_currency_fn: Optional[Callable[[Any], str]] = None,
    db_path: Optional[str] = None,
    legacy_db_path: Optional[str] = None,
    delivery_send_fn: Optional[Callable[[int, str], Optional[bool]]] = None,
    announce_topup_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
) -> ExtensionRegistry:
    """Create and wire all isolated extension services."""
    has_core_message_templates = delivery_send_fn is not None
    use_default_delivery = delivery_send_fn is None and bot is not None
    if delivery_send_fn is None and bot is not None:
        def send_protected_delivery(chat_id: int, text: str) -> Optional[bool]:
            try:
                message = bot.send_message(chat_id, text, parse_mode="HTML", protect_content=True)
            except ApiTelegramException:
                return False
            return True if getattr(message, "message_id", None) else None

        delivery_send_fn = send_protected_delivery
    storage = ExtensionsStorage(db_path=db_path, legacy_db_path=legacy_db_path)
    central_wallet = CentralWalletService(storage=storage)
    fulfillment = FulfillmentEngine(
        storage=storage,
        get_store_data_fn=get_store_data_fn,
        parse_price_fn=parse_price_fn,
        send_message_fn=send_message_fn,
        get_admin_ids_fn=get_admin_ids_fn,
        central_wallet=central_wallet,
        delivery_send_fn=delivery_send_fn,
    )
    if use_default_delivery:
        def send_delivery_with_copy(chat_id, text, delivery_text):
            markup = delivery_copy_markup(delivery_text)
            try:
                message = bot.send_message(chat_id, text, parse_mode="HTML", protect_content=True, reply_markup=markup)
            except ApiTelegramException:
                return False
            return True if getattr(message, "message_id", None) else None
        fulfillment.delivery_send_with_copy_fn = send_delivery_with_copy
    reconciler = BackgroundReconciler(fulfillment, interval_seconds=60)
    exported_api = ExportedAPIService(
        storage=storage,
        fulfillment=fulfillment,
        get_store_data_fn=get_store_data_fn,
        parse_price_fn=parse_price_fn,
        send_message_fn=send_message_fn,
        get_admin_ids_fn=get_admin_ids_fn,
    )
    analytics = AnalyticsService(storage=storage)
    referrals = ReferralService(
        storage=storage,
        fulfillment=fulfillment,
        get_store_data_fn=get_store_data_fn,
        parse_price_fn=parse_price_fn,
        wallet_credit_fn=wallet_credit_fn,
        send_message_fn=send_message_fn,
        get_admin_ids_fn=get_admin_ids_fn,
        delivery_send_fn=delivery_send_fn,
    )

    telegram_ui: Optional[ExtensionTelegramUI] = None
    if bot is not None and is_admin_fn and safe_callback_decorator and safe_edit_fn and proceed_to_wallet_fn and save_user_state_fn and format_currency_fn:
        telegram_ui = ExtensionTelegramUI(
            bot=bot,
            storage=storage,
            central_wallet=central_wallet,
            fulfillment=fulfillment,
            exported_api=exported_api,
            analytics=analytics,
            referrals=referrals,
            is_admin_fn=is_admin_fn,
            get_store_data_fn=get_store_data_fn,
            get_user_roles_fn=get_user_roles_fn,
            admin_action_states=admin_action_states if admin_action_states is not None else {},
            safe_callback_decorator=safe_callback_decorator,
            safe_edit_fn=safe_edit_fn,
            proceed_to_wallet_fn=proceed_to_wallet_fn,
            user_states=user_states if user_states is not None else {},
            save_user_state_fn=save_user_state_fn,
            format_currency_fn=format_currency_fn,
            has_core_message_templates=has_core_message_templates,
            announce_topup_fn=announce_topup_fn,
        )
        telegram_ui.register_handlers()

    return ExtensionRegistry(
        storage=storage,
        central_wallet=central_wallet,
        fulfillment=fulfillment,
        reconciler=reconciler,
        exported_api=exported_api,
        analytics=analytics,
        referrals=referrals,
        telegram_ui=telegram_ui,
    )


__all__ = [
    "ExtensionRegistry",
    "initialize_extensions",
    "create_exported_api_blueprint",
]
