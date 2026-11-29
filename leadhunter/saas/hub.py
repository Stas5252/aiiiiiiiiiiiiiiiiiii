"""Раздача записи из источника клиентам. Владелец получает лиды прежним конвейером, клиенты — здесь:
общий дедуп → свежесть → для каждого клиента словарь его ниши → ИИ с его профилем → карточка."""
import asyncio
import dataclasses
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from ..db import content_hash
from .. import freshness
from ..extract import extract_budget, extract_contacts
from ..geo import canonical, geo_allows
from ..models import Lead
from ..scoring import Keywords, score_text
from .store import Client, ClientStore

log = logging.getLogger(__name__)


class Unrated(Exception):
    """ИИ не ответил (лимит, сбой): запись надо оценить позже, а не потерять."""

# Заявка с лендинга владельца — только его
OWNER_ONLY = ("landing",)
# Источники, которые опрашиваются только ради клиентов: владельцу их записи не показываем
CLIENTS_ONLY = ("pravoved",)
# Запись такого источника — обращение к одной профессии: другим клиентам её не предлагаем, даже если слова совпали
AUDIENCE = {"pravoved": ("юрист", "адвокат", "юридич", "правов", "банкрот", "арбитраж", "нотари")}
# Источник сам решил, что это лид: компания без сайта или с проблемами на сайте. Подходит только тем, кто делает сайты
PRESET_NICHE = "web"
MIN_TEXT = 15
RECENT = 500  # столько последних записей помним, чтобы новый клиент получил лиды сразу, а не ждал новых заказов
Deliver = Callable[[Client, int], Awaitable[bool]]


def _city(name: str) -> str:
    """Город в едином виде по названию целиком: «г. Тула» и «Тула» — одно и то же, «Ростов Великий» — не Ростов-на-Дону."""
    return canonical(re.sub(r"^\s*(?:(?:г|гор)\.\s*|(?:г|гор|город)\s+)", "", name, flags=re.I))


class ClientAI:
    """ИИ для клиентов: тот же ключ, что у владельца, но свой часовой счётчик. Ключ сменили в /setup — подхватывает."""

    def __init__(self, get_owner_llm, per_hour: int):
        self.get_owner_llm, self.per_hour = get_owner_llm, per_hour
        self._source = self._own = None

    def __call__(self):
        source = self.get_owner_llm()
        if source is not self._source:
            self._source, self._own = source, (source.clone(self.per_hour) if source is not None else None)
        return self._own


