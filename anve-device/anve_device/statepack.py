"""What the listener knew at one moment, as a file, and back (the talk log, ANVE Box D282).

A clip of sound alone can't be played to the listener again: what it decides depends on the room it has
learnt, the microphone's beat, how loud the person was. So a few seconds before each clip its whole state is
kept beside it. `pack` writes it as plain numbers and arrays (an .npz without pickle, so reading one can never
run anything); `unpack` puts them into a listener of today's code, attribute by attribute: one the old state
doesn't have keeps its fresh value, and one today's code no longer has is simply there."""
import io
import json
import pickle
from collections import deque

import numpy as np

SKIP = {"parts"}                                 # the network's weights: they belong to the code
HISTORY = (("clock", "_blocks"), ("answer",), ("took",), ("clean",), ("said",))  # long lists that are only added to: shared, not copied
COARSE = {"_blocks"}                             # 40 s of the microphone clock's evidence: nine tenths of the size, and
                                                 # half the digits are enough (it only shapes how the beat is found)


def _plain(value, arrays: list, coarse: bool = False):
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, np.ndarray):
        arrays.append(value)
        return {"~a": len(arrays) - 1, **({"as": str(value.dtype)} if coarse else {})}
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        return {"~f": repr(float(value))}
    if isinstance(value, (complex, np.complexfloating)):
        return {"~z": [repr(value.real), repr(value.imag)]}
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, dict):
        return {"~d": [[_plain(k, arrays), _plain(v, arrays)] for k, v in value.items()]}
    if isinstance(value, deque):
        return {"~q": [_plain(v, arrays) for v in value], "most": value.maxlen}
    if isinstance(value, tuple):
        return {"~t": [_plain(v, arrays) for v in value]}
    if isinstance(value, list):
        return [_plain(v, arrays, coarse) for v in value]
    if hasattr(value, "__dict__"):
        return {"~o": type(value).__name__, "has": {
            k: _plain(v, arrays, k in COARSE) for k, v in vars(value).items() if k not in SKIP}}
    raise TypeError(f"{type(value).__name__} can't be kept")


def _held(thing):
    """The long lists in it whose entries never change once they are there: (whose, name)."""
    for *way, name in HISTORY:
        whose = thing
        for step in way:
            whose = getattr(whose, step, None)
        if isinstance(getattr(whose, name, None), list):
            yield whose, name


def copied(thing) -> tuple[bytes, list]:
    """The state as it is now, in a millisecond or two: the listener is between two steps and may not be late.
    (Python's own copy, for this process only: `pack` turns it into what may leave the box.)"""
    held = [(whose, name, getattr(whose, name)) for whose, name in _held(thing)]
    try:
        for whose, name, _ in held:
            setattr(whose, name, [])
        return pickle.dumps(thing, 5), [list(entries) for _, _, entries in held]
    finally:
        for whose, name, entries in held:
            setattr(whose, name, entries)


def _coarse(plain, found: set) -> set:
    """The arrays kept with half the digits."""
    if isinstance(plain, list):
        for v in plain:
            _coarse(v, found)
    elif isinstance(plain, dict):
        if "as" in plain and "~a" in plain:
            found.add(plain["~a"])
        elif "~o" in plain:
            for v in plain["has"].values():
                _coarse(v, found)
    return found


def pack(copy: tuple[bytes, list]) -> bytes:
    thing = pickle.loads(copy[0])                             # made a moment ago, by `copied`
    for (whose, name), entries in zip(list(_held(thing)), copy[1]):
        setattr(whose, name, entries)
    arrays: list[np.ndarray] = []
    plain = _plain(thing, arrays)
    out, half = io.BytesIO(), _coarse(plain, set())
    np.savez_compressed(out, tree=np.frombuffer(json.dumps(plain).encode(), dtype=np.uint8),
                        **{f"a{i}": a.astype(np.float16) if i in half else a for i, a in enumerate(arrays)})
    return out.getvalue()


def _back(value, arrays, mine):
    if isinstance(value, list):
        return [_back(v, arrays, None) for v in value]
    if not isinstance(value, dict):
        return value
    if "~a" in value:
        found = arrays[f"a{value['~a']}"]
        return found.astype(value["as"]) if "as" in value else found
    if "~f" in value:
        return float(value["~f"])
    if "~z" in value:
        return complex(float(value["~z"][0]), float(value["~z"][1]))
    if "~d" in value:
        return {_back(k, arrays, None): _back(v, arrays, None) for k, v in value["~d"]}
    if "~q" in value:
        return deque((_back(v, arrays, None) for v in value["~q"]), maxlen=value["most"])
    if "~t" in value:
        return tuple(_back(v, arrays, None) for v in value["~t"])
    if "~o" in value:
        if mine is None or type(mine).__name__ != value["~o"]:
            raise ValueError(f"no {value['~o']} to put this state into")
        for name, kept in value["has"].items():
            setattr(mine, name, _back(kept, arrays, getattr(mine, name, None)))
        return mine
    raise ValueError("not a kept state")


def unpack(data: bytes, into):
    """Puts a kept state into `into`, a new listener of today's code, and returns it."""
    with np.load(io.BytesIO(data), allow_pickle=False) as z:
        arrays = {name: z[name] for name in z.files}
    return _back(json.loads(bytes(arrays.pop("tree")).decode()), arrays, into)
