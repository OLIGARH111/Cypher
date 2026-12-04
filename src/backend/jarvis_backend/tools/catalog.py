"""Known applications, folders and websites with Russian/English names (JARVIS 0.4).

Pure data plus name matching, so it can be tested on any platform. Each application lists
launch candidates in priority order; the Windows launcher tries them one by one and only
reports success when one of them really started.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class AppSpec:
    id: str
    title: str
    names: tuple[str, ...]
    # Absolute paths with %ENV% variables, tried first (most reliable).
    paths: tuple[str, ...] = ()
    # Executable names resolved through "App Paths" in the registry and PATH.
    exes: tuple[str, ...] = ()
    # URI schemes / shell targets (e.g. "tg://", "ms-settings:", "shell:Downloads").
    uris: tuple[str, ...] = ()
    # Start menu / desktop shortcut names to look for.
    start: tuple[str, ...] = ()
    # Website opened when the desktop app is not installed.
    web: str = ""
    # Command-line arguments for paths (e.g. Discord's Update.exe).
    args: str = ""
    # Process image names for closing the app.
    procs: tuple[str, ...] = field(default_factory=tuple)


PF = "%ProgramFiles%"
PF86 = "%ProgramFiles(x86)%"
LAD = "%LOCALAPPDATA%"
AD = "%APPDATA%"

APPS: tuple[AppSpec, ...] = (
    AppSpec("browser", "Браузер", ("браузер", "browser", "интернет", "веб браузер", "web browser"),
            web="https://www.google.com"),
    AppSpec("chrome", "Google Chrome", ("chrome", "google chrome", "хром", "гугл хром", "хроме"),
            paths=(rf"{PF}\Google\Chrome\Application\chrome.exe", rf"{PF86}\Google\Chrome\Application\chrome.exe",
                   rf"{LAD}\Google\Chrome\Application\chrome.exe"),
            exes=("chrome.exe",), start=("Google Chrome",), procs=("chrome.exe",)),
    AppSpec("edge", "Microsoft Edge", ("edge", "microsoft edge", "эдж", "едж", "майкрософт эдж"),
            paths=(rf"{PF86}\Microsoft\Edge\Application\msedge.exe", rf"{PF}\Microsoft\Edge\Application\msedge.exe"),
            exes=("msedge.exe",), uris=("microsoft-edge:https://www.bing.com",), start=("Microsoft Edge",),
            procs=("msedge.exe",)),
    AppSpec("firefox", "Firefox", ("firefox", "mozilla", "mozilla firefox", "файрфокс", "фаерфокс", "мозилла"),
            paths=(rf"{PF}\Mozilla Firefox\firefox.exe", rf"{PF86}\Mozilla Firefox\firefox.exe"),
            exes=("firefox.exe",), start=("Firefox",), procs=("firefox.exe",)),
    AppSpec("yandex_browser", "Яндекс Браузер", ("яндекс браузер", "yandex browser", "браузер яндекс"),
            paths=(rf"{LAD}\Yandex\YandexBrowser\Application\browser.exe",
                   rf"{PF}\Yandex\YandexBrowser\Application\browser.exe"),
            start=("Yandex", "Яндекс"), procs=("browser.exe",)),
    AppSpec("opera_gx", "Opera GX", ("opera gx", "опера gx", "опера гх", "опера джи икс"),
            paths=(rf"{LAD}\Programs\Opera GX\opera.exe", rf"{LAD}\Programs\Opera GX\launcher.exe"),
            start=("Opera GX",), procs=("opera.exe",)),
    AppSpec("opera", "Opera", ("opera", "опера"),
            paths=(rf"{LAD}\Programs\Opera\opera.exe", rf"{LAD}\Programs\Opera\launcher.exe",
                   rf"{PF}\Opera\launcher.exe"),
            start=("Opera",), procs=("opera.exe",)),
    AppSpec("telegram", "Telegram", ("telegram", "телеграм", "телеграмм", "телега", "тг", "телеграма", "телеграмма"),
            paths=(rf"{AD}\Telegram Desktop\Telegram.exe", rf"{LAD}\Telegram Desktop\Telegram.exe",
                   rf"{PF}\Telegram Desktop\Telegram.exe"),
            uris=("tg://",), start=("Telegram",), web="https://web.telegram.org", procs=("Telegram.exe",)),
    AppSpec("discord", "Discord", ("discord", "дискорд", "дискорда"),
            paths=(rf"{LAD}\Discord\Update.exe",), args="--processStart Discord.exe",
            uris=("discord://",), start=("Discord",), web="https://discord.com/app", procs=("Discord.exe",)),
    AppSpec("spotify", "Spotify", ("spotify", "спотифай", "спотифи"),
            paths=(rf"{AD}\Spotify\Spotify.exe",), uris=("spotify:",), start=("Spotify",),
            web="https://open.spotify.com", procs=("Spotify.exe",)),
    AppSpec("steam", "Steam", ("steam", "стим"),
            paths=(rf"{PF86}\Steam\steam.exe", rf"{PF}\Steam\steam.exe"), uris=("steam://open/main",),
            start=("Steam",), web="https://store.steampowered.com", procs=("steam.exe",)),
    AppSpec("epic", "Epic Games", ("epic games", "epic", "эпик геймс", "эпик", "епик"),
            paths=(rf"{PF86}\Epic Games\Launcher\Portal\Binaries\Win32\EpicGamesLauncher.exe",
                   rf"{PF}\Epic Games\Launcher\Portal\Binaries\Win64\EpicGamesLauncher.exe"),
            uris=("com.epicgames.launcher://",), start=("Epic Games",), procs=("EpicGamesLauncher.exe",)),
    AppSpec("battlenet", "Battle.net", ("battle.net", "battlenet", "батлнет", "батл нет", "близзард"),
            paths=(rf"{PF86}\Battle.net\Battle.net Launcher.exe",), uris=("battlenet://",), start=("Battle.net",)),
    AppSpec("minecraft", "Minecraft", ("minecraft", "майнкрафт", "майн"),
            uris=("minecraft://",), start=("Minecraft",)),
    AppSpec("roblox", "Roblox", ("roblox", "роблокс"),
            uris=("roblox://",), start=("Roblox",), web="https://www.roblox.com"),
    AppSpec("whatsapp", "WhatsApp", ("whatsapp", "ватсап", "вотсап", "вацап", "ватсапп"),
            uris=("whatsapp://",), start=("WhatsApp",), web="https://web.whatsapp.com", procs=("WhatsApp.exe",)),
    AppSpec("viber", "Viber", ("viber", "вайбер"),
            paths=(rf"{LAD}\Viber\Viber.exe",), uris=("viber://",), start=("Viber",), procs=("Viber.exe",)),
    AppSpec("zoom", "Zoom", ("zoom", "зум"),
            paths=(rf"{AD}\Zoom\bin\Zoom.exe", rf"{PF}\Zoom\bin\Zoom.exe"), uris=("zoommtg://",),
            start=("Zoom",), web="https://zoom.us", procs=("Zoom.exe",)),
    AppSpec("skype", "Skype", ("skype", "скайп"), uris=("skype:",), start=("Skype",),
            web="https://web.skype.com", procs=("Skype.exe",)),
    AppSpec("teams", "Microsoft Teams", ("teams", "microsoft teams", "тимс", "тимз"),
            exes=("ms-teams.exe", "Teams.exe"), uris=("msteams:",), start=("Microsoft Teams", "Teams"),
            web="https://teams.microsoft.com", procs=("ms-teams.exe", "Teams.exe")),
    AppSpec("slack", "Slack", ("slack", "слак", "слэк"),
            paths=(rf"{LAD}\slack\slack.exe",), uris=("slack://",), start=("Slack",), web="https://app.slack.com",
            procs=("slack.exe",)),
    AppSpec("yandex_music", "Яндекс Музыка", ("яндекс музыка", "yandex music", "яндекс музыку"),
            start=("Яндекс Музыка", "Yandex Music"), web="https://music.yandex.ru"),
    AppSpec("vscode", "Visual Studio Code", ("vs code", "vscode", "visual studio code", "вс код", "вскод", "вижуал студио код",
                                             "code"),
            paths=(rf"{LAD}\Programs\Microsoft VS Code\Code.exe", rf"{PF}\Microsoft VS Code\Code.exe"),
            uris=("vscode://",), start=("Visual Studio Code",), procs=("Code.exe",)),
    AppSpec("visual_studio", "Visual Studio", ("visual studio", "вижуал студио"), exes=("devenv.exe",),
            start=("Visual Studio 2022", "Visual Studio 2019", "Visual Studio"), procs=("devenv.exe",)),
    AppSpec("pycharm", "PyCharm", ("pycharm", "пайчарм"), start=("PyCharm",), procs=("pycharm64.exe",)),
    AppSpec("notepadpp", "Notepad++", ("notepad++", "notepad plus plus", "нотпад плюс плюс", "блокнот плюс плюс"),
            paths=(rf"{PF}\Notepad++\notepad++.exe", rf"{PF86}\Notepad++\notepad++.exe"), start=("Notepad++",),
            procs=("notepad++.exe",)),
    AppSpec("obs", "OBS Studio", ("obs", "obs studio", "обс", "обс студио"),
            paths=(rf"{PF}\obs-studio\bin\64bit\obs64.exe",), start=("OBS Studio",), procs=("obs64.exe",)),
    AppSpec("vlc", "VLC", ("vlc", "влс", "vlc плеер"), paths=(rf"{PF}\VideoLAN\VLC\vlc.exe", rf"{PF86}\VideoLAN\VLC\vlc.exe"),
            start=("VLC media player",), procs=("vlc.exe",)),
    AppSpec("photoshop", "Photoshop", ("photoshop", "фотошоп"), exes=("Photoshop.exe",), start=("Adobe Photoshop",),
            procs=("Photoshop.exe",)),
    AppSpec("word", "Word", ("word", "microsoft word", "ворд", "майкрософт ворд"), exes=("winword.exe",), start=("Word",),
            web="https://www.office.com/launch/word", procs=("WINWORD.EXE",)),
    AppSpec("excel", "Excel", ("excel", "microsoft excel", "эксель", "ексель", "иксель"), exes=("excel.exe",),
            start=("Excel",), web="https://www.office.com/launch/excel", procs=("EXCEL.EXE",)),
    AppSpec("powerpoint", "PowerPoint", ("powerpoint", "power point", "повер поинт", "пауэрпоинт", "поверпоинт",
                                         "пауэр поинт", "презентации"),
            exes=("powerpnt.exe",), start=("PowerPoint",), web="https://www.office.com/launch/powerpoint",
            procs=("POWERPNT.EXE",)),
    AppSpec("outlook", "Outlook", ("outlook", "аутлук"), exes=("outlook.exe", "olk.exe"), uris=("outlookmail:",),
            start=("Outlook",), web="https://outlook.live.com", procs=("OUTLOOK.EXE", "olk.exe")),
    AppSpec("onenote", "OneNote", ("onenote", "ван ноут", "ваннот"), exes=("onenote.exe",), uris=("onenote:",),
            start=("OneNote",)),
    AppSpec("notepad", "Блокнот", ("notepad", "блокнот", "блокнотик", "текстовый редактор"), exes=("notepad.exe",),
            procs=("notepad.exe",)),
    AppSpec("calculator", "Калькулятор", ("calculator", "calc", "калькулятор", "калькулятора"), exes=("calc.exe",),
            uris=("calculator:",), procs=("CalculatorApp.exe", "calc.exe")),
    AppSpec("paint", "Paint", ("paint", "mspaint", "пейнт", "паинт", "пэйнт", "рисовалку"), exes=("mspaint.exe",),
            uris=("ms-paint:",), procs=("mspaint.exe",)),
    AppSpec("explorer", "Проводник", ("explorer", "file explorer", "проводник", "файлы", "мой компьютер",
                                       "этот компьютер", "мои файлы"), exes=("explorer.exe",)),
    AppSpec("cmd", "Командная строка", ("cmd", "command prompt", "командная строка", "командную строку", "консоль",
                                         "командной строки"), exes=("cmd.exe",)),
    AppSpec("powershell", "PowerShell", ("powershell", "power shell", "пауэршелл", "павершелл", "повершелл"),
            exes=("powershell.exe",)),
    AppSpec("terminal", "Терминал", ("terminal", "windows terminal", "терминал"), exes=("wt.exe",),
            start=("Terminal", "Терминал")),
    AppSpec("taskmgr", "Диспетчер задач", ("task manager", "taskmgr", "диспетчер задач", "диспетчер"),
            exes=("taskmgr.exe",)),
    AppSpec("control", "Панель управления", ("control panel", "панель управления", "панель управление"),
            exes=("control.exe",)),
    AppSpec("devmgmt", "Диспетчер устройств", ("device manager", "диспетчер устройств"), exes=("devmgmt.msc",)),
    AppSpec("regedit", "Редактор реестра", ("regedit", "реестр", "редактор реестра"), exes=("regedit.exe",)),
    AppSpec("settings", "Параметры Windows", ("settings", "windows settings", "параметры", "настройки", "настройки windows",
                                              "параметры windows", "настройки компьютера", "настройки виндовс"),
            uris=("ms-settings:",)),
    AppSpec("bluetooth", "Bluetooth", ("bluetooth", "блютуз", "блютус"), uris=("ms-settings:bluetooth",)),
    AppSpec("wifi", "Wi-Fi", ("wifi", "wi-fi", "вайфай", "вай фай", "сеть"), uris=("ms-settings:network-wifi",)),
    AppSpec("display", "Экран", ("display settings", "настройки экрана", "экран"), uris=("ms-settings:display",)),
    AppSpec("sound", "Звук", ("sound settings", "настройки звука"), uris=("ms-settings:sound",)),
    AppSpec("update", "Центр обновления", ("windows update", "обновления", "центр обновления", "обновления windows"),
            uris=("ms-settings:windowsupdate",)),
    AppSpec("store", "Microsoft Store", ("store", "microsoft store", "магазин", "магазин приложений", "майкрософт стор"),
            uris=("ms-windows-store:",)),
    AppSpec("screenshot", "Ножницы", ("screenshot", "snipping tool", "скриншот", "снимок экрана", "ножницы",
                                      "скрин"),
            uris=("ms-screenclip:",), exes=("SnippingTool.exe",)),
    AppSpec("camera", "Камера", ("camera", "камера", "камеру"), uris=("microsoft.windows.camera:",)),
    AppSpec("photos", "Фотографии", ("photos", "фотографии", "фото"), uris=("ms-photos:",)),
    AppSpec("clock", "Часы", ("clock", "alarm", "часы", "будильник", "таймер", "секундомер"), uris=("ms-clock:",)),
    AppSpec("calendar", "Календарь", ("calendar", "календарь"), uris=("outlookcal:",),
            web="https://calendar.google.com"),
    AppSpec("xbox", "Xbox", ("xbox", "иксбокс"), uris=("xbox:",), start=("Xbox",)),
    # Folders
    AppSpec("downloads", "Загрузки", ("downloads", "загрузки", "папка загрузки", "папку загрузки", "закачки"),
            uris=("shell:Downloads",)),
    AppSpec("documents", "Документы", ("documents", "документы", "мои документы", "папка документы", "папку документы"),
            uris=("shell:Personal",)),
    AppSpec("desktop", "Рабочий стол", ("desktop", "рабочий стол", "папка рабочий стол"), uris=("shell:Desktop",)),
    AppSpec("pictures", "Изображения", ("pictures", "изображения", "картинки", "папка изображения",
                                        "папку изображения", "папку картинки"), uris=("shell:My Pictures",)),
    AppSpec("music_folder", "Музыка", ("music folder", "папка музыка", "папку музыка", "папку с музыкой"),
            uris=("shell:My Music",)),
    AppSpec("video_folder", "Видео", ("videos", "папка видео", "папку видео"), uris=("shell:My Video",)),
    AppSpec("recycle", "Корзина", ("recycle bin", "корзина", "корзину"), uris=("shell:RecycleBinFolder",)),
)

SITES: dict[str, tuple[str, ...]] = {
    "https://www.youtube.com": ("youtube", "ютуб", "ютюб", "ютубе", "ю туб", "youtube.com"),
    "https://www.google.com": ("google", "гугл", "гугле"),
    "https://ya.ru": ("яндекс", "yandex", "ya.ru"),
    "https://vk.com": ("вк", "вконтакте", "в контакте", "vk", "vkontakte"),
    "https://ok.ru": ("одноклассники", "ok.ru"),
    "https://mail.google.com": ("gmail", "джимейл", "гугл почта", "почта google"),
    "https://mail.yandex.ru": ("яндекс почта", "почта яндекс", "почта", "почту"),
    "https://e.mail.ru": ("mail.ru", "мейл ру", "майл ру"),
    "https://github.com": ("github", "гитхаб", "гит хаб"),
    "https://chatgpt.com": ("chatgpt", "chat gpt", "чат gpt", "чат джипити", "чатгпт", "чат гпт"),
    "https://www.twitch.tv": ("twitch", "твич"),
    "https://ru.wikipedia.org": ("википедия", "википедию", "wikipedia", "вики"),
    "https://yandex.ru/maps": ("карты", "яндекс карты", "maps", "карта"),
    "https://translate.yandex.ru": ("переводчик", "translator", "яндекс переводчик"),
    "https://translate.google.com": ("гугл переводчик", "google translate"),
    "https://www.kinopoisk.ru": ("кинопоиск", "kinopoisk"),
    "https://www.avito.ru": ("авито", "avito"),
    "https://www.ozon.ru": ("озон", "ozon"),
    "https://www.wildberries.ru": ("вайлдберриз", "вайлдбериз", "валдберис", "wildberries", "вб"),
    "https://www.tiktok.com": ("tiktok", "тикток", "тик ток"),
    "https://www.instagram.com": ("instagram", "инстаграм", "инста", "инсту"),
    "https://x.com": ("twitter", "твиттер", "икс"),
    "https://www.reddit.com": ("reddit", "реддит", "редит"),
    "https://www.pinterest.com": ("pinterest", "пинтерест"),
    "https://habr.com": ("хабр", "habr"),
    "https://www.netflix.com": ("netflix", "нетфликс"),
    "https://rutube.ru": ("rutube", "рутуб"),
    "https://dzen.ru": ("дзен", "яндекс дзен", "dzen"),
    "https://www.gosuslugi.ru": ("госуслуги", "gosuslugi"),
    "https://yandex.ru/pogoda": ("погода", "погоду", "weather"),
    "https://music.yandex.ru": ("яндекс музыка сайт",),
    "https://web.telegram.org": ("телеграм веб", "веб телеграм", "telegram web"),
    "https://www.deepl.com/translator": ("deepl", "дипл"),
    "https://claude.ai": ("claude", "клод"),
}

_FILLERS = (
    "пожалуйста", "please", "приложение", "приложения", "программу", "программа", "программку", "прогу", "app",
    "application", "the", "мне", "мой", "мою", "моё", "мое", "сайт", "website", "site", "игру", "игра",
)
_TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k",
    "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h",
    "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def normalize(text: str) -> str:
    """Lower-case, ё→е, strip quotes/punctuation and filler words."""
    t = text.lower().replace("ё", "е")
    t = re.sub(r"[«»\"'`“”„!?,;:()\[\]]", " ", t)
    t = t.strip(" .")
    words = [w for w in t.split() if w not in _FILLERS]
    return " ".join(words).strip()


def translit(text: str) -> str:
    return text.translate(_TRANSLIT)


def _alias_index() -> dict[str, AppSpec]:
    out: dict[str, AppSpec] = {}
    for spec in APPS:
        for name in (spec.id, *spec.names):
            out.setdefault(normalize(name), spec)
    return out


_APP_ALIASES = _alias_index()
_SITE_ALIASES = {normalize(alias): url for url, aliases in SITES.items() for alias in aliases}


def find_app(name: str) -> AppSpec | None:
    """Exact alias match first, then close fuzzy matches (speech recognition makes typos)."""
    key = normalize(name)
    if not key:
        return None
    if key in _APP_ALIASES:
        return _APP_ALIASES[key]
    close = difflib.get_close_matches(key, list(_APP_ALIASES), n=1, cutoff=0.84)
    return _APP_ALIASES[close[0]] if close else None


def find_site(name: str) -> str | None:
    key = normalize(name)
    if not key:
        return None
    if key in _SITE_ALIASES:
        return _SITE_ALIASES[key]
    close = difflib.get_close_matches(key, list(_SITE_ALIASES), n=1, cutoff=0.86)
    if close:
        return _SITE_ALIASES[close[0]]
    return as_url(name)


_DOMAIN = re.compile(r"^(https?://)?([a-z0-9а-я-]+\.)+[a-zа-я]{2,}(/\S*)?$", re.IGNORECASE)


def as_url(text: str) -> str | None:
    t = text.strip().strip(".").replace(" точка ", ".").replace(" dot ", ".")
    if " " in t or not _DOMAIN.match(t):
        return None
    return t if t.lower().startswith(("http://", "https://")) else f"https://{t}"


def score_name(query: str, candidate: str) -> float:
    """0..100 similarity between a spoken name and a shortcut/app name."""
    q = normalize(query)
    c = normalize(candidate)
    if not q or not c:
        return 0.0
    variants = {q, translit(q)}
    best = 0.0
    for v in variants:
        if v == c:
            return 100.0
        words = c.split()
        if c.startswith(v + " ") or v in words:
            best = max(best, 90.0)
        elif len(v) >= 4 and v in c:
            best = max(best, 78.0)
        ratio = difflib.SequenceMatcher(None, v, c).ratio()
        best = max(best, ratio * 85.0)
        # Compare with the first words only ("Adobe Photoshop 2024" vs "photoshop").
        for w in words:
            if len(w) >= 3:
                best = max(best, difflib.SequenceMatcher(None, v, w).ratio() * 82.0)
    return best


_SKIP_SHORTCUTS = re.compile(
    r"(uninstall|деинстал|удален|удалить|readme|help|справка|website|веб-сайт|manual|license|лиценз|release notes|"
    r"documentation|документация|support|поддержка|changelog)",
    re.IGNORECASE,
)


def is_useful_shortcut(name: str) -> bool:
    return not _SKIP_SHORTCUTS.search(name)


SEARCH_ENGINES = {
    "google": "https://www.google.com/search?q={q}",
    "yandex": "https://yandex.ru/search/?text={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "wikipedia": "https://ru.wikipedia.org/w/index.php?search={q}",
    "maps": "https://yandex.ru/maps/?text={q}",
}
