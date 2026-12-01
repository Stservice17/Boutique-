import json
import logging
import os

from telegram import (
    InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
    ReplyKeyboardMarkup, Update, WebAppInfo,
)
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.environ["WEBAPP_URL"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    inline = InlineKeyboardMarkup([[
        InlineKeyboardButton("🛍️ Voir le catalogue", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    await update.message.reply_text(
        f"Salut {update.effective_user.first_name} 👋\n\n"
        "Bienvenue sur la boutique ! Clique sur le bouton pour voir le catalogue.",
        reply_markup=inline,
    )
    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("🛍️ Boutique", web_app=WebAppInfo(url=WEBAPP_URL))]],
        resize_keyboard=True,
    )
    await update.message.reply_text("Tu peux aussi l'ouvrir avec le bouton en bas 👇", reply_markup=keyboard)


async def order_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    try:
        data = json.loads(update.effective_message.web_app_data.data)
    except (ValueError, AttributeError):
        return

    products = {}
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, "products.json")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                products = {p["id"]: p for p in json.load(f)}
    except (OSError, ValueError):
        pass

    lines = []
    for item in data.get("items", []):
        p = products.get(item.get("id"), {})
        name = p.get("name", item.get("id"))
        opt = f" ({item['option']})" if item.get("option") else ""
        lines.append(f"• {item.get('qty', 1)} x {name}{opt}")
    recap = "\n".join(lines) or "(vide)"
    total = data.get("total", "?")

    await update.effective_message.reply_text(
        f"✅ Demande bien reçue !\n\n{recap}\nTotal : {total} €\n\nOn te recontacte très vite."
    )

    if ADMIN_ID:
        who = f"@{user.username}" if user.username else user.full_name
        await context.bot.send_message(
            ADMIN_ID,
            f"🆕 Nouvelle demande de {who} (id {user.id})\n\n{recap}\nTotal : {total} €",
        )


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Ton ID Telegram : {update.effective_user.id}")


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("id", my_id))
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, order_received))
    public_url = os.environ.get("RENDER_EXTERNAL_URL")
    if public_url:
        port = int(os.environ.get("PORT", "10000"))
        app.run_webhook(
            listen="0.0.0.0",
            port=port,
            url_path="telegram",
            webhook_url=f"{public_url}/telegram",
        )
    else:
        app.run_polling()


if __name__ == "__main__":
    main() 
