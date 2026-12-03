"""
lanceur.py : démarre le bot en mode « boutique privée ».

Sur Render → Settings → Start Command :  python lanceur.py
Ce fichier ne modifie pas bot.py : il le charge, puis ajoute
  - la liste des clients autorisés (demande d'accès → Accepter / Refuser),
  - un serveur qui n'envoie les produits qu'aux clients autorisés.

Les produits sont dans un Secret File Render nommé  produits.json
(Render → Environment → Secret Files). Ils ne sont plus sur GitHub.

Commandes réservées au vendeur :
  /clients          liste des clients autorisés
  /ajouter 123456   autoriser un ID Telegram
  /retirer 123456   retirer l'accès
  /avis             avis publiés (les nouveaux avis arrivent avec ✅ Publier / ❌ Refuser)
  /supprimeravis 2  supprimer un avis publié

Vidéos / photos privées : envoie une vidéo ou une photo au bot (toi seul).
Il répond avec un code  "video": "tg:..."  à mettre dans produits.json.
"""
import asyncio
import hashlib
import hmac
import io
import json
import logging
import secrets
import mimetypes
import os
import re
import shutil
import time
from collections import OrderedDict
from urllib.parse import parse_qsl, urlsplit

import tornado.web
from telegram import (
    InlineKeyboardButton, InlineKeyboardMarkup, InputFile, InputMediaDocument,
    KeyboardButton, ReplyKeyboardMarkup, Update, WebAppInfo,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application, ApplicationHandlerStop, CallbackQueryHandler,
    CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters,
)

import bot as boutique

log = logging.getLogger("acces")

BOT_TOKEN = boutique.BOT_TOKEN
ADMIN_ID = boutique.ADMIN_ID
BASE_URL = boutique.WEBAPP_URL                     # adresse GitHub Pages d'origine
ICI = os.path.dirname(os.path.abspath(__file__))
FICHIERS_PRODUITS = ["/etc/secrets/produits.json", os.path.join(ICI, "produits.json"),
                     os.path.join(ICI, "products.json")]
_u = urlsplit(BASE_URL)
ORIGINE = os.environ.get("WEBAPP_ORIGIN") or f"{_u.scheme}://{_u.netloc}".lower()
WEBHOOK_SECRET = hmac.new(BOT_TOKEN.encode(), b"webhook", hashlib.sha256).hexdigest()[:40]
MARQUEUR = "🔐 CLIENTS AUTORISÉS"

AUTORISES: dict[int, str] = {}     # id Telegram -> nom
DEMANDES: set[int] = set()         # demandes déjà envoyées (anti-spam)
ETAT = {"msg_id": None}            # message épinglé qui sert de sauvegarde


# ---------- Sécurité ----------
def jeton(uid: int) -> str:
    return hmac.new(BOT_TOKEN.encode(), f"acces:{uid}".encode(), hashlib.sha256).hexdigest()[:32]


DUREE_LIEN_MEDIA = 4 * 3600         # un lien vidéo / photo n'est valable que 4 heures


def jeton_media(uid: int, expire: int) -> str:
    return hmac.new(BOT_TOKEN.encode(), f"media:{uid}:{expire}".encode(), hashlib.sha256).hexdigest()[:32]


def lien(uid: int) -> str:
    sep = "&" if "?" in BASE_URL else "?"
    return f"{BASE_URL}{sep}u={uid}&t={jeton(uid)}"


def verifier_initdata(init_data: str, max_age: int = 86400):
    """Vérifie la signature Telegram de la Mini App. Renvoie l'ID du client ou None."""
    try:
        champs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    recu = champs.pop("hash", None)
    if not recu:
        return None
    texte = "\n".join(f"{k}={v}" for k, v in sorted(champs.items()))
    cle = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calcule = hmac.new(cle, texte.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calcule, recu):
        return None
    try:
        if time.time() - int(champs.get("auth_date", "0")) > max_age:
            return None
        return int(json.loads(champs.get("user", "{}"))["id"])
    except (ValueError, KeyError, TypeError):
        return None


def identifier(corps: dict):
    uid = verifier_initdata(str(corps.get("initData") or ""))
    if uid:
        return uid
    u, t = str(corps.get("u") or ""), str(corps.get("t") or "")
    if u.isdigit() and t and hmac.compare_digest(jeton(int(u)), t):
        return int(u)
    return None


def est_autorise(uid: int) -> bool:
    return uid == ADMIN_ID or uid in AUTORISES


def lire_produits():
    for chemin in FICHIERS_PRODUITS:
        if os.path.exists(chemin):
            with open(chemin, encoding="utf-8") as f:
                return json.load(f)
    return []


