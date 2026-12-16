#!/usr/bin/env python3
"""汇总 doubao-voice 本地指标文件 metrics.jsonl。

指标只记录耗时、数量、状态，不包含听写正文。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter


def default_path() -> str:
    override = os.environ.get("VOX_METRICS_FILE")
    if override:
        return os.path.expanduser(override)
    state_home = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state"
    )
    return os.path.join(state_home, "doubao-voice", "metrics.jsonl")


def percentile(values: list[float], ratio: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * ratio))))
    return ordered[index]


def fmt_stats(values: list[float], unit: str = "ms") -> str:
    if not values:
        return "n=0"
    return (
        f"n={len(values)} p50={percentile(values, 0.5):.0f}{unit} "
        f"p95={percentile(values, 0.95):.0f}{unit} "
        f"max={max(values):.0f}{unit}"
    )


def nums(events: list[dict], key: str) -> list[float]:
    return [
        float(event[key])
        for event in events
        if isinstance(event.get(key), (int, float))
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default=default_path(), help="metrics.jsonl 路径")
    parser.add_argument("--limit", type=int, default=200, help="只看最近 N 条会话")
    parser.add_argument(
        "--mode",
        default="mic",
        choices=("mic", "wav", "all"),
        help="会话模式，默认 mic",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()

    if not os.path.exists(args.file):
        print(f"指标文件不存在: {args.file}", file=sys.stderr)
        return 1
    events: list[dict] = []
    with open(args.file, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if args.mode != "all" and event.get("mode") != args.mode:
                continue
            events.append(event)
    if args.limit > 0:
        events = events[-args.limit :]
    if not events:
        print("没有符合条件的会话指标")
        return 0

    outcomes = Counter(str(event.get("outcome", "unknown")) for event in events)
    endpoints = Counter(str(event.get("endpoint", "unknown")) for event in events)
    refine_statuses = Counter(
        str(event.get("refine_status", "unknown")) for event in events
    )
    skip_reasons = Counter(
        str(event.get("refine_skip_reason", "unknown"))
        for event in events
        if event.get("refine_status") == "skipped"
    )
    reject_reasons = Counter(
        str(event.get("refine_reject_reason", "unknown"))
        for event in events
        if event.get("refine_status") == "fallback"
    )
    errors = Counter(
        str(event.get("error", ""))[:120]
        for event in events
        if event.get("error")
    )
    partial_medians = nums(events, "partial_interval_p50_ms")
    partial_p90s = nums(events, "partial_interval_p90_ms")
    partial_maxs = nums(events, "partial_interval_max_ms")
    long_gaps = sum(int(event.get("partial_long_gaps", 0)) for event in events)
    refine_events = [
        event
        for event in events
        if event.get("refine_status") in ("changed", "unchanged", "fallback")
    ]

    summary = {
        "file": args.file,
        "sessions": len(events),
        "first_ts": events[0].get("ts"),
        "last_ts": events[-1].get("ts"),
        "outcomes": dict(outcomes),
        "endpoints": dict(endpoints),
        "refine_statuses": dict(refine_statuses),
        "refine_skip_reasons": dict(skip_reasons),
        "refine_reject_reasons": dict(reject_reasons),
        "errors": dict(errors),
        "audio_ready_ms": fmt_stats(nums(events, "audio_ready_ms")),
        "asr_open_ms": fmt_stats(nums(events, "asr_open_ms")),
        "first_partial_ms": fmt_stats(nums(events, "first_partial_ms")),
        "partial_count": fmt_stats(nums(events, "partial_count"), unit=""),
        "partial_interval_p50_ms": fmt_stats(partial_medians),
        "partial_interval_p90_ms": fmt_stats(partial_p90s),
        "partial_interval_max_ms": fmt_stats(partial_maxs),
        "partial_long_gaps_over_800ms": long_gaps,
        "release_to_asr_ms": fmt_stats(nums(events, "release_to_asr_ms")),
        "asr_finish_wait_ms": fmt_stats(nums(events, "asr_finish_wait_ms")),
        "release_to_final_ms": fmt_stats(nums(events, "release_to_final_ms")),
        "refine_first_token_ms": fmt_stats(
            nums(refine_events, "refine_first_token_ms")
        ),
        "refine_total_ms": fmt_stats(nums(refine_events, "refine_total_ms")),
        "hotword_count": fmt_stats(nums(events, "hotword_count"), unit=""),
        "typed_count": fmt_stats(nums(events, "typed_count"), unit=""),
        "recent_count": fmt_stats(nums(events, "recent_count"), unit=""),
    }

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    print(f"指标文件: {args.file}")
    print(f"时间范围: {summary['first_ts']} ~ {summary['last_ts']}")
    print(
        f"会话: {len(events)} | "
        + " ".join(f"{key}={value}" for key, value in outcomes.items())
    )
    print("端点: " + ", ".join(f"{key}={value}" for key, value in endpoints.items()))
    print(f"音频就绪 audio_ready_ms: {summary['audio_ready_ms']}")
    print(f"ASR 建连 asr_open_ms: {summary['asr_open_ms']}")
    print(f"首个中间结果 first_partial_ms: {summary['first_partial_ms']}")
    print(f"中间结果数/会话: {summary['partial_count']}")
    print(f"中间结果间隔(会话内 p50): {summary['partial_interval_p50_ms']}")
    print(f"中间结果间隔(会话内 p90): {summary['partial_interval_p90_ms']}")
    print(f"中间结果最大间隔: {summary['partial_interval_max_ms']}")
    print(f">800ms 长间隔总数: {long_gaps}")
    print(f"松手→ASR完成: {summary['release_to_asr_ms']}")
    print(f"ASR finish 等待: {summary['asr_finish_wait_ms']}")
    print(f"松手→最终提交: {summary['release_to_final_ms']}")
    print(
        "润色状态: "
        + ", ".join(f"{key}={value}" for key, value in refine_statuses.items())
    )
    if skip_reasons:
        print(
            "跳过原因: "
            + ", ".join(f"{key}={value}" for key, value in skip_reasons.items())
        )
    if reject_reasons:
        print(
            "失败/守卫原因: "
            + ", ".join(f"{key}={value}" for key, value in reject_reasons.items())
        )
    print(f"润色首token: {summary['refine_first_token_ms']}")
    print(f"润色总耗时: {summary['refine_total_ms']}")
    print(f"热词数: {summary['hotword_count']}")
    print(f"手动输入词数: {summary['typed_count']}")
    print(f"最近语音上下文数: {summary['recent_count']}")
    if errors:
        print("错误统计:")
        for message, count in errors.most_common(10):
            print(f"  {count}x {message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
