import asyncio
import logging
import os
import re
from collections import defaultdict
from datetime import datetime

from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import FSInputFile

from address_processor import AddressProcessor
from config import Config
from database import db
from paypal_client import create_payment, verify_payment

logging.basicConfig(level=logging.INFO)

storage = MemoryStorage()
bot = Bot(token=Config.BOT_TOKEN)
dp = Dispatcher(storage=storage)

_UK_PC_RE = re.compile(r"\b([A-Z]{1,2}[0-9][A-Z0-9]?\s?[0-9][A-Z]{2})\b")


class OrderStates(StatesGroup):
    waiting_for_label = State()
    waiting_for_receipt_input = State()
    waiting_for_weight = State()


def _get_order_folder(country="UK"):
    date_str = datetime.now().strftime("%Y-%m-%d")
    folder = f"{country}_{date_str}"
    os.makedirs(folder, exist_ok=True)
    return folder


def _new_order_id(user_id):
    return f"ZAP-{datetime.now().strftime('%Y%m%d%H%M%S')}-{user_id}"


def _parse_qr_text(text_input):
    tracking_number = text_input.strip()
    postcode = None
    if "1DBarcode=" in text_input and "|" in text_input:
        qr_data = {}
        for part in text_input.split("|"):
            if "=" in part:
                k, v = part.split("=", 1)
                qr_data[k.strip()] = v.strip()
        tracking_number = qr_data.get("1DBarcode", tracking_number).strip()
        ret_details = qr_data.get("RetDetails", "").upper()
        for match in reversed(_UK_PC_RE.findall(ret_details)):
            if AddressProcessor.is_valid_uk_postcode(match):
                postcode = AddressProcessor.format_uk_postcode(match)
                break
    return tracking_number, postcode


async def _send_payment_prompt(message: types.Message, state: FSMContext, order: dict):
    amount = float(order["price"])
    order_id = order["order_id"]
    payment, approval_url = create_payment(
        amount, "GBP", f"{order['service']} for {order['carrier']} ({order_id})"
    )

    if payment and approval_url:
        order["payment_id"] = payment.id
        await state.update_data(order=order, payment_id=payment.id)
        await db.save_order(order)

        extra = ""
        if order.get("weight"):
            extra += f"• Weight: `{order['weight']}`\n"
        if order.get("tracking_number"):
            extra += f"• Tracking: `{order['tracking_number']}`\n"

        payment_text = (
            f"💳 *Payment Required*\n\n"
            f"• Order ID: `{order_id}`\n"
            f"• Service: {order['service']}\n"
            f"• Carrier: {order['carrier']}\n"
            f"{extra}"
            f"• Amount: £{order['price']}\n\n"
            f"Complete payment via PayPal, then tap *I've Paid* to receive your order."
        )
        keyboard = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [types.InlineKeyboardButton(text="💳 Pay with PayPal", url=approval_url)],
                [types.InlineKeyboardButton(text="✅ I've Paid", callback_data=f"paid_{order_id}")],
            ]
        )
        await message.answer(payment_text, reply_markup=keyboard, parse_mode="Markdown")
    else:
        await db.save_order(order)
        await message.answer(
            "❌ *PayPal payment link could not be created.*\nPlease verify PayPal credentials or contact admin.",
            parse_mode="Markdown",
        )


