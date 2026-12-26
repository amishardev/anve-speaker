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
OTHERS = ["hey anve ruko la la dao", "a glala go", "a pachalukaro vapis", "jana hear do savala", "shuru sita lao", "minute beat it",
          "see that domain at pillage o", "is kolupe laggado", "this is kibat jana maria lagana", "b minute back then",
          "bs minute bakban karina", "bees minute baad band kar dena", "minute baad band kar", "band mat karna", "kisne gaya heya",
          "im a hot person here yeah ruko", "kesseria legado", "party shuru hobi here kuch dhamakidar lagau", "play nice song link in park",
          "you can see the music is very cool", "stop after ten minutes", "hey ganabaja del jidka koi b", "", "the", "you"]


# "Hey ANVE" said over a song, as written on the owner's box on 26 Dec 2026, and what isn't her name.
NAMES = ["and we", "what can we stop", "it's an with what i say is gun nico skip", "hey anve", "hey hey hey hey", "hey and way", "anyway stop"]
NOT_NAMES = ["and we should finish the deck today", "what can we do about the budget", "yeah", "you guys", "play nice song", "party shuru hobi", "bas karo", "the band is playing", "so what do you want", ""]


def main() -> int:
    from anve_device.wake import name_like, stop_after_name, stop_in
    clean = lambda words: ["".join(c for c in w if c.isalpha()) for w in words.split()]  # noqa: E731  as wake._norm does
    wrong = [f"name: {words}" for words in NAMES if not name_like(clean(words))] + [f"(not a name) {words}" for words in NOT_NAMES if name_like(clean(words))]
    bad = wrong + [words for words in STOPS if not stop_in(words.split())] + [f"(not) {words}" for words in OTHERS if stop_in(words.split())]
    # her name is known by its sound, but misread in front of the order
    after = ["and we start the music", "and we start the music and we envy", "hey anve start music", "envy started the song", "what can we ruko", "we ruko", "envy band karo", "heavy bas karo", "and we stop", "ruko", "hey anve gaana band karo"]
    other = [*OTHERS, "hey anve light band karo", "hey anve meeting band karo", "anve kal ki meeting cancel karo", "what can we do about the budget",
             "start the music again", "hey anve start the song from the beginning", "start another song", "start the meeting",
             "meeting cancel karo", "and we meeting cancel karo", "stop the timer", "hey anve order cancel karo", "envy fan band karo"]
    bad += [f"after a misread name: {words}" for words in after if not stop_after_name(words.split())]
    bad += [f"(not, after a misread name) {words}" for words in other if stop_after_name(words.split())]
    for words in bad:
        print("  WRONG", words)
    total = len(STOPS) + len(OTHERS) + len(NAMES) + len(NOT_NAMES) + len(after) + len(other)
    print(f"{total - len(bad)} of {total} as intended")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
