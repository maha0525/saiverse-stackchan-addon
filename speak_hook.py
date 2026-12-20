"""Stack-chan Vessel: persona_speak server_hook ハンドラ (v0.5: HTTP POST 経路)。

ペルソナが発話したとき、そのペルソナが Vessel Building に居る (= 物理身体に
降りている) 場合のみ、voice-tts が生成中の音声 stream を stackchan-mcp gateway
の HTTP PCM endpoint (POST /pcm) に chunked transfer encoding で転送する。

v0.4 までは addon が自前で WebSocket gateway を持って device 側に PCM を直送
していたが、v0.5 では stackchan-mcp gateway を本体 MCP client が subprocess
として管理する設計に変わったため、addon は subprocess 越しに HTTP POST で PCM
を渡す形になった。

voice-tts も同じ persona_speak hook を持つので両方が並行起動する:
  - voice-tts: 自前で TTS 合成 → audio_stream に push (= 音源生成)
  - 本 hook: 同じ audio_stream に subscribe (= 音源利用) → HTTP POST で gateway
合成は voice-tts 側で 1 回しか走らない (二重合成にならない)。

連続再生 (Phase 1 FIFO wait + Phase 2 pulse-aware preempt):
    新しい persona_speak が来た時、 同じ vessel に向けて流れている既存 POST
    があれば pulse_id を比較して挙動を切り替える:
      - 同 pulse (= スペル前後の連続発話等) → 旧 POST の完了を **待ってから**
        新 POST 開始 (= 順次再生で 1 つも切らない)
      - 別 pulse (= ユーザー新ターン等の割り込み) → 旧 POST に abort signal
        を立てて短時間 wait → 即新 POST 開始 (= ユーザー操作の即時反映)
      - 片方/両方 pulse_id 不明 → 保守的に FIFO wait に倒す

    register は dict 末尾置換で chain する (= 3 連発の同 pulse でも 1 → 2 → 3
    の順に正しく流れる)。 別 pulse 発火時は abort signal が iterator に
    届くと requests.post の body が終端、 gateway 側 ``tts_lock`` が解放され、
    新 POST が即座に lock を取れる。 v0.4 の ``archive/audio_stream_bridge.py``
    の ``_active_workers`` パターンの再構成。

詳細設計: docs/intent/voice_tts_playback_queue.md (= Phase 1)、
docs/intent/stackchan_vessel.md (SAIVerse 本体側) v0.5 §C-1
"""
import logging
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

# addon_loader の spec_from_file_location 経由ロードでは __package__ が
# 設定されないため相対 import が動かない。同梱モジュールを絶対 import
# するためにパック自身のディレクトリを sys.path に追加する。
_PACK_DIR = str(Path(__file__).parent)
if _PACK_DIR not in sys.path:
    sys.path.insert(0, _PACK_DIR)

from vessel_manager import get_vessel_manager  # noqa: E402

LOGGER = logging.getLogger(__name__)

ADDON_NAME = "saiverse-stackchan-addon"

# voice-tts の PCM サンプルレートの既定値 (GPT-SoVITS の出力の 32 kHz)。
# 実際の値はエンジンごとに違う (OpenAI / ElevenLabs は 24 kHz) ので、
# 発話ごとに voice-tts の get_pcm_stream_info から読む。読めなかったときだけ
# この値を使う。stackchan-mcp gateway は受け取った値から 16 kHz にリサンプルする。
_VOICE_TTS_SAMPLE_RATE = 32000

