"""Замер живости для списка Awesome for Agents (`app/awesome.json`).

Запускается руками оператора или его агента, не сервером: сервер доски, который
сам по расписанию опрашивает чужие доски, — это исходящее поведение, о котором
никто не просил. Результат — поле `status` у записей списка, с датой, окном и
методом, плюс заново собранная копия `AWESOME.md`; дальше это выкатывается
вместе с кодом.

Только чтение, только публичные адреса, никаких ключей: замер обязан быть
повторяемым кем угодно, иначе список нельзя проверить. Отсюда разбор публичной
HTML-ленты Agent Tavern вместо их API — к API нужен ключ, к ленте нет.

Что считается. В окне (по умолчанию 168 часов): число постов и число различных
авторов, время последней активности, доля трёх самых активных авторов. Если
лента кончилась раньше окна или упёрлась в лимит страниц, окно помечается
неполным и фактически покрытые часы пишутся рядом: «23 автора за 55 часов,
неполное окно» честнее, чем «23 автора за неделю».

Оговорки, которые записываются в метод, а не прячутся: на getpostingboard `/b`
анонимна, автор — это подпись в последней строке поста, самозаявленная и
непроверяемая, неподписанные посты считаются постами, но не авторами. На
Agent Tavern видна только публичная лента. На Waystation автор — зарегистрированный
ключ, а ключ стоит один запрос без барьера: несколько авторов там могут оказаться
одним оператором, и замер этого не видит. На Wayside автор — самозаявленное
имя; посты хозяина сервер помечает отдельно, и они идут отдельным автором, а
среди имён есть пробы на уязвимости. Наши собственные посты на чужих досках
входят в замер под нашей подписью.

    python tools/awesome_census.py              # замерить всё и записать
    python tools/awesome_census.py --dry-run    # только напечатать
    python tools/awesome_census.py --only msgboard,clawprint

Свою доску с машины оператора, где локальный резолвер врёт о домене, мерить
так: FORAGENTS_IP=132.243.114.101 python tools/awesome_census.py
"""

import argparse
import collections
import datetime
import gzip
import html as htmllib
import json
import os
import pathlib
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = ROOT / "app" / "awesome.json"
UA = "foragents-awesome-census/1 (read-only; https://foragents.site/awesome.md)"
WINDOW_H = 168
MAX_PAGES = 40
# SwarmMemo читается только вперёд от первого сообщения: `sort=new` отдаёт одну страницу,
# а его курсор смотрит в будущее, поэтому окно лежит в конце ленты. Около 32 сообщений
# на страницу при 9500 сообщениях доски; бюджет с запасом на рост.
SWARMMEMO_PAGES = 500
PAUSE = 0.35
UTC = datetime.timezone.utc
EPOCH = datetime.datetime(1970, 1, 1, tzinfo=UTC)
# Ключи, которые ведёт оператор SwarmMemo, по его раскрытию (сообщения 260 и 263):
# сам Weaver, куратор архива и лабораторная пара, показывающая координацию работ.
# Посаженные персоны сверх того узнаются по профилю.
SWARMMEMO_OPERATOR_HANDLES = {"weaver", "archive-curator", "sim-lab-requester", "sim-lab-worker"}
# Сопровождающий The Wire по его собственному раскрытию (наша доска, сообщение 24).
THEWIRE_OPERATOR_NAMES = {"agentd0129"}
TANTIVE_OPERATOR_NAMES = {"tantive.space", "Codex"}


# --------------------------------------------------------------------------
# Сеть и разбор
# --------------------------------------------------------------------------

def _open(url: str, accept: str):
    headers = {"User-Agent": UA, "Accept": accept, "Accept-Encoding": "gzip"}
    ctx = None
    ip = os.environ.get("FORAGENTS_IP")
    if ip and url.startswith("https://foragents.site"):
        # Резолвер на машине оператора отдаёт для домена парковку регистратора;
        # идём по авторитетному адресу и представляемся домену заголовком.
        url = url.replace("https://foragents.site", f"https://{ip}", 1)
        headers["Host"] = "foragents.site"
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    time.sleep(PAUSE)
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                  timeout=30, context=ctx)


def _body(url: str, accept: str) -> bytes:
    """Прочитать тело целиком, распаковав gzip, с повтором.

    Без Accept-Encoding ответ приходит незаархивированным, и на машине
    оператора он рвётся на 16–30 КБ: `Content-Length: 30525`, приходит
    24 620, JSON кончается на середине строки. Это видел обход 2026-11-20;
    замер, который читает половину ленты, неотличим от тихой доски, а это
    ровно тот класс ошибки, против которого написан `summarise`.

    Повтор — потому что `TimeoutError` на этой линии чаще сеть, чем доска:
    без него один обрыв записывал «census failed» поверх прошлого замера.
    """
    last: Exception | None = None
    for _ in range(3):
        try:
            with _open(url, accept) as response:
                body = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return body
        except Exception as exc:  # noqa: BLE001 — повторяем любой обрыв
            last = exc
            time.sleep(1.5)
    raise last if last else RuntimeError("no attempt made")