# ---------- Sauvegarde : un fichier épinglé dans ta discussion avec le bot ----------
# Le fichier « donnees-boutique.json » contient les clients autorisés et les avis.
# (L'ancienne version utilisait un message texte épinglé : il est relu puis remplacé.)
FICHIER_DONNEES = "donnees-boutique.json"
AVIS: list[dict] = []              # avis publiés
ATTENTE: dict[str, dict] = {}      # avis en attente de validation
VERROU_SAUVE = asyncio.Lock()


async def charger(bot) -> None:
    for x in os.environ.get("ALLOWED_IDS", "").replace(" ", "").split(","):
        if x.isdigit():
            AUTORISES.setdefault(int(x), "")
    if not ADMIN_ID:
        log.warning("ADMIN_ID manquant : personne ne peut valider les demandes")
        return
    try:
        pin = (await bot.get_chat(ADMIN_ID)).pinned_message
        if pin and pin.document and pin.document.file_name == FICHIER_DONNEES:
            f = await bot.get_file(pin.document.file_id)
            d = json.loads(bytes(await f.download_as_bytearray()).decode("utf-8"))
            AUTORISES.update({int(k): v for k, v in d.get("clients", {}).items()})
            AVIS[:] = d.get("avis", [])
            ATTENTE.update(d.get("attente", {}))
            boutique.PROMO_DEJA_VUS.update(int(x) for x in d.get("promos", []))
            boutique.MESSAGES_COMMANDES[:] = d.get("commandes", [])
            ETAT["promos"] = len(boutique.PROMO_DEJA_VUS)
            ETAT["commandes"] = len(boutique.MESSAGES_COMMANDES)
            ETAT["msg_id"] = pin.message_id
        elif pin and pin.text and pin.text.startswith(MARQUEUR):      # ancienne sauvegarde
            for ligne in pin.text.splitlines()[1:]:
                m = re.match(r"\s*(\d{4,})\s*·?\s*(.*)$", ligne)
                if m:
                    AUTORISES[int(m.group(1))] = m.group(2).strip()
        log.info("%d client(s), %d avis chargé(s)", len(AUTORISES), len(AVIS))
        if not ETAT["msg_id"] and AUTORISES:
            await sauver(bot)          # passe de l'ancienne sauvegarde texte au fichier
    except Exception as e:
        log.warning("Sauvegarde illisible : %s", e)


def _fichier():
    data = {"clients": {str(k): v for k, v in AUTORISES.items()}, "avis": AVIS, "attente": ATTENTE,
            "promos": sorted(boutique.PROMO_DEJA_VUS), "commandes": boutique.MESSAGES_COMMANDES}
    return InputFile(io.BytesIO(json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")), filename=FICHIER_DONNEES)


async def sauver(bot) -> None:
    legende = (f"{MARQUEUR} · ⭐ AVIS\n👥 {len(AUTORISES)} client(s) · ⭐ {len(AVIS)} avis publié(s)\n\n"
               "⚠️ Ne pas supprimer, ne pas désépingler, et ne rien épingler d'autre dans cette discussion.")
    async with VERROU_SAUVE:
        if ETAT["msg_id"]:
            try:
                await bot.edit_message_media(
                    media=InputMediaDocument(_fichier(), caption=legende),
                    chat_id=ADMIN_ID, message_id=ETAT["msg_id"],
                )
                return
            except BadRequest as e:
                if "not modified" in str(e).lower():
                    return
                ETAT["msg_id"] = None
        m = await bot.send_document(ADMIN_ID, document=_fichier(), caption=legende, disable_notification=True)
        await bot.pin_chat_message(ADMIN_ID, m.message_id, disable_notification=True)
        ETAT["msg_id"] = m.message_id


def nom_de(user) -> str:
    nom = (user.full_name or "").replace("\n", " ").strip()
    return f"{nom} (@{user.username})" if user.username else nom


# ---------- Contrôle d'accès dans le bot ----------
async def garde(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    if est_autorise(user.id):
        boutique.WEBAPP_URL = lien(user.id)        # boutons de bot.py personnalisés pour ce client
        return
    q = update.callback_query
    if q and (q.data or "").startswith("acc|"):
        return                                     # demande d'accès : on laisse passer
    if q:
        await q.answer("Accès réservé aux clients validés.", show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text(
            "🔒 Boutique privée\n\n"
            "L'accès est réservé aux clients validés. "
            "Appuyez sur le bouton pour faire votre demande.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔑 Demander l'accès", callback_data="acc|ask")]]),
        )
    raise ApplicationHandlerStop


