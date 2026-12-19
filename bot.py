"""Telegram-магазин. Запуск из виртуального окружения: python bot.py."""

import asyncio
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from dotenv import load_dotenv

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent
DB = ROOT / "shop.db"
load_dotenv(ROOT / ".env", interpolate=False)
ADMIN = os.getenv("ADMIN_ID", "").strip()
MANAGER = os.getenv("MANAGER_USERNAME", "").strip().lstrip("@")
PAYMENT = os.getenv("PAYMENT_DETAILS", "").strip()
SHOP = os.getenv("SHOP_NAME", "").strip() or "Мой магазин"
PENDING = "pending_payment"
STATUS = {PENDING: "⏳ Ожидает оплаты", "paid": "✅ Оплачен", "cancelled": "❌ Отменён"}
PAGE = 6
dp = Dispatcher(events_isolation=SimpleEventIsolation())
dp.message.filter(F.chat.type == "private")
dp.callback_query.filter(F.message.chat.type == "private")


# SQLite
@asynccontextmanager
async def database(write=False):
    async with aiosqlite.connect(DB, timeout=10) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys=ON")
        if write:
            await db.execute("BEGIN IMMEDIATE")
        try:
            yield db
            await db.commit()
        except BaseException:
            await db.rollback()
            raise


