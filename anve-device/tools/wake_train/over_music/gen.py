"""Made-up voices and made-up music, for teaching her name over a song. Nothing here was recorded in a room.

Voices: Google's Chirp 3 HD (hi-IN, en-IN). Music: Google's Lyria. Both in our own project (billed: about 2 dollars)."""
import base64
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

sys.stdout.reconfigure(encoding="utf-8")
P = "zapmind-500905"
HERE = os.path.dirname(os.path.abspath(__file__))
KEY = ""


def sign_in() -> None:
    global KEY
    gcloud = shutil.which("gcloud.cmd") or shutil.which("gcloud")
    KEY = subprocess.run([gcloud, "--project", P, "auth", "print-access-token"], check=True, capture_output=True, text=True).stdout.strip()


MEN = ["Achird", "Algenib", "Algieba", "Alnilam", "Enceladus", "Fenrir", "Iapetus", "Orus", "Puck", "Rasalgethi", "Sadachbia",
       "Sadaltager", "Schedar", "Umbriel", "Zubenelgenubi", "Charon"]
WOMEN = ["Achernar", "Aoede", "Autonoe", "Callirrhoe", "Despina", "Erinome", "Gacrux", "Kore", "Laomedeia", "Leda", "Pulcherrima",
         "Sulafat", "Vindemiatrix"]
CALLS = ["हे आन्वे", "हे एनवी", "हे अन्वे!", "आन्वे", "एनवी!", "हे आन्वे, रुको", "हे एनवी, बंद करो", "हे आन्वे, अगला गाना लगाओ",
         "हे एनवी, आवाज़ कम करो", "हे अन्वे, ये गाना skip करो", "हे आन्वे, थोड़ा आगे बढ़ाओ", "हे एनवी, volume बढ़ाओ", "हे आन्वे, कोई और गाना लगाओ",
         "एनवी, सुनो", "हे आन्वी, ये कौनसा गाना है", "Hey Envy", "Hey Anvay!", "Hey Unvay", "Envy!", "Anvay", "Hey Envy, stop",
         "Hey Anvay, next song", "Hey Envy, play something else", "Hey Envy, turn it up", "Hey Anvay, pause the music", "Hey Envy, skip this one"]
ROOM = ["हाँ भाई, बोलो", "अरे यार, सुनो ना", "हे भगवान", "अभी नहीं", "आने दे", "अनवर भाई आ गए क्या", "एक मिनट रुको", "बस करो यार",
        "मीटिंग कल सुबह है", "वो report भेज दी क्या", "चाय पिओगे?", "लंच के लिए चलें", "client का फ़ोन आया था", "ये गाना बहुत अच्छा है",
        "गाने की आवाज़ कम करो", "अरे सुनो, वो फ़ाइल कहाँ है", "मैं पाँच मिनट में आता हूँ", "नहीं नहीं, ऐसे नहीं", "हाँ ठीक है", "अनन्या को बुलाओ",
        "ऐ भाई, इधर आ", "हाय, कैसे हो", "अंदर आओ", "अब ये देखो", "और भाई, क्या हाल है", "उनको बोल दो", "हे राम, कितनी गर्मी है", "अनीता कहाँ है",
        "And we should finish the deck today", "Hey everyone", "Hey Andy", "Hey Anna, come here", "Anyway, let's go",
        "What can we do about the budget?", "Hey, what's up?", "Heavy traffic today", "Any update on this?", "On the way", "Okay, send it to me",
        "Where is the envelope?", "Can we start the meeting?", "I'm ready to go", "Hey man, listen", "Stop it", "Wait a minute",
        "Did you see the match?", "And then we left", "Hey Ravi", "Thank you so much", "Play the next song", "Turn it down please",
        "Hey Alexa", "Okay Google", "Hey, one second", "Hey Amit, are you free?", "And they said no"]
SONGS = ["तेरी राहों में दिल ये मेरा खो गया, देख ले", "नाचो नाचो सारी रात, आज है अपनी बात", "ओ सजना तेरे बिना जीना नहीं, सुन ले ज़रा",
         "चल चलें दूर कहीं, बादल के उस पार", "दिल मेरा बोले हे हे, झूम ले आजा", "गड्डी चला दे यारा, सड़कों पे शोर मचा दे",
         "हे प्रभु तेरा नाम जपूँ मैं, सुबह और शाम", "आ भी जा, आ भी जा, रात अभी बाकी है", "I keep running through the city lights tonight",
         "Hey hey everybody put your hands up high", "Baby won't you stay a little longer with me", "And we will never let it go, no never let it go"]