def boutons_client(uid: int):
    inline = InlineKeyboardMarkup([[InlineKeyboardButton("🕯️ Entrer dans la boutique", web_app=WebAppInfo(url=lien(uid)))]])
    clavier = ReplyKeyboardMarkup([[KeyboardButton("✨ Collection", web_app=WebAppInfo(url=lien(uid)))]], resize_keyboard=True)
    return inline, clavier


async def acces(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    parts = (q.data or "").split("|")
    action = parts[1] if len(parts) > 1 else ""

    if action == "ask":
        u = q.from_user
        if est_autorise(u.id):
            await q.answer("Vous avez déjà accès ✨")
            return
        if u.id in DEMANDES:
            await q.answer("Demande déjà envoyée ⏳", show_alert=True)
            return
        DEMANDES.add(u.id)
        if ADMIN_ID:
            await context.bot.send_message(
                ADMIN_ID,
                f"🔑 Demande d'accès\n\n{nom_de(u)}\nID : {u.id}",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Accepter", callback_data=f"acc|ok|{u.id}"),
                    InlineKeyboardButton("❌ Refuser", callback_data=f"acc|no|{u.id}"),
                ]]),
            )
        await q.answer()
        try:
            await q.edit_message_text("⏳ Demande envoyée ! Vous recevrez un message dès que votre accès sera validé.")
        except BadRequest:
            pass
        return

    # Accepter / Refuser : réservé au vendeur
    if q.from_user.id != ADMIN_ID:
        await q.answer("Réservé au vendeur.", show_alert=True)
        return
    try:
        uid = int(parts[2])
    except (IndexError, ValueError):
        await q.answer("Bouton invalide.")
        return

    if action == "ok":
        try:
            nom = nom_de(await context.bot.get_chat(uid))
        except Exception:
            nom = ""
        AUTORISES[uid] = nom
        DEMANDES.discard(uid)
        await sauver(context.bot)
        inline, clavier = boutons_client(uid)
        try:
            await context.bot.send_message(uid, "✅ Votre accès est validé. Bienvenue dans la maison 🕯️", reply_markup=inline)
            await context.bot.send_message(uid, "La boutique est aussi accessible avec le bouton en bas 👇", reply_markup=clavier)
        except Exception:
            pass
        statut = "✅ Accès accepté"
    elif action == "no":
        try:
            await context.bot.send_message(uid, "Votre demande d'accès n'a pas été acceptée pour le moment.")
        except Exception:
            pass
        statut = "❌ Demande refusée"
    else:
        await q.answer()
        return
    try:
        await q.edit_message_text(f"{q.message.text}\n\n{statut}")
    except BadRequest:
        pass
    await q.answer(statut)