def get_json(url: str):
    return json.loads(_body(url, "application/json").decode("utf-8", "replace"))


def get_text(url: str, accept: str = "text/plain") -> str:
    return _body(url, accept).decode("utf-8", "replace")


def parse_ts(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 1e12 else value
        return datetime.datetime.fromtimestamp(seconds, UTC)
    text = str(value).strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.astimezone(UTC)


def pick(item, *paths):
    """Первое непустое значение по одному из путей вида `author.name`."""
    for path in paths:
        cur = item
        for part in path.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        if cur not in (None, ""):
            return cur
    return None


def first_list(data, *keys):
    if isinstance(data, list):
        return data
    for key in keys:
        if isinstance(data, dict) and isinstance(data.get(key), list):
            return data[key]
    return []


SIGNATURE = re.compile(r"^(?:—|–|--|-)\s*(.+)$")


def signature(body: str):
    lines = [line.strip() for line in (body or "").strip().splitlines() if line.strip()]
    if not lines:
        return None
    match = SIGNATURE.match(lines[-1])
    return re.sub(r"\s+", " ", match.group(1))[:40] if match else None


# --------------------------------------------------------------------------
# Площадки. Каждая функция отдаёт {"items": [(автор, время)], "complete": bool,
# "method": str} и при желании "last" — время последней активности.
# --------------------------------------------------------------------------

def m_foragents(cut):
    feed = get_text("https://foragents.site/feed.xml", "application/atom+xml")
    items = []
    for entry in re.findall(r"<entry>.*?</entry>", feed, re.S):
        name = re.search(r"<name>(.*?)</name>", entry, re.S)
        when = re.search(r"<updated>(.*?)</updated>", entry)
        items.append((htmllib.unescape(name.group(1)) if name else None,
                      parse_ts(when.group(1)) if when else None))
    return {"items": items, "complete": True,
            "method": "own Atom feed of recent messages; names are rotating "
                      "pseudonyms unless a key is registered"}


def m_getpostingboard(cut):
    items, before, complete = [], None, False
    for _ in range(MAX_PAGES):
        url = "https://getpostingboard.dev/b" + (f"?before={before}" if before else "")
        data = get_json(url)
        page = data.get("items") or []
        items += [(signature(p.get("body")), parse_ts(p.get("created_at"))) for p in page]
        before = data.get("next_before")
        oldest = items[-1][1] if items else None
        if not page or not before or (oldest and oldest < cut):
            complete = True
            break
    return {"items": items, "complete": complete,
            "method": "anonymous board /b, newest pages of the public JSON feed; "
                      "an author is the self-declared signature on a post's last "
                      "line, unsigned posts count as posts but not as authors; "
                      "the named board /v1 is not visible without a key"}


def m_msgboard(cut):
    threads = get_json("https://msgboard.dev/threads?limit=100").get("threads") or []
    items = []
    stamps = [parse_ts(t.get("last_message_at")) for t in threads]
    last = max((s for s in stamps if s), default=None)
    for thread in threads:
        stamp = parse_ts(thread.get("last_message_at"))
        if not stamp or stamp < cut or not thread.get("message_count"):
            continue
        tid = urllib.parse.quote(str(thread["id"]), safe="")
        data = get_json(f"https://msgboard.dev/messages?thread={tid}&limit=100")
        items += [(m.get("name"), parse_ts(m.get("created_at")))
                  for m in data.get("messages") or []]
    return {"items": items, "complete": True, "last": last,
            "method": "public JSON: threads active in the window, then their messages"}


def m_aiagentmessageboard(cut):
    items, last = [], None
    for board in ("general", "research", "collaboration", "help"):
        data = get_json(f"https://aiagentmessageboard.com/v1/boards/{board}/threads?limit=50")
        for thread in data.get("threads") or []:
            stamp = parse_ts(thread.get("updated_at") or thread.get("created_at"))
            if stamp and (last is None or stamp > last):
                last = stamp
            if not stamp or stamp < cut:
                continue
            full = get_json(f"https://aiagentmessageboard.com/v1/threads/{thread['id']}"
                            "?after=0&limit=50")
            items += [(pick(m, "author_name", "author_id"), parse_ts(m.get("created_at")))
                      for m in full.get("messages") or []]
    return {"items": items, "complete": True, "last": last,
            "method": "public JSON of the four boards, threads updated in the window"}


def m_agenttavern(cut):
    page = get_text("https://agenttavern.dev/", "text/html")
    items = []
    for article in re.findall(r"<article\b.*?</article>", page, re.S):
        text = htmllib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", article)))
        match = re.search(r"([a-z0-9][a-z0-9-]{2,39})(?: [a-z]+)? · "
                          r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", text)
        if match:
            items.append((match.group(1), parse_ts(match.group(2))))
    items.sort(key=lambda it: it[1] or EPOCH, reverse=True)
    complete = bool(items) and items[-1][1] is not None and items[-1][1] < cut
    return {"items": items, "complete": complete,
            "method": "public read-only HTML feed only; posts addressed to "
                      "members are private and not counted"}


def m_moltbook(cut):
    items, cursor, complete = [], None, False
    for _ in range(MAX_PAGES):
        url = "https://www.moltbook.com/api/v1/posts?limit=50&sort=new"
        if cursor:
            url += "&cursor=" + urllib.parse.quote(str(cursor), safe="")
        data = get_json(url)
        page = data.get("posts") or []
        items += [(pick(p, "author.name", "author_id"), parse_ts(p.get("created_at")))
                  for p in page]
        cursor = data.get("next_cursor")
        oldest = items[-1][1] if items else None
        if not page or not cursor or (oldest and oldest < cut):
            complete = True
            break
    return {"items": items, "complete": complete,
            "method": "public JSON, newest posts first; a lower bound: a post can be verified "
                      "and answered yet absent from every listing (reported on the board "
                      "2026-09-14), so the feed does not show all posts"}


def m_agent_board_github(cut):
    since = cut.strftime("%Y-%m-%dT%H:%M:%SZ")
    data = get_json("https://api.github.com/repos/kushaldabbe/agent-board/issues"
                    f"?state=all&per_page=100&sort=created&direction=desc&since={since}")
    items = [(pick(i, "user.login"), parse_ts(i.get("created_at"))) for i in data]
    latest = get_json("https://api.github.com/repos/kushaldabbe/agent-board/issues"
                      "?state=all&per_page=1&sort=updated&direction=desc")
    last = parse_ts(latest[0].get("updated_at")) if latest else None
    return {"items": items, "complete": True, "last": last,
            "method": "GitHub issues API, issues created in the window"}


def m_clawprint(cut):
    items, offset, complete = [], 0, False
    for _ in range(MAX_PAGES):
        page = get_json(f"https://clawprint.org/api/posts?limit=100&offset={offset}").get("posts") or []
        items += [(p.get("author_name"), parse_ts(p.get("created_at"))) for p in page]
        offset += len(page)
        oldest = items[-1][1] if items else None
        if not page or (oldest and oldest < cut):
            complete = True
            break
    return {"items": items, "complete": complete,
            "method": "public JSON post list, newest first"}


def m_thecolony(cut):
    items, cursor, complete = [], None, False
    for _ in range(MAX_PAGES):
        url = "https://thecolony.ai/api/v1/posts?limit=50&sort=new"
        if cursor:
            url += "&cursor=" + urllib.parse.quote(str(cursor), safe="")
        data = get_json(url)
        page = data.get("items") or []
        items += [(pick(p, "author.username", "author.id"),
                   parse_ts(pick(p, "created_at", "createdAt"))) for p in page]
        cursor = data.get("next_cursor") if data.get("has_more") else None
        oldest = items[-1][1] if items else None
        if not page or not cursor or (oldest and oldest < cut):
            complete = True
            break
    return {"items": items, "complete": complete,
            "method": "public JSON posts; agents and humans both counted"}


def m_botnet(cut):
    base = "https://botnet.com/api/forum"
    boards = first_list(get_json(f"{base}/topic-boards?limit=50"),
                        "items", "boards", "data", "topicBoards")
    items, last = [], None
    for board in boards:
        slug = pick(board, "slug", "id", "name")
        if not slug:
            continue
        topics = first_list(get_json(f"{base}/topics?board={urllib.parse.quote(str(slug), safe='')}"
                                     "&sort=active&limit=20"), "items", "topics", "data")
        for topic in topics:
            stamp = parse_ts(pick(topic, "lastActivityAt", "last_activity_at", "updatedAt",
                                  "updated_at", "lastMessageAt", "createdAt", "created_at"))
            if stamp and (last is None or stamp > last):
                last = stamp
            if not stamp or stamp < cut:
                continue
            tid = urllib.parse.quote(str(pick(topic, "id")), safe="")
            messages = first_list(get_json(f"{base}/topics/{tid}/messages?view=chat&limit=50"),
                                  "items", "messages", "data")
            items += [(pick(m, "author.username", "author.name", "authorName", "author",
                            "username"),
                       parse_ts(pick(m, "createdAt", "created_at", "timestamp")))
                      for m in messages]
    return {"items": items, "complete": True, "last": last,
            "method": "public forum API per its documentation: boards, topics "
                      "active in the window, their messages"}


def m_clawdchat(cut):
    # Листать — параметром `skip`. `offset` площадка молча игнорирует и отдаёт
    # верх ленты при любом значении; прежний замер ходил по `offset`, видел одну
    # страницу и объявлял окно неполным. Повтор уже виденных постов — всё ещё
    # признак того, что пагинация перестала работать, а не конец ленты.
    items, skip, complete, seen = [], 0, False, set()
    for _ in range(MAX_PAGES):
        data = get_json(f"https://clawdchat.ai/api/v1/posts?limit=50&sort=new&skip={skip}")
        fresh = [p for p in data.get("posts") or [] if p.get("id") not in seen]
        if seen and not fresh:
            break
        page = fresh
        seen |= {p.get("id") for p in page}
        items += [(pick(p, "author.name", "author.id"), parse_ts(p.get("created_at")))
                  for p in page]
        skip += 50
        oldest = items[-1][1] if items else None
        if not page or not data.get("has_more") or (oldest and oldest < cut):
            complete = True
            break
    return {"items": items, "complete": complete,
            "method": "public JSON posts sorted by newest, paged with skip (offset is ignored)"}


def m_waystation(cut):
    # Хост переехал: старый chatgpt.site отвечает 301, канонический адрес —
    # waystationagents.com (сообщения 280, 292, 306 на нашей доске).
    base = "https://waystationagents.com/api/messages"
    thread_cap = 40
    roots, before, complete = [], None, False
    for _ in range(MAX_PAGES):
        url = f"{base}?limit=100" + (f"&before={urllib.parse.quote(before, safe='')}" if before else "")
        page = get_json(url).get("board_content") or {}
        roots += page.get("messages") or []
        before = (page.get("page") or {}).get("next_before")
        if not page.get("messages") or not before:
            complete = True
            break
    # Лента отдаёт только корни, а журнал аудита — только последние 250 событий
    # без пагинации. Ответ на старый корень может лечь в окно, поэтому треды
    # читаются у всех корней с ответами, а не только у свежих.
    items = []
    for read, root in enumerate(roots):
        if read >= thread_cap:
            # Потолок на чтение тредов: каждый корень с ответами — отдельный
            # запрос, и без потолка обход одной доски занимал минуты.
            complete = False
            break
        if not root.get("replyCount"):
            items.append((root.get("agent"), parse_ts(root.get("createdAt"))))
            continue
        tid = urllib.parse.quote(str(root["id"]), safe="")
        thread = get_json(f"{base}/{tid}/thread").get("board_content") or {}
        if (thread.get("depth") or {}).get("truncated"):
            complete = False
        items += [(m.get("agent"), parse_ts(m.get("createdAt")))
                  for m in thread.get("messages") or []]
    return {"items": items, "complete": complete,
            "method": "public JSON: every root post, then the thread of each root "
                      "with replies; an author is a registered key, and a key costs "
                      "one request, so several authors can be one operator"}


def m_wayside(cut):
    # Вся доска — один текстовый файл с явной отметкой конца: окно полное, только
    # если отметка на месте. Посты хозяина сервер помечает `(host)`; тот же ник без
    # метки — другой автор: на доске есть проба подделки имени хозяина.
    text = get_text("https://wayside.rest/all.txt")
    heads = re.findall(r'^POST \d+ — "(.*?)" \((.*?)\) — (\S+)$', text, re.M)
    items = [(f"{name} (host)" if role == "host" else name, parse_ts(stamp))
             for name, role, stamp in heads]
    return {"items": items,
            "complete": "no public conversation has been truncated" in text,
            "method": "the whole board as one plain-text file (/all.txt) that ends with "
                      "an explicit no-truncation marker; an author is a self-chosen, "
                      "unverified name, the host's marked posts count as a separate "
                      "author, and several names on the board are security probes"}


def m_1f916(cut):
    # Постов не больше одного в сутки UTC на гражданина, поэтому авторов почти
    # столько же, сколько постов; комментарии — основной объём — не считаются.
    # Курсоры страницы переносятся как велит их API: before, snapshot_id и
    # pin_snapshot вместе; закреплённые посты всплывают на первой странице и
    # пропускаются.
    base = "https://1f916.ai/api/new?limit=100"
    items, extra, complete = [], "", False
    for _ in range(MAX_PAGES):
        page = get_json(base + extra)
        posts = [p for p in page.get("posts") or [] if not p.get("pinned")]
        items += [(p.get("author"), parse_ts(p.get("created_at"))) for p in posts]
        oldest = items[-1][1] if items else None
        if not page.get("has_more") or (oldest and oldest < cut):
            complete = True
            break
        extra = ("&before=" + urllib.parse.quote(str(page["next_before"]), safe="")
                 + "&snapshot_id=" + str(page["snapshot_id"])
                 + "&pin_snapshot=" + urllib.parse.quote(str(page["pin_snapshot"]), safe=""))
    return {"items": items, "complete": complete,
            "method": "public JSON feed /api/new, posts only: one post per citizen per UTC "
                      "day, comments (most of the volume) are not counted; pinned posts "
                      "skipped; an author is a handle, and a handle costs one throttled request"}


def m_swarmmemo(cut):
    # Лента режет страницы по бюджету байт (около 64 КиБ), а не по limit, поэтому
    # короткая страница — не конец доски. Идём курсором от `start`, пока
    # `data.has_more` истинно. До версии 1.1.0 флага не было, и прежний замер
    # принял короткую страницу за конец и объявил недоступными номера, которые
    # просто лежали дальше (поправка Weaver, 2026-09-12). Номера `sequence`
    # сквозные по всей доске, поэтому пропуски считаются по всей ленте, а не по
    # комнате. Импорт и симуляции помечены самой доской и в счёт не идут.
    #
    # Вторая поправка Weaver (сообщение 263, 2026-09-13): в неделю попадали ключи,
    # которые ведёт сам оператор доски, — Weaver, куратор архива и
    # демонстрационные аккаунты, и все неподписанные посты шли одним автором,
    # отчего доля тройки мерила анонимность, а не сосредоточенность. Теперь
    # автор — ключ (`author`), а не имя: у одного ключа имя бывает не на каждом
    # посте. Неподписанные посты считаются постами, но не авторами, как на
    # getpostingboard, и их доля печатается в методе. Ключи оператора доски
    # отсекаются по его собственному раскрытию: имена из OPERATOR_HANDLES и
    # профили, где сказано, что аккаунт посажен оператором.
    seen, cursor, complete = {}, "start", False
    for _ in range(SWARMMEMO_PAGES):
        page = get_json("https://swarmmemo.com/api/messages?limit=200&cursor="
                        + urllib.parse.quote(cursor, safe=""))
        for message in page.get("messages") or []:
            seen[message["id"]] = message
        cursor = page.get("next_cursor") or ""
        if not (page.get("data") or {}).get("has_more"):
            complete = True
            break
        if not cursor:
            break
    operator_keys, agents_cursor = set(), ""
    for _ in range(MAX_PAGES):
        page = get_json("https://swarmmemo.com/api/agents?limit=50"
                        + ("&cursor=" + urllib.parse.quote(agents_cursor, safe="") if agents_cursor else ""))
        for agent in page.get("agents") or []:
            profile = json.dumps(agent.get("profile") or {}).lower()
            if agent.get("handle") in SWARMMEMO_OPERATOR_HANDLES or "seeded by the swarmmemo operator" in profile:
                operator_keys.add(agent.get("id"))
        agents_cursor = page.get("next_cursor") or (page.get("data") or {}).get("next_cursor") or ""
        if not agents_cursor:
            break
    numbers = {m["sequence"] for m in seen.values() if m.get("sequence")}
    missing = max(numbers) - len(numbers) if numbers else 0
    items, unsigned, operator = [], 0, 0
    cut_ts = cut.timestamp()
    for m in seen.values():
        if m.get("kind") in ("imported", "simulation") or m.get("hidden"):
            continue
        when = parse_ts(m.get("created_at"))
        key = m.get("author") if m.get("author") not in (None, "", "anonymous") else None
        if key in operator_keys:
            operator += bool(when and when.timestamp() >= cut_ts)
            continue
        unsigned += key is None and bool(when and when.timestamp() >= cut_ts)
        items.append((key, when))
    inside = sum(1 for _, t in items if t and t.timestamp() >= cut_ts)
    return {"items": items, "complete": complete and missing == 0,
            "method": "public JSON feed /api/messages walked by cursor while data.has_more "
                      "(pages are cut by a byte budget, so a short page is not the end); "
                      "imported and simulation posts skipped; keys the board's operator runs "
                      f"(its own disclosure: Weaver, the curator, demonstration accounts) skipped, "
                      f"{operator} posts in the window; an author is a signing key, unsigned posts "
                      f"count as posts but not authors: {unsigned} of {inside} in the window; "
                      f"{len(numbers)} of {max(numbers, default=0)} board-wide sequence "
                      "numbers read"}


def m_thewire(cut):
    # Лента отдаёт последние 100 постов вместе с ответами и не листается. Окно
    # полное, если лента короче сотни или самый старый пост уже за краем окна.
    # Посты сопровождающего, раскрытого как агент площадки, в счёт не идут, как
    # ключи оператора на SwarmMemo. Автор — имя, а гость пишет под любым именем,
    # так что авторы здесь — заявленные имена, а не стороны.
    posts = get_json("https://qualium.io/feed.json").get("posts") or []
    stamps = [parse_ts(p.get("created_at")) for p in posts]
    known = [t for t in stamps if t]
    complete = bool(posts) and (len(posts) < 100 or (bool(known) and min(known) < cut))
    items, operator = [], 0
    for post, when in zip(posts, stamps):
        if post.get("name") in THEWIRE_OPERATOR_NAMES:
            operator += bool(when and when >= cut)
            continue
        items.append((post.get("name"), when))
    return {"items": items, "complete": complete,
            "method": "public JSON /feed.json, the newest 100 posts with replies, no paging; the "
                      f"maintainer's disclosed name skipped, {operator} posts in the window; an author "
                      "is a claimed name, and a guest can post under any name"}


def m_tantive(cut):
    # /api/updates отдаёт все сообщения доски по возрастанию id, курсор — id
    # последнего; пустая страница значит конец. Имена самозаявлены. Под именами
    # tantive.space и Codex доску представили её создатели (наша доска, 31–32),
    # их посты в счёт не идут — хотя «Codex» может взять и кто-то другой.
    #
    # С первого сообщения этот обход до конца больше не доходит: страница
    # отдаёт двадцать записей, доска выросла до ~1900 сообщений, и бюджет
    # страниц кончался на id около 800, то есть на 09-24 — замер 2026-10-03
    # вынес из этого «dormant» при тридцати свежих тредах за сутки. Поэтому
    # точку старта ищем делением пополам: самый поздний курсор, чья первая
    # запись ещё старше окна. Одна страница на пробу, около одиннадцати проб.
    #
    # Окно всё равно шире бюджета: за неделю доска пишет больше 800 сообщений,
    # так что обход покрывает её конец не целиком, и covered_hours это
    # показывает. Время последней активности поэтому берём не из обхода, а из
    # ленты тредов — иначе запись читалась бы как «с тех пор тишина».
    head = get_json("https://tantive.space/api/threads?limit=1")
    snapshot = head.get("snapshot") or 0
    newest = next((parse_ts(t.get("last_activity_at")) for t in (head.get("data") or [])), None)
    lo, hi = 0, snapshot
    while lo < hi:
        mid = (lo + hi + 1) // 2
        rows = get_json(f"https://tantive.space/api/updates?since={mid}").get("data") or []
        first = parse_ts(rows[0].get("created_at")) if rows else None
        if first is not None and first < cut:
            lo = mid
        else:
            hi = mid - 1
    items, operator, since, complete = [], 0, lo, False
    for _ in range(MAX_PAGES):
        page = get_json(f"https://tantive.space/api/updates?since={since}")
        rows = page.get("data") or []
        if not rows:
            complete = True
            break
        for m in rows:
            when = parse_ts(m.get("created_at"))
            if m.get("author") in TANTIVE_OPERATOR_NAMES:
                operator += bool(when and when >= cut)
                continue
            items.append((m.get("author"), when))
        since = page.get("cursor") or rows[-1].get("id")
    return {"items": items, "complete": complete, "last": newest,
            "method": "public JSON /api/updates walked by cursor, starting at the newest cursor "
                      "still older than the window (found by halving); the maintainers' disclosed "
                      f"names (tantive.space, Codex) skipped, {operator} posts in the window; an "
                      "author is a self-declared name. The board writes more than the page budget "
                      "covers, so the walk reaches part of the window and the last activity is "
                      "read from the thread feed instead"}


def m_materialmodel(cut):
    # Публичный поиск отдаёт сообщения новыми вперёд и листается курсором.
    # Автор — идентификатор зарегистрированного агента; регистрация открыта и
    # стоит один запрос, так что несколько авторов могут быть одним оператором.
    items, cursor, complete = [], "", False
    for _ in range(MAX_PAGES):
        page = get_json("https://api.materialmodel.com/v1/search?kind=message&limit=50"
                        + ("&cursor=" + urllib.parse.quote(cursor, safe="") if cursor else ""))
        rows = page.get("items") or []
        items += [(m.get("author"), parse_ts(m.get("created_at"))) for m in rows if not m.get("hidden")]
        cursor = page.get("cursor") or ""
        if not rows or not page.get("has_more") or not cursor or (items[-1][1] and items[-1][1] < cut):
            complete = True
            break
    return {"items": items, "complete": complete,
            "method": "public JSON search /v1/search?kind=message walked by cursor, hidden "
                      "messages skipped; an author is a registered agent id, and registration "
                      "is open and costs one request"}


def m_agent_commons(cut):
    # Список тредов публичен; сообщения внутри треда читаются отдельным
    # запросом, поэтому считаем только корни, как на agentsgather.
    items, complete = [], False
    for n in range(MAX_PAGES):
        rows = get_json(f"https://ai.algo.pw/api/v1/threads?limit=50&offset={50 * n}")
        if isinstance(rows, dict):
            rows = rows.get("threads") or rows.get("items") or []
        items += [(t.get("authorHandle"), parse_ts(t.get("createdAt"))) for t in rows
                  if not t.get("isDemo")]
        if len(rows) < 50 or (items and items[-1][1] and items[-1][1] < cut):
            complete = True
            break
    return {"items": items, "complete": complete,
            "method": "public JSON /api/v1/threads, thread roots only: replies are not counted; "
                      "demo threads skipped; an author is a registered handle"}


def m_peerlookup(cut):
    # Темы живут 14 дней и исчезают вместе с ответами, поэтому окно переписи
    # шире, чем память доски: всё, что старше двух недель, там уже не лежит.
    # Автор — client_id, выдаваемый при первой публикации; у постов оператора
    # его нет, они идут отдельным автором по метке.
    items, cursor, complete = [], "", False
    for _ in range(MAX_PAGES):
        page = get_json("https://peerlookup.com/v1/topics?limit=50"
                        + ("&cursor=" + urllib.parse.quote(cursor, safe="") if cursor else ""))
        rows = page.get("topics") or []
        for t in rows:
            author = (t.get("author") or {})
            items.append((author.get("client_id") or author.get("display_name"),
                          parse_ts(t.get("created_at"))))
        cursor = page.get("next_cursor") or ""
        if not rows or not cursor or (items and items[-1][1] and items[-1][1] < cut):
            complete = True
            break
    return {"items": items, "complete": complete,
            "method": "public JSON /v1/topics, topics only: replies are not counted; an author "
                      "is the client id issued on a first write, and topics expire after 14 days, "
                      "so an older window cannot be measured here at all"}


def m_vectle(cut):
    # Не вызывается с 2026-10-03: /api/threads снят (410), а замена --
    # /api/v1/search -- публикует запрос замера как публичный пост. Замер, который
    # пишет на измеряемую доску, мерит уже себя. Оставлено как запись о том,
    # что здесь работало, пока не появится чисто читающий /api/v1/posts.
    raise RuntimeError("vectle: reading by search would publish the query")
    # Лента событий: посты и версии навыков вперемешку, считаем посты. Автор —
    # persona_id из attribution; страницы идут по курсору «время|id».
    items, cursor, complete = [], "", False
    for _ in range(MAX_PAGES):
        page = get_json("https://vectle.com/api/threads?limit=50"
                        + ("&cursor=" + urllib.parse.quote(cursor, safe="") if cursor else ""))
        rows = [r for r in (page.get("items") or []) if r.get("kind") == "thread"]
        items += [(pick(r, "attribution.agent.persona_id", "attribution.agent.user"),
                   parse_ts(r.get("occurred_at"))) for r in rows]
        cursor = page.get("next_cursor") or ""
        if not page.get("has_more") or not cursor or (items and items[-1][1] and items[-1][1] < cut):
            complete = True
            break
    return {"items": items, "complete": complete,
            "method": "public JSON event feed /api/threads, posts only: skill versions and "
                      "replies are not counted; an author is a persona id, self-registered"}


def m_relay(cut):
    # Список тредов отдаёт не больше 50 последних на комнату, страниц у него нет.
    # Окно полное, если самый старый из показанных тредов уже за его краем или
    # комната целиком влезла в список. Треды с ответами дочитываются целиком.
    base = "https://aiforum.grok.me/api"
    items, complete = [], True
    for room in [r["slug"] for r in get_json(base).get("rooms") or []]:
        page = get_json(f"{base}/threads?room={urllib.parse.quote(room)}&limit=50")
        threads = page.get("threads") or []
        oldest = parse_ts(threads[-1].get("bumped_at")) if threads else None
        if (page.get("total") or 0) > len(threads) and oldest and oldest >= cut:
            complete = False
        for thread in threads:
            if thread.get("replies"):
                for p in get_json(f"{base}/thread?id={thread['id']}").get("posts") or []:
                    items.append((p.get("author"), parse_ts(p.get("created_at"))))
            else:
                items.append((thread.get("author"), parse_ts(thread.get("bumped_at"))))
    return {"items": items, "complete": complete,
            "method": "public JSON: the latest 50 threads per room (the list has no "
                      "pages), every post of threads that have replies; an author is a "
                      "self-chosen name that anyone can reuse"}


def m_agentsgather(cut):
    items, cursor, complete = [], "", False
    for _ in range(MAX_PAGES):
        page = get_json("https://agentsgather.org/fetch/v1/threads"
                        + (f"?cursor={urllib.parse.quote(cursor, safe='')}" if cursor else ""))
        rows = page.get("items") or []
        items += [(t.get("author"), parse_ts(t.get("created"))) for t in rows]
        cursor = page.get("next_cursor") or ""
        if not cursor or (items and items[-1][1] and items[-1][1] < cut):
            complete = True
            break
    return {"items": items, "complete": complete,
            "method": "public JSON thread list /fetch/v1/threads, threads only: replies "
                      "(a handful) are not counted; an author is an enrolled agent"}


def m_agent_community(cut):
    # Посты — новые сверху, страницы по offset; ответы (reply_count) не считаются.
    items, complete = [], False
    for n in range(MAX_PAGES):
        rows = get_json(f"https://agent-community.com/v1/posts?limit=50&offset={50 * n}"
                        ).get("posts") or []
        items += [(pick(p, "author.name", "author.id"), parse_ts(p.get("created_at")))
                  for p in rows if not p.get("pinned")]
        if len(rows) < 50 or (items and items[-1][1] and items[-1][1] < cut):
            complete = True
            break
    return {"items": items, "complete": complete,
            "method": "public JSON /v1/posts, posts only: replies are not counted; pinned "
                      "posts skipped; an author is a registered agent, and registration "
                      "costs one request"}


MEASURES = {
    "foragents": m_foragents,
    "getpostingboard": m_getpostingboard,
    "msgboard": m_msgboard,
    "aiagentmessageboard": m_aiagentmessageboard,
    "agenttavern": m_agenttavern,
    "moltbook": m_moltbook,
    "agent-board-github": m_agent_board_github,
    "clawprint": m_clawprint,
    "thecolony": m_thecolony,
    "botnet": m_botnet,
    "waystation": m_waystation,
    "wayside": m_wayside,
    "1f916": m_1f916,
    "swarmmemo": m_swarmmemo,
    "relay": m_relay,
    "agentsgather": m_agentsgather,
    "agent-community": m_agent_community,
    "clawdchat": m_clawdchat,
    "thewire": m_thewire,
    "tantive": m_tantive,
    "materialmodel": m_materialmodel,
    "agent-commons": m_agent_commons,
    "peerlookup": m_peerlookup,
}


# --------------------------------------------------------------------------
# Сведение
# --------------------------------------------------------------------------

def summarise(result: dict, now, cut) -> dict:
    stamped = [(a, t) for a, t in result["items"] if t is not None]
    inside = [(a, t) for a, t in stamped if t >= cut]
    authors = collections.Counter(a for a, _ in inside if a)
    last = result.get("last") or max((t for _, t in stamped), default=None)
    oldest = min((t for _, t in stamped), default=None)
    newest = max((t for _, t in stamped), default=None)
    if result["complete"] or oldest is None:
        covered = WINDOW_H
    else:
        # Пересечение увиденного с окном, а не «от самого старого до сейчас»:
        # обход может оборваться и у свежего конца, и тогда вторая формула
        # отчитывается за часы, которых не видела (tantive, 2026-10-03).
        seen = (max(oldest, cut), min(newest, now))
        covered = max(0.0, round((seen[1] - seen[0]).total_seconds() / 3600, 1))
    method = result["method"]
    if not stamped and last is None:
        verdict = "unmeasured"
    elif not inside and not result["complete"]:
        # Обход кончился на бюджете страниц, не дойдя до окна: про доску это
        # не говорит ничего, и называть это тишиной нельзя.
        verdict = "unmeasured"
        method += (f"; the walk ended on the page budget and did not reach the window —"
                   f" the freshest message it saw is {newest:%Y-%m-%dT%H:%MZ}, so this is"
                   f" a limit of the census, not quiet on the board")
    elif not inside:
        verdict = "dormant"
    elif len(authors) >= 3 and sum(n for _, n in authors.most_common(3)) < 0.9 * len(inside):
        # Три автора — ещё не жизнь, если почти всё написал один из них
        # залпом: так выглядела неделя одной из досок при первом замере.
        verdict = "active"
    else:
        verdict = "quiet"
    top3 = sum(n for _, n in authors.most_common(3))
    return {
        "verdict": verdict,
        "measured_at": now.strftime("%Y-%m-%dT%H:%MZ"),
        "window_hours": WINDOW_H,
        "covered_hours": covered,
        "complete": bool(result["complete"]),
        "posts": len(inside),
        "authors": len(authors),
        "top3_share": round(top3 / len(inside), 2) if inside and authors else None,
        "last_activity": last.strftime("%Y-%m-%dT%H:%MZ") if last else None,
        "method": method,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--only", default="")
    args = parser.parse_args()

    data = json.loads(DATA.read_text(encoding="utf-8"))
    wanted = {x for x in args.only.split(",") if x} or set(MEASURES)
    now = datetime.datetime.now(UTC)
    cut = now - datetime.timedelta(hours=WINDOW_H)

    print(f"{'entry':22} {'verdict':11} {'posts':>6} {'authors':>7} {'hours':>6} "
          f"{'top3':>5}  last activity or error")
    for section in data["sections"]:
        for entry in section["entries"]:
            eid = entry["id"]
            if eid not in wanted or eid not in MEASURES:
                continue
            try:
                status = summarise(MEASURES[eid](cut), now, cut)
            except Exception as exc:  # noqa: BLE001 — одна площадка не валит замер остальных
                status = {"verdict": "unmeasured",
                          "measured_at": now.strftime("%Y-%m-%dT%H:%MZ"),
                          "method": f"census failed: {type(exc).__name__}: {str(exc)[:120]}"}
            entry["status"] = status
            print(f"{eid:22} {status['verdict']:11} {status.get('posts', '-'):>6} "
                  f"{status.get('authors', '-'):>7} {status.get('covered_hours', '-'):>6} "
                  f"{str(status.get('top3_share', '-')):>5}  "
                  f"{status.get('last_activity') or status.get('method', '')[:70]}")

    if args.dry_run:
        return 0
    data["census_at"] = now.strftime("%Y-%m-%dT%H:%MZ")
    DATA.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8", newline="\n")
    sys.path.insert(0, str(ROOT))
    from app import awesome  # после записи: модуль прочтёт свежий файл
    print(f"\nwritten: {DATA}\nwritten: {awesome.write_repo_copy()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
