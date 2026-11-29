"""Правовед.ру: открытая лента вопросов юристам. Человек описал свою ситуацию и ждёт ответа —
для юриста это обращение: ответить можно на странице вопроса."""
import html
import re
from datetime import datetime, timezone

from ..http import Fetcher
from ..models import Lead
from .base import Source, strip_html

URL = "https://pravoved.ru/questions/"
CARD_RE = re.compile(r"<article>(.*?)</article>", re.S)
TITLE_RE = re.compile(r'<a href="(/question/(\d+)/)" class="QuestionListItem_title[^"]*"[^>]*>(.*?)</a>', re.S)
TEXT_RE = re.compile(r'<div class="QuestionListItem_text[^"]*">(.*?)</div>', re.S)
LABEL_RE = re.compile(r'href="/questions/[a-z0-9_-]+/">(?:<span.*?</span>)?([^<]+)</a>', re.S)
ANSWERS_RE = re.compile(r'class="QuestionListItem_answers__link[^"]*">(\d+) ответ')
META_RE = re.compile(r'<time dateTime="([^"]+)"[^>]*>[^<]*</time>,\s*вопрос №\d+,\s*([^<]*)</div>')


def parse_pravoved_html(body: str) -> list[Lead]:
    leads = []
    for card in CARD_RE.findall(body):
        m = TITLE_RE.search(card)
        if not m:
            continue
        path, qid, title = m.groups()
        text = TEXT_RE.search(card)
        parts = ["Вопрос юристу."] + ([strip_html(html.unescape(text.group(1)))] if text else [])
        label = LABEL_RE.search(card)
        if label:
            parts.append(f"Тема: {html.unescape(label.group(1)).strip()}")
        found, author = datetime.now(timezone.utc), ""
        meta = META_RE.search(card)
        if meta:
            try:
                found = datetime.fromisoformat(meta.group(1).replace("Z", "+00:00"))
            except ValueError:
                pass
            author = html.unescape(meta.group(2)).strip()  # «Александра, г. Москва»
            if author:
                parts.append(f"Автор: {author}")
        answers = ANSWERS_RE.search(card)
        leads.append(Lead(source="pravoved", external_id=qid, title=strip_html(html.unescape(title)), text="\n".join(parts),
                          url=f"https://pravoved.ru{path}", author=author, found_at=found, intent_implied=True,
                          competitors=int(answers.group(1)) if answers else None))
    return leads


class PravovedSource(Source):
    name = "pravoved"
    human = True

    def __init__(self, interval: int, proxy: str | None):
        self.interval = interval
        self.fetcher = Fetcher(proxy, pause=(4, 10))

    async def poll(self) -> list[Lead]:
        r = await self.fetcher.get(URL)
        r.raise_for_status()
        return parse_pravoved_html(r.text)