async def cmd_clients(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    lignes = [f"• {uid} · {nom}" for uid, nom in AUTORISES.items()]
    await update.message.reply_text(
        f"👥 {len(lignes)} client(s) autorisé(s)\n\n" + ("\n".join(lignes) or "Personne pour l'instant.")
        + "\n\nRetirer : /retirer ID\nAjouter : /ajouter ID"
    )


async def cmd_modifier(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    cmd = update.message.text.split()[0].lstrip("/").split("@")[0]
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text(f"Exemple : /{cmd} 123456789")
        return
    uid = int(context.args[0])
    if cmd == "retirer":
        AUTORISES.pop(uid, None)
        await sauver(context.bot)
        await update.message.reply_text(f"🚫 Accès retiré pour {uid}.")
    else:
        try:
            nom = nom_de(await context.bot.get_chat(uid))
        except Exception:
            nom = ""
        AUTORISES[uid] = nom
        await sauver(context.bot)
        await update.message.reply_text(f"✅ {uid} {nom} est autorisé. Il doit faire /start dans le bot.")


LIMITE_MEDIA = 20 * 1024 * 1024    # les bots ne peuvent pas récupérer plus de 20 Mo


async def recevoir_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Le vendeur envoie une vidéo ou une photo → le bot répond avec le code à mettre dans produits.json."""
    if update.effective_user.id != ADMIN_ID:
        return
    m = update.message
    if m.video:
        fid, taille, champ = m.video.file_id, m.video.file_size, "video"
    elif m.animation:
        fid, taille, champ = m.animation.file_id, m.animation.file_size, "video"
    elif m.photo:
        fid, taille, champ = m.photo[-1].file_id, m.photo[-1].file_size, "image"
    elif m.document:
        mime = m.document.mime_type or ""
        champ = "video" if mime.startswith("video/") else "image"
        fid, taille = m.document.file_id, m.document.file_size
    else:
        return
    if taille and taille > LIMITE_MEDIA:
        await m.reply_text(
            f"⚠️ Fichier trop lourd ({taille // (1024 * 1024)} Mo). Maximum 20 Mo : "
            "raccourcis la vidéo ou envoie-la en qualité normale (pas en fichier)."
        )
        raise ApplicationHandlerStop
    await m.reply_text(
        f"✅ {'Vidéo' if champ == 'video' else 'Photo'} enregistrée en privé.\n\n"
        "Appuie sur la ligne ci-dessous pour la copier, puis colle-la dans le produit "
        "(Render → Secret Files → produits.json), à la place de l'ancienne ligne :\n\n"
        f"<code>\"{champ}\": \"tg:{fid}\",</code>",
        parse_mode="HTML",
    )
    raise ApplicationHandlerStop


# ---------- Avis clients ----------
def etoiles(n: int) -> str:
    return "★" * n + "☆" * (5 - n)


def avis_publics() -> list:
    """Avis affichés dans la boutique (sans l'ID Telegram du client), du plus récent au plus ancien."""
    return [{"name": a["name"], "stars": a["stars"], "text": a["text"], "date": a.get("date", "")}
            for a in reversed(AVIS)]


async def nouvel_avis(bot, uid: int, stars: int, texte: str) -> None:
    try:
        chat = await bot.get_chat(uid)
        nom = (chat.first_name or "Client").strip()
        if chat.last_name:
            nom += f" {chat.last_name.strip()[:1]}."
        qui = nom_de(chat)
    except Exception:
        nom, qui = "Client", str(uid)
    for k in [k for k, a in ATTENTE.items() if a["uid"] == uid]:   # un seul avis en attente par client
        ATTENTE.pop(k)
    aid = secrets.token_hex(4)
    ATTENTE[aid] = {"uid": uid, "name": nom, "stars": stars, "text": texte, "date": time.strftime("%d/%m/%Y")}
    await sauver(bot)
    await bot.send_message(
        ADMIN_ID,
        f"⭐ Nouvel avis à valider\n\nDe : {qui}\nAffiché comme : {nom}\nNote : {etoiles(stars)} ({stars}/5)\n\n« {texte} »",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Publier", callback_data=f"av|ok|{aid}"),
            InlineKeyboardButton("❌ Refuser", callback_data=f"av|no|{aid}"),
        ]]),
    )


