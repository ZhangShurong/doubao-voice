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


def _chat(messages: list[dict], conf: dict, api_key: str) -> str:
    payload = json.dumps(
        {
            "model": conf["model"],
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": 800,
            # seed 系列默认会先吐思考链，输入法场景必须关掉
            "thinking": {"type": "disabled"},
        }
    ).encode()
    request = urllib.request.Request(
        f"{conf['base_url']}/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=conf["timeout"]) as response:
        data = json.loads(response.read().decode())
    return (data["choices"][0]["message"]["content"] or "").strip()


def refine(text: str, cfg: dict) -> str | None:
    """调用 LLM 润色。未启用、没 key、失败或结果不可信时返回 None。"""
    conf = llm_config(cfg)
    if not conf["enabled"] or not conf["model"]:
        return None
    if len(text) < conf["min_chars"]:
        return None

    api_key = os.environ.get(conf["api_key_env"], "").strip()
    if not api_key:
        return None

    try:
        result = _chat(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
            conf,
            api_key,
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
