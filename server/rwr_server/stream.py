"""Phone -> server frame stream over an authenticated WebSocket (wss).

Protocol (see ARCHITECTURE.md):
  phone -> server  text   {"type":"hello"|"settings", "settings":{...}}
  phone -> server  binary 16-byte header + JPEG
                          u8 version(=1), u8 rotation quarter turns (clockwise), u8 flags (bit0 mirror),
                          u8 reserved, u32 seq, i64 capture time (ms since epoch), all big-endian
  server -> phone  text   {"type":"ready"}, {"type":"alert", ...}, {"type":"stats", ...}, {"type":"error", ...}
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import struct
import time
from dataclasses import dataclass, field

import cv2
import numpy as np
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from . import settings as server_settings
from .clips import Frame, FrameBuffer, encode_mp4
from .detector import DetectSettings, Detector, FaceResult, annotate, decode_frame, frame_size_ok
from .events import EventStore
from .policy import MIN_FACE_FRACTION, AlertGate, OwnerTracker

log = logging.getLogger("rwr.stream")

HEADER = struct.Struct(">BBBBIq")
MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_TEXT_BYTES = 16 * 1024
MAX_FPS = 40                       # frames above this rate are dropped
MAX_CLIP_SIDE_S = 30
LOG_INTERVAL_S = 30                 # per-device performance log line
MAX_CLIP_BYTES = 256 * 1024 * 1024   # JPEG data collected for one clip; the clip ends early beyond this


@dataclass
class ClientSettings:
    mode: str = "head"
    ignore_owner: bool = True
    max_head_angle: float = 25.0
    max_gaze_angle: float = 12.0
    cooldown_sec: int = 15
    media: str = "photo"           # "photo" or "video"
    pre_sec: int = 10
    post_sec: int = 10
    save_immich: bool = False
    debug: bool = False            # send per-frame decisions for the app's debug view

    @staticmethod
    def parse(d: dict) -> "ClientSettings":
        """Validates and clamps what the phone sent; anything malformed falls back to defaults."""
        c = ClientSettings()

        def num(key, lo, hi, cast):
            v = d.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                setattr(c, key, cast(min(hi, max(lo, v))))

        if d.get("mode") in ("head", "eye"):
            c.mode = d["mode"]
        if d.get("media") in ("photo", "video"):
            c.media = d["media"]
        for key in ("ignore_owner", "save_immich", "debug"):
            if isinstance(d.get(key), bool):
                setattr(c, key, d[key])
        num("max_head_angle", 5, 60, float)
        num("max_gaze_angle", 3, 45, float)
        num("cooldown_sec", 3, 600, int)
        num("pre_sec", 0, MAX_CLIP_SIDE_S, int)
        num("post_sec", 0, MAX_CLIP_SIDE_S, int)
        return c


@dataclass
class _Clip:
    alert_ts: int
    end_ts: int
    frames: list[Frame]
    onlookers: int
    bytes: int = 0


@dataclass
class DeviceStream:
    device_id: int
    device_name: str
    ws: WebSocket
    settings: ClientSettings = field(default_factory=ClientSettings)
    buffer: FrameBuffer = field(default_factory=lambda: FrameBuffer(12))
    gate: AlertGate = field(default_factory=AlertGate)
    owner: OwnerTracker = field(default_factory=OwnerTracker)
    debug_msg: dict | None = None
    # Latest analysed frame for the web UI's live view; only kept while someone watches (see StreamHub.viewers).
    live: dict | None = None
    live_n: int = 0
    busy: bool = False
    pending: Frame | None = None
    clip: _Clip | None = None
    boxes_by_seq: dict[int, list[FaceResult]] = field(default_factory=dict)
    received: int = 0
    analysed: int = 0
    # Performance counters for the periodic log line (reset every LOG_INTERVAL_S).
    perf: dict = field(default_factory=lambda: {"in": 0, "bytes": 0, "analysed": 0, "ms": 0.0, "age": 0.0,
                                                 "skipped": 0, "size": ""})
    last_frame_at: float = 0.0
    started: float = field(default_factory=time.time)
    closed: bool = False


def _role(f: FaceResult, min_face_px: int) -> str:
    """Why a face did or didn't count; same names as FaceRole in the app."""
    if f.owner:
        return "owner"
    if f.box[2] - f.box[0] < min_face_px:
        return "too_small"
    if not f.verified:
        return "no_face"
    return "onlooker" if f.looking else "not_looking"


