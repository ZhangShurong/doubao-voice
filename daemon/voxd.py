#!/usr/bin/env python3
"""doubao-voice 守护进程。

职责: 收音 -> 豆包流式 ASR -> 通过 Unix socket 把结果推给 fcitx5 插件和悬浮指示器。

行协议（UTF-8，\\n 结尾）::

    控制端 -> 服务端:  START / STOP / CANCEL
                       CTX <text>        手动输入词上下文（可多条，START 之前发）
    观察端 -> 服务端:  WATCH              （只收不发，用于指示器）
    服务端 -> 客户端:  R                 麦克风预热中（只发指示器）
                       S                 麦克风就绪，开始收音
                       L <0-100>         音量电平
                       P <text>          实时中间结果
                       T <text>          流式润色预览
                       F <text>          最终结果
                       E <message>       出错
"""

from __future__ import annotations

import argparse
import array
import asyncio
import configparser
import logging
import os
import signal
import sys
import time
from functools import partial

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from refine import (  # noqa: E402
    apply_corrections,
    clean as clean_text,
    load_corrections,
    load_words,
    llm_config,
    looks_oral,
    preview_text,
    refine_stream as llm_refine_stream,
)
from volc_asr import DEFAULT_RESOURCE, DEFAULT_URL, VolcStreamingASR  # noqa: E402

log = logging.getLogger("voxd")

CHUNK_BYTES = 3200  # 100ms @ 16kHz mono s16le
RECENT_CONTEXT_SIZE = 4
CONFIG_PATH = os.environ.get(
    "VOX_CONFIG", os.path.expanduser("~/.config/doubao-voice/config.ini")
)

DEFAULTS = {
    "asr": {
        "resource_id": DEFAULT_RESOURCE,
        "url": DEFAULT_URL,
        "enable_punc": "true",
        "enable_itn": "true",
        "enable_nonstream": "false",
        "max_seconds": "120",
        "end_window_size": "500",
    },
    "audio": {
        "source": "",
    },
    "llm": {
        "enabled": "false",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "",
        "api_key_env": "ARK_API_KEY",
        "timeout": "3",
        "min_chars": "8",
    },
}


def load_config() -> dict:
    """读 ~/.config/doubao-voice/config.ini，缺省值兜底。"""
    cfg = {section: dict(values) for section, values in DEFAULTS.items()}
    parser = configparser.ConfigParser()
    try:
        parser.read(CONFIG_PATH, encoding="utf-8")
    except Exception:  # noqa: BLE001
        log.warning("配置文件解析失败，使用默认值: %s", CONFIG_PATH)
        return cfg
    for section in parser.sections():
        cfg.setdefault(section, {}).update(dict(parser.items(section)))
    return cfg


def as_bool(value: str, default: bool = True) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def socket_path() -> str:
    override = os.environ.get("VOX_SOCKET")
    if override:
        return override
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return os.path.join(runtime, "doubao-voice.sock")
    return f"/tmp/doubao-voice-{os.getuid()}.sock"


def load_dotenv(path: str = "~/.doubao.env") -> None:
    """把 ~/.doubao.env 里的 KEY=VALUE 灌进环境变量（已有的不覆盖）。"""
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, value = line.split("=", 1)
                os.environ.setdefault(name.strip(), value.strip().strip("'\""))
    except FileNotFoundError:
        pass


def load_api_key() -> str:
    key = os.environ.get("DOUBAO_API_KEY", "").strip()
    if key:
        return key
    for path in (
        os.path.expanduser("~/.doubao.env"),
        os.path.expanduser("~/.config/doubao-voice/.key"),
    ):
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("api_key="):
                        return line.split("=", 1)[1].strip().strip("'\"")
        except FileNotFoundError:
            continue
    raise SystemExit("找不到 api_key：请设置 DOUBAO_API_KEY 或写入 ~/.doubao.env")


