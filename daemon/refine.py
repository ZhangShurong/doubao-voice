"""识别文本后处理：规则清洗 + 可选的 LLM 润色。

规则部分只做「删」不做「加」：删句首语气词、合并连续重复词、去掉中英之间的空格。
宁可少改，也不改错意思。
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Callable

# 句首语气词，按长度从长到短匹配
FILLERS = ("就是说", "然后就是", "那个", "这个", "嗯", "呃", "额", "啊", "唉")

PUNCT = "，。！？；：、,.!?;:…"
SENTENCE_END = "。！？!?…"

# 连续重复的 2~3 字词，例如「我们我们」「怎么怎么」
REPEAT_RE = re.compile(r"([\u4e00-\u9fff]{2,3})\1+")
# CJK 之间的空格
CJK_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
# 重复标点
DUP_PUNCT_RE = re.compile(r"([，。！？；：、,.!?;:…])\1+")
# 句末语气词（「这个/那个」是常见指示词，不算语气词，避免误判）
MODAL_TAIL_RE = re.compile(r"[啊呀吧呢嘛哦啦咯](?=[，。！？!?,.!?;:、…]|$)")
# 中英文/数字紧贴，例如 ASR 常见的「Q4的」「用HTML」
CJK_LATIN_ADJ_RE = re.compile(r"(?:[\u4e00-\u9fff][A-Za-z0-9]|[A-Za-z0-9][\u4e00-\u9fff])")
# 句号/问号/感叹号后面还有内容
INNER_SENTENCE_END_RE = re.compile(r"[。！？!?]\s*[^\s]")

# 这些词后面不可能真的结束一句话，多半是 VAD 在停顿处硬插了标点
DANGLING_TAIL = (
    "这个", "那个", "这些", "那些", "这种", "那种", "一个", "每个",
    "和", "跟", "与", "或", "以及",
)
# 只在句号/逗号/顿号上修，问号感叹号可能是真的
SOFT_PUNCT = "。，、,."


def _strip_fillers(segment: str) -> str:
    """删句首语气词，但保证删完还剩内容。"""
    changed = True
    while changed:
        changed = False
        for filler in FILLERS:
            if segment.startswith(filler) and len(segment) > len(filler) + 1:
                segment = segment[len(filler):]
                changed = True
                break
    return segment


def _clean_segment(segment: str) -> str:
    segment = REPEAT_RE.sub(r"\1", segment)
    segment = _strip_fillers(segment)
    return segment.strip()


def _drop_dangling_punct(text: str) -> str:
    """删掉「这个。」这种把半句话切断的标点。

    ASR 的 VAD 会在停顿处强行断句，于是出现「我感觉这个。润色还是差一点。」
    这类明显不成立的句号。这里只在句尾是限定词/连词时合并。
    """
    out: list[str] = []
    buffer = ""
    for ch in text:
        if ch in PUNCT:
            buffer += ch
            stripped = buffer.rstrip(SOFT_PUNCT)
            if ch in SOFT_PUNCT and stripped.endswith(DANGLING_TAIL):
                buffer = stripped          # 丢掉这个标点，和后面连起来
                continue
            out.append(buffer)
            buffer = ""
        else:
            buffer += ch
    out.append(buffer)
    return "".join(out).strip()


def clean(text: str) -> str:
    """规则清洗。输入为空或没有可改的地方时原样返回。"""
    if not text:
        return text

    result = CJK_SPACE_RE.sub("", text.strip())
    # 按标点切段，保留标点
    parts = re.split(f"([{re.escape(PUNCT)}])", result)
    out: list[str] = []
    for index, part in enumerate(parts):
        if index % 2 == 0:
            cleaned = _clean_segment(part)
            if cleaned or not out:
                out.append(cleaned)
        else:
            if out and out[-1] == "":
                # 前一段被删空了，标点直接丢掉
                continue
            out.append(part)

    cleaned_text = "".join(out).strip()
    cleaned_text = DUP_PUNCT_RE.sub(r"\1", cleaned_text)
    cleaned_text = _drop_dangling_punct(cleaned_text)
    # 删完可能留下开头的标点
    cleaned_text = cleaned_text.lstrip("，、；：,:;")
    return cleaned_text or text


def looks_oral(text: str) -> bool:
    """规则清洗后，判断是否还值得花一次 LLM 润色。

    之前的实现把「长度 >= 18」或文本里出现「这个」都算口语，导致几乎每次
    松手都要白等一秒多，而且不少调用返回原文。这里只抓规则处理不了的
    口语痕迹和断句异常，已经很干净的书面句直接跳过。
    """
    if any(ch in text for ch in ("嗯", "呃", "额", "唉")) or "就是说" in text:
        return True
    if MODAL_TAIL_RE.search(text):
        return True
    if CJK_LATIN_ADJ_RE.search(text):
        return True
    if len(text) < 18:
        return False
    # 一个窗口里出现多句：ASR 有时把停顿硬插成句号，需要 LLM 修断句
    if INNER_SENTENCE_END_RE.search(text):
        return True
    segments = [re.sub(r"\s+", "", part) for part in re.split(f"[{re.escape(PUNCT)}]", text)]
    segments = [part for part in segments if part]
    # 整段小句重复（例如「你还括号只记 Q4呢？…你还括号只记 Q4呢？」）
    if len(segments) != len(set(segments)):
        return True
    # 长句完全没有标点
    if not any(ch in text for ch in PUNCT):
        return True
    return False


# ---------------- LLM 润色（OpenAI 兼容协议）----------------

SYSTEM_PROMPT = (
    "你是语音输入法的后处理。把用户口述的文字整理成通顺、自然的书面表达："
    "删掉语气词和口头赘语、合并重复、补全标点、适当分句。"
    "保持原说话人的口吻和第一人称，不要变成公文腔或客服腔。"
    "只能删除和调整，绝对不许新增原文没有的信息，不许改变原意。"
    "不要解释，不要加引号，直接输出整理后的文字。"
)


def llm_config(cfg: dict) -> dict:
    section = cfg.get("llm", {})
    return {
        "enabled": str(section.get("enabled", "false")).lower() in ("1", "true", "yes", "on"),
        "base_url": section.get("base_url", "https://ark.cn-beijing.volces.com/api/v3").rstrip("/"),
        "model": section.get("model", ""),
        "api_key_env": section.get("api_key_env", "ARK_API_KEY"),
        "timeout": float(section.get("timeout", 3)),
        "min_chars": int(section.get("min_chars", 8)),
    }


def preview_text(original: str, partial: str) -> str:
    """流式润色时的过渡显示：已润色前缀 + 尚未替换的原文后缀。

    直接显示 partial 会在第一个 token 到达时把整段预编辑缩成两三个字，
    再慢慢长回来，观感反而更差。这里把原文还没被润色覆盖的部分接在后面，
    文字长度基本保持稳定，只把已润色的地方逐步替换掉。
    """
    partial = partial.replace("\r", " ").replace("\n", " ")
    if not partial:
        return original
    # 编辑距离对齐：找 original 的最短前缀，使它和当前 partial 最接近。
    # 平局取更短前缀，优先保留更多尚未被润色覆盖的原文尾巴。
    prev = list(range(len(original) + 1))
    for i, ch in enumerate(partial, start=1):
        cur = [i] + [0] * len(original)
        for j, orig_ch in enumerate(original, start=1):
            cur[j] = min(
                prev[j] + 1,
                cur[j - 1] + 1,
                prev[j - 1] + (0 if ch == orig_ch else 1),
            )
        prev = cur
    consumed = min(range(len(original) + 1), key=lambda j: (prev[j], j))
    return partial + original[consumed:]


def _chat_stream(
    messages: list[dict],
    conf: dict,
    api_key: str,
    on_partial: Callable[[str], None] | None = None,
) -> str:
    payload = json.dumps(
        {
            "model": conf["model"],
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": 800,
            # seed 系列默认会先吐思考链，输入法场景必须关掉
            "thinking": {"type": "disabled"},
            "stream": True,
        }
    ).encode()
    request = urllib.request.Request(
        f"{conf['base_url']}/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=conf["timeout"]) as response:
        content_type = (response.headers.get("Content-Type") or "").lower()
        if "text/event-stream" not in content_type:
            # 兼容忽略 stream 参数、直接返回完整 JSON 的实现
            data = json.loads(response.read().decode())
            content = data["choices"][0]["message"]["content"] or ""
            if content and on_partial:
                on_partial(content)
            return content

        pieces: list[str] = []
        for raw_line in response:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content") or ""
            except (ValueError, AttributeError):
                continue
            if piece:
                pieces.append(piece)
                if on_partial:
                    on_partial("".join(pieces))
        return "".join(pieces)


def refine_stream(
    text: str,
    cfg: dict,
    on_partial: Callable[[str], None] | None = None,
) -> str | None:
    """流式调用 LLM 润色。失败或结果不可信时返回 None。"""
    conf = llm_config(cfg)
    if not conf["enabled"] or not conf["model"]:
        return None
    if len(text) < conf["min_chars"]:
        return None

    api_key = os.environ.get(conf["api_key_env"], "").strip()
    if not api_key:
        return None

    try:
        result = _chat_stream(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
            conf,
            api_key,
            on_partial,
        )
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError, OSError):
        return None

    result = result.strip().strip("\"“”")
    if not result:
        return None
    # 长度守卫：删改可以短，但不能长出一大截，也不能只剩几个字
    if not (0.45 * len(text) <= len(result) <= 1.15 * len(text)):
        return None
    return result


def refine(text: str, cfg: dict) -> str | None:
    """兼容旧调用：不关心流式预览时直接拿最终结果。"""
    return refine_stream(text, cfg)
