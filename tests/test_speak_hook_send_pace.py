"""gateway へ先に渡す声の量を抑えること (speak_hook の送信処理) のテスト。

gateway は音を再生の速さで機体へ送るので、先に渡した音は途中で溜まり、
取り消せない。返事が途中経過から最終回答へ切り替わったとき、渡し済みの
途中経過の声が数秒から十数秒鳴り続けていた (2026-12-13)。まだ鳴っていない
音が上限を超えないこと、渡せない音が voice-tts の Queue に残って捨てられる
こと、無音の後にまとめて送らないことを確かめる。
"""
import importlib.util
import queue
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

_ADDON_DIR = Path(__file__).resolve().parents[1]
if str(_ADDON_DIR) not in sys.path:
    sys.path.insert(0, str(_ADDON_DIR))

_RATE = 24000
_BYTES_PER_SECOND = _RATE * 2


def _load_speak_hook():
    name = "speak_hook"
    if name in sys.modules:
        del sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _ADDON_DIR / "speak_hook.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Clock:
    """待つと進む時計。speak_hook の time の代わりに置く。"""

    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now


class _AbortEvent:
    def __init__(self, clock):
        self._clock = clock
        self.abort_at = None

    def is_set(self):
        return self.abort_at is not None and self._clock.now >= self.abort_at

    def wait(self, timeout):
        target = self._clock.now + timeout
        if self.abort_at is not None:
            target = min(target, max(self.abort_at, self._clock.now))
        self._clock.now = target
        return self.is_set()


class _VoiceQueue:
    """決めた時刻になると声が入る Queue の代役。待つと時計が進む。"""

    def __init__(self, clock, arrivals=()):
        self._clock = clock
        self._arrivals = list(arrivals)  # (届く時刻, 断片) の、時刻順

    def put(self, chunk):
        self._arrivals.append((self._clock.now, chunk))

    def drop_all(self):
        """voice-tts の rewind_pcm_stream と同じく、まだ渡していない声を捨てる。"""
        self._arrivals.clear()

    def get(self, timeout):
        deadline = self._clock.now + timeout
        if not self._arrivals or self._arrivals[0][0] > deadline:
            self._clock.now = deadline
            raise queue.Empty
        at, chunk = self._arrivals.pop(0)
        self._clock.now = max(self._clock.now, at)
        return chunk


@pytest.fixture
def hook(monkeypatch):
    module = _load_speak_hook()
    clock = _Clock()
    monkeypatch.setattr(module, "time", clock)
    module.test_clock = clock
    return module


def _voice(seconds, mark=1):
    return bytes([mark, 0]) * int(_RATE * seconds)


def _sent(hook, first, voice_queue, abort=None):
    """送った (時刻, 断片) を順に返す。"""
    for piece in hook._pcm_iterator_after_first(
        first, voice_queue, "msg", abort_event=abort or _AbortEvent(hook.test_clock),
        sample_rate=_RATE,
    ):
        yield hook.test_clock.now, piece


def _unplayed_after_each(sent):
    """gateway と同じ数え方で、送るたびに「まだ鳴っていない音」の秒数を出す。"""
    played_out_at = 0.0
    out = []
    for now, piece in sent:
        played_out_at = max(played_out_at, now) + len(piece) / _BYTES_PER_SECOND
        out.append(played_out_at - now)
    return out


@pytest.mark.parametrize("chunk_seconds", [0.02, 0.1, 6.0])
def test_unplayed_audio_stays_under_the_limit(hook, chunk_seconds):
    """小さな断片でも一文まるごとの断片でも、上限を超えず、欠けず、途切れない。"""
    chunks = [_voice(chunk_seconds, mark=i % 200 + 1) for i in range(int(12 / chunk_seconds))]
    q = _VoiceQueue(hook.test_clock)
    for chunk in chunks[1:] + [None]:
        q.put(chunk)
    sent = list(_sent(hook, chunks[0], q))
    assert b"".join(piece for _, piece in sent) == b"".join(chunks)
    unplayed = _unplayed_after_each(sent)
    assert max(unplayed) <= hook._MAX_UNPLAYED_SECONDS + 1e-6
    # 上限まで溜まった後は、次を送る時点で必ず音が残っている (途切れない)
    steady = unplayed[unplayed.index(max(unplayed)):-1]
    assert min(steady) > hook._MAX_UNPLAYED_SECONDS / 2