MUSIC = ["upbeat Bollywood dance song, dholak, synth bass, claps, bright strings", "Punjabi bhangra, tumbi, dhol, heavy bass, energetic",
         "sufi qawwali, harmonium, tabla, group hand claps", "romantic Hindi film ballad, bamboo flute, strings, soft drums",
         "devotional bhajan, bells, manjira, harmonium, dholak", "ghazal, tabla, sarangi, slow and gentle", "hip hop beat, 808 bass, snappy hi-hats",
         "trap beat, deep sub bass, dark synth", "EDM festival drop, big saw synths, four on the floor", "indie rock, electric guitars, loud drums",
         "acoustic pop, strummed guitar, light percussion", "lofi hip hop, electric piano, vinyl crackle", "south Indian folk drums, nadaswaram, fast",
         "jazz quartet, saxophone solo, double bass, brushed drums", "techno, driving kick drum, acid bassline", "orchestral film score, brass and percussion, epic"]

lock, last = threading.Lock(), [0.0]


def post(url: str, body: dict, gap: float = 0.0, tries: int = 6):
    for n in range(tries):
        if gap:
            with lock:                                   # the voices have a limit for each minute
                wait = last[0] + gap - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                last[0] = time.monotonic()
        try:
            r = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
                "Authorization": f"Bearer {KEY}", "x-goog-user-project": P, "Content-Type": "application/json; charset=utf-8"})
            with urllib.request.urlopen(r, timeout=150) as a:
                return json.load(a)
        except urllib.error.HTTPError as e:
            said = e.read().decode(errors="replace")[:200]
            if e.code not in (429, 500, 502, 503) or n == tries - 1:
                raise RuntimeError(f"{e.code} {said}") from None
            time.sleep(4 + 5 * n)
        except OSError:
            if n == tries - 1:
                raise
            time.sleep(1 + n)


def voice(job):
    name, who, words = job
    path = os.path.join(HERE, "tts", f"{name}.wav")
    if os.path.exists(path):
        return 0
    lang = "en-IN" if words.isascii() else "hi-IN"
    try:
        got = post("https://texttospeech.googleapis.com/v1/text:synthesize", {
            "input": {"text": words}, "voice": {"languageCode": lang, "name": f"{lang}-Chirp3-HD-{who}"},
            "audioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": 24000}}, gap=0.29)
        with open(path, "wb") as f:
            f.write(base64.b64decode(got["audioContent"]))
        return len(words)
    except Exception as e:                               # noqa: BLE001
        print(name, "failed:", str(e)[:140], flush=True)
        return 0


def music(job):
    i, style = job
    path = os.path.join(HERE, "songs", f"m{i:02d}.wav")
    if os.path.exists(path):
        return 1
    try:
        got = post(f"https://us-central1-aiplatform.googleapis.com/v1/projects/{P}/locations/us-central1/publishers/google/models/lyria-002:predict",
                   {"instances": [{"prompt": style}], "parameters": {"sample_count": 1}})
        one = got["predictions"][0]
        with open(path, "wb") as f:
            f.write(base64.b64decode(one.get("bytesBase64Encoded") or one["audioContent"]))
        return 1
    except Exception as e:                               # noqa: BLE001
        print("music", i, "failed:", str(e)[:200], flush=True)
        return 0


if __name__ == "__main__":
    sign_in()
    os.makedirs(os.path.join(HERE, "tts"), exist_ok=True)
    os.makedirs(os.path.join(HERE, "songs"), exist_ok=True)
    rnd = random.Random(26)
    jobs = []
    for kind, lines, each in (("call", CALLS, 13), ("room", ROOM, 6), ("sing", SONGS, 4)):
        for i, words in enumerate(lines):
            for who in rnd.sample(MEN + WOMEN, each):
                jobs.append((f"{kind}_{i:02d}_{who}", who, words))
    rnd.shuffle(jobs)                                    # whatever is there when it is needed is a fair mix
    t = time.time()
    with ThreadPoolExecutor(4) as m, ThreadPoolExecutor(14) as v:
        songs = m.map(music, enumerate(MUSIC))
        letters = sum(v.map(voice, jobs))
        print(f"{sum(songs)} of {len(MUSIC)} pieces of music; {len(os.listdir(os.path.join(HERE, 'tts')))} of {len(jobs)} voice clips, "
              f"{letters} letters; {time.time() - t:.0f} s", flush=True)