def peak_of(chunk: bytes) -> int:
    samples = array.array("h")
    samples.frombytes(chunk[: len(chunk) // 2 * 2])
    if not samples:
        return 0
    return max(abs(x) for x in samples)


class Daemon:
    def __init__(self, api_key: str, cfg: dict) -> None:
        self.api_key = api_key
        self.cfg = cfg
        # 观察端（指示器）只收消息，不算控制端：它重连/退出绝不能
        # 影响正在进行的听写。只有发过 START/STOP/CANCEL 的连接才算控制端。
        self.control: set[asyncio.StreamWriter] = set()
        self.clients: set[asyncio.StreamWriter] = set()
        self.watchers: set[asyncio.StreamWriter] = set()
        self.session_task: asyncio.Task | None = None
        self.stop_evt = asyncio.Event()
        self.cancel_requested = False
        self.wav_path: str | None = None
        # 最近几条最终文本只留在内存里，用于 ASR/润色上下文
        self.history: list[str] = []

    def remember(self, text: str) -> None:
        text = " ".join(text.split())
        if not text:
            return
        if self.history and self.history[-1] == text:
            return
        self.history.append(text)
        del self.history[:-RECENT_CONTEXT_SIZE]

    # ---------- IPC ----------
    def emit(self, line: str, only_watchers: bool = False) -> None:
        """广播给所有连着的人：控制端（插件）+ 观察端（指示器）。

        only_watchers=True 时只发给指示器——插件那侧把未知消息当错误处理，
        所以 L（电平）这类只对 UI 有意义的消息不能发给它。
        """
        data = (line + "\n").encode()
        targets = list(self.watchers) if only_watchers else list(self.clients)
        for target in targets:
            if target.is_closing():
                self.clients.discard(target)
                self.watchers.discard(target)
                continue
            try:
                target.write(data)
            except Exception:  # noqa: BLE001
                self.clients.discard(target)
                self.watchers.discard(target)

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        log.info("客户端接入 %s", writer.get_extra_info("peername"))
        self.clients.add(writer)
        watching = False
        typed: list[str] = []
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                raw_line = line.decode(errors="ignore").rstrip("\r\n")
                if raw_line.startswith("CTX "):
                    item = " ".join(raw_line[4:].split())
                    if item:
                        typed.append(item[:120])
                        del typed[:-8]
                    continue
                cmd = raw_line.strip().upper()
                if cmd == "WATCH":
                    watching = True
                    self.watchers.add(writer)
                    log.info("指示器接入（观察模式）")
                    continue
                if cmd not in ("START", "STOP", "CANCEL"):
                    continue
                self.control.add(writer)
                if cmd == "START":
                    if self.session_task and not self.session_task.done():
                        self.emit("E busy")
                        continue
                    self.stop_evt.clear()
                    self.cancel_requested = False
                    self.session_task = asyncio.create_task(
                        self.run_session(self.wav_path, typed_context=list(typed))
                    )
                elif cmd == "STOP":
                    self.stop_evt.set()
                elif cmd == "CANCEL":
                    self.cancel_requested = True
                    self.stop_evt.set()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            was_control = writer in self.control
            self.control.discard(writer)
            self.clients.discard(writer)
            self.watchers.discard(writer)
            # 只有最后一个控制端断开才中止会话；指示器重连不能误杀
            if was_control and not self.control:
                if self.session_task and not self.session_task.done():
                    self.cancel_requested = True
                    self.stop_evt.set()
            if not watching:
                log.info("客户端断开")
            writer.close()

    async def read_mic_or_stop(self, proc) -> bytes | None:
        """等一块麦克风音频，同时响应松手/取消；不设固定超时。"""
        read_task = asyncio.create_task(proc.stdout.read(CHUNK_BYTES))
        stop_task = asyncio.create_task(self.stop_evt.wait())
        done, _pending = await asyncio.wait(
            {read_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if stop_task in done:
            read_task.cancel()
            try:
                await read_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            return None
        stop_task.cancel()
        try:
            await stop_task
        except asyncio.CancelledError:
            pass
        return read_task.result()

    # ---------- 会话 ----------
    async def run_session(
        self,
        wav_path: str | None = None,
        typed_context: list[str] | None = None,
    ) -> None:
        proc = None
        asr = None
        audio_cfg = self.cfg.get("audio", {})
        asr_cfg = self.cfg.get("asr", {})
        words = load_words()
        corrections = load_corrections()
        recent = list(self.history)
        typed = [item for item in (typed_context or []) if item][-12:]
        hotwords: list[str] = []
        seen_hotwords: set[str] = set()
        for item in list(words) + list(reversed(typed)):
            if item and item not in seen_hotwords:
                seen_hotwords.add(item)
                hotwords.append(item)
        try:
            if wav_path:
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-v", "quiet", "-i", wav_path,
                    "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000", "-",
                    stdout=asyncio.subprocess.PIPE,
                )
            else:
                cmd = ["pw-record", "--raw", "--format", "s16", "--rate", "16000", "--channels", "1"]
                source = (audio_cfg.get("source") or "").strip()
                if source:
                    cmd += ["--target", source]
                cmd.append("-")
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdout=asyncio.subprocess.PIPE
                )
                # 蓝牙耳机麦从 A2DP 切到 HFP 要一会儿，先让指示器显示“准备中”
                self.emit("R", only_watchers=True)

            def on_partial(text: str) -> None:
                log.info("中间结果: %s", text)
                self.emit(f"P {text}")

            asr = VolcStreamingASR(
                self.api_key,
                resource_id=asr_cfg.get("resource_id", DEFAULT_RESOURCE),
                url=asr_cfg.get("url") or DEFAULT_URL,
                end_window_ms=int(asr_cfg.get("end_window_size", 500)),
                enable_punc=as_bool(asr_cfg.get("enable_punc"), True),
                enable_itn=as_bool(asr_cfg.get("enable_itn"), True),
                enable_nonstream=as_bool(asr_cfg.get("enable_nonstream"), False),
                on_partial=on_partial,
                hotwords=hotwords,
                recent=recent,
            )
            await asr.open()

            if wav_path:
                # 文件输入不用等麦克风，直接开始
                self.emit("S")
                chunks = 0
            else:
                # 蓝牙耳机麦打开后要 1~2 秒才从全零静音切到真实音频。
                # 这里不设固定超时：一直等到真音频，或者用户松手/取消。
                wait_started = time.monotonic()
                while True:
                    chunk = await self.read_mic_or_stop(proc)
                    if chunk is None:
                        log.info("麦克风就绪前已松手")
                        self.emit("E cancelled")
                        return
                    if not chunk:
                        log.warning("麦克风没有可用音频，放弃本次会话")
                        self.emit("E mic unavailable")
                        return
                    if peak_of(chunk) > 0:
                        break

                peak = peak_of(chunk)
                log.info(
                    "音频就绪 %.0fms peak=%d",
                    (time.monotonic() - wait_started) * 1000,
                    peak,
                )
                self.emit("S")
                await asr.send_audio(chunk)
                self.emit(f"L {min(100, int(peak / 80))}", only_watchers=True)
                chunks = 1

            max_chunks = max(1, int(float(asr_cfg.get("max_seconds", 120)) * 10))
            audio_buf = bytearray()
            hit_limit = False
            while not self.stop_evt.is_set():
                data = await proc.stdout.read(65536)
                if not data:
                    break
                audio_buf.extend(data)
                # 按固定 100ms 帧发送，避免 PipeWire 小块/突发块导致服务端结果抖动
                while len(audio_buf) >= CHUNK_BYTES:
                    chunk = bytes(audio_buf[:CHUNK_BYTES])
                    del audio_buf[:CHUNK_BYTES]
                    await asr.send_audio(chunk)
                    if wav_path:
                        # 文件比实时快得多，故意放慢，模拟真实麦克风
                        await asyncio.sleep(0.1)
                    chunks += 1
                    if chunks % 2 == 0:
                        level = min(100, int(peak_of(chunk) / 80))
                        self.emit(f"L {level}", only_watchers=True)
                    if chunks >= max_chunks:
                        log.info("达到时长上限 %.0fs，自动收尾", chunks / 10)
                        hit_limit = True
                        break
                if hit_limit or self.stop_evt.is_set():
                    break
            if audio_buf and not hit_limit and not self.cancel_requested:
                await asr.send_audio(bytes(audio_buf))

            if self.cancel_requested:
                log.info("会话取消")
                self.emit("E cancelled")
                return

            text = await asr.finish()
            if asr.error:
                log.warning("ASR 报错: %s", asr.error)
                self.emit(f"E {asr.error}")
                return

            raw = text
            text = apply_corrections(clean_text(raw), corrections)
            log.info("识别结果: %s", text)

            # 先让麦克风停下，再做可能较慢的润色
            if proc is not None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), 1)
                except Exception:  # noqa: BLE001
                    pass
                proc = None

            if text:
                # 松手后插件先把预编辑挂住显示原文，润色回来再一次性提交；
                # 客户端点击/失焦不会提交 DontCommit 的预编辑，不会重复上屏。
                conf = llm_config(self.cfg)
                # 已经够干净（没有语气词、也不长）就别白等一次 LLM：
                # 这类"润色"实测经常原样返回，白白多等 1 秒多。
                worth = looks_oral(text)
                if worth and conf["enabled"] and conf["model"]:
                    self.emit("W", only_watchers=True)
                    loop = asyncio.get_running_loop()
                    base_text = text
                    preview_state = {"t": 0.0, "display": base_text}
                    refine_started = time.monotonic()
                    first_token_at: list[float | None] = [None]

                    def on_refine_partial(acc: str) -> None:
                        if first_token_at[0] is None:
                            first_token_at[0] = time.monotonic()
                        now = time.monotonic()
                        if now - preview_state["t"] < 0.08:
                            return
                        display = preview_text(base_text, acc)
                        if not display or display == preview_state["display"]:
                            return
                        preview_state["t"] = now
                        preview_state["display"] = display
                        try:
                            loop.call_soon_threadsafe(
                                self.emit, "T " + display.replace("\n", " ")
                            )
                        except RuntimeError:
                            pass

                    refined = await loop.run_in_executor(
                        None,
                        partial(
                            llm_refine_stream,
                            text,
                            self.cfg,
                            on_refine_partial,
                            recent=recent,
                            typed=typed,
                            words=words,
                            corrections=corrections,
                        ),
                    )
                    refine_elapsed_ms = (time.monotonic() - refine_started) * 1000
                    if first_token_at[0] is not None:
                        log.info(
                            "润色耗时: 首token %.0fms, 总计 %.0fms",
                            (first_token_at[0] - refine_started) * 1000,
                            refine_elapsed_ms,
                        )
                    else:
                        log.info("润色耗时: %.0fms（无流式预览）", refine_elapsed_ms)
                    if refined:
                        refined = apply_corrections(refined, corrections)
                    if refined and refined != text:
                        log.info("润色结果: %s", refined)
                        text = refined
                    elif refined:
                        log.info("润色无改动")
                    else:
                        log.info("润色跳过或失败，用原文")
                else:
                    log.info("文本已够干净，跳过润色")

            if text:
                self.remember(text)
            # 一次性提交最终文本，全程不做删除/替换
            self.emit(f"F {text}")
        except Exception as exc:  # noqa: BLE001
            log.exception("会话失败")
            self.emit(f"E {type(exc).__name__}: {exc}")
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), 1)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
            if asr is not None:
                await asr.close()

    async def serve(self, wav_path: str | None = None) -> None:
        path = socket_path()
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        self.wav_path = wav_path
        if wav_path:
            log.info("测试模式：用 %s 代替麦克风", wav_path)
        server = await asyncio.start_unix_server(self.handle_client, path=path)
        os.chmod(path, 0o600)
        log.info("监听 %s", path)
        async with server:
            await server.serve_forever()


