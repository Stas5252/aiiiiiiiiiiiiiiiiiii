"""Бот для клиентов общего режима: вход, выбор ниши, карточки лидов, команды владельца по клиентам."""
import asyncio
import html
import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import BaseFilter, Command, CommandObject
from aiogram.types import (BotCommand, BotCommandScopeChat, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Message,
                           PreCheckoutQuery)

from ..niches import NICHES
from ..bot.text import answer_long
from .hub import Hub
from .profile import Profile, ProfileError, from_niche, from_text
from .store import Client, ClientStore

log = logging.getLogger(__name__)

WELCOME = ("Привет! Я ищу клиентов: слежу за биржами заказов, чатами и соцсетями и присылаю сюда тех, "
           "кому прямо сейчас нужна ваша услуга, вместе с готовым первым сообщением.\n\n"
           "Чем вы занимаетесь? Выберите из списка или напишите своими словами — 1-3 предложения: "
           "что делаете и для кого.")
READY = ("Готово: <b>{title}</b>\n{profile}\n\nИщу по фразам: {phrases}\n\n"
         "Бесплатных лидов: {trial}. Свежие заказы за последние дни пришлю сейчас, новые — как только появятся.\n"
         "/city Москва, Казань — только эти города · /niche — сменить дело · /help — все команды")
HELP = ("Я присылаю людей и компании, которым сейчас нужна ваша услуга. В каждой карточке — ссылка на источник и "
        "кнопка «Готовое сообщение»: скопируйте текст и отправьте заказчику сами, от своего имени. "
        "Отмечайте «Написал», «Ответили», «Сделка» и «Не лид» — по этим отметкам я точнее подбираю следующие "
        "и считаю, сколько лидов дошло до заказа.\n\n"
        "/me — что настроено и сколько найдено\n/leads — последние лиды\n/stats — сколько лидов дошло до ответа и сделки\n/niche — сменить дело\n"
        "/city Москва, Казань — только эти города (/city без слов — любые)\n/pause и /resume — остановить и включить поиск\n"
        "/pay — оплатить доступ\n/paysupport — вопрос по оплате или возврат")
TOO_OFTEN = "Сегодня дело уже меняли {n} раз — это предел на сутки. Завтра можно снова; города меняются без ограничений: /city."
HINT = "Не понял. Все команды: /help. Чтобы описать своё дело заново: /niche."
COMMANDS = [("me", "Что настроено и сколько найдено"), ("leads", "Последние лиды"), ("stats", "Итоги: ответы и сделки"), ("niche", "Сменить дело"),
            ("city", "Города"), ("pause", "Остановить поиск"), ("resume", "Включить поиск"), ("pay", "Оплатить доступ"),
            ("help", "Как это работает")]
STATUS_MARKS = {"new": "🆕", "contacted": "✅", "replied": "💬", "deal": "🤝", "spam": "🚫"}
PAYLOAD = "sub:"
MAX_NUDGES = 3
NUDGE_EVERY = timedelta(days=2)
WARN_BEFORE = timedelta(days=3)
STATUS_TITLES = {"contacted": "✅ Написал", "replied": "💬 Ответили", "deal": "🤝 Сделка", "spam": "🚫 Не лид"}
SOURCE_ICONS = {"telegram": "✈️", "threads": "🧵", "kwork": "🛒", "weblancer": "🛒", "freelance.ru": "🛒", "pravoved": "⚖️", "rss": "🛒"}


def funnel_text(rows, title: str) -> str:
    """Воронка «пришло → написал → ответили → сделка» итогом и по источникам."""
    if not rows:
        return f"<b>{title}</b>\nЛидов пока не было."
    shown, wrote, replied, deals = (sum(r[i] or 0 for r in rows) for i in range(1, 5))
    share = lambda part, whole: f" ({round(100 * part / whole)}%)" if whole else ""  # noqa: E731
    lines = [f"<b>{title}</b>", f"Пришло лидов: {shown}", f"Написал: {wrote}{share(wrote, shown)}",
             f"Ответили: {replied}{share(replied, wrote)}", f"Сделки: {deals}{share(deals, wrote)}", "", "По источникам (пришло → написал → ответили → сделка):"]
    lines += [f"{SOURCE_ICONS.get(r[0].split(':')[0], '•')} {html.escape(r[0])}: {r[1]} → {r[2] or 0} → {r[3] or 0} → {r[4] or 0}" for r in rows]
    if not wrote:
        lines.append("\nОтмечайте на карточках «Написал», «Ответили» и «Сделка» — иначе не видно, какие источники дают заказы.")
    return "\n".join(lines)