async def valider_avis(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q.from_user.id != ADMIN_ID:
        await q.answer("Réservé au vendeur.", show_alert=True)
        return
    try:
        _, action, aid = q.data.split("|")
    except ValueError:
        await q.answer("Bouton invalide.")
        return
    a = ATTENTE.pop(aid, None)
    if not a:
        await q.answer("Cet avis a déjà été traité.", show_alert=True)
        return
    if action == "ok":
        AVIS[:] = [x for x in AVIS if x.get("uid") != a["uid"]]    # un avis par client : le nouveau remplace l'ancien
        AVIS.append(a)
        statut = "✅ Avis publié"
        try:
            await context.bot.send_message(a["uid"], "Merci pour votre avis ✨ Il est maintenant visible dans la boutique.")
        except Exception:
            pass
    else:
        statut = "❌ Avis refusé (non publié)"
    await sauver(context.bot)
    try:
        await q.edit_message_text(f"{q.message.text}\n\n{statut}")
    except BadRequest:
        pass
    await q.answer(statut)


async def cmd_avis(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    if not AVIS:
        await update.message.reply_text("Aucun avis publié pour l'instant.")
        return
    lignes = [f"{i}. {a['name']} {etoiles(a['stars'])}\n« {a['text'][:80]} »" for i, a in enumerate(AVIS, 1)]
    await update.message.reply_text(
        f"⭐ {len(AVIS)} avis publié(s)\n\n" + "\n\n".join(lignes)
        + "\n\nPour en supprimer un : /supprimeravis NUMÉRO (ex. /supprimeravis 2)"
    )


async def cmd_supprimer_avis(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args or not context.args[0].isdigit() or not 1 <= int(context.args[0]) <= len(AVIS):
        await update.message.reply_text("Exemple : /supprimeravis 2  (le numéro vient de /avis)")
        return
    a = AVIS.pop(int(context.args[0]) - 1)
    await sauver(context.bot)
    await update.message.reply_text(f"🗑️ Avis de {a['name']} supprimé.")


async def sauver_promos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Après une commande ou un suivi : garde dans le fichier épinglé les codes promo utilisés
    et les messages de commandes (pour /supprimercommandes)."""
    n, c = len(boutique.PROMO_DEJA_VUS), len(boutique.MESSAGES_COMMANDES)
    if n != ETAT.get("promos", 0) or c != ETAT.get("commandes", 0):
        ETAT["promos"], ETAT["commandes"] = n, c
        try:
            await sauver(context.bot)
        except Exception as e:
            log.warning("Sauvegarde des codes promo impossible : %s", e)


# ---------- Effacement automatique des messages d'admin ----------
async def _effacer(msg, delai: float = 0) -> None:
    try:
        if delai:
            await asyncio.sleep(delai)
        await msg.delete()
    except Exception:
        pass                               # déjà supprimé ou trop ancien : on ignore


def effacer_plus_tard(msg, delai: float = 10) -> None:
    asyncio.get_running_loop().create_task(_effacer(msg, delai))


# ---------- /reset : tout oublier en cas d'urgence ----------
async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    effacer_plus_tard(update.message, 0)
    await context.bot.send_message(
        update.effective_chat.id,
        "🚨 RESET D'URGENCE\n\n"
        "Le bot va tout oublier :\n"
        f"• les {len(AUTORISES)} client(s) autorisé(s) (ils perdent l'accès à la boutique et aux vidéos)\n"
        f"• les {len(AVIS)} avis publiés et ceux en attente\n"
        "• les clients ayant déjà utilisé un code promo\n"
        "• les vidéos et photos gardées en mémoire\n\n"
        "⚠️ C'est définitif, rien n'est gardé. Tes produits (produits.json) ne sont pas touchés.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🗑️ Oui, tout effacer", callback_data="rst|oui"),
            InlineKeyboardButton("Annuler", callback_data="rst|non"),
        ]]),
    )


async def confirmer_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q.from_user.id != ADMIN_ID:
        await q.answer()
        return
    if q.data != "rst|oui":
        await q.answer("Annulé")
        await q.edit_message_text("✅ Reset annulé, rien n'a été effacé.")
        effacer_plus_tard(q.message, 5)
        return
    await q.answer("Effacement…")
    AUTORISES.clear()
    DEMANDES.clear()
    AVIS.clear()
    ATTENTE.clear()
    boutique.PROMO_DEJA_VUS.clear()
    ETAT["promos"] = 0
    CACHE_MEDIA.clear()
    VERROUS.clear()
    try:
        await sauver(context.bot)          # la sauvegarde épinglée est remplacée par une sauvegarde vide
        fin = "La sauvegarde épinglée a été vidée."
    except Exception as e:
        log.warning("Reset : sauvegarde impossible : %s", e)
        fin = "⚠️ La sauvegarde épinglée n'a pas pu être vidée : supprime-la à la main."
    if os.environ.get("ALLOWED_IDS", "").strip():
        fin += "\n\n⚠️ Des IDs sont encore dans ALLOWED_IDS sur Render : ils reviendront au prochain redémarrage. Vide cette variable."
    log.info("Reset d'urgence effectué")
    await q.edit_message_text("🗑️ Reset effectué : clients, avis et codes promo effacés.\n" + fin
                              + "\n\n(Ce message s'efface dans 15 secondes.)")
    effacer_plus_tard(q.message, 15)
    raise ApplicationHandlerStop


async def cmd_vider_photos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Vide seulement la mémoire des photos / vidéos du serveur (rien d'autre n'est touché)."""
    if update.effective_user.id != ADMIN_ID:
        return
    n = len(CACHE_MEDIA)
    taille = sum(len(d) for d, _ in CACHE_MEDIA.values()) // (1024 * 1024)
    CACHE_MEDIA.clear()
    VERROUS.clear()
    effacer_plus_tard(update.message, 0)
    rep = await context.bot.send_message(
        update.effective_chat.id,
        f"🧹 Mémoire des photos et vidéos vidée ({n} fichier(s), {taille} Mo).\n\n"
        "Clients, avis et codes promo ne sont pas touchés. "
        "Les médias seront rechargés depuis Telegram à la prochaine ouverture de la boutique."
    )
    effacer_plus_tard(rep, 10)
    raise ApplicationHandlerStop


# ---------- /supprimercommandes : effacer les messages de commandes ----------
async def cmd_supprimer_commandes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    effacer_plus_tard(update.message, 0)
    liste = boutique.MESSAGES_COMMANDES
    n_admin = sum(1 for x in liste if x[2] == "admin")
    n_clients = len(liste) - n_admin
    if not liste:
        m = await context.bot.send_message(update.effective_chat.id, "📭 Aucune commande à supprimer.")
        effacer_plus_tard(m, 5)
        raise ApplicationHandlerStop
    await context.bot.send_message(
        update.effective_chat.id,
        "🗑️ SUPPRIMER LES COMMANDES\n\n"
        f"• {n_admin} commande(s) reçue(s) dans ta discussion\n"
        f"• {n_clients} message(s) de commande chez les clients (demande, confirmation, suivi)\n\n"
        "Que veux-tu effacer ? C'est définitif.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🧑‍💼 Seulement chez moi", callback_data="cmd|moi")],
            [InlineKeyboardButton("👥 Chez moi + chez les clients", callback_data="cmd|tous")],
            [InlineKeyboardButton("Annuler", callback_data="cmd|non")],
        ]),
    )
    raise ApplicationHandlerStop


