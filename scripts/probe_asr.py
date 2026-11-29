#!/usr/bin/env python3
"""喂一个音频文件给豆包流式 ASR，验证协议与密钥。

用法: python3 scripts/probe_asr.py 音频文件 [--rate 16000]
"""

import argparse
import asyncio
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "daemon"))
from volc_asr import VolcStreamingASR  # noqa: E402


def load_key() -> str:
    key = os.environ.get("DOUBAO_API_KEY", "").strip()
    if key:
        return key
    path = os.path.expanduser("~/.doubao.env")
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("api_key="):
                return line.split("=", 1)[1].strip().strip("'\"")
    raise SystemExit("没有找到 api_key（~/.doubao.env 或 DOUBAO_API_KEY）")


def to_pcm16k(path: str) -> bytes:
    out = subprocess.run(
        [
            "ffmpeg", "-v", "quiet", "-i", path,
            "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000", "-",
        ],
        capture_output=True,
        check=True,
    )
    return out.stdout


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    args = ap.parse_args()

    pcm = to_pcm16k(args.file)
    print(f"[probe] 音频 {len(pcm) / 32000:.2f}s")

    asr = VolcStreamingASR(
        load_key(),
        on_partial=lambda t: print(f"[partial] {t}", flush=True),
    )
    await asr.open()
    chunk = 3200  # 100ms @ 16k mono s16
    for i in range(0, len(pcm), chunk):
        await asr.send_audio(pcm[i:i + chunk])
        await asyncio.sleep(0.02)
    text = await asr.finish()
    print(f"[final] {text!r}")
    if asr.error:
        print(f"[error] {asr.error}")
    await asr.close()


if __name__ == "__main__":
    asyncio.run(main())