def niche_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=n.title, callback_data=f"cl:n:{n.key}")] for n in NICHES.values()]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def lead_keyboard(lead_id: int, has_draft: bool, chosen: str = "") -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton(text=f"• {title} •" if status == chosen else title, callback_data=f"cl:s:{lead_id}:{status}")
           for status, title in STATUS_TITLES.items()]
    rows = [row[:2], row[2:]]
    if has_draft:
        rows.append([InlineKeyboardButton(text="✍️ Готовое сообщение", callback_data=f"cl:d:{lead_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def free_note(row, now: datetime | None = None) -> str:
    """Насколько заказ ещё свободен: когда появился и сколько человек уже откликнулось."""
    parts = []
    if row["found_at"]:
        minutes = max(0, int(((now or datetime.now(timezone.utc)) - datetime.fromisoformat(row["found_at"])).total_seconds() // 60))
        parts.append("только что" if minutes < 1 else f"{minutes} мин назад" if minutes < 120 else
                     f"{minutes // 60} ч назад" if minutes < 48 * 60 else f"{minutes // 1440} дн назад")
    if row["bids"] is not None:
        parts.append("ещё никто не откликнулся" if row["bids"] == 0 else f"уже откликнулись: {row['bids']}")
    if not parts:
        return ""
    hot = row["bids"] is not None and row["bids"] <= 3
    return ("🔥 " if hot else "⏱ ") + " · ".join(parts)


def format_lead(row) -> str:
    e = html.escape
    lines = [f"{SOURCE_ICONS.get(row['source'].split(':')[0], '📌')} <b>#{row['id']} · {e(row['source'])} · {row['score']}/10</b>"
             + (f" · 🎯 {e(row['service'])}" if row["service"] else "")]
    if row["title"]:
        lines.append(f"<b>{e(row['title'][:200])}</b>")
    free = free_note(row)
    if free:
        lines.append(free)
    if row["summary"]:
        lines.append(f"🤖 {e(row['summary'])}")
    if row["why"]:
        lines.append(f"✅ Почему вам подходит: {e(row['why'])}")
    text = row["text"] or ""
    lines.append(e(text[:900]) + ("…" if len(text) > 900 else ""))
    meta = [f"{icon} {e(row[key])}" for key, icon in (("author", "👤"), ("contact", "📞"), ("budget", "💰")) if row[key]]
    if meta:
        lines.append(" · ".join(meta))
    if row["url"]:
        lines.append(f'<a href="{e(row["url"])}">Открыть источник</a>')
    return "\n".join(lines)


class IsClient(BaseFilter):
    """Личка с человеком, который не владелец и не из команды. Пока владельца нет, клиентов тоже нет:
    иначе код владельца из /start достался бы этому роутеру."""

    def __init__(self, guard):
        self.guard = guard

    async def __call__(self, event) -> bool:
        user = event.from_user
        chat = event.chat if isinstance(event, Message) else (event.message.chat if event.message else None)
        if user is None or user.is_bot or chat is None or chat.type != "private":
            return False
        if await self.guard.needs_owner():
            return False
        return not await self.guard.allowed(user, chat.id)


class ClientBot:
    def __init__(self, bot: Bot, store: ClientStore, hub: Hub, guard, get_llm, *, trial_leads: int, contact: str = "",
                 price_stars: int = 0, period_days: int = 30, changes_per_day: int = 5, terms_url: str = ""):
        self.bot = bot
        self.store = store
        self.hub = hub
        self.guard = guard
        self.get_llm = get_llm
        self.trial_leads = trial_leads
        self.contact = contact
        self.price_stars = price_stars  # 0 — оплаты в боте нет, доступ открывает владелец
        self.period_days = period_days
        self.changes_per_day = changes_per_day
        self.terms_url = terms_url
        self._describing: set[int] = set()  # кто нажал /niche и сейчас может прислать описание
        hub.deliver = self.deliver
        hub.on_trial_end = self.trial_end

    def terms(self, lead_in: str) -> str:
        return f'\n\n{lead_in} <a href="{html.escape(self.terms_url)}">условия и политику обработки данных</a>.' if self.terms_url else ""

    def how_to_pay(self) -> str:
        if self.price_stars:
            return f"Доступ на {self.period_days} дней — {self.price_stars} ⭐. Оплатить: /pay"
        if self.contact:
            return f"Чтобы продолжить, напишите {html.escape(self.contact)}."
        return "Скоро здесь появится оплата."

    def pay_text(self) -> str:
        return (f"Бесплатные лиды закончились ({self.trial_leads}). Новые я продолжаю собирать и покажу после оплаты. "
                f"{self.how_to_pay()}")

    async def invoice(self, user_id: int) -> None:
        await self.bot.send_invoice(
            user_id, title="LeadHunter: клиенты под вашу услугу",
            description=f"Доступ на {self.period_days} дней: все найденные лиды с готовым первым сообщением.",
            payload=f"{PAYLOAD}{user_id}:{self.period_days}", currency="XTR", prices=[LabeledPrice(label="Доступ", amount=self.price_stars)],
            provider_token="")

    async def tick(self, now=None) -> None:
        """Раз в час: напомнить о ждущих лидах тем, у кого кончились пробные, и предупредить о конце оплаты."""
        now = now or datetime.now(timezone.utc)
        for c in await self.store.all():
            if c.blocked or c.paused or not c.ready:
                continue
            try:
                if c.paid(now):
                    mark = c.paid_until.isoformat()
                    if c.paid_until - now <= WARN_BEFORE and c.warned_for != mark:
                        await self.store.warned(c.user_id, mark)
                        await self.bot.send_message(
                            c.user_id, f"Доступ заканчивается {c.paid_until:%d.%m.%Y}. {self.how_to_pay()}")
                    continue
                if c.can_receive(self.trial_leads) or c.nudges >= MAX_NUDGES:
                    continue
                # отсчёт — от сообщения «пробные кончились», прошлого напоминания или конца оплаченного срока
                last = max(filter(None, [c.nudged_at, c.paid_until]), default=None)
                if last is not None and now - last < NUDGE_EVERY:
                    continue
                waiting = await self.hub.waiting_count(c.user_id)
                if not waiting:
                    continue
                await self.store.nudged(c.user_id)
                await self.bot.send_message(c.user_id, f"Для вас найдены новые лиды: {waiting}. Они ждут. {self.how_to_pay()}")
            except TelegramForbiddenError:
                await self.store.set_flag(c.user_id, "paused", True)
            except Exception:
                log.exception("напоминание клиенту %s не ушло", c.user_id)

    async def loop(self, every: int = 3600) -> None:
        while True:
            await asyncio.sleep(every)
            await self.tick()

    async def menu(self, user_id: int) -> None:
        """Кнопка «Меню» в чате клиента. Только в его чате: у владельца команды другие."""
        try:
            await self.bot.set_my_commands([BotCommand(command=c, description=d) for c, d in COMMANDS],
                                           scope=BotCommandScopeChat(chat_id=user_id))
        except Exception:
            log.warning("меню команд клиенту %s не поставилось", user_id)

    async def deliver(self, client: Client, lead_id: int) -> bool:
        row = await self.store.lead(lead_id, client.user_id)
        if row is None:
            return False
        try:
            await self.bot.send_message(client.user_id, format_lead(row), reply_markup=lead_keyboard(lead_id, bool(row["draft"])),
                                        disable_web_page_preview=True)
        except TelegramForbiddenError:
            # человек остановил бота: не стучимся, пока сам не вернётся
            await self.store.set_flag(client.user_id, "paused", True)
            return False
        return True

    async def trial_end(self, client: Client) -> None:
        await self.store.nudged(client.user_id, count=False)  # первое напоминание — не раньше чем через NUDGE_EVERY
        await self.bot.send_message(client.user_id, self.pay_text())

    async def _apply(self, m: Message, user_id: int, p: Profile) -> None:
        old = await self.store.get(user_id)
        changed = old is None or (old.profile, old.topic) != (p.profile, p.topic)  # то же дело повторно — очередь остаётся

        async def apply():
            await self.store.set_profile(user_id, niche=p.niche, title=p.title, profile=p.profile, topic=p.topic,
                                         phrases=p.phrases)

        await self.hub.reconfigure(user_id, apply, drop=changed)
        await self.store.set_flag(user_id, "paused", False)
        self._describing.discard(user_id)
        await m.answer(READY.format(title=html.escape(p.title), profile=html.escape(p.profile),
                                    phrases=html.escape(", ".join(p.phrases[:8])) or "—", trial=self.trial_leads))
        if changed:
            self.hub.replay_later(await self.store.get(user_id))

    async def me_text(self, c: Client) -> str:
        st = await self.store.stats(c.user_id)
        waiting = await self.hub.waiting_count(c.user_id)
        if c.paid():
            access = f"оплачено до {c.paid_until:%d.%m.%Y}"
        else:
            access = f"бесплатных лидов осталось {max(0, self.trial_leads - c.delivered)} из {self.trial_leads}"
        lines = [f"<b>{html.escape(c.title)}</b>", html.escape(c.profile),
                 f"Города: {html.escape(c.geo) or 'любые'}",
                 f"Поиск: {'остановлен, /resume — включить' if c.paused else 'идёт'}",
                 f"Доступ: {access}",
                 f"Прислано лидов: {c.delivered} · написали: {st['contacted'] + st['replied'] + st['deal']} · ответили: {st['replied'] + st['deal']} · "
                 f"сделки: {st['deal']} · не лид: {st['spam']}"]
        if waiting:
            lines.append(f"Ждут показа: {waiting}")
        return "\n".join(lines)

    def router(self) -> Router:
        r = Router(name="saas-clients")
        is_client = IsClient(self.guard)
        r.message.filter(is_client)
        r.callback_query.filter(is_client)
        store, hub = self.store, self.hub

        @r.message(Command("start"))
        async def start(m: Message):
            c = await store.upsert(m.from_user.id, m.from_user.full_name)
            if c.blocked:
                return
            await self.menu(c.user_id)
            if not c.ready:
                await m.answer(WELCOME + self.terms("Продолжая, вы принимаете"), reply_markup=niche_keyboard(), disable_web_page_preview=True)
                return
            if c.paused:
                await store.set_flag(c.user_id, "paused", False)
                c.paused = False
            await m.answer(await self.me_text(c))
            await hub.flush(c)

        @r.message(Command("niche"))
        async def niche(m: Message):
            await store.upsert(m.from_user.id, m.from_user.full_name)
            self._describing.add(m.from_user.id)
            await m.answer("Выберите дело из списка или напишите своими словами, чем занимаетесь:", reply_markup=niche_keyboard())

        @r.message(Command("me"))
        async def me(m: Message):
            c = await store.get(m.from_user.id)
            if c is None or not c.ready:
                await m.answer(WELCOME, reply_markup=niche_keyboard())
                return
            await m.answer(await self.me_text(c))

        @r.message(Command("help"))
        async def help_(m: Message):
            await m.answer(HELP + self.terms("Пользуясь ботом, вы принимаете"), disable_web_page_preview=True)

        @r.message(Command("stats"))
        async def stats(m: Message):
            await m.answer(funnel_text(await store.funnel(m.from_user.id), "Ваши итоги"))

        @r.message(Command("leads"))
        async def leads(m: Message):
            rows = await store.last_leads(m.from_user.id)
            if not rows:
                await m.answer("Лидов пока нет. Как только найду подходящий заказ — пришлю сюда.")
                return
            e = html.escape
            lines = ["<b>Последние лиды</b>"]
            for row in rows:
                name = e((row["title"] or row["summary"] or row["text"] or "")[:70])
                link = f'<a href="{e(row["url"])}">{name}</a>' if row["url"] else name
                lines.append(f"{STATUS_MARKS.get(row['status'], '')} #{row['id']} · {row['score']}/10 · {link}")
            waiting = await hub.waiting_count(m.from_user.id)
            if waiting:
                lines.append(f"\nЖдут показа: {waiting}. {self.how_to_pay()}")
            await m.answer("\n".join(lines), disable_web_page_preview=True)

        @r.message(Command("pause"))
        async def pause(m: Message):
            if await store.get(m.from_user.id):
                await store.set_flag(m.from_user.id, "paused", True)
                await m.answer("Поиск остановлен. /resume — включить снова.")

        @r.message(Command("resume"))
        async def resume(m: Message):
            c = await store.get(m.from_user.id)
            if c is not None and c.blocked:
                return
            if c is None or not c.ready:
                await m.answer(WELCOME, reply_markup=niche_keyboard())
                return
            await store.set_flag(c.user_id, "paused", False)
            await m.answer("Поиск включён.")
            if await hub.flush(c) == 0 and not c.can_receive(self.trial_leads):
                await m.answer(self.pay_text())

        @r.message(Command("pay"))
        async def pay(m: Message):
            c = await store.get(m.from_user.id)
            if c is None or c.blocked:
                return
            if not self.price_stars:
                await m.answer(self.how_to_pay())
                return
            if self.terms_url:
                await m.answer(self.terms("Оплачивая, вы принимаете").strip(), disable_web_page_preview=True)
            await self.invoice(c.user_id)

        @r.message(Command("paysupport"))
        async def paysupport(m: Message, command: CommandObject):
            text = (command.args or "").strip()
            if not text:
                extra = f" Или напишите {html.escape(self.contact)}." if self.contact else ""
                await m.answer(f"Вопрос по оплате или возврат: /paysupport и ваш текст одним сообщением.{extra}")
                return
            for owner in await self.guard.owners():
                try:
                    await self.bot.send_message(owner, f"❓ Вопрос по оплате от {html.escape(m.from_user.full_name[:40])} "
                                                       f"(<code>{m.from_user.id}</code>):\n{html.escape(text[:1500])}")
                except Exception:
                    log.warning("владельцу %s не ушёл вопрос по оплате", owner)
            await m.answer("Передал владельцу, он ответит вам в личные сообщения.")

        @r.message(Command("city"))
        async def city(m: Message, command: CommandObject):
            c = await store.get(m.from_user.id)
            if c is None:
                return
            geo = ", ".join(x.strip() for x in (command.args or "").split(",") if x.strip())[:300]
            if geo != c.geo:
                async def apply():
                    await store.set_geo(c.user_id, geo)

                await hub.reconfigure(c.user_id, apply)
                hub.replay_later(await store.get(c.user_id))
            await m.answer(f"Города: {html.escape(geo)}. Заказы, где назван другой город, не присылаю. /city без слов — любые города."
                           if geo else "Города: любые.")

        @r.message(F.text & ~F.text.startswith("/"))
        async def describe(m: Message):
            c = await store.upsert(m.from_user.id, m.from_user.full_name)
            if c.blocked:
                return
            if c.ready and m.from_user.id not in self._describing:
                await m.answer(HINT)
                return
            if not await store.take_change(c.user_id, self.changes_per_day):
                await m.answer(TOO_OFTEN.format(n=self.changes_per_day))
                return
            wait = await m.answer("Секунду, настраиваю поиск под вас…")
            try:
                p = await from_text(self.get_llm(), m.text)
            except ProfileError as e:
                await wait.edit_text(str(e), parse_mode=None)
                return
            await self._apply(m, c.user_id, p)
            await hub.flush(await store.get(c.user_id))

        @r.callback_query(F.data.startswith("cl:n:"))
        async def pick_niche(cq: CallbackQuery):
            key = cq.data[5:]
            if key not in NICHES:
                await cq.answer("Такой ниши нет")
                return
            c = await store.upsert(cq.from_user.id, cq.from_user.full_name)
            if c.blocked:
                await cq.answer()
                return
            if not await store.take_change(c.user_id, self.changes_per_day):
                await cq.answer(TOO_OFTEN.format(n=self.changes_per_day), show_alert=True)
                return
            await cq.answer()
            await self._apply(cq.message, c.user_id, from_niche(key))
            await hub.flush(await store.get(c.user_id))

        @r.callback_query(F.data.startswith("cl:s:"))
        async def set_status(cq: CallbackQuery):
            parts = cq.data.split(":")
            if len(parts) != 4 or not parts[2].isdigit() or parts[3] not in STATUS_TITLES:
                await cq.answer()
                return
            ok = await store.set_status(int(parts[2]), cq.from_user.id, parts[3])
            await cq.answer(STATUS_TITLES[parts[3]] if ok else "Лид не найден")
            if ok and cq.message:
                row = await store.lead(int(parts[2]), cq.from_user.id)
                try:  # отметка видна на карточке; повторное нажатие той же кнопки Telegram отклонит — это не ошибка
                    await self.bot.edit_message_reply_markup(
                        chat_id=cq.message.chat.id, message_id=cq.message.message_id,
                        reply_markup=lead_keyboard(row["id"], bool(row["draft"]), parts[3]))
                except Exception as e:
                    log.debug("отметка на карточке %s не обновилась: %s", parts[2], e)

        @r.callback_query(F.data.startswith("cl:d:"))
        async def draft(cq: CallbackQuery):
            lead_id = cq.data[5:]
            row = await store.lead(int(lead_id), cq.from_user.id) if lead_id.isdigit() else None
            if row is None or not row["draft"] or not row["shown"]:
                await cq.answer("Сообщения нет")
                return
            await cq.answer()
            await cq.message.answer(f"Скопируйте и отправьте от себя:\n\n<code>{html.escape(row['draft'])}</code>")

        @r.message()
        async def other(m: Message):
            if (m.text or "").startswith("/"):
                await m.answer(HINT)

        return r

    def payments_router(self) -> Router:
        r = Router(name="saas-payments")

        @r.pre_checkout_query()
        async def pre_checkout(q: PreCheckoutQuery):
            c = await self.store.get(q.from_user.id)
            # счёт свой и выписан по нынешней цене и сроку: иначе человек заплатит не за то, что получит
            ok = (c is not None and not c.blocked and q.currency == "XTR" and q.total_amount == self.price_stars
                  and q.invoice_payload == f"{PAYLOAD}{q.from_user.id}:{self.period_days}")
            await q.answer(ok=ok, error_message=None if ok else "Счёт устарел. Откройте бота и нажмите /pay ещё раз.")

        # Без фильтра «клиент»: деньги уже списаны, платёж записываем, даже если человека успели взять в команду
        @r.message(F.successful_payment)
        async def paid(m: Message):
            p = m.successful_payment
            parts = p.invoice_payload.split(":")
            if len(parts) < 2 or parts[0] != PAYLOAD.rstrip(":") or p.currency != "XTR":
                return  # не наш счёт
            # Деньги уже списаны: платёж записываем в любом случае. Срока в счёте нет или он испорчен — даём нынешний
            days = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() and int(parts[2]) > 0 else self.period_days
            await self.store.upsert(m.from_user.id, m.from_user.full_name)
            until = await self.store.add_payment(p.telegram_payment_charge_id, m.from_user.id, p.total_amount, days)
            if until is None:
                return  # Telegram прислал тот же платёж повторно
            c = await self.store.get(m.from_user.id)
            if c.paused:
                await self.store.set_flag(c.user_id, "paused", False)
            await m.answer(f"Оплата получена, спасибо! Доступ открыт до {until:%d.%m.%Y}.")
            sent = await self.hub.flush(await self.store.get(c.user_id))
            for owner in await self.guard.owners():
                try:
                    await self.bot.send_message(owner, f"💰 Оплата: {html.escape(c.name[:40])} (<code>{c.user_id}</code>), "
                                                       f"{p.total_amount} ⭐, до {until:%d.%m.%Y}. Дослано лидов: {sent}.")
                except Exception:
                    log.warning("владельцу %s не ушло сообщение об оплате", owner)

        return r

    def owner_router(self) -> Router:
        """Команды владельца по клиентам. Чужим не отвечают."""
        r = Router(name="saas-owner")
        store, hub, guard = self.store, self.hub, self.guard

        @r.message(Command("clients"))
        async def clients(m: Message):
            if m.chat.type != "private" or not await guard.is_owner(m.from_user.id):
                return  # список клиентов — только в личку владельцу, не в рабочую группу
            rows = await store.all()
            if not rows:
                await m.answer("Клиентов пока нет.")
                return
            count, stars = await store.payments()
            paying = sum(1 for c in rows if c.paid())
            lines = [f"Клиентов: {len(rows)} · с оплаченным доступом: {paying} · оплат: {count} на {stars} ⭐"]
            for c in rows[-50:]:
                state = "заблокирован" if c.blocked else "пауза" if c.paused else "не настроен" if not c.ready else "ищет"
                paid = f"оплачен до {c.paid_until:%d.%m}" if c.paid() else f"пробных {c.delivered}/{self.trial_leads}"
                lines.append(f"<code>{c.user_id}</code> {html.escape(c.name[:30])} · {html.escape(c.title[:30]) or '—'} · {state} · {paid}")
            lines.append("\n" + funnel_text(await store.funnel(), "Итоги по всем клиентам"))
            lines.append("\n/client_paid ID ДНЕЙ — открыть доступ · /client_refund ID — вернуть последнюю оплату · /client_block ID — отключить")
            await answer_long(m, "\n".join(lines))

        @r.message(Command("client_paid"))
        async def client_paid(m: Message, command: CommandObject):
            if not await guard.is_owner(m.from_user.id):
                return
            args = (command.args or "").split()
            if len(args) != 2 or not args[0].isdigit() or not args[1].isdigit() or not 1 <= int(args[1]) <= 366:
                await m.answer("Формат: /client_paid ID ДНЕЙ (от 1 до 366)")
                return
            until = await store.extend_paid(int(args[0]), int(args[1]))
            if until is None:
                await m.answer("Клиента с таким ID нет. Список: /clients")
                return
            client = await store.get(int(args[0]))
            sent = await hub.flush(client)
            await m.answer(f"Доступ открыт до {until:%d.%m.%Y}. Дослано лидов: {sent}.")

        @r.message(Command("client_refund"))
        async def client_refund(m: Message, command: CommandObject):
            if m.chat.type != "private" or not await guard.is_owner(m.from_user.id):
                return
            arg = (command.args or "").strip()
            last = await store.last_payment(int(arg)) if arg.isdigit() else None
            if last is None:
                await m.answer("Формат: /client_refund ID. У этого клиента оплат нет. Список: /clients")
                return
            try:
                await self.bot.refund_star_payment(int(arg), last[0])
            except Exception as e:
                await m.answer(f"Telegram не вернул звёзды: {html.escape(str(e)[:200])}. Доступ клиента не менял.")
                return
            done = await store.refund(last[0])
            if done is None:
                await m.answer("Звёзды возвращены, но эта оплата уже была отмечена возвращённой.")
                return
            stars, until = done
            left = f"доступ остаётся до {until:%d.%m.%Y}" if until else "оплаченный доступ закрыт"
            await m.answer(f"Возвращено {stars} ⭐, {left}.")
            try:
                await self.bot.send_message(int(arg), f"Вернул вам {stars} ⭐. " + left.capitalize() + ".")
            except Exception:
                log.warning("клиенту %s не ушло сообщение о возврате", arg)

        @r.message(Command("client_block"))
        async def client_block(m: Message, command: CommandObject):
            if not await guard.is_owner(m.from_user.id):
                return
            arg = (command.args or "").strip()
            if not arg.isdigit() or await store.get(int(arg)) is None:
                await m.answer("Формат: /client_block ID. Список: /clients")
                return
            await store.set_flag(int(arg), "blocked", True)
            await m.answer("Клиент отключён: лиды ему больше не подбираются.")

        return r