async def confirmer_supprimer_commandes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if q.from_user.id != ADMIN_ID:
        await q.answer()
        return
    choix = q.data.split("|")[1]
    if choix not in ("moi", "tous"):
        await q.answer("Annulé")
        await q.edit_message_text("✅ Annulé, aucune commande supprimée.")
        effacer_plus_tard(q.message, 5)
        raise ApplicationHandlerStop
    await q.answer("Suppression…")
    await q.edit_message_text("⏳ Suppression en cours…")
    liste = boutique.MESSAGES_COMMANDES
    a_effacer = [x for x in liste if choix == "tous" or x[2] == "admin"]
    ok = echec = 0
    for chat_id, msg_id, _ in a_effacer:
        try:
            await context.bot.delete_message(chat_id, msg_id)
            ok += 1
        except Exception:
            echec += 1                     # déjà supprimé, trop ancien ou client qui a bloqué le bot
        await asyncio.sleep(0.05)          # pour ne pas dépasser les limites de Telegram
    liste[:] = [x for x in liste if x not in a_effacer]
    ETAT["commandes"] = len(liste)
    try:
        await sauver(context.bot)
    except Exception as e:
        log.warning("Sauvegarde après suppression des commandes impossible : %s", e)
    texte = f"🗑️ {ok} message(s) de commande supprimé(s)."
    if echec:
        texte += (f"\n⚠️ {echec} n'ont pas pu l'être (déjà effacés, trop anciens ou client qui a bloqué le bot). "
                  "Supprime-les à la main si besoin.")
    await q.edit_message_text(texte + "\n\n(Ce message s'efface dans 15 secondes.)")
    effacer_plus_tard(q.message, 15)
    raise ApplicationHandlerStop


def proteger(app: Application) -> None:
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, sauver_promos), group=1)
    app.add_handler(CallbackQueryHandler(sauver_promos, pattern=r"^st\|"), group=1)
    app.add_handler(TypeHandler(Update, garde), group=-2)
    app.add_handler(CallbackQueryHandler(acces, pattern=r"^acc\|"), group=-1)
    app.add_handler(CommandHandler("clients", cmd_clients), group=-1)
    app.add_handler(CommandHandler("reset", cmd_reset), group=-1)
    app.add_handler(CommandHandler("viderphotos", cmd_vider_photos), group=-1)
    app.add_handler(CommandHandler("supprimercommandes", cmd_supprimer_commandes), group=-1)
    app.add_handler(CallbackQueryHandler(confirmer_supprimer_commandes, pattern=r"^cmd\|"), group=-1)
    app.add_handler(CallbackQueryHandler(confirmer_reset, pattern=r"^rst\|"), group=-1)
    app.add_handler(CommandHandler(["ajouter", "retirer"], cmd_modifier), group=-1)
    app.add_handler(CallbackQueryHandler(valider_avis, pattern=r"^av\|"), group=-1)
    app.add_handler(CommandHandler("avis", cmd_avis), group=-1)
    app.add_handler(CommandHandler("supprimeravis", cmd_supprimer_avis), group=-1)
    app.add_handler(MessageHandler(
        filters.VIDEO | filters.PHOTO | filters.ANIMATION | filters.Document.VIDEO | filters.Document.IMAGE,
        recevoir_media,
    ), group=-1)


# ---------- Serveur web ----------
class Base(tornado.web.RequestHandler):
    def set_default_headers(self):
        self.set_header("Access-Control-Allow-Origin", ORIGINE)
        self.set_header("Access-Control-Allow-Headers", "Content-Type")
        self.set_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.set_header("Cache-Control", "no-store")

    def options(self):
        self.set_status(204)
        self.finish()


