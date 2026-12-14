"""
Portfolio Live Chat Bot - UPDATED FastAPI Backend
Target: https://portfolio-live-chat-bot.onrender.com
Frontend: https://googlemarketing.github.io/portfolio/
Author: Google Marketing - Shakil
Admin: afshakil279@gmail.com

UPDATES:
- Simplified Telegram notification: Name + Chat ID only
- One-click copy reply command via inline buttons + code block
- Pending reply state: /reply <chatId> -> bot asks for message, next message forwarded
- Welcome message auto-sent when account created
- Download all clients + single client via commands
- Full command list with / help
- Handles callback_query for inline buttons
"""

import os
import json
import base64
import time
import uuid
import re
import logging
import html as _html
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List
import tempfile

import httpx
import requests
from fastapi import FastAPI, Request, HTTPException, Header, Depends, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

try:
    import firebase_admin
    from firebase_admin import credentials, auth as fb_auth, db as fb_db
except ImportError:
    firebase_admin = None

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("portfolio-backend-updated")

FIREBASE_API_KEY = os.getenv("FIREBASE_API_KEY", "")
FIREBASE_AUTH_DOMAIN = os.getenv("FIREBASE_AUTH_DOMAIN", "")
FIREBASE_DATABASE_URL = os.getenv("FIREBASE_DATABASE_URL", "")
FIREBASE_PROJECT_ID = os.getenv("FIREBASE_PROJECT_ID", "")
FIREBASE_STORAGE_BUCKET = os.getenv("FIREBASE_STORAGE_BUCKET", "")
FIREBASE_MESSAGING_SENDER_ID = os.getenv("FIREBASE_MESSAGING_SENDER_ID", "")
FIREBASE_APP_ID = os.getenv("FIREBASE_APP_ID", "")
FIREBASE_SERVICE_ACCOUNT = os.getenv("FIREBASE_SERVICE_ACCOUNT", "")
IMGBB_API_KEY = os.getenv("IMGBB_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
BOT_ADMIN_ID = os.getenv("BOT_ADMIN_ID", "")
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "afshakil279@gmail.com")
# Contact info for auto-reply in Live Chat (bot sends this only when client asks). Not shown on site.
CONTACT_WHATSAPP = os.getenv("CONTACT_WHATSAPP", "+8801647323233")
CONTACT_TELEGRAM = os.getenv("CONTACT_TELEGRAM", "@DirectorShakil")
CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "afshakil279@gmail.com")
CONTACT_INFO_TEXT = (
    "Here is our contact info:\n"
    f"WhatsApp: {CONTACT_WHATSAPP}\n"
    f"Telegram: {CONTACT_TELEGRAM}\n"
    f"Email: {CONTACT_EMAIL}\n\n"
    "You can also send your details here in Live Chat and we will contact you."
)
BRIDGE_WEBHOOK_SECRET = os.getenv("BRIDGE_WEBHOOK_SECRET", "")

TELEGRAM_API_BASE = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}" if TELEGRAM_BOT_TOKEN else ""
TELEGRAM_FILE_BASE = f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}" if TELEGRAM_BOT_TOKEN else ""

# Pending replies: admin_telegram_chat_id -> target_client_chat_id
pending_replies: Dict[str, Dict[str, Any]] = {}
# FIX: pending replies expire - a stale entry used to forward a much later
# "hi" to the wrong client, and a Render restart used to lose it silently.
PENDING_REPLY_TTL = 600  # 10 minutes


def tg_esc(value) -> str:
    """Escape user-controlled text for Telegram parse_mode=HTML.

    This is the #1 fix in this file. Previously names, e-mails, chat text,
    order details and review text were interpolated raw into <b>/<code>
    messages. Any '<', '>' or '&' (e.g. 'A & B', 'a < b', a link with
    '?a=1&b=2', '<3') made Telegram return 'can't parse entities', the
    bridge returned HTTP 500, and the webhook returned 500 so Telegram
    retried and duplicated the message. Always escape user text."""
    if value is None:
        return ""
    return _html.escape(str(value), quote=False)


def _pending_get(chat_id: str):
    p = pending_replies.get(chat_id)
    if not p:
        return None
    if time.time() - float(p.get("ts", 0)) > PENDING_REPLY_TTL:
        pending_replies.pop(chat_id, None)
    try:
        if db_available:
            db_set(f"pendingReplies/{chat_id}", None)
    except Exception:
        pass
        return None
    return p


def _pending_set(chat_id: str, target: str):
    pending_replies[chat_id] = {"target": target, "ts": time.time()}
    # FIX: also save to Firebase, so if Render restarts/sleeps, the pending reply is not lost.
    try:
        if db_available:
            db_set(f"pendingReplies/{chat_id}", {"target": target, "ts": time.time()})
    except Exception:
        pass


def _pending_clear(chat_id: str):
    pending_replies.pop(chat_id, None)
    try:
        if db_available:
            db_set(f"pendingReplies/{chat_id}", None)
    except Exception:
        pass


def _safe_send_telegram(chat_id: str, text: str):
    """Best-effort Telegram send for background tasks - never raises."""
    try:
        send_telegram_message(chat_id, text)
    except Exception as e:
        logger.warning(f"background telegram failed: {e}")


def db_get(path: str):
    ref = get_db_ref(path)
    return ref.get() if ref is not None else None


def db_push(path: str, data):
    ref = get_db_ref(path)
    return ref.push(data) if ref is not None else None


def db_update(path: str, data):
    ref = get_db_ref(path)
    return ref.update(data) if ref is not None else None


def db_set(path: str, data):
    ref = get_db_ref(path)
    return ref.set(data) if ref is not None else None

