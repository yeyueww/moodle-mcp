import json
import os
import re

from dotenv import load_dotenv

from .logger import logger

ENV_LOADED = False

DEBUG_DIR_ENV = "MOODLE_MCP_DEBUG_DIR"


def to_json_file(data, filename, folder=None):
    """Dump raw API data to a JSON file for debugging.

    Opt-in only: nothing is written unless ``folder`` is given or the
    ``MOODLE_MCP_DEBUG_DIR`` environment variable is set. A failed write is
    logged as a warning and never raises, so it cannot break a tool call.
    """
    folder = folder or getenv(DEBUG_DIR_ENV)
    if not folder:
        return

    path = os.path.join(folder, filename)
    try:
        os.makedirs(folder, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
    except OSError as e:
        logger.warning(f"Could not write debug file {path}: {e}")


def getenv(key: str, default: str = None) -> str:
    global ENV_LOADED

    if not ENV_LOADED:
        load_dotenv()
        ENV_LOADED = True

    return os.getenv(key, default)


_CJK_DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")}


def _cjk_number(numeral: str) -> int | None:
    """一 to 九十九 (and plain digits) as an int."""
    if numeral.isdigit():
        return int(numeral)
    if "十" in numeral:
        tens, _, ones = numeral.partition("十")
        value = (_CJK_DIGITS.get(tens, 0) if tens else 1) * 10 + (_CJK_DIGITS.get(ones, 0) if ones else 0)
        return value if all(c in _CJK_DIGITS for c in tens + ones) else None
    return _CJK_DIGITS.get(numeral) if len(numeral) == 1 else None


def normalize(text: str) -> str:
    """Lower case, with chapter numbers written one way: 第六章 / Ch. 6 / CH6 -> "chapter 6"."""
    def chapter(match):
        number = _cjk_number(match.group(1))
        return f" chapter {number} " if number is not None else match.group(0)

    lowered = re.sub(r"第\s*([零一二三四五六七八九十\d]{1,3})\s*章", chapter, text.lower())
    return re.sub(r"(?<![a-z])ch(?:apter|ap)?[\s_.\-]*(\d{1,2})(?!\d)", chapter, lowered)


def search_text(text: str) -> str:
    """Text as search compares it: normalized, with every run of white space one space."""
    return " ".join(normalize(text).split())
