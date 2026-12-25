# Copied from the ANVE Box repo, unchanged

These files are exact copies from `github.com/ANVEAI/anve-box` at commit `4671963` (26 Dec 2026: the line for small apps, D300; before that `7ef118c`, 24 Dec: the talk log and what the network did to the lines, D282 and D283; before that `6dd43ee` for `cut`, the speaker says when somebody speaks over ANVE, D280, `a6c3820` for a second line instead of waiting on a lost one, `a428313` for protocol 2, `0b56043`, `f2c3c4e`, first copied at `d0de5c0`)
(`device/anvebox_agent/`): `__init__.py`, `identity.py`, `redact.py`, `model.py`,
`lights.py`, `cloud/__init__.py`, `cloud/base.py`, `cloud/claim.py`, `cloud/dial.py`, `cloud/link.py`, `cloud/voice.py` (box voice, part C), `cloud/meeting.py` (meetings, part D), `cloud/talklog.py` (the talk log, part F, test boxes only), `cloud/netlog.py` (what became of each line), `cloud/apps.py` (small apps, part G: run by `anve-apps.service`, not by the speaker).
`tools/anvebox_factory.py` is `tools/factory/factory.py` and `tools/talk.py` is
`tools/box-voice/talk.py`, and `tools/meeting_record.py` is `tools/box-meeting/record.py`,
from the same repo.

They are the team's own implementation of the box link (docs/box-cloud-agreement.md,
part A): the identity, the signed hello, the claim secret and the connection. Do not
edit them here. To take a newer version, copy the files again and update the commit
above. The speaker's own side of the link is `anve_device/boxlink.py`.
