"""
Read which driving model a drive used from its openpilot log (qlog).

comma's API reports the software commit of a drive but not the model, and on
sunnypilot-based forks (sunnypilot, BluePilot) the model is picked on the
device. Every log starts with an `initData` message that includes a copy of
the device's params at the start of the drive; `ModelManager_ActiveBundle`
holds the picked model as JSON, and is absent when the default is in use.

With JetLink (BluePilot), a big model on a computer on the USB-C port takes
over from that model once it is connected, and hands back if the link drops.
modelDataV2BP.acceleratorState says which of the two drove each frame.
(drivingModelData.big does too, but BluePilot only fills it in while the
on-device model is the default, not a picked one.)

sunnypilot can also steer while openpilot itself is off (MADS). comma's API
doesn't tell: its `enabled` is only openpilot's. selfdriveStateSP.mads does.

Logs are Cap'n Proto messages. Only a few fields are needed, so they are read
directly instead of depending on the full cereal schema. Field positions
follow from cereal/log.capnp; they never change, since that would break
reading old logs:
  Event:    logMonoTime = u64 at byte 0, union tag = u16 at byte 8 (0 = initData), payload = pointer 0
  InitData: gitCommit = pointer 8, gitBranch = 9, gitRemote = 10, params = 14
  SelfdriveState (tag 128): enabled = bit 16
  DrivingModelData (tag 126): big = bit 128
  ModelDataV2BP (tag 135, BluePilot): acceleratorState = u16 at byte 0 (2 = running,
    5 = ready: waiting for a stop or a disengagement to take over)
  SelfdriveStateSP (tag 105, sunnypilot): mads = pointer 0, with active = bit 17
  CarState (tag 21): vEgo = f32 at byte 0, in m/s
  Map:      entries = pointer 0, a list of {key = pointer 0, value = pointer 1}
"""
import bz2
import io
import json
import re
import struct
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import zstandard

from backend.app.metrics import PARKING_GRACE_MS

ACTIVE_MODEL_PARAM = "ModelManager_ActiveBundle"
JETLINK_PARAM = "JetlinkLink"                          # 0 off, 1 USB, 2 iOS
JETLINK_SPEC_PARAM = "JetlinkSpec"                     # the big model last built
BIG_MODEL_PARAM = "ModelManager_ActiveBundleChestnut"  # the big model picked
JETLINK_INDEX_URL = "https://raw.githubusercontent.com/zoompilot/jetlink-model-index/main/index/v1.json"
MADS_PARAM = "Mads"                                    # sunnypilot's steering-only assistance: 1 on
TAG_INIT_DATA, TAG_MADS = 0, 105
TAG_CAR_STATE, TAG_DRIVING_MODEL, TAG_SELFDRIVE_STATE, TAG_JETLINK = 21, 126, 128, 135
JETLINK_RUNNING, JETLINK_READY = 2, 5
MAX_LOG_BYTES = 256 * 1024 * 1024
# Without a sample for this long, nothing is known about the time in between.
MAX_SAMPLE_GAP_NS = 5_000_000_000
# initData is well under 1 MB; anything much larger is not a log we understand.
MAX_MESSAGE_BYTES = 32 * 1024 * 1024
MAX_SEGMENTS = 512
MAX_MODEL_NAME = 80


class LogFormatError(ValueError):
    """The file is not a log this module can read."""


@dataclass
class DriveSoftware:
    branch: str
    commit: str
    remote: str
    model: Optional[str]  # None: no model picked, the software's default is used
    jetlink: bool = False
    big_model: Optional[str] = None      # the big model picked for JetLink
    big_model_sha: Optional[str] = None  # the big model JetLink had built, which is what runs
    mads: bool = False                   # sunnypilot may steer while openpilot is off


@dataclass
class ModelTotals:
    """What one of the two models did while it was the one in charge."""
    distance: float = 0.0          # metres, openpilot engaged or not
    engaged_distance: float = 0.0  # metres
    disengagements: int = 0