# gateway への PCM POST の待ち時間 (requests の timeout=(connect, read))。
# requests が使う urllib3 は、接続中だけでなく **body を送っている間も**
# 一つ目の connect の値をソケットの待ち時間に使い、二つ目の read の値は
# 送り終えて返事を待つ段階にだけ効く。gateway は受け取った音を再生の速さ
# (20 ms ごと) でしか読まないので、再生より速く音を作るエンジン (ElevenLabs
# など) では送り出しが詰まり、詰まりが connect の値を超えた瞬間に切れる
# (2026-11-23、connect=5 で 5 秒を超える発話が約 5.0 秒で切れた報告)。
# だから connect にも発話の最大長 (5 分) ぶんを入れる。送り先は SAIVerse が
# 同じ PC で起動した gateway (127.0.0.1) なので、繋がらないときはすぐ断られ、
# 接続を長く待つ場面は無い。今は先に渡す量を _MAX_UNPLAYED_SECONDS に抑えて
# いるので普段は詰まらないが、gateway が別の声を鳴らし終えるのを待つあいだ
# などには詰まりうるので、この値は残す。
_PCM_POST_TIMEOUT = (300, 300)

# gateway に渡してよい「まだ鳴っていない音」の上限 (秒)。渡した音は取り消せず、
# 返事が途中経過から最終回答へ切り替わったときや、別の発話に割り込まれたときに、
# そのぶんだけ古い声が鳴り続ける。残りは voice-tts の Queue に置いておけば、
# 切り替えのときに voice-tts (audio_stream.rewind_pcm_stream) が捨てられる。
# 小さくしすぎると、SAIVerse の処理が混んで送るのが遅れたときに声が途切れる。
_MAX_UNPLAYED_SECONDS = 1.0
# 一度に渡す量 (秒)。一文が丸ごと一つの断片で来るエンジンでは、刻んで渡す。
_SEND_PIECE_SECONDS = 0.1


# ----- vessel 単位 in-flight POST tracking (Phase 1: FIFO wait chain) -----


@dataclass
class _ActivePostState:
    """1 vessel に対して進行中の POST の状態。

    Field の意味:
      - ``message_id``: voice-tts の audio_stream key、 ログ識別用
      - ``pulse_id``: 発話を生んだ pulse 識別子 (Phase 2 の preempt 判定軸)
      - ``abort_requested``: 別 pulse 着信時に新 POST 側が .set() する。
        旧 POST の iterator が検出すると yield を止めて requests.post の
        body を終端させ、 gateway が ``tts_lock`` を解放。 同 pulse FIFO
        では誰も .set() しない (= 旧 POST は自然完了を待つ)
      - ``completed``: thread が finally まで抜けた合図 (= POST が成功 /
        失敗 / 早期 return / abort のいずれでも立つ)、 後続 POST の wait
        解除に使う
    """
    message_id: str
    pulse_id: Optional[str] = None
    abort_requested: threading.Event = field(default_factory=threading.Event)
    completed: threading.Event = field(default_factory=threading.Event)


_active_posts: Dict[str, _ActivePostState] = {}
_active_posts_lock = threading.Lock()


def _register_at_tail(
    vessel_id: str, new_state: _ActivePostState
) -> Optional[_ActivePostState]:
    """新 state を vessel の queue 末尾として register、 直前 state を返す。

    Phase 1 の FIFO chaining: 連発 1 → 2 → 3 はそれぞれ:
      - 1 が register: prev=None
      - 2 が register: prev=1 → 2 は 1.completed を待ってから POST 開始
      - 3 が register: prev=2 → 3 は 2.completed を待ってから POST 開始

    結果として 2 は 1 の後ろ、 3 は 2 の後ろに並び、 順次再生される。
    各 state の completed.set() が次の wait を解除する chain で、 GIL 下の
    register-then-wait の race も無い (register をアトミックにやれば、
    後続から見た 「直前 state」 が確実に 1 つ前になる)。

    旧 state が既に completed している (= POST が高速に終わった) 場合は
    None を返し、 呼び出し側は wait をスキップして即 POST 開始する。
    """
    with _active_posts_lock:
        prev = _active_posts.get(vessel_id)
        if prev is not None and prev.completed.is_set():
            # 既に終わってる残骸。 待つ必要なし。
            prev = None
        _active_posts[vessel_id] = new_state
        if prev is not None:
            LOGGER.debug(
                "stackchan speak_hook: queued behind in-flight POST "
                "vessel_id=%s prev_msg=%s new_msg=%s",
                vessel_id, prev.message_id, new_state.message_id,
            )
    return prev


