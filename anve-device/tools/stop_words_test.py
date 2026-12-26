#!/usr/bin/env python3
"""The stop order the speaker hears by itself, over its own music (wake.stop_in): what the small English
model writes for spoken Hindi and English, as it wrote it on the box on 26 Dec 2026. No sound, no model.

    .venv/bin/python tools/stop_words_test.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

STOPS = ["ruko", "ruko ruko", "ruko ruko ruko", "zara ruko", "ruk jao", "rook jao", "rook jal", "band karo", "band kar do",
         "gana band karo", "ganabankaro", "bas", "bas karo", "bos karo", "boskaro", "chup", "roko", "stop", "stop youtube music",
         "hey anve ruko", "hey anve stop the music", "anve band karo", "pause karo", "gana rok doi", "stop karo", "bas karo one karo"]
OTHERS = ["a glala go", "a pachalukaro vapis", "jana hear do savala", "shuru sita lao", "minute beat it",
          "see that domain at pillage o", "is kolupe laggado", "this is kibat jana maria lagana", "b minute back then",
          "bs minute bakban karina", "bees minute baad band kar dena", "minute baad band kar", "band mat karna", "kisne gaya heya",
          "im a hot person here yeah ruko", "kesseria legado", "party shuru hobi here kuch dhamakidar lagau", "play nice song link in park",
          "you can see the music is very cool", "stop after ten minutes", "hey ganabaja del jidka koi b", "", "the", "you"]


def main() -> int:
    from anve_device.wake import stop_in
    bad = [words for words in STOPS if not stop_in(words.split())] + [f"(not) {words}" for words in OTHERS if stop_in(words.split())]
    for words in bad:
        print("  WRONG", words)
    print(f"{len(STOPS) + len(OTHERS) - len(bad)} of {len(STOPS) + len(OTHERS)} as intended")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
