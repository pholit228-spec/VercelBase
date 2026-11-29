"""Largo help extension.

Adds the Largo genetics section when the user invokes the existing /help command.
The legacy help message is left untouched.
"""

import re

_HELP_RE = re.compile(r"^\s*/help(?:@\w+)?\s*$", re.IGNORECASE)

LARGO_HELP = (
    "🧬 <b>Ларго</b>\n"
    "Ларго даёт плорты обоих родителей.\n"
    "• Любимая еда одного родителя → <b>2</b> его плорта, второй → <b>1</b>.\n"
    "• Любимая еда обоих → <b>2 + 2</b> плорта.\n"
    "• Не любимая еда → <b>1 + 1</b> плорт.\n"
    "• Максимум — <b>2 плорта каждого вида за одно кормление</b>."
)


async def handle_message(message) -> bool:
    text = (message.text or "").strip()
    if not _HELP_RE.match(text):
        return False

    try:
        await message.answer(LARGO_HELP, parse_mode="HTML")
    except Exception as exc:
        print(
            f"[largo_help] failed to send Largo help: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )
    return True