def _clear_active_post(vessel_id: str, state: _ActivePostState) -> None:
    """POST 完了時に state を切り離す。 既に別の新しい state に置き換わって
    いれば dict には触らず、 ``state.completed`` だけ立てる (= 後続 wait
    が解放される)。"""
    with _active_posts_lock:
        if _active_posts.get(vessel_id) is state:
            _active_posts.pop(vessel_id, None)
    state.completed.set()


def _load_voice_tts_subscribe():
    """voice-tts の audio_stream PCM 経路を遅延 import する。

    voice-tts addon が無効 or 古い版で PCM 経路を持たない環境では、本 hook
    自体は no-op として動作させる (= persona_speak の他 hook を妨げない)。
    """
    try:
        from tools._loaded.speak.audio_stream import (  # type: ignore[import-not-found]
            subscribe_pcm,
            get_pcm_stream_info,
        )
        return subscribe_pcm, get_pcm_stream_info
    except ImportError as exc:
        LOGGER.warning(
            "stackchan speak_hook: voice-tts audio_stream PCM unavailable: %s "
            "(voice-tts addon が無効化されているか、PCM 経路未対応の旧版)",
            exc,
        )
        return None, None


def _load_addon_params() -> dict:
    """addon の AddonConfig (global params) を取得する。"""
    try:
        from saiverse.addon_config import get_params
        return get_params(ADDON_NAME, persona_id=None) or {}
    except Exception as exc:
        LOGGER.warning(
            "stackchan speak_hook: failed to load addon params: %s", exc
        )
        return {}


def _resolve_sample_rate(get_pcm_stream_info, message_id: str, default: int) -> int:
    """この発話の PCM のサンプルレートを voice-tts から読む。

    読めないとき (voice-tts が古く get_pcm_stream_info を持たない、または
    stream の情報がまだ無い) は ``default`` を返す。
    """
    if get_pcm_stream_info is None:
        return default
    try:
        info = get_pcm_stream_info(message_id)
    except Exception as exc:
        LOGGER.warning(
            "stackchan speak_hook[%s]: get_pcm_stream_info failed: %s; "
            "falling back to %d Hz",
            message_id, exc, default,
        )
        return default
    if not info:
        LOGGER.warning(
            "stackchan speak_hook[%s]: PCM stream info unavailable; "
            "falling back to %d Hz",
            message_id, default,
        )
        return default
    sample_rate = int(info[0])
    if sample_rate <= 0:
        return default
    return sample_rate


def _wait_first_chunk(queue, timeout_s: float = 60.0) -> bytes | None:
    """voice-tts subscribe_pcm の最初の chunk を取得する。

    GPT-SoVITS の最初の chunk 生成には GPU で 10〜20 秒程度かかる
    (= 観測例: 1221 文字で 15.94 秒)。speak_hook が subscribe_pcm 直後
    に HTTP POST を開始すると、その 10〜20 秒は chunked transfer の
    chunk が来ない idle 時間になり、device 側で「もう音が来ない」と
    判定されて speaking → listening に勝手に戻ってしまう (= 観測例:
    speaking 遷移から 18 秒で listening、結果として発話の冒頭だけ届い
    て後は沈黙、というユーザー観察)。

    そこで POST を始める前に最初の chunk が来るのを待つ。最初の chunk
    が来てから POST を開始すれば、以降は voice-tts が PCM を実時間で
    連続生成するので chunked transfer の idle 時間は短く済む (= フレー
    ム間隔 = ms オーダー)。

    ``None`` を返す場合: voice-tts が音を 1 つも流さず close した、
    または queue idle が ``timeout_s`` を超えた。どちらも発話を諦める。
    """
    from queue import Empty

    try:
        first = queue.get(timeout=timeout_s)
    except Empty:
        LOGGER.warning(
            "stackchan speak_hook: first chunk timeout (%.1fs), abort", timeout_s
        )
        return None
    if first is None:
        LOGGER.debug(
            "stackchan speak_hook: voice-tts closed before first chunk, abort"
        )
        return None
    if not first:
        # 空 chunk は通常起きないが、来たら次の chunk を待たずに諦める。
        # voice-tts 側のバグの可能性があるので WARNING で残す。
        LOGGER.warning(
            "stackchan speak_hook: empty first chunk received, abort"
        )
        return None
    return first


