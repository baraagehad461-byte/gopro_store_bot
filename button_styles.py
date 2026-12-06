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



def delivery_copy_markup(text):
    """Native Telegram copy button, only when the installed library supports it."""
    if not isinstance(text, str) or not 1 <= len(text) <= 3200:
        return None
    try:
        copy_type = getattr(types, "CopyTextButton", None)
        if copy_type is None:
            return None
        chunks = [text[pos:pos + 128] for pos in range(0, len(text), 128)] if len(text.encode("utf-16-le")) > 512 else [text]
        markup = types.InlineKeyboardMarkup(row_width=2)
        for pos, chunk in enumerate(chunks, 1):
            label = "📋 نسخ بيانات التسليم" if len(chunks) == 1 else f"📋 نسخ الجزء {pos}/{len(chunks)}"
            button = inline_button(label, "success", copy_text=copy_type(text=chunk))
            if not button.to_dict().get("copy_text"):
                return None
            markup.add(button)
        return markup
    except (TypeError, AttributeError, ValueError):
        return None
