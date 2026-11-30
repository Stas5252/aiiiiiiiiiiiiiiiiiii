"""Общий бот на много клиентов: вход, своя лента у каждого, пробный период, изоляция."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from aiogram import Bot
from aiogram.types import Update

from leadhunter.bot.app import build_dispatcher
from leadhunter.bot.guard import Guard
from leadhunter.bot.handlers import BotDeps
from leadhunter.bot.workspace import Workspace
from leadhunter.db import Database, content_hash
from leadhunter.llm import Verdict
from leadhunter.models import Lead
from leadhunter.phrases import PhraseProvider
from leadhunter.saas.bot import ClientBot
from leadhunter.saas.hub import Hub
from leadhunter.saas.profile import ProfileError, from_text
from leadhunter.saas.store import ClientStore
from tests.test_bot_e2e import OWNER, FakeSession

ANN, BOB = 1001, 1002


class FakeLLM:
    """Отвечает «лид» на всё, запоминает, под чей профиль спрашивали."""

    def __init__(self, is_lead=True, score=8, data=None):
        self.is_lead, self.score, self.data, self.profiles = is_lead, score, data, []

    async def classify(self, text, profile, good=(), bad=()):
        self.profiles.append(profile)
        return Verdict(self.is_lead, self.score, summary="кратко", reply_draft="Здравствуйте!", why="подходит")

    async def complete_json(self, system, user, **kw):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


class Env:
    def __init__(self, bot, dp, db, store, hub, session, deps):
        self.bot, self.dp, self.db, self.store, self.hub, self.session, self.deps = bot, dp, db, store, hub, session, deps
        self.n = 0

    async def _feed(self, payload: dict) -> list[tuple[str, dict]]:
        self.n += 1
        self.session.calls.clear()
        await self.dp.feed_update(self.bot, Update.model_validate({"update_id": self.n, **payload}))
        return list(self.session.calls)

    def _user(self, uid):
        return {"id": uid, "is_bot": False, "first_name": f"u{uid}"}

    async def say(self, text: str, uid: int, chat_type: str = "private") -> list[tuple[str, dict]]:
        chat = {"id": uid, "type": "private"} if chat_type == "private" else {"id": -100500, "type": chat_type, "title": "g"}
        msg = {"message_id": self.n + 1, "date": 0, "chat": chat, "from": self._user(uid), "text": text}
        if text.startswith("/"):
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        return await self._feed({"message": msg})

    async def tap(self, data: str, uid: int) -> list[tuple[str, dict]]:
        msg = {"message_id": 1, "date": 0, "chat": {"id": uid, "type": "private"}, "from": {"id": 1, "is_bot": True, "first_name": "b"}, "text": "x"}
        return await self._feed({"callback_query": {"id": "1", "from": self._user(uid), "chat_instance": "1", "message": msg, "data": data}})

    def texts(self, calls) -> str:
        return "\n".join(str(d.get("text", "")) for _, d in calls)


async def make_env(tmp_path, llm=None, saas=True, trial=2):
    db = Database(str(tmp_path / "t.db"))
    await db.connect()
    session = FakeSession()
    bot = Bot("1:TEST", session=session)
    guard = Guard(bot, db, [OWNER])
    deps = BotDeps(db, [], guard, PhraseProvider(db, ["нужен сайт"]), Workspace(bot, db), llm, "профиль", 0, 24)
    store = ClientStore(db)
    await store.init()
    hub = Hub(store, lambda: deps.llm, trial_leads=trial)
    if saas:
        deps.extra["saas"] = ClientBot(bot, store, hub, guard, lambda: deps.llm, trial_leads=trial, contact="@owner")
        deps.phrases.extra = store.phrases
    return Env(bot, build_dispatcher(deps), db, store, hub, session, deps)


@pytest.fixture
async def env(tmp_path):
    e = await make_env(tmp_path, FakeLLM())
    yield e
    await asyncio.gather(*e.hub._tasks, return_exceptions=True)
    await e.db.close()


def lead(text: str, ext: str, source: str = "kwork") -> Lead:
    return Lead(source, ext, text, url=f"https://x/{ext}", title="", found_at=datetime.now(timezone.utc), intent_implied=True)


LAW = "Нужен юрист, подали в суд, помогите с договором аренды"
REPAIR = "Ищу бригаду, нужен ремонт квартиры под ключ в новостройке"


async def test_stranger_becomes_client_and_picks_niche(env):
    calls = await env.say("/start", ANN)
    assert "Чем вы занимаетесь" in env.texts(calls)
    assert any(d.get("reply_markup") for _, d in calls)
    calls = await env.tap("cl:n:lawyer", ANN)
    assert "Юрист" in env.texts(calls)
    c = await env.store.get(ANN)
    assert c.ready and c.niche == "lawyer" and "нужен юрист" in c.phrases
    assert not await env.db.is_member(ANN)  # клиент не попадает в команду владельца


async def test_each_client_gets_only_leads_of_his_niche(env):
    await env.say("/start", ANN), await env.tap("cl:n:lawyer", ANN)
    await env.say("/start", BOB), await env.tap("cl:n:repair", BOB)
    env.session.calls.clear()
    assert await env.hub.handle(lead(LAW, "1")) == 1
    assert await env.hub.handle(lead(REPAIR, "2")) == 1
    sent = {d["chat_id"]: d["text"] for n, d in env.session.calls if n == "SendMessage"}
    assert "юрист" in sent[ANN] and "бригаду" in sent[BOB] and len(sent) == 2
    assert env.deps.llm.profiles[0].startswith("Юрист") and env.deps.llm.profiles[1].startswith("Ремонт")
    assert await env.hub.handle(lead(LAW, "1")) == 0  # повтор не раздаётся второй раз


async def test_client_cannot_touch_someone_elses_lead(env):
    await env.say("/start", ANN), await env.tap("cl:n:lawyer", ANN)
    await env.say("/start", BOB), await env.tap("cl:n:repair", BOB)
    await env.hub.handle(lead(LAW, "1"))
    calls = await env.tap("cl:s:1:deal", BOB)
    assert env.texts(calls) == "Лид не найден"
    calls = await env.tap("cl:d:1", BOB)
    assert env.texts(calls) == "Сообщения нет"
    assert (await env.store.lead(1, ANN))["status"] == "new"
    await env.tap("cl:s:1:deal", ANN)
    assert (await env.store.lead(1, ANN))["status"] == "deal"
    assert "Здравствуйте!" in env.texts(await env.tap("cl:d:1", ANN))


async def test_trial_limit_then_owner_opens_access(env):
    await env.say("/start", ANN), await env.tap("cl:n:lawyer", ANN)
    env.session.calls.clear()
    for i in range(4):
        await env.hub.handle(lead(f"{LAW} номер {i} вариант {'абвг'[i] * 9}", str(i)))
    texts = [d["text"] for n, d in env.session.calls if n == "SendMessage"]
    assert len(texts) == 3 and "Бесплатные лиды закончились" in texts[2] and "@owner" in texts[2]
    assert await env.store.waiting_count(ANN) == 2 and (await env.store.get(ANN)).delivered == 2
    assert env.texts(await env.say(f"/client_paid {ANN} 30", ANN)) != "" and (await env.store.get(ANN)).paid_until is None
    calls = await env.say(f"/client_paid {ANN} 30", OWNER)
    assert "Дослано лидов: 2" in env.texts(calls)
    assert await env.store.waiting_count(ANN) == 0 and (await env.store.get(ANN)).paid()


async def test_pause_city_and_block(env):
    await env.say("/start", ANN), await env.tap("cl:n:lawyer", ANN)
    await env.say("/city Казань", ANN)
    assert await env.hub.handle(lead(LAW + ". Город Москва, нужна встреча в офисе", "1")) == 0
    assert await env.hub.handle(lead(LAW + ". Город Казань", "2")) == 1
    await env.say("/pause", ANN)
    assert await env.hub.handle(lead(LAW + " срочно сегодня", "3")) == 0
    await env.say("/resume", ANN)
    await env.say(f"/client_block {ANN}", OWNER)
    assert await env.hub.handle(lead(LAW + " очень срочно завтра", "4")) == 0
    assert await env.say("/start", ANN) == []


async def test_free_text_profile(tmp_path):
    data = {"title": "Свадебный фотограф", "profile": "Снимает свадьбы в Самаре.",
            "phrases": ["Ищу фотографа", "нужен фотограф на свадьбу"], "topic": {"Фотограф": "съёмка", "свадьб": "съёмка", "ю": "x"}}
    e = await make_env(tmp_path, FakeLLM(data=data))
    await e.say("/start", ANN)
    calls = await e.say("Я свадебный фотограф из Самары, снимаю свадьбы и лавстори", ANN)
    assert "Свадебный фотограф" in e.texts(calls)
    c = await e.store.get(ANN)
    assert c.topic == {"фотограф": "съёмка", "свадьб": "съёмка"} and c.phrases[0] == "ищу фотографа"
    assert await e.deps.phrases.get() == ["нужен сайт"]  # владельцу чужие фразы не показываем
    assert await e.deps.phrases.search() == ["нужен сайт", "ищу фотографа", "нужен фотограф на свадьбу"]
    assert "/help" in e.texts(await e.say("просто слова после настройки", ANN))  # готовый профиль текстом не затирается
    await e.db.close()


async def test_free_text_errors():
    with pytest.raises(ProfileError, match="коротко"):
        await from_text(FakeLLM(), "привет")
    with pytest.raises(ProfileError, match="из списка"):
        await from_text(None, "Я делаю ремонт квартир под ключ")
    with pytest.raises(ProfileError, match="не отвечает"):
        await from_text(FakeLLM(data=RuntimeError("x")), "Я делаю ремонт квартир под ключ")
    with pytest.raises(ProfileError, match="подробностей"):
        await from_text(FakeLLM(data={"error": "какие услуги"}), "Занимаюсь разными делами для всех")


async def test_owner_and_groups_work_as_before(env):
    assert "Клиентов пока нет" in env.texts(await env.say("/clients", OWNER))
    assert await env.store.get(OWNER) is None
    await env.say("/start", OWNER)
    assert await env.store.get(OWNER) is None  # владелец клиентом не становится
    assert await env.say("/start", ANN, "supergroup") == []  # в чужой группе бот молчит
    assert await env.store.get(ANN) is None


async def test_saas_off_stranger_gets_nothing(tmp_path):
    e = await make_env(tmp_path, FakeLLM(), saas=False)
    assert await e.say("/start", ANN) == []
    assert await e.tap("cl:n:lawyer", ANN) == []
    assert await e.say("/clients", OWNER) == []
    await e.db.close()


async def test_owner_only_leads_do_not_go_to_clients(env):
    await env.say("/start", ANN), await env.tap("cl:n:lawyer", ANN)
    company = lead(LAW, "9", "yandex_maps")
    company.preset_score = 6
    assert await env.hub.handle(company) == 0
    old = lead(LAW, "10")
    old.found_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
    assert await env.hub.handle(old) == 0


# --- по замечаниям ревью ---
async def ready(env, uid=ANN, niche="lawyer"):
    await env.say("/start", uid)
    await env.tap(f"cl:n:{niche}", uid)
    env.session.calls.clear()


def cards(env) -> list[dict]:
    return [d for n, d in env.session.calls if n == "SendMessage" and "Открыть источник" in d["text"]]


async def test_private_telegram_chat_is_not_shared_with_clients(env):
    await ready(env)
    private = lead(LAW, "-100:1", "telegram")
    assert await env.hub.handle(private) == 0
    public = lead(LAW + " из открытого чата", "-200:1", "telegram")
    public.extra["public"] = True
    assert await env.hub.handle(public) == 1


async def test_blocked_client_cannot_resume_and_gets_nothing(env):
    await ready(env)
    await env.say("/pause", ANN)
    await env.hub.handle(lead(LAW, "1"))
    await env.store.set_flag(ANN, "paused", False)
    await env.hub.handle(lead(LAW + " второй случай", "2", ))
    await env.store.set_flag(ANN, "blocked", True)
    await env.store.save_lead(ANN, lead(LAW, "77"), score=9)
    assert await env.say("/resume", ANN) == []
    assert await env.hub.flush(await env.store.get(ANN)) == 0
    assert await env.store.waiting_count(ANN) == 1


async def test_draft_of_unshown_lead_is_closed(env):
    await ready(env)
    for i in range(3):
        await env.hub.handle(lead(f"{LAW} дело {i} {'эюя'[i] * 12}", str(i)))
    assert (await env.store.lead(3, ANN))["shown"] == 0
    assert env.texts(await env.tap("cl:d:3", ANN)) == "Сообщения нет"


async def test_parallel_sources_do_not_exceed_trial(env):
    import asyncio
    await ready(env)
    leads = [lead(f"{LAW} обращение {i} {'абвгде'[i] * 12}", str(i)) for i in range(6)]
    await asyncio.gather(*(env.hub.handle(x) for x in leads))
    assert len(cards(env)) == 2 and (await env.store.get(ANN)).delivered == 2


async def test_paid_backlog_is_sent_whole(env):
    await ready(env)
    env.hub.flush_pause = 0
    for i in range(27):
        await env.store.save_lead(ANN, lead(LAW, f"q{i}"), score=7)
    assert "Дослано лидов: 27" in env.texts(await env.say(f"/client_paid {ANN} 30", OWNER))
    assert await env.store.waiting_count(ANN) == 0


async def test_queue_is_dropped_when_niche_or_city_changes(env):
    await ready(env)
    for i in range(2):
        await env.store.save_lead(ANN, lead(LAW, f"q{i}"), score=7)
    await env.store.extend_paid(ANN, -1)
    await env.say("/pause", ANN)
    await env.tap("cl:n:repair", ANN)
    assert cards(env) == [] and await env.store.waiting_count(ANN) == 0
    await env.store.save_lead(ANN, lead(REPAIR, "q9"), score=7)
    await env.say("/city Казань", ANN)
    assert await env.store.waiting_count(ANN) == 0


async def test_owner_burst_limit_does_not_hide_client_leads(env):
    await ready(env)

    async def owner(lead, *, quiet=False):
        return False

    await env.hub.wrap(owner)(lead(LAW, "1"), quiet=True)
    assert len(cards(env)) == 1


async def test_clients_list_only_in_private_and_survives_long_names(env):
    for uid in range(2000, 2050):
        await env.store.upsert(uid, "Имя" * 40)
        await env.store.set_profile(uid, niche="custom", title="Дело" * 30, profile="п", topic={"юрист": "x"}, phrases=[])
    assert await env.say("/clients", OWNER, "supergroup") == []
    calls = await env.say("/clients", OWNER)
    assert len(calls) >= 1 and all(len(d["text"]) <= 4096 for _, d in calls) and "2049" in env.texts(calls)


async def test_same_niche_or_city_again_keeps_queue(env):
    await ready(env)
    await env.say("/city Казань", ANN)
    await env.store.extend_paid(ANN, -1)
    await env.say("/pause", ANN)
    for i in range(3):
        await env.store.save_lead(ANN, lead(LAW, f"q{i}"), score=7)
    await env.say("/city Казань", ANN)
    assert await env.store.waiting_count(ANN) == 3
    env.hub.deliver = None  # повторный выбор ниши ничего не досылает
    await env.tap("cl:n:lawyer", ANN)
    assert await env.store.waiting_count(ANN) == 3


async def test_settings_change_waits_for_card_in_flight(env):
    import asyncio
    await ready(env)
    await env.store.save_lead(ANN, lead(LAW, "q1"), score=7)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(client, lead_id):
        started.set()
        await release.wait()
        return True

    env.hub.deliver = slow
    send = asyncio.create_task(env.hub.send(await env.store.get(ANN), 1))
    await started.wait()
    drop = asyncio.create_task(env.say("/city Казань", ANN))
    await asyncio.sleep(0.01)
    assert (await env.store.get(ANN)).geo == ""  # новый фильтр не записан, пока карточка в пути
    release.set()
    assert await send
    await drop
    assert (await env.store.get(ANN)).geo == "Казань"
    row = await env.store.lead(1, ANN)
    assert row is not None and row["shown"] == 1 and (await env.store.get(ANN)).delivered == 1


async def test_lead_scored_under_old_settings_is_not_saved(env):
    await ready(env)

    class Switching(FakeLLM):
        async def classify(self, text, profile, good=(), bad=()):
            await env.store.set_geo(ANN, "Казань")  # клиент сменил города, пока ИИ думал
            return await super().classify(text, profile, good, bad)

    env.deps.llm = Switching()
    assert await env.hub.handle(lead(LAW, "1")) == 0
    assert await env.store.lead(1, ANN) is None


# --- оплата, напоминания, лимит ИИ, карты, страница ---
async def make_paid_env(tmp_path, price=500):
    e = await make_env(tmp_path, FakeLLM())
    bot = e.deps.extra["saas"]
    bot.price_stars, bot.period_days = price, 30
    return e, bot


def payment_update(uid: int, charge: str, amount: int = 500, payload: str | None = None) -> dict:
    return {"message": {"message_id": 99, "date": 0, "chat": {"id": uid, "type": "private"},
                        "from": {"id": uid, "is_bot": False, "first_name": f"u{uid}"},
                        "successful_payment": {"currency": "XTR", "total_amount": amount,
                                               "invoice_payload": payload or f"sub:{uid}:30",
                                               "telegram_payment_charge_id": charge, "provider_payment_charge_id": "p"}}}


def checkout_update(uid: int, amount: int = 500, payload: str | None = None) -> dict:
    return {"pre_checkout_query": {"id": "1", "from": {"id": uid, "is_bot": False, "first_name": "u"}, "currency": "XTR",
                                   "total_amount": amount, "invoice_payload": payload or f"sub:{uid}:30"}}


async def test_pay_with_stars_opens_access_once(tmp_path):
    e, bot = await make_paid_env(tmp_path)
    await ready(e)
    for i in range(4):
        await e.store.save_lead(ANN, lead(LAW, f"q{i}"), score=7)
    await e.hub.flush(await e.store.get(ANN))
    assert await e.store.waiting_count(ANN) == 2
    calls = await e.say("/pay", ANN)
    invoice = next(d for n, d in calls if n == "SendInvoice")
    assert invoice["currency"] == "XTR" and invoice["prices"][0]["amount"] == 500 and invoice["payload"] == f"sub:{ANN}:30"
    ok = await e._feed(checkout_update(ANN))
    assert ok[0][1]["ok"] is True
    for bad in (checkout_update(ANN, amount=1), checkout_update(ANN, payload=f"sub:{BOB}:30"), checkout_update(ANN, payload=f"sub:{ANN}:365"), checkout_update(BOB)):
        assert (await e._feed(bad))[0][1]["ok"] is False
    calls = await e._feed(payment_update(ANN, "ch1"))
    texts = e.texts(calls)
    assert "Оплата получена" in texts and "💰 Оплата" in texts and len(cards(e)) == 2
    c = await e.store.get(ANN)
    until = c.paid_until
    assert c.paid() and await e.store.payments() == (1, 500)
    assert await e._feed(payment_update(ANN, "ch1")) == []  # повтор того же платежа срок не продлевает
    assert (await e.store.get(ANN)).paid_until == until
    await e._feed(payment_update(ANN, "ch2"))
    assert ((await e.store.get(ANN)).paid_until - until).days == 30  # вторая оплата добавляет срок к первому
    assert "оплат: 2 на 1000 ⭐" in e.texts(await e.say("/clients", OWNER))
    await e.db.close()


async def test_pay_without_price_points_to_contact(env):
    await ready(env)
    calls = await env.say("/pay", ANN)
    assert "@owner" in env.texts(calls) and not any(n == "SendInvoice" for n, _ in calls)
    assert "@owner" in env.texts(await env.say("/paysupport", ANN))
    calls = await env.say("/paysupport верните деньги", ANN)
    assert any(d.get("chat_id") == OWNER and "верните деньги" in d["text"] for _, d in calls)


async def test_reminders(tmp_path):
    from datetime import timedelta
    e, bot = await make_paid_env(tmp_path)
    await ready(e)
    now = datetime.now(timezone.utc)
    for i in range(4):
        await e.hub.handle(lead(f"{LAW} эпизод {i} {'жзик'[i] * 12}", str(i)))
    e.session.calls.clear()
    await bot.tick(now + timedelta(hours=1))
    assert e.session.calls == []  # о конце пробных только что сказали
    for n in range(1, 4):
        e.session.calls.clear()
        await bot.tick(datetime.now(timezone.utc) + timedelta(days=2, minutes=1))
        if n == 1:
            assert "новые лиды: 2" in e.texts(e.session.calls) and "/pay" in e.texts(e.session.calls)
        await e.db.conn.execute("UPDATE clients SET nudged_at = ? WHERE user_id = ?", ((now - timedelta(days=9)).isoformat(), ANN))
    e.session.calls.clear()
    await bot.tick()
    assert e.session.calls == [] and (await e.store.get(ANN)).nudges == 3  # не больше трёх напоминаний
    await e.store.add_payment("c1", ANN, 500, 30)
    await bot.tick(now + timedelta(days=20))
    assert e.session.calls == []
    await bot.tick(now + timedelta(days=28))
    await bot.tick(now + timedelta(days=28, hours=1))
    warn = [d["text"] for n, d in e.session.calls if n == "SendMessage"]
    assert len(warn) == 1 and "заканчивается" in warn[0]
    await e.db.close()


async def test_client_ai_has_its_own_hourly_limit():
    from leadhunter.llm import LLMClassifier
    from leadhunter.saas.hub import ClientAI
    owner = LLMClassifier("k", "http://x", "m", max_per_hour=300)
    holder = [owner]
    ai = ClientAI(lambda: holder[0], 2)
    mine = ai()
    assert mine is ai() and mine is not owner and mine.client is owner.client
    assert mine._allowed() and mine._allowed() and not mine._allowed()
    assert len(owner._calls) == 0 and owner._allowed()  # лимит владельца клиенты не тратят
    holder[0] = LLMClassifier("k2", "http://x", "m")
    assert ai() is not mine  # ключ сменили — клиенты работают с новым
    holder[0] = None
    assert ai() is None


async def test_companies_from_maps_go_only_to_web_clients_in_their_city(env):
    await ready(env, ANN, "web")
    await ready(env, BOB, "lawyer")
    await env.say("/city Казань", ANN)
    env.session.calls.clear()

    def company(ext, city):
        x = lead(f"Кафе, {city}. ул. Ленина. Сайта в карточке нет.", ext, "yandex_maps")
        x.title, x.preset_score, x.extra = "Кафе Ромашка", 6, {"meta": {"city": city}}
        return x

    assert await env.hub.handle(company("1", "Москва")) == 0
    assert await env.hub.handle(company("5", "Энгельс")) == 0  # города нет в словаре — всё равно не Казань
    assert await env.hub.handle(company("2", "Казань")) == 1
    assert [d["chat_id"] for d in cards(env)] == [ANN]
    assert env.deps.llm.profiles == []  # лид назначен источником — ИИ не тратим
    form = lead(LAW, "3", "landing")
    assert await env.hub.handle(form) == 0


async def test_product_page(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer
    from leadhunter.miniapp.server import MiniAppAPI, build_app
    e, bot = await make_paid_env(tmp_path)
    api = MiniAppAPI(e.db, "1:TEST", e.deps.guard, e.deps, [])
    async with TestClient(TestServer(build_app(api))) as c:
        r = await c.get("/product")
        page = await r.text()
        assert r.status == 200 and "https://t.me/testbot?start=site" in page and "500 ⭐" in page and "Юрист" in page
        del e.deps.extra["saas"]
        assert (await c.get("/product")).status == 404
    await e.db.close()


async def test_payment_and_access_are_saved_together(tmp_path):
    e, bot = await make_paid_env(tmp_path)
    await ready(e)
    with pytest.raises(LookupError):
        await e.store.add_payment("lost", 424242, 500, 30)  # клиента нет — платёж не должен остаться «учтённым»
    assert await e.store.payments() == (0, 0)
    import asyncio
    await asyncio.gather(e.store.add_payment("a", ANN, 500, 30), e.store.add_payment("b", ANN, 500, 30),
                         e.store.extend_paid(ANN, 30))
    left = (await e.store.get(ANN)).paid_until - datetime.now(timezone.utc)
    assert 89 <= left.days <= 90  # три продления сложились, ни одно не затёрто
    await e.db.close()


async def test_old_clients_table_gets_new_columns(tmp_path):
    db = Database(str(tmp_path / "old.db"))
    await db.connect()
    await db.conn.executescript("""CREATE TABLE clients (user_id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
        niche TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', profile TEXT NOT NULL DEFAULT '',
        topic TEXT NOT NULL DEFAULT '{}', phrases TEXT NOT NULL DEFAULT '[]', geo TEXT NOT NULL DEFAULT '',
        paused INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0, delivered INTEGER NOT NULL DEFAULT 0,
        paid_until TEXT, created_at TEXT NOT NULL);
        INSERT INTO clients (user_id, created_at) VALUES (7, '2026-01-01T00:00:00+00:00');""")
    store = ClientStore(db)
    await store.init()
    assert (await store.get(7)).nudges == 0
    await db.close()


async def test_payment_counts_even_if_client_joined_the_team(tmp_path):
    e, bot = await make_paid_env(tmp_path)
    await ready(e)
    await e.db.add_member(ANN, "Аня")
    e.deps.guard._checked.clear()
    calls = await e._feed(payment_update(ANN, "team1"))
    assert "Оплата получена" in e.texts(calls) and (await e.store.get(ANN)).paid()
    await e.db.close()


async def test_paid_days_come_from_the_invoice(tmp_path):
    e, bot = await make_paid_env(tmp_path)
    await ready(e)
    bot.period_days = 7  # владелец сменил срок после того, как счёт на 30 дней выписан
    assert (await e._feed(checkout_update(ANN)))[0][1]["ok"] is False
    await e._feed(payment_update(ANN, "old-invoice"))  # если оплата по старому счёту всё же прошла — даём оплаченные 30
    assert ((await e.store.get(ANN)).paid_until - datetime.now(timezone.utc)).days >= 29
    await e.db.close()


def test_saas_settings_are_validated():
    from leadhunter.config import ConfigError, Settings
    for bad in ({"saas_period_days": 0}, {"saas_period_days": -5}, {"saas_price_stars": -1}, {"saas_llm_per_hour": 0}):
        with pytest.raises(ConfigError):
            Settings(bot_token="123456:" + "A" * 35, _env_file=None, **bad)


async def test_charged_payment_is_never_dropped(tmp_path):
    e, bot = await make_paid_env(tmp_path)
    await ready(e)
    await e._feed(payment_update(ANN, "no-days", payload=f"sub:{ANN}"))  # счёт без срока — даём нынешний срок
    assert await e.store.payments() == (1, 500) and (await e.store.get(ANN)).paid()
    await e.db.close()


async def test_city_prefix_does_not_hide_companies(env):
    await ready(env, ANN, "web")
    await env.say("/city Тула, Энгельс", ANN)
    for ext, city, want in (("1", "г. Тула", 1), ("2", "город Энгельс", 1), ("3", "г. Калуга", 0), ("7", "г.Тула", 1),
                           ("8", "гор.Энгельс", 1), ("9", "Грозный", 0)):
        x = lead(f"Кафе. ул. Ленина. Сайта в карточке нет. {ext}", ext, "yandex_maps")
        x.preset_score, x.extra = 6, {"meta": {"city": city}}
        assert await env.hub.handle(x) == want, city
    await env.say("/city Ростов Великий", ANN)
    for ext, city, want in (("4", "Ростов-на-Дону", 0), ("5", "Ростов Великий", 1), ("6", "мск", 0)):
        x = lead(f"Кафе. ул. Мира. Сайта в карточке нет. {ext}", ext, "yandex_maps")
        x.preset_score, x.extra = 6, {"meta": {"city": city}}
        assert await env.hub.handle(x) == want, city


async def test_new_client_gets_recent_leads_at_once(env):
    await ready(env, ANN, "lawyer")
    assert await env.hub.handle(lead(LAW, "1")) == 1  # запись уже разобрана и помечена: раньше Борису она бы не досталась
    await ready(env, BOB, "lawyer")
    await asyncio.gather(*env.hub._tasks)
    async def got(uid):
        cur = await env.db.conn.execute("SELECT external_id FROM client_leads WHERE client_id = ?", (uid,))
        return [r[0] for r in await cur.fetchall()]
    assert await got(BOB) == ["1"]
    await env.say("/city Казань", BOB)  # повтор после смены города не плодит ту же карточку
    await asyncio.gather(*env.hub._tasks)
    assert await got(BOB) == ['1'] and await got(ANN) == ['1']


async def test_same_order_from_two_exchanges_is_one_card(env):
    await ready(env, ANN, "lawyer")
    a, b = lead(LAW, "1", "freelance.ru"), lead(LAW + " Подробности в личке.", "2", "rss:fl.ru")
    a.title, b.title = "Нужен юрист по договору аренды", "Нужен юрист по договору аренды (Бюджет: 10 000 ₽)"
    assert await env.hub.handle(a) == 1 and await env.hub.handle(b) == 0


async def test_same_title_inside_one_source_is_not_a_duplicate(env):
    await ready(env, ANN, "lawyer")
    a, b = lead(LAW, "1", "instagram"), lead(LAW + " Срочно, суд через неделю.", "2", "instagram")
    a.title = b.title = "#нуженюрист по договору"
    assert await env.hub.handle(a) == 1 and await env.hub.handle(b) == 1


async def test_replay_takes_fresh_first_skips_paused_and_keeps_last_sighting(env):
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    old, new = lead(LAW + " старый", "old"), lead(LAW + " новый", "new")
    old.found_at, new.found_at = now - timedelta(hours=20), now - timedelta(hours=1)
    await env.hub.handle(new)
    await env.hub.handle(old)  # источник отдаёт свежие первыми: старый попал в память последним
    await env.say("/start", ANN)
    await env.say("/pause", ANN)
    await ready(env, ANN, "lawyer")  # выбор дела снимает паузу
    await asyncio.gather(*env.hub._tasks)
    cur = await env.db.conn.execute("SELECT external_id FROM client_leads WHERE client_id = ? ORDER BY id", (ANN,))
    assert [r[0] for r in await cur.fetchall()] == ["new", "old"]
    await env.say("/pause", ANN)
    await env.hub.handle(lead(LAW + " ещё один", "x"))
    await env.say("/city Казань", ANN)  # на паузе смена города ничего не подбирает
    await asyncio.gather(*env.hub._tasks)
    cur = await env.db.conn.execute("SELECT COUNT(*) FROM client_leads WHERE client_id = ?", (ANN,))
    assert (await cur.fetchone())[0] == 2
    again = lead(LAW + " старый", "old")  # тот же текст найден снова — в памяти остаётся свежее появление
    await env.hub.handle(again)
    kept = list(env.hub._recent.values())[-1]
    assert kept.found_at == again.found_at and old not in env.hub._recent.values()


async def test_crosspost_is_not_replayed_as_second_lead(env):
    await ready(env, ANN, "lawyer")
    a, b = lead(LAW, "1", "telegram"), lead(LAW, "2", "telegram")
    a.extra = b.extra = {"public": True}
    assert await env.hub.handle(a) == 1 and await env.hub.handle(b) == 0
    await env.say("/city Казань", ANN)
    await asyncio.gather(*env.hub._tasks)
    cur = await env.db.conn.execute("SELECT external_id FROM client_leads WHERE client_id = ?", (ANN,))
    assert [r[0] for r in await cur.fetchall()] == ["1"]


async def test_old_title_does_not_hide_new_order(env):
    await ready(env, ANN, "lawyer")
    a, b = lead(LAW, "1", "freelance.ru"), lead(LAW + " Новый заказ.", "2", "rss:fl.ru")
    a.title = b.title = "Нужен юрист по договору аренды"
    assert await env.hub.handle(a) == 1
    await env.db.conn.execute("UPDATE client_leads SET created_at = '2020-01-01T00:00:00+00:00'")
    assert await env.hub.handle(b) == 1


async def test_menu_help_leads_and_status_mark(env):
    calls = await env.say("/start", ANN)
    menu = next(d for n, d in calls if n == "SetMyCommands")
    assert menu["scope"]["chat_id"] == ANN and {"me", "leads", "pay", "help"} <= {c["command"] for c in menu["commands"]}
    await ready(env, ANN, "lawyer")
    assert "Готовое сообщение" in env.texts(await env.say("/help", ANN))
    assert "пока нет" in env.texts(await env.say("/leads", ANN))
    await env.hub.handle(lead(LAW, "1"))
    cur = await env.db.conn.execute("SELECT id FROM client_leads WHERE client_id = ?", (ANN,))
    lead_id = (await cur.fetchone())[0]
    calls = await env.tap(f"cl:s:{lead_id}:contacted", ANN)
    marked = next(d for n, d in calls if n == "EditMessageReplyMarkup")
    assert marked["reply_markup"]["inline_keyboard"][0][0]["text"] == "• ✅ Написал •"
    text = env.texts(await env.say("/leads", ANN))
    assert f"✅ #{lead_id}" in text and "https://x/1" in text
    assert "пока нет" in env.texts(await env.say("/leads", BOB))  # чужие лиды не видны


async def test_recent_leads_survive_restart(env):
    await env.hub.handle(lead(LAW, "1"))
    fresh = Hub(env.store, env.hub.get_llm, trial_leads=2)
    assert await fresh.load() == 1
    env.hub._recent.clear()  # лид должен прийти из базы, а не из памяти прежнего процесса
    await ready(env, ANN, "lawyer")
    assert await fresh.replay(await env.store.get(ANN)) == 1


async def test_owner_refunds_last_payment(tmp_path):
    e, bot = await make_paid_env(tmp_path)
    await ready(e)
    await e._feed(payment_update(ANN, "ch1"))
    assert (await e.store.get(ANN)).paid()
    assert not any(n == "RefundStarPayment" for n, _ in await e.say(f"/client_refund {ANN}", ANN))  # не владелец
    calls = await e.say(f"/client_refund {ANN}", OWNER)
    refund = next(d for n, d in calls if n == "RefundStarPayment")
    assert refund == {"user_id": ANN, "telegram_payment_charge_id": "ch1"}
    assert "Возвращено 500" in e.texts(calls) and not (await e.store.get(ANN)).paid()
    assert await e.store.payments() == (0, 0)
    assert "оплат нет" in e.texts(await e.say(f"/client_refund {ANN}", OWNER))
    await e.hub.close()
    await e.db.close()


async def test_refund_keeps_other_payment_owner_grant_and_blocks_replay(tmp_path):
    from datetime import timedelta
    e, bot = await make_paid_env(tmp_path)
    await ready(e)
    now = datetime.now(timezone.utc)
    await e._feed(payment_update(ANN, "old"))
    await e._feed(payment_update(ANN, "new"))  # клиент продлил, пока владелец оформлял возврат первой оплаты
    stars, until = await e.store.refund("old")
    assert stars == 500 and timedelta(days=29) < until - now < timedelta(days=31)
    assert await e.store.payments() == (1, 500) and await e.store.last_payment(ANN) == ("new", 500)
    await e._feed(payment_update(ANN, "old"))  # Telegram повторил уведомление о возвращённой оплате
    assert (await e.store.get(ANN)).paid_until == until
    # оплата давно истекла, владелец выдал новый срок: возврат старой оплаты его не трогает
    await e.db.conn.execute("UPDATE client_payments SET until = ? WHERE charge_id = 'new'", ((now - timedelta(days=5)).isoformat(),))
    await e.db.conn.execute("UPDATE clients SET paid_until = NULL")
    granted = await e.store.extend_paid(ANN, 10)
    assert (await e.store.refund("new"))[1] == granted
    await e.db.close()


async def test_leads_history_follows_delivery_order(env):
    await ready(env, ANN, "lawyer")
    for i, score in enumerate((9, 5, 7)):
        await env.store.save_lead(ANN, lead(LAW, f"q{i}"), score=score)
    await env.say(f"/client_paid {ANN} 30", OWNER)  # очередь уходит по оценке: 9, 7, 5
    text = env.texts(await env.say("/leads", ANN))
    assert text.index("5/10") < text.index("7/10") < text.index("9/10")


async def test_pravoved_questions_go_to_lawyer_only(env):
    from pathlib import Path

    from leadhunter.sources.pravoved import parse_pravoved_html
    leads = parse_pravoved_html((Path(__file__).parent / "fixtures" / "pravoved.html").read_text())
    assert len({x.external_id for x in leads}) == 4 and all(x.url.startswith("https://pravoved.ru/question/") and x.title for x in leads)
    assert "Вопрос юристу." in leads[0].text and "г. " in leads[0].text
    assert all(x.competitors is not None for x in leads)  # сколько юристов уже ответили
    await ready(env, ANN, "lawyer")
    await ready(env, BOB, "realtor")
    owner_saw = []

    async def owner(lead, *, quiet=False):
        owner_saw.append(lead)
        return False

    from leadhunter.sources.pravoved import PravovedSource
    assert PravovedSource.human  # ночью, вне WORK_HOURS, не опрашивается
    x = leads[0]
    x.text += " Наследство: хочу продать квартиру."  # слова риелтора, но вопрос задан юристу
    x.found_at = datetime.now(timezone.utc)
    await env.hub.wrap(owner)(x)
    assert owner_saw == []  # владельцу вопросы юристам не идут
    cur = await env.db.conn.execute("SELECT client_id FROM client_leads WHERE source = 'pravoved'")
    assert [r[0] for r in await cur.fetchall()] == [ANN]


async def test_pravoved_reaches_legal_profile_without_word_lawyer(env):
    await ready(env, ANN, "realtor")
    await env.store.set_profile(ANN, niche="", title="Списание долгов", profile="Помогаю гражданам списать долги через банкротство.",
                                topic={"долг": "банкротство"}, phrases=[])
    x = lead("Вопрос юристу. Как списать долг по кредиту, если нечем платить? Нужна помощь.", "9", "pravoved")
    assert await env.hub.handle(x) == 1


def test_pravoved_audience_is_lawyers_only():
    from leadhunter.niches import NICHES
    from leadhunter.saas.hub import AUDIENCE
    hit = {n.key for n in NICHES.values()
           if any(w in f"{n.title} {n.profile} {' '.join(n.topic)}".lower() for w in AUDIENCE["pravoved"])}
    assert hit == {"lawyer"}
    assert not any(w in "помощь в оформлении государственных субсидий" for w in AUDIENCE["pravoved"])


async def test_no_card_when_ai_did_not_answer(env):
    """ИИ упёрся в лимит: по одним словам клиент получил бы чужой заказ и потерял пробный лид."""
    await ready(env, ANN, "lawyer")

    class Silent(FakeLLM):
        async def classify(self, text, profile, good=(), bad=()):
            return None

    env.deps.llm = Silent()
    assert await env.hub.handle(lead(LAW, "1")) == 0
    env.deps.llm = FakeLLM()
    assert await env.hub.handle(lead(LAW + " Срочно.", "2")) == 1


async def test_taken_orders_are_not_sent(env):
    """Заказ, на который откликнулась толпа или который висит сутки, клиенту не нужен."""
    await ready(env, ANN, "lawyer")
    crowded, old, free = lead(LAW, "1", "kwork"), lead(LAW + " Второй.", "2", "kwork"), lead(LAW + " Третий.", "3", "kwork")
    crowded.competitors, free.competitors = 25, 2
    old.found_at = datetime.now(timezone.utc) - timedelta(hours=30)
    assert [await env.hub.handle(x) for x in (crowded, old, free)] == [0, 0, 1]
    from leadhunter.saas.bot import format_lead
    cur = await env.db.conn.execute("SELECT * FROM client_leads WHERE client_id = ?", (ANN,))
    card = format_lead(await cur.fetchone())
    assert "🔥" in card and "уже откликнулись: 2" in card


async def test_order_that_got_crowded_is_not_replayed(env):
    await ready(env, ANN, "realtor")  # юриста пока нет: запись только запоминается
    x = lead(LAW, "1", "kwork")
    x.competitors = 1
    await env.hub.handle(x)
    later = lead(LAW, "1", "kwork")
    later.competitors = 40
    await env.hub.handle(later)
    await ready(env, BOB, "lawyer")
    await asyncio.gather(*env.hub._tasks)
    cur = await env.db.conn.execute("SELECT count(*) FROM client_leads WHERE client_id = ?", (BOB,))
    assert (await cur.fetchone())[0] == 0


async def test_unrated_lead_is_retried_when_ai_is_back(env):
    await ready(env, ANN, "lawyer")

    class Silent(FakeLLM):
        async def classify(self, text, profile, good=(), bad=()):
            return None

    env.deps.llm = Silent()
    assert await env.hub.handle(lead(LAW, "1")) == 0
    env.deps.llm = FakeLLM()
    assert await env.hub.handle(lead(LAW, "1")) == 1  # тот же заказ в следующем обходе
    assert await env.hub.handle(lead(LAW, "1")) == 0


async def test_waiting_lead_is_dropped_when_order_gets_taken_or_old(env):
    await ready(env, ANN, "lawyer")
    for i in range(2):  # пробные кончились
        assert await env.hub.handle(lead(f"{LAW} Заказ номер {i}.", f"t{i}", "kwork")) == 1
    a, b = lead(LAW + " Ждущий первый.", "w1", "kwork"), lead(LAW + " Ждущий второй.", "w2", "kwork")
    a.competitors = 1
    assert await env.hub.handle(a) == 1 and await env.hub.handle(b) == 1
    assert await env.store.waiting_count(ANN) == 2
    crowded = lead(LAW + " Ждущий первый. Цена изменена.", "w1", "kwork")  # текст поправили, откликов стало много
    crowded.competitors = 30
    await env.hub.handle(crowded)
    assert await env.store.waiting_count(ANN) == 1 and not env.hub._recent.get(content_hash(a.full_text))
    await env.db.conn.execute("UPDATE client_leads SET found_at = '2020-01-01T00:00:00+00:00' WHERE external_id = 'w2'")
    await env.store.extend_paid(ANN, 30)
    assert await env.hub.flush(await env.store.get(ANN)) == 0 and await env.store.waiting_count(ANN) == 0


def test_pravoved_answers_are_not_read_from_title():
    from leadhunter.sources.pravoved import parse_pravoved_html
    card = ('<article><a href="/question/1/" class="QuestionListItem_title__x">12 ответчиков по одному иску</a>'
            '<div class="QuestionListItem_text__x">Что делать?</div></article>')
    assert parse_pravoved_html(card)[0].competitors is None


async def test_replay_keeps_scored_leads_when_ai_is_down(env):
    class Silent(FakeLLM):
        async def classify(self, text, profile, good=(), bad=()):
            return None

    env.deps.llm = Silent()
    now = datetime.now(timezone.utc)
    order = Lead("kwork", "1", "Нужен сайт для салона, сделать лендинг под ключ, бюджет 30000", found_at=now)
    firm = Lead("yandex_maps", "2", "Салон красоты «Лотос», Казань. Сайта нет, телефон +7 900 000-00-00", found_at=now - timedelta(hours=2),
                preset_score=7)
    env.hub._recent = {"a": order, "b": firm}
    await ready(env, ANN, "web")
    await asyncio.gather(*env.hub._tasks)
    cur = await env.db.conn.execute("SELECT source FROM client_leads WHERE client_id = ?", (ANN,))
    assert [r[0] for r in await cur.fetchall()] == ["yandex_maps"]


async def test_stale_waiting_leads_are_not_promised(env):
    """Время заказа хранится в UTC (биржи отдают московское), устаревший из очереди не обещаем."""
    from zoneinfo import ZoneInfo
    await ready(env, ANN, "lawyer")
    for i in range(3):
        x = lead(f"{LAW} Заказ номер {i}.", f"t{i}", "kwork")
        x.found_at = datetime.now(ZoneInfo("Europe/Moscow")) - timedelta(hours=22)
        assert await env.hub.handle(x) == 1
    cur = await env.db.conn.execute("SELECT found_at FROM client_leads WHERE external_id = 't2'")
    assert (await cur.fetchone())[0].endswith("+00:00")
    assert await env.hub.waiting_count(ANN) == 1
    env.hub.fresh.board_max_age_hours = 21
    assert await env.hub.waiting_count(ANN) == 0


async def test_stats_show_funnel_by_source(env):
    await ready(env, ANN, "lawyer")
    assert "пока не было" in env.texts(await env.say("/stats", ANN))
    for i, src in enumerate(("kwork", "kwork", "weblancer")):
        assert await env.hub.handle(lead(f"{LAW} Заказ номер {i}.", f"s{i}", src)) == 1
        await env.store.extend_paid(ANN, 30)
    await env.hub.flush(await env.store.get(ANN))
    cur = await env.db.conn.execute("SELECT id FROM client_leads WHERE client_id = ? ORDER BY id", (ANN,))
    a, b, c = [r[0] for r in await cur.fetchall()]
    await env.tap(f"cl:s:{a}:deal", ANN)
    calls = await env.tap(f"cl:s:{b}:replied", ANN)
    rows = next(d for n, d in calls if n == "EditMessageReplyMarkup")["reply_markup"]["inline_keyboard"]
    assert rows[0][1]["text"] == "• 💬 Ответили •" and len(rows[1]) == 2
    await env.tap(f"cl:s:{c}:contacted", ANN)
    text = env.texts(await env.say("/stats", ANN))
    assert "Пришло лидов: 3" in text and "Написал: 3 (100%)" in text and "Ответили: 2 (67%)" in text and "Сделки: 1 (33%)" in text
    assert "kwork: 2 → 2 → 2 → 1" in text and "weblancer: 1 → 1 → 0 → 0" in text
    assert "пока не было" in env.texts(await env.say("/stats", BOB))  # чужие итоги не видны
    assert "ответили: 2" in env.texts(await env.say("/me", ANN))


async def test_business_change_is_limited_per_day(env):
    env.deps.extra["saas"].changes_per_day = 2
    await ready(env, ANN, "lawyer")
    await env.tap("cl:n:web", ANN)
    calls = await env.tap("cl:n:repair", ANN)
    assert "предел на сутки" in str(calls) and (await env.store.get(ANN)).niche == "web"
    await env.say("/niche", ANN)
    assert "предел на сутки" in env.texts(await env.say("Делаю сайты для стоматологий и клиник", ANN))
    await env.db.conn.execute("UPDATE clients SET changed_on = '2020-01-01' WHERE user_id = ?", (ANN,))
    await env.tap("cl:n:repair", ANN)  # новый день — снова можно
    assert (await env.store.get(ANN)).niche == "repair"
    await ready(env, BOB, "lawyer")  # чужой предел не мешает
    assert (await env.store.get(BOB)).niche == "lawyer"


async def test_terms_link_is_shown(env):
    assert "политику" not in env.texts(await env.say("/start", ANN))
    env.deps.extra["saas"].terms_url = "https://example.com/terms"
    assert "https://example.com/terms" in env.texts(await env.say("/start", BOB))
    assert "https://example.com/terms" in env.texts(await env.say("/help", BOB))


async def test_database_backup_keeps_last_copies(tmp_path):
    import sqlite3
    db = Database(str(tmp_path / "leads.db"))
    await db.connect()
    store = ClientStore(db)
    await store.init()
    await store.upsert(ANN, "Аня")
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    await db.conn.execute("UPDATE clients SET name = 'черновик'")  # незавершённая запись: копия её не сохраняет и не ломается
    paths = [await db.backup(keep=2, now=now + timedelta(days=i)) for i in range(3)]
    await db.conn.rollback()
    cur = await db.conn.execute("SELECT name FROM clients")
    assert (await cur.fetchone())[0] == "Аня"
    left = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert left == ["leads-20260102-000000.db", "leads-20260103-000000.db"]
    assert sqlite3.connect(paths[-1]).execute("SELECT name FROM clients").fetchone()[0] == "Аня"
    await db.close()