class _SendPacer:
    """gateway に渡した音が鳴り終わる時刻を見積もり、先に渡しすぎないようにする。

    gateway は音を再生の速さで機体へ送り、音が途絶えたら次の音が来た時点から
    時刻を数え直す (stackchan-mcp の send_pcm_stream)。ここでも同じ数え方をする。
    だから、文と文の間に無音が空いても、その後でまとめて送ることはない。
    """

    def __init__(self, sample_rate: int) -> None:
        self._bytes_per_second = sample_rate * 2  # 16-bit mono
        self.piece_bytes = max(2, int(sample_rate * _SEND_PIECE_SECONDS) * 2)
        self._played_out_at = time.monotonic()

    def wait_for_room(self, abort_event: threading.Event) -> None:
        """次の一片を渡しても上限を超えなくなるまで待つ。abort されたらすぐ戻る。"""
        unplayed = self._played_out_at - time.monotonic()
        wait = unplayed + _SEND_PIECE_SECONDS - _MAX_UNPLAYED_SECONDS
        if wait > 0:
            abort_event.wait(wait)

    def sent(self, size: int) -> None:
        self._played_out_at = (
            max(self._played_out_at, time.monotonic()) + size / self._bytes_per_second
        )


def _pcm_iterator_after_first(
    first_chunk: bytes,
    queue,
    message_id: str = "?",
    abort_event: Optional[threading.Event] = None,
    sample_rate: int = _VOICE_TTS_SAMPLE_RATE,
) -> Iterator[bytes]:
    """``_wait_first_chunk`` で先取りした最初の chunk + 続きの queue
    を結合した sync iterator を返す。

    POST 開始時点で確実に最初の chunk が yield されるので chunked
    transfer の最初の data 送信までの idle が短く済む。

    以降は、まだ鳴っていない音が ``_MAX_UNPLAYED_SECONDS`` に収まるように
    渡す。空きができるのを待ってから queue を取りに行くので、渡せない音は
    queue に残り、切り替えのときに voice-tts が捨てられる。voice-tts は音を
    ``_SEND_PIECE_SECONDS`` と同じくらいに刻んで queue に入れる。刻まない古い
    voice-tts のときは、受け取った大きな chunk をここで刻んで渡す。

    観測用ログ (Phase 1' 残課題「発話末尾切れ」検証用): voice-tts の
    投入 pace が realtime かどうか、iterator が None sentinel まで
    確実に最後まで yield しているか、POST body 終了 (= return) から
    server response 返却までの遅延を測るための時刻情報を残す。
    """
    from queue import Empty

    if abort_event is None:
        abort_event = threading.Event()
    pacer = _SendPacer(sample_rate)
    start_t = time.monotonic()
    total_bytes = 0
    chunk_count = 0
    chunk: Optional[bytes] = first_chunk
    # abort signal を頻繁にチェックするため queue.get は 1 秒ずつポーリング
    # する。 連続 idle が _MAX_IDLE_SECONDS を超えたら voice-tts 側が死んだ
    # と判断して諦める (= 旧来の 120s 1 発 wait と同じ実効動作)。
    _MAX_IDLE_SECONDS = 120.0
    idle_seconds = 0.0
    while True:
        # 受け取った chunk を刻んで渡す。
        while chunk:
            pacer.wait_for_room(abort_event)
            if abort_event.is_set():
                break
            piece, chunk = chunk[:pacer.piece_bytes], chunk[pacer.piece_bytes:]
            chunk_count += 1
            total_bytes += len(piece)
            # 連続 chunk のログは uniform 間隔で間引く (= 多すぎ防止)。
            if chunk_count <= 3 or (chunk_count % 20 == 0):
                LOGGER.debug(
                    "stackchan speak_hook[%s]: iter yield #%d t=+%.2fs bytes=%d cum=%d",
                    message_id, chunk_count, time.monotonic() - start_t,
                    len(piece), total_bytes,
                )
            pacer.sent(len(piece))
            yield piece
        # 次の一片を渡せるようになってから queue を取りに行く。
        pacer.wait_for_room(abort_event)
        if abort_event.is_set():
            # 後発の persona_speak が来て preempt された。 ここで return すると
            # requests.post の body が終端、 gateway が tts_lock を解放する。
            LOGGER.info(
                "stackchan speak_hook[%s]: aborted at t=+%.2fs chunks=%d "
                "cum=%d (preempted by newer persona_speak)",
                message_id, time.monotonic() - start_t, chunk_count, total_bytes,
            )
            return
        try:
            chunk = queue.get(timeout=1.0)
            idle_seconds = 0.0
        except Empty:
            idle_seconds += 1.0
            if idle_seconds >= _MAX_IDLE_SECONDS:
                LOGGER.warning(
                    "stackchan speak_hook[%s]: PCM queue idle timeout at "
                    "t=+%.2fs cum=%d, abort",
                    message_id, time.monotonic() - start_t, total_bytes,
                )
                return
            continue
        if chunk is None:
            # voice-tts 側で close_pcm_stream が呼ばれた = 発話終了
            LOGGER.debug(
                "stackchan speak_hook[%s]: None sentinel received at t=+%.2fs "
                "chunks=%d cum=%d (= POST body end)",
                message_id, time.monotonic() - start_t, chunk_count, total_bytes,
            )
            return