class ModelUsage:
    """
    Which model drove, added up over a drive's logs, which must come in order.

    A disengagement belongs to the model that was driving just before it. The
    same rules as in metrics.py apply, so the counts add up to the drive's.
    """

    def __init__(self):
        # Model samples (2 per second), and how many of them the big model drove.
        self.frames = self.big_frames = 0
        self.engaged_frames = self.engaged_big_frames = 0
        self.big, self.small = ModelTotals(), ModelTotals()
        # Small-model disengagements while JetLink waited for one to take over.
        self.waiting_disengagements = 0
        self._engaged: Optional[bool] = None  # None: not known (yet)
        self._state = 0                       # acceleratorState
        self._moved_at: Optional[int] = None
        self._end = 0
        self._last: Optional[Tuple[int, bool, bool]] = None  # last disengagement: time, big, waiting
        self._moved = 0.0                     # metres so far
        self._stretches: List[List[float]] = []  # metres where the big model took over and left
        self._drivers = ""                    # per disengagement: who was driving, see trace()
        self._complete = True

    def add_log(self, raw: bytes):
        """Add the next segment. Raises LogFormatError, adding nothing, if it can't be read."""
        self.add_samples(read_samples(raw))

    def add_samples(self, samples: List[Tuple[int, int, Any]]):
        # Forks without JetLink's own message only have the flag.
        source = TAG_JETLINK if any(tag == TAG_JETLINK for _, tag, _ in samples) else TAG_DRIVING_MODEL
        for time, tag, value in samples:
            self._end = max(self._end, time)
            if tag == TAG_SELFDRIVE_STATE:
                self._set_engaged(time, value)
            elif tag == TAG_CAR_STATE:
                self._move(time, value)
            elif tag == source:
                self._state = value if tag == TAG_JETLINK else JETLINK_RUNNING if value else 0
                big, engaged = self._state == JETLINK_RUNNING, bool(self._engaged)
                self.frames += 1
                self.big_frames += big
                self.engaged_frames += engaged
                self.engaged_big_frames += engaged and big

    def skip_log(self):
        """A segment is missing: what happened in it is unknown."""
        self._engaged = self._moved_at = None
        self._complete = False

    def finish(self):
        """After the last log: turning openpilot off to park is not a disengagement."""
        if self._last and not self._engaged and self._end - self._last[0] <= PARKING_GRACE_MS * 1_000_000:
            self._count(-1, *self._last[1:])
            self._drivers = self._drivers[:-1]
        self._last = None

    def _count(self, n: int, big: bool, waiting: bool):
        (self.big if big else self.small).disengagements += n
        self.waiting_disengagements += n if waiting else 0

    def _set_engaged(self, time: int, engaged: bool):
        if self._engaged and not engaged:
            self._last = (time, self._state == JETLINK_RUNNING, self._state == JETLINK_READY)
            self._count(1, *self._last[1:])
            self._drivers += "b" if self._last[1] else "w" if self._last[2] else "s"
        self._engaged = engaged

    def _move(self, time: int, speed: float):
        if self._moved_at is not None and 0 < time - self._moved_at < 5e9 and 0 < speed < 150:
            metres = speed * (time - self._moved_at) / 1e9
            totals = self.big if self._state == JETLINK_RUNNING else self.small
            totals.distance += metres
            totals.engaged_distance += metres if self._engaged else 0.0
            if self._state == JETLINK_RUNNING:
                if self._stretches and self._stretches[-1][1] == self._moved:
                    self._stretches[-1][1] += metres
                else:
                    self._stretches.append([self._moved, self._moved + metres])
            self._moved += metres
        self._moved_at = time

    def trace(self) -> Optional[Dict[str, Any]]:
        """
        Where JetLink drove, to draw it on the drive's shape (trace.py):
          "s": stretches where its model was in charge, as [from, to] parts of the distance
          "k": who drove before each takeover: b(ig), s(mall), w = small, JetLink waiting
        None when a log is missing, since positions would be off.
        """
        if not self._complete or not self._moved:
            return None
        return {"s": [[round(a / self._moved, 4), round(b / self._moved, 4)] for a, b in self._stretches],
                "k": self._drivers}

    @property
    def big_share(self) -> Optional[float]:
        """Share driven by the big model while engaged (of the whole drive if never engaged)."""
        if self.engaged_frames:
            return self.engaged_big_frames / self.engaged_frames
        return self.big_frames / self.frames if self.frames else None


