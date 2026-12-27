# wake_head.onnx: the trained "Hey ANVE" / "ANVE" model (23 Nov 2026)

A small convolution net (1.1 MB) over the Whisper tiny.en encoder vectors the speaker
already computes (`wake.Spotter.embed`). Output: how sure it is that a clip STARTS with
"Hey ANVE" or "ANVE". Made on the owner's laptop with `tools/wake_train/` (gen_tts.py,
build_data.py, train.py, export.py); runs on the Pi with ONNX Runtime (`wake.Head`).

## What it learned from, and the licences

| Source | Used for | Licence (read at the source, 23 Nov 2026) |
|---|---|---|
| Whisper tiny.en weights, faster-whisper | the encoder | MIT |
| Kokoro-82M v1.0, English voices only (af_, am_, bf_, bm_; 28 voices) | the phrase in 8 spellings, and 54 near-misses ("Hey Andy", "Hey Annie", "Stop.") | Apache-2.0 (huggingface.co/hexgrad/Kokoro-82M). The CC BY Japanese and French voices were not used. |
| kokoro-onnx | running Kokoro | MIT |
| LibriSpeech dev-clean | other speech (negatives) and the "request" spoken after the phrase | CC BY 4.0 (openslr.org/12). Credit: Panayotov, Chen, Povey, Khudanpur, "LibriSpeech: an ASR corpus based on public domain audio books", ICASSP 2015. |
| The owner's own recordings | 16 phrase clips for training, 17 held out; room talk and music bursts as negatives | the owner's; never left the Pi and the laptop |

No openWakeWord or microWakeWord model or data is in it.

## Measured on clips it never saw (limit 0.8)

| Held-out clips | This model | Sample matching (the 23 Nov afternoon method) |
|---|---|---|
| Owner "Hey ANVE", second recording round | 12 of 12 | 11 of 12 |
| Owner bare "ANVE" | 5 of 5 | 5 of 5 |
| The phrase in 4 voices it never heard | 369 of 384 | 20 of 384 |
| Near-misses in those 4 voices (must not wake) | 3 of 398 woke | 2 of 398 |
| Audiobook speech, 6 unseen readers | 1 of 1375 woke | not run |
| Room talk, music bursts, "stop" | 0 of 69 woke | 0 of 69 |

Not measured: real people other than the owner; the phrase over music (the model was not
trained on clips with music under the voice, and is not used on the music path).
Laptop and Pi give the same encoder vectors (cosine 0.999 per frame).

# wake_head_music.onnx: the same phrase over the speaker's own music (26 Dec 2026)

The model above never heard music under a voice. Over a song it knew hardly any real call: the owner
called again and again on 26 Dec 2026 and it scored 0.00 each time. This one has the same shape and reads the
same encoder vectors, but learnt from what the recogniser is really given over music: the sentence as
the listener hands it over (`cutin.Listener.words`), with most of the song taken out and the rest still
underneath. It is used only there (`Spotter.named_over_music`), once somebody near is known to speak.

It learnt from made-up sound only, no recordings of people or rooms: 28 voices saying the phrase, with and
without an order, and other sentences and near-misses (Google Chirp 3 HD, hi-IN and en-IN); 14 pieces of
music (Google Lyria), most with a sung-like voice in them; rooms, clocks that wander and a microphone at its
limit, made up by calculation; and the listener itself. 160 minutes, 7,911 pieces.

| Check | The model above | This one (0.97, or 0.85 twice in a sentence) |
|---|---|---|
| Voices and songs it never had: calls known | 83 of 142 (at 0.5) | 170 of 180 (a second run, on which the limits were chosen; 133 of 142 on the first) |
| ... other sentences taken for a call | 2 of 207 | 8 of 206, four of them "Hey Andy" |
| The owner's calls of November over real songs, on the Pi, one piece each at 0.9: voice 8 dB above the song | 16 of 24 | 23 of 24 |
| ... 2 dB above it | 12 of 24 | 18 of 24 |
| ... 4 dB below it | 5 of 24 | 19 of 24 |
| 89 pieces of real songs alone, at 0.98 | 0 | 1 |
| 33 things said beside the box in the office, at 0.9 | 0 | 0 |

**These calls were at most 12 dB below the song at the microphone, and noticed by the listener.** Below that it
falls off quickly (0.98, or 0.93 twice; every call counted, noticed or not):

| The voice against the song, at the microphone | Known |
|---|---|
| 0 to 12 dB above | 98 % |
| 0 to 8 dB below | 83 to 87 % |
| 8 to 12 dB below | 81 % |
| 12 to 16 dB below | 42 % |
| 16 to 20 dB below | 25 % |
| 20 to 24 dB below | none |

In the owner's room that evening the song arrived at -10 dBFS and their voice at -32 to -38, because music had
been let 13 dB louder than its limit since the afternoon: none of six pieces of speech over it was known as a
call (0.01 each). The limit (`[skills] music_max`) is back; for louder songs the microphone has to stand
further from the loudspeaker.

**The owner at home, 27 Dec 2026, songs at the limit, the microphone still beside the loudspeaker:** calls that
began with her name scored 0.98 to 0.99 at the first look and opened a talk (four times); one scored 0.85 and
was missed at the limits of that hour (0.98, or 0.93 twice). Sentences with her name at the end, "gaana band kar
do, Anvi", score 0.01 to 0.02: this model knows it only at the beginning. The recogniser writes it "envy" there,
which counts since (`wake._NAME_READ`).

# wake_sentence.onnx: a whole sentence over the speaker's own music (27 Dec 2026)

The owner doesn't always begin with her name: "main keh raha hoon gaana band kar do, Anvi". The same kind of net,
over the last 3 s of the whole sentence, with two answers: is her name anywhere in it, and does it tell the music
to stop ("gaana band kar do", "stop the music")? Made like the one above, from made-up sound only: 957 more clips,
225 minutes, 3,822 sentences (`tools/wake_train/over_music`, sim3.py and lessons3.py).

- **The stop order acts by itself at 0.95,** and at 0.5 when her name is likely too: it can only mean the song that
  plays. In voices and songs it never had: 57 of 83 without her name, 1 of 195 other sentences. On the box: 0 of 89
  pieces of real songs, 0 of 33 things said in the owner's office.
- **All of it together,** as the speaker decides it now (464 sentences it never had, endtoend.py): 69 of 77 that begin
  with her name, 57 of 83 "gaana band kar do" with no name, 25 of 85 with her name at the end (21 of 25 of those that
  stop the music), 9 of 195 other sentences taken for a call, five of them "Hey Andy".
- **Her name anywhere does not act by itself.** At 0.98 it took 7 of the 89 pieces of real songs for her name: it
  has only learnt sung-like voices, not real singers. It only supports the stop order.