def clip_window(clip: _Clip) -> list[Frame]:
    """The clip's frames in time order, without frames whose (phone-supplied) timestamp lies outside the clip.
    The output video gets one frame per 1/fps of the span from first to last timestamp, so a single frame
    stamped hours or years away (clock jump, or a hostile phone) would otherwise make the encoder produce
    billions of frames and exhaust memory."""
    lo = clip.alert_ts - (MAX_CLIP_SIDE_S + 2) * 1000
    hi = clip.end_ts + 2000
    return sorted((f for f in clip.frames if lo <= f.ts_ms <= hi and frame_size_ok(f.jpeg)), key=lambda f: f.ts_ms)


class StreamHub:
    def __init__(self, detector: Detector, events: EventStore, db, threads: int, max_streams: int, tmp_dir: str):
        self.detector = detector
        self.events = events
        self.db = db
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, threads), thread_name_prefix="detect")
        self.max_streams = max_streams
        self.tmp_dir = tmp_dir
        self.active: dict[int, DeviceStream] = {}
        # Web UI live viewers per device id (they outlive a phone reconnecting).
        self.viewers: dict[int, int] = {}

    def status(self) -> list[dict]:
        now = time.time()
        return [{
            "device_id": s.device_id, "name": s.device_name, "mode": s.settings.mode,
            "fps_in": round(s.received / max(1.0, now - s.started), 1),
            "fps_analysed": round(s.analysed / max(1.0, now - s.started), 1),
        } for s in self.active.values()]

    def add_viewer(self, device_id: int) -> None:
        self.viewers[device_id] = self.viewers.get(device_id, 0) + 1
        self._tell_viewers(device_id)

    def remove_viewer(self, device_id: int) -> None:
        n = self.viewers.get(device_id, 0) - 1
        if n > 0:
            self.viewers[device_id] = n
        else:
            self.viewers.pop(device_id, None)
            s = self.active.get(device_id)
            if s:
                s.live = None
        self._tell_viewers(device_id)

    def total_viewers(self) -> int:
        return sum(self.viewers.values())

    def _tell_viewers(self, device_id: int) -> None:
        """The phone shows in its notification that its camera is being watched live in the web UI."""
        s = self.active.get(device_id)
        if s and not s.closed:
            msg = json.dumps({"type": "viewers", "count": self.viewers.get(device_id, 0)})
            asyncio.get_running_loop().create_task(self._send_quietly(s, msg))

    @staticmethod
    async def _send_quietly(s: DeviceStream, msg: str) -> None:
        try:
            await s.ws.send_text(msg)
        except Exception:
            pass

    async def disconnect_device(self, device_id: int) -> None:
        s = self.active.get(device_id)
        if s and s.ws.application_state == WebSocketState.CONNECTED:
            await s.ws.close(code=4403, reason="device revoked")

    async def serve(self, ws: WebSocket, device_id: int, device_name: str) -> None:
        if device_id not in self.active and len(self.active) >= self.max_streams:
            await ws.close(code=4429, reason="too many streams")
            return
        old = self.active.get(device_id)
        if old:
            old.closed = True
            try:
                await old.ws.close(code=4409, reason="replaced by a new connection")
            except RuntimeError:
                pass
        s = DeviceStream(device_id, device_name, ws)
        self.active[device_id] = s
        await ws.send_text(json.dumps({"type": "ready", "max_fps": MAX_FPS}))
        if self.viewers.get(device_id):
            await ws.send_text(json.dumps({"type": "viewers", "count": self.viewers[device_id]}))
        stats_task = asyncio.create_task(self._stats_loop(s))
        try:
            while not s.closed:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    await self._on_frame(s, msg["bytes"])
                elif msg.get("text") is not None:
                    await self._on_text(s, msg["text"])
        except WebSocketDisconnect:
            pass
        finally:
            s.closed = True
            stats_task.cancel()
            if self.active.get(device_id) is s:
                del self.active[device_id]
            if s.clip:
                self._finish_clip(s)

    async def _on_text(self, s: DeviceStream, text: str) -> None:
        if len(text) > MAX_TEXT_BYTES:
            await s.ws.close(code=1009, reason="message too big")
            return
        try:
            msg = json.loads(text)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if msg.get("type") in ("hello", "settings") and isinstance(msg.get("settings"), dict):
            s.settings = ClientSettings.parse(msg["settings"])
            s.buffer.seconds = s.settings.pre_sec + 2
            log.info("device %s settings: %s", s.device_id, s.settings)

    async def _on_frame(self, s: DeviceStream, data: bytes) -> None:
        if len(data) > MAX_FRAME_BYTES or len(data) <= HEADER.size:
            await s.ws.close(code=1009, reason="bad frame size")
            return
        version, rot, flags, _, seq, ts = HEADER.unpack_from(data)
        if version != 1:
            await s.ws.close(code=1003, reason="unsupported frame version")
            return
        if not frame_size_ok(memoryview(data)[HEADER.size:HEADER.size + 64 * 1024].tobytes()):
            await s.ws.close(code=1003, reason="frame is not a JPEG of a supported size")
            return
        now = time.time()
        if now - s.last_frame_at < 1.0 / MAX_FPS:
            return  # too fast: drop
        s.last_frame_at = now
        s.received += 1
        s.perf["in"] += 1
        s.perf["bytes"] += len(data)
        s.perf["age"] += max(0.0, now * 1000 - ts)  # phone and server clocks are normally NTP-synced
        if s.busy:
            s.perf["skipped"] += 1   # arrives while the previous frame is being analysed: a newer one may replace it
        frame = Frame(seq, ts, bytes(data[HEADER.size:]), rot & 3, bool(flags & 1))
        s.buffer.add(frame)
        if s.clip:
            s.clip.frames.append(frame)
            s.clip.bytes += len(frame.jpeg)
            if ts >= s.clip.end_ts or s.clip.bytes > MAX_CLIP_BYTES:
                self._finish_clip(s)
        if s.busy:
            s.pending = frame  # analyse the newest frame next; older pending ones are skipped
        else:
            s.busy = True
            asyncio.create_task(self._analyse_loop(s, frame))

    async def _analyse_loop(self, s: DeviceStream, frame: Frame) -> None:
        loop = asyncio.get_running_loop()
        try:
            while frame is not None and not s.closed:
                cs = s.settings
                srv = server_settings.load(self.db)
                det = DetectSettings(cs.mode, cs.max_head_angle, cs.max_gaze_angle)
                result = await loop.run_in_executor(self.pool, self._analyse, s, frame, det, srv["min_face_px"])
                s.analysed += 1
                s.perf["analysed"] += 1
                if result is not None:
                    s.perf["size"] = f"{result[0].shape[1]}x{result[0].shape[0]}"
                    await self._after_analysis(s, frame, *result)
                frame, s.pending = s.pending, None
        except Exception:  # never let one bad frame kill the stream
            log.exception("analysis failed for device %s", s.device_id)
        finally:
            s.busy = False

    def _analyse(self, s: DeviceStream, frame: Frame, det: DetectSettings, min_face_px: int):
        """Runs in the detector pool; frames of one stream are analysed one at a time (see _analyse_loop)."""
        started = time.perf_counter()
        try:
            return self._analyse_timed(s, frame, det, min_face_px, started)
        finally:
            s.perf["ms"] += (time.perf_counter() - started) * 1000

    def _analyse_timed(self, s: DeviceStream, frame: Frame, det: DetectSettings, min_face_px: int, started: float):
        img = decode_frame(frame.jpeg, frame.rotation, frame.mirror)
        if img is None:
            return None
        detections = self.detector.analyze(img, det)
        faces = [f for f in detections if f.verified]
        for f in faces:
            f.owner = False
        if s.settings.ignore_owner:
            i = s.owner.pick([f.box for f in faces], [f.yaw for f in faces], frame.ts_ms)
            if i is not None:
                faces[i].owner = True
        # Too small to be reading the screen: under the admin's pixel minimum or MIN_FACE_FRACTION of the width.
        min_face_px = max(min_face_px, round(MIN_FACE_FRACTION * img.shape[1]))
        onlookers = [f for f in faces if f.looking and not f.owner and f.box[2] - f.box[0] >= min_face_px]
        if self.viewers.get(s.device_id):
            s.live = {"img": img, "faces": [(f, _role(f, min_face_px)) for f in detections], "mode": det.mode,
                      "ms": round((time.perf_counter() - started) * 1000), "ts": frame.ts_ms}
            s.live_n += 1
        if s.settings.debug:
            s.debug_msg = {
                "type": "debug", "seq": frame.seq, "mode": det.mode, "ms": round((time.perf_counter() - started) * 1000),
                "faces": [dict(f.to_json(), role=_role(f, min_face_px)) for f in detections],
            }
        return img, faces, onlookers

    async def _after_analysis(self, s: DeviceStream, frame: Frame, img, faces, onlookers) -> None:
        if s.debug_msg is not None:
            msg, s.debug_msg = s.debug_msg, None
            await s.ws.send_text(json.dumps(msg))
        if onlookers:
            s.boxes_by_seq[frame.seq] = onlookers
            if len(s.boxes_by_seq) > 600:
                for k in sorted(s.boxes_by_seq)[:300]:
                    del s.boxes_by_seq[k]
        if s.clip is not None:
            return  # still recording the previous alert's clip
        if not s.gate.on_frame([f.box for f in onlookers], int(time.time() * 1000), s.settings.cooldown_sec * 1000):
            return
        h, w = img.shape[:2]
        log.info("device %s: onlooker alert (%d of %d faces, %s mode)", s.device_id, len(onlookers), len(faces),
                 s.settings.mode)
        await s.ws.send_text(json.dumps({
            "type": "alert", "seq": frame.seq, "ts": frame.ts_ms, "width": w, "height": h,
            "faces": [f.to_json() for f in onlookers],
        }))
        srv = server_settings.load(self.db)
        if not (s.settings.save_immich or srv["keep_events"]):
            return
        if s.settings.media == "video":
            pre = s.buffer.since(frame.ts_ms - s.settings.pre_sec * 1000)
            s.clip = _Clip(frame.ts_ms, frame.ts_ms + s.settings.post_sec * 1000, list(pre), len(onlookers))
            if s.settings.post_sec == 0:
                self._finish_clip(s)
        else:
            photo = annotate(img, onlookers)
            ok, jpg = cv2.imencode(".jpg", photo, [cv2.IMWRITE_JPEG_QUALITY, 92])
            if ok:
                self.events.record(device_id=s.device_id, at=frame.ts_ms / 1000, kind="photo", data=jpg.tobytes(),
                                   onlookers=len(onlookers), mode=s.settings.mode, source="server",
                                   want_immich=s.settings.save_immich)

    def _finish_clip(self, s: DeviceStream) -> None:
        clip, s.clip = s.clip, None
        if not clip or not clip.frames:
            return
        boxes = dict(s.boxes_by_seq)
        cs = s.settings
        self.pool.submit(self._encode_and_record, s.device_id, clip, boxes, cs)

    def _encode_and_record(self, device_id: int, clip: _Clip, boxes: dict[int, list[FaceResult]], cs) -> None:
        try:
            frames = clip_window(clip)
            # Boxes to draw on each frame: the last detection, kept visible between analysed frames.
            drawn, last_boxes, last_box_ts = [], [], -10**12
            for f in frames:
                if f.seq in boxes:
                    last_boxes, last_box_ts = boxes[f.seq], f.ts_ms
                drawn.append(last_boxes if last_boxes and f.ts_ms - last_box_ts < 700 else [])
            previous = None

            def frame(i: int):
                nonlocal previous
                f = frames[i]
                img = decode_frame(f.jpeg, f.rotation, f.mirror)
                if img is None:  # undecodable: repeat the previous frame
                    img = previous if previous is not None else np.zeros((480, 640, 3), np.uint8)
                previous = img
                return annotate(img, drawn[i]) if drawn[i] else img

            if not frames:
                return
            mp4 = encode_mp4(frame, [f.ts_ms for f in frames], self.tmp_dir)
            self.events.record(device_id=device_id, at=clip.alert_ts / 1000, kind="video", data=mp4,
                               onlookers=clip.onlookers, mode=cs.mode, source="server", want_immich=cs.save_immich)
            log.info("device %s: clip of %d frames recorded", device_id, len(frames))
        except Exception:
            log.exception("clip encoding failed for device %s", device_id)

    async def _stats_loop(self, s: DeviceStream) -> None:
        last_log = time.monotonic()
        while True:
            await asyncio.sleep(10)
            if time.monotonic() - last_log >= LOG_INTERVAL_S:
                elapsed, last_log = time.monotonic() - last_log, time.monotonic()
                p, s.perf = s.perf, {"in": 0, "bytes": 0, "analysed": 0, "ms": 0.0, "age": 0.0, "skipped": 0, "size": ""}
                if p["in"]:
                    log.info("device %s perf: in %.1f fps (%.0f KB avg, %.0f KB/s), analysed %.1f fps at %s "
                             "(%.0f ms each), frame age on arrival %.0f ms, arrived while busy %d%%",
                             s.device_id, p["in"] / elapsed, p["bytes"] / p["in"] / 1024, p["bytes"] / elapsed / 1024,
                             p["analysed"] / elapsed, p["size"] or "?", p["ms"] / max(1, p["analysed"]),
                             p["age"] / p["in"], 100 * p["skipped"] // p["in"])
            elapsed = max(1.0, time.time() - s.started)
            try:
                await s.ws.send_text(json.dumps({
                    "type": "stats", "fps_in": round(s.received / elapsed, 1),
                    "fps_analysed": round(s.analysed / elapsed, 1),
                }))
            except Exception:
                return
