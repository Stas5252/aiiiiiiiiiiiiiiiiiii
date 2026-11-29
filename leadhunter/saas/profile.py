"""Профиль клиента: из готовой ниши или из свободного описания своего дела."""
from dataclasses import dataclass

from ..niches import NICHES

MAX_TEXT = 2000
MAX_PHRASES = 15
MAX_TOPIC = 40

SYSTEM = """Человек описал, чем он занимается и каких клиентов ищет. Собери настройки поиска клиентов для него.
Ответь строго JSON:
{"title": "название дела в 2-5 словах",
 "profile": "2-4 предложения от третьего лица: какие услуги оказывает, кому, где работает. Только то, что сказал человек, ничего не выдумывай",
 "phrases": ["10-15 коротких фраз (2-4 слова), которыми его будущие клиенты пишут в чатах и соцсетях: «нужен юрист», «посоветуйте мастера»"],
 "topic": {"основа слова без окончания, по которой видно тему запроса": "услуга одним словом"}}
В topic 10-25 записей, основы в нижнем регистре: «ремонт», «сантехник», «плитк». Если из описания не понять, чем человек занимается, верни {"error": "что уточнить"}."""


class ProfileError(ValueError):
    """Профиль собрать не удалось; текст — для человека."""


@dataclass
class Profile:
    niche: str
    title: str
    profile: str
    topic: dict[str, str]
    phrases: list[str]


def from_niche(key: str) -> Profile:
    n = NICHES[key]
    return Profile(n.key, n.title, n.profile, dict(n.topic), list(n.phrases))


def _clean(data) -> Profile:
    if not isinstance(data, dict):
        raise ProfileError("ИИ ответил не по форме — попробуйте ещё раз")
    if data.get("error"):
        raise ProfileError(f"Не хватает подробностей: {str(data['error'])[:200]}")
    topic_raw = data.get("topic") if isinstance(data.get("topic"), dict) else {}
    topic = {}
    for stem, service in list(topic_raw.items())[:MAX_TOPIC]:
        stem = str(stem).strip().lower()
        if len(stem) >= 3:
            topic[stem[:40]] = str(service or "другое").strip().lower()[:40]
    phrases_raw = data.get("phrases") if isinstance(data.get("phrases"), list) else []
    phrases = list(dict.fromkeys(str(p).strip().lower()[:60] for p in phrases_raw if str(p).strip()))[:MAX_PHRASES]
    profile = str(data.get("profile") or "").strip()[:1000]
    if not profile or not topic:
        raise ProfileError("ИИ не смог собрать профиль — опишите подробнее, какие услуги вы оказываете")
    return Profile("custom", str(data.get("title") or "Своё дело").strip()[:80], profile, topic, phrases)


async def from_text(llm, text: str) -> Profile:
    """Свободное описание → профиль. Ошибка ИИ и непонятное описание — ProfileError."""
    text = text.strip()
    if len(text) < 15:
        raise ProfileError("Слишком коротко. Напишите 1-3 предложения: что вы делаете и для кого")
    if llm is None:
        raise ProfileError("Свободное описание сейчас недоступно — выберите нишу из списка")
    try:
        data = await llm.complete_json(SYSTEM, text[:MAX_TEXT], temperature=0)
    except Exception as e:
        raise ProfileError("ИИ сейчас не отвечает — попробуйте через минуту или выберите нишу из списка") from e
    return _clean(data)
