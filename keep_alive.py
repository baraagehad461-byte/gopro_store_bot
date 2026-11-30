import os
from flask import Flask
from threading import Thread

app = Flask('')
_api_registered = False


@app.route('/')
def home():
    return "✅ GoPro Store Telegram Bot is alive and running!"


def register_api_service(api_service):
    """Mount versioned /api/v1 endpoints onto the existing Flask app once."""
    global _api_registered
    if _api_registered or api_service is None:
        return
    try:
        from gopro_ext.exported_api import create_exported_api_blueprint
        app.register_blueprint(create_exported_api_blueprint(api_service))
        _api_registered = True
    except Exception as exc:
        print(f"[keep_alive] Warning: Exported API blueprint disabled: {exc}")


def run():
    port = int(os.getenv("PORT", "5000"))
    app.run(host='0.0.0.0', port=port, use_reloader=False)


def keep_alive(api_service=None):
    if api_service is not None:
        register_api_service(api_service)
    t = Thread(target=run)
    t.daemon = True
    t.start()
