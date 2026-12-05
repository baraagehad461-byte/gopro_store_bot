"""Optional Telegram Bot API button styles."""

from telebot import types


def _supports_style(constructor):
    try:
        options = {"callback_data": "probe"} if constructor is types.InlineKeyboardButton else {}
        return constructor("probe", style="primary", **options).to_dict().get("style") == "primary"
    except (TypeError, AttributeError):
        return False


_REPLY_STYLES = _supports_style(types.KeyboardButton)
_INLINE_STYLES = _supports_style(types.InlineKeyboardButton)


def reply_button(text, style, **options):
    if _REPLY_STYLES:
        options["style"] = style
    return types.KeyboardButton(text, **options)


def inline_button(text, style, **options):
    if _INLINE_STYLES:
        options["style"] = style
    return types.InlineKeyboardButton(text, **options)
