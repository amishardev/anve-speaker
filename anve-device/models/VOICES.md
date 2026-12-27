# voices.onnx: whose voice is it?

`anve_device/whose.py` uses it to tell the person ANVE is talking with from everybody else in the room, while she speaks
(ANVE Box, docs/no-gaps-plan.md, 27 Dec 2026). It turns a piece of speech into 512 numbers that are alike for one voice.

- **What:** CAM++ of WeSpeaker (https://github.com/wenet-e2e/wespeaker, Apache-2.0), trained on VoxCeleb; taken unchanged
  from the sherpa-onnx collection of speaker models, `wespeaker_en_voxceleb_CAM++.onnx`.
- **SHA-256:** `00eddc01af58afef93d870df1138e41711619b4b7c1c505b48106ee003daa833`
- **What it reads:** 80 pitch bands every 10 ms, made in `whose.features` with numpy exactly as Kaldi makes them.
- **On the Pi 5:** 47 ms for 0.6 s of speech, 141 ms for 2 s, on one core.
- **How well, on real interruptions laid over her voice at 95 and 100 % volume** (0.5 is a coin toss, 1.0 perfect): 0.77 after
  0.6 s, 0.83 after 0.8 s, 0.88 after 1.1 s, 0.96 after 2.3 s.
- The voices of a talk are kept in memory while it lasts, and nowhere else.
