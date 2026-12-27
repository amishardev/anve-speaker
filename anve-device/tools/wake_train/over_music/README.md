# Her name over a song: how `models/wake_head_music.onnx` was made

Only made-up sound: no recording of a person or a room goes in. About half an hour on an office PC, about 2 dollars.

    uv run python gen.py                                     voices and music (Google Chirp 3 HD, Lyria), into tts/ and songs/
    uv run --with numpy --with scipy python sim.py train 0 160        a pretend box plays them, through cutin.Listener
    uv run --with numpy --with scipy python sim.py val 9000 9045      ... with voices and songs the training never has
    W="uv run --with torch --with faster-whisper --with onnxruntime --with onnx --with onnxscript --with numpy python"
    $W teach.py embed && $W teach.py train                   the net, and how it does
    $W check.py val_9000.npz wake_head_music.onnx            which sentences fool it

What it reached is in `models/WAKE_MODEL.md`. The limits are in `wake.Spotter` (`over_limit`, `over_twice`).

For `models/wake_sentence.onnx`, whole sentences with her name at the end or "gaana band kar do" with no name:

    uv run python gen_stop.py && uv run python gen3.py
    uv run --with numpy --with scipy python sim3.py train 0 180 && uv run --with numpy --with scipy python sim3.py val 9700 9750
    $W lessons3.py embed && $W lessons3.py train 1000
    uv run --with faster-whisper --with onnxruntime --with numpy python endtoend.py      what the speaker makes of them in the end
