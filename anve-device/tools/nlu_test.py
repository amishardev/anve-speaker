#!/usr/bin/env python3
"""What the speaker makes of everyday sentences (anve_device/nlu.py). No speaker needed.

    python tools/nlu_test.py          prints every sentence that came out wrong; exit 1 if any
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from anve_device.nlu import OfferWatch, understand  # noqa: E402

P = {"playing": True}                    # music is playing
Z = {"paused": True}                     # music is paused
N = {}                                   # nothing is on
O = {"offered": True}                    # ANVE has just offered to play something ("Sunaoon?")
Q = {"asked": True}                      # ANVE asked something, with no offer from the cloud
E = {"episode": True}                    # a podcast episode is paused here (a talk pauses one)
def after(last, age=10, **kw):
    return {"last": last, "age": age, **kw}
UP, DOWN = {"do": "volume", "step": 0.1}, {"do": "volume", "step": -0.1}

CASES = [
    # --- volume, said plainly ---
    ("Set the volume to 30 percent.", N, {"do": "volume", "level": 0.3}),
    ("volume 50", N, {"do": "volume", "level": 0.5}),
    ("Hey Anvi, set volume at eighty percent", N, {"do": "volume", "level": 0.8}),
    ("make the volume sixty", N, {"do": "volume", "level": 0.6}),
    ("volume thirty five", N, {"do": "volume", "level": 0.35}),
    ("full volume", N, {"do": "volume", "level": 1.0}),
    ("volume to half", N, {"do": "volume", "level": 0.5}),
    ("Turn the volume up.", N, UP),
    ("volume down please", N, DOWN),
    ("can you increase the volume", N, UP),
    ("lower the volume a bit", N, {"do": "volume", "step": -0.05}),
    ("increase volume by 20", N, {"do": "volume", "step": 0.2}),
    ("raise the volume a lot", N, {"do": "volume", "step": 0.2}),
    # --- volume, Hinglish and Hindi ---
    ("awaaz kam karo", N, DOWN),
    ("volume kam kar do", N, DOWN),
    ("awaaz badhao", N, UP),
    ("thoda awaaz badha do", N, {"do": "volume", "step": 0.05}),
    ("volume bahut kam karo", N, {"do": "volume", "step": -0.2}),
    ("awaaz zyada karo", N, UP),
    ("volume pachas kar do", N, {"do": "volume", "level": 0.5}),
    ("volume poora kar do", N, {"do": "volume", "level": 1.0}),
    ("आवाज़ कम करो", N, DOWN),
    ("वॉल्यूम बढ़ाओ", N, UP),
    ("awaaz dheere karo", N, DOWN),
    ("awaaz tez karo", N, UP),
    # --- volume, by what is wrong ---
    ("it's too loud", N, {"do": "volume", "step": -0.15}),
    ("bahut tez hai", N, {"do": "volume", "step": -0.15}),
    ("I can't hear it", N, {"do": "volume", "step": 0.15}),
    ("sunai nahi de raha", N, {"do": "volume", "step": 0.15}),
    ("it is too quiet", N, {"do": "volume", "step": 0.15}),
    # --- volume without the word, only with music on or just after a change ---
    ("louder", P, UP),
    ("kam karo", P, DOWN),
    ("thoda kam karo", P, {"do": "volume", "step": -0.05}),
    ("turn it up", P, UP),
    ("turn it down a little", P, {"do": "volume", "step": -0.05}),
    ("kam karo", N, None),
    ("badhao", after(DOWN), UP),
    # --- context: about the last action ---
    ("thoda aur", after(DOWN), {"do": "volume", "step": -0.05}),
    ("aur", after(UP), UP),
    ("more", after(UP), UP),
    ("again", after(DOWN), DOWN),
    ("a bit more", after(UP), {"do": "volume", "step": 0.05}),
    ("too much", after(UP), {"do": "volume", "step": -0.05}),
    ("zyada ho gaya", after(DOWN), {"do": "volume", "step": 0.05}),
    ("more", after(UP, age=600), None),
    ("ek aur", after({"do": "next"}, playing=True), {"do": "next"}),
    # --- asking ---
    ("what's the volume", N, {"do": "volume_query"}),
    ("volume kitna hai", N, {"do": "volume_query"}),
    ("What time is it?", N, {"do": "time"}),
    ("time kya hai", N, {"do": "time"}),
    ("kitne baje hain", N, {"do": "time"}),
    ("Can you just, just a second. What's the time?", N, {"do": "time"}),
    ("which song is this", P, {"do": "nowplaying"}),
    ("ye kaunsa gaana hai", P, {"do": "nowplaying"}),
    ("what's playing", P, {"do": "nowplaying"}),
    # --- stopping the music ---
    ("stop", P, {"do": "pause"}),
    ("Stop the music.", P, {"do": "pause"}),
    ("hey anve stop the music", P, {"do": "pause"}),
    ("gaana band karo", P, {"do": "pause"}),
    ("band karo", P, {"do": "pause"}),
    ("ise band kar do", P, {"do": "pause"}),
    ("music roko", P, {"do": "pause"}),
    ("bas karo", P, {"do": "pause"}),
    ("chup", P, {"do": "pause"}),
    ("pause it", P, {"do": "pause"}),
    ("turn it off", P, {"do": "pause"}),
    ("गाना बंद करो", P, {"do": "pause"}),
    ("shut up", P, {"do": "pause"}),
    ("stop", N, None),
    # a podcast episode paused here: a stop keeps it paused, on the speaker, never ANVE's (8 Dec 2026)
    ("stop", E, {"do": "pause"}),
    ("Stop.", E, {"do": "pause"}),
    ("ruko", E, {"do": "pause"}),
    ("रुको", E, {"do": "pause"}),
    ("bas", E, {"do": "pause"}),
    ("bas karo", E, {"do": "pause"}),
    ("podcast band karo", E, {"do": "pause"}),
    ("stop the podcast", E, {"do": "pause"}),
    ("ise roko", E, {"do": "pause"}),
    ("podcast continue karo", E, None),
    ("Stop. Podcast continue karo.", E, None),
    ("bas itna hi chahiye", E, None),
    ("stop recording", E, None),
    ("band karo ye meeting", E, None),
    ("Stop.", {**E, "offered": True}, None),  # the answer to ANVE's offer stays hers
    ("Ruko.", {**E, "asked": True}, None),     # just after ANVE asked something: it answers her
    ("stop", {**P, "asked": True}, {"do": "pause"}),  # music on: a stop is still the speaker's
    # the live model ends a Hindi sentence with a danda: "स्टॉप।", "बस करो।"
    ("स्टॉप।", E, {"do": "pause"}),
    ("रुको।", E, {"do": "pause"}),
    ("बस करो।", E, {"do": "pause"}),
    ("बस।", E, {"do": "pause"}),
    ("गाना बंद करो।", P, {"do": "pause"}),
    ("podcast band karo", P, None),           # music on and no episode paused: as before
    # "pause hatao" (take the pause off) goes on: paused music here, a paused episode at ANVE
    ("pause hatao", Z, {"do": "resume"}),
    ("pause hata do na", Z, {"do": "resume"}),
    ("pause hatao", E, None),
    ("podcast ka pause hata dijiye", E, None),
    ("pause karo", E, {"do": "pause"}),
    ("stop recording", P, None),
    ("stop the timer", P, None),
    ("band karo ye meeting", P, None),
    # --- going on, the next one ---
    ("resume", Z, {"do": "resume"}),
    ("continue the music", Z, {"do": "resume"}),
    ("wapas chalao", Z, {"do": "resume"}),
    ("chalu karo", Z, {"do": "resume"}),
    ("play", Z, {"do": "resume"}),
    ("next", P, {"do": "next"}),
    ("skip this song", P, {"do": "next"}),
    ("agla gaana", P, {"do": "next"}),
    ("agla lagao", P, {"do": "next"}),
    ("ye nahi, doosra lagao", P, {"do": "next"}),
    ("change the song", P, {"do": "next"}),
    ("mujhe ye pasand nahi", P, {"do": "next"}),
    # --- playing something ---
    ("Play Let It Happen by Tame Impala.", N, {"do": "youtube", "query": "let it happen by tame impala"}),
    ("play let it happen by tame impala", P, {"do": "youtube", "query": "let it happen by tame impala"}),
    ("Play play let it happen", N, {"do": "youtube", "query": "let it happen"}),
    ("Can you play some of like weightless by Martin Garrix?", N, {"do": "youtube", "query": "weightless by martin garrix"}),
    ("can you play new delhi by bloodywood", N, {"do": "youtube", "query": "new delhi by bloodywood"}),
    ("hey anve play god by diljit dosanjh on youtube", N, {"do": "youtube", "query": "god by diljit dosanjh"}),
    ("arijit singh ke gaane bajao", N, {"do": "youtube", "query": "arijit singh"}),
    ("kesariya chalao", N, {"do": "youtube", "query": "kesariya"}),
    ("tum hi ho laga do", N, {"do": "youtube", "query": "tum hi ho"}),
    ("kuch gaane bajao", N, {"do": "radio", "station": "default"}),
    ("play some music", N, {"do": "radio", "station": "default"}),
    ("gaana bajao", N, {"do": "radio", "station": "default"}),
    ("play jazz", N, {"do": "radio", "station": "jazz"}),
    ("put on some lofi music", N, {"do": "radio", "station": "lofi"}),
    ("I want to hear Blinding Lights", N, {"do": "youtube", "query": "blinding lights"}),
    # --- ANVE's podcasts (the ANVE Box cloud's), and answers to ANVE: ANVE's, not the speaker's ---
    # Checked on the virtual speaker, 7 Dec 2026: "Haan, sunao" to "Sunaoon?" was searched on
    # YouTube as "haan", which stopped the episode the cloud had just started.
    ("play my podcast", N, None),
    ("mera podcast sunao", N, None),
    ("मेरा पॉडकास्ट सुनाओ", N, None),
    ("kal wala podcast chalao", N, None),
    ("play the latest episode", N, None),
    ("play the lex fridman podcast on youtube", N, {"do": "youtube", "query": "lex fridman podcast"}),
    ("Lex Fridman podcast chalao", N, {"do": "youtube", "query": "lex fridman podcast"}),
    ("play the joe rogan podcast", N, {"do": "youtube", "query": "joe rogan podcast"}),
    ("mera budget wala podcast sunao", N, None),
    ("मेरा कल वाला पॉडकास्ट सुनाओ", N, None),
    ("Haan, woh wala sunao.", N, None),
    ("Haan, yeh sunao", N, None),
    ("podcast shuru se sunao", N, None),
    ("play the podcast from the beginning", N, None),
    ("doosra podcast sunao", N, None),
    ("play the previous episode", N, None),
    ("budget wala podcast sunao", N, None),
    ("Lex Fridman ka podcast chalao", N, {"do": "youtube", "query": "lex fridman ka podcast"}),
    ("Nahi, purana wala sunao", O, None),
    ("No, play the other one", O, None),
    ("Yeh wala nahi, jo main sun rahi thi woh lagao", O, None),
    ("nahi, arijit ke gaane bajao", O, {"do": "youtube", "query": "arijit"}),
    # Just after ANVE offered to play something: the answer is hers, unless it names music as music
    ("Nahi, Kesariya bajao", O, None),
    ("Nahi, Kesariya gaana bajao", O, {"do": "youtube", "query": "kesariya"}),
    ("Nahi, Kesariya bajao", N, {"do": "youtube", "query": "nahi kesariya"}),  # as before, with nothing asked
    ("play Don't Stop Me Now", O, None),
    ("play Don't Stop Me Now", N, {"do": "youtube", "query": "don't stop me"}),
    ("kuch bajao", O, None),
    ("kuch bajao", N, {"do": "radio", "station": "default"}),
    ("मत सुनाओ", O, None),
    ("Nahi, mat sunao", O, None),
    ("Abhi mat chalao", O, None),
    ("Abhi nahi, baad mein sunao", O, None),
    ("No, don't play anything", O, None),
    ("Nahi yaar, mat sunao", O, None),
    ("Nahi bhai, abhi mat chalao", O, None),
    ("ना, मत सुनाओ", O, None),
    ("Baad mein sunao", O, None),
    ("Nahi, kuch aur bajao", O, None),
    ("purana wala sunao", O, None),
    # A no right before the play word is never a play, asked or not
    ("mat sunao", N, None),
    ("abhi mat chalao yaar", N, None),
    ("don't play it", N, None),
    ("सुनाओ ना", N, None),  # as on his main: the Devanagari ना ends no play
    ("सुनाओ ना", O, None),
    ("Nahi, doosra wala", {"offered": True, "playing": True}, None),
    ("Ruko", {"offered": True, "playing": True}, None),
    ("Haan, koi gaana bajao", N, {"do": "radio", "station": "default"}),
    # after any question of ANVE's, bare yes or play words are hers (f7cb35c's rule, kept)
    ("sunao", Q, None),
    ("Play.", Q, None),
    ("Chalao", Q, None),
    ("Suna do", Q, None),
    ("Sunao na", Q, None),
    ("play something", Q, {"do": "radio", "station": "default"}),
    ("Kesariya bajao", Q, {"do": "youtube", "query": "kesariya"}),
    ("jazz bajao", Q, {"do": "radio", "station": "jazz"}),
    # yes, no and "which one" words alone are an answer to ANVE, offered or not
    ("Haan, pichhla wala sunao", N, None),
    ("Nahi, purana wala sunao", N, None),
    ("naya wala sunao", N, None),
    ("Sprint wala laga do", N, {"do": "youtube", "query": "sprint"}),
    ("Purani Jeans bajao", N, {"do": "youtube", "query": "purani jeans"}),
    ("purane gaane bajao", N, {"do": "youtube", "query": "purane"}),  # as on his main
    ("naya gaana sunao", N, {"do": "youtube", "query": "naya"}),
    ("Nahi, koi gaana bajao", O, {"do": "radio", "station": "default"}),
    ("Haan, gaana band karo aur podcast sunao", {"offered": True, "playing": True}, None),
    ("Nahi, doosra wala", P, {"do": "next"}),  # with nothing offered, as on his main
    ("बाद में सुनाओ ना", O, None),
    ("पुराना वाला सुनाओ ना", O, None),
    ("Na, baad mein sunao", O, None),
    ("Yaar, baad mein sunao", O, None),
    # After any other question of ANVE's ("Aur kuch?"), the speaker plays as on his main
    ("Kesariya bajao", N, {"do": "youtube", "query": "kesariya"}),
    ("play something", N, {"do": "radio", "station": "default"}),
    ("play anything", N, {"do": "radio", "station": "default"}),
    ("Raj Shamani wala podcast chalao", N, None),  # "wala" with "podcast": taken for one of the person's own
    ("Haan, sunao.", N, None),
    ("हाँ, सुनाओ", N, None),
    ("haan ji chalao", N, None),
    ("Yes, play it.", N, None),
    ("ok play it", N, None),
    ("Sunao.", O, None),
    ("sunao na", O, None),
    ("sunao", N, None),                  # "tell me": until 22 Dec 2026 this started the radio
    # --- told, not played: ANVE tells stories herself (22 Dec 2026) ---
    ("mujhe ek kahani sunao", N, None),
    ("mujhe ek lambi kahani sunao", N, None),
    ("मुझे एक लंबी कहानी सुनाओ", N, None),
    ("अच्छा, अब आगे की कहानी सुनाओ।", N, None),
    ("aage sunao", N, None),
    ("आगे सुनाओ", N, None),
    ("koi joke sunao", N, None),
    ("एक चुटकुला सुनाओ", N, None),
    ("ek kavita suna do", N, None),
    ("आज की खबरें सुनाओ", N, None),
    ("gaay par nibandh sunao", N, None),
    ("गाय पर निबंध सुनाओ", N, None),
    ("YouTube pe kahani sunao", N, {"do": "youtube", "query": "kahani"}),
    # the owner's own words on 22 Dec 2026, each of which had opened YouTube
    ("Achha tum ek kaam karo, mereko nibandh sunati jao. Chalo. Sunao, sunao.", N, None),
    ("मेरे को जो दिवाली पर जो असामाजिक तत्व होते हैं उन पर 100 वर्ड्स का एसे सुनाओ", N, None),
    ("Tum bol ke sunao mereko", N, None),
    ("Diwali pe jo asamajik tatva hote hain unpe 100 words ka essay sunao", N, None),
    ("sunao, sunao", N, None),
    ("लिखो नहीं सुनाओ मुझे", N, None),
    ("likho nahi, sunao mujhe", N, None),
    ("Hindi mein sunao", N, None),
    ("हिंदी में सुनाओ", N, None),
    ("teesra hissa sunao", N, None),
    ("ruko, bhains par sunao", N, None),
    # in a conversation "sunao" is always "tell me", unless music is named
    ("Kesariya sunao", {"talking": True}, None),
    ("bhains sunao", {"talking": True}, None),
    ("Kesariya gaana sunao", {"talking": True}, {"do": "youtube", "query": "kesariya"}),
    ("Kesariya bajao", {"talking": True}, {"do": "youtube", "query": "kesariya"}),
    ("हनुमान चालीसा सुनाओ", {"talking": True}, None),
    ("bolo sunao", N, None),
    ("chalo sunao", N, None),
    ("mujhe Akbar ke baare mein sunao", N, None),
    ("poora sunao", N, None),
    ("phir se sunao", N, None),
    ("Kesariya sunao", N, {"do": "youtube", "query": "kesariya"}),
    ("Arijit Singh sunao", N, {"do": "youtube", "query": "arijit singh"}),
    ("hanuman chalisa sunao", N, {"do": "youtube", "query": "hanuman chalisa"}),
    ("mujhe purane zamane ke Kishore Kumar ke gaane sunao", N, {"do": "youtube", "query": "purane zamane ke kishore kumar"}),
    ("kahani wala gaana sunao", N, {"do": "youtube", "query": "kahani"}),
    ("kahani chalao", N, {"do": "youtube", "query": "kahani"}),
    ("Arijit ka gaana sunao", N, {"do": "youtube", "query": "arijit"}),
    ("gaana bajao", O, {"do": "radio", "station": "default"}),
    ("play jazz", O, {"do": "radio", "station": "jazz"}),
    ("arijit singh ke gaane bajao", O, {"do": "youtube", "query": "arijit singh"}),
    ("Haan Main Galat bajao", N, {"do": "youtube", "query": "haan main galat"}),
    # --- who made the speaker (only when asked) ---
    ("Who made you?", N, {"do": "maker"}),
    ("hey anve who built you", N, {"do": "maker"}),
    ("who created this speaker", P, {"do": "maker"}),
    ("Who is your creator?", N, {"do": "maker"}),
    ("who developed you", N, {"do": "maker"}),
    ("tumhe kisne banaya", N, {"do": "maker"}),
    ("aapko kisne banaya hai", N, {"do": "maker"}),
    ("तुम्हें किसने बनाया", N, {"do": "maker"}),
    ("kisne banaya", N, {"do": "maker"}),
    ("Who made the Taj Mahal?", N, None),
    ("who made this song", P, None),
    ("who is the creator of Python", N, None),
    ("what can you do", N, None),
    ("who are you", N, None),
    # --- not for the device: ANVE answers ---
    ("What is the volume of a sphere?", N, None),
    ("Set a timer for five minutes.", N, None),
    ("What time is my meeting tomorrow?", N, None),
    ("What time is it in London?", N, None),
    ("play the recording of yesterday's meeting", N, None),
    ("Who is the prime minister?", P, None),
    ("how much revenue did we make", P, None),
    ("send an email to Rahul", P, None),
    ("remind me to call the bank", P, None),
    ("what's the weather today", P, None),
    ("don't reduce the volume", P, None),
    ("awaaz kam mat karo", P, None),
    ("bas itna hi chahiye", N, None),
    ("is the report ready", P, None),
]


def offer_watch() -> list[str]:
    """The cloud's offer, ANVE's turns and the person's requests, in the orders they come in."""
    wrong = []

    def expect(name, got, want):
        if got != want:
            wrong.append(f"WRONG  offer watch: {name}: got {got}, want {want}")

    w = OfferWatch()
    w.offer(); w.anve_said("Aapka podcast ready hai. "); w.anve_said("Sunaoon?")
    expect("the answer to her question", w.person_starts(), True)
    expect("and only that one", w.person_starts(), False)
    w = OfferWatch()
    w.offer()                                    # the news went in before she spoke
    expect("their own opening request", w.person_starts(), False)
    w.anve_said("Main gaane nahi chala sakti. Aapka podcast ready hai, sunaoon?")
    expect("then the answer to her question", w.person_starts(), True)
    w = OfferWatch()
    w.offer(); w.anve_said("Ek second, dekhti hoon."); w.anve_said("Aapke teen podcasts hain. Kaunsa sunaoon?")
    expect("a filler before her question", w.person_starts(), True)
    w = OfferWatch()
    w.offer(); w.anve_said("Aapke teen podcasts hain.")
    expect("a turn that asks nothing", w.person_starts(), False)
    w.anve_said("Kuch aur?")
    expect("nor a question after the person spoke", w.person_starts(), False)
    w = OfferWatch()
    w.offer(); w.anve_said("Sunaoon?"); w.anve_said("Aur ek baat.")
    expect("more words of hers before they answer", w.person_starts(), True)
    w = OfferWatch()
    w.offer(); w.anve_said("Aapka podcast ready hai."); w.anve_said(" Sunaoon?")
    expect("a question transcribed late", w.person_starts(), True)
    w = OfferWatch()
    w.offer(); w.anve_said("Sunaoon?"); w.idle()
    expect("a talk that ended", w.person_starts(), False)
    w = OfferWatch()
    w.anve_said("Aur kuch?")
    expect("a question with no offer", w.person_starts(), False)
    return wrong


def main():
    bad = 0
    for line in offer_watch():
        bad += 1
        print(line)
    for text, ctx, want in CASES:
        got = understand(text, ctx)
        ok = got == want or (got and want and got.get("do") == want.get("do") == "volume"
                             and all(abs(got.get(k, 0) - want.get(k, 0)) < 1e-9 for k in ("step", "level")))
        if not ok:
            bad += 1
            print(f"WRONG  {text!r}  ({'music on' if ctx.get('playing') else 'paused' if ctx.get('paused') else 'episode paused' if ctx.get('episode') else 'nothing on'})"
                  f"\n       got  {got}\n       want {want}")
    print(f"{len(CASES) - bad} of {len(CASES)} sentences understood as intended")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
