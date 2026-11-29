"""Страница продукта: что это, для кого, сколько стоит и кнопка «в бота»."""
import html

from ..niches import NICHES

STYLE = """*{box-sizing:border-box}body{margin:0;font:17px/1.55 -apple-system,Segoe UI,Roboto,sans-serif;background:#0f1115;color:#eef0f4}
main{max-width:720px;margin:0 auto;padding:48px 20px 80px}h1{font-size:38px;line-height:1.12;margin:0 0 14px}
h2{font-size:22px;margin:44px 0 12px}.sub{font-size:20px;opacity:.82;margin:0 0 28px}
.btn{display:inline-block;padding:15px 28px;border-radius:12px;background:#3d7bff;color:#fff;font-weight:600;text-decoration:none}
ol,ul{padding-left:22px}li{margin:0 0 8px}.tags{display:flex;flex-wrap:wrap;gap:8px;padding:0;list-style:none}
.tags li{margin:0;padding:6px 12px;border-radius:20px;background:rgba(255,255,255,.08);font-size:15px}
.price{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.12);border-radius:16px;padding:22px;margin-top:14px}
.price b{font-size:26px}footer{opacity:.5;font-size:13px;margin-top:48px}"""


def render_product(bot_username: str, *, trial_leads: int, price_stars: int, period_days: int, contact: str = "") -> str:
    e = html.escape
    link = f"https://t.me/{e(bot_username)}?start=site"
    niches = "".join(f"<li>{e(n.title)}</li>" for n in NICHES.values())
    if price_stars:
        price = f"<b>{price_stars} ⭐</b> за {period_days} дней. Оплата звёздами Telegram прямо в боте."
    else:
        price = "Оплата — по договорённости" + (f": {e(contact)}" if contact else "") + "."
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>LeadHunter — клиенты под вашу услугу</title>
<meta name="description" content="Бот находит людей, которым прямо сейчас нужна ваша услуга, и присылает их в Telegram с готовым первым сообщением.">
<link rel="icon" href="data:,"><style>{STYLE}</style></head><body><main>
<h1>Клиенты, которым ваша услуга нужна прямо сейчас</h1>
<p class="sub">Бот следит за биржами заказов, открытыми чатами и соцсетями и присылает в Telegram тех, кто ищет исполнителя, вместе с готовым первым сообщением.</p>
<a class="btn" href="{link}">Получить {trial_leads} лидов бесплатно</a>
<h2>Как это работает</h2>
<ol><li>Выбираете своё дело из списка или описываете его своими словами.</li>
<li>Бот настраивает поиск под вас и присылает подходящие запросы по мере появления.</li>
<li>К каждому запросу — короткое объяснение, почему он вам подходит, и текст первого сообщения. Отправляете его сами, со своего аккаунта.</li></ol>
<h2>Для кого</h2>
<ul class="tags">{niches}<li>Своё дело — опишите словами</li></ul>
<h2>Сколько стоит</h2>
<div class="price"><p>Первые {trial_leads} лидов бесплатно, без карты.</p><p>{price}</p></div>
<h2>Что важно знать</h2>
<ul><li>Количество лидов зависит от ниши и города: где-то их десятки в день, где-то несколько в неделю. Бесплатные лиды для того и нужны — проверить на себе.</li>
<li>Бот ничего не рассылает от вашего имени. Писать человеку или нет, решаете вы.</li>
<li>Поиск можно остановить в любой момент командой в боте.</li></ul>
<p style="margin-top:36px"><a class="btn" href="{link}">Открыть бота</a></p>
<footer>LeadHunter</footer></main></body></html>"""