def test_voice_not_sent_yet_can_still_be_dropped(hook):
    """切り替えのときに Queue を空にすると、古い声は上限ぶんしか鳴らない。"""
    q = _VoiceQueue(hook.test_clock)
    for _ in range(100):
        q.put(_voice(0.1, mark=1))
    start = hook.test_clock.now
    before, after = [], []
    for now, piece in _sent(hook, _voice(0.1, mark=1), q):
        if after or before and before[-1][0] - start >= 3.0:
            after.append((now, piece))
            continue
        before.append((now, piece))
        if now - start >= 3.0:
            q.drop_all()
            q.put(_voice(0.1, mark=2))
            q.put(None)
    assert _unplayed_after_each(before)[-1] <= hook._MAX_UNPLAYED_SECONDS + 1e-6
    assert b"".join(p for _, p in after) == _voice(0.1, mark=2)


def test_silence_between_sentences_does_not_cause_a_burst(hook):
    """文と文の間に無音が空いても、その後でまとめて送らない。"""
    start = hook.test_clock.now
    q = _VoiceQueue(hook.test_clock, [
        (start + 10.0, _voice(6.0, mark=2)), (start + 10.0, None),
    ])
    sent = list(_sent(hook, _voice(1.0, mark=1), q))
    after_silence = [(t, p) for t, p in sent if p[0] == 2]
    assert after_silence[0][0] == pytest.approx(start + 10.0)
    assert max(_unplayed_after_each(after_silence)) <= hook._MAX_UNPLAYED_SECONDS + 1e-6


@pytest.mark.parametrize("abort_after", [0.0, 2.0])
def test_interruption_is_noticed_while_waiting_to_send(hook, abort_after):
    """別の発話に割り込まれたら、大きな断片の途中でも送るのをやめる。"""
    clock = hook.test_clock
    abort = _AbortEvent(clock)
    start = clock.now
    abort.abort_at = start + abort_after
    sent = list(_sent(hook, _voice(60.0), _VoiceQueue(clock), abort))
    assert clock.now == pytest.approx(start + abort_after)
    seconds = sum(len(p) for _, p in sent) / _BYTES_PER_SECOND
    if abort_after == 0.0:
        assert seconds == 0.0
    else:
        assert seconds <= abort_after + hook._MAX_UNPLAYED_SECONDS


def test_post_reaches_the_gateway_no_faster_than_the_limit(monkeypatch):
    """本物の requests とソケットで、いくらでも読む相手にも先に渡しすぎない。"""
    hook = _load_speak_hook()
    q: "queue.Queue" = queue.Queue()
    q.put(_voice(2.5))
    q.put(None)
    monkeypatch.setattr(
        hook, "_load_voice_tts_subscribe", lambda: (lambda _m: q, lambda _m: (_RATE, 1)),
    )
    srv = socket.create_server(("127.0.0.1", 0))
    received = []

    def serve():
        conn, _ = srv.accept()
        with conn:
            conn.settimeout(10)
            tail = b""
            while not tail.endswith(b"0\r\n\r\n"):
                data = conn.recv(1 << 20)
                if not data:
                    return
                received.append((time.monotonic(), len(data)))
                tail = (tail + data)[-16:]
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    server = threading.Thread(target=serve, daemon=True)
    server.start()
    state = hook._ActivePostState(message_id="msg", pulse_id="p")
    hook._post_pcm_in_background(
        "msg", "", f"http://127.0.0.1:{srv.getsockname()[1]}/pcm", _RATE, "v", state, None,
    )
    server.join(timeout=10)
    srv.close()
    start = received[0][0]
    total = 0
    for at, size in received:
        total += size
        # 0.1 秒ぶんは HTTP のヘッダと chunk の区切りの余り
        assert total / _BYTES_PER_SECOND - (at - start) <= hook._MAX_UNPLAYED_SECONDS + 0.1
    assert total >= len(_voice(2.5))
