import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..db import Database
from .. import freshness
from ..models import Lead

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    user_id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', niche TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '', profile TEXT NOT NULL DEFAULT '', topic TEXT NOT NULL DEFAULT '{}',
    phrases TEXT NOT NULL DEFAULT '[]', geo TEXT NOT NULL DEFAULT '', paused INTEGER NOT NULL DEFAULT 0,
    blocked INTEGER NOT NULL DEFAULT 0, delivered INTEGER NOT NULL DEFAULT 0, paid_until TEXT,
    nudges INTEGER NOT NULL DEFAULT 0, nudged_at TEXT, warned_for TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS client_leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT, client_id INTEGER NOT NULL,
    source TEXT NOT NULL, external_id TEXT NOT NULL, url TEXT, title TEXT, text TEXT, author TEXT, contact TEXT,
    score INTEGER NOT NULL, summary TEXT, service TEXT, budget TEXT, urgency TEXT, draft TEXT, why TEXT,
    status TEXT NOT NULL DEFAULT 'new', shown INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
    UNIQUE (client_id, source, external_id)
);
CREATE INDEX IF NOT EXISTS client_leads_client ON client_leads(client_id, created_at);
CREATE TABLE IF NOT EXISTS client_payments (
    charge_id TEXT PRIMARY KEY, client_id INTEGER NOT NULL, stars INTEGER NOT NULL, days INTEGER NOT NULL, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS client_recent (key TEXT PRIMARY KEY, data TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS client_seen (
    source TEXT NOT NULL, external_id TEXT NOT NULL, seen_at TEXT NOT NULL, PRIMARY KEY (source, external_id)
);
"""
# Столбцы, которых не было в прошлых версиях: дописываются в готовую базу
NEW_COLUMNS = {
    "clients": {"nudges": "INTEGER NOT NULL DEFAULT 0", "nudged_at": "TEXT", "warned_for": "TEXT",
                "changes": "INTEGER NOT NULL DEFAULT 0", "changed_on": "TEXT"},  # смены дела за день changed_on
    "client_payments": {"until": "TEXT", "refunded": "INTEGER NOT NULL DEFAULT 0"},  # until — конец срока, который дала оплата
    "client_leads": {"shown_at": "TEXT", "found_at": "TEXT", "bids": "INTEGER"},  # bids — сколько уже откликнулось
}
SAME_ORDER = timedelta(days=7)  # дольше один заказ на двух биржах не живёт: позже такой же заголовок — уже новый заказ
STATUSES = ("new", "contacted", "replied", "deal", "spam")


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Client:
    user_id: int
    name: str = ""
    niche: str = ""
    title: str = ""
    profile: str = ""
    topic: dict[str, str] = field(default_factory=dict)
    phrases: list[str] = field(default_factory=list)
    geo: str = ""
    paused: bool = False
    blocked: bool = False
    delivered: int = 0
    paid_until: datetime | None = None
    nudges: int = 0
    nudged_at: datetime | None = None
    warned_for: str = ""

    @property
    def ready(self) -> bool:
        """Профиль заполнен — можно подбирать лиды."""
        return bool(self.profile and self.topic)

    def paid(self, now: datetime | None = None) -> bool:
        return self.paid_until is not None and self.paid_until > (now or _now())

    def can_receive(self, trial_leads: int) -> bool:
        return self.paid() or self.delivered < trial_leads


def _client(row) -> Client:
    until = datetime.fromisoformat(row["paid_until"]) if row["paid_until"] else None
    return Client(row["user_id"], row["name"], row["niche"], row["title"], row["profile"], json.loads(row["topic"]),
                  json.loads(row["phrases"]), row["geo"], bool(row["paused"]), bool(row["blocked"]), row["delivered"], until,
                  row["nudges"], datetime.fromisoformat(row["nudged_at"]) if row["nudged_at"] else None, row["warned_for"] or "")


def _title_key(title: str) -> str:
    """Заголовок без хвоста «(Бюджет: …)», регистра и знаков — чтобы сравнивать один заказ с разных бирж."""
    return re.sub(r"[^a-zа-яё0-9]+", "", re.sub(r"\(\s*бюджет[^)]*\)", "", title.lower()))


class ClientStore:
    def __init__(self, db: Database):
        self.db = db
        self._paying = asyncio.Lock()  # продления идут по одному: два одновременных не затрут друг друга

    async def init(self) -> None:
        await self.db.conn.executescript(SCHEMA)
        for table, columns in NEW_COLUMNS.items():
            cur = await self.db.conn.execute(f"PRAGMA table_info({table})")
            have = {r[1] for r in await cur.fetchall()}
            for col, typ in columns.items():
                if col not in have:
                    await self.db.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        await self.db.conn.commit()

    async def get(self, user_id: int) -> Client | None:
        cur = await self.db.conn.execute("SELECT * FROM clients WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        return _client(row) if row else None

    async def all(self) -> list[Client]:
        cur = await self.db.conn.execute("SELECT * FROM clients ORDER BY created_at")
        return [_client(r) for r in await cur.fetchall()]

    async def active(self) -> list[Client]:
        return [c for c in await self.all() if c.ready and not c.paused and not c.blocked]

    async def upsert(self, user_id: int, name: str = "") -> Client:
        await self.db.conn.execute(
            "INSERT INTO clients (user_id, name, created_at) VALUES (?, ?, ?) ON CONFLICT(user_id) DO NOTHING",
            (user_id, name, _now().isoformat()))
        await self.db.conn.commit()
        return await self.get(user_id)

    async def take_change(self, user_id: int, limit: int) -> bool:
        """Занимает одну смену дела на сегодня. False — дневной лимит исчерпан."""
        today = _now().date().isoformat()
        cur = await self.db.conn.execute(
            "UPDATE clients SET changes = CASE WHEN changed_on = ? THEN changes + 1 ELSE 1 END, changed_on = ? "
            "WHERE user_id = ? AND (changed_on IS NOT ? OR changes < ?)", (today, today, user_id, today, limit))
        await self.db.conn.commit()
        return cur.rowcount > 0

    async def set_profile(self, user_id: int, *, niche: str, title: str, profile: str, topic: dict[str, str],
                          phrases: list[str]) -> None:
        await self.db.conn.execute(
            "UPDATE clients SET niche = ?, title = ?, profile = ?, topic = ?, phrases = ? WHERE user_id = ?",
            (niche, title, profile, json.dumps(topic, ensure_ascii=False), json.dumps(phrases, ensure_ascii=False), user_id))
        await self.db.conn.commit()

    async def set_flag(self, user_id: int, flag: str, value: bool) -> None:
        assert flag in ("paused", "blocked")
        await self.db.conn.execute(f"UPDATE clients SET {flag} = ? WHERE user_id = ?", (int(value), user_id))
        await self.db.conn.commit()

    async def set_geo(self, user_id: int, geo: str) -> None:
        await self.db.conn.execute("UPDATE clients SET geo = ? WHERE user_id = ?", (geo, user_id))
        await self.db.conn.commit()

    async def _extend(self, user_id: int, days: int) -> datetime | None:
        cur = await self.db.conn.execute("SELECT paid_until FROM clients WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        if row is None:
            return None
        current = datetime.fromisoformat(row[0]) if row[0] else _now()
        until = max(current, _now()) + timedelta(days=days)
        await self.db.conn.execute("UPDATE clients SET paid_until = ? WHERE user_id = ?", (until.isoformat(), user_id))
        return until

    async def extend_paid(self, user_id: int, days: int) -> datetime | None:
        """Продлевает доступ на days дней от сегодня или от конца оплаченного срока — что позже."""
        async with self._paying:
            until = await self._extend(user_id, days)
            await self.db.conn.commit()
            return until

    async def add_payment(self, charge_id: str, client_id: int, stars: int, days: int) -> datetime | None:
        """Платёж и продление записываются вместе: либо оба, либо ничего. Повтор того же платежа от Telegram — None."""
        async with self._paying:
            try:
                cur = await self.db.conn.execute(
                    "INSERT OR IGNORE INTO client_payments (charge_id, client_id, stars, days, at) VALUES (?, ?, ?, ?, ?)",
                    (charge_id, client_id, stars, days, _now().isoformat()))
                if cur.rowcount == 0:
                    return None
                until = await self._extend(client_id, days)
                if until is None:
                    raise LookupError(f"клиента {client_id} нет")
                await self.db.conn.execute("UPDATE client_payments SET until = ? WHERE charge_id = ?", (until.isoformat(), charge_id))
                await self.db.conn.execute("UPDATE clients SET nudges = 0, nudged_at = NULL WHERE user_id = ?", (client_id,))
                await self.db.conn.commit()
                return until
            except BaseException:
                await self.db.conn.rollback()
                raise

    async def refund(self, charge_id: str) -> tuple[int, datetime | None] | None:
        """Отметить оплату возвращённой: (звёзд, до какого дня остался доступ) или None, если такой оплаты нет.
        Запись остаётся: повтор уведомления от Telegram не откроет доступ заново. Из срока вычитается только
        неиспользованный остаток этой оплаты — доступ, выданный владельцем после неё, не трогаем."""
        async with self._paying:
            cur = await self.db.conn.execute(
                "SELECT client_id, stars, days, until, at FROM client_payments WHERE charge_id = ? AND refunded = 0", (charge_id,))
            row = await cur.fetchone()
            client = await self.get(row[0]) if row else None
            if client is None:
                return None
            now = _now()
            end = datetime.fromisoformat(row[3]) if row[3] else datetime.fromisoformat(row[4]) + timedelta(days=row[2])
            unused = min(timedelta(days=row[2]), max(end - now, timedelta(0)))
            until = client.paid_until - unused if client.paid_until else None
            if until is not None and until <= now:
                until = None
            await self.db.conn.execute("UPDATE client_payments SET refunded = 1 WHERE charge_id = ?", (charge_id,))
            await self.db.conn.execute("UPDATE clients SET paid_until = ? WHERE user_id = ?",
                                       (until.isoformat() if until else None, client.user_id))
            # сроки более поздних оплат сдвигаются вместе с доступом
            await self.db.conn.execute(
                "UPDATE client_payments SET until = ? WHERE client_id = ? AND refunded = 0 AND until > ?",
                (until.isoformat() if until else None, client.user_id, end.isoformat()))
            await self.db.conn.commit()
            return row[1], until

    async def last_payment(self, client_id: int) -> tuple[str, int] | None:
        """(номер платежа, звёзд) последней невозвращённой оплаты клиента."""
        cur = await self.db.conn.execute(
            "SELECT charge_id, stars FROM client_payments WHERE client_id = ? AND refunded = 0 ORDER BY at DESC LIMIT 1",
            (client_id,))
        row = await cur.fetchone()
        return (row[0], row[1]) if row else None

    async def remember(self, key: str, data: str, keep: timedelta) -> None:
        """Недавняя запись источника — чтобы новый клиент получил лиды и после перезапуска бота."""
        now = _now()
        await self.db.conn.execute("INSERT OR REPLACE INTO client_recent (key, data, at) VALUES (?, ?, ?)", (key, data, now.isoformat()))
        await self.db.conn.execute("DELETE FROM client_recent WHERE at < ?", ((now - keep).isoformat(),))
        await self.db.conn.commit()

    async def forget(self, key: str) -> None:
        await self.db.conn.execute("DELETE FROM client_recent WHERE key = ?", (key,))
        await self.db.conn.commit()

    async def drop_taken(self, source: str, external_id: str) -> None:
        """Заказ набрал слишком много откликов: у кого он ещё не показан — убрать из очереди."""
        await self.db.conn.execute(
            "DELETE FROM client_leads WHERE source = ? AND external_id = ? AND shown = 0", (source, external_id))
        await self.db.conn.commit()

    async def drop_stale(self, client_id: int, before: datetime) -> None:
        """Непоказанные заказы с бирж, которые появились раньше `before`."""
        await self.db.conn.execute(
            "DELETE FROM client_leads WHERE client_id = ? AND shown = 0 AND found_at IS NOT NULL AND found_at < ?",
            (client_id, before.isoformat()))
        await self.db.conn.commit()

    async def recent(self, limit: int) -> list[tuple[str, str]]:
        cur = await self.db.conn.execute("SELECT key, data FROM client_recent ORDER BY at DESC LIMIT ?", (limit,))
        return list(reversed(await cur.fetchall()))

    async def last_leads(self, client_id: int, limit: int = 10) -> list:
        cur = await self.db.conn.execute(
            "SELECT * FROM client_leads WHERE client_id = ? AND shown = 1 ORDER BY shown_at DESC, id DESC LIMIT ?",
            (client_id, limit))
        return list(await cur.fetchall())

    async def payments(self) -> tuple[int, int]:
        """(сколько оплат, сколько звёзд всего)."""
        cur = await self.db.conn.execute("SELECT COUNT(*), COALESCE(SUM(stars), 0) FROM client_payments WHERE refunded = 0")
        row = await cur.fetchone()
        return row[0], row[1]

    async def nudged(self, client_id: int, *, count: bool = True) -> None:
        await self.db.conn.execute("UPDATE clients SET nudges = nudges + ?, nudged_at = ? WHERE user_id = ?",
                                   (int(count), _now().isoformat(), client_id))
        await self.db.conn.commit()

    async def warned(self, client_id: int, mark: str) -> None:
        await self.db.conn.execute("UPDATE clients SET warned_for = ? WHERE user_id = ?", (mark, client_id))
        await self.db.conn.commit()

    async def phrases(self) -> list[str]:
        """Фразы поиска всех активных клиентов без повторов."""
        seen: dict[str, None] = {}
        for c in await self.active():
            for p in c.phrases:
                seen.setdefault(p.strip().lower())
        seen.pop("", None)
        return list(seen)

    # --- лиды ---
    async def mark_seen(self, source: str, external_id: str) -> bool:
        cur = await self.db.conn.execute(
            "INSERT OR IGNORE INTO client_seen (source, external_id, seen_at) VALUES (?, ?, ?)",
            (source, external_id, _now().isoformat()))
        await self.db.conn.commit()
        return cur.rowcount > 0

    async def unmark_seen(self, source: str, external_id: str) -> None:
        await self.db.conn.execute("DELETE FROM client_seen WHERE source = ? AND external_id = ?", (source, external_id))
        await self.db.conn.commit()

    async def has_lead(self, client_id: int, source: str, external_id: str) -> bool:
        cur = await self.db.conn.execute(
            "SELECT 1 FROM client_leads WHERE client_id = ? AND source = ? AND external_id = ?", (client_id, source, external_id))
        return await cur.fetchone() is not None

    async def save_lead(self, client_id: int, lead: Lead, *, score: int, summary: str = "", service: str = "",
                        budget: str = "", urgency: str = "", draft: str = "", why: str = "") -> int | None:
        cur = await self.db.conn.execute(
            "INSERT OR IGNORE INTO client_leads (client_id, source, external_id, url, title, text, author, contact,"
            " score, summary, service, budget, urgency, draft, why, created_at, found_at, bids)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (client_id, lead.source, lead.external_id, lead.url, lead.title, lead.text, lead.author, lead.contact,
             score, summary, service, budget, urgency, draft, why, _now().isoformat(),
             freshness.aware(lead.found_at).astimezone(timezone.utc).isoformat() if freshness.is_board(lead) else None, lead.competitors))
        await self.db.conn.commit()
        return cur.lastrowid if cur.rowcount > 0 else None

    async def has_title(self, client_id: int, title: str, source: str) -> bool:
        """У клиента уже есть лид с таким заголовком из другого источника (тот же заказ с другой биржи).
        Внутри одного источника одинаковые заголовки — разные записи (посты по одному хэштегу)."""
        key = _title_key(title)
        if len(key) < 12:
            return False  # короткий или пустой заголовок ничего не доказывает
        cur = await self.db.conn.execute(
            "SELECT title FROM client_leads WHERE client_id = ? AND source != ? AND created_at >= ?",
            (client_id, source, (_now() - SAME_ORDER).isoformat()))
        return any(_title_key(r[0] or "") == key for r in await cur.fetchall())

    async def lead(self, lead_id: int, client_id: int):
        """Лид отдаётся только своему клиенту."""
        cur = await self.db.conn.execute("SELECT * FROM client_leads WHERE id = ? AND client_id = ?", (lead_id, client_id))
        return await cur.fetchone()

    async def mark_shown(self, lead_id: int, client_id: int) -> None:
        """Карточка ушла клиенту: счётчик пробных лидов растёт один раз на лид."""
        cur = await self.db.conn.execute(
            "UPDATE client_leads SET shown = 1, shown_at = ? WHERE id = ? AND client_id = ? AND shown = 0",
            (_now().isoformat(), lead_id, client_id))
        if cur.rowcount > 0:
            await self.db.conn.execute("UPDATE clients SET delivered = delivered + 1 WHERE user_id = ?", (client_id,))
        await self.db.conn.commit()

    async def waiting(self, client_id: int, limit: int = 20) -> list:
        cur = await self.db.conn.execute(
            "SELECT * FROM client_leads WHERE client_id = ? AND shown = 0 ORDER BY score DESC, id DESC LIMIT ?",
            (client_id, limit))
        return list(await cur.fetchall())

    async def drop_waiting(self, client_id: int) -> None:
        """Клиент сменил дело или города: непоказанные лиды подобраны под старые настройки."""
        await self.db.conn.execute("DELETE FROM client_leads WHERE client_id = ? AND shown = 0", (client_id,))
        await self.db.conn.commit()

    async def waiting_count(self, client_id: int) -> int:
        cur = await self.db.conn.execute(
            "SELECT COUNT(*) FROM client_leads WHERE client_id = ? AND shown = 0", (client_id,))
        return (await cur.fetchone())[0]

    async def set_status(self, lead_id: int, client_id: int, status: str) -> bool:
        assert status in STATUSES
        cur = await self.db.conn.execute(
            "UPDATE client_leads SET status = ? WHERE id = ? AND client_id = ?", (status, lead_id, client_id))
        await self.db.conn.commit()
        return cur.rowcount > 0

    async def examples(self, client_id: int, status: str, limit: int = 5) -> list[str]:
        cur = await self.db.conn.execute(
            "SELECT text FROM client_leads WHERE client_id = ? AND status = ? ORDER BY id DESC LIMIT ?",
            (client_id, status, limit))
        return [r[0] or "" for r in await cur.fetchall()]

    async def funnel(self, client_id: int | None = None) -> list[tuple[str, int, int, int, int]]:
        """Воронка по источникам: (источник, показано, написал, ответили, сделки). Без client_id — по всем клиентам.

        Отметка одна на лид, поэтому «сделка» считается и как ответ, и как написанное сообщение.
        """
        where, args = ("AND client_id = ?", (client_id,)) if client_id is not None else ("", ())
        cur = await self.db.conn.execute(
            "SELECT source, COUNT(*), SUM(status IN ('contacted', 'replied', 'deal')), SUM(status IN ('replied', 'deal')), "
            f"SUM(status = 'deal') FROM client_leads WHERE shown = 1 {where} GROUP BY source ORDER BY 2 DESC", args)
        return [tuple(r) for r in await cur.fetchall()]

    async def stats(self, client_id: int) -> dict[str, int]:
        cur = await self.db.conn.execute(
            "SELECT status, COUNT(*) FROM client_leads WHERE client_id = ? AND shown = 1 GROUP BY status", (client_id,))
        out = {s: 0 for s in STATUSES}
        out.update({r[0]: r[1] for r in await cur.fetchall()})
        return out