class SteeringOnly:
    """
    When sunnypilot steered while openpilot was off, from a drive's logs in order.

    It counts while MADS is active: not when it is only on but paused, such as
    while braking (if set to), nor while openpilot is engaged as well.
    """

    def __init__(self):
        self._start: Optional[int] = None  # of the drive: every segment repeats its initData
        self._engaged = False
        self._last: Optional[int] = None   # time of the last sample
        self._open = False                 # the last stretch is still going
        self._stretches: List[List[int]] = []

    def add_samples(self, samples: List[Tuple[int, int, Any]]):
        for time, tag, value in samples:
            if tag == TAG_INIT_DATA:
                self._start = time if self._start is None else self._start
            elif tag == TAG_SELFDRIVE_STATE:
                self._engaged = value
            elif tag == TAG_MADS:  # sent right after selfdriveState
                if self._last is not None and time - self._last > MAX_SAMPLE_GAP_NS:
                    self._open = False
                if self._open:
                    self._stretches[-1][1] = time
                steering = value and not self._engaged
                if steering and not self._open:
                    self._stretches.append([time, time])
                self._open = steering
                self._last = time

    def stretches(self) -> List[Tuple[float, float]]:
        """[from, to] in ms since the start of the drive."""
        if self._start is None:
            return []
        return [((a - self._start) / 1e6, (b - self._start) / 1e6) for a, b in self._stretches]


class _Message:
    """Just enough of a Cap'n Proto reader to follow struct/list/text pointers."""

    def __init__(self, segments: List[bytes]):
        self.segments = segments

    def _word(self, seg: int, word: int) -> int:
        if word < 0:
            raise LogFormatError("pointer out of bounds")
        return struct.unpack_from("<Q", self.segments[seg], word * 8)[0]

    def _follow(self, seg: int, word: int) -> Optional[Tuple[int, int, int]]:
        """Resolve a pointer to (segment, target word, pointer value); None if null."""
        ptr = self._word(seg, word)
        if ptr == 0:
            return None
        if ptr & 3 == 2:  # far pointer: the real one is in another segment
            far_seg, pad = ptr >> 32, (ptr >> 3) & 0x1FFFFFFF
            if ptr & 4:  # double far: explicit location, then the tag
                loc = self._word(far_seg, pad)
                return loc >> 32, (loc >> 3) & 0x1FFFFFFF, self._word(far_seg, pad + 1)
            seg, word = far_seg, pad
            ptr = self._word(seg, word)
        offset = (ptr >> 2) & 0x3FFFFFFF
        if offset & 0x20000000:
            offset -= 0x40000000
        return seg, word + 1 + offset, ptr

    def struct(self, seg: int, word: int) -> Optional[Tuple[int, int, int, int]]:
        """(segment, data word, first pointer word, pointer count)"""
        target = self._follow(seg, word)
        if target is None:
            return None
        seg, start, ptr = target
        if ptr & 3 != 0:
            raise LogFormatError("expected a struct")
        return seg, start, start + ((ptr >> 32) & 0xFFFF), ptr >> 48

    def flag(self, seg: int, word: int, bit: int) -> bool:
        """A Bool of the struct a pointer leads to; False if the struct is older than the field."""
        target = self.struct(seg, word)
        if target is None or bit >= (target[2] - target[1]) * 64:
            return False
        return bool(self.segments[target[0]][target[1] * 8 + bit // 8] >> (bit % 8) & 1)

    def first(self, seg: int, word: int, fmt: str) -> Any:
        """The value at the start of the struct a pointer leads to; 0 if it has none."""
        target = self.struct(seg, word)
        if target is None or target[2] == target[1]:
            return 0
        return struct.unpack_from(fmt, self.segments[target[0]], target[1] * 8)[0]

    def data(self, seg: int, word: int) -> bytes:
        target = self._follow(seg, word)
        if target is None:
            return b""
        seg, start, ptr = target
        if ptr & 3 != 1 or (ptr >> 32) & 7 != 2 or start < 0:
            raise LogFormatError("expected bytes")
        return self.segments[seg][start * 8:start * 8 + (ptr >> 35)]

    def text(self, seg: int, word: int) -> str:
        return self.data(seg, word).rstrip(b"\0").decode("utf-8", "replace")

    def text_map(self, seg: int, word: int) -> Dict[str, bytes]:
        holder = self.struct(seg, word)
        if holder is None or holder[3] < 1:
            return {}
        target = self._follow(holder[0], holder[2])
        if target is None:
            return {}
        seg, start, ptr = target
        if ptr & 3 != 1 or (ptr >> 32) & 7 != 7:
            raise LogFormatError("expected a list of structs")
        tag = self._word(seg, start)
        count, data_words, ptr_words = (tag >> 2) & 0x3FFFFFFF, (tag >> 32) & 0xFFFF, tag >> 48
        if ptr_words < 2:
            raise LogFormatError("unexpected map entry")
        out = {}
        for i in range(count):
            entry = start + 1 + i * (data_words + ptr_words) + data_words
            out[self.text(seg, entry)] = self.data(seg, entry + 1)
        return out


def _open_log(raw: bytes):
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        return zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw), read_across_frames=True)
    if raw[:3] == b"BZh":
        return bz2.BZ2File(io.BytesIO(raw))
    raise LogFormatError("unknown compression")


