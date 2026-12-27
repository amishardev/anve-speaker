"""More made-up voices: orders to stop, and orders that sound close but mean something else."""
import os, random, time
from concurrent.futures import ThreadPoolExecutor
import gen
STOPS = ["हे आन्वे, रुको", "हे एनवी, रुक जाओ", "हे आन्वे, बंद करो", "हे एनवी, बंद कर दो", "हे आन्वे, गाना बंद करो", "हे एनवी, बस करो", "हे आन्वे, चुप हो जाओ",
         "रुको", "बंद करो", "गाना बंद करो", "गाना रोक दो", "हे एनवी, गाना रोको", "बस, बंद करो इसको", "Hey Envy, stop", "Hey Anvay, stop the music", "Hey Envy, pause",
         "Stop the music", "Stop!", "Hey Envy, stop it", "Hey Anvay, stop playing", "Hey Envy, stop the song"]
OTHER = ["हे एनवी, आवाज़ बढ़ाओ", "हे आन्वे, फिर से चलाओ", "हे एनवी, अरिजीत का गाना लगाओ", "हे आन्वे, light बंद करो", "हे एनवी, कल की meeting cancel करो", "हे आन्वे, आगे बढ़ाओ",
         "हे एनवी, शुरू से चलाओ", "हे आन्वे, रुकना मत", "Hey Anvay, what song is this", "Hey Envy, play it again", "Hey Envy, louder", "Hey Anvay, lower the volume",
         "Hey Envy, skip", "Hey Envy, start it again", "Hey Anvay, stop the timer", "Hey Envy, play some music"]
rnd = random.Random(27)
jobs = [(f"{kind}_{i:02d}_{who}", who, words) for kind, lines, each in (("stop", STOPS, 11), ("order", OTHER, 6)) for i, words in enumerate(lines)
        for who in rnd.sample(gen.MEN + gen.WOMEN, each)]
rnd.shuffle(jobs)
gen.sign_in()
t = time.time()
with ThreadPoolExecutor(14) as v:
    letters = sum(v.map(gen.voice, jobs))
print(f"{sum(os.path.exists(os.path.join(gen.HERE, 'tts', j[0] + '.wav')) for j in jobs)} of {len(jobs)} clips, {letters} letters, {time.time() - t:.0f} s")
