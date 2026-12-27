"""More made-up voices, after how the owner really talks to the box (27 Dec 2026): her name at the end of the sentence, and
"gaana band kar do" with no name at all. And ordinary talk that comes close to either."""
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import gen

# her name at the end, or in the middle; (words, an order to stop the music?)
LATE = [("गाना बंद कर दो आन्वी", 1), ("मैं कह रहा हूँ गाना बंद कर दो एनवी", 1), ("थोड़ा आगे बढ़ा दो एनवी", 0), ("अगला गाना लगा दो आन्वे", 0),
        ("आवाज़ बढ़ा दो एनवी", 0), ("अरे सुनो एनवी", 0), ("ये वाला नहीं एनवी, दूसरा लगाओ", 0), ("रुक जाओ आन्वी", -1), ("बस करो एनवी", -1),
        ("कुछ और चलाओ ना आन्वे", 0), ("Stop the music Envy", 1), ("Next song please Anvay", 0), ("Turn it up a bit Envy", 0),
        ("अरे यार एनवी, गाना बंद करो", 1), ("कौन सा गाना है ये एनवी", 0), ("सुनो सुनो सुनो आन्वी", 0)]
# the music, and that it has to stop: it can only mean the song that plays
QUIT = ["गाना बंद करो", "गाना बंद कर दो", "मैं कह रहा हूँ गाना बंद कर दो", "अरे गाना बंद करो यार", "ये गाना बंद कर दो", "गाना रोक दो", "गाना रोको ज़रा",
        "music बंद कर दो", "बंद करो ये गाना", "Stop the music please", "Turn off the music", "Stop this song", "गाना बंद कर दो ना प्लीज़", "अब गाना बंद करो"]
TALK = ["गाना बहुत अच्छा है यार", "गाने की आवाज़ कम करो थोड़ी", "light बंद कर दो", "पंखा बंद कर दो ज़रा", "दरवाज़ा बंद कर दो", "laptop बंद कर दिया मैंने",
        "कोई अच्छा गाना लगाओ", "ये गाना कौन सा है", "वो गाना गा रहा था कल", "फ़ोन बंद हो गया मेरा", "मैं कह रहा हूँ कल चलते हैं", "मैं कह रहा था ना, वो नहीं आएगा",
        "हाँ हाँ, भेज दूँगा शाम तक", "सुनो सुनो सुनो, एक बात बताऊँ", "आज खाने में क्या है", "तुम कब आओगे घर", "अभी तो बहुत काम बाकी है यार",
        "उसने बोला कि payment हो गई है", "Can you send me that file please", "I think we should go home now", "The meeting got cancelled yesterday",
        "Turn off the lights please", "Stop doing that", "This music is really nice", "Who is singing this song", "चलो ठीक है, कल मिलते हैं",
        "नहीं यार, मुझे नहीं पता", "अनु को फ़ोन कर दो", "सब envelope में रख दो", "ऐसे ही चलने दो"]

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    rnd = random.Random(28)
    jobs = [(f"{kind}_{i:02d}_{who}", who, words) for kind, lines, each in (("late", [w for w, _ in LATE], 13), ("quit", QUIT, 13), ("talk", TALK, 8))
            for i, words in enumerate(lines) for who in rnd.sample(gen.MEN + gen.WOMEN, each)]
    rnd.shuffle(jobs)
    gen.sign_in()
    t = time.time()
    with ThreadPoolExecutor(14) as v:
        letters = sum(v.map(gen.voice, jobs))
    print(f"{sum(os.path.exists(os.path.join(gen.HERE, 'tts', j[0] + '.wav')) for j in jobs)} of {len(jobs)} clips, {letters} letters, {time.time() - t:.0f} s")