class Hub:
    def __init__(self, store: ClientStore, get_llm, deliver: Deliver | None = None, *, trial_leads: int = 10, threshold: int = 5,
                 llm_min_score: int = 2, max_age_hours: int = 48,
                 max_bids: int = 10, board_hours: float = 24):
        self.store = store
        self.get_llm = get_llm  # функция: ключ ИИ меняется без перезапуска
        self.deliver = deliver
        self.trial_leads = trial_leads
        self.threshold = threshold
        self.llm_min_score = llm_min_score
        self.max_age = timedelta(hours=max_age_hours)
        # заказ, на который уже откликнулась толпа или который давно висит, клиенту не продать — такие не показываем
        self.fresh = freshness.Freshness(board_max_age_hours=board_hours, max_competitors=max_bids)
        # Необязательный хук: клиент получил последний пробный лид
        self.on_trial_end: Callable[[Client], Awaitable[None]] | None = None
        self.flush_pause = 0.05  # между карточками, чтобы Telegram не ограничил бота
        self._recent: dict[str, Lead] = {}  # отпечаток текста -> запись, в порядке появления
        self._tasks: set[asyncio.Task] = set()
        self._locks: dict[int, asyncio.Lock] = {}  # источники работают параллельно: счётчик пробных — по одному

    def wrap(self, owner_handle):
        """Обёртка над конвейером владельца: источник вызывает её вместо pipeline.handle."""
        async def handle(lead: Lead, *, quiet: bool = False) -> bool:
            found = False if lead.source in CLIENTS_ONLY else await owner_handle(lead, quiet=quiet)
            try:
                # quiet считает лиды владельца за один обход; клиентам карточки идут независимо от него
                await self.handle(lead)
            except Exception:
                log.exception("раздача клиентам: %s/%s", lead.source, lead.external_id)
            return found
        return handle

    async def handle(self, lead: Lead, *, quiet: bool = False) -> int:
        """Возвращает, скольким клиентам запись сохранена как лид."""
        if lead.source.split(":")[0] in OWNER_ONLY:
            return 0
        preset = lead.preset_score is not None
        if len(lead.full_text) < MIN_TEXT:
            return 0
        # Закрытые чаты, куда вступил владелец: переписку оттуда посторонним не пересылаем
        if lead.source == "telegram" and not lead.extra.get("public"):
            return 0
        found = lead.found_at if lead.found_at.tzinfo else lead.found_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - found > self.max_age:
            return 0
        if not freshness.check(lead, self.fresh)[0]:
            # откликов набралось: заказ не нужен ни новым клиентам, ни тем, у кого он ждёт оплаты.
            # Текст заказа могли поправить — ищем прежнюю копию по номеру, а не по тексту
            same = [k for k, v in self._recent.items() if (v.source, v.external_id) == (lead.source, lead.external_id)]
            for key in {*same, content_hash(lead.full_text)}:
                self._recent.pop(key, None)
                await self.store.forget(key)
            await self.store.drop_taken(lead.source, lead.external_id)
            return 0
        try:
            return await self._share(lead, preset, quiet)
        finally:
            # запоминаем после раздачи: иначе фоновый повтор для нового клиента перехватил бы запись на полпути
            # источник показал запись снова — помним последнее появление, а вытесняем давно не встречавшиеся
            # запись остаётся под первым номером: копия того же текста из другого чата не должна стать вторым лидом
            first = self._recent.pop(key := content_hash(lead.full_text), None)
            self._recent[key] = lead if first is None else dataclasses.replace(
                first, found_at=lead.found_at, competitors=first.competitors if lead.competitors is None else lead.competitors)
            if len(self._recent) > RECENT:
                del self._recent[next(iter(self._recent))]
            try:
                kept = self._recent[key]
                data = {**dataclasses.asdict(kept), "found_at": kept.found_at.isoformat()}
                await self.store.remember(key, json.dumps(data, ensure_ascii=False, default=str), self.max_age)
            except Exception:
                log.exception("недавняя запись %s/%s не сохранена", lead.source, lead.external_id)

    async def load(self) -> int:
        """После перезапуска: вернуть в память недавние записи из базы."""
        for key, data in await self.store.recent(RECENT):
            try:
                d = json.loads(data)
                self._recent[key] = Lead(**{**d, "found_at": datetime.fromisoformat(d["found_at"])})
            except Exception:
                log.warning("недавняя запись %s не прочиталась", key)
        return len(self._recent)

    async def close(self) -> None:
        """Остановка бота: фоновые подборы не должны писать в закрытую базу."""
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _share(self, lead: Lead, preset: bool, quiet: bool) -> int:
        clients = [c for c in await self.store.active() if not preset or c.niche == PRESET_NICHE]
        if not clients:
            return 0  # запись не помечаем: появится клиент — свежие записи ему ещё пригодятся
        if not await self.store.mark_seen(lead.source, lead.external_id):
            return 0
        # тот же текст, разосланный по чатам с разными ссылками, — одна запись
        if not await self.store.mark_seen("hash", content_hash(lead.full_text)):
            return 0
        contact = lead.contact or extract_contacts(lead.text)
        saved, unrated = 0, False
        for client in clients:
            try:
                saved += await self._for_client(client, lead, contact, quiet)
            except Unrated:
                unrated = True
            except Exception:
                log.exception("клиент %s: %s/%s", client.user_id, lead.source, lead.external_id)
        if unrated:
            # источник покажет запись снова — оценим, когда ИИ заработает; кто её уже получил, второй раз не получит
            await self.store.unmark_seen(lead.source, lead.external_id)
            await self.store.unmark_seen("hash", content_hash(lead.full_text))
        return saved

    async def replay(self, client: Client, limit: int | None = None) -> int:
        """Новому клиенту (или после смены дела) — подходящие записи из недавних, от свежих к старым."""
        if client.paused or client.blocked:
            return 0  # на паузе лиды не подбираем: иначе после /resume пришла бы пачка
        limit, saved, ai_down = limit or max(self.trial_leads, 5), 0, False

        def found_at(lead: Lead) -> datetime:
            return lead.found_at if lead.found_at.tzinfo else lead.found_at.replace(tzinfo=timezone.utc)

        for lead in sorted(self._recent.values(), key=found_at, reverse=True):
            if saved >= limit:
                break
            if datetime.now(timezone.utc) - found_at(lead) > self.max_age:
                continue
            if lead.preset_score is not None and client.niche != PRESET_NICHE:
                continue
            if not freshness.check(lead, self.fresh)[0]:
                continue
            if ai_down and lead.preset_score is None:
                continue  # ИИ недоступен: идут только записи с готовой оценкой (компании с карт)
            try:
                saved += await self._for_client(client, lead, lead.contact or extract_contacts(lead.text), False)
            except Unrated:
                ai_down = True
            except Exception:
                log.exception("клиент %s: повтор %s/%s", client.user_id, lead.source, lead.external_id)
        return saved

    def replay_later(self, client: Client) -> None:
        """То же в фоне: оценка ИИ занимает время, а бот должен отвечать сразу."""
        task = asyncio.create_task(self.replay(client), name=f"saas-replay-{client.user_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _for_client(self, client: Client, lead: Lead, contact: str, quiet: bool) -> int:
        if await self.store.has_lead(client.user_id, lead.source, lead.external_id):
            return 0
        audience = AUDIENCE.get(lead.source)
        if audience and not any(w in f"{client.title} {client.profile} {' '.join(client.topic)}".lower() for w in audience):
            return 0
        allowed = [c.strip() for c in client.geo.split(",") if c.strip()]
        meta = lead.extra.get("meta")
        city = meta.get("city") if isinstance(meta, dict) else None
        if allowed and city:
            # у компании с карт город известен точно — по тексту его искать нельзя: неузнанный город прошёл бы
            if _city(str(city)) not in {_city(a) for a in allowed}:
                return 0
        elif not geo_allows(lead.full_text, allowed):
            return 0
        if lead.preset_score is not None:
            return await self._save(client, lead, contact, quiet, {"score": lead.preset_score, "service": "сайт"})
        res = score_text(lead.full_text, Keywords(topic=dict(client.topic)), intent_implied=lead.intent_implied)
        if not res.topic:
            return 0  # ни одного слова по теме клиента — ИИ не тратим
        service = res.services[0] if res.services else ""
        fields = {"score": res.score, "service": service, "budget": extract_budget(lead.full_text)}
        llm = self.get_llm()
        if llm:
            if res.score < self.llm_min_score:
                return 0
            verdict = await llm.classify(
                lead.full_text, client.profile, await self.store.examples(client.user_id, "deal"),
                await self.store.examples(client.user_id, "spam"))
            if verdict is None:
                # ИИ не ответил (лимит, сбой): по одним словам клиенту пришёл бы мусор и съел пробный лид
                log.info("клиент %s: %s/%s без оценки ИИ — не отправляем", client.user_id, lead.source, lead.external_id)
                raise Unrated
            if not verdict.is_lead:
                return 0
            # «service» в ответе ИИ — из списка услуг владельца; у клиента услугу называет его словарь
            fields = {"score": verdict.score, "service": service, "budget": verdict.budget or fields["budget"],
                      "summary": verdict.summary, "urgency": verdict.urgency, "draft": verdict.reply_draft,
                      "why": verdict.why}
        return await self._save(client, lead, contact, quiet, fields)

    async def _save(self, client: Client, lead: Lead, contact: str, quiet: bool, fields: dict) -> int:
        if fields["score"] < self.threshold:
            return 0
        copy = Lead(lead.source, lead.external_id, lead.text, lead.url, lead.title, lead.author, contact, lead.found_at,
                    competitors=lead.competitors)
        async with self._lock(client.user_id):
            fresh = await self.store.get(client.user_id)
            # пока шла оценка, клиент сменил дело или города — лид подобран под то, чего уже нет
            if fresh is None or (fresh.profile, fresh.topic, fresh.geo) != (client.profile, client.topic, client.geo):
                return 0
            # один заказ на двух биржах — одна карточка
            if await self.store.has_title(client.user_id, lead.title, lead.source):
                return 0
            lead_id = await self.store.save_lead(client.user_id, copy, **fields)
        if lead_id is None:
            return 0
        if not quiet:
            await self.send(client, lead_id)
        return 1

    async def send(self, client: Client, lead_id: int) -> bool:
        """Карточка клиенту. Не ушла (бот заблокирован, сбой, кончились пробные) — лид остаётся ждать."""
        if self.deliver is None:
            return False
        async with self._lock(client.user_id):
            fresh = await self.store.get(client.user_id)  # счётчик и блокировка — из базы, а не из снимка
            if fresh is None or fresh.blocked or fresh.paused or not fresh.can_receive(self.trial_leads):
                return False
            try:
                ok = await self.deliver(fresh, lead_id)
            except Exception:
                log.exception("карточка клиенту %s не ушла", client.user_id)
                return False
            if not ok:
                return False
            await self.store.mark_shown(lead_id, client.user_id)
            client.delivered = fresh.delivered + 1
            if self.on_trial_end and not fresh.paid() and client.delivered == self.trial_leads:
                try:
                    await self.on_trial_end(fresh)
                except Exception:
                    log.exception("сообщение о конце пробного периода клиенту %s не ушло", client.user_id)
            return True

    def _lock(self, client_id: int) -> asyncio.Lock:
        return self._locks.setdefault(client_id, asyncio.Lock())

    async def reconfigure(self, client_id: int, apply: Callable[[], Awaitable[None]], *, drop: bool = True) -> None:
        """Смена настроек клиента одним шагом: очередь под старые настройки удаляется и новые записываются под тем же
        замком, что отправка и сохранение лидов. Лид под новые настройки в удаление уже не попадёт."""
        async with self._lock(client_id):
            if drop:
                await self.store.drop_waiting(client_id)
            await apply()

    async def waiting_count(self, client_id: int) -> int:
        """Сколько лидов ждёт клиента. Заказ, который успел устареть в очереди, уже не «свободный» — его не обещаем."""
        await self.store.drop_stale(client_id, datetime.now(timezone.utc) - timedelta(hours=self.fresh.board_max_age_hours))
        return await self.store.waiting_count(client_id)

    async def flush(self, client: Client, batch: int = 20) -> int:
        """Досылает все ждущие лиды, пока хватает пробных или оплачен доступ."""
        sent = 0
        await self.waiting_count(client.user_id)  # устаревшие заказы из очереди убираются
        while rows := await self.store.waiting(client.user_id, batch):
            for row in rows:
                if not await self.send(client, row["id"]):
                    return sent
                sent += 1
                await asyncio.sleep(self.flush_pause)
        return sent
