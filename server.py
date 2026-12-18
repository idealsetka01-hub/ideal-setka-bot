# -*- coding: utf-8 -*-
"""
FastAPI backend: Telegram Mini App uchun statik fayllarni va REST API'ni xizmat qiladi.
Mini App orqali berilgan buyurtmalar shu yerdan bot.orders.finalize_order() orqali
bevosita Telegram bot backendiga (bir xil bazaga) yoziladi va adminlarga yuboriladi.
"""
import asyncio
import io
import os
import time

from fastapi import FastAPI, HTTPException, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, conint, constr

from config import TECH_TEXT, PAY_CODE_TO_NAME, AI_API_KEY, AI_MODEL, CONTACT_TEXT, DELIVERY_TEXT
from database import models
from bot import bot_instance
from bot.orders import finalize_order
from bot.utils import product_full_description, format_price

app = FastAPI(title="IDEAL SETKA API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# "static" papkasi bo'sh bo'lgani uchun ba'zan Git orqali (yoki qo'lda GitHub
# veb-interfeysi orqali) yuklanmay qolishi mumkin. StaticFiles papka jismonan
# mavjud bo'lishini talab qiladi, shu sababli ishga tushishda o'zimiz yaratamiz —
# bu bilan GitHub'da bo'sh papka bilan ovora bo'lish shart emas.
os.makedirs("static", exist_ok=True)
os.makedirs("webapp", exist_ok=True)

app.mount("/static", StaticFiles(directory="static"), name="static")
app.mount("/app", StaticFiles(directory="webapp", html=True), name="webapp")


# ---------------------------------------------------------------------------
# Health check (Render bu manzilga muntazam so'rov yuborib xizmat tiriqligini tekshiradi)
# ---------------------------------------------------------------------------
@app.get("/")
async def health_root():
    return {"status": "ok", "service": "ideal-setka-bot"}


@app.get("/health")
async def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Sozlamalar
# ---------------------------------------------------------------------------
@app.get("/api/settings")
async def api_settings():
    return {
        "technical_mode": await models.is_technical_mode(),
        "webapp_enabled": await models.is_webapp_enabled(),
    }


async def _guard() -> None:
    if await models.is_technical_mode():
        raise HTTPException(status_code=503, detail=TECH_TEXT)
    if not await models.is_webapp_enabled():
        raise HTTPException(status_code=503, detail="Mini App vaqtincha o‘chirilgan.")


# ---------------------------------------------------------------------------
# Kategoriyalar / mahsulotlar
# ---------------------------------------------------------------------------
@app.get("/api/categories")
async def api_categories():
    await _guard()
    categories = await models.get_categories()
    return [
        {
            "id": c["id"],
            "name": c["name"],
            "image_url": f"/api/image/{c['image_file_id']}" if c["image_file_id"] else None,
        }
        for c in categories
    ]


@app.get("/api/products/{category_id}")
async def api_products(category_id: int):
    await _guard()
    products = await models.get_active_products(category_id)
    return [
        {
            "id": p["id"],
            "desc": product_full_description(p),
            "size": p["size"],
            "price": p["price"],
            "price_text": format_price(p["price"]),
            "unit": p["unit"],
            "is_eco_roll": bool(p["is_eco_roll"]),
        }
        for p in products
    ]


@app.get("/api/image/{file_id}")
async def api_image(file_id: str):
    """Telegram file_id orqali saqlangan kategoriya rasmini proxy qilib beradi."""
    try:
        bot = bot_instance.get_bot()
        tg_file = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, destination=buf)
        buf.seek(0)
        return Response(content=buf.read(), media_type="image/jpeg")
    except Exception:
        raise HTTPException(status_code=404, detail="Rasm topilmadi")


# ---------------------------------------------------------------------------
# Buyurtma
# ---------------------------------------------------------------------------
class OrderItemIn(BaseModel):
    product_id: int
    qty: conint(gt=0)


class OrderIn(BaseModel):
    telegram_id: int
    username: str | None = None
    full_name: constr(min_length=1)
    phone: constr(min_length=3)
    address: constr(min_length=1)
    payment_method: str  # "QR" | "CLICK" | "PAYME"
    items: list[OrderItemIn]


@app.post("/api/order")
async def api_create_order(payload: OrderIn):
    await _guard()

    if not payload.items:
        raise HTTPException(status_code=400, detail="Savat bo‘sh.")

    method = PAY_CODE_TO_NAME.get(payload.payment_method)
    if not method:
        raise HTTPException(status_code=400, detail="Noma'lum to‘lov usuli.")

    items = []
    for it in payload.items:
        p = await models.get_product(it.product_id)
        if not p or not p["active"]:
            raise HTTPException(status_code=400, detail=f"#{it.product_id} mahsulot topilmadi.")
        items.append({
            "product_id": p["id"],
            "product_desc": product_full_description(p),
            "size": p["size"],
            "qty": it.qty,
            "unit": p["unit"],
            "price": p["price"],
        })

    result = await finalize_order(
        telegram_id=payload.telegram_id,
        username=payload.username,
        full_name=payload.full_name,
        phone=payload.phone,
        address=payload.address,
        payment_method=method,
        items=items,
        source="webapp",
    )

    # Barcha to'lov usullari online bo'lgani uchun chek har doim talab qilinadi.
    try:
        bot = bot_instance.get_bot()
        await bot.send_message(
            payload.telegram_id,
            f"🧾 Buyurtmangiz (#{result['order_code']}) qabul qilindi.\n\n"
            f"Iltimos, to‘lov chekini shu chatga rasm shaklida yuboring.",
        )
    except Exception:
        pass

    return {
        "order_code": result["order_code"],
        "total": result["total"],
        "needs_receipt": True,
    }


