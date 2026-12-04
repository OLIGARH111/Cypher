"""Tool schemas in OpenAI function-calling format."""

from __future__ import annotations

TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "get_volume",
            "description": "Get the current Windows master volume level (0-100) and mute state.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_volume",
            "description": (
                "Set Windows master volume. Use when the user asks to adjust volume, "
                "make it louder/quieter, or set to a specific level. "
                "Call get_volume first if the user says 'louder' or 'quieter' without specifying a number."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "level": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "Volume level from 0 (silent) to 100 (maximum).",
                    }
                },
                "required": ["level"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_mute",
            "description": "Mute or unmute Windows audio output.",
            "parameters": {
                "type": "object",
                "properties": {
                    "muted": {"type": "boolean", "description": "true to mute, false to unmute."}
                },
                "required": ["muted"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "launch_app",
            "description": (
                "Launch an application, Windows settings page or a standard folder by its common name "
                "(Russian or English), Start-menu name, or full path to an .exe. "
                "Examples: 'notepad', 'калькулятор', 'telegram', 'discord', 'spotify', 'steam', 'chrome', "
                "'проводник', 'загрузки', 'параметры', 'диспетчер задач', 'obs', 'word', 'minecraft'. "
                "If the desktop app is not installed, its web version may be opened instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Application name or executable (e.g. 'notepad', 'code', 'chrome').",
                    }
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "change_volume",
            "description": "Make the sound louder or quieter relative to the current level.",
            "parameters": {
                "type": "object",
                "properties": {
                    "delta": {"type": "integer", "minimum": -100, "maximum": 100,
                              "description": "Change in percent, e.g. 10 (louder) or -10 (quieter)."}
                },
                "required": ["delta"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_url",
            "description": (
                "Open a website in the default browser. Accepts a full URL, a domain (e.g. 'habr.com') "
                "or a well-known site name ('youtube', 'вк', 'gmail', 'github', 'кинопоиск', 'погода')."
            ),
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string", "description": "URL, domain or site name."}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Open a web search for the query in the browser (Google, Yandex, YouTube, Wikipedia or maps).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What to search for."},
                    "engine": {"type": "string", "enum": ["google", "yandex", "youtube", "wikipedia", "maps"],
                               "description": "Where to search. Default google; use youtube for music/videos."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "media_control",
            "description": "Control music/video playback with media keys: play/pause, next or previous track.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["play_pause", "next", "previous", "stop"]},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lock_computer",
            "description": "Lock the Windows session (lock screen).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "minimize_all",
            "description": "Minimize all windows and show the desktop.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "close_app",
            "description": (
                "Close (terminate) a running application by name, e.g. 'chrome', 'telegram'. Destructive: "
                "ask the user for confirmation and set confirmed=true only after they agree."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "confirmed": {"type": "boolean"},
                },
                "required": ["name", "confirmed"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_windows",
            "description": "List all visible application windows currently open on the desktop.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "focus_window",
            "description": "Bring a window to the foreground by matching part of its title.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Part of the window title to match (case-insensitive).",
                    }
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "close_window",
            "description": (
                "Close a window. This is a potentially destructive action: "
                "always ask the user for confirmation and set confirmed=true only after they agree."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Part of the window title to match (case-insensitive).",
                    },
                    "confirmed": {
                        "type": "boolean",
                        "description": "Must be true to actually close the window. Set to false to just ask.",
                    },
                },
                "required": ["title", "confirmed"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_file",
            "description": "Open a file with its default application, or open a folder in Explorer. Also accepts standard folder names: 'загрузки', 'документы', 'рабочий стол', 'изображения', 'корзина'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute or relative path to the file or folder.",
                    }
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "shutdown_computer",
            "description": (
                "Shut down, restart, or put the computer to sleep. "
                "This is a dangerous action: always confirm with the user before calling with confirmed=true. "
                "If the user just mentions it without explicit intent, call with confirmed=false first."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["shutdown", "restart", "sleep"],
                        "description": "What to do: shutdown, restart, or sleep.",
                    },
                    "confirmed": {
                        "type": "boolean",
                        "description": "Must be true to execute. Set false to just ask the user.",
                    },
                },
                "required": ["action", "confirmed"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_system_info",
            "description": "Get current system resource usage: CPU, RAM, disk, battery, uptime.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

TOOL_NAMES = {t["function"]["name"] for t in TOOLS}