async def main_async(args: argparse.Namespace) -> None:
    # --wav 是调试模式：默认换一个独立 socket，绝不能抢占正式 daemon 的
    if args.wav and not os.environ.get("VOX_SOCKET"):
        runtime = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
        os.environ["VOX_SOCKET"] = os.path.join(
            runtime, f"doubao-voice-test-{os.getpid()}.sock"
        )
    load_dotenv()
    cfg = load_config()
    llm = cfg.get("llm", {})
    if str(llm.get("enabled", "false")).lower() in ("1", "true", "yes", "on"):
        log.info("润色已启用: %s", llm.get("model") or "(未配置 model)")
    if args.resource:
        cfg.setdefault("asr", {})["resource_id"] = args.resource
    daemon = Daemon(load_api_key(), cfg)
    if args.record:
        daemon.stop_evt.clear()
        task = asyncio.create_task(daemon.run_session())
        await asyncio.sleep(args.record)
        daemon.stop_evt.set()
        await task
        return
    await daemon.serve(args.wav)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--resource", help="覆盖配置文件里的 resource_id")
    ap.add_argument("--wav", help="用音频文件代替麦克风（调试用）")
    ap.add_argument("--record", type=float, help="录 N 秒后出结果（自测用）")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    main_task = loop.create_task(main_async(args))
    # 收到 SIGTERM 先取消主任务，让 server/ASR 连接走正常的 async with 收尾；
    # 直接 loop.stop() 会把未关闭的 transport 留给 GC，退出时刷一屏
    # "Event loop is closed"，systemd 还会记成 status=1。
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, main_task.cancel)
    try:
        loop.run_until_complete(main_task)
    except asyncio.CancelledError:
        pass
    finally:
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()


if __name__ == "__main__":
    main()
