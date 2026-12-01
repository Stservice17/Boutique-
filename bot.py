"""
Bot Telegram du mini shop (catalogue, sans paiement).

- /start  → message d'accueil + bouton qui ouvre la Mini App
- Quand un client envoie sa demande depuis le panier, le bot la reçoit
  et te la transfère (ADMIN_ID).

Variables d'environnement :
  BOT_TOKEN   = le token donné par @BotFather
  WEBAPP_URL  = l'adresse de ta Mini App (ex: https://tonpseudo.github.io/minishop/)
  ADMIN_ID    = ton ID Telegram (demande-le à @userinfobot)
"""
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
    # Bouton dans le message (le plus visible)
    inline = InlineKeyboardMarkup([[
        InlineKeyboardButton("Catalogue STshop 🫧", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    await update.message.reply_text(
               f"Bienvenue {update.effective_user.first_name} ✨\n\n"
        "Nous sommes ravis de vous accueillir chez STService 🕯️ Découvrez notre collection de fondants parfumés d'exception. Votre commande sera confirmée personnellement par notre équipe.",
        reply_markup=inline,
    )
    # Bouton du clavier : ouvert d'ici, le panier peut envoyer la commande directement au bot
    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("STshop 🫧", web_app=WebAppInfo(url=WEBAPP_URL))]],
        resize_keyboard=True,
    )
    await update.message.reply_text("Tu peux aussi l'ouvrir avec le bouton en bas 👇", reply_markup=keyboard)


async def order_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Commande envoyée depuis le panier de la Mini App."""
    user = update.effective_user
    try:
        data = json.loads(update.effective_message.web_app_data.data)
    except (ValueError, AttributeError):
        return

    # On relit les produits pour avoir les noms/prix (le fichier est à côté de la Mini App)
    products = {}
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        for path in (os.path.join(here, "products.json"),
                     os.path.join(here, "..", "webapp", "products.json")):
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    products = {p["id"]: p for p in json.load(f)}
                break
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
    pickup = data.get("pickup") or {}
    if pickup.get("type") == "point":
        recap += f"\n\n📍 Point de rendez-vous : {pickup.get('value', '?')}"
    elif pickup.get("type") == "address":
        recap += f"\n\n🏠 Adresse : {pickup.get('value', '?')}"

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
    """/id → renvoie ton ID Telegram (à mettre dans ADMIN_ID)."""
    await update.message.reply_text(f"Ton ID Telegram : {update.effective_user.id}")


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("id", my_id))
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, order_received))
    public_url = os.environ.get("RENDER_EXTERNAL_URL")  # fourni automatiquement par Render
    if public_url:
        # En ligne (Render) : Telegram appelle le bot → ça le réveille s'il dort
        port = int(os.environ.get("PORT", "10000"))
        logging.info("Bot démarré en mode webhook sur %s", public_url)
        app.run_webhook(
            listen="0.0.0.0",
            port=port,
            url_path="telegram",
            webhook_url=f"{public_url}/telegram",
        )
    else:
        # Sur un ordinateur : le bot va chercher les messages lui-même
        logging.info("Bot démarré en mode polling")
        app.run_polling()


if __name__ == "__main__":
    main()