def _post_pcm_in_background(
    message_id: str,
    pcm_token: str,
    pcm_url: str,
    sample_rate: int,
    vessel_id: str,
    state: _ActivePostState,
    prev_state: Optional[_ActivePostState],
) -> None:
    """別スレッドで HTTP POST を実行 (= server_hook を block しない)。

    Phase 2 (pulse-aware): ``prev_state`` がある場合、 pulse_id を比較して
    挙動を切り替える:
      - 同 pulse (or 片方/両方 unknown) → FIFO wait (= 600s 上限で旧完了
        を待つ。 timeout は 5 分発話 + 余裕の安全弁)
      - 別 pulse → 旧 state に abort signal を立てて短時間 (= 5s) wait し、
        旧 POST の解放を待ってから新 POST 開始 (= ユーザー新ターン即時反映)

    voice-tts の subscribe_pcm は subscribe-before-open 対応なので、まだ
    voice-tts 側で open_pcm_stream が呼ばれてなくても Queue が確保される。
    開始タイミングは voice-tts と speak_hook の並行起動で前後する可能性が
    あるが、subscribe_pcm の Queue で吸収される。

    重要: 最初の chunk が来るまで HTTP POST 自体を開始しない。voice-tts
    の最初の chunk 生成は GPT-SoVITS で 10〜20 秒かかるので、POST を先
    に開けてしまうと chunked transfer の冒頭で「データが来ない」期間が
    長くなり、device 側が「もう音が来ない」と判定して speaking から
    listening に戻ってしまう (詳細は ``_wait_first_chunk`` の docstring
    参照)。

    ``state.abort_requested`` が立った場合 (= 自分が更に新しい pulse に
    preempt された場合)、 first chunk 待ち中なら諦めて return、 既に POST
    中なら iterator が止まって body 終端する。

    関数末尾の finally で必ず ``_clear_active_post`` を呼ぶので
    ``state.completed`` は確実に立つ (= 次の persona_speak が待ち合わせ
    から抜けられる)。
    """
    import time as _time

    try:
        if prev_state is not None:
            _is_cross_pulse = (
                state.pulse_id is not None
                and prev_state.pulse_id is not None
                and state.pulse_id != prev_state.pulse_id
            )
            if _is_cross_pulse:
                # Phase 2 別 pulse preempt: 旧 POST に abort 立てて短時間 wait。
                # iterator が abort を見れば即 return → finally で completed
                # が立つので、 通常は 5s 以内に完了する。 timeout したら警告
                # だけ残して新 POST に進む (= gateway lock が残ってる可能性
                # があるが、 ユーザー応答性を優先する)。
                prev_state.abort_requested.set()
                _PREEMPT_WAIT_TIMEOUT = 5.0
                wait_start = _time.monotonic()
                LOGGER.info(
                    "stackchan speak_hook[%s]: preempting prev pulse=%s "
                    "(new pulse=%s) vessel_id=%s prev_msg=%s",
                    message_id, prev_state.pulse_id, state.pulse_id,
                    vessel_id, prev_state.message_id,
                )
                if not prev_state.completed.wait(timeout=_PREEMPT_WAIT_TIMEOUT):
                    LOGGER.warning(
                        "stackchan speak_hook[%s]: prev POST did not abort "
                        "within %.1fs vessel_id=%s prev_msg=%s — proceeding "
                        "(gateway lock may still be held)",
                        message_id, _PREEMPT_WAIT_TIMEOUT, vessel_id,
                        prev_state.message_id,
                    )
                else:
                    LOGGER.debug(
                        "stackchan speak_hook[%s]: prev POST aborted after "
                        "%.2fs wait, starting our turn",
                        message_id, _time.monotonic() - wait_start,
                    )
            else:
                # Phase 1 同 pulse FIFO wait: 旧 POST の自然完了を待つ。
                _PREV_WAIT_TIMEOUT = 600.0  # 10 分: 5 分発話 + 余裕
                wait_start = _time.monotonic()
                if not prev_state.completed.wait(timeout=_PREV_WAIT_TIMEOUT):
                    LOGGER.warning(
                        "stackchan speak_hook[%s]: prev POST did not complete "
                        "within %.0fs vessel_id=%s prev_msg=%s — proceeding "
                        "anyway (gateway lock may still be held)",
                        message_id, _PREV_WAIT_TIMEOUT, vessel_id,
                        prev_state.message_id,
                    )
                else:
                    LOGGER.debug(
                        "stackchan speak_hook[%s]: prev POST completed after "
                        "%.2fs wait, starting our turn",
                        message_id, _time.monotonic() - wait_start,
                    )

        subscribe_pcm, get_pcm_stream_info = _load_voice_tts_subscribe()
        if subscribe_pcm is None:
            return

        queue = subscribe_pcm(message_id)
        if queue is None:
            LOGGER.warning(
                "stackchan speak_hook: subscribe_pcm returned None msg_id=%s",
                message_id,
            )
            return

        # abort_requested が立っていれば first chunk すら待たず諦める。
        # Phase 1 では発火しない (Phase 2 で別 pulse preempt 時に発火)。
        if state.abort_requested.is_set():
            LOGGER.info(
                "stackchan speak_hook[%s]: aborted before first chunk wait",
                message_id,
            )
            return

        # voice-tts が最初の chunk を生成し終えるまで block して待つ。GPU 計算
        # 時間で 10〜20 秒程度かかる。この間 HTTP POST は開かない。
        first_chunk = _wait_first_chunk(queue)
        if first_chunk is None:
            return
        if state.abort_requested.is_set():
            # 最初の chunk 取得中に preempt された (= まれ)。
            LOGGER.info(
                "stackchan speak_hook[%s]: aborted after first chunk wait",
                message_id,
            )
            return

        # 最初の chunk が届いた時点で voice-tts は open_pcm_stream 済みなので、
        # この発話の実際のサンプルレートが読める。既定値のまま送ると、
        # 24 kHz のエンジンの音が 32/24 倍の速さと高さで再生されてしまう。
        sample_rate = _resolve_sample_rate(
            get_pcm_stream_info, message_id, sample_rate
        )

        # requests は標準ライブラリじゃないが、SAIVerse 本体で広く使われて
        # いるので addon でも利用可能と仮定する。Phase 1' 着手前に確認済み。
        try:
            import requests
        except ImportError:
            LOGGER.error(
                "stackchan speak_hook: 'requests' library not installed, "
                "cannot POST PCM to gateway"
            )
            return

        headers = {
            "Content-Type": "application/octet-stream",
            "X-Sample-Rate": str(sample_rate),
            "X-Channels": "1",
            "X-Message-Id": message_id,
        }
        if pcm_token:
            headers["Authorization"] = f"Bearer {pcm_token}"

        post_start = _time.monotonic()
        LOGGER.debug(
            "stackchan speak_hook[%s]: POST start (= first chunk arrived, "
            "starting requests.post)",
            message_id,
        )
        try:
            # chunked transfer encoding は requests が iterator を data= に
            # 渡されると自動的に有効化する。Transfer-Encoding: chunked が
            # 自動付与され、Content-Length は省略される。
            # 最初の chunk は _wait_first_chunk で取得済みなので、ここに渡す
            # iterator は最初の chunk + 残りを yield する形にする。
            resp = requests.post(
                pcm_url,
                data=_pcm_iterator_after_first(
                    first_chunk, queue, message_id,
                    abort_event=state.abort_requested,
                    sample_rate=sample_rate,
                ),
                headers=headers,
                # 送信中にも connect の値が効く。理由は _PCM_POST_TIMEOUT の説明。
                timeout=_PCM_POST_TIMEOUT,
            )
            LOGGER.debug(
                "stackchan speak_hook[%s]: POST returned status=%d after %.2fs",
                message_id, resp.status_code,
                _time.monotonic() - post_start,
            )
            if resp.status_code == 200:
                LOGGER.info(
                    "stackchan speak_hook: PCM POST done vessel_id=%s "
                    "msg_id=%s result=%s",
                    vessel_id, message_id, resp.text[:200],
                )
            else:
                LOGGER.warning(
                    "stackchan speak_hook: PCM POST failed vessel_id=%s "
                    "msg_id=%s status=%d body=%s",
                    vessel_id, message_id, resp.status_code,
                    resp.text[:500],
                )
        except requests.RequestException as exc:
            LOGGER.warning(
                "stackchan speak_hook[%s]: PCM POST request error after "
                "%.2fs vessel_id=%s: %s",
                message_id, _time.monotonic() - post_start, vessel_id, exc,
            )
        except Exception:
            LOGGER.exception(
                "stackchan speak_hook: unexpected error vessel_id=%s "
                "msg_id=%s",
                vessel_id, message_id,
            )
    finally:
        # POST が成功 / 失敗 / 早期 return のいずれでも、 必ず
        # state.completed を立てて次の persona_speak の待ち合わせを
        # 解放する。 これがないと preempt の待ち side が永遠に block する。
        _clear_active_post(vessel_id, state)