async def _process_confirmed_order(order: dict):
    """
    Execute label generation or receipt recording inside Country_Date folder
    ONLY after payment is verified. Returns (output_path, info_summary, error_msg).
    """
    folder = order.get("folder_name") or _get_order_folder("UK")
    os.makedirs(folder, exist_ok=True)
    order_id = order["order_id"]
    carrier = order["carrier"]
    service = order["service"]
    input_path = order.get("input_path")
    tracking = order.get("tracking_number")
    postcode = order.get("postcode")

    if service == "Receipt":
        receipt_path = os.path.join(folder, f"receipt_{order_id}.txt")
        lines = [
            f"Order ID: {order_id}",
            f"User ID: {order['user_id']}",
            f"Country: {order.get('country', 'United Kingdom')}",
            f"Carrier: {carrier}",
            f"Service: {service}",
            f"Tracking Number: {tracking or 'See uploaded label'}",
            f"Weight: {order.get('weight', 'N/A')}",
            f"Label File: {input_path or 'None'}",
            f"Amount: GBP {order['price']}",
            f"Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        ]
        with open(receipt_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        summary = (
            f"• Order ID: `{order_id}`\n"
            f"• Carrier: {carrier} | Service: Receipt\n"
            f"• Tracking: `{tracking or 'Attached file'}`\n"
            f"• Weight: `{order.get('weight', 'N/A')}`\n"
            f"• Saved: `{receipt_path}`"
        )
        return receipt_path, summary, None

    if service == "LIT":
        if carrier == "Royal Mail":
            from template_processor import RoyalMailTemplateProcessor

            out_path = os.path.join(folder, f"lit_{order_id}.jpg")
            res = RoyalMailTemplateProcessor.generate_label(tracking, None, out_path, "LIT")
        else:
            from lit_processor import LITProcessor

            out_path = os.path.join(folder, f"lit_{order_id}.png")
            res = LITProcessor.process_lit(tracking, carrier, out_path)

        if not res or not os.path.exists(out_path):
            return None, None, "LIT generation failed (template may be missing)."

        summary = (
            f"• Order ID: `{order_id}`\n"
            f"• Carrier: {carrier} | Service: LIT\n"
            f"• Tracking: `{tracking}`\n"
            f"• Saved: `{out_path}`"
        )
        return out_path, summary, None

    # FTID or RM RTS
    out_path = os.path.join(folder, f"out_{order_id}.jpg")

    # QR string input (Royal Mail only)
    if not input_path and carrier == "Royal Mail" and postcode:
        warehouse = await AddressProcessor.find_nearest_warehouse(
            postcode, "Royal Mail", exclude_postcodes=[postcode]
        )
        if not warehouse:
            return None, None, "No Clipper/GXO warehouse found."
        from template_processor import RoyalMailTemplateProcessor

        res = RoyalMailTemplateProcessor.generate_label(tracking, warehouse, out_path, service)
        if not res or not os.path.exists(out_path):
            return None, None, "Royal Mail QR template generation failed."
        summary = (
            f"• Order ID: `{order_id}`\n"
            f"• Carrier: Royal Mail | Service: {service}\n"
            f"• Tracking: `{tracking}`\n"
            f"• Warehouse: `{warehouse['name']}` ({warehouse['postcode']})\n"
            f"• Saved: `{out_path}`"
        )
        return out_path, summary, None

    if not input_path or not os.path.exists(input_path):
        return None, None, "Uploaded label file not found."

    if carrier == "Evri":
        from evri_processor import EvriProcessor

        raw_pc = postcode or EvriProcessor.extract_postcode_ocr(input_path)
        target_pc = raw_pc or "E1 6AN"
        exclude_pcs = [raw_pc] if raw_pc else None
        warehouse = await AddressProcessor.find_nearest_warehouse(
            target_pc, "Evri", exclude_postcodes=exclude_pcs
        )
        if not warehouse:
            return None, None, "No Evri warehouse found."
        res = EvriProcessor.process_evri_label(input_path, warehouse, out_path)
        if not res or not os.path.exists(out_path):
            return None, None, "Evri label processing failed."
        summary = (
            f"• Order ID: `{order_id}`\n"
            f"• Carrier: Evri | Service: {service}\n"
            f"• Detected Postcode: `{raw_pc or 'Fallback'}`\n"
            f"• Warehouse: `{warehouse['name']}` ({warehouse['postcode']})\n"
            f"• Saved: `{out_path}`"
        )
        return out_path, summary, None

    # Royal Mail file upload (FTID or RM RTS)
    from royal_mail_processor import RoyalMailProcessor

    raw_pc = postcode
    if not raw_pc:
        try:
            raw_pc, _ = RoyalMailProcessor.extract_label_info(input_path)
        except Exception:
            raw_pc = None

    target_pc = raw_pc or "B1 1AA"
    exclude_pcs = [raw_pc] if raw_pc else None
    warehouse = await AddressProcessor.find_nearest_warehouse(
        target_pc, "Royal Mail", exclude_postcodes=exclude_pcs
    )
    if not warehouse:
        return None, None, "No Clipper/GXO warehouse found."

    if service == "RM RTS":
        res = RoyalMailProcessor.process_rts_label(input_path, warehouse, out_path)
    else:
        res = RoyalMailProcessor.process_royal_mail_label(input_path, warehouse, out_path)

    if not res or not os.path.exists(out_path):
        return None, None, "Royal Mail label processing failed."

    summary = (
        f"• Order ID: `{order_id}`\n"
        f"• Carrier: Royal Mail | Service: {service}\n"
        f"• Detected Postcode: `{raw_pc or 'Fallback'}`\n"
        f"• Warehouse: `{warehouse['name']}` ({warehouse['postcode']})\n"
        f"• Saved: `{out_path}`"
    )
    return out_path, summary, None


# ============ /START ============
@dp.message(Command("start"))
async def start_command(message: types.Message, state: FSMContext):
    await state.clear()
    welcome = (
        "🚀 *Welcome to ZapLabels!*\n\n"
        "We support almost every country worldwide. Our services are designed to help you "
        "move faster and make more money. We provide high-quality UK receipts and "
        "professional label modification services.\n\n"
        "Please select your country to continue:"
    )
    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [types.InlineKeyboardButton(text="🇬🇧 United Kingdom", callback_data="country_United Kingdom")]
        ]
    )
    await message.answer(welcome, reply_markup=keyboard, parse_mode="Markdown")