class Catalogue(Base):
    def post(self):
        try:
            corps = json.loads(self.request.body or b"{}")
            if not isinstance(corps, dict):
                corps = {}
        except ValueError:
            corps = {}
        uid = identifier(corps)
        if uid is None:
            self.set_status(401)
            self.write({"acces": "inconnu"})
            return
        if not est_autorise(uid):
            self.set_status(403)
            self.write({"acces": "refuse"})
            return
        try:
            produits = lire_produits()
        except (OSError, ValueError) as e:
            log.error("produits.json illisible : %s", e)
            self.set_status(500)
            self.write({"acces": "erreur"})
            return
        # u / t : laissez-passer pour les vidéos et photos privées (/media/...)
        expire = int(time.time()) + DUREE_LIEN_MEDIA
        self.write({"acces": "ok", "products": produits, "reviews": avis_publics(),
                    "u": str(uid), "e": str(expire), "m": jeton_media(uid, expire)})


class DeposerAvis(Base):
    """Un client autorisé envoie un avis depuis la boutique → le vendeur le valide dans le bot."""

    def initialize(self, app: Application):
        self.app = app

    async def post(self):
        try:
            corps = json.loads(self.request.body or b"{}")
            if not isinstance(corps, dict):
                corps = {}
        except ValueError:
            corps = {}
        uid = identifier(corps)
        if uid is None or not est_autorise(uid):
            self.set_status(403)
            self.write({"ok": False})
            return
        try:
            stars = int(corps.get("stars"))
        except (TypeError, ValueError):
            stars = 0
        texte = " ".join(str(corps.get("text") or "").split())[:400]
        if not 1 <= stars <= 5 or len(texte) < 3:
            self.set_status(400)
            self.write({"ok": False})
            return
        try:
            await nouvel_avis(self.app.bot, uid, stars, texte)
        except Exception as e:
            log.error("Avis non envoyé : %s", e)
            self.set_status(500)
            self.write({"ok": False})
            return
        self.write({"ok": True})


DERNIER_ENVOI: dict[int, float] = {}     # anti-spam du bouton « Voir la vidéo »


class EnvoyerVideo(Base):
    """Le client appuie sur « Voir la vidéo » → le bot la lui envoie en contenu protégé
    (pas de transfert ni d'enregistrement ; capture d'écran bloquée sur Android)."""

    def initialize(self, app: Application):
        self.app = app

    async def post(self):
        try:
            corps = json.loads(self.request.body or b"{}")
            if not isinstance(corps, dict):
                corps = {}
        except ValueError:
            corps = {}
        uid = identifier(corps)
        if uid is None or not est_autorise(uid):
            self.set_status(403)
            self.write({"ok": False})
            return
        if time.time() - DERNIER_ENVOI.get(uid, 0) < 8:
            self.set_status(429)
            self.write({"ok": False, "erreur": "attends"})
            return
        try:
            produit = next((p for p in lire_produits() if str(p.get("id")) == str(corps.get("id"))), None)
        except (OSError, ValueError):
            produit = None
        video = str((produit or {}).get("video") or "")
        if not video.startswith("tg:"):
            self.set_status(404)
            self.write({"ok": False})
            return
        DERNIER_ENVOI[uid] = time.time()
        fid, legende = video[3:], f"🎬 {produit.get('name', '')}"
        envoyee = False
        for envoyer in (self.app.bot.send_video, self.app.bot.send_animation, self.app.bot.send_document):
            try:
                await envoyer(uid, fid, caption=legende, protect_content=True)
                envoyee = True
                break
            except BadRequest:
                continue                   # mauvais type de fichier : on essaie le suivant
            except Exception as e:
                log.warning("Vidéo protégée non envoyée à %s : %s", uid, e)
                break
        if not envoyee:
            self.set_status(500)
            self.write({"ok": False})
            return
        self.write({"ok": True})


CACHE_MEDIA: "OrderedDict[str, tuple[bytes, str]]" = OrderedDict()
CACHE_MAX = 150 * 1024 * 1024      # garde en mémoire les médias récents (150 Mo max)
VERROUS: dict[str, asyncio.Lock] = {}


async def media_bytes(bot, fid: str):
    if fid in CACHE_MEDIA:
        CACHE_MEDIA.move_to_end(fid)
        return CACHE_MEDIA[fid]
    verrou = VERROUS.setdefault(fid, asyncio.Lock())
    async with verrou:
        if fid in CACHE_MEDIA:
            return CACHE_MEDIA[fid]
        f = await bot.get_file(fid)
        data = bytes(await f.download_as_bytearray())
        type_ = mimetypes.guess_type(f.file_path or "")[0] or "application/octet-stream"
        CACHE_MEDIA[fid] = (data, type_)
        while sum(len(d) for d, _ in CACHE_MEDIA.values()) > CACHE_MAX and len(CACHE_MEDIA) > 1:
            CACHE_MEDIA.popitem(last=False)
        return data, type_


