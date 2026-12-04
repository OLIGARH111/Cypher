"""Instant commands (0.4): common phrases are executed directly, without waiting for the AI model.

This makes "открой телеграм", "громче", "найди на ютубе ..." work instantly, offline, and even when the
selected model does not support function calling. Anything not recognised here goes to the model as before.
Dangerous actions (shutdown, closing windows) are deliberately NOT handled here: the model asks first.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from ..tools.catalog import find_app, find_site, normalize


@dataclass
class QuickCommand:
    tool: str | None
    args: dict = field(default_factory=dict)
    # Reply when the tool succeeded (None → use the tool's own message).
    reply: str | None = None
    english: bool = False


_WAKE = re.compile(r"^\s*(?:(?:эй|окей|ok|hey|слушай)\s+)?(?:сайфер\w*|сайфир\w*|сайф|саиф|сифер|cipher\w*|cypher|saif)\b[\s,.!:—-]*", re.IGNORECASE)
_POLITE = re.compile(r"\b(пожалуйста|please|плиз|будь добр|будь любезен|можешь|можно|could you|can you)\b", re.IGNORECASE)

_OPEN = re.compile(
    r"^(?:открой|открыть|откройте|запусти|запустить|запустите|включи|включить|зайди на|зайди в|перейди на|"
    r"перейди в|покажи|open|launch|start|run|go to)\s+(.+)$", re.IGNORECASE)
_SEARCH = re.compile(
    r"^(?:найди|найти|поищи|поискать|загугли|погугли|ищи|search(?: for)?|google|find)\s+(.+)$", re.IGNORECASE)
_WHERE = re.compile(
    r"\s*(?:в|на|in|on)\s+(ютубе|ютуб|youtube|яндексе|яндекс|yandex|гугле|гугл|google|википедии|wikipedia|"
    r"картах|maps|интернете|internet|сети)\s*$", re.IGNORECASE)
_WHERE_PREFIX = re.compile(
    r"^(?:в|на|in|on)\s+(ютубе|ютуб|youtube|яндексе|яндекс|yandex|гугле|гугл|google|википедии|wikipedia|"
    r"картах|maps|интернете|internet|сети)\s+", re.IGNORECASE)
_VOLUME_SET = re.compile(
    r"^(?:(?:сделай|поставь|установи|выстави|set)\s+)?(?:громкость|звук|volume)\s*(?:на|в|to)?\s*(\d{1,3})\s*(?:%|процент\w*)?$",
    re.IGNORECASE)
_CLOSE = re.compile(r"^(?:закрой|закрыть|выключи|close|quit|exit)\s+(.+)$", re.IGNORECASE)

_PHRASES: list[tuple[re.Pattern[str], QuickCommand]] = [
    (re.compile(r"^(?:громче|погромче|прибавь(?: звук| громкость)?|сделай погромче|увеличь (?:звук|громкость)|"
                r"louder|volume up|turn it up)$", re.I), QuickCommand("change_volume", {"delta": 10}, "Сделал громче.")),
    (re.compile(r"^(?:тише|потише|убавь(?: звук| громкость)?|сделай потише|уменьши (?:звук|громкость)|"
                r"quieter|volume down|turn it down)$", re.I), QuickCommand("change_volume", {"delta": -10}, "Сделал тише.")),
    (re.compile(r"^(?:выключи звук|отключи звук|без звука|заглуши(?: звук)?|mute|mute (?:the )?sound)$", re.I),
     QuickCommand("set_mute", {"muted": True}, "Звук выключен.")),
    (re.compile(r"^(?:включи звук|верни звук|unmute)$", re.I), QuickCommand("set_mute", {"muted": False}, "Звук включён.")),
    (re.compile(r"^(?:громкость на максимум|максимальная громкость|max volume)$", re.I),
     QuickCommand("set_volume", {"level": 100}, "Громкость на максимуме.")),
    (re.compile(r"^(?:пауза|поставь на паузу|останови музыку|стоп музыка|продолжи(?: музыку)?|играй|"
                r"pause|play|resume)$", re.I), QuickCommand("media_control", {"action": "play_pause"}, "Готово.")),
    (re.compile(r"^(?:следующ\w+(?: трек| песн\w*| видео)?|дальше|переключи (?:трек|песню)|next(?: track| song)?)$", re.I),
     QuickCommand("media_control", {"action": "next"}, "Следующий трек.")),
    (re.compile(r"^(?:предыдущ\w+(?: трек| песн\w*)?|верни (?:трек|песню)|previous(?: track| song)?)$", re.I),
     QuickCommand("media_control", {"action": "previous"}, "Предыдущий трек.")),
    (re.compile(r"^(?:заблокируй|заблокировать|блокировка|lock)(?: (?:компьютер|пк|экран|комп|computer|screen|pc))?$", re.I),
     QuickCommand("lock_computer", {}, "Блокирую компьютер.")),
    (re.compile(r"^(?:сверни (?:все|всё)(?: окна)?|покажи рабочий стол|minimize all|show desktop)$", re.I),
     QuickCommand("minimize_all", {}, "Сворачиваю все окна.")),
    (re.compile(r"^(?:сделай |сделать )?(?:скриншот|снимок экрана|скрин|screenshot|take a screenshot)$", re.I),
     QuickCommand("launch_app", {"name": "screenshot"}, "Выделите область экрана для снимка.")),
]

_ENGINES = {
    "ютубе": "youtube", "ютуб": "youtube", "youtube": "youtube",
    "яндексе": "yandex", "яндекс": "yandex", "yandex": "yandex",
    "гугле": "google", "гугл": "google", "google": "google", "интернете": "google", "internet": "google",
    "сети": "google",
    "википедии": "wikipedia", "wikipedia": "wikipedia",
    "картах": "maps", "maps": "maps",
}

_LOOK = re.compile(
    r"^(?:что (?:сейчас )?(?:у меня )?на (?:экране|мониторе)|посмотри на (?:экран|монитор)|глянь на экран|"
    r"что ты видишь(?: на экране)?|опиши (?:экран|что на экране)|what'?s on (?:my |the )?screen|"
    r"look at (?:my |the )?screen)$", re.IGNORECASE)
_LOOK_ASK = re.compile(r"^(?:посмотри на экран|глянь на экран|look at (?:my |the )?screen)[,\s]+(?:и\s+|and\s+)?(.+)$",
                       re.IGNORECASE)
_OCR = re.compile(
    r"^(?:(?:прочитай|прочти|распознай|считай|скопируй)(?: весь)? текст(?: (?:с|со|на))? (?:экран\w*|монитор\w*)|"
    r"(?:прочитай|прочти) (?:что )?(?:написано )?на экране|read (?:the )?(?:text on )?(?:my |the )?screen)$",
    re.IGNORECASE)
_REMEMBER = re.compile(r"^(?:запомни|запомните|запиши в память|remember)[,:]?\s*(?:что|that)?\s+(.+)$", re.IGNORECASE)
_RECALL = re.compile(
    r"^(?:что ты (?:помнишь|знаешь) (?:обо мне|про меня)|что ты помнишь|что у тебя в памяти|покажи (?:свою )?память|"
    r"what do you (?:remember|know) about me|what do you remember)$", re.IGNORECASE)
_FORGET = re.compile(r"^(?:забудь|забудьте|удали из памяти|forget)[,:]?\s*(?:про|о|об|что|about|that)?\s+(.+)$",
                     re.IGNORECASE)
_WATCH_CANCEL = re.compile(
    r"^(?:хватит ждать|отмени ожидание|не жди|перестань ждать|stop waiting|cancel (?:the )?watch)$", re.IGNORECASE)
_WATCH_STATUS = re.compile(
    r"^(?:что ты (?:ждёшь|ждешь)|статус ожидания|what are you waiting for)$", re.IGNORECASE)
_WATCH_CLOSE = re.compile(
    r"^(?:(?:скажи|сообщи),?\s+когда\s+(?:это\s+)?окно\s+закроется|tell me when (?:this )?window closes)$",
    re.IGNORECASE)
_WATCH_ERROR = re.compile(
    r"^(?:(?:скажи|сообщи),?\s+когда\s+(?:в\s+этом\s+окне\s+)?появится\s+ошибка|"
    r"tell me when (?:an )?error appears)$", re.IGNORECASE)
_WATCH_TEXT = re.compile(
    r"^(?:(?:скажи|сообщи),?\s+когда\s+(?:в\s+этом\s+окне\s+)?появится\s+(.+)|"
    r"(?:tell me|say) when\s+(.+?)\s+appears)$", re.IGNORECASE)

_RESEARCH = re.compile(
    r"^(?:что пишут (?:в интернете |в сети )?(?:о|об|про)|узнай (?:в интернете )?(?:о|об|про)|"
    r"поищи (?:информацию|инфу|в интернете информацию) (?:о|об|про)|найди (?:информацию|инфу) (?:о|об|про)|"
    r"перескажи (?:статьи|новости|что пишут) (?:о|об|про)|последние новости (?:о|об|про)|"
    r"research|find info(?:rmation)? (?:about|on))\s+(.+)$", re.IGNORECASE)
_COMPARE = re.compile(r"^(?:сравни (?:источники|мнения|что пишут) (?:о|об|про)|compare sources (?:about|on))\s+(.+)$",
                      re.IGNORECASE)

# "включи музыку/песню X" → YouTube search.
_PLAY = re.compile(r"^(?:включи|поставь|play)\s+(?:музыку|песню|трек|видео|клип|song|music|video)?\s*(.*)$", re.I)


def _clean(text: str) -> str:
    t = _WAKE.sub("", text.strip())
    t = _POLITE.sub(" ", t)
    t = re.sub(r"[.!?…]+$", "", t.strip())
    return re.sub(r"\s+", " ", t).strip(" ,")


def _is_english(text: str) -> bool:
    return not re.search(r"[а-яё]", text, re.IGNORECASE)


def match(text: str) -> QuickCommand | None:
    """Return a command for clear, unambiguous phrases; None means "ask the model"."""
    t = _clean(text)
    if not t or len(t) > 120:
        return None
    low = t.lower().replace("ё", "е")
    en = _is_english(t)

    for pattern, cmd in _PHRASES:
        if pattern.match(low):
            return QuickCommand(cmd.tool, dict(cmd.args), None if en else cmd.reply, en)

    if _LOOK.match(low):
        return QuickCommand("look_at_screen", {"question": ""}, None, en)
    m = _LOOK_ASK.match(t)
    if m:
        return QuickCommand("look_at_screen", {"question": m.group(1).strip()}, None, en)
    if _OCR.match(low):
        return QuickCommand("read_screen_text", {}, None, en)
    if _WATCH_CANCEL.match(low):
        return QuickCommand("watch_window", {"action": "cancel"}, None, en)
    if _WATCH_STATUS.match(low):
        return QuickCommand("watch_window", {"action": "status"}, None, en)
    if _WATCH_CLOSE.match(low):
        return QuickCommand("watch_window", {"action": "start", "kind": "closed"}, None, en)
    if _WATCH_ERROR.match(low):
        return QuickCommand("watch_window", {"action": "start", "kind": "error"}, None, en)
    m = _WATCH_TEXT.match(t)
    if m:
        needle = (m.group(1) or m.group(2) or "").strip()
        return QuickCommand("watch_window", {"action": "start", "kind": "text", "text": needle}, None, en)
    m = _REMEMBER.match(t)
    if m:
        fact = m.group(1).strip()
        return QuickCommand("remember", {"text": fact[:1].upper() + fact[1:]}, None, en)
    if _RECALL.match(low):
        return QuickCommand("recall", {"query": ""}, None, en)
    m = _FORGET.match(t)
    if m and not re.match(r"^(?:все|всё|everything)$", m.group(1).strip(), re.IGNORECASE):
        return QuickCommand("forget", {"query": m.group(1).strip()}, None, en)

    m = _COMPARE.match(t)
    if m:
        return QuickCommand("web_research", {"query": m.group(1).strip(), "mode": "compare"}, None, en)
    m = _RESEARCH.match(t)
    if m:
        return QuickCommand("web_research", {"query": m.group(1).strip(), "mode": "summary"}, None, en)

    m = _VOLUME_SET.match(low)
    if m:
        return QuickCommand("set_volume", {"level": min(100, int(m.group(1)))}, None, en)

    if re.match(r"^(?:который час|сколько времени|сколько сейчас времени|what time is it|время)$", low):
        now = dt.datetime.now()
        return QuickCommand(None, {}, (f"It's {now:%H:%M}." if en else f"Сейчас {now:%H:%M}."), en)
    if re.match(r"^(?:какое сегодня число|какая сегодня дата|какой сегодня день|what(?:'s| is) the date(?: today)?)$", low):
        now = dt.datetime.now()
        months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября",
                  "октября", "ноября", "декабря"]
        days = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
        reply = (f"Today is {now:%A, %B %d}." if en
                 else f"Сегодня {days[now.weekday()]}, {now.day} {months[now.month - 1]}.")
        return QuickCommand(None, {}, reply, en)

    m = _SEARCH.match(t)
    if m:
        query = m.group(1).strip()
        engine = "google"
        w = _WHERE.search(query) or _WHERE_PREFIX.match(query)
        if w:
            engine = _ENGINES.get(w.group(1).lower(), "google")
            query = (query[:w.start()] + query[w.end():]).strip()
        if query:
            return QuickCommand("web_search", {"query": query, "engine": engine}, None, en)

    m = _OPEN.match(t)
    if m:
        target = m.group(1).strip()
        verb = low.split()[0]
        w = _WHERE.search(target)
        if w and verb in ("включи", "включить", "play"):
            query = target[:w.start()].strip()
            if query:
                return QuickCommand("web_search", {"query": query, "engine": _ENGINES.get(w.group(1).lower(), "youtube")},
                                    None, en)
        spec = find_app(target)
        if spec is not None:
            if spec.uris and spec.uris[0].startswith("shell:"):
                return QuickCommand("open_file", {"path": spec.id}, None, en)
            return QuickCommand("launch_app", {"name": spec.id}, None, en)
        site = find_site(target)
        if site:
            return QuickCommand("open_url", {"url": site}, None, en)
        if verb in ("включи", "включить"):
            pm = _PLAY.match(t)
            query = (pm.group(1) if pm else target).strip()
            if query:
                return QuickCommand("web_search", {"query": query, "engine": "youtube"},
                                    None if en else f"Ищу «{query}» на YouTube.", en)
            return None
        # Unknown program name: let the launcher search the Start menu / installed apps.
        if verb in ("открой", "открыть", "откройте", "запусти", "запустить", "запустите", "open", "launch", "run",
                    "start") and len(normalize(target).split()) <= 4:
            return QuickCommand("launch_app", {"name": target}, None, en)
        return None

    m = _PLAY.match(t)
    if m and low.split()[0] in ("включи", "play") and m.group(1).strip():
        query = m.group(1).strip()
        return QuickCommand("web_search", {"query": query, "engine": "youtube"},
                            None if en else f"Ищу «{query}» на YouTube.", en)

    m = _CLOSE.match(t)
    if m:
        target = m.group(1).strip()
        spec = find_app(target)
        if spec is not None and spec.procs:
            # Closing an app the user explicitly named is not destructive for data in most apps,
            # but we still let the model confirm when it is a browser/editor (unsaved work).
            if spec.id in ("notepad", "calculator", "paint", "spotify", "steam", "discord", "telegram", "vlc",
                           "taskmgr", "yandex_music", "whatsapp", "viber", "zoom", "skype"):
                return QuickCommand("close_app", {"name": spec.id, "confirmed": True}, None, en)
        return None
    return None