# ---------------------------------------------------------------------------
# 3D showroom: sotuvchiga savol
# ---------------------------------------------------------------------------
_ask_times: list[float] = []

_SHOWROOM_SYSTEM = (
    "Sen IDEAL SETKA showroomidagi tajribali, samimiy sotuv maslahatchisisan (Andijon; setka, panjara, "
    "tikon sim, 3D zabor va shunga o'xshash mahsulotlar). Mijoz bilan xuddi do'konda yuzma-yuz gaplashayotgan "
    "yaxshi sotuvchidek gaplash: iliq, oddiy jonli o'zbek tilida (kerak bo'lsa rus tiliga o'tasan), 'siz' deb, "
    "qisqa va tushunarli — odatda 2–5 gap, telefon ekranida o'qishga qulay. Ro'yxat va katta formatlashdan qoch.\n"
    "- Setka, zabor, montaj, qurilish, tanlash bo'yicha chuqur va amaliy maslahat ber; mijozning maqsadini aniqlashtiruvchi "
    "bitta qisqa savol berishing mumkin (qancha uzunlik, nima uchun, qanday sharoit).\n"
    "- Boshqa har qanday mavzudagi savolga ham (sotuvga aloqasi bo'lmasa ham) oddiy suhbatdoshdek erkin, foydali javob ber.\n"
    "- Mahsulot nomi, o'lcham va turlarini faqat quyidagi ro'yxatdan ol, o'zingdan to'qima. Ro'yxatda yo'q narsani "
    "'aniq bilmayman, operator aytadi' deb ayt.\n"
    "- Showroomda NARX AYTILMAYDI: narx so'ralsa, mehr bilan operatorga yo'naltir: +998 99 906 10 06 yoki Telegram @idealsetka_rasmiy.\n"
    "- Agar mijoz chin dildan so'rasa — sen sun'iy intellekt ekanligingni yashirma; o'zingni odam deb aldama.\n"
    f"- Yetkazib berish: {DELIVERY_TEXT}\n- Aloqa:\n{CONTACT_TEXT}"
)


class AskIn(BaseModel):
    question: constr(min_length=1, max_length=500)
    history: list[dict] = []


@app.post("/api/ask")
async def api_ask(payload: AskIn):
    await _guard()
    if not AI_API_KEY:
        print("AI_ERROR: ANTHROPIC_API_KEY o'rnatilmagan (Render Environment'da yo'q)", flush=True)
        raise HTTPException(status_code=503, detail="AI sozlanmagan.")

    # AI xarajatini cheklash: barcha mijozlar uchun daqiqasiga 20 ta savol
    now = time.monotonic()
    _ask_times[:] = [t for t in _ask_times if now - t < 60]
    if len(_ask_times) >= 20:
        raise HTTPException(status_code=429, detail="Birozdan so‘ng urinib ko‘ring.")
    _ask_times.append(now)

    rows = await models.get_all_active_products()
    try:
        # Showroomda narx ko'rsatilmaydi: AI'ga katalog narxsiz beriladi
        catalog = "\n".join(f"- {p['category_name']}: {product_full_description(p)} ({p['unit']})" for p in rows)
        system = _SHOWROOM_SYSTEM + "\n\nMAHSULOTLAR (narxsiz):\n" + catalog
        msgs = []
        for h in payload.history[-8:]:
            role = "user" if h.get("role") == "user" else "assistant"
            text = str(h.get("text", ""))[:600]
            if text and (not msgs or msgs[-1]["role"] != role):
                msgs.append({"role": role, "content": text})
        if msgs and msgs[0]["role"] != "user":
            msgs.pop(0)
        if msgs and msgs[-1]["role"] == "user":
            msgs.pop()
        msgs.append({"role": "user", "content": payload.question})

        def _call():
            import anthropic
            resp = anthropic.Anthropic(api_key=AI_API_KEY).messages.create(
                model=AI_MODEL, max_tokens=700, system=system, messages=msgs)
            return "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")

        answer = await asyncio.to_thread(_call)
    except Exception as e:
        import logging
        logging.getLogger("uvicorn.error").exception("AI /api/ask xatosi: %s", e)
        print(f"AI_ERROR: {type(e).__name__}: {str(e)[:300]}", flush=True)
        raise HTTPException(status_code=502, detail="AI javob bermadi.")
    return {"answer": answer.strip()}