# ============ COUNTRY SELECTED ============
@dp.callback_query(lambda c: c.data.startswith("country_"))
async def country_selected(callback: types.CallbackQuery):
    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [types.InlineKeyboardButton(text=f"📦 {carrier}", callback_data=f"carrier_{carrier}")]
            for carrier in Config.UK_CARRIERS
        ]
    )
    await callback.message.edit_text(
        "🇬🇧 *United Kingdom Selected*\n\nSelect your carrier:",
        reply_markup=keyboard,
        parse_mode="Markdown",
    )


# ============ CARRIER SELECTED ============
@dp.callback_query(lambda c: c.data.startswith("carrier_"))
async def carrier_selected(callback: types.CallbackQuery, state: FSMContext):
    carrier = callback.data.replace("carrier_", "", 1)
    await state.update_data(carrier=carrier)

    buttons = [
        [types.InlineKeyboardButton(text="FTID (£15)", callback_data=f"service_FTID_{carrier}")],
        [types.InlineKeyboardButton(text="LIT (£20)", callback_data=f"service_LIT_{carrier}")],
    ]
    if carrier == "Royal Mail":
        buttons.append(
            [types.InlineKeyboardButton(text="RM RTS (£20)", callback_data=f"service_RM_RTS_{carrier}")]
        )
    buttons.append(
        [types.InlineKeyboardButton(text="Receipt (£5)", callback_data=f"service_Receipt_{carrier}")]
    )
    keyboard = types.InlineKeyboardMarkup(inline_keyboard=buttons)

    await callback.message.edit_text(
        f"📦 *{carrier} Selected*\n\nSelect service:",
        reply_markup=keyboard,
        parse_mode="Markdown",
    )


# ============ SERVICE SELECTED ============
@dp.callback_query(lambda c: c.data.startswith("service_"))
async def service_selected(callback: types.CallbackQuery, state: FSMContext):
    data = callback.data.replace("service_", "", 1)
    raw_service, carrier = data.rsplit("_", 1)
    service = "RM RTS" if raw_service == "RM_RTS" else raw_service

    pricing = Config.PRICING.get("UK", {})
    service_map = {"FTID": "FTID", "LIT": "LIT", "RM RTS": "RM_RTS", "Receipt": "Receipt"}
    price = pricing.get(service_map.get(service, service), 0)

    folder_name = _get_order_folder("UK")
    order_id = _new_order_id(callback.from_user.id)

    await state.update_data(
        order={
            "order_id": order_id,
            "carrier": carrier,
            "service": service,
            "price": price,
            "amount": price,
            "country": "United Kingdom",
            "user_id": callback.from_user.id,
            "folder_name": folder_name,
            "status": "pending",
        }
    )

    if service == "LIT":
        await state.set_state(OrderStates.waiting_for_label)
        text = (
            f"✅ *Service: {service}*\n📦 *Carrier: {carrier}*\n💰 *Price: £{price}*\n\n"
            f"📝 *Please enter your Tracking Number* (or Royal Mail QR string)"
        )
    elif service == "Receipt":
        await state.set_state(OrderStates.waiting_for_receipt_input)
        text = (
            f"✅ *Service: {service}*\n📦 *Carrier: {carrier}*\n💰 *Price: £{price}*\n\n"
            f"📝 *Please enter your Tracking Number or upload your Label File (PDF / Image)*"
        )
    else:
        await state.set_state(OrderStates.waiting_for_label)
        extra = " (or paste QR string)" if carrier == "Royal Mail" else ""
        text = (
            f"✅ *Service: {service}*\n📦 *Carrier: {carrier}*\n💰 *Price: £{price}*\n\n"
            f"📎 *Please send your label file (PDF or Image){extra}*"
        )

    await callback.message.edit_text(text, parse_mode="Markdown")