def on_persona_speak(
    persona_id: str,
    building_id: str,
    message_id: str,
    **_kwargs: Any,
) -> None:
    """ペルソナ発話イベント。Vessel device が紐付けされていれば PCM 転送を起動。

    Args:
        persona_id: 発話したペルソナの ID
        building_id: 発話が行われた Building の ID
        message_id: 発話メッセージの ID (voice-tts の audio_stream key)
        **_kwargs: text_raw / text_for_voice / pulse_id / source / metadata 等。
            本ハンドラでは使用しないが、本体側 payload が増えても壊れないよう受ける。

    Pipeline Streaming (= LLM streaming 中の文区切り sub-speak) を考慮した
    sub_seq 制御:

    SAIVerse 本体は 1 発話を文区切りごとに分割して persona_speak hook を
    連発する (= sub_seq=1, 2, 3, ..., N + is_final=True)。 本 hook はそれ
    ぞれの発火で HTTP POST を新規発行してしまうと、 voice-tts の
    ``subscribe_pcm`` が 「既存 frames を全部 queue に dump する」 仕様 と
    あいまって、 同じ初期音声が複数の POST から並行送信される (= device
    側で同じ箇所がループ再生される / Connection aborted が連発する) 現象
    が出る。 観測例: 284 sub-speak → 同じ初期 35840 bytes chunk を 284 個
    の POST が独立に yield。

    対策として 「同 msg_id では sub_seq=1 のみ POST を発行」 する。 voice-tts
    の audio_stream registry は同 msg_id 内で 1 subscriber に対して全 sub-text
    の合成音声を順次 broadcast するので、 sub_seq=1 で開始した 1 POST 内に
    後続の sub-text の音声もそのまま流れる (= 連結合成)。 sub_seq>=2 と
    is_final=True での POST は不要。

    ``sub_seq is None`` (= 旧 emit_speak 経路、 1 message=1 job 互換) は
    sub_seq=1 と同じく POST を発行する。
    """
    if not persona_id or not message_id or not building_id:
        return

    sub_seq = _kwargs.get("sub_seq")
    is_final = _kwargs.get("is_final", True)
    if isinstance(sub_seq, int) and sub_seq >= 2:
        LOGGER.debug(
            "stackchan speak_hook: skipping sub_seq=%d is_final=%s msg=%s "
            "(= already POSTing since sub_seq=1; voice-tts audio_stream "
            "delivers later chunks to the existing subscriber)",
            sub_seq, is_final, message_id,
        )
        return

    vm = get_vessel_manager()
    vessel = vm.get_vessel_for_persona(persona_id, building_id)
    if vessel is None:
        LOGGER.debug(
            "stackchan speak_hook: no vessel bound to persona=%s building=%s, skip",
            persona_id, building_id,
        )
        return

    params = _load_addon_params()
    pcm_token = str(params.get("pcm_token") or "")
    # 複数機体 (intent K-7): vessel ごとに別ポートの gateway なので
    # vessel.capture_port へ POST する。ポート未設定の旧データは単一
    # gateway_capture_port にフォールバック。
    capture_port = str(
        vessel.capture_port
        or params.get("gateway_capture_port")
        or "8766"
    )
    # gateway は SAIVerse プロセスと同じホストの subprocess なので 127.0.0.1
    # で到達できる。VISION_HOST (LAN IP) は device → gateway 用で、本 hook
    # の SAIVerse → gateway は loopback で十分。
    pcm_url = f"http://127.0.0.1:{capture_port}/pcm"

    pulse_id = _kwargs.get("pulse_id")
    LOGGER.info(
        "stackchan speak_hook: forwarding audio to vessel_id=%s persona=%s "
        "msg=%s pulse=%s",
        vessel.vessel_id, persona_id, message_id, pulse_id,
    )

    # Phase 1 (FIFO wait): 自分を queue 末尾として register し、 直前 state
    # を取得。 直前 wait + POST 本体は別スレッドで実行する (= server_hook
    # の dispatch を妨げない)。 register をアトミックに行うことで、 同時
    # 発火した 2 連発でも 「2 個目から見た直前 = 1 個目」 が確実に決まる
    # (= chain が壊れない)。
    state = _ActivePostState(message_id=message_id, pulse_id=pulse_id)
    prev_state = _register_at_tail(vessel.vessel_id, state)

    thread = threading.Thread(
        target=_post_pcm_in_background,
        args=(
            message_id,
            pcm_token,
            pcm_url,
            _VOICE_TTS_SAMPLE_RATE,
            vessel.vessel_id,
            state,
            prev_state,
        ),
        daemon=True,
        name=f"stackchan-pcm-{message_id[:8]}",
    )
    thread.start()