def _read_exactly(stream, size: int) -> bytes:
    chunks = []
    while size > 0:
        chunk = stream.read(size)
        if not chunk:
            raise LogFormatError("log is cut short")
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def _first_message(raw: bytes) -> _Message:
    """Decompress only as far as the end of the first message."""
    stream = _open_log(raw)
    count = struct.unpack("<I", _read_exactly(stream, 4))[0] + 1
    if count > MAX_SEGMENTS:
        raise LogFormatError("too many segments")
    sizes = struct.unpack(f"<{count}I", _read_exactly(stream, 4 * count))
    if count % 2 == 0:  # the header is padded to a whole word
        _read_exactly(stream, 4)
    if sum(sizes) * 8 > MAX_MESSAGE_BYTES:
        raise LogFormatError("message too large")
    return _Message([_read_exactly(stream, 8 * s) for s in sizes])


def _picked_model(value: Optional[bytes]) -> Optional[str]:
    if not value:
        return None
    try:
        bundle = json.loads(value)
    except ValueError as e:
        raise LogFormatError("unreadable model param") from e
    if not isinstance(bundle, dict) or not bundle:
        return None
    for key in ("displayName", "internalName", "ref"):
        name = bundle.get(key)
        if isinstance(name, str) and name.strip():
            return name.strip()[:MAX_MODEL_NAME]
    return None


def _built_model(value: Optional[bytes]) -> Optional[str]:
    try:
        spec = json.loads(value) if value else None
    except ValueError:
        return None
    if not isinstance(spec, dict) or spec.get("ready") is not True:
        return None
    sha = spec.get("sha256")
    return sha if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha) else None


def read_samples(raw: bytes) -> List[Tuple[int, int, Any]]:
    """(time in ns, message tag, value) of the messages ModelUsage and SteeringOnly need, from
    one segment's log. A log cut short counts up to the cut."""
    samples: List[Tuple[int, int, Any]] = []
    try:
        log = memoryview(_open_log(raw).read(MAX_LOG_BYTES))
        pos = 0
        while pos + 8 <= len(log):
            count = struct.unpack_from("<I", log, pos)[0] + 1
            if count > MAX_SEGMENTS:
                raise LogFormatError("too many segments")
            sizes = struct.unpack_from(f"<{count}I", log, pos + 4)
            pos += 4 * (count + 1 + (count + 1) % 2)
            segments = []
            for size in sizes:
                segments.append(log[pos:pos + 8 * size])
                pos += 8 * size
            if pos > len(log):
                break
            msg = _Message(segments)
            event = msg.struct(0, 0)
            if event is None or event[3] < 1:
                continue
            seg, data, ptrs, _ = event
            time, tag = struct.unpack_from("<QH", segments[seg], data * 8)
            if tag == TAG_SELFDRIVE_STATE:
                samples.append((time, tag, msg.flag(seg, ptrs, 16)))
            elif tag == TAG_CAR_STATE:
                samples.append((time, tag, msg.first(seg, ptrs, "<f")))
            elif tag == TAG_DRIVING_MODEL:
                samples.append((time, tag, msg.flag(seg, ptrs, 128)))
            elif tag == TAG_JETLINK:
                samples.append((time, tag, msg.first(seg, ptrs, "<H")))
            elif tag == TAG_MADS:
                state = msg.struct(seg, ptrs)
                samples.append((time, tag, bool(state and state[3]) and msg.flag(state[0], state[2], 17)))
            elif tag == TAG_INIT_DATA:
                samples.append((time, tag, None))
    except (struct.error, IndexError, OSError, EOFError, zstandard.ZstdError) as e:
        raise LogFormatError(f"corrupt log ({type(e).__name__})") from e
    return samples