# ============ TEXT / QR / WEIGHT HANDLER ============
@dp.message(lambda message: message.text and not message.text.startswith("/"))
async def handle_text(message: types.Message, state: FSMContext):
    order_data = await state.get_data()
    order = order_data.get("order")

    if not order:
        await message.answer("⚠️ Please select a service first. Use /start")
        return

    current_state = await state.get_state()
    text_input = message.text.strip()
    carrier = order.get("carrier")
    service = order.get("service")

    # 1. Receipt weight step
    if current_state == OrderStates.waiting_for_weight.state:
        order["weight"] = text_input
        await state.set_state(None)
        await _send_payment_prompt(message, state, order)
        return

    # 2. Receipt tracking input step -> ask for weight
    if service == "Receipt":
        tracking_number, _ = _parse_qr_text(text_input)
        order["tracking_number"] = tracking_number
        await state.update_data(order=order)
        await state.set_state(OrderStates.waiting_for_weight)
        await message.answer("⚖️ *Please enter the parcel weight* (e.g. `1.5 kg` or `500g`):", parse_mode="Markdown")
        return

    tracking_number, postcode = _parse_qr_text(text_input)
    order["tracking_number"] = tracking_number
    order["postcode"] = postcode

    if service == "LIT":
        await state.set_state(None)
        await _send_payment_prompt(message, state, order)
        return

    if service in ("FTID", "RM RTS"):
        if carrier != "Royal Mail":
            await message.answer("⚠️ *Please upload your Evri label file (PDF or Image), not text.*", parse_mode="Markdown")
            return
        if not postcode:
            await message.answer("⚠️ *QR String missing valid UK delivery postcode.*", parse_mode="Markdown")
            return
        await state.set_state(None)
        await _send_payment_prompt(message, state, order)
        return

    await message.answer("⚠️ Please send a label file (PDF or Image), not text.")


# ============ FILE UPLOAD HANDLER ============
@dp.message(lambda message: message.document or message.photo)
async def handle_file(message: types.Message, state: FSMContext):
    order_data = await state.get_data()
    order = order_data.get("order")

    if not order:
        await message.answer("⚠️ Please select a service first. Use /start")
        return

    folder = order.get("folder_name") or _get_order_folder("UK")
    os.makedirs(folder, exist_ok=True)
    order_id = order["order_id"]

    if message.document:
        file = message.document
        safe_name = os.path.basename(file.file_name or "label.pdf")
        file_path = os.path.join(folder, f"input_{order_id}_{safe_name}")
    else:
        file = message.photo[-1]
        file_path = os.path.join(folder, f"input_{order_id}.jpg")

    await bot.download(file, file_path)
    order["input_path"] = file_path
    order["file_path"] = file_path

    service = order.get("service", "FTID")
    if service == "Receipt":
        await state.update_data(order=order)
        await state.set_state(OrderStates.waiting_for_weight)
        await message.answer(
            "✅ *Label received!*\n\n⚖️ *Please enter the parcel weight* (e.g. `1.5 kg` or `500g`):",
            parse_mode="Markdown",
        )
        return

    await state.set_state(None)
    await _send_payment_prompt(message, state, order)


