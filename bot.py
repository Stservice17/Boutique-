import json
import logging
import os
import random
import string

from telegram import (
    InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
    ReplyKeyboardMarkup, Update, WebAppInfo,
)
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.environ["WEBAPP_URL"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))

# Clients ayant déjà utilisé un code promo (mémoire vidée quand le bot redémarre)
PROMO_DEJA_VUS = set()

# Messages liés aux commandes : [chat_id, message_id, "admin" | "client"] (pour /supprimercommandes)
MESSAGES_COMMANDES = []

# Statuts de suivi : code -> (texte du bouton, message envoyé au client)
STATUTS = {
    "ok": ("✅ Prête", "✅ Bonne nouvelle ! Ta commande {num} est prête."),
    "go": ("🚚 En route", "🚚 Ta commande {num} est en route !"),
    "fin": ("📦 Livrée", "📦 Ta commande {num} a été livrée. Merci pour ta confiance ✅ "),
    "non": ("❌ Annulée", "❌ Ta commande {num} a été annulée. Écris-nous si tu as une question."),
}


def boutons_suivi(client_id: int, num: str) -> InlineKeyboardMarkup:
    b = [InlineKeyboardButton(txt, callback_data=f"st|{code}|{client_id}|{num}")
         for code, (txt, _) in STATUTS.items()]
    return InlineKeyboardMarkup([b[:2], b[2:]])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    inline = InlineKeyboardMarkup([[
        InlineKeyboardButton("Découvre le menu 📝", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    await update.message.reply_text(
        f"Salut {update.effective_user.first_name} 👋\n\n"
        "Bienvenue sur la boutique ! Clique sur le bouton pour voir le shop.",
        reply_markup=inline,
    )
    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("🛒 Shop", web_app=WebAppInfo(url=WEBAPP_URL))]],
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
    if data.get("deliveryFee"):
        recap += f"\n🚚 Livraison : {data['deliveryFee']} €"
    promo = data.get("promo") or {}
    promo_alerte = ""
    if promo.get("code"):
        recap += f"\n🎁 Code promo {promo['code']} : -{promo.get('amount', '?')} €"
        if user.id in PROMO_DEJA_VUS:
            promo_alerte = "\n⚠️ Ce client a déjà utilisé un code promo."
        PROMO_DEJA_VUS.add(user.id)
    pickup = data.get("pickup") or {}
    if pickup.get("type") == "point":
        recap += f"\n\n📍 Point de rendez-vous : {pickup.get('value', '?')}"
    elif pickup.get("type") == "address":
        recap += f"\n\n🏠 Adresse : {pickup.get('value', '?')}"

    # Numéro de commande court, ex. #K7Q2M
    num = "#" + "".join(random.choices(string.ascii_uppercase + string.digits, k=5))

    MESSAGES_COMMANDES.append([update.effective_chat.id, update.effective_message.message_id, "client"])
    conf = await update.effective_message.reply_text(
        f"✅ Demande {num} bien reçue !\n\n{recap}\nTotal : {total} €\n\n"
        "On te recontacte très vite. Tu recevras ici le suivi de ta commande."
    )

    MESSAGES_COMMANDES.append([conf.chat_id, conf.message_id, "client"])

    if ADMIN_ID:
        who = f"@{user.username}" if user.username else user.full_name
        notif = await context.bot.send_message(
            ADMIN_ID,
            f"🆕 Commande {num} de {who}\n\n{recap}\nTotal : {total} €{promo_alerte}\n\n"
            "👇 Appuie sur un bouton pour prévenir le client",
            reply_markup=boutons_suivi(user.id, num),
        )
        MESSAGES_COMMANDES.append([notif.chat_id, notif.message_id, "admin"])


async def suivi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Le vendeur appuie sur Prête / En route / Livrée / Annulée."""
    q = update.callback_query
    if q.from_user.id != ADMIN_ID:
        await q.answer("Réservé au vendeur.", show_alert=True)
        return
    try:
        _, code, client_id, num = q.data.split("|")
        txt, message = STATUTS[code]
    except (ValueError, KeyError):
        await q.answer("Bouton invalide.")
        return

    try:
        m = await context.bot.send_message(int(client_id), message.format(num=num))
        MESSAGES_COMMANDES.append([m.chat_id, m.message_id, "client"])
    except Exception:
        await q.answer("Impossible de prévenir le client (il a peut-être bloqué le bot).", show_alert=True)
        return

    base = (q.message.text or "").split("\n\n📌 Statut")[0]
    try:
        await q.edit_message_text(
            f"{base}\n\n📌 Statut : {txt} (client prévenu)",
            reply_markup=boutons_suivi(int(client_id), num),
        )
    except Exception:
        pass  # même statut appuyé deux fois : rien à modifier
    await q.answer(f"Client prévenu : {txt}")


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Ton ID Telegram : {update.effective_user.id}")


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("id", my_id))
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, order_received))
    app.add_handler(CallbackQueryHandler(suivi, pattern=r"^st\|"))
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