def read_drive_software(raw: bytes) -> DriveSoftware:
    """Parse a compressed qlog/rlog. Raises LogFormatError if it can't be read."""
    try:
        msg = _first_message(raw)
        event = msg.struct(0, 0)
        if event is None or event[3] < 1:
            raise LogFormatError("empty message")
        seg, data, ptrs, _ = event
        if struct.unpack_from("<H", msg.segments[seg], data * 8 + 8)[0] != 0:
            raise LogFormatError("log does not start with initData")
        init = msg.struct(seg, ptrs)
        if init is None or init[3] < 15:
            raise LogFormatError("no params in initData")
        seg, _, ptrs, _ = init
        params = msg.text_map(seg, ptrs + 14)
        return DriveSoftware(
            commit=msg.text(seg, ptrs + 8),
            branch=msg.text(seg, ptrs + 9),
            remote=msg.text(seg, ptrs + 10),
            model=_picked_model(params.get(ACTIVE_MODEL_PARAM)),
            jetlink=params.get(JETLINK_PARAM, b"").strip() not in (b"", b"0"),
            big_model=_picked_model(params.get(BIG_MODEL_PARAM)),
            big_model_sha=_built_model(params.get(JETLINK_SPEC_PARAM)),
            mads=params.get(MADS_PARAM, b"").strip() == b"1",
        )
    except (struct.error, IndexError, OSError, EOFError, zstandard.ZstdError) as e:
        raise LogFormatError(f"corrupt log ({type(e).__name__})") from e


# --- the default model's name ---------------------------------------------------

# Where forks keep the default model's name, newest layout first.
DEFAULT_MODEL_FILES = (
    "openpilot/sunnypilot/models/model_name.py",
    "sunnypilot/models/model_name.py",
    "sunnypilot/common/model.h",
    "common/model.h",
)
_DEFAULT_RE = re.compile(r'^(?:#define\s+)?DEFAULT_MODEL\s*=?\s*"([^"\n]+)"', re.MULTILINE)
_REMOTE_RE = re.compile(
    r"^(?:https://|ssh://git@|git@)?github\.com[/:]([A-Za-z0-9-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/?$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


def default_model_urls(software: DriveSoftware) -> List[str]:
    """Public GitHub files that may name the default model of this build."""
    remote = _REMOTE_RE.match(software.remote)
    if not remote or not _COMMIT_RE.match(software.commit):
        return []
    base = f"https://raw.githubusercontent.com/{remote[1]}/{remote[2]}/{software.commit}"
    return [f"{base}/{path}" for path in DEFAULT_MODEL_FILES]


def parse_default_model(source: str) -> Optional[str]:
    match = _DEFAULT_RE.search(source)
    if not match:
        return None
    name = match[1].removesuffix("(Default)").strip()
    return f"{name[:MAX_MODEL_NAME]} (Default)" if name else None


def parse_jetlink_index(source: str) -> Dict[str, str]:
    """JetLink's public model index as {ONNX sha256: model name}."""
    try:
        models = json.loads(source).get("models")
    except (ValueError, AttributeError):
        return {}
    names = {}
    for m in models if isinstance(models, list) else []:
        if isinstance(m, dict) and isinstance(m.get("oid"), str) and isinstance(m.get("name"), str):
            names.setdefault(m["oid"], m["name"][:MAX_MODEL_NAME])
    return names