# ============ PAYMENT CONFIRMATION ============
@dp.callback_query(lambda c: c.data.startswith("paid_"))
async def payment_confirmed(callback: types.CallbackQuery, state: FSMContext):
    order_data = await state.get_data()
    order = order_data.get("order")
    payment_id = order_data.get("payment_id")

    if not order:
        await callback.answer("⚠️ Session expired. Please start a new order with /start.", show_alert=True)
        return

    if order.get("status") == "completed":
        await callback.answer("✅ This order has already been delivered.", show_alert=True)
        return

    is_paid, detail = verify_payment(payment_id)
    if not is_paid:
        await callback.answer(
            f"⏳ Payment not confirmed yet ({detail}). Please complete PayPal payment first, then tap I've Paid.",
            show_alert=True,
        )
        return

    await callback.message.edit_text(
        f"✅ *Payment Verified!*\n\n⏳ Generating your {order['service']} for {order['carrier']}...",
        parse_mode="Markdown",
    )

    out_path, summary, err = await _process_confirmed_order(order)
    if err or not out_path:
        await callback.message.answer(f"⚠️ *Order processing failed:* {err}", parse_mode="Markdown")
        return

    order["status"] = "completed"
    order["file_path"] = out_path
    await state.update_data(order=order)
    await db.update_order_status(order["order_id"], "completed", file_path=out_path, payment_id=payment_id)

    # Deliver finished result to User
    if order["service"] == "Receipt":
        await callback.message.answer(
            f"✅ *Receipt Order Confirmed!*\n{summary}",
            parse_mode="Markdown",
        )
    else:
        await callback.message.answer(
            f"✅ *{order['carrier']} {order['service']} Ready!*\n{summary}",
            parse_mode="Markdown",
        )
        await callback.message.answer_document(
            FSInputFile(out_path),
            caption=f"📦 Your {order['carrier']} {order['service']} label",
        )

    # Forward copy & folder details to Admin
    try:
        admin_caption = (
            f"📥 *New Paid Order Completed*\n"
            f"• User ID: `{order['user_id']}`\n"
            f"• Folder: `{order['folder_name']}`\n"
            f"{summary}"
        )
        if os.path.exists(out_path):
            await bot.send_document(
                Config.ADMIN_ID,
                FSInputFile(out_path),
                caption=admin_caption,
                parse_mode="Markdown",
            )
        if order["service"] == "Receipt" and order.get("input_path") and os.path.exists(order["input_path"]):
            await bot.send_document(
                Config.ADMIN_ID,
                FSInputFile(order["input_path"]),
                caption=f"📎 Uploaded Receipt Label for `{order['order_id']}`",
                parse_mode="Markdown",
            )
    except Exception as e:
        logging.warning(f"Admin notification failed: {e}")


# ============ ADMIN PANEL ============
@dp.message(Command("admin"))
async def admin_panel(message: types.Message):
    if message.from_user.id != Config.ADMIN_ID:
        await message.answer("⚠️ Unauthorized access.")
        return

    try:
        orders = await db.get_orders(30)
        if not orders:
            await message.answer("📭 No orders found.")
            return

        grouped = defaultdict(list)
        for rec in orders:
            o = dict(rec)
            created = o.get("created_at")
            date_part = created.strftime("%Y-%m-%d") if created else "unknown"
            folder = o.get("folder_name") or f"UK_{date_part}"
            grouped[folder].append(o)

        lines = ["📊 *Admin Orders (Grouped by Country_Date):*\n"]
        for folder in sorted(grouped.keys(), reverse=True):
            lines.append(f"📁 `{folder}`")
            for o in grouped[folder]:
                weight_txt = f" | wt: `{o['weight']}`" if o.get("weight") else ""
                file_txt = f" | `{o['file_path']}`" if o.get("file_path") else ""
                lines.append(
                    f"  • `{o['order_id']}` | {o['carrier']} {o['service']}{weight_txt} | £{o['amount']} | *{o['status']}*{file_txt}"
                )
            lines.append("")

        text = "\n".join(lines)
        if len(text) > 3900:
            text = text[:3900] + "\n..."
        await message.answer(text, parse_mode="Markdown")
    except Exception as e:
        await message.answer(f"⚠️ Error: {str(e)}")


# ============ MAIN ============
async def main():
    os.makedirs("downloads", exist_ok=True)
    await db.connect()
    print("✅ Database connected!")
    print(f"👉 Bot: @{Config.BOT_TOKEN.split(':')[0]}")

    retry_delay = 5
    max_delay = 60
    attempt = 0

    while True:
        try:
            attempt += 1
            print(f"🔄 Starting polling (attempt #{attempt})...")
            await dp.start_polling(bot)
            break
        except Exception as e:
            err = str(e)
            if any(
                x in err
                for x in [
                    "ClientConnectorError",
                    "TelegramNetworkError",
                    "WinError",
                    "semaphore",
                    "timeout",
                    "ServerDisconnectedError",
                ]
            ):
                print(f"⚠️ Network error: {e}")
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, max_delay)
            else:
                print(f"❌ Fatal error: {e}")
                raise


if __name__ == "__main__":
    asyncio.run(main())
