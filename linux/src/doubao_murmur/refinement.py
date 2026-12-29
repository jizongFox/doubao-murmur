"""Clean a finished transcript with a second local model before it is pasted.

"S1-mini" by "Superwhisper", tuned for Chinese Qwen3-ASR transcripts, removes
filler words, stutters and repetitions. llama.cpp runs it on the CPU once per
transcript and exits, so nothing stays in memory. A small model can also
answer, translate or shorten what was said; whenever the result does not hold
the words of the transcript, the transcript itself is used.
"""

from __future__ import annotations

import difflib
import logging
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable

from gi.repository import GLib

from doubao_murmur.local_recognition import models_dir

logger = logging.getLogger(__name__)

PROGRAM = "llama-completion"
MODEL_FILE = "s1-mini-chinese-q8_0.gguf"
# The model was trained on at most 512 tokens, prompt included. On a Core Ultra
# 9 275HX, 35 characters took 0.9 s and 195 took 3 s; more threads were slower.
MAX_CHARACTERS = 300
TIMEOUT = 6.0
NUM_THREADS = 8

# The model only knows this exact prompt and control line.
_PROMPT = (
    "<|im_start|>system\n"
    "You are a text normalizer for speech-to-text transcripts. The input begins "
    "with a control line specifying the styling, structure, and context settings; "
    "clean the transcript to match those settings and output only the cleaned text."
    "<|im_end|>\n<|im_start|>user\n"
    "[Styling: semi-formal] [Structure: prose] [Context: general]\n"
    "{text}<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
)
_END = "[end of text]"  # printed when the model finished rather than ran out of tokens

_FILLER = re.compile(r"怎么说呢|[嗯呃额啊呀哦噢诶哎唉]")
_NUMERALS = "零〇一二三四五六七八九十百千万亿幺两"
_REPETITION = re.compile(rf"([^\d{_NUMERALS}]{{1,12}}?)\1+")
_NUMBER = re.compile(rf"\d+(?:[.:]\d+)*|[{_NUMERALS}]{{2,}}")
_NEGATION = re.compile(r"[不没别无未非]")
_MAX_EDIT = 3  # characters changed in one place


def is_available() -> bool:
    return shutil.which(PROGRAM) is not None and (models_dir() / MODEL_FILE).is_file()


def refine_text(text: str, done: Callable[[str], None]) -> None:
    """Call done on GTK with the cleaned text, or with text when it cannot be cleaned."""
    def work():
        try:
            result = _refine(text)
        except Exception:
            logger.exception("Text refinement failed")
            result = text
        GLib.idle_add(finish, result)

    def finish(result):
        done(result)
        return GLib.SOURCE_REMOVE

    threading.Thread(target=work, name="text-refinement", daemon=True).start()


def _refine(text: str) -> str:
    if len(text) > MAX_CHARACTERS:
        logger.info("Text not refined: %d characters", len(text))
        return text
    started = time.monotonic()
    try:
        run = subprocess.run(
            [
                PROGRAM, "-m", str(models_dir() / MODEL_FILE), "-no-cnv", "--no-display-prompt",
                "--simple-io", "--no-warmup", "--no-escape", "-ngl", "0", "-t", str(NUM_THREADS),
                "-c", "2048", "-n", str(2 * len(text) + 32), "--temp", "0",
                "-p", _PROMPT.format(text=text),
            ],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT, check=True,
            encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        logger.warning("Text not refined: no result after %.0f s", TIMEOUT)
        return text
    except subprocess.CalledProcessError as error:
        logger.warning("Text not refined: %s failed: %s", PROGRAM, error.stderr[-300:])
        return text
    output = run.stdout.strip()
    refined = output.removesuffix(_END).strip()
    kept = output.endswith(_END) and _keeps_content(text, refined)
    logger.info(
        "Text refined in %.1f s%s", time.monotonic() - started,
        "" if kept else ", result rejected: it changed more than filler words",
    )
    return refined if kept else text


def _keeps_content(text: str, refined: str) -> bool:
    """Report whether refined holds the words of text, apart from fillers and small fixes."""
    if "\n" in refined and "\n" not in text:
        return False  # pasted into a chat, a line break may send the message
    before, after = _words(text), _words(refined)
    if (not after or _NUMBER.findall(text) != _NUMBER.findall(refined)
            or set(before) & set(_NUMERALS) != set(after) & set(_NUMERALS)
            or len(_NEGATION.findall(before)) != len(_NEGATION.findall(after))):
        return False
    changes = difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
    return all(
        kind == "equal" or max(b - a, d - c) <= _MAX_EDIT for kind, a, b, c, d in changes
    )


def _words(text: str) -> str:
    """Return the letters of text without filler words and immediate repetitions."""
    letters = "".join(filter(str.isalnum, _FILLER.sub("", text))).lower()
    return _REPETITION.sub(r"\1", letters)