class Media(tornado.web.RequestHandler):
    """Sert une vidéo / photo privée aux seuls clients autorisés (avec lecture par morceaux pour l'iPhone)."""

    def initialize(self, app: Application):
        self.app = app

    async def get(self, fid: str, entete_seule: bool = False):
        u, e, m = self.get_argument("u", ""), self.get_argument("e", ""), self.get_argument("m", "")
        if not (u.isdigit() and e.isdigit() and m and int(e) > time.time()
                and int(e) <= time.time() + DUREE_LIEN_MEDIA + 60
                and hmac.compare_digest(jeton_media(int(u), int(e)), m) and est_autorise(int(u))):
            self.set_status(403)          # lien expiré, falsifié ou client retiré
            return
        try:
            data, type_ = await media_bytes(self.app.bot, fid)
        except Exception as e:
            log.warning("Média introuvable %s : %s", fid[:12], e)
            self.set_status(404)
            return
        total = len(data)
        self.set_header("Content-Type", type_)
        self.set_header("Accept-Ranges", "bytes")
        self.set_header("Cache-Control", "private, max-age=86400")
        debut, fin = 0, total - 1
        plage = self.request.headers.get("Range", "")
        if plage.startswith("bytes="):
            try:
                a, _, b = plage[6:].split(",")[0].strip().partition("-")
                if a == "":
                    debut, fin = max(0, total - int(b)), total - 1
                else:
                    debut, fin = int(a), (int(b) if b else total - 1)
                fin = min(fin, total - 1)
            except ValueError:
                debut, fin = 0, total - 1
            if debut > fin or debut >= total:
                self.set_status(416)
                self.set_header("Content-Range", f"bytes */{total}")
                return
            self.set_status(206)
            self.set_header("Content-Range", f"bytes {debut}-{fin}/{total}")
        self.set_header("Content-Length", str(fin - debut + 1))
        if not entete_seule:
            self.write(data[debut:fin + 1])

    async def head(self, fid: str):
        await self.get(fid, entete_seule=True)


class Ping(tornado.web.RequestHandler):
    def get(self):
        self.write("ok")

    def head(self):
        self.set_status(200)


class Webhook(tornado.web.RequestHandler):
    def initialize(self, app: Application):
        self.app = app

    async def post(self):
        if self.request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
            self.set_status(403)
            return
        try:
            update = Update.de_json(json.loads(self.request.body), self.app.bot)
        except ValueError:
            self.set_status(400)
            return
        await self.app.update_queue.put(update)


def copier_produits() -> None:
    """bot.py lit products.json pour le récap des commandes : on y copie le fichier secret."""
    if os.path.exists(FICHIERS_PRODUITS[0]):
        try:
            shutil.copyfile(FICHIERS_PRODUITS[0], os.path.join(os.path.dirname(os.path.abspath(boutique.__file__)), "products.json"))
        except OSError as e:
            log.warning("Copie de produits.json impossible : %s", e)


async def demarrer(app: Application) -> None:
    proteger(app)
    await app.initialize()
    if app.post_init:
        await app.post_init(app)
    await charger(app.bot)
    copier_produits()

    web = tornado.web.Application([
        (r"/telegram", Webhook, {"app": app}),
        (r"/api/catalogue", Catalogue),
        (r"/api/avis", DeposerAvis, {"app": app}),
        (r"/api/video", EnvoyerVideo, {"app": app}),
        (r"/media/([A-Za-z0-9_\-]+)", Media, {"app": app}),
        (r"/", Ping),
    ])
    web.listen(int(os.environ.get("PORT", "10000")), address="0.0.0.0")
    await app.start()

    url = os.environ.get("RENDER_EXTERNAL_URL")
    if url:
        await app.bot.set_webhook(f"{url}/telegram", secret_token=WEBHOOK_SECRET, allowed_updates=Update.ALL_TYPES)
        log.info("Boutique privée en ligne : %s", url)
    else:
        await app.bot.delete_webhook()
        await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
        log.info("Mode local (polling)")
    try:
        await asyncio.Event().wait()
    finally:
        if app.updater.running:
            await app.updater.stop()
        await app.stop()
        await app.shutdown()


def _lancer(self, *args, **kwargs):
    asyncio.run(demarrer(self))


Application.run_webhook = _lancer
Application.run_polling = _lancer

if __name__ == "__main__":
    boutique.main()