async def init_db():
    async with database() as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY, username TEXT, name TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS products(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
            price INTEGER NOT NULL CHECK(price>0), photo TEXT, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS cart_items(
            user_id INTEGER REFERENCES users, product_id INTEGER REFERENCES products,
            qty INTEGER NOT NULL CHECK(qty>0), PRIMARY KEY(user_id,product_id));
        CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users,
            fio TEXT NOT NULL, phone TEXT NOT NULL, city TEXT NOT NULL,
            total INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending_payment'
            CHECK(status IN ('pending_payment','paid','cancelled')),
            created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE UNIQUE INDEX IF NOT EXISTS one_pending ON orders(user_id)
            WHERE status='pending_payment';
        CREATE TABLE IF NOT EXISTS order_items(
            order_id INTEGER REFERENCES orders, product_id INTEGER REFERENCES products,
            name TEXT NOT NULL, price INTEGER NOT NULL, qty INTEGER NOT NULL,
            PRIMARY KEY(order_id,product_id));
        """)


async def one(db, sql, *params):
    async with db.execute(sql, params) as cursor:
        return await cursor.fetchone()


async def remember(db, user):
    await db.execute(
        """INSERT INTO users VALUES(?,?,?) ON CONFLICT(id)
        DO UPDATE SET username=excluded.username,name=excluded.name""",
        (user.id, user.username, user.full_name),
    )


async def pending(db, uid):
    return await one(db, "SELECT id FROM orders WHERE user_id=? AND status=?", uid, PENDING)


async def basket(db, uid):
    rows = await db.execute_fetchall(
        """SELECT p.id,p.name,p.price,p.active,c.qty
        FROM cart_items c JOIN products p ON p.id=c.product_id
        WHERE c.user_id=? ORDER BY p.id""",
        (uid,),
    )
    return [dict(r) for r in rows]


def total(items):
    return sum(i["price"] * i["qty"] for i in items)


async def change_cart(user, action, pid):
    async with database(True) as db:
        if await pending(db, user.id):
            return "Корзина заблокирована до решения менеджера."
        await remember(db, user)
        keys = (user.id, pid)
        if action == "clear":
            await db.execute("DELETE FROM cart_items WHERE user_id=?", (user.id,))
        elif action in ("add", "plus"):
            if not await one(db, "SELECT id FROM products WHERE id=? AND active=1", pid):
                return "Товар снят с продажи."
            if action == "add":
                await db.execute(
                    """INSERT INTO cart_items VALUES(?,?,1)
                    ON CONFLICT(user_id,product_id) DO UPDATE SET qty=qty+1""",
                    keys,
                )
            else:
                await db.execute(
                    "UPDATE cart_items SET qty=qty+1 WHERE user_id=? AND product_id=?", keys
                )
        else:
            row = await one(db, "SELECT qty FROM cart_items WHERE user_id=? AND product_id=?", *keys)
            if row and (action == "remove" or row["qty"] == 1):
                await db.execute("DELETE FROM cart_items WHERE user_id=? AND product_id=?", keys)
            elif row:
                await db.execute(
                    "UPDATE cart_items SET qty=qty-1 WHERE user_id=? AND product_id=?", keys
                )


async def place(user, data):
    async with database(True) as db:
        items = await basket(db, user.id)
        if (
            await pending(db, user.id)
            or not items
            or items != data["items"]
            or any(not i["active"] for i in items)
        ):
            return None
        await remember(db, user)
        cur = await db.execute(
            """INSERT INTO orders(user_id,fio,phone,city,total)
            VALUES(?,?,?,?,?)""",
            (user.id, data["fio"], data["phone"], data["city"], total(items)),
        )
        oid = cur.lastrowid
        await db.executemany(
            "INSERT INTO order_items VALUES(?,?,?,?,?)",
            [(oid, i["id"], i["name"], i["price"], i["qty"]) for i in items],
        )
        return oid


async def resolve(oid, status):
    async with database(True) as db:
        order = await one(db, "SELECT user_id FROM orders WHERE id=? AND status=?", oid, PENDING)
        if not order:
            return None
        await db.execute("UPDATE orders SET status=? WHERE id=?", (status, oid))
        if status == "paid":
            await db.execute("DELETE FROM cart_items WHERE user_id=?", (order["user_id"],))
        return order["user_id"]


# Представление
def money(value):
    rub, kop = divmod(value, 100)
    return f"{rub:,}".replace(",", " ") + (f",{kop:02}" if kop else "") + " ₽"


def keyboard(*rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t, **({"url": c} if c.startswith("https://") else {"callback_data": c})
                )
                for t, c in row
            ]
            for row in rows
            if row
        ]
    )


HOME = [("🏠 Главное меню", "home")]
CONTACT = [("📞 Связаться с менеджером", f"https://t.me/{MANAGER}")]
PANEL = [("⚙️ Управление магазином", "admin")]
CANCEL = "Отменить ввод"


def menu(uid):
    return keyboard(
        [("📦 Каталог товаров", "catalog:0")],
        [("🛒 Корзина", "cart:0")],
        [("📋 Мой заказ", "mine")],
        CONTACT,
        PANEL if str(uid) == ADMIN else [],
    )


async def panel(m):
    await m.answer(
        "⚙️ Управление магазином",
        reply_markup=keyboard(
            [("➕ Добавить товар", "new")],
            [("📦 Управление товарами", "products:0")],
            [("⏳ Ожидают оплаты", "waiting:0")],
            [("📋 Все заказы", "orders:0")],
            HOME,
        ),
    )


def nav(prefix, page, more):
    row = []
    if page:
        row.append(("← Назад", f"{prefix}:{page - 1}"))
    if more:
        row.append(("Далее →", f"{prefix}:{page + 1}"))
    return row


async def listing(m, kind, page):
    orders = kind in ("orders", "waiting")
    sql = {
        "orders": "SELECT * FROM orders",
        "waiting": "SELECT * FROM orders WHERE status='pending_payment'",
        "catalog": "SELECT * FROM products WHERE active=1",
        "products": "SELECT * FROM products",
    }[kind]
    async with database() as db:
        rows = await db.execute_fetchall(
            sql + " ORDER BY id DESC LIMIT ? OFFSET ?", (PAGE + 1, PAGE * page)
        )
    buttons = []
    for r in rows[:PAGE]:
        if orders:
            label = f"№{r['id']} · {money(r['total'])} · {STATUS[r['status']]}"
            code = f"order:{r['id']}"
        else:
            label = ("" if r["active"] else "🙈 ") + f"{r['name']} · {money(r['price'])}"
            code = f"{'product' if kind == 'catalog' else 'manage'}:{r['id']}:{page}"
        buttons.append([(label, code)])
    title = {
        "orders": "Все заказы",
        "waiting": "Ожидают оплаты",
        "catalog": "Каталог",
        "products": "Товары",
    }[kind]
    await m.answer(
        title + (f" · стр. {page + 1}" if rows else " · список пуст"),
        reply_markup=keyboard(
            *buttons, nav(kind, page, len(rows) > PAGE), HOME if kind == "catalog" else PANEL
        ),
    )


async def card(m, item, markup, title=""):
    text = f"{title}{item['name']}\n\n{item['description']}\n\n💰 {money(item['price'])}"
    if item["photo"]:
        await m.answer_photo(item["photo"], caption=text, reply_markup=markup)
    else:
        await m.answer(text, reply_markup=markup)


def line(i):
    return f"{i['name']} · {money(i['price'])} × {i['qty']} = {money(i['price'] * i['qty'])}"


async def cart(m, uid, page=0, edit=False):
    async with database() as db:
        locked = await pending(db, uid)
        items = await basket(db, uid)
    if locked:
        return await show_order(m.bot, uid, locked["id"])
    page = min(page, max(0, (len(items) - 1) // PAGE))
    rows = []
    text = ["🛒 Ваша корзина" if items else "🛒 Корзина пуста"]
    for n, i in enumerate(items[page * PAGE : (page + 1) * PAGE], 1):
        text.append(f"{n}. {line(i)}" + ("" if i["active"] else " · недоступен"))
        suffix = f":{i['id']}:{page}"
        rows.append(
            [
                (f"№{n}  −", "minus" + suffix),
                (str(i["qty"]), "noop"),
                ("＋", "plus" + suffix),
                ("🗑", "remove" + suffix),
            ]
        )
    if items:
        text.append("Итого по всей корзине — " + money(total(items)))
        rows.append(nav("cart", page, len(items) > (page + 1) * PAGE))
        if all(i["active"] for i in items):
            rows.append([("✅ Оформить заказ", "checkout")])
        else:
            text.append("Удалите недоступные товары для оформления.")
        rows.append([("Очистить корзину", "clear")])
    markup = keyboard(*rows, [("📦 В каталог", "catalog:0")], HOME)
    if edit and m.text:
        try:
            return await m.edit_text("\n\n".join(text), reply_markup=markup)
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc):
                return
    await m.answer("\n\n".join(text), reply_markup=markup)


async def summary(bot, chat, heading, items, tail, markup):
    text = heading + "\n\nСостав заказа"
    for part in [line(i) for i in items] + [tail]:
        if len(text) + len(part) > 3800:
            await bot.send_message(chat, text)
            text = "Продолжение"
        text += "\n" + part
    await bot.send_message(chat, text, reply_markup=markup)


async def show_order(bot, chat, oid, admin=False, fresh=False):
    async with database() as db:
        o = await one(
            db,
            """SELECT o.*,u.username FROM orders o JOIN users u ON o.user_id=u.id
            WHERE o.id=?""",
            oid,
        )
        if not o or (not admin and chat != o["user_id"]):
            return await bot.send_message(chat, "Заказ не найден.")
        items = await db.execute_fetchall(
            "SELECT * FROM order_items WHERE order_id=? ORDER BY product_id", (oid,)
        )
    heading = ("🔔 Новый заказ" if fresh else "Заказ") + f" №{oid} · {STATUS[o['status']]}"
    tail = "\n💰 Итого — " + money(o["total"])
    rows = []
    if admin:
        contact = "@" + o["username"] if o["username"] else f"ID {o['user_id']}"
        heading += f"\n{o['created_at']} UTC\n👤 {o['fio']}\n📱 {o['phone']}\n🏙 {o['city']}\n{contact}"
        if o["status"] == PENDING:
            rows = [
                [("✅ Подтвердить оплату", f"askpaid:{oid}")],
                [("❌ Отменить заказ", f"askcancel:{oid}")],
            ]
        rows.append(PANEL)
    else:
        if o["status"] == PENDING:
            tail += f"\n\nРеквизиты для оплаты\n{PAYMENT}\n\nПосле оплаты дождитесь подтверждения менеджера. Корзина заблокирована."
            rows.append([("📋 Мой заказ", "mine")])
        rows.extend([CONTACT, HOME])
    await summary(bot, chat, heading, items, tail, keyboard(*rows))


# Пошаговый ввод
class Form(StatesGroup):
    fio = State()
    phone = State()
    city = State()
    review = State()
    product = State()
    preview = State()


FIELDS = {
    "name": "Название товара (до 70 символов)",
    "description": "Описание (до 800 символов)",
    "price": "Цена в рублях, например 1299,90",
    "photo": "Пришлите фото или нажмите «Без фото» для удаления фотографии.",
}


async def prompt(m, text, phone=False, photo=False):
    rows = [[KeyboardButton(text=CANCEL)]]
    if phone:
        rows.insert(0, [KeyboardButton(text="Отправить свой номер", request_contact=True)])
    if photo:
        rows.insert(0, [KeyboardButton(text="Без фото")])
    await m.answer(text, reply_markup=ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True))


async def reset(m, state):
    if await state.get_state():
        await state.clear()
        await m.answer("Ввод завершён.", reply_markup=ReplyKeyboardRemove())


@dp.message(Command("start", "menu", "cancel", "admin"))
@dp.message(F.text == CANCEL)
async def start(m: Message, state: FSMContext):
    await reset(m, state)
    async with database(True) as db:
        await remember(db, m.from_user)
    if m.text == "/admin" and str(m.chat.id) == ADMIN:
        return await panel(m)
    await m.answer(f"Добро пожаловать в магазин «{SHOP}»!", reply_markup=menu(m.chat.id))


@dp.message(Form.fio)
async def fio(m: Message, state: FSMContext):
    value = " ".join((m.text or "").split())
    if not 2 <= len(value) <= 120 or not any(c.isalpha() for c in value):
        return await m.answer("Введите ФИО текстом, до 120 символов.")
    await state.update_data(fio=value)
    await state.set_state(Form.phone)
    await prompt(m, "Укажите телефон или отправьте контакт.", phone=True)


@dp.message(Form.phone)
async def phone(m: Message, state: FSMContext):
    value = m.contact.phone_number if m.contact else (m.text or "")
    value = re.sub(r"[\s()\-]", "", value)
    if not re.fullmatch(r"\+?[0-9]{7,15}", value):
        return await m.answer("Проверьте номер телефона. Нужно от 7 до 15 цифр.")
    await state.update_data(phone=value)
    await state.set_state(Form.city)
    await prompt(m, "Введите город.")


@dp.message(Form.city)
async def city(m: Message, state: FSMContext):
    value = " ".join((m.text or "").split())
    if not 1 <= len(value) <= 100 or not any(c.isalpha() for c in value):
        return await m.answer("Введите название города, до 100 символов.")
    async with database() as db:
        items = await basket(db, m.chat.id)
    await m.answer("Проверьте данные заказа.", reply_markup=ReplyKeyboardRemove())
    if not items or any(not i["active"] for i in items):
        await state.clear()
        return await cart(m, m.chat.id)
    token = secrets.token_hex(6)
    data = await state.update_data(city=value, items=items, token=token)
    await state.set_state(Form.review)
    await summary(
        m.bot,
        m.chat.id,
        f"{data['fio']}\n{data['phone']}\n{value}",
        items,
        f"\nИтого — {money(total(items))}\nСпособ и стоимость доставки согласуйте с менеджером.",
        keyboard([("✅ Подтвердить заказ", "place:" + token)], [("Отмена", "home")]),
    )


@dp.message(Form.product)
async def product_input(m: Message, state: FSMContext):
    if str(m.chat.id) != ADMIN:
        return await state.clear()
    data = await state.get_data()
    fields = data["fields"].copy()
    key = fields.pop(0)
    value = (m.text or "").strip()
    if key == "price":
        if not re.fullmatch(r"[0-9]{1,9}([.,][0-9]{1,2})?", value):
            return await m.answer("Укажите цену от 0,01 до 999999999,99 ₽.")
        rub, _, kop = value.replace(",", ".").partition(".")
        value = int(rub) * 100 + int(kop.ljust(2, "0"))
        if not value:
            return await m.answer("Цена должна быть больше нуля.")
    elif key == "photo":
        if not m.photo and value != "Без фото":
            return await m.answer(FIELDS[key])
        value = m.photo[-1].file_id if m.photo else None
    elif not value or len(value) > (70 if key == "name" else 800):
        return await m.answer(FIELDS[key])
    item = {**data["item"], key: value}
    await state.update_data(item=item, fields=fields)
    if fields:
        return await prompt(m, FIELDS[fields[0]], photo=fields[0] == "photo")
    token = secrets.token_hex(6)
    await state.update_data(token=token)
    await state.set_state(Form.preview)
    await m.answer("Проверьте карточку товара.", reply_markup=ReplyKeyboardRemove())
    await card(m, item, keyboard([("💾 Сохранить", "save:" + token)], [("Отмена", "admin")]))


@dp.message()
async def fallback(m: Message, state: FSMContext):
    if await state.get_state():
        await m.answer("Используйте кнопки под сообщением или /cancel для отмены.")
    else:
        await m.answer("Выберите действие.", reply_markup=menu(m.chat.id))


async def notify_manager(bot, oid):
    try:
        await show_order(bot, int(ADMIN), oid, admin=True, fresh=True)
    except TelegramAPIError:
        logger.warning("Не удалось уведомить менеджера о заказе %s", oid)


async def decision(m, action, oid):
    paid = action in ("askpaid", "paid")
    if action.startswith("ask"):
        async with database() as db:
            order = await one(db, "SELECT * FROM orders WHERE id=? AND status=?", oid, PENDING)
        if not order:
            return await m.answer("Заказ уже обработан или не найден.")
        question = "Подтвердить получение оплаты" if paid else "Отменить заказ"
        code = "paid" if paid else "cancelled"
        return await m.answer(
            f"{question} №{oid} на сумму {money(order['total'])}?",
            reply_markup=keyboard([("Да", f"{code}:{oid}"), ("Нет", f"order:{oid}")]),
        )
    uid = await resolve(oid, action)
    if not uid:
        return await m.answer("Заказ уже обработан или не найден.")
    message = (
        f"✅ Оплата подтверждена!\nВаш заказ №{oid} успешно оформлен. Спасибо за покупку!"
        if paid
        else f"Заказ №{oid} отменён менеджером. Корзина сохранена и доступна для изменений."
    )
    try:
        await m.bot.send_message(uid, message, reply_markup=menu(uid))
    except TelegramAPIError:
        await m.answer("Статус изменён, но уведомление покупателю не доставлено.")
    await show_order(m.bot, m.chat.id, oid, admin=True)


async def admin_action(m, state, action, args):
    if action == "admin":
        return await panel(m)
    if action in ("orders", "waiting", "products"):
        return await listing(m, action, int(args[0]))
    if action == "save":
        item = (await state.get_data())["item"]
        values = (item["name"], item["description"], item["price"], item["photo"])
        async with database(True) as db:
            if "id" in item:
                await db.execute(
                    "UPDATE products SET name=?,description=?,price=?,photo=? WHERE id=?",
                    (*values, item["id"]),
                )
            else:
                await db.execute(
                    "INSERT INTO products(name,description,price,photo) VALUES(?,?,?,?)", values
                )
        await state.clear()
        return await m.answer("Товар сохранён.", reply_markup=keyboard(PANEL))
    if action == "new":
        await state.set_state(Form.product)
        await state.update_data(fields=list(FIELDS), item={})
        return await prompt(m, FIELDS["name"])
    ident = int(args[0])
    if action == "order":
        return await show_order(m.bot, m.chat.id, ident, admin=True)
    if action in ("askpaid", "askcancel", "paid", "cancelled"):
        return await decision(m, action, ident)
    async with database(True) as db:
        if action in ("hide", "show"):
            await db.execute("UPDATE products SET active=? WHERE id=?", (action == "show", ident))
        item = await one(db, "SELECT * FROM products WHERE id=?", ident)
    if not item:
        return await m.answer("Товар не найден.")
    if action == "edit":
        key = args[1]
        await state.set_state(Form.product)
        await state.update_data(fields=[key], item=dict(item))
        return await prompt(m, FIELDS[key], photo=key == "photo")
    toggle = ("Скрыть", "hide") if item["active"] else ("Вернуть в продажу", "show")
    await card(
        m,
        item,
        keyboard(
            [("Название", f"edit:{ident}:name"), ("Описание", f"edit:{ident}:description")],
            [("Цена", f"edit:{ident}:price"), ("Фото", f"edit:{ident}:photo")],
            [(toggle[0], f"{toggle[1]}:{ident}:{args[1]}")],
            [("← Товары", "products:" + args[1])],
            PANEL,
        ),
        "" if item["active"] else "🙈 Скрыт\n",
    )


PUBLIC = {
    "home",
    "catalog",
    "product",
    "cart",
    "mine",
    "add",
    "plus",
    "minus",
    "remove",
    "clear",
    "checkout",
    "place",
    "noop",
}


@dp.callback_query(F.data)
async def click(q: CallbackQuery, state: FSMContext):
    action, *args = q.data.split(":")
    user, m = q.from_user, q.message
    uid = user.id
    if m.chat.id != uid or (action not in PUBLIC and str(uid) != ADMIN):
        return await q.answer("Нет доступа.", show_alert=True)
    if action == "noop":
        return await q.answer()
    if action in ("save", "place"):
        required = Form.preview if action == "save" else Form.review
        if await state.get_state() != required.state or args != [(await state.get_data()).get("token")]:
            return await q.answer("Форма устарела. Откройте /start.", show_alert=True)
    else:
        await reset(m, state)
    if action in ("add", "plus", "minus", "remove", "clear"):
        error = await change_cart(user, action, int(args[0]) if args else 0)
        if error:
            return await q.answer(error, show_alert=True)
        if action == "add":
            return await q.answer("Добавлено в корзину")
        await q.answer()
        return await cart(m, uid, int(args[1]) if args else 0, edit=True)
    await q.answer()
    if action not in PUBLIC:
        return await admin_action(m, state, action, args)
    if action == "home":
        return await m.answer(SHOP, reply_markup=menu(uid))
    if action == "catalog":
        return await listing(m, action, int(args[0]))
    if action == "product":
        async with database() as db:
            item = await one(db, "SELECT * FROM products WHERE id=? AND active=1", int(args[0]))
        if not item:
            return await m.answer("Товар недоступен.", reply_markup=menu(uid))
        return await card(
            m,
            item,
            keyboard(
                [("🛒 Добавить в корзину", "add:" + args[0])],
                [("🛒 Корзина", "cart:0"), ("← Назад", "catalog:" + args[1])],
                HOME,
            ),
        )
    if action == "cart":
        return await cart(m, uid, int(args[0]), edit=True)
    if action == "mine":
        async with database() as db:
            order = await one(db, "SELECT id FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 1", uid)
        if order:
            return await show_order(m.bot, uid, order["id"])
        return await m.answer("У вас ещё нет заказов.", reply_markup=menu(uid))
    if action == "checkout":
        async with database() as db:
            items = await basket(db, uid)
            locked = await pending(db, uid)
        if locked or not items or any(not i["active"] for i in items):
            return await cart(m, uid)
        await state.set_state(Form.fio)
        return await prompt(m, "Введите фамилию, имя и отчество.")
    if action == "place":
        oid = await place(user, await state.get_data())
        await state.clear()
        if not oid:
            await m.answer("Корзина изменилась. Проверьте состав и сумму.")
            return await cart(m, uid)
        await notify_manager(m.bot, oid)
        await show_order(m.bot, uid, oid)


@dp.error()
async def failure(event: ErrorEvent):
    logger.error("Ошибка обработки события", exc_info=event.exception)
    q = event.update.callback_query
    m = q.message if q else event.update.message
    if isinstance(m, Message):
        try:
            await m.answer("Не удалось завершить действие. Откройте /start и проверьте статус заказа.")
        except TelegramAPIError:
            logger.warning("Не удалось отправить сообщение об ошибке")


async def main():
    logging.basicConfig(level=logging.INFO)
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token or not re.fullmatch(r"[1-9][0-9]{0,17}", ADMIN) or not PAYMENT or not MANAGER:
        raise SystemExit("Заполните BOT_TOKEN, ADMIN_ID, MANAGER_USERNAME и PAYMENT_DETAILS в .env")
    if not re.fullmatch(r"[a-zA-Z0-9_]{5,32}", MANAGER) or len(PAYMENT) > 2500 or len(SHOP) > 150:
        raise SystemExit("Проверьте имя менеджера, длину реквизитов (до 2500) и названия (до 150).")
    await init_db()
    async with Bot(token) as bot:
        await dp.start_polling(bot, close_bot_session=False)


if __name__ == "__main__":
    asyncio.run(main())
