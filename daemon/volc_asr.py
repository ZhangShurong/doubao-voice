"""豆包流式语音识别（SeedASR 2.0）WebSocket 客户端。

帧格式（4 字节头 + 可选序号 + 4 字节长度 + gzip(JSON/PCM)）::

    byte0 = (protocol_version << 4) | header_size   -> 0x11
    byte1 = (message_type   << 4) | flags
    byte2 = (serialization  << 4) | compression     -> 0x11 (JSON + GZIP)
    byte3 = 0x00

文档: https://docs.volcengine.com/docs/doubao-voice/bidirectional-streaming-automatic-speech-recognition-websocket
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import re
import uuid
from difflib import SequenceMatcher
from typing import Callable

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

PROTOCOL_VERSION = 0b0001

FULL_CLIENT_REQUEST = 0b0001
AUDIO_ONLY_REQUEST = 0b0010
FULL_SERVER_RESPONSE = 0b1001
SERVER_ACK = 0b1011
SERVER_ERROR_RESPONSE = 0b1111

POS_SEQUENCE = 0b0001
NEG_WITH_SEQUENCE = 0b0011

JSON_SER = 0b0001
GZIP = 0b0001

DEFAULT_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
DEFAULT_RESOURCE = "volc.seedasr.sauc.duration"

log = logging.getLogger("voxd.asr")

MAX_HOTWORDS = 50
MAX_HOTWORD_CHARS = 240
MAX_DIALOG_TEXTS = 4
MAX_DIALOG_CHARS = 240

# 服务端偶尔会把 PM 这种短缩写按 pm / Pm / PM 反复修正。
# 三个以上连续重复时只保留最后一次，避免预编辑里刷出一串。
_SHORT_REPEAT = re.compile(
    r"(?<![A-Za-z])([A-Za-z]{1,4})((?:[。，、；：,.!? ]+\1){2,})(?![A-Za-z])",
    re.IGNORECASE,
)


def _header(msg_type: int, flags: int) -> bytes:
    return bytes(
        [
            (PROTOCOL_VERSION << 4) | 1,
            (msg_type << 4) | flags,
            (JSON_SER << 4) | GZIP,
            0,
        ]
    )


def _frame(msg_type: int, flags: int, seq: int, payload: bytes) -> bytes:
    return b"".join(
        [
            _header(msg_type, flags),
            seq.to_bytes(4, "big", signed=True),
            len(payload).to_bytes(4, "big"),
            payload,
        ]
    )


def build_corpus_context(
    hotwords: list[str] | None,
    recent: list[str] | None = None,
) -> str | None:
    """构造 request.corpus.context 的 JSON 字符串。

    双向流式接口把热词直传和对话上下文放在同一个 context 字符串里，
    热词上限约 100 tokens，服务端会从前往后截断，所以这里也先做保守裁剪。
    """
    payload: dict = {}
    if hotwords:
        selected: list[dict[str, str]] = []
        total_chars = 0
        for item in hotwords:
            word = (item or "").strip()
            if not word:
                continue
            if len(selected) >= MAX_HOTWORDS or total_chars + len(word) > MAX_HOTWORD_CHARS:
                break
            selected.append({"word": word})
            total_chars += len(word)
        if selected:
            payload["hotwords"] = selected
    if recent:
        texts: list[dict[str, str]] = []
        for item in recent:
            text = " ".join((item or "").split())
            if not text:
                continue
            texts.append({"text": text[:MAX_DIALOG_CHARS]})
            if len(texts) >= MAX_DIALOG_TEXTS:
                break
        if texts:
            # 接口约定最新一轮排在最前面
            texts.reverse()
            payload["context_type"] = "dialog_ctx"
            payload["context_data"] = texts
    if not payload:
        return None
    return json.dumps(payload, ensure_ascii=False)


def parse_response(data: bytes) -> dict:
    """把服务端二进制帧拆成 dict。"""
    header_size = data[0] & 0x0F
    msg_type = data[1] >> 4
    flags = data[1] & 0x0F
    serialization = data[2] >> 4
    compression = data[2] & 0x0F
    payload = data[header_size * 4:]

    out: dict = {"type": msg_type}

    if flags & 0x01:
        out["seq"] = int.from_bytes(payload[:4], "big", signed=True)
        payload = payload[4:]
    if flags & 0x02:
        out["last"] = True

    if msg_type == FULL_SERVER_RESPONSE:
        payload = payload[4:]
    elif msg_type == SERVER_ACK:
        payload = payload[8:]
    elif msg_type == SERVER_ERROR_RESPONSE:
        out["code"] = int.from_bytes(payload[:4], "big", signed=False)
        payload = payload[8:]

    if payload:
        if compression == GZIP:
            payload = gzip.decompress(payload)
        if serialization == JSON_SER:
            out["msg"] = json.loads(payload.decode("utf-8"))
        else:
            out["raw"] = payload

    return out


class VolcStreamingASR:
    """一次推挽式识别会话：open -> send_audio* -> finish。"""

    def __init__(
        self,
        api_key: str,
        *,
        resource_id: str = DEFAULT_RESOURCE,
        url: str = DEFAULT_URL,
        rate: int = 16000,
        on_partial: Callable[[str], None] | None = None,
        end_window_ms: int = 500,
        enable_punc: bool = True,
        enable_itn: bool = True,
        enable_nonstream: bool = False,
        hotwords: list[str] | None = None,
        recent: list[str] | None = None,
    ) -> None:
        self._api_key = api_key
        self._resource_id = resource_id
        self._url = url
        self._rate = rate
        self._on_partial = on_partial
        self._end_window_ms = end_window_ms
        self._enable_punc = enable_punc
        self._enable_itn = enable_itn
        self._enable_nonstream = enable_nonstream
        self._hotwords = hotwords
        self._recent = recent

        self._ws = None
        self._seq = 1
        self._text = ""
        self._final = asyncio.Event()
        self._recv_task: asyncio.Task | None = None
        self._error: str | None = None
        # 服务端返回的 text/utterances 只是"当前这句话"的窗口，且 start_time
        # 每条 utterance 都从 0 开始、definite 一直是 false。只能靠文本前缀
        # 变化自己判断句子边界，把已说完的部分累积起来。
        self._committed = ""
        self._current = ""

    @property
    def text(self) -> str:
        return self._text

    @property
    def error(self) -> str | None:
        return self._error

    async def open(self) -> None:
        connect_id = str(uuid.uuid4())
        headers = {
            "X-Api-Key": self._api_key,
            "X-Api-Resource-Id": self._resource_id,
            "X-Api-Connect-Id": connect_id,
            "X-Api-Request-Id": str(uuid.uuid4()),
        }
        self._ws = await connect(
            self._url,
            additional_headers=headers,
            open_timeout=10,
            close_timeout=2,
            max_size=None,
        )

        request = {
            "user": {"uid": "doubao-voice"},
            "audio": {
                "format": "pcm",
                "rate": self._rate,
                "bits": 16,
                "channels": 1,
                "codec": "raw",
            },
            "request": {
                "model_name": "bigmodel",
                "enable_nonstream": self._enable_nonstream,
                "enable_itn": self._enable_itn,
                "enable_punc": self._enable_punc,
                "enable_ddc": False,
                "show_utterance": True,
                "result_type": "single",
                "end_window_size": self._end_window_ms,
            },
        }
        context = build_corpus_context(self._hotwords, self._recent)
        if context:
            request["request"]["corpus"] = {"context": context}
        self._committed = ""
        self._current = ""
        payload = gzip.compress(json.dumps(request).encode())
        await self._ws.send(_frame(FULL_CLIENT_REQUEST, POS_SEQUENCE, 1, payload))
        self._recv_task = asyncio.create_task(self._recv_loop())

    async def send_audio(self, pcm: bytes) -> None:
        if self._ws is None or self._final.is_set():
            return
        self._seq += 1
        try:
            await self._ws.send(
                _frame(AUDIO_ONLY_REQUEST, POS_SEQUENCE, self._seq, gzip.compress(pcm))
            )
        except ConnectionClosed:
            self._final.set()

    async def finish(self, timeout: float = 2.0) -> str:
        """发送尾包，等服务端定稿，返回最终文本。"""
        if self._ws is not None and not self._final.is_set():
            self._seq += 1
            try:
                await self._ws.send(
                    _frame(AUDIO_ONLY_REQUEST, NEG_WITH_SEQUENCE, -self._seq, gzip.compress(b""))
                )
            except ConnectionClosed:
                pass
        try:
            await asyncio.wait_for(self._final.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        return self._text

    async def close(self) -> None:
        if self._recv_task is not None:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

    @staticmethod
    def _norm(text: str) -> str:
        """比较用：忽略大小写和首尾标点（含英文句点等所有非单词字符）。"""
        cleaned = re.sub(r"[\W_]+$", "", text.casefold().strip())
        return re.sub(r"^[\W_]+", "", cleaned)

    @classmethod
    def _same_utterance(cls, previous: str, current: str) -> bool:
        """判断新窗口是不是同一句话的又一次识别。

        服务端每 200ms 推一次"当前这句话"，语音一停顿它就把窗口清空重来，
        同一个句子会被切成多个窗口。这里用相似度合并，避免把同一句
        重复拼进去。真正换句时相似度会掉到 0.1 以下。
        """
        prev = cls._norm(previous)
        cur = cls._norm(current)
        if not prev or not cur:
            return True
        if prev.startswith(cur) or cur.startswith(prev):
            return True
        prefix = 0
        for left, right in zip(prev, cur):
            if left != right:
                break
            prefix += 1
        # 同一句话被停顿切开的窗口，开头一定高度重合
        if prefix >= 6:
            return True
        # 开头就分岔的，多半是另起一句；只有几乎一字不差时才合并
        return SequenceMatcher(None, prev, cur).ratio() >= 0.85

    @classmethod
    def _merge_tail(cls, previous: str, current: str) -> str | None:
        """新窗口只是上一句末尾几个字的再次识别时，替换尾部而不是整句重来。

        典型场景是英文缩写 "PM"：服务端会在 pm / Pm / PM 之间反复修正，
        若按"换句"处理，预编辑里就会叠出 pm。Pm。PM。
        """
        prev = previous.casefold()
        cur = current.casefold()
        limit = min(len(prev), len(cur))
        for size in range(limit, 1, -1):
            if prev[-size:] == cur[:size]:
                return previous[:-size] + current
        return None

    @staticmethod
    def _collapse_short_repeats(text: str) -> str:
        def repl(match: re.Match) -> str:
            tokens = re.findall(r"[A-Za-z]{1,4}", match.group(0))
            return tokens[-1] if tokens else match.group(0)

        previous = None
        while text != previous:
            previous = text
            text = _SHORT_REPEAT.sub(repl, text)
        return text

    def _compose(self, result: dict) -> str:
        text = result.get("text") or ""
        if not text:
            return self._collapse_short_repeats(self._committed + self._current)
        if self._current and not self._same_utterance(self._current, text):
            merged = self._merge_tail(self._current, text)
            if merged is not None:
                self._current = merged
                return self._collapse_short_repeats(self._committed + self._current)
            # 换句了：把上一句归档，缺标点就补一个句号
            tail = self._collapse_short_repeats(self._current)
            if tail and tail[-1] not in "。！？!?，、；：,…":
                tail += "。"
            self._committed += tail
        self._current = text
        return self._collapse_short_repeats(self._committed + self._current)

    async def _recv_loop(self) -> None:
        try:
            async for raw in self._ws:
                if not isinstance(raw, (bytes, bytearray)):
                    continue
                try:
                    resp = parse_response(bytes(raw))
                except Exception:
                    continue

                mtype = resp.get("type")
                if mtype == SERVER_ERROR_RESPONSE:
                    msg = resp.get("msg") or {}
                    self._error = msg.get("error") or msg.get("message") or f"code={resp.get('code')}"
                    self._final.set()
                    break

                if mtype != FULL_SERVER_RESPONSE:
                    continue

                result = (resp.get("msg") or {}).get("result") or {}
                log.debug("ASR 原始窗口: %r", result.get("text") or "")
                text = self._compose(result)
                if text and text != self._text:
                    self._text = text
                    if self._on_partial:
                        self._on_partial(text)

                if resp.get("last"):
                    self._final.set()
                    break
        except ConnectionClosed:
            pass
        finally:
            self._final.set()