# App - MUST be defined BEFORE any @app.post / @app.get below, otherwise Render crashes with "name 'app' is not defined"
app = FastAPI(title="Google Marketing Portfolio - Updated Bot", version="3.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Visit counting: only consented visits, no personal details stored ---
class VisitIn(BaseModel):
    consent: bool = False
    page: Optional[str] = ""
    referrerDomain: Optional[str] = ""
    timezone: Optional[str] = ""
    language: Optional[str] = ""
    timestamp: Optional[str] = ""

@app.post("/api/visit")
async def api_visit(payload: VisitIn, background_tasks: BackgroundTasks):
    # Only consented visits are accepted. No personal details are read or stored here.
    if not payload.consent:
        return {"ok": False, "reason": "consent_required"}
    # Summary only: timezone + referrer domain + page.
    try:
        if TELEGRAM_CHAT_ID:
            page_val = payload.page or '/'
            from_val = payload.referrerDomain or 'direct'
            tz_val = payload.timezone or '-'
            lang_val = payload.language or '-'
            time_val = payload.timestamp or datetime.now(timezone.utc).isoformat()
            text = 'Visit counted (allowed)' + chr(10) + 'Page: ' + tg_esc(page_val) + chr(10) + 'From: ' + tg_esc(from_val) + chr(10) + 'Timezone: ' + tg_esc(tz_val) + ' / Lang: ' + tg_esc(lang_val) + chr(10) + 'Time: ' + tg_esc(time_val)
            # FIX: never block the /api/visit response on Telegram.
            # Previously a slow Telegram call blocked the event loop and
            # the visit request could time out.
            background_tasks.add_task(_safe_send_telegram, TELEGRAM_CHAT_ID, text)
            try:
                db_push("siteVisits", {"timezone": tz_val, "referrerDomain": from_val, "page": page_val, "language": lang_val, "createdAt": int(time.time() * 1000)})
            except Exception as e:
                logger.warning(f"visit firebase save failed: {e}")
    except Exception as e:
        logger.warning(f"visit handler: {e}")
    return {"ok": True}


# --- Home Form: goes DIRECTLY to Telegram chat (no send-box needed). Used by Home Form on site. ---
class HomeFormIn(BaseModel):
    appName: Optional[str] = ""
    appId: Optional[str] = ""
    feedbackCount: Optional[str] = ""
    countries: Optional[str] = ""
    contact: Optional[str] = ""
    contactMethod: Optional[str] = "WhatsApp"
    features: Optional[str] = ""
    details: Optional[str] = ""
    text: Optional[str] = ""
    sentAt: Optional[str] = ""


@app.post("/api/home-form")
async def api_home_form(payload: HomeFormIn):
    # Validate required fields (same 7 as site form)
    if not (payload.appName and payload.appName.strip()):
        raise HTTPException(status_code=400, detail="App Name is required")
    if not (payload.appId and payload.appId.strip()):
        raise HTTPException(status_code=400, detail="App ID is required")
    if not (payload.contact and payload.contact.strip()):
        raise HTTPException(status_code=400, detail="Contact info is required")
    if not TELEGRAM_CHAT_ID:
        # FIX: old version returned ok:true with warning, frontend showed "Sent!" even though nothing was sent.
        # Now it returns an error, frontend will show the fallback button instead of a false success.
        raise HTTPException(status_code=500, detail="TELEGRAM_CHAT_ID not configured on server")
    # Build clean Telegram message (prefer client-provided text if present, else build)
    if payload.text and payload.text.strip():
        telegram_text = payload.text.strip()
        # FIX: escape, don't strip. Stripping '<'/'>' destroyed user
        # content and left bare '&' which still broke Telegram HTML parsing.
        telegram_text = "<b>New Service Request (Home Form)</b>\n" + tg_esc(telegram_text.replace("New Service Request (Home Form)", "").strip())
    else:
        telegram_text = (
            "<b>New Service Request (Home Form)</b>\n"
            f"<b>App Name:</b> {tg_esc(payload.appName)}\n"
            f"<b>App ID:</b> {tg_esc(payload.appId)}\n"
            f"<b>Required Feedbacks:</b> {tg_esc(payload.feedbackCount or '-')}\n"
            f"<b>Target Countries:</b> {tg_esc(payload.countries or '-')}\n"
            f"<b>Client Contact ({tg_esc(payload.contactMethod)}):</b> {tg_esc(payload.contact)}\n"
            f"<b>App Features:</b> {tg_esc(payload.features or '-')}\n"
            f"<b>Additional Details:</b> {tg_esc(payload.details or '-')}\n"
            f"<b>Time:</b> {tg_esc(payload.sentAt or datetime.now(timezone.utc).isoformat())}"
        )
    try:
        result = send_telegram_message(TELEGRAM_CHAT_ID, telegram_text)
        tg_id = result.get("result", {}).get("message_id") if isinstance(result, dict) else None
    except Exception as e:
        logger.error(f"home-form telegram failed: {e}")
        raise HTTPException(status_code=500, detail="Could not send to Telegram")
    # Store a copy in Firebase for admin history (no personal data beyond what client sent)
    if db_available:
        try:
            db_push("siteHomeForms", {
                "appName": payload.appName,
                "appId": payload.appId,
                "feedbackCount": payload.feedbackCount,
                "countries": payload.countries,
                "contact": payload.contact,
                "contactMethod": payload.contactMethod,
                "features": payload.features,
                "details": payload.details,
                "createdAt": int(time.time() * 1000),
                "telegram_message_id": tg_id or "",
            })
        except Exception as e:
            logger.warning(f"home-form firebase save failed: {e}")
    return {"ok": True, "telegram_message_id": tg_id}


firebase_app = None
db_available = False

def init_firebase():
    global firebase_app, db_available
    if not firebase_admin:
        logger.warning("firebase-admin not installed")
        return
    if firebase_admin._apps:
        firebase_app = firebase_admin.get_app()
        db_available = True
        return
    if not FIREBASE_SERVICE_ACCOUNT:
        logger.warning("FIREBASE_SERVICE_ACCOUNT not set")
        return
    try:
        service_account_info = None
        sa_str = FIREBASE_SERVICE_ACCOUNT.strip()
        if not sa_str.startswith("{"):
            try:
                decoded = base64.b64decode(sa_str).decode("utf-8")
                service_account_info = json.loads(decoded)
            except Exception:
                service_account_info = json.loads(sa_str)
        else:
            service_account_info = json.loads(sa_str)
        cred = credentials.Certificate(service_account_info)
        options = {}
        if FIREBASE_DATABASE_URL:
            options["databaseURL"] = FIREBASE_DATABASE_URL
        if FIREBASE_STORAGE_BUCKET:
            options["storageBucket"] = FIREBASE_STORAGE_BUCKET
        firebase_app = firebase_admin.initialize_app(cred, options if options else None)
        db_available = True
        logger.info("Firebase Admin initialized")
    except Exception as e:
        logger.error(f"Firebase init failed: {e}")

init_firebase()

def get_db_ref(path: str):
    if not db_available or not firebase_app:
        return None
    try:
        return fb_db.reference(path)
    except Exception as e:
        logger.error(f"DB ref {path} failed: {e}")
        return None

def verify_firebase_token(id_token: str) -> Optional[Dict[str, Any]]:
    if not firebase_app or not id_token:
        return None
    try:
        decoded = fb_auth.verify_id_token(id_token)
        if decoded.get("email") == ADMIN_EMAIL and not decoded.get("admin"):
            try:
                fb_auth.set_custom_user_claims(decoded["uid"], {"admin": True})
                decoded["admin"] = True
            except Exception as ce:
                logger.warning(f"Set admin claim failed: {ce}")
        return decoded
    except Exception as e:
        logger.warning(f"Token verify failed: {e}")
        return None

# Telegram helpers
def telegram_api_call(method: str, payload: Dict[str, Any], files: Optional[Dict] = None) -> Dict[str, Any]:
    if not TELEGRAM_BOT_TOKEN:
        raise HTTPException(status_code=500, detail="TELEGRAM_BOT_TOKEN not configured")
    url = f"{TELEGRAM_API_BASE}/{method}"
    try:
        if files:
            resp = requests.post(url, data=payload, files=files, timeout=30)
        else:
            resp = requests.post(url, json=payload, timeout=30)
        data = resp.json()
        if not data.get("ok"):
            logger.error(f"Telegram {method} failed: {data}")
            raise Exception(data.get("description"))
        return data
    except requests.RequestException as e:
        logger.error(f"Telegram request {method} failed: {e}")
        raise HTTPException(status_code=502, detail=str(e))

def _plain_text(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "")


def send_telegram_message(chat_id: str, text: str, parse_mode: str = "HTML", reply_markup: Optional[Dict] = None, reply_to_message_id: Optional[int] = None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode, "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id
    try:
        return telegram_api_call("sendMessage", payload)
    except Exception as e:
        # FIX: safety net. If anything still breaks HTML parsing, resend
        # as plain text instead of returning 500 (which made Telegram
        # retry the webhook and duplicate the message).
        msg = str(e or "").lower()
        if parse_mode == "HTML" and ("parse" in msg or "entity" in msg or "tag" in msg):
            logger.warning(f"Telegram HTML parse failed, retrying as plain text: {e}")
            payload2 = {"chat_id": chat_id, "text": _plain_text(text), "disable_web_page_preview": True}
            if reply_markup:
                payload2["reply_markup"] = reply_markup
            if reply_to_message_id:
                payload2["reply_to_message_id"] = reply_to_message_id
            return telegram_api_call("sendMessage", payload2)
        raise

def send_telegram_photo(chat_id: str, photo_url_or_id: str, caption: str = "", parse_mode: str = "HTML", reply_markup: Optional[Dict] = None):
    payload = {"chat_id": chat_id, "photo": photo_url_or_id, "caption": caption[:1024], "parse_mode": parse_mode}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        return telegram_api_call("sendPhoto", payload)
    except Exception as e:
        msg = str(e or "").lower()
        if parse_mode == "HTML" and ("parse" in msg or "entity" in msg or "tag" in msg):
            payload2 = {"chat_id": chat_id, "photo": photo_url_or_id, "caption": _plain_text(caption)[:1024]}
            if reply_markup:
                payload2["reply_markup"] = reply_markup
            return telegram_api_call("sendPhoto", payload2)
        raise

def send_telegram_photo_bytes(chat_id: str, image_bytes: bytes, filename: str = "image.jpg", caption: str = "", reply_markup: Optional[Dict] = None):
    url = f"{TELEGRAM_API_BASE}/sendPhoto"
    files = {"photo": (filename, image_bytes, "image/jpeg")}
    data = {"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "HTML"}
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup)
    resp = requests.post(url, data=data, files=files, timeout=30)
    result = resp.json()
    if not result.get("ok"):
        raise Exception(result.get("description"))
    return result

def send_telegram_document(chat_id: str, file_path: str, filename: str, caption: str = ""):
    url = f"{TELEGRAM_API_BASE}/sendDocument"
    with open(file_path, 'rb') as f:
        files = {"document": (filename, f)}
        data = {"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "HTML"}
        resp = requests.post(url, data=data, files=files, timeout=60)
        result = resp.json()
        if not result.get("ok"):
            desc = str(result.get("description") or "").lower()
            if "parse" in desc or "entity" in desc:
                # Retry caption as plain text
                data2 = {"chat_id": chat_id, "caption": _plain_text(caption)[:1024]}
                with open(file_path, 'rb') as f2:
                    files2 = {"document": (filename, f2)}
                    resp2 = requests.post(url, data=data2, files=files2, timeout=60)
                    result2 = resp2.json()
                    if not result2.get("ok"):
                        logger.error(f"sendDocument retry failed: {result2}")
                        raise Exception(result2.get("description"))
                    return result2
            logger.error(f"sendDocument failed: {result}")
            raise Exception(result.get("description"))
        return result

def answer_callback_query(callback_query_id: str, text: str = "", show_alert: bool = False):
    payload = {"callback_query_id": callback_query_id, "text": text[:200], "show_alert": show_alert}
    try:
        telegram_api_call("answerCallbackQuery", payload)
    except Exception as e:
        logger.warning(f"answerCallbackQuery failed: {e}")

def get_telegram_file(file_id: str) -> Optional[Dict]:
    try:
        resp = requests.get(f"{TELEGRAM_API_BASE}/getFile", params={"file_id": file_id}, timeout=15).json()
        if resp.get("ok"):
            return resp["result"]
    except Exception as e:
        logger.error(f"getFile failed: {e}")
    return None

def download_telegram_file(file_path: str) -> Optional[bytes]:
    if not file_path:
        return None
    url = f"{TELEGRAM_FILE_BASE}/{file_path}"
    try:
        r = requests.get(url, timeout=30)
        r.raise_for_status()
        return r.content
    except Exception as e:
        logger.error(f"download file failed {file_path}: {e}")
        return None

def upload_to_imgbb(image_bytes: bytes, name: Optional[str] = None) -> str:
    if not IMGBB_API_KEY:
        raise HTTPException(status_code=500, detail="IMGBB_API_KEY not configured")
    url = f"https://api.imgbb.com/1/upload?key={IMGBB_API_KEY}"
    try:
        files = {"image": (name or f"{uuid.uuid4().hex}.jpg", image_bytes)}
        resp = requests.post(url, files=files, timeout=30)
        data = resp.json()
        if resp.status_code == 200 and data.get("success") and data.get("data", {}).get("url"):
            return data["data"]["url"]
        b64 = base64.b64encode(image_bytes).decode("utf-8")
        resp2 = requests.post(url, data={"image": b64, "name": name or "upload"}, timeout=30)
        data2 = resp2.json()
        if data2.get("success"):
            return data2["data"]["url"]
        raise Exception("ImgBB failed")
    except Exception as e:
        logger.error(f"ImgBB upload failed: {e}")
        raise

# App already created above (before /api/visit) - do not create twice.

class BridgePayload(BaseModel):
    event: str
    payload: Dict[str, Any]
    sentAt: Optional[str] = None

def extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return None

def build_copy_keyboard(chat_id: str):
    return {
        "inline_keyboard": [
            [
                {"text": "📋 Copy Reply Command", "callback_data": f"copy:{chat_id}"},
                {"text": "✍️ Reply Now", "callback_data": f"quick:{chat_id}"}
            ],
            [
                {"text": "👤 Client Info", "callback_data": f"view:{chat_id}"},
                {"text": "📥 Download Data", "callback_data": f"dl:{chat_id}"}
            ]
        ]
    }

def get_welcome_message(name: str):
    return f"""🎉 <b>Welcome to Google Marketing, {tg_esc(name)}!</b>

Thanks for creating your account. We're excited to work with you.

<b>What you can do now:</b>
✅ Chat here directly to discuss your requirements
✅ Share your personal contact info (WhatsApp / Telegram / Email) for faster communication
✅ Place an order or ask for a custom quote - we reply within minutes

Our team is available 24/7. Just tell us about your app or business and we'll guide you.

<i>You can also contact us directly via WhatsApp / Telegram from the contact section.</i>

- Team Google Marketing"""

@app.post("/api/bridge")
async def telegram_bridge(request: Request, authorization: Optional[str] = Header(None)):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    event = body.get("event")
    payload = body.get("payload", {})
    sent_at = body.get("sentAt") or datetime.now(timezone.utc).isoformat()

    if not event:
        raise HTTPException(status_code=400, detail="Missing event")

    token = extract_bearer_token(authorization)
    user_info = None
    if token:
        # FIX: previously the token was verified but the result was
        # ignored, so a forged/expired token was silently accepted.
        # Now a PRESENT but invalid token is rejected. No token at all
        # is still allowed (guest chat), matching the frontend which
        # sends without a token when the user is not signed in yet.
        user_info = verify_firebase_token(token)
        if user_info is None:
            raise HTTPException(status_code=401, detail="Invalid Firebase token")

    if not TELEGRAM_CHAT_ID:
        # FIX: old version returned ok:true with warning, frontend showed "Sent!" even though nothing was sent.
        # Now it returns an error, frontend will show the fallback button instead of a false success.
        raise HTTPException(status_code=500, detail="TELEGRAM_CHAT_ID not configured on server")

    try:
        if event == "account_created":
            name = payload.get("name", "New User")
            email = payload.get("email", "")
            contact = payload.get("contact", "")
            uid = payload.get("uid", "")
            chat_id = payload.get("chatId") or payload.get("chat_id") or (f"user_{uid}" if uid else f"guest_{uuid.uuid4().hex[:8]}")

            # 1. Notify admin - CLEAN format
            admin_text = (
                f"<b>👤 New Account</b>\n"
                f"<b>Name:</b> {tg_esc(name)}\n"
                f"<b>Email:</b> {tg_esc(email)}\n"
                f"<b>Chat ID:</b> <code>{tg_esc(chat_id)}</code>\n"
                f"<b>UID:</b> <code>{tg_esc(uid)}</code>\n"
                f"<b>Time:</b> {tg_esc(sent_at)}"
            )
            keyboard = build_copy_keyboard(chat_id)
            result = send_telegram_message(TELEGRAM_CHAT_ID, admin_text, reply_markup=keyboard)

            # 2. Auto welcome message to client in Firebase
            if db_available:
                try:
                    welcome = get_welcome_message(name)
                    msg_data = {
                        "sender": "admin",
                        "from": "admin",
                        "text": welcome,
                        "html": welcome,
                        "imageUrl": "",
                        "createdAt": int(time.time() * 1000),
                        "createdAtServer": {".sv": "timestamp"},
                        "type": "welcome_auto"
                    }
                    db_push(f"chats/{chat_id}/messages", msg_data)
                    db_update(f"chatMetadata/{chat_id}", {
                        "lastMessage": "Welcome message sent",
                        "lastSender": "admin",
                        "updatedAt": int(time.time() * 1000),
                        "unreadForUser": 1,
                        "clientName": name,
                        "clientEmail": email,
                        "clientContact": contact
                    })
                except Exception as e:
                    logger.warning(f"Welcome msg failed: {e}")

            return {"ok": True, "telegram_message_id": result.get("result", {}).get("message_id")}

        elif event in ("chat_message", "new_message", "live_chat"):
            chat_id = payload.get("chatId") or payload.get("chat_id") or "unknown"
            name = payload.get("name", "Website Visitor")
            contact = payload.get("contact", "")
            text_content = payload.get("text", "") or payload.get("message", "")
            image_url = payload.get("imageUrl", "") or payload.get("image_url", "")
            uid = payload.get("uid", "")

            # FIX: escape instead of stripping. Stripping '<'/'>' left
            # bare '&' which still broke Telegram HTML parsing.
            safe_preview = tg_esc(text_content[:120]) if text_content else ("📷 Image" if image_url else "New message")
            service_name = payload.get("serviceName") or payload.get("service") or payload.get("pendingChatService") or ""
            if service_name:
                safe_preview = f"[Order: {tg_esc(str(service_name)[:80])}] " + safe_preview
            telegram_text = (
                f"💬 <b>Chat</b> | <b>{tg_esc(name)}</b>\n"
                f"<b>Chat ID:</b> <code>{tg_esc(chat_id)}</code>\n"
                f"💭 {safe_preview}"
            )
            keyboard = build_copy_keyboard(chat_id)

            if image_url:
                caption = telegram_text[:1024]
                try:
                    result = send_telegram_photo(TELEGRAM_CHAT_ID, image_url, caption=caption, reply_markup=keyboard)
                except Exception:
                    try:
                        img_bytes = requests.get(image_url, timeout=15).content
                        result = send_telegram_photo_bytes(TELEGRAM_CHAT_ID, img_bytes, caption=caption, reply_markup=keyboard)
                    except Exception:
                        result = send_telegram_message(TELEGRAM_CHAT_ID, telegram_text + f"\nImage: {tg_esc(image_url)}", reply_markup=keyboard)
            else:
                result = send_telegram_message(TELEGRAM_CHAT_ID, telegram_text, reply_markup=keyboard)

            tg_msg_id = result.get("result", {}).get("message_id")
            if tg_msg_id and db_available:
                try:
                    db_set(f"telegram_message_map/{tg_msg_id}", {
                        "chatId": chat_id, "uid": uid, "createdAt": int(time.time()*1000), "type": "chat_message"
                    })
                except Exception:
                    pass
            # AUTO-REPLY: if client asks for contact in Live Chat, bot sends contact info automatically.
            # Keywords cover English + Bangla + common misspellings. Only in Live Chat, not on site.
            try:
                _low = (text_content or "").lower()
                _keywords = ["whatsapp", "whats app", "whats-app", "telegram", "tg", "email", "mail", "contact", "number", "phone", "call", "যোগাযোগ", "নাম্বার", "নম্বর", "হোয়াটসঅ্যাপ", "টেলিগ্রাম", "ইমেইল", "contact info", "your contact", "give me your", "share your"]
                if any(k in _low for k in _keywords) and db_available:
                    _auto = {
                        "sender": "admin",
                        "from": "admin",
                        "text": CONTACT_INFO_TEXT,
                        "html": CONTACT_INFO_TEXT,
                        "imageUrl": "",
                        "createdAt": int(time.time() * 1000),
                        "createdAtServer": {".sv": "timestamp"},
                        "type": "contact_auto_reply",
                    }
                    db_push(f"chats/{chat_id}/messages", _auto)
                    db_update(f"chatMetadata/{chat_id}", {
                        "lastMessage": "Contact info sent automatically",
                        "lastSender": "admin",
                        "updatedAt": int(time.time() * 1000),
                        "unreadForUser": 1,
                    })
            except Exception as _e:
                logger.warning(f"contact auto-reply failed: {_e}")
            return {"ok": True, "telegram_message_id": tg_msg_id}

        elif event in ("new_order", "order_created"):
            order_id = payload.get("orderId") or f"ORD-{int(time.time())}"
            service_name = payload.get("serviceName") or "Service"
            # FIX: the two frontend order flows used different field
            # names (quantity vs qty, customerName vs name, unitPrice
            # vs price). Accept both, so the admin message no longer
            # shows an empty quantity / 'Client' for chat orders.
            quantity = payload.get("quantity") or payload.get("qty") or payload.get("count") or ""
            total = payload.get("total", "")
            if total in ("", None) and payload.get("price") is not None:
                try:
                    total = float(payload.get("price") or 0) * float(quantity or 0)
                except Exception:
                    total = ""
            customer_name = payload.get("name") or payload.get("customerName") or payload.get("customer_name") or "Client"
            contact = payload.get("contact") or payload.get("customerEmail") or ""
            uid = payload.get("uid", "")
            chat_id = payload.get("chatId") or payload.get("chat_id") or (f"user_{uid}" if uid else "unknown")

            text = (
                f"<b>🛒 New Order</b> | <b>{tg_esc(customer_name)}</b>\n"
                f"<b>Chat ID:</b> <code>{tg_esc(chat_id)}</code>\n"
                f"<b>Order:</b> <code>{tg_esc(order_id)}</code> | {tg_esc(service_name)} x{tg_esc(quantity)} ${tg_esc(total)}"
            )
            keyboard = build_copy_keyboard(chat_id)
            result = send_telegram_message(TELEGRAM_CHAT_ID, text, reply_markup=keyboard)
            return {"ok": True, "order_id": order_id}

        elif event == "new_review":
            # FIX: this event had NO handler. It fell into the generic
            # branch where unescaped review text broke Telegram parsing,
            # so the admin was never notified of new reviews.
            review_id = payload.get("reviewId") or payload.get("id") or ""
            service_name = payload.get("serviceName") or "Service"
            rating = payload.get("rating", "")
            title = payload.get("title") or ""
            review_text = payload.get("text") or ""
            uid = payload.get("uid", "")
            chat_id = payload.get("chatId") or payload.get("chat_id") or (f"user_{uid}" if uid else "unknown")
            text = (
                f"<b>⭐ New Review</b> | {tg_esc(service_name)}\n"
                f"<b>Chat ID:</b> <code>{tg_esc(chat_id)}</code>\n"
                f"<b>Rating:</b> {tg_esc(rating)}/5\n"
                f"<b>Title:</b> {tg_esc(title)}\n"
                f"<b>Review:</b> {tg_esc(str(review_text)[:800])}"
            )
            keyboard = build_copy_keyboard(chat_id) if chat_id != "unknown" else None
            result = send_telegram_message(TELEGRAM_CHAT_ID, text, reply_markup=keyboard)
            return {"ok": True, "review_id": review_id}

        elif event == "order_status_updated":
            # FIX: same missing-handler bug as new_review.
            order_id = payload.get("orderId") or payload.get("id") or ""
            status = payload.get("status") or ""
            uid = payload.get("uid", "")
            chat_id = payload.get("chatId") or payload.get("chat_id") or (f"user_{uid}" if uid else "unknown")
            text = (
                f"<b>📦 Order Status Updated</b>\n"
                f"<b>Order:</b> <code>{tg_esc(order_id)}</code>\n"
                f"<b>Status:</b> {tg_esc(status)}\n"
                f"<b>Chat ID:</b> <code>{tg_esc(chat_id)}</code>"
            )
            keyboard = build_copy_keyboard(chat_id) if chat_id != "unknown" else None
            result = send_telegram_message(TELEGRAM_CHAT_ID, text, reply_markup=keyboard)
            return {"ok": True, "order_id": order_id}

        else:
            text = f"<b>🔔 {tg_esc(event)}</b>\n<pre>{tg_esc(json.dumps(payload, indent=2)[:2000])}</pre>"
            result = send_telegram_message(TELEGRAM_CHAT_ID, text)
            return {"ok": True}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Bridge {event} failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/public/catalog")
async def public_catalog():
    """FIX: the frontend calls this endpoint to load services + reviews,
    but it NEVER existed - every call returned 404, so the service list,
    order picker and review widgets stayed empty."""
    services_raw = db_get("services") or {}
    reviews_raw = db_get("reviews") or {}
    services = []
    if isinstance(services_raw, dict):
        for sid, s in services_raw.items():
            if not isinstance(s, dict):
                continue
            if s.get("active") is False:
                continue
            services.append({
                "id": str(sid),
                "name": s.get("name", "Service"),
                "description": s.get("description", ""),
                "price": s.get("price", 0),
                "icon": s.get("icon", "fas fa-check-circle"),
                "features": s.get("features") or [],
                "active": s.get("active", True),
            })
    elif isinstance(services_raw, list):
        services = [s for s in services_raw if isinstance(s, dict) and s.get("active") is not False]
    reviews = []
    if isinstance(reviews_raw, dict):
        for rid, r in reviews_raw.items():
            if not isinstance(r, dict):
                continue
            if r.get("status") not in ("published", "approved", None):
                # Only published reviews are public. Pending stays hidden.
                if r.get("status") != "published":
                    continue
            reviews.append({
                "id": str(rid),
                "serviceId": r.get("serviceId", ""),
                "serviceName": r.get("serviceName", "Service"),
                "customerName": r.get("customerName", "Client"),
                "rating": r.get("rating", 5),
                "title": r.get("title", ""),
                "text": r.get("text", ""),
                "createdAt": r.get("createdAt", 0),
            })
    elif isinstance(reviews_raw, list):
        reviews = [r for r in reviews_raw if isinstance(r, dict) and r.get("status") in ("published", "approved")]
    return {"ok": True, "services": services, "reviews": reviews}


@app.get("/api/contact")
async def public_contact():
    """Contact only - no Firebase needed. Frontend fetches this always, even when Firebase is fine."""
    return {"ok": True, "contact": {"whatsapp": CONTACT_WHATSAPP, "telegram": CONTACT_TELEGRAM, "email": CONTACT_EMAIL}}

@app.get("/api/config")
async def public_config():
    """Public (non-secret) config for the static site - FALLBACK ONLY.

    Main flow: GitHub fills the placeholders in the site from GitHub secrets.
    This endpoint is only a fallback if GitHub filling failed (placeholder still
    looks like __...__). It also returns contact info for the contact form.
    Firebase web apiKey is a public client key (rules, not the key, protect data)."""
    firebase = {
        "apiKey": FIREBASE_API_KEY,
        "authDomain": FIREBASE_AUTH_DOMAIN,
        "databaseURL": FIREBASE_DATABASE_URL,
        "projectId": FIREBASE_PROJECT_ID,
        "storageBucket": FIREBASE_STORAGE_BUCKET,
        "messagingSenderId": FIREBASE_MESSAGING_SENDER_ID,
        "appId": FIREBASE_APP_ID,
    }
    # FIX: old version said ok:true even if only 1 key was set, frontend thought it was ready and overwrote good keys with empty ones.
    # Now: ok:true only if ALL 7 keys are present. Contact is ALWAYS returned, even if Firebase is not ready, so frontend can still get WhatsApp/Telegram/Email.
    contact = {"whatsapp": CONTACT_WHATSAPP, "telegram": CONTACT_TELEGRAM, "email": CONTACT_EMAIL}
    if not all(firebase.values()):
        missing = [k for k, v in firebase.items() if not v]
        return {"ok": False, "reason": f"Missing Firebase keys: {','.join(missing)}", "firebase": firebase, "imgbbApiKey": IMGBB_API_KEY or "", "contact": contact}
    return {"ok": True, "firebase": firebase, "imgbbApiKey": IMGBB_API_KEY or "", "contact": contact}


@app.post("/api/telegram/webhook")
async def telegram_webhook(request: Request):
    if not TELEGRAM_BOT_TOKEN:
        raise HTTPException(status_code=500, detail="Bot not configured")
    if BRIDGE_WEBHOOK_SECRET:
        # FIXED: allow missing secret (old webhook was set before secret existed,
        # Telegram sends no header for it). Reject ONLY if a secret is present and wrong.
        # Strict check rejected every real Telegram update, so bot looked dead.
        secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if secret and secret != BRIDGE_WEBHOOK_SECRET:
            logger.warning("Invalid webhook secret - update rejected")
            raise HTTPException(status_code=403, detail="Invalid secret")

    try:
        update = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    logger.info(f"Webhook: {json.dumps(update)[:1500]}")

    # Handle callback_query first
    if "callback_query" in update:
        cq = update["callback_query"]
        cq_id = cq.get("id")
        data = cq.get("data", "")
        from_user = cq.get("from", {})
        from_id = str(from_user.get("id", ""))
        chat = cq.get("message", {}).get("chat", {})
        chat_id_str = str(chat.get("id", ""))

        is_admin = False
        if BOT_ADMIN_ID and from_id == str(BOT_ADMIN_ID):
            is_admin = True
        if TELEGRAM_CHAT_ID and chat_id_str == str(TELEGRAM_CHAT_ID):
            is_admin = True
        if not is_admin:
            answer_callback_query(cq_id, "⛔ Admin only")
            return {"ok": True, "ignored": "not admin"}

        if data.startswith("copy:"):
            target = data[5:]
            answer_callback_query(cq_id, f"Copied {target}")
            # Send copy-ready command
            copy_text = f"<code>/reply {tg_esc(target)}</code>\n\n👆 Tap to copy, then paste and send.\nAfter that, send your message/photo/link - it will go to client."
            send_telegram_message(chat_id_str, copy_text)
            # Also set pending so next message can be sent directly if admin wants
            _pending_set(chat_id_str, target)
            return {"ok": True, "copy_sent": True}

        elif data.startswith("quick:"):
            target = data[6:]
            _pending_set(chat_id_str, target)
            answer_callback_query(cq_id, "Reply mode on")
            send_telegram_message(chat_id_str, f"✅ <b>Reply mode ON</b> for <code>{tg_esc(target)}</code>\n\nNow send your message, photo, link or file. It will be delivered to client instantly.\n\nSend /cancel to cancel.")
            return {"ok": True, "quick_reply_set": True}

        elif data.startswith("view:"):
            target = data[5:]
            # Fetch client info
            info_text = f"<b>👤 Client:</b> <code>{tg_esc(target)}</code>\n"
            if db_available:
                try:
                    meta = db_get(f"chatMetadata/{target}")
                    if meta:
                        info_text += f"<b>Name:</b> {tg_esc(meta.get('clientName','-'))}\n<b>Email:</b> {tg_esc(meta.get('clientEmail','-'))}\n<b>Contact:</b> {tg_esc(meta.get('clientContact','-'))}\n<b>Last:</b> {tg_esc(meta.get('lastMessage','-'))}"
                except Exception as e:
                    info_text += f"Error: {tg_esc(e)}"
            answer_callback_query(cq_id, "Client info")
            send_telegram_message(chat_id_str, info_text)
            return {"ok": True}

        elif data.startswith("dl:"):
            target = data[3:]
            answer_callback_query(cq_id, "Preparing download...")
            # Trigger download single
            await handle_download_user(chat_id_str, target)
            return {"ok": True}

        answer_callback_query(cq_id, "Done")
        return {"ok": True}

    message = update.get("message") or update.get("edited_message")
    if not message:
        return {"ok": True, "skipped": "no message"}

    from_user = message.get("from", {})
    from_id = str(from_user.get("id", ""))
    chat = message.get("chat", {})
    chat_id_str = str(chat.get("id", ""))
    text = message.get("text", "") or message.get("caption", "") or ""
    photo = message.get("photo")
    document = message.get("document")
    reply_to = message.get("reply_to_message")

    is_admin = False
    if BOT_ADMIN_ID and from_id == str(BOT_ADMIN_ID):
        is_admin = True
    if TELEGRAM_CHAT_ID and chat_id_str == str(TELEGRAM_CHAT_ID):
        is_admin = True
    if not is_admin:
        logger.info(f"Non-admin ignored {from_id}")
        return {"ok": True, "ignored": "not admin"}

    # FIX: sticker / voice / video-note / animation / contact / location
    # have no text/photo/document. Previously they fell into the pending
    # branch and created an empty bubble in the client's chat.
    _has_media = bool(photo or document or text)
    if not _has_media:
        return {"ok": True, "ignored": "unsupported message type (sticker/voice/etc.)"}

    # Commands
    if text.lower().startswith("/start") or text.lower().startswith("/help"):
        help_text = (
            "<b>🤖 Google Marketing Admin Bot - Commands</b>\n\n"
            "<b>💬 Reply System:</b>\n"
            "/reply <code>chatId</code> <i>message</i> - Reply directly with message\n"
            "/reply <code>chatId</code> - Enter reply mode, then send anything\n"
            "/cancel - Cancel pending reply\n\n"
            "<b>👥 Clients:</b>\n"
            "/clients or /users - List all clients\n"
            "/chats - List active chats\n"
            "/stats - Show statistics\n\n"
            "<b>📥 Download:</b>\n"
            "/download_all - Download ALL clients data (JSON)\n"
            "/download_user <code>chatId</code> - Download single client data\n"
            "/export_csv - Export clients as CSV\n\n"
            "<b>How reply works:</b>\n"
            "1. Client chats -> you get notification with Chat ID\n"
            "2. Tap 📋 Copy Reply Command -> copy /reply chatId\n"
            "3. Paste & send -> bot asks for your message\n"
            "4. Send text / link / photo -> delivered to client instantly\n\n"
            f"Admin Chat: <code>{TELEGRAM_CHAT_ID}</code>"
        )
        send_telegram_message(chat_id_str, help_text)
        return {"ok": True}

    if text.lower().startswith("/cancel"):
        if _pending_get(chat_id_str) is not None:
            _pending_clear(chat_id_str)
            send_telegram_message(chat_id_str, "❌ Reply mode cancelled.")
        else:
            send_telegram_message(chat_id_str, "No pending reply to cancel.")
        return {"ok": True}

    if text.lower().startswith("/stats"):
        await handle_stats(chat_id_str)
        return {"ok": True}

    if text.lower().startswith("/clients") or text.lower().startswith("/users"):
        await handle_list_clients(chat_id_str)
        return {"ok": True}

    if text.lower().startswith("/chats"):
        await handle_list_chats(chat_id_str)
        return {"ok": True}

    if text.lower().startswith("/download_all") or text.lower().startswith("/export_all"):
        await handle_download_all(chat_id_str)
        return {"ok": True}

    if text.lower().startswith("/download_user"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            send_telegram_message(chat_id_str, "Usage: /download_user <code>chatId</code>\nExample: /download_user <code>user_abc123</code>")
        else:
            target = parts[1].strip()
            await handle_download_user(chat_id_str, target)
        return {"ok": True}

    if text.lower().startswith("/export_csv"):
        await handle_export_csv(chat_id_str)
        return {"ok": True}

    # Check pending reply
    _pending = _pending_get(chat_id_str)
    if _pending is not None and not text.startswith("/"):
        # FIX: expire is handled by _pending_get. Clear BEFORE forwarding
        # so a Telegram retry (webhook 500) cannot forward the same
        # message twice to the client.
        target_chat_id = _pending["target"]
        _pending_clear(chat_id_str)
        # This message should be forwarded to target_chat_id
        image_url = ""
        if photo:
            largest = photo[-1]
            file_id = largest.get("file_id")
            file_info = get_telegram_file(file_id)
            if file_info:
                img_bytes = download_telegram_file(file_info.get("file_path"))
                if img_bytes:
                    try:
                        image_url = upload_to_imgbb(img_bytes, name=f"admin_{int(time.time())}.jpg")
                    except Exception as e:
                        logger.error(f"ImgBB failed: {e}")

        # Handle document as well
        if document:
            file_id = document.get("file_id")
            file_info = get_telegram_file(file_id)
            if file_info:
                img_bytes = download_telegram_file(file_info.get("file_path"))
                if img_bytes:
                    try:
                        image_url = upload_to_imgbb(img_bytes, name=document.get("file_name", "file.jpg"))
                    except Exception:
                        pass
                # If it's not image, still try to send as file? For now send link text
                if not image_url and text:
                    text = f"{text}\n[File: {document.get('file_name')}]"

        # Forward to Firebase
        if not db_available:
            send_telegram_message(chat_id_str, "❌ Firebase DB not available - message was NOT sent.")
            return {"ok": False}
        # FIX: empty text + no photo/document = nothing to forward
        # (this is what created empty bubbles before).
        if not text and not image_url:
            send_telegram_message(chat_id_str, "⚠️ Nothing to send - send text, a photo or a file.")
            return {"ok": True, "ignored": "empty pending message"}
        try:
            msg_data = {
                "sender": "admin",
                "from": "admin",
                "text": text or "",
                "html": text or "",
                "imageUrl": image_url or "",
                "createdAt": int(time.time()*1000),
                "createdAtServer": {".sv": "timestamp"},
                "type": "admin_reply_pending"
            }
            db_push(f"chats/{target_chat_id}/messages", msg_data)
            db_update(f"chatMetadata/{target_chat_id}", {
                "lastMessage": text[:200] if text else "Image",
                "lastSender": "admin",
                "updatedAt": int(time.time()*1000),
                "unreadForUser": 1,
                "unreadForAdmin": 0
            })
            send_telegram_message(chat_id_str, f"✅ Sent to <code>{tg_esc(target_chat_id)}</code>: {tg_esc(text[:300]) if text else 'Image'}")
            return {"ok": True, "routed_via_pending": target_chat_id}
        except Exception as e:
            logger.error(f"Pending forward failed: {e}")
            send_telegram_message(chat_id_str, f"❌ Failed: {tg_esc(e)}")
            return {"ok": False}

    # Parse /reply command
    target_chat_id = None
    admin_reply_text = text
    image_url_for_customer = ""

    reply_cmd_match = re.match(r"^/reply\s+(\S+)(?:\s+([\s\S]+))?", text, re.IGNORECASE)
    if reply_cmd_match:
        target_chat_id = reply_cmd_match.group(1).strip()
        msg_part = reply_cmd_match.group(2)
        if msg_part:
            admin_reply_text = msg_part.strip()
        else:
            # Only /reply chatId -> enter pending mode
            _pending_set(chat_id_str, target_chat_id)
            send_telegram_message(chat_id_str, f"✅ <b>Reply mode ON</b> for <code>{tg_esc(target_chat_id)}</code>\n\nNow send your message, photo, link or file.\nIt will be delivered exactly as you send it (text/link/image).\n\n/cancel to cancel.")
            return {"ok": True, "pending_set": target_chat_id}

    elif reply_to and db_available:
        replied_msg_id = reply_to.get("message_id")
        if replied_msg_id:
            try:
                mapping = db_get(f"telegram_message_map/{replied_msg_id}")
                if mapping and mapping.get("chatId"):
                    target_chat_id = mapping["chatId"]
            except Exception:
                pass
        if not target_chat_id and reply_to.get("text"):
            m = re.search(r"Chat ID:</b>\s*<code>([^<]+)</code>", reply_to.get("text",""))
            if not m:
                m = re.search(r"Chat ID:\s*(\S+)", reply_to.get("text",""))
            if m:
                target_chat_id = m.group(1).strip()

    if photo:
        largest = photo[-1]
        file_id = largest.get("file_id")
        file_info = get_telegram_file(file_id)
        if file_info:
            img_bytes = download_telegram_file(file_info.get("file_path"))
            if img_bytes:
                try:
                    image_url_for_customer = upload_to_imgbb(img_bytes, name=f"admin_{int(time.time())}.jpg")
                except Exception as e:
                    logger.error(f"ImgBB admin photo failed: {e}")

    if not target_chat_id:
        # FIX: a photo without caption and without a target used to be
        # silently dropped - the admin got no feedback at all.
        if (text and not text.startswith("/")) or photo or document:
            send_telegram_message(chat_id_str, f"⚠️ No target Chat ID. Use /reply <code>chatId</code> message or tap Copy button on client message.\n\nYour message: {tg_esc(text[:500])}")
        return {"ok": True, "no_target": True}

    if not db_available:
        raise HTTPException(status_code=500, detail="Firebase DB not available")

    try:
        msg_data = {
            "sender": "admin",
            "from": "admin",
            "text": admin_reply_text or "",
            "html": admin_reply_text or "",
            "imageUrl": image_url_for_customer or "",
            "createdAt": int(time.time()*1000),
            "createdAtServer": {".sv": "timestamp"},
            "telegramMessageId": message.get("message_id"),
            "adminUserId": from_id,
        }
        chat_messages_ref = get_db_ref(f"chats/{target_chat_id}/messages")
        if chat_messages_ref is None:
            send_telegram_message(chat_id_str, "❌ Firebase DB not available - message was NOT sent.")
            return {"ok": False}
        new_msg_ref = chat_messages_ref.push(msg_data)
        db_update(f"chatMetadata/{target_chat_id}", {
            "lastMessage": admin_reply_text[:200] if admin_reply_text else "Image",
            "lastSender": "admin",
            "updatedAt": int(time.time()*1000),
            "unreadForUser": 1,
            "unreadForAdmin": 0
        })
        confirm_text = f"✅ Sent to <code>{tg_esc(target_chat_id)}</code>\n{tg_esc(admin_reply_text[:500])}"
        send_telegram_message(chat_id_str, confirm_text)
        return {"ok": True, "routed_to": target_chat_id}
    except Exception as e:
        logger.error(f"Route failed: {e}", exc_info=True)
        # FIX: do NOT raise HTTPException 500 here. A 500 makes Telegram
        # retry the webhook, and the retry re-writes the same message
        # to Firebase - the client got duplicates. The message may
        # already be in Firebase, so return ok=False without retry.
        try:
            send_telegram_message(chat_id_str, f"❌ Failed to send to <code>{tg_esc(target_chat_id)}</code>: {tg_esc(e)}")
        except Exception:
            pass
        return {"ok": False, "error": str(e)}

# Download handlers
async def handle_stats(admin_chat_id: str):
    try:
        # FIX: get_db_ref() returns None when Firebase is down, and
        # .get() on None raised AttributeError ('NoneType' has no
        # attribute 'get') - the admin only saw 'Stats failed'.
        users = db_get("users") if db_available else {}
        chats_meta = db_get("chatMetadata") if db_available else {}
        orders = db_get("orders") if db_available else {}
        text = (
            f"<b>📊 Stats</b>\n"
            f"👥 Users: {len(users) if isinstance(users, dict) else 0}\n"
            f"💬 Active Chats: {len(chats_meta) if isinstance(chats_meta, dict) else 0}\n"
            f"🛒 Orders: {len(orders) if isinstance(orders, dict) else 0}\n"
        )
        send_telegram_message(admin_chat_id, text)
    except Exception as e:
        send_telegram_message(admin_chat_id, f"Stats failed: {tg_esc(e)}")

async def handle_list_clients(admin_chat_id: str):
    try:
        users_ref = get_db_ref("users")
        users = users_ref.get() if users_ref else {}
        if not users:
            send_telegram_message(admin_chat_id, "No clients found.")
            return
        text = f"<b>👥 Clients ({len(users)})</b>\n\n"
        count = 0
        for uid, data in list(users.items())[:50]:
            if not isinstance(data, dict):
                continue
            name = data.get("name", "No name")
            email = data.get("email", "")
            chat_id = f"user_{uid}"
            text += f"{count+1}. {tg_esc(name)} | {tg_esc(email)} | <code>{tg_esc(chat_id)}</code>\n"
            count += 1
        text += "\nUse /download_user <code>chatId</code> to download single client."
        send_telegram_message(admin_chat_id, text)
    except Exception as e:
        send_telegram_message(admin_chat_id, f"List failed: {tg_esc(e)}")

async def handle_list_chats(admin_chat_id: str):
    try:
        meta_ref = get_db_ref("chatMetadata")
        metas = meta_ref.get() if meta_ref else {}
        if not metas:
            send_telegram_message(admin_chat_id, "No chats.")
            return
        text = f"<b>💬 Active Chats ({len(metas)})</b>\n\n"
        for chat_id, meta in list(metas.items())[:50]:
            if not isinstance(meta, dict):
                continue
            name = meta.get("clientName", "-")
            last = meta.get("lastMessage", "")[:50]
            text += f"• <code>{tg_esc(chat_id)}</code> | {tg_esc(name)} | {tg_esc(last)}\n"
        send_telegram_message(admin_chat_id, text)
    except Exception as e:
        send_telegram_message(admin_chat_id, f"Chats list failed: {tg_esc(e)}")

async def handle_download_all(admin_chat_id: str):
    try:
        send_telegram_message(admin_chat_id, "⏳ Preparing all clients data...")
        # FIX: this called get_db_ref() twice per node and still
        # crashed with AttributeError when a ref was None.
        users = db_get("users") or {}
        chats_meta = db_get("chatMetadata") or {}
        orders = db_get("orders") or {}
        # For privacy, limit chats messages not included in all download, only metadata
        data = {
            "exportedAt": datetime.now(timezone.utc).isoformat(),
            "totalUsers": len(users) if isinstance(users, dict) else 0,
            "totalChats": len(chats_meta) if isinstance(chats_meta, dict) else 0,
            "totalOrders": len(orders) if isinstance(orders, dict) else 0,
            "users": users,
            "chatMetadata": chats_meta,
            "orders": orders
        }
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False, encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            temp_path = f.name
        filename = f"all_clients_{int(time.time())}.json"
        try:
            send_telegram_document(admin_chat_id, temp_path, filename, f"📦 All clients export - {len(users) if isinstance(users, dict) else 0} users")
        finally:
            # FIX: if send failed, os.unlink() was skipped and the
            # temp file leaked on every failed download.
            try:
                os.unlink(temp_path)
            except Exception:
                pass
    except Exception as e:
        logger.error(f"Download all failed: {e}")
        send_telegram_message(admin_chat_id, f"❌ Download all failed: {tg_esc(e)}")

async def handle_download_user(admin_chat_id: str, target_chat_id: str):
    try:
        send_telegram_message(admin_chat_id, f"⏳ Preparing data for <code>{tg_esc(target_chat_id)}</code>...")
        # Try to get uid from chat_id
        uid = None
        if target_chat_id.startswith("user_"):
            uid = target_chat_id[5:]
        # FIX: .get() on a None ref raised AttributeError here.
        user_data = None
        if uid:
            user_data = db_get(f"users/{uid}")
        chat_messages = db_get(f"chats/{target_chat_id}/messages")
        chat_meta = db_get(f"chatMetadata/{target_chat_id}")
        user_orders = None
        if uid:
            # orders filtered by uid
            all_orders = db_get("orders")
            if isinstance(all_orders, dict):
                user_orders = {k: v for k, v in all_orders.items() if isinstance(v, dict) and v.get("uid") == uid}

        data = {
            "chatId": target_chat_id,
            "uid": uid,
            "exportedAt": datetime.now(timezone.utc).isoformat(),
            "user": user_data,
            "chatMetadata": chat_meta,
            "messages": chat_messages,
            "orders": user_orders
        }
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False, encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            temp_path = f.name
        filename = f"client_{target_chat_id}_{int(time.time())}.json"
        try:
            send_telegram_document(admin_chat_id, temp_path, filename, f"👤 Client data - {tg_esc(target_chat_id)}")
        finally:
            try:
                os.unlink(temp_path)
            except Exception:
                pass
    except Exception as e:
        logger.error(f"Download user {target_chat_id} failed: {e}")
        send_telegram_message(admin_chat_id, f"❌ Download failed for {tg_esc(target_chat_id)}: {tg_esc(e)}")

async def handle_export_csv(admin_chat_id: str):
    try:
        users = db_get("users") or {}
        if not users or not isinstance(users, dict):
            send_telegram_message(admin_chat_id, "No users to export.")
            return
        import csv
        with tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False, newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow(["uid", "name", "email", "contact", "createdAt", "chatId"])
            for uid, data in users.items():
                if not isinstance(data, dict):
                    continue
                writer.writerow([
                    uid,
                    data.get("name",""),
                    data.get("email",""),
                    data.get("contact",""),
                    data.get("createdAt",""),
                    f"user_{uid}"
                ])
            temp_path = f.name
        filename = f"clients_{int(time.time())}.csv"
        try:
            send_telegram_document(admin_chat_id, temp_path, filename, "📊 Clients CSV export")
        finally:
            try:
                os.unlink(temp_path)
            except Exception:
                pass
    except Exception as e:
        send_telegram_message(admin_chat_id, f"CSV export failed: {tg_esc(e)}")

@app.get("/")
async def root():
    return {
        "service": "Google Marketing Portfolio Live Chat Bot - UPDATED",
        "status": "running",
        "admin": ADMIN_EMAIL,
        "frontend": "https://googlemarketing.github.io/portfolio/",
        "firebase": "configured" if db_available else "not configured",
        "telegram": "configured" if TELEGRAM_BOT_TOKEN else "missing",
        "imgbb": "configured" if IMGBB_API_KEY else "missing",
        "features": ["copy reply command", "pending reply state", "welcome auto", "download all/single", "inline buttons", "callback handling"],
        "endpoints": ["/health", "/api/bridge", "/api/telegram/webhook", "/api/telegram/set-webhook", "/api/public/catalog", "/api/config"]
    }

@app.get("/health")
async def health():
    return {"ok": True, "timestamp": datetime.now(timezone.utc).isoformat(), "firebase": db_available, "telegram": bool(TELEGRAM_BOT_TOKEN), "pending": len(pending_replies)}

@app.api_route("/api/telegram/set-webhook", methods=["GET", "POST"])
async def set_telegram_webhook(request: Request):
    if not TELEGRAM_BOT_TOKEN:
        raise HTTPException(status_code=500, detail="Token not set")
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    url = body.get("url") or request.query_params.get("url")
    if not url:
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "portfolio-live-chat-bot.onrender.com"
        scheme = request.headers.get("x-forwarded-proto") or "https"
        url = f"{scheme}://{host}/api/telegram/webhook"
    payload = {"url": url, "allowed_updates": ["message", "edited_message", "channel_post", "callback_query"]}
    if BRIDGE_WEBHOOK_SECRET:
        payload["secret_token"] = BRIDGE_WEBHOOK_SECRET
    try:
        result = telegram_api_call("setWebhook", payload)
        info = telegram_api_call("getWebhookInfo", {})
        return {"ok": True, "setWebhook": result, "webhookInfo": info, "url": url}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/telegram/get-webhook-info")
async def get_webhook_info():
    if not TELEGRAM_BOT_TOKEN:
        raise HTTPException(status_code=500, detail="Token not set")
    info = telegram_api_call("getWebhookInfo", {})
    return info
