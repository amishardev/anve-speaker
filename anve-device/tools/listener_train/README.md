# How the listener learnt this box's own sound (27 Dec 2026)

`anve_device/cutin.npz` hears whether somebody speaks while ANVE speaks. Until this day it had only been taught with
made-up rooms. These are the scripts that taught it with the box's own loudspeaker and microphone, as they were run (the
paths are those of the PC they ran on).

1. `hour.py` on the box: she reads for an hour in an empty room, at 100, 95, 75 and 60 % volume; the microphone and what
   is sent to the loudspeaker are recorded in lockstep. The recordings stay on the box and the owner's PC: no AI service
   hears them, and they are not in this repository.
2. `stage_a.py`: the hour through the clock repair and the follower. What is kept: the microphone on true time, and what
   she herself sounded like there, with the peaks the microphone had cut off.
3. `mix.py teach`: made-up people and noises laid over it as the microphone would have heard them. Where she is at its
   limit, nothing of them comes through. `mix.py exam` does the same with real interruptions, which nothing is taught with.
4. `learn.py`, three times with other seeds, then `pack_net.py`. A quarter of the lessons is still the made-up rooms, so
   that it doesn't only know this one.
5. `cross.py`: honest numbers, each net only on pieces of the hour it was not taught with.

| 60 minutes of her voice, 303 real interruptions | before | after |
|---|---|---|
| Stops for nothing at 100 % volume | 19 in 28 min | 5 in 28 min |
| ... at 95 % | 3 in 15 min | 3 in 15 min |
| People noticed | 95 % | 94 % |

Both columns with the microphone's peaks put back (`peaks.py`), which is the larger step: without it the old net stopped
her 5 to 9 times a minute at 100 %. The box doesn't act on this net alone: see `cutin.Sure`.
