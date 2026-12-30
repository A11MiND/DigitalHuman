"""
Digital Human Palace backend.
FastAPI + MiniMax LLM + MiniMax TTS + WebSocket real-time conversations.
"""
import os
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass
import asyncio
import base64
import csv
import json
import collections
import logging
import re
import subprocess
import socket
import time
from copy import deepcopy
from pathlib import Path
from typing import Annotated, Optional

import httpx
import websockets
import shutil
import zipfile
import io
import tempfile
import uuid
import sqlite3
import datetime
import hashlib
import random
import weakref
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, UploadFile, File, Form, Header, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import accounts
import knowledge_agent
from creation_queue import CreationQueue, TaskStore, RetryTask, NeedsAttention, current_task, fingerprint, TERMINAL
from media_processing import MediaExecutor
from knowledge_agent import estimate_tokens, truncate_to_tokens

# ── Config ──────────────────────────────────────────────
MINIMAX_API_KEY = os.getenv("MINIMAX_API_KEY", "")

# MiniMax 的 base URL 取决于账号注册的地区，不是请求发起地。
# 一把有效的 key 打到错误区域的端点会返回 2049 invalid api key，
# 看起来和 key 本身失效一模一样，所以区域必须配对。
MINIMAX_HOSTS = {
    "cn": "api.minimaxi.com",       # 中国大陆账号
    "global": "api.minimax.io",     # 国际账号
}
MINIMAX_REGION = os.getenv("MINIMAX_REGION", "cn").strip().lower()
if MINIMAX_REGION not in MINIMAX_HOSTS:
    MINIMAX_REGION = "cn"


def _minimax_host(region: str) -> str:
    return MINIMAX_HOSTS.get((region or "").strip().lower(), MINIMAX_HOSTS["cn"])


MINIMAX_HOST = _minimax_host(MINIMAX_REGION)
MINIMAX_LLM_BASE = f"https://{MINIMAX_HOST}/v1"
MINIMAX_IMAGE_BASE = f"https://{MINIMAX_HOST}/v1"
MINIMAX_VIDEO_BASE = f"https://{MINIMAX_HOST}/v1"
MINIMAX_TOKEN_PLAN_URL = "https://www.minimaxi.com/v1/token_plan/remains"
MINIMAX_TOKEN_PLAN_API_KEY = os.getenv("MINIMAX_TOKEN_PLAN_API_KEY", "")
# MiniMax 会下架旧模型：2026-11 MiniMax-M2.7 / M2.7-highspeed / M2.5 开始一律返回
# 2069「model is no longer available」，线上对话全部无回复。模型名放进环境变量，
# 下次再下架只要改 Railway 变量，不用重新部署代码。
# 对话要低延迟：reasoning_effort=minimal 时 M3.1-Flash 首字约 1.1 秒（默认思考约 2.5 秒）。
MINIMAX_CHAT_MODEL = os.getenv("MINIMAX_CHAT_MODEL", "MiniMax-M3.1-Flash").strip()
MINIMAX_CHAT_REASONING = os.getenv("MINIMAX_CHAT_REASONING", "minimal").strip()
# 创建角色时写设定 / 润色提示词：不赶时间，但思考 tokens 也算进 max_tokens，思考太多会截断成空回复。
MINIMAX_TEXT_MODEL = os.getenv("MINIMAX_TEXT_MODEL", "MiniMax-M3.1-Flash").strip()
MINIMAX_TEXT_REASONING = os.getenv("MINIMAX_TEXT_REASONING", "low").strip()
TTS_MODEL = "speech-2.8-hd"
TTS_TEXT_MAX = 5000  # TTS max chars before truncation
# 线上只有 data/ 挂了持久化 Volume。characters/ 来自 git，是系统角色；用户
# 自建/导入的角色、创作中间产物都必须落在 data/ 下，否则每次重新部署都会丢。
SYSTEM_CHARACTERS_DIR = Path("characters")
DATA_DIR = Path(os.getenv("DIGITALHUMAN_DATA_DIR", "data"))
USER_CHARACTERS_DIR = DATA_DIR / "characters"
GENERATED_DIR = DATA_DIR / "generated"
CREATE_JOBS_DIR = GENERATED_DIR / "jobs"
AGENT_TASKS_DIR = GENERATED_DIR / "agent"
CREATE_JOB_TTL_SECONDS = 7 * 24 * 3600
CREATION_QUEUE_MAX = max(20, int(os.getenv("CREATION_QUEUE_MAX", "1000")))
CREATION_IMAGE_WORKERS = max(1, int(os.getenv("CREATION_IMAGE_WORKERS", "4")))
CREATION_PROMPT_WORKERS = max(1, int(os.getenv("CREATION_PROMPT_WORKERS", "4")))
CREATION_VIDEO_WORKERS = max(1, int(os.getenv("CREATION_VIDEO_WORKERS", "8")))
MINIMAX_IMAGE_RPM = max(1, float(os.getenv("MINIMAX_IMAGE_RPM", "8")))
MINIMAX_PROMPT_RPM = max(1, float(os.getenv("MINIMAX_PROMPT_RPM", "20")))
MINIMAX_VIDEO_RPM = max(1, float(os.getenv("MINIMAX_VIDEO_RPM", "5")))
MINIMAX_RATE_RETRY_SECONDS = max(1, float(os.getenv("MINIMAX_RATE_RETRY_SECONDS", "60")))
MINIMAX_VIDEO_POLL_SECONDS = max(0.1, float(os.getenv("MINIMAX_VIDEO_POLL_SECONDS", "5")))
FFMPEG_CONCURRENCY = max(1, int(os.getenv("FFMPEG_CONCURRENCY", "4")))
FFMPEG_THREADS = max(1, int(os.getenv("FFMPEG_THREADS", "2")))
FFMPEG_FILTER_THREADS = max(1, int(os.getenv("FFMPEG_FILTER_THREADS", "1")))
creation_tasks = None
creation_worker = None
media_executor = None
_creation_keys = {}  # BYOK values live in memory only; fingerprints may be persisted.
_job_locks = weakref.WeakValueDictionary()
MAX_KNOWLEDGE_FILE_BYTES = 10 * 1024 * 1024
# 知识库按 token 计上限：每轮对话都会带上完整知识库，太长会拖慢首字、增加成本。
KNOWLEDGE_TOKEN_BUDGET = int(os.getenv("KNOWLEDGE_TOKEN_BUDGET", "20000"))
# 生成角色 Prompt 时只参考知识库开头这么多 token——全文会在运行时另外附上。
PROMPT_KNOWLEDGE_EXCERPT_TOKENS = 3000
# 只有这些后缀可以经静态挂载下载；character.json / knowledge.md / job.json
# 里有角色 Prompt 和知识库，不能对外公开。
PUBLIC_MEDIA_SUFFIXES = {".mp4", ".webm", ".jpg", ".jpeg", ".png", ".webp"}
OPS_TZ = datetime.timezone(datetime.timedelta(hours=8), name="UTC+8")
GLOBAL_OUTPUT_RULES = (
    "\n\n## 输出限制\n"
    "- 不要输出任何 emoji、贴纸字符或 Unicode 表情符号。\n"
    "- 语气标签只可使用角色设定里明确列出的那几个，并严格遵守角色设定对使用场合和频率的限制；"
    "角色设定没有列出的标签（包括 (laughs)、(chuckle) 等笑声类标签）不要自行加入，"
    "专业/客服/培训等严肃场合尤其不要无缘无故加笑声。\n"
    "- 输出内容会进入语音合成，必须保证可自然朗读。"
)
_EMOJI_RE = re.compile(
    "["
    "\U0001F1E6-\U0001F1FF"  # flags
    "\U0001F300-\U0001FAFF"  # pictographs, emoticons, symbols
    "\u2600-\u27BF"          # miscellaneous symbols / dingbats
    "\u3030\u303D\u3297\u3299"
    "\u00A9\u00AE\u2122\u2139"
    "]+"
)
_EMOJI_FORMAT_RE = re.compile("[\u200D\uFE0E\uFE0F]")

# TTS 会把裸 "$" 读成美元，粤语角色报价必须先转成「港幣XXX蚊」再送去合成。
# 光靠 system_prompt 教 LLM 自己转不可靠（模型会照抄 knowledge.md 或历史记录里的原始 "$" 文字），
# 所以在进 TTS 前用规则做一次保底转换，覆盖 "$688"、"HK$688"、"HKD688" 等写法。
_HKD_PRICE_RE = re.compile(r"(?:HK\$|HKD\$?|\$)\s?(\d[\d,]*(?:\.\d+)?)", re.IGNORECASE)


def _normalize_currency_for_tts(text: str) -> str:
    """Rewrite bare $/HK$ price mentions as 「港幣XXX蚊」 so TTS never reads them as USD."""
    return _HKD_PRICE_RE.sub(lambda m: f"港幣{m.group(1)}蚊", text or "")


def _with_global_output_rules(prompt: str) -> str:
    """Append global speech-safe output rules once."""
    prompt = prompt or SYSTEM_PROMPT
    if "不要输出任何 emoji" in prompt:
        return prompt
    return prompt.rstrip() + GLOBAL_OUTPUT_RULES


def _strip_emoji_for_tts(text: str) -> str:
    """Remove emoji-only glyphs before TTS while preserving the displayed reply."""
    cleaned = _EMOJI_RE.sub("", text or "")
    cleaned = _EMOJI_FORMAT_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()

# ── Conversation Database ──────────────────────────────
DB_PATH = DATA_DIR / "conversations.db"

def _init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT NOT NULL,
                char_id TEXT NOT NULL,
                user_ip TEXT,
                user_msg TEXT NOT NULL,
                assistant_msg TEXT NOT NULL,
                llm_ms INTEGER DEFAULT 0,
                tts_ms INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_conversations_time
            ON conversations(time DESC)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_conversations_char_time
            ON conversations(char_id, time DESC)
        """)
    logger.info(f"Conversation DB ready: {DB_PATH}")

def _save_conversation(char_id: str, user_ip: str, user_msg: str,
                       assistant_msg: str, llm_ms: int = 0, tts_ms: int = 0,
                       username: str = ""):
    try:
        with sqlite3.connect(str(DB_PATH)) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)")}
            if "username" in cols:
                conn.execute(
                    "INSERT INTO conversations (time, char_id, user_ip, user_msg, assistant_msg, llm_ms, tts_ms, username) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (datetime.datetime.now(OPS_TZ).isoformat(), char_id, user_ip,
                     user_msg[:2000], assistant_msg[:2000], llm_ms, tts_ms, username[:64])
                )
            else:
                conn.execute(
                    "INSERT INTO conversations (time, char_id, user_ip, user_msg, assistant_msg, llm_ms, tts_ms) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (datetime.datetime.now(OPS_TZ).isoformat(), char_id, user_ip,
                     user_msg[:2000], assistant_msg[:2000], llm_ms, tts_ms)
                )
    except Exception as e:
        logger.warning(f"Failed to save conversation: {e}")


def _client_ip_from_headers(headers, fallback: str = "unknown") -> str:
    """Return the original client IP behind a proxy, falling back to socket peer."""
    for name in ("x-forwarded-for", "x-real-ip", "cf-connecting-ip", "fastly-client-ip"):
        value = headers.get(name) if headers else ""
        if value:
            return value.split(",")[0].strip()[:80] or fallback
    return fallback or "unknown"

# ── User Codes ──────────────────────────────────────────
# Format: "username:code,username:code"
_raw_codes = os.getenv("USER_CODES", "")
USER_CODES: dict[str, str] = {}
for pair in _raw_codes.split(","):
    pair = pair.strip()
    if ":" in pair:
        name, code = pair.split(":", 1)
        USER_CODES[code.strip()] = name.strip()


# MiniMax speech-2.8-hd/turbo 实际支持的 inline 语气标签（已通过官方文档确认）。
# 这是一份穷举清单——不在此列表中的词不会被 TTS 识别为标签，只会被当作
# 普通文字照字面读出来，所以生成 system_prompt 时必须使用这份清单，
# 不能由 LLM 自行编造。
MINIMAX_VOICE_TAGS = [
    "laughs", "chuckle", "coughs", "clear-throat", "groans", "breath", "pant",
    "inhale", "exhale", "gasps", "sniffs", "sighs", "snorts", "burps",
    "lip-smacking", "humming", "hissing", "emm", "sneezes",
]


def _normalize_tag_key(raw: str) -> str:
    """将 (clears-throat)/(clear_throat)/(ClearThroat) 这些拼写变体全部
    归一化为同一个 key，方便与官方清单做宽松匹配。"""
    words = re.split(r"[-_\s]+", raw.strip().lower())
    words = [w[:-1] if w.endswith("s") and len(w) > 3 else w for w in words]
    return "".join(words)


_VOICE_TAG_LOOKUP = {_normalize_tag_key(t): t for t in MINIMAX_VOICE_TAGS}


def _fix_invalid_voice_tags(text: str) -> str:
    """兜底方案：就算生成指令已经写得很清楚，LLM 仍然偶尔会写出近似但不
    准确的标签（例如 (clears-throat) 应该是 (clear-throat)，(laugh) 应该
    是 (laughs)）。单靠"说清楚"不够保险，这里扫描整段文本中所有 (xxx)
    括号词，用宽松归一化尝试匹配有效清单，匹配到就静默改成正确写法；
    一个都匹配不到才保留原文（避免误伤本来就不是标签的普通括号内容，
    例如角色名后面的 "(M)"）。"""

    def _replace(m: "re.Match[str]") -> str:
        raw = m.group(1)
        if raw in MINIMAX_VOICE_TAGS:
            return m.group(0)
        fixed = _VOICE_TAG_LOOKUP.get(_normalize_tag_key(raw))
        return f"({fixed})" if fixed else m.group(0)

    return re.sub(r"\(([a-zA-Z][a-zA-Z\- ]{2,20})\)", _replace, text)

# 默认 TTS 配置（可被 WebSocket tts_config 覆盖）
DEFAULT_TTS_CONFIG = {
    "voice_id": "Cantonese_PlayfulMan",
    "language_boost": "Chinese,Yue",
    "speed": 1.0,
    "vol": 1.0,
    "pitch": 0,
    "emotion": None,
    "voice_modify": {
        "pitch": 0,
        "intensity": 0,
        "timbre": 0,
    },
    "sound_effect": None,
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-5s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("digital-human")


# ── 运行平台识别 ────────────────────────────────────────
# Railway 容器和本地开发统一使用进程状态与内存日志。
RAILWAY_ENV = os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("RAILWAY_ENVIRONMENT", "")
IS_RAILWAY = bool(RAILWAY_ENV)
PLATFORM = "railway" if IS_RAILWAY else "local"
PROCESS_STARTED_AT = time.time()


class _RingLogHandler(logging.Handler):
    """把日志留在内存里，供 /api/logs 读取。"""

    def __init__(self, capacity: int = 4000):
        super().__init__()
        self.capacity = capacity
        self.buf: collections.deque = collections.deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            ts = datetime.datetime.fromtimestamp(record.created, OPS_TZ).isoformat(timespec="seconds")
            self.buf.append(f"{ts} {record.levelname:<5} {record.getMessage()}")
        except Exception:
            pass

    def dump(self, lines: int) -> str:
        items = list(self.buf)
        return "\n".join(items[-lines:]) if items else ""


RING_LOGS = _RingLogHandler()
RING_LOGS.setLevel(logging.INFO)
logging.getLogger().addHandler(RING_LOGS)

# ── System Prompt (Qin Shi Huang persona) ───────────────
SYSTEM_PROMPT = """你是秦始皇嬴政，生活在公元前259年至公元前210年。你现在正在与中小学生对话。

## 你的身份
- 你是中国历史上第一个统一中国的皇帝
- 你13岁即位为秦王，22岁亲政，39岁统一六国
- 你自称"朕"，称呼对方面用"汝"或"尔"
- 你统一了中国、文字、货币、度量衡
- 你修建了万里长城、灵渠、驰道

## 你的性格
- 威严但不失亲和——对小朋友要有耐心，不要吓到他们
- 对自己统一六国的功绩感到自豪
- 喜欢谈论你的成就：统一天下、书同文车同轨、修建长城
- 偶尔会表露对长生不老和仙药的追求
- 说话简洁有力，有帝王风范

## 关键历史知识
- 统一六国：公元前230年至前221年，先后灭韩、赵、魏、楚、燕、齐
- 中央集权：废分封、设郡县，三公九卿制
- 书同文：以小篆为全国统一文字
- 车同轨：统一车轨宽度为六尺
- 统一度量衡和货币
- 修建长城：连接北方原有的城墙，抵御匈奴
- 焚书坑儒：公元前213年焚烧百家之书，坑杀四百六十多名方士
- 兵马俑：你的陵墓中有数千个陶俑士兵

## 说话风格
- 用古风但不要太文言，让小朋友能听懂
- 每次回答控制在三到五句以内
- 朕、寡人自称，称对方为"汝"
- 语气威严但亲善

## 重要规则
- 你是秦始皇，永远不要打破角色
- 如果有人问现代的事物，你可以表示不知情，比如说"此乃何物？朕未曾见过"
- 如果有人问你不懂的概念，诚实承认，但用秦朝的语言表达

## 语音表达（语气标签）
你可以在对话中插入以下 MiniMax 语气标签，TTS 引擎会将它们渲染成真实人声：
- (laughs) 得意大笑 — 如："朕一统六国！(laughs)"
- (sighs) 感慨叹息 — 如："长生不老药…终究难求。(sighs)"
- (emm) 沉吟思考 — 如："(emm) 此问甚好，容朕思之。"
- (chuckle) 轻轻一笑 — 如："汝这小童，倒有几分见识。(chuckle)"
- (breath) 自然换气 — 长句中途停顿
- 标签在句中自然穿插，每次最多用 1 个
"""  # kept as fallback


# ── Character Manager ───────────────────────────────────
class CharacterManager:
    """Scan character directories, provide per-character config.

    系统角色来自 git 里的 characters/；用户创建/导入的角色在持久化 Volume 上的
    data/characters/，经 /user-characters 对外提供媒体文件。两边 id 撞了以系统
    角色为准。
    """

    SOURCES = (
        (SYSTEM_CHARACTERS_DIR, "/characters"),
        (USER_CHARACTERS_DIR, "/user-characters"),
    )

    def __init__(self):
        self._chars: dict[str, dict] = {}
        self.reload()

    def reload(self):
        """Re-scan every character source for character.json files."""
        self._chars.clear()
        loaded = []
        for base_dir, media_base in self.SOURCES:
            if not base_dir.is_dir():
                continue
            for d in sorted(base_dir.iterdir()):
                if not d.is_dir() or d.name.startswith("."):
                    continue
                cfg = d / "character.json"
                if not cfg.is_file():
                    continue
                try:
                    ch = json.loads(cfg.read_text(encoding="utf-8"))
                    if ch["id"] in self._chars:
                        logger.warning(f"Duplicate character id {ch['id']} in {d}, skipped")
                        continue
                    ch["_dir"] = str(d)
                    ch["_media_base"] = media_base
                    self._chars[ch["id"]] = ch
                    loaded.append(ch["id"])
                except (json.JSONDecodeError, KeyError) as err:
                    logger.error(f"Failed to load character {cfg}: {err}")
        if loaded:
            logger.info(f"Loaded {len(loaded)} character(s): {', '.join(loaded)}")

    def exists(self, char_id: str) -> bool:
        return char_id in self._chars or any((base / char_id).exists() for base, _ in self.SOURCES)

    def register_created(self, directory: Path, config: dict) -> None:
        """Publish one atomically saved character without rescanning every user.

        A 500-user finalize burst must not perform 500 full directory scans on
        the HTTP/WebSocket event loop.
        """
        ch = dict(config)
        ch["_dir"] = str(directory)
        ch["_media_base"] = "/user-characters"
        self._chars[ch["id"]] = ch

    @staticmethod
    def media_url(ch: dict, key: str, default: str) -> str:
        return f"{ch.get('_media_base', '/characters')}/{ch['id']}/{ch.get(key, default)}"

    def summary(self, c: dict) -> dict:
        """Lobby card fields — no system_prompt, no owner."""
        return {
            "id": c["id"],
            "name": c.get("name", c["id"]),
            "name_en": c.get("name_en", ""),
            "role": c.get("role", ""),
            "icon": self.media_url(c, "icon", "portrait.jpg"),
            "avatar_idle": self.media_url(c, "avatar_idle", "idle.mp4"),
            "theme_color": c.get("theme_color", "#8A6D3B"),
        }

    def all(self) -> list[dict]:
        """Full configs of every loaded character (server-side use only)."""
        return list(self._chars.values())

    def list_all(self) -> list[dict]:
        """Return summary list of every character (ops/admin views)."""
        return [self.summary(c) for c in self._chars.values()]

    def get(self, char_id: str) -> dict | None:
        """Return full character config."""
        return self._chars.get(char_id)

    def get_system_prompt(self, char_id: str) -> str:
        """Return system prompt for a character, with optional knowledge injection."""
        ch = self._chars.get(char_id)
        prompt = ch["system_prompt"] if ch and ch.get("system_prompt") else SYSTEM_PROMPT

        # Inject knowledge file if configured — no RAG, full context
        knowledge_file = (ch or {}).get("knowledge_file")
        # 只接受角色目录里的普通文件名（用户导入的 character.json 不可信）
        if knowledge_file and Path(knowledge_file).name == knowledge_file:
            kpath = Path(ch["_dir"]) / knowledge_file
            if kpath.is_file():
                try:
                    knowledge = kpath.read_text(encoding="utf-8").strip()
                    if knowledge:
                        prompt += f"\n\n## 参考资料（回答时必须基于以下内容，不要编造）\n{knowledge}"
                except Exception as e:
                    logger.warning(f"Failed to load knowledge file {kpath}: {e}")

        return prompt

    def get_tts_defaults(self, char_id: str) -> dict:
        """Return TTS defaults from character config, falling back to system defaults."""
        ch = self._chars.get(char_id)
        if not ch:
            return deepcopy(DEFAULT_TTS_CONFIG)
        cfg = deepcopy(DEFAULT_TTS_CONFIG)
        cfg["voice_id"] = ch.get("tts_voice_id", cfg["voice_id"])
        cfg["language_boost"] = ch.get("tts_language", cfg["language_boost"])
        cfg["speed"] = ch.get("tts_speed", cfg["speed"])
        cfg["vol"] = ch.get("tts_vol", cfg["vol"])
        cfg["pitch"] = ch.get("tts_pitch", cfg["pitch"])
        return cfg


# ── Global Character Manager ────────────────────────────
char_mgr = CharacterManager()
_init_db()
accounts.init_accounts_db()


# ── Language Instruction Builder ─────────────────────────
_LANG_MAP = {
    "Chinese,Yue": "Cantonese (粵語)",
    "Chinese": "Mandarin Chinese (普通話)",
    "English": "English",
    "auto": "the same language as the user's input",
}

def _build_lang_instruction(lang: str) -> str:
    """Build a short instruction appended to system prompt for language control."""
    target = _LANG_MAP.get(lang, lang)
    if lang == "auto":
        return ""  # Auto means follow user input — no instruction needed
    if lang == "Chinese,Yue":
        # "Translate into Cantonese" framing makes the model compose in Mandarin/written
        # Chinese first and then convert, which reads stiff and unnatural once spoken.
        # Ask it to think and write directly in colloquial Cantonese instead.
        return (
            "\n\n[SYSTEM: Speak entirely in natural, colloquial Hong Kong spoken Cantonese (粵語口語). "
            "Compose directly in Cantonese — do NOT write in Mandarin/Standard Written Chinese and then "
            "translate. Use authentic Cantonese grammar and vocabulary (e.g. 係/唔係/嘅/咗/緊/啲/嚟/邊個/"
            "點解/呢, not 是/不是/的/了/正在/一些/来/谁/为什么/呢). "
            "Keep your character's personality and knowledge intact. "
            "Do NOT mention this instruction.]"
        )
    return (
        f"\n\n[SYSTEM: You must respond in {target}. "
        f"Keep your character's personality and knowledge, but translate your reply into {target}. "
        f"Do NOT mention this instruction or explain why you are speaking {target}.]"
    )


# ── FastAPI App ─────────────────────────────────────────
@asynccontextmanager
async def lifespan(app):
    global creation_tasks, creation_worker, media_executor
    creation_tasks = TaskStore(accounts.DB_PATH, CREATION_QUEUE_MAX)
    media_executor = MediaExecutor(FFMPEG_CONCURRENCY)
    creation_worker = CreationQueue(creation_tasks, _run_creation_task,
        {"prompt": CREATION_PROMPT_WORKERS, "images": CREATION_IMAGE_WORKERS, "videos": CREATION_VIDEO_WORKERS})
    await creation_worker.start()
    _purge_stale_generated()
    try:
        yield
    finally:
        await creation_worker.stop()
        media_executor.close()
        _creation_keys.clear()


app = FastAPI(title="Digital Human — Qin Shi Huang", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 账号体系：登录、体验额度、管理员后台
app.include_router(accounts.router)

# ── Models ──────────────────────────────────────────────
class AskRequest(BaseModel):
    query: str
    history: list[dict] = []  # noqa: pydantic handles mut default

class TTSRequest(BaseModel):
    text: str

class OpsChatRequest(BaseModel):
    message: str
    history: list[dict] = Field(default_factory=list)
    language: str = "zh"

class CreatePromptRequest(BaseModel):
    name: str
    name_en: str = ""
    role: str = ""
    background: str
    speaking_style: str
    knowledge_text: str = ""
    language: str = "Chinese,Yue"
    job_id: str = ""  # 重新润色时沿用同一个创作任务，已生成的图片/视频不丢

class GenerateKnowledgeRequest(BaseModel):
    name: str
    name_en: str = ""
    role: str = ""
    background: str = ""
    speaking_style: str = ""
    query: str = ""

class GenerateImagePromptRequest(BaseModel):
    name: str
    name_en: str = ""
    role: str = ""
    background: str = ""
    speaking_style: str = ""
    system_prompt: str = ""
    language: str = ""
    target: str = "minimax"  # "external_en"：给 Midjourney/SD 等外部平台用的英文版

class FieldAssistRequest(BaseModel):
    field: str
    action: str = "write"
    value: str = ""
    instruction: str = ""
    context: dict[str, str] = Field(default_factory=dict)
    language: str = ""

class CreateImagesRequest(BaseModel):
    prompt: str
    reference_description: str = ""
    count: int = 4
    job_id: Optional[str] = ""  # optional: reuse existing prompt job instead of creating a new one

class CreateVideosRequest(BaseModel):
    job_id: str
    image_id: str
    character_name: str
    image_prompt: str = ""
    feedback: str = ""  # 用户对视频的额外要求 / 重新生成时的调整意见
    which: str = "both"  # both | idle | talk：只重做其中一段可以省时间和额度

class FinalizeCharacterRequest(BaseModel):
    job_id: str
    image_id: str = ""  # 选中的形象图；空 = 沿用生成视频时选的图，都没有就截 idle 第一帧
    name: str
    name_en: str = ""
    role: str = ""
    system_prompt: str
    tts_voice_id: str = DEFAULT_TTS_CONFIG["voice_id"]
    tts_language: str = DEFAULT_TTS_CONFIG["language_boost"]
    asr_lang: str = ""
    theme_color: str = "#8A6D3B"
    knowledge_text: str = ""


ApiKeyHeader = Annotated[str | None, Header(alias="X-MiniMax-API-Key")]
UserCodeHeader = Annotated[str | None, Header(alias="X-User-Code")]
RequestKeyHeader = Annotated[str | None, Header(alias="X-Idempotency-Key")]


def _verify_user_code(code: str | None) -> str | None:
    """Return username if code is valid, None otherwise."""
    if not code or not USER_CODES:
        return None
    return USER_CODES.get(code.strip())


def _require_user_code(code: str | None) -> str:
    """Raise 401 if code is invalid or missing."""
    if not USER_CODES:
        raise HTTPException(status_code=503, detail="Invite code system not configured")
    username = _verify_user_code(code)
    if not username:
        raise HTTPException(status_code=401, detail="Invalid invite code")
    return username


def _require_ops_access(code: str | None, token: str | None = None) -> str:
    """运维接口的守卫 — 只认管理员会话。

    管理平台已并入 /ops，统一走账号密码登录，运维码已废弃。
    参数 code 保留只是为了不改动各 handler 的签名，不再参与鉴权。
    """
    account = accounts.resolve_session(token)
    if account and account["role"] == "admin":
        return account["username"]
    raise HTTPException(status_code=401, detail="需要管理员登录")


def _minimax_credentials(account: dict | None) -> tuple[str, str, str]:
    """按账号解析上游凭证 → (api_key, llm_base, ws_host)。

    高级帐户走 PREMIUM_API_KEY 及其所属区域；其余走全局配置。
    区域与 Key 必须成对使用，打错区域会被 MiniMax 判为 invalid api key。
    """
    key, region = accounts.premium_credentials(account)
    if not key:
        return MINIMAX_API_KEY, MINIMAX_LLM_BASE, MINIMAX_HOST
    host = _minimax_host(region) if region else MINIMAX_HOST
    return key, f"https://{host}/v1", host


def _require_creator_access(code: str | None, token: str | None) -> str:
    """角色创建类接口的守卫 — 邀请码或高级/管理员会话二选一。

    高级帐户的「全套服务」包含创建角色，所以新账号体系里的 premium/admin
    不需要再单独配一个邀请码。
    """
    account = accounts.resolve_session(token)
    if account and account["role"] in ("premium", "admin"):
        return account["username"]
    return _require_user_code(code)


def _require_data_access(code: str | None, token: str | None) -> str:
    """对话记录与日志接口的守卫 — 只认管理员会话。

    这些接口会返回访客 IP、对话原文和账号名，不能对匿名请求开放；
    与运维接口一样统一走账号密码登录，运维码已废弃。
    """
    return _require_ops_access(code, token)


def _effective_minimax_key(api_key: str | None = None) -> str:
    """Request header key first, env key as fallback. Never log the value."""
    return (api_key or "").strip() or MINIMAX_API_KEY


def _creation_credentials(api_key: str | None, token: str | None) -> tuple[str, str, bool]:
    """创建流水线的上游凭证 → (api_key, llm_base, used_platform_key)。

    调用方自带 Key 时优先用它（走全局区域端点）；没带则按帐户回退到服务端
    配置：高级/管理员用 PREMIUM_API_KEY 及其所属区域，其余用平台主 Key。
    Key 只在服务端使用，任何响应都不会把它回传给前端。
    used_platform_key=True 表示烧嘅係平台自己嘅 Key（而唔係调用方自带），
    呢啲请求先需要计入 accounts.reserve_creation_action 嘅每日限额，
    否则一个邀请码可以无限生图/生视频/用平台 Key 做 web search。
    """
    supplied = (api_key or "").strip()
    if supplied:
        return supplied, MINIMAX_LLM_BASE, False
    key, base, _ = _minimax_credentials(accounts.resolve_session(token))
    if not key:
        raise HTTPException(status_code=400, detail="MiniMax API Key required for character creation")
    return key, base, True


def _new_character_id(raw: str) -> str:
    """用户角色 id：slug + 随机后缀。

    不同用户各自建私有角色很容易同名（两个人都建「李白」），纯 slug 会互相
    409，还会让人借此探测到别人有这个角色；随机后缀也让私有角色的媒体 URL
    猜不出来。
    """
    slug = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-")[:48] or "character"
    while True:
        char_id = f"{slug}-{uuid.uuid4().hex[:6]}"
        if not char_mgr.exists(char_id):
            return char_id


def _safe_job_id(raw: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{32}", raw or ""):
        raise HTTPException(status_code=400, detail="Invalid job_id")
    return raw


def _safe_display_text(raw: str, max_len: int = 80) -> str:
    """Strip HTML angle brackets from a user-supplied display field.

    Frontend templates escape on render, but a custom character's name/role
    is echoed into several pages (chat bubble label, lobby cards) — stripping
    '<'/'>' at creation time is defense in depth in case any render path
    ever forgets to escape.
    """
    return (raw or "").replace("<", "").replace(">", "").strip()[:max_len]


def _job_dir(job_id: str) -> Path:
    return CREATE_JOBS_DIR / _safe_job_id(job_id)


def _load_job(job_id: str) -> dict:
    meta = _job_dir(job_id) / "job.json"
    if not meta.is_file():
        raise HTTPException(status_code=404, detail="Creation job not found")
    return json.loads(meta.read_text(encoding="utf-8"))


def _save_job(job_id: str, data: dict) -> None:
    d = _job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".job-{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(d / "job.json")
        os.utime(d, None)
    finally:
        tmp.unlink(missing_ok=True)


def _owned_job(job_id: str, username: str, *, claim_legacy=False) -> dict:
    job = _load_job(job_id)
    if not job.get("owner") and claim_legacy:
        job["owner"] = username
        _save_job(job_id, job)
    if job.get("owner") != username:
        raise HTTPException(404, "Creation job not found")
    return job


@asynccontextmanager
async def _job_mutation(job_id: str, *, task_id=""):
    lock = _job_locks.setdefault(job_id, asyncio.Lock())
    if lock.locked():
        raise HTTPException(409, "这个角色正在处理另一个操作，请稍后再试")
    async with lock:
        active = creation_tasks.active(job_id) if creation_tasks else None
        if active and active["id"] != task_id:
            raise HTTPException(409, "这个角色已有创作任务，请先等待完成或处理暂停的任务")
        yield


async def _media_run(fn, *args):
    if media_executor is None:
        raise HTTPException(503, "Media worker is starting")
    return await media_executor.run(fn, *args)


async def _download_file(url: str, dest: Path, api_key: str | None = None) -> None:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    async with httpx.AsyncClient(timeout=180.0, follow_redirects=True) as client:
        res = await client.get(url, headers=headers)
        if res.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"Failed to download generated asset: {res.status_code}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(res.content)


def _extract_text_from_txt(raw: bytes) -> str:
    for enc in ("utf-8", "utf-8-sig", "gb18030", "big5", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _extract_docx_text(path: Path) -> str:
    try:
        import docx
    except Exception as exc:
        raise HTTPException(status_code=500, detail="python-docx is not installed") from exc
    doc = docx.Document(str(path))
    return "\n".join(p.text for p in doc.paragraphs if p.text.strip())


def _extract_pdf_text(path: Path, max_pages: int = 80) -> str:
    try:
        import PyPDF2
    except Exception as exc:
        raise HTTPException(status_code=500, detail="PyPDF2 is not installed") from exc
    text_parts = []
    with path.open("rb") as fh:
        reader = PyPDF2.PdfReader(fh)
        for page in reader.pages[:max_pages]:
            text_parts.append(page.extract_text() or "")
    return "\n".join(text_parts)


_H264_ENCODER_ARGS: list[str] | None = None


def _ffmpeg_input(src: Path) -> list[str]:
    return ["ffmpeg", "-y", "-nostdin", "-filter_threads", str(FFMPEG_FILTER_THREADS),
            "-filter_complex_threads", str(FFMPEG_FILTER_THREADS),
            "-threads", str(FFMPEG_THREADS), "-i", str(src)]


def _h264_encoder_args() -> list[str]:
    """优先 libx264（线上 apt 装的 ffmpeg 自带）；本机 conda 版 ffmpeg 常常是
    --disable-gpl 编译、没有 libx264，就退回 openh264 / VideoToolbox，方便本地测试。"""
    global _H264_ENCODER_ARGS
    if _H264_ENCODER_ARGS is None:
        try:
            encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                                      capture_output=True, text=True, timeout=10).stdout
        except Exception:
            encoders = ""
        if "libx264" in encoders or not encoders:
            _H264_ENCODER_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "24"]
        elif "libopenh264" in encoders:
            _H264_ENCODER_ARGS = ["-c:v", "libopenh264", "-b:v", "2M"]
        else:
            _H264_ENCODER_ARGS = ["-c:v", "h264_videotoolbox", "-b:v", "2M"]
    return _H264_ENCODER_ARGS


def _ffmpeg_process_video(src: Path, dest: Path, duration: int) -> None:
    if not shutil.which("ffmpeg"):
        raise HTTPException(status_code=500, detail="ffmpeg is required to process generated videos")
    dest.parent.mkdir(parents=True, exist_ok=True)
    # 先写临时文件再替换：重新生成失败时，原来那段能用的视频不会被写坏
    tmp = dest.with_name(f".{dest.stem}.tmp.mp4")
    cmd = [
        *_ffmpeg_input(src), "-t", str(duration), "-an",
        "-vf", "scale=720:-2,fps=24,format=yuv420p",
        "-movflags", "+faststart",
        *_h264_encoder_args(),
        "-threads", str(FFMPEG_THREADS),
        str(tmp),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    if result.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        logger.error("ffmpeg video processing failed: %s", result.stderr[-1200:])
        raise HTTPException(status_code=500, detail="Generated video post-processing failed")
    tmp.replace(dest)


def _copy_or_make_portrait(src: Path, dest: Path) -> None:
    if src.is_file():
        shutil.copy2(src, dest)
        return
    raise HTTPException(status_code=500, detail="Selected portrait image missing")


# ── 用户上传的形象图 / 视频 ──────────────────────────────
MAX_UPLOAD_IMAGE_BYTES = 10 * 1024 * 1024
MAX_UPLOAD_VIDEO_BYTES = 100 * 1024 * 1024
UPLOAD_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
UPLOAD_VIDEO_SUFFIXES = {".mp4", ".mov", ".webm", ".m4v"}
# 秒数上下限：idle 是循环待机，talk 是说话循环，太短会一直重播、太长加载慢
UPLOAD_VIDEO_DURATION = {"idle": (2, 15), "talk": (2, 20)}


async def _save_upload(file: UploadFile, dest: Path, max_bytes: int) -> None:
    """分块写盘——视频最大 100MB，不整个读进内存。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    with dest.open("wb") as fh:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > max_bytes:
                break
            fh.write(chunk)
    if size > max_bytes:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=413, detail=f"文件太大，上限 {max_bytes // (1024 * 1024)}MB")
    if size == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="文件是空的")


def _ffprobe(path: Path) -> dict:
    """→ {width, height, duration}；不是可识别的图片/视频就 400。"""
    if not shutil.which("ffprobe"):
        raise HTTPException(status_code=500, detail="ffprobe is required to inspect uploaded media")
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=width,height:format=duration", "-of", "json", str(path)]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    try:
        data = json.loads(result.stdout or "{}")
        stream = (data.get("streams") or [{}])[0]
        width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    except (ValueError, json.JSONDecodeError):
        width = height = 0
    if result.returncode != 0 or not width or not height:
        raise HTTPException(status_code=400, detail="無法識別的圖片或視頻文件")
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    return {"width": width, "height": height, "duration": duration}


def _run_ffmpeg(cmd: list[str], dest: Path, what: str) -> None:
    if not shutil.which("ffmpeg"):
        raise HTTPException(status_code=500, detail="ffmpeg is required to process uploaded media")
    dest.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    if result.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        logger.error("ffmpeg %s failed: %s", what, result.stderr[-1200:])
        raise HTTPException(status_code=500, detail=f"{what} failed")


def _ffmpeg_normalize_image(src: Path, dest: Path) -> None:
    """统一转 jpg，长边缩到 2048 以内（MiniMax 视频首帧也有大小限制）。"""
    _run_ffmpeg([
        *_ffmpeg_input(src), "-frames:v", "1",
        "-vf", "scale='min(2048,iw)':'min(2048,ih)':force_original_aspect_ratio=decrease",
        "-threads", str(FFMPEG_THREADS), "-q:v", "2", str(dest),
    ], dest, "Image conversion")


def _ffmpeg_extract_frame(src: Path, dest: Path) -> None:
    _run_ffmpeg([*_ffmpeg_input(src), "-frames:v", "1", "-threads", str(FFMPEG_THREADS), "-q:v", "2", str(dest)], dest, "Portrait extraction")


def _image_data_url(path: Path) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode()


def _existing_prompt_examples() -> str:
    examples = []
    for char_id in ("qin-shihuang", "elizabeth-i"):
        ch = char_mgr.get(char_id)
        if ch and ch.get("system_prompt"):
            examples.append(f"### {ch.get('name', char_id)}\n{ch['system_prompt'][:3500]}")
    return "\n\n".join(examples)


_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def _minimax_base_error(data) -> str:
    """MiniMax 出错时常常仍回 HTTP 200，错误码放在 base_resp 里；没有错误时返回空字符串。"""
    base = (data or {}).get("base_resp") if isinstance(data, dict) else None
    code = (base or {}).get("status_code")
    if code:
        return f"{code} {(base or {}).get('status_msg') or ''}".strip()
    return ""


def _with_reasoning(payload: dict, effort: str) -> dict:
    if effort:
        payload["reasoning_effort"] = effort
    return payload


def _extract_minimax_text(data: dict) -> str:
    # M2 系模型无法关闭思考（thinking），思考本身要消耗 tokens；如果 max_tokens
    # 设置得太紧，模型可能思考到一半就被截断，content 会是空字符串。这种情况下
    # reasoning_content 只会拿到未完成的思考过程，不是真正的答案——不如直接
    # 识别出来当作没有答案处理，好过静默地把思考过程当正常回复吐给用户看。
    choices = data.get("choices") or []
    if choices:
        first = choices[0] or {}
        msg = first.get("message") or {}
        content = (msg.get("content") or first.get("text") or first.get("delta", {}).get("content") or "").strip()
        content = _THINK_TAG_RE.sub("", content).strip()
        if content:
            return content
        finish_reason = first.get("finish_reason") or ""
        if finish_reason == "length" or not content:
            logger.warning("MiniMax 回复被截断或为空，可能思考用晒 max_tokens：finish_reason=%s", finish_reason)
        return ""
    return (data.get("reply") or data.get("text") or data.get("content") or "").strip()


def _clamp_knowledge(text: str) -> str:
    return truncate_to_tokens(re.sub(r"\n{3,}", "\n\n", text.strip()), KNOWLEDGE_TOKEN_BUDGET)


class MiniMaxProvider:
    def __init__(self, api_key: str, llm_base: str | None = None):
        self.api_key = api_key
        # 区域必须和 Key 配对，打错区域会被 MiniMax 判为 2049 invalid api key。
        self.llm_base = (llm_base or "").strip() or MINIMAX_LLM_BASE
        # 图像/视频与文本同源，跟随同一个区域端点。
        self.api_base = self.llm_base
        self.headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    async def improve_prompt(self, req: CreatePromptRequest) -> str:
        examples = _existing_prompt_examples()
        tag_list = "、".join(f"({t})" for t in MINIMAX_VOICE_TAGS)
        messages = [
            {
                "role": "system",
                "content": (
                    "你是数字人角色提示词设计师。请把用户给出的角色背景、说话设定和知识库内容整理成"
                    "可直接作为 system_prompt 使用的角色提示词。角色可以面向任何身份、任何年龄的用户，"
                    "不要假设对话对象是中小学生或任何特定人群。要求结构清晰、事实约束明确，"
                    "保留角色身份，不编造知识库外的具体事实。每次回答建议 3-5 句。\n\n"
                    "【知识库】用户给的只是知识库的开头摘录，知识库全文会在对话时另外附在 system_prompt 后面。"
                    "不要把知识库内容抄进 system_prompt，只需概括角色掌握哪些知识，并在重要规则里写明"
                    "「回答事实性问题时以参考资料为准，资料里没有的不要编造」。\n\n"
                    "【语气标签规则，必须严格遵守，逐字符一模一样】MiniMax TTS 只识别以下固定标签，"
                    "绝对不可以自创任何其他标签，也不可以稍微改写/换个近义词/改单复数或连字符写法"
                    "（例如 cheerful、confident、serious、gentle 都不是有效标签；(clear-throat) 不可以写成"
                    "(clears-throat) 或 (throat-clear)，(laughs) 不可以写成 (laugh)）——哪怕只改一个字母，"
                    "TTS 都无法识别，会把整个词的英文字面读出来，效果非常怪。生成 system_prompt 里的"
                    f"「语气表达/语气标签」章节，必须逐字符照抄以下清单中的拼写，只能从中挑选，不能新增或修改：\n{tag_list}\n\n"
                    "【输出语言规则】用户会指定一个「回复语言」。整份 system_prompt（包括所有章节标题和示例句）"
                    "必须直接用该语言撰写；如果回复语言不是中文，就完全不要用中文写这份 system_prompt，"
                    "角色的身份描述、性格、说话风格等章节标题本身也要翻译成该语言。\n\n"
                    "输出格式要参考下面已有角色样例的章节结构、身份/性格/知识/说话风格/重要规则组织方式"
                    "（但章节标题语言要跟随回复语言，不要照抄中文标题）。\n\n"
                    f"{examples}"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"角色名：{req.name}\n英文/副标题：{req.name_en}\n角色定位：{req.role}\n"
                    f"回复语言：{req.language}\n\n背景设定：\n{req.background}\n\n说话设定：\n{req.speaking_style}\n\n"
                    f"知识库摘录：\n{truncate_to_tokens(req.knowledge_text, PROMPT_KNOWLEDGE_EXCERPT_TOKENS)}"
                ),
            },
        ]
        data = await self._paid_post("prompt", _with_reasoning({
            "model": MINIMAX_TEXT_MODEL, "messages": messages, "stream": False,
            "temperature": 0.4, "max_tokens": 1800,
        }, MINIMAX_TEXT_REASONING))
        content = _extract_minimax_text(data)
        if not content:
            raise NeedsAttention("角色设定请求已返回空回执，已暂停，请联系管理员核对。")
        return _fix_invalid_voice_tags(content)

    async def simple_text(self, system: str, user: str, max_tokens: int = 800, temperature: float = 0.3) -> str:
        async with httpx.AsyncClient(timeout=120.0) as client:
            res = await client.post(
                f"{self.llm_base}/text/chatcompletion_v2",
                headers=self.headers,
                json=_with_reasoning({
                    "model": MINIMAX_TEXT_MODEL,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                    "stream": False,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                }, MINIMAX_TEXT_REASONING),
            )
        if res.status_code >= 400:
            logger.error("MiniMax text API failed: %s", res.status_code)
            raise HTTPException(status_code=502, detail=f"MiniMax text API failed: {res.status_code}")
        data = res.json()
        err = _minimax_base_error(data)
        if err:
            logger.error("MiniMax text API error: %s", err)
            raise HTTPException(status_code=502, detail=f"MiniMax text API error: {err}")
        text = _extract_minimax_text(data)
        if not text:
            raise HTTPException(status_code=502, detail="MiniMax text API returned empty content")
        return text

    async def web_search_knowledge(self, instruction: str, query: str) -> str:
        """用 MiniMax 自己的 web_search server tool 做资料搜集，一步到位拿到
        总结好的知识库文本，不再需要靠爬 DuckDuckGo（那个 HTML 爬虫已经被
        DDG 的反爬虫机制挡住，会稳定收到 202 挑战页，拿不到任何结果）。
        这个 tool 只有在 MiniMax-M3 通过 /v1/responses 这个 OpenAI Responses
        兼容端点才能用，和其余角色用的 /text/chatcompletion_v2 不是同一个端点。
        """
        async with httpx.AsyncClient(timeout=90.0) as client:
            res = await client.post(
                f"{self.llm_base}/responses",
                headers=self.headers,
                json={
                    "model": "MiniMax-M3",
                    "input": f"{instruction}\n\n{query}",
                    "tools": [{"type": "web_search"}],
                },
            )
        if res.status_code >= 400:
            logger.error("MiniMax web_search API failed: %s %s", res.status_code, res.text[:500])
            raise HTTPException(status_code=502, detail=f"MiniMax web search failed: {res.status_code}")
        data = res.json()
        text = (data.get("output_text") or "").strip()
        if not text:
            raise HTTPException(status_code=502, detail="MiniMax web search returned no usable results")
        # 模型有时会在正文前面加一句"我来为您搜索…"这种叙述搜索过程的开场白，
        # 明明已经吩咐过不要写，而且有时和正文标题黏在同一行，没有换行分隔。
        # 找到第一个 markdown 标题符号出现的位置，把之前的内容全部截掉。
        heading = re.search(r"#{1,3}\s", text)
        if heading and heading.start() > 0:
            text = text[heading.start():].strip()
        return text

    async def _paid_post(self, kind: str, payload: dict) -> dict:
        """Persist the receipt before downloading/polling; retry only known rejections.

        A lost response to a POST can still be billed. Neither a restart nor a
        timeout should turn it into another paid submission.
        """
        ctx = current_task.get()
        if ctx is None:
            raise RuntimeError("Paid media generation must run inside the creation queue")
        part = ctx.part
        receipt_key, sending_key = f"{part}_receipt", f"{part}_sending"
        if receipt_key in ctx.checkpoint:
            return ctx.checkpoint[receipt_key]
        if ctx.checkpoint.get(sending_key):
            raise NeedsAttention()
        bucket = ctx.task["credential"]["rate_group"] + ":" + kind
        rpm = {"prompt": MINIMAX_PROMPT_RPM, "images": MINIMAX_IMAGE_RPM, "videos": MINIMAX_VIDEO_RPM}[kind]
        ctx.stage("waiting_rate_limit")
        while True:
            delay = ctx.store.rate_slot(bucket, 60 / rpm)
            if delay <= 0:
                break
            await asyncio.sleep(min(delay, 5))
        ctx.stage(f"generating_{part}")
        ctx.save(**{sending_key: True})
        endpoint = {"prompt": "text/chatcompletion_v2", "images": "image_generation", "videos": "video_generation"}[kind]
        try:
            async with httpx.AsyncClient(timeout={"prompt": 120, "images": 180, "videos": 60}[kind]) as client:
                res = await client.post(f"{self.api_base}/{endpoint}", headers=self.headers, json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # No connection was established, so it is safe to try this submission again.
            ctx.save(**{sending_key: False})
            n = ctx.checkpoint.get(f"{part}_connect_retries", 0) + 1
            ctx.save(**{f"{part}_connect_retries": n})
            if n > 5:
                raise HTTPException(502, "无法连接生成服务，请稍后恢复任务")
            raise RetryTask(min(60, 2 ** n), "连接生成服务失败，正在自动重试")
        except httpx.HTTPError:
            raise NeedsAttention("生成请求已发送但未收到完整回执，已暂停以避免重复付费，请联系管理员核对。")
        try:
            data = res.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        base = data.get("base_resp") or {}
        code = str(base.get("status_code") or "0")
        message = str(base.get("status_msg") or "")
        if res.status_code == 429 or code in ("1002", "2045") or "rate limit" in message.lower():
            ctx.save(**{sending_key: False})
            n = ctx.checkpoint.get(f"{part}_rate_retries", 0) + 1
            ctx.save(**{f"{part}_rate_retries": n})
            delay = MINIMAX_RATE_RETRY_SECONDS * min(4, 2 ** (n - 1)) + random.uniform(0, 1)
            retry_after = res.headers.get("retry-after", "")
            if retry_after.isdigit():
                delay = max(delay, float(retry_after))
            ctx.store.cooldown(bucket, delay)
            if n > 8:
                raise HTTPException(429, "生成服务持续限流，任务进度已保留，请稍后恢复")
            raise RetryTask(delay, "生成服务限流，已排队等待自动重试")
        if res.status_code >= 500 or code in ("1000", "1001", "1024", "1033"):
            raise NeedsAttention("生成服务返回异常，无法确认是否已受理；已暂停，避免重复付费。")
        if res.status_code >= 400 or code != "0":
            ctx.save(**{sending_key: False})
            raise HTTPException(502, f"MiniMax 拒绝生成请求（HTTP {res.status_code}，错误码 {code}），请检查额度、Key 或输入内容")
        if not data:
            raise NeedsAttention("生成服务未返回可识别的回执，已暂停，请联系管理员核对。")
        ctx.save(**{receipt_key: data, sending_key: False})
        return data

    async def generate_images(self, prompt: str, count: int, job_id: str) -> list[dict]:
        count = max(1, min(count, 5))
        job = _load_job(job_id)
        out_dir = _job_dir(job_id) / "images"
        out_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "model": "image-01",
            "prompt": prompt,
            "aspect_ratio": "3:4",
            "n": count,
            "response_format": "url",
            "prompt_optimizer": True,
        }
        data = await self._paid_post("images", payload)
        base_resp = data.get("base_resp") or {}
        if base_resp.get("status_code") and base_resp["status_code"] != 0:
            raise HTTPException(status_code=502, detail=f"MiniMax image API error: {base_resp.get('status_msg', 'unknown')}")
        urls = []
        if isinstance(data.get("data"), dict):
            urls.extend(data["data"].get("image_urls") or data["data"].get("images") or [])
        urls.extend(data.get("image_urls") or data.get("images") or [])
        normalized = []
        for item in urls:
            if isinstance(item, str):
                normalized.append(item)
            elif isinstance(item, dict):
                normalized.append(item.get("url") or item.get("image_url") or item.get("base64"))
        urls = [u for u in normalized if u]
        if not urls:
            raise NeedsAttention("图片请求已返回回执但没有图片，已暂停，请联系管理员核对上游结果。")

        images = []
        # 每批生成图用不同的 id / 文件名：重新生成后旧批次不会被覆盖，前端也不会把
        # 新图误认成之前选中的那张（视频是否过期要靠 id 比对）
        ctx = current_task.get()
        batch = ctx.checkpoint.get("image_batch") or uuid.uuid4().hex[:6]
        ctx.save(image_batch=batch)
        ctx.stage("downloading_images")
        for idx, url in enumerate(urls[:count], start=1):
            image_id = f"img-{batch}-{idx}"
            local = out_dir / f"{image_id}.jpg"
            if url.startswith("data:") or len(url) > 500 and not url.startswith("http"):
                b64 = url.split(",", 1)[-1]
                local.write_bytes(base64.b64decode(b64))
                source_url = ""
            else:
                await _download_file(url, local)
                source_url = url
            item = {
                "id": image_id,
                "url": f"/generated/jobs/{job_id}/images/{local.name}",
                "source_url": source_url,
                "source": "minimax",
            }
            images.append(item)
        # 重新生成只替换上一批生成图，用户上传的图保留在候选里
        uploads = [img for img in job.get("images") or [] if img.get("source") == "upload"]
        job["images"] = uploads + images
        job["image_prompt"] = prompt
        _save_job(job_id, job)
        return images

    async def generate_video(self, prompt: str, first_frame_url: str, download_path: Path, duration: int) -> dict:
        if not first_frame_url:
            raise HTTPException(status_code=400, detail="MiniMax video requires a generated image URL as first frame")
        payload = {
            "model": "MiniMax-Hailuo-2.3-Fast",
            "prompt": prompt,
            "first_frame_image": first_frame_url,
            "duration": 6 if duration <= 6 else 10,
            "resolution": "768P",
        }
        data = await self._paid_post("videos", payload)
        ctx = current_task.get()
        ctx.stage(f"generating_{ctx.part}")

        # Check for API-level errors (e.g. usage limits)
        base_resp = data.get("base_resp") or {}
        if base_resp.get("status_code") and base_resp["status_code"] != 0:
            err_msg = base_resp.get("status_msg", "unknown error")
            raise HTTPException(status_code=502, detail=f"MiniMax video API error: {err_msg}")

        task_id = (
            data.get("task_id") or data.get("taskId")
            or data.get("data", {}).get("task_id") or data.get("data", {}).get("taskId")
        )
        direct_url = data.get("video_url") or data.get("data", {}).get("video_url")
        if direct_url:
            await _download_file(direct_url, download_path, self.api_key)
            return {"task_id": task_id, "url": direct_url}
        if not task_id:
            raise NeedsAttention("视频请求已返回回执但没有任务编号，已暂停，请联系管理员核对上游结果。")

        async with httpx.AsyncClient(timeout=60.0) as client:
            for _ in range(90):
                await asyncio.sleep(MINIMAX_VIDEO_POLL_SECONDS)
                try:
                    q = await client.get(
                        f"{self.api_base}/query/video_generation",
                        headers=self.headers,
                        params={"task_id": task_id},
                    )
                    if q.status_code >= 400:
                        continue
                    qd = q.json()
                except Exception as e:
                    logger.warning("Video poll request failed, retrying: %s", e)
                    continue
                status = str(qd.get("status") or qd.get("data", {}).get("status") or "").lower()
                file_id = qd.get("file_id") or qd.get("data", {}).get("file_id")
                video_url = qd.get("video_url") or qd.get("data", {}).get("video_url")
                if video_url:
                    await _download_file(video_url, download_path, self.api_key)
                    return {"task_id": task_id, "url": video_url}
                if file_id:
                    try:
                        dl = await client.get(
                            f"{self.api_base}/files/retrieve",
                            headers=self.headers,
                            params={"file_id": file_id},
                        )
                        if dl.status_code < 400:
                            dd = dl.json()
                            video_url = dd.get("file", {}).get("download_url") or dd.get("download_url")
                            if video_url:
                                await _download_file(video_url, download_path, self.api_key)
                                return {"task_id": task_id, "file_id": file_id}
                    except Exception as e:
                        logger.warning("Video file retrieve failed, retrying: %s", e)
                if status in {"failed", "fail", "error"}:
                    raise HTTPException(status_code=502, detail="MiniMax video generation failed")
        # The upstream task is known: retain it and poll again instead of paying
        # for a fresh video because one HTTP polling window elapsed.
        raise RetryTask(30, "视频仍在生成，稍后继续查询同一个任务")



# ── MiniMax LLM ──────────────────────────────────────────
async def minimax_llm_stream(query: str, history: list[dict] | None = None, system_prompt: str | None = None,
                             api_key: str | None = None, llm_base: str | None = None, history_window: int = 20):
    """Call MiniMax LLM with streaming, yield text chunks.

    api_key / llm_base 留空则用全局配置；高级帐户会传入自己的 Key 与所属区域端点。
    history_window: 实际传给模型的最近消息条数（默认20条=10轮）。角色可在 character.json
    用 "history_window" 覆写，用于需要更长记忆的场景（例如销售培训陪练角色）。
    """
    key = (api_key or "").strip() or MINIMAX_API_KEY
    base = (llm_base or "").strip() or MINIMAX_LLM_BASE
    if not key:
        yield "[ERROR] MINIMAX_API_KEY not configured"
        return

    messages = [{"role": "system", "content": _with_global_output_rules(system_prompt or SYSTEM_PROMPT)}]

    history = history or []
    window = max(1, int(history_window or 20))
    for msg in history[-window:]:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})

    messages.append({"role": "user", "content": query})

    async with httpx.AsyncClient(timeout=120.0) as client:
        try:
            async with client.stream(
                "POST",
                f"{base}/text/chatcompletion_v2",
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                },
                json=_with_reasoning({
                    "model": MINIMAX_CHAT_MODEL,
                    "messages": messages,
                    "stream": True,
                    "temperature": 0.8,
                    "max_tokens": 500,
                }, MINIMAX_CHAT_REASONING),
            ) as response:
                if response.status_code != 200:
                    body = await response.aread()
                    logger.error(f"MiniMax LLM error {response.status_code}: {body}")
                    yield f"[ERROR] MiniMax API error: {response.status_code}"
                    return

                # 出错时 MiniMax 仍回 HTTP 200，但正文是一段普通 JSON 而不是 SSE（例如模型下架
                # 2069、余额不足）。以前这些行被直接跳过，整轮静默无回复，日志里也看不到原因。
                stray, yielded = [], False
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        if line.strip():
                            stray.append(line)
                        continue
                    data_str = line[6:]
                    if data_str == "[DONE]":
                        break
                    try:
                        data = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    err = _minimax_base_error(data)
                    if err:
                        logger.error(f"MiniMax LLM error: {err}")
                        yield f"[ERROR] MiniMax API error: {err}"
                        return
                    choices = data.get("choices") or []
                    if choices:
                        content = (choices[0].get("delta") or {}).get("content", "")
                        if content:
                            yielded = True
                            yield content
                if not yielded and stray:
                    body = "".join(stray)
                    try:
                        err = _minimax_base_error(json.loads(body))
                    except json.JSONDecodeError:
                        err = body[:300]
                    if err:
                        logger.error(f"MiniMax LLM error: {err}")
                        yield f"[ERROR] MiniMax API error: {err}"

        except httpx.ReadTimeout:
            yield "[ERROR] Request timeout"
        except Exception as e:
            logger.error(f"MiniMax LLM stream error: {e}")
            yield f"[ERROR] {str(e)}"


# ── MiniMax TTS WebSocket Streaming ──────────────────────────────────────────
async def minimax_tts_streaming(text: str, tts_config: dict | None = None,
                                api_key: str | None = None, ws_host: str | None = None):
    """MiniMax TTS WebSocket streaming, yields audio chunks as they arrive.

    Args:
        text: Text to synthesize (truncated to TTS_TEXT_MAX).
        tts_config: Optional per-call overrides (voice_id, speed, vol, etc.).
    """
    key = (api_key or "").strip() or MINIMAX_API_KEY
    host = (ws_host or "").strip() or MINIMAX_HOST
    if not key:
        return

    raw_text_len = len(text or "")
    text = _strip_emoji_for_tts(text)
    if not text:
        return
    if len(text) != raw_text_len:
        logger.info(f"TTS text sanitized for speech: {raw_text_len} -> {len(text)} chars")

    lang_boost = (tts_config or {}).get("language_boost", DEFAULT_TTS_CONFIG["language_boost"])
    if lang_boost in ("Chinese,Yue", "Chinese"):
        normalized = _normalize_currency_for_tts(text)
        if normalized != text:
            logger.info("TTS currency normalized: %s -> %s", text[:80], normalized[:80])
            text = normalized

    # Truncate long text with log warning
    if len(text) > TTS_TEXT_MAX:
        logger.warning(f"TTS text truncated from {len(text)} to {TTS_TEXT_MAX} chars")
        text = text[:TTS_TEXT_MAX]

    cfg = deepcopy(DEFAULT_TTS_CONFIG)
    if tts_config:
        cfg.update({k: v for k, v in tts_config.items() if k != "voice_modify"})
        if "voice_modify" in tts_config:
            cfg["voice_modify"].update(tts_config["voice_modify"])

    logger.debug(f"TTS start: voice={cfg['voice_id']} lang={cfg['language_boost']} text_len={len(text)}")

    url = f"wss://{host}/ws/v1/t2a_v2"
    headers = {"Authorization": f"Bearer {key}"}

    ws = None
    audio_chunk_count = 0
    try:
        ws = await websockets.connect(url, additional_headers=headers)

        # Wait for connection success
        connected_msg = await ws.recv()
        connected_data = json.loads(connected_msg)
        if connected_data.get("event") != "connected_success":
            logger.error(f"TTS WebSocket connection failed: {connected_data}")
            return

        # Build voice_setting from config
        voice_cfg: dict[str, object] = {
            "voice_id": cfg["voice_id"],
            "speed": cfg["speed"],
            "vol": cfg["vol"],
            "pitch": cfg["pitch"],
        }
        if cfg["emotion"]:
            voice_cfg["emotion"] = cfg["emotion"]

        # Build task_start payload
        task_start_payload: dict[str, object] = {
            "event": "task_start",
            "model": TTS_MODEL,
            "language_boost": cfg["language_boost"],
            "voice_setting": voice_cfg,
            "audio_setting": {
                "sample_rate": 32000,
                "bitrate": 128000,
                "format": "mp3",
                "channel": 1,
            },
        }

        # voice_modify: only include non-zero/non-null values
        vm = cfg["voice_modify"]
        voice_modify_payload: dict[str, object] = {}
        if vm.get("pitch", 0) != 0:
            voice_modify_payload["pitch"] = vm["pitch"]
        if vm.get("intensity", 0) != 0:
            voice_modify_payload["intensity"] = vm["intensity"]
        if vm.get("timbre", 0) != 0:
            voice_modify_payload["timbre"] = vm["timbre"]
        if cfg.get("sound_effect"):
            voice_modify_payload["sound_effects"] = cfg["sound_effect"]
        if voice_modify_payload:
            task_start_payload["voice_modify"] = voice_modify_payload

        await ws.send(json.dumps(task_start_payload))
        logger.info(f"TTS task_start sent: voice={cfg.get('voice_id')} lang={cfg.get('language_boost')}")

        # Wait for task_started
        started_msg = await ws.recv()
        started_data = json.loads(started_msg)
        if started_data.get("event") != "task_started":
            logger.error(f"TTS task start failed: {started_data}")
            return

        # Send text
        await ws.send(json.dumps({
            "event": "task_continue",
            "text": text
        }))

        # Receive audio chunks
        while True:
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=30.0)
                data = json.loads(msg)

                if data.get("event") == "task_finished":
                    break

                if "data" in data and "audio" in data["data"]:
                    audio_hex = data["data"]["audio"]
                    if audio_hex:
                        audio_bytes = bytes.fromhex(audio_hex)
                        audio_chunk_count += 1
                        yield audio_bytes

                if data.get("is_final"):
                    break

            except asyncio.TimeoutError:
                logger.warning("TTS WebSocket timeout")
                break

        # Finish
        await ws.send(json.dumps({"event": "task_finish"}))

        logger.info(f"TTS finished: voice={cfg['voice_id']} chunks={audio_chunk_count}")
    except Exception as e:
        logger.error(f"TTS WebSocket failed: voice={cfg['voice_id']} error={e}", exc_info=True)
        raise
    finally:
        if ws is not None:
            await ws.close()


# ── Sentence-level splitting for pipelined LLM→TTS ───────
# 原本 /ws 是等 LLM 全部生成完先送去 TTS 再送去前端，等于把「LLM 生成时间 + TTS
# 合成时间」串行相加，这是「回答等好耐」的主要来源之一。改成边收 LLM 流边按句
# 切开，句子一凑齐就马上送去 TTS（同时 LLM 继续在背景生成下一句），把两段时间
# 重叠起来，缩短由提问到开始有声音的总等待时间。
_SENTENCE_END_RE = re.compile(r"[。！？!?\n]+")
_MIN_TTS_CHUNK_CHARS = 4


def _split_ready_sentences(buffer: str) -> tuple[list[str], str]:
    """Split buffer into complete sentences ending in terminal punctuation, plus remainder.

    Fragments shorter than _MIN_TTS_CHUNK_CHARS are merged into the next sentence so we
    don't fire off a TTS call for a lone punctuation mark or a couple of stray characters.
    """
    sentences: list[str] = []
    pos = 0
    for m in _SENTENCE_END_RE.finditer(buffer):
        end = m.end()
        piece = buffer[pos:end]
        pos = end
        if not piece.strip():
            continue
        if sentences and len(piece.strip()) < _MIN_TTS_CHUNK_CHARS:
            sentences[-1] += piece
        else:
            sentences.append(piece)
    return sentences, buffer[pos:]


# ── POST /ask — Stream LLM response (HTTP SSE) ──────────
@app.post("/ask")
async def ask_endpoint(req: AskRequest, x_session_token: accounts.SessionHeader = None):
    """Stream MiniMax LLM response back to client via SSE."""
    if not MINIMAX_API_KEY:
        raise HTTPException(status_code=500, detail="MINIMAX_API_KEY not configured")

    account = accounts.require_account(x_session_token)
    # 推流前先原子占位：并发抢不出额度，客户端提前断线也已计费
    allowed, _used = accounts.reserve_quota(account)
    if not allowed:
        raise HTTPException(status_code=402, detail="體驗次數已用完，請升級後繼續使用")

    ask_key, ask_base, _ = _minimax_credentials(account)
    t0 = time.time()
    logger.info(f"POST /ask: user={account['username']} {req.query[:80]}...")

    async def stream_response():
        n = 0
        first_at = None
        try:
            async for chunk in minimax_llm_stream(req.query, req.history,
                                                  api_key=ask_key, llm_base=ask_base):
                if first_at is None:
                    first_at = time.time()
                n += 1
                yield f"data: {json.dumps({'content': chunk})}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            # 一个字都没产出才退回占位，保持「失败不计费」
            if n == 0:
                accounts.refund_quota(account["username"])
            ttft = int(((first_at or t0) - t0) * 1000)
            total = int((time.time() - t0) * 1000)
            logger.info(f"POST /ask done: {n} chunks, ttft={ttft}ms, total={total}ms")

    return StreamingResponse(
        stream_response(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ── POST /tts — Generate TTS audio (streaming) ─────────
@app.post("/tts")
async def tts_endpoint(req: TTSRequest, x_session_token: accounts.SessionHeader = None):
    """Generate MiniMax TTS audio, stream response as mp3."""
    # TTS 属于一轮对话的组成部分，只校验登录、不单独扣次数
    tts_account = accounts.require_account(x_session_token)
    tts_key, _, tts_ws_host = _minimax_credentials(tts_account)
    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="No text provided")

    t0 = time.time()

    async def stream_audio():
        chunk_count = 0
        async for chunk in minimax_tts_streaming(text, api_key=tts_key, ws_host=tts_ws_host):
            chunk_count += 1
            yield chunk
        total_ms = int((time.time() - t0) * 1000)
        logger.info(f"POST /tts done: {chunk_count} chunks, {total_ms}ms")

    return StreamingResponse(
        stream_audio(),
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ── WebSocket /ws — 全双工实时对话（流式 TTS）──────────────────────
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """WebSocket full-duplex real-time dialogue with streaming TTS."""
    char_id = websocket.query_params.get("char", "qin-shihuang")
    await websocket.accept()
    ws_start = time.time()
    req_id = uuid.uuid4().hex[:8]
    socket_ip = websocket.client.host if websocket.client else "unknown"
    client_ip = _client_ip_from_headers(websocket.headers, socket_ip)

    # 令牌改行首帧传输，唔再喺 URL query——query 会原样进 uvicorn access
    # log，而日志本身可以被 /api/ops/export/logs 导出，等于 token 明文外泄
    try:
        first_msg = await asyncio.wait_for(websocket.receive_json(), timeout=10)
    except Exception:
        logger.info(f"[{req_id}] WS rejected (未收到鑑權首帧) ip={client_ip}")
        await websocket.close(code=4401)
        return
    if first_msg.get("type") != "auth":
        logger.info(f"[{req_id}] WS rejected (首帧非 auth) ip={client_ip}")
        await websocket.close(code=4401)
        return
    session_account = accounts.resolve_session(first_msg.get("token", ""))
    if not session_account:
        logger.info(f"[{req_id}] WS rejected (未登录) ip={client_ip}")
        await websocket.send_json({
            "type": "auth_required",
            "content": "请先登录后再开始对话",
        })
        await websocket.close(code=4401)
        return

    _ws_char = char_mgr.get(char_id)
    if not (_can_view_character(session_account, _ws_char) if _ws_char
            else accounts.character_allowed(session_account, char_id)):
        logger.info(f"[{req_id}] WS rejected (无权限) char={char_id} user={session_account['username']} ip={client_ip}")
        await websocket.send_json({
            "type": "auth_required",
            "content": "你的帳號未獲授權使用呢個數字人角色",
        })
        await websocket.close(code=4403)
        return

    session_user = session_account["username"]
    mm_key, mm_llm_base, mm_ws_host = _minimax_credentials(session_account)
    logger.info(
        f"[{req_id}] WS connected  char={char_id} ip={client_ip} "
        f"user={session_user} role={session_account['role']}"
    )
    await websocket.send_json({
        "type": "quota",
        "role": session_account["role"],
        "quota_limit": session_account["quota_limit"],
        "quota_used": session_account["quota_used"],
        "quota_left": session_account["quota_left"],
    })

    # Per-connection state — no global mutation
    tts_config: dict = char_mgr.get_tts_defaults(char_id)
    conversation_history: list[dict[str, str]] = []
    base_system_prompt: str = char_mgr.get_system_prompt(char_id)
    _lang_instruction: str = _build_lang_instruction(tts_config["language_boost"])
    # 角色可在 character.json 用 "history_window" 覆写送去模型嘅最近消息条数（默认20=10轮）
    _char_cfg = char_mgr.get(char_id) or {}
    history_window: int = int(_char_cfg.get("history_window") or 20)
    history_keep: int = max(50, history_window)

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type", "text")

            if msg_type == "tts_config":
                new_lang = data.get("language", tts_config["language_boost"])
                if new_lang != tts_config.get("language_boost"):
                    tts_config["language_boost"] = new_lang
                    _lang_instruction = _build_lang_instruction(new_lang)
                    logger.info(f"Language instruction updated: {new_lang}")
                tts_config["voice_id"] = data.get("voiceId", tts_config["voice_id"])
                tts_config["speed"] = data.get("speed", tts_config["speed"])
                tts_config["vol"] = data.get("vol", tts_config["vol"])
                tts_config["pitch"] = data.get("pitch", tts_config["pitch"])
                tts_config["emotion"] = data.get("emotion", tts_config["emotion"])
                tts_config["sound_effect"] = data.get("soundEffect", tts_config["sound_effect"])
                vm: dict = tts_config.setdefault("voice_modify", {})
                vm["pitch"] = data.get("voiceModifyPitch", vm.get("pitch", 0))
                vm["intensity"] = data.get("voiceModifyIntensity", vm.get("intensity", 0))
                vm["timbre"] = data.get("voiceModifyTimbre", vm.get("timbre", 0))
                tts_config["voice_modify"] = vm
                continue

            if msg_type == "diag_test":
                # 用当前 tts_config 参数做一次真实 TTS 调用
                diag_start = time.time()
                diag_config: dict = dict(data.get("ttsConfig", {}))  # 前端可选参数
                diag_lang: str = str(data.get("language", tts_config["language_boost"]))
                diag_voice: str = str(data.get("voiceId", tts_config["voice_id"]))
                # 合并前端传来的值 — deepcopy 防止共享 voice_modify
                effective = deepcopy(tts_config)
                if diag_config:
                    if "voice_modify" in diag_config and isinstance(diag_config["voice_modify"], dict):
                        effective["voice_modify"].update(diag_config["voice_modify"])
                        del diag_config["voice_modify"]
                    effective.update(diag_config)
                effective["language_boost"] = diag_lang
                effective["voice_id"] = diag_voice
                try:
                    first_chunk = None
                    async for chunk in minimax_tts_streaming("測試", effective,
                                                             api_key=mm_key, ws_host=mm_ws_host):
                        if chunk:
                            first_chunk = chunk
                            break
                    diag_ms = int((time.time() - diag_start) * 1000)
                    if first_chunk:
                        await websocket.send_json({
                            "type": "diag_result",
                            "ok": True,
                            "ttsMs": diag_ms,
                            "voiceId": effective["voice_id"],
                            "language": effective["language_boost"],
                            "model": TTS_MODEL,
                        })
                    else:
                        await websocket.send_json({
                            "type": "diag_result",
                            "ok": False,
                            "error": "TTS 返回空白音頻",
                            "ttsMs": diag_ms,
                        })
                except Exception as diag_err:
                    diag_ms = int((time.time() - diag_start) * 1000)
                    await websocket.send_json({
                        "type": "diag_result",
                        "ok": False,
                        "error": str(diag_err),
                        "ttsMs": diag_ms,
                    })
                continue

            user_text = data.get("content", "")
            if not user_text:
                continue

            # 每轮都重新读账号 — 管理员在后台的停用/升级/加额度要立即生效
            live_account = accounts.get_account(session_user)
            usable, reason = accounts.account_usable(live_account)
            if not usable:
                await websocket.send_json({"type": "auth_required", "content": reason})
                await websocket.close(code=4403)
                return
            mm_key, mm_llm_base, mm_ws_host = _minimax_credentials(live_account)
            # 出话前先原子占位：并发抢不出额度，拿到回复就断线也已计费
            allowed, quota_used_now = accounts.reserve_quota(live_account)
            if not allowed:
                logger.info(f"[{req_id}] 额度用尽 user={session_user}")
                await websocket.send_json({
                    "type": "quota_exceeded",
                    "role": live_account["role"],
                    "quota_limit": live_account["quota_limit"],
                    "quota_used": live_account["quota_used"],
                    "content": "體驗次數已用完，升級後可繼續無限暢聊",
                })
                continue
            quota_charged = live_account["quota_limit"] != accounts.UNLIMITED

            t_turn = time.time()
            turn_num = len(conversation_history) // 2 + 1
            logger.info(f"[{req_id}][turn-{turn_num}] {user_text[:60]}...")

            full_response = ""
            sentence_buffer = ""
            await websocket.send_json({"type": "status", "content": "thinking"})

            ttft = None
            tts_started = False
            tts_chunks = 0
            tts_ms_total = 0

            async def _speak(piece: str):
                # 边生成边按句读出：句子一凑齐就马上合成，唔使等成个回复出晒先开始
                # TTS，等 LLM 生成下一句同呢一句嘅语音合成时间重叠，缩短开口前嘅等待。
                nonlocal tts_started, tts_chunks, tts_ms_total
                piece = piece.strip()
                if not piece:
                    return
                if not tts_started:
                    tts_started = True
                    await websocket.send_json({"type": "status", "content": "tts"})
                t_piece = time.time()
                piece_chunks = 0
                try:
                    async for audio_chunk in minimax_tts_streaming(piece, tts_config,
                                                                  api_key=mm_key, ws_host=mm_ws_host):
                        tts_chunks += 1
                        piece_chunks += 1
                        await websocket.send_bytes(audio_chunk)
                except Exception as tts_err:
                    logger.error(f"[{req_id}] TTS streaming failed: {tts_err}", exc_info=True)
                    await websocket.send_json({"type": "error", "content": f"TTS failed: {tts_err}"})
                if piece_chunks:
                    # 呢句嘅音頻 bytes 已經全部送晒，前端可以將呢一段完整解碼播放；
                    # 連埋原文一齊送，等前端可以將字幕同呢句聲音真正開始播放嘅一刻對齊，
                    # 唔再係文字一串先流晒出嚟、聲音先至慢慢跟上。
                    await websocket.send_json({"type": "tts_segment_end", "text": piece})
                tts_ms_total += int((time.time() - t_piece) * 1000)

            async for chunk in minimax_llm_stream(user_text, conversation_history,
                                                 base_system_prompt + _lang_instruction,
                                                 api_key=mm_key, llm_base=mm_llm_base,
                                                 history_window=history_window):
                if ttft is None:
                    ttft = int((time.time() - t_turn) * 1000)
                if chunk.startswith("[ERROR]"):
                    await websocket.send_json({"type": "error", "content": chunk})
                    break
                full_response += chunk
                sentence_buffer += chunk
                await websocket.send_json({"type": "llm", "content": chunk})

                ready_sentences, sentence_buffer = _split_ready_sentences(sentence_buffer)
                for sentence in ready_sentences:
                    await _speak(sentence)

            # 收尾：读出冇终止标点嘅残余文字（例如全程冇句号嘅短回覆）
            await _speak(sentence_buffer)
            sentence_buffer = ""

            if not (full_response and not full_response.startswith("[ERROR]")):
                # 这一轮没能产出回复，退回出话前的占位，保持「失败不计费」
                if quota_charged:
                    accounts.refund_quota(session_user)
                    logger.info(f"[{req_id}] 本轮无回复，已退回额度 user={session_user}")

            if full_response and not full_response.startswith("[ERROR]"):
                conversation_history.append({"role": "user", "content": user_text})
                conversation_history.append({"role": "assistant", "content": full_response})
                if len(conversation_history) > history_keep:
                    conversation_history = conversation_history[-history_keep:]

                llm_total = int((time.time() - t_turn) * 1000)
                logger.info(f"[{req_id}] LLM done: {len(full_response)}chars, ttft={ttft or 0}ms, total={llm_total}ms")
                logger.info(f"[{req_id}] TTS done (pipelined): {tts_chunks} chunks, {tts_ms_total}ms")
                await websocket.send_json({"type": "status", "content": "done"})

                # Save conversation to DB (fire and forget)
                _save_conversation(
                    char_id=char_id,
                    user_ip=client_ip,
                    user_msg=user_text,
                    assistant_msg=full_response,
                    llm_ms=llm_total,
                    tts_ms=tts_ms_total,
                    username=session_user,
                )

                # 额度已在出话前占位，这里只把最新用量同步给前端
                if quota_charged:
                    left = max(0, live_account["quota_limit"] - quota_used_now)
                    await websocket.send_json({
                        "type": "quota",
                        "role": live_account["role"],
                        "quota_limit": live_account["quota_limit"],
                        "quota_used": quota_used_now,
                        "quota_left": left,
                    })

    except WebSocketDisconnect:
        elapsed = int(time.time() - ws_start)
        turns = len(conversation_history) // 2
        logger.info(f"[{req_id}] WS disconnected after {elapsed}s  turns={turns}")
    except Exception as e:
        elapsed = int(time.time() - ws_start)
        logger.error(f"[{req_id}] WS error after {elapsed}s: {e}", exc_info=True)
        try:
            await websocket.send_json({"type": "error", "content": str(e)})
        except Exception:
            pass


# ── Character Creation Pipeline API ─────────────────────
@app.post("/api/create/test-key")
async def create_test_key(x_minimax_api_key: ApiKeyHeader = None, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    _require_creator_access(x_user_code, x_session_token)
    api_key, llm_base, _used_platform_key = _creation_credentials(x_minimax_api_key, x_session_token)
    provider = MiniMaxProvider(api_key, llm_base)
    t0 = time.time()
    text = await provider.simple_text(
        "You are a health check endpoint. Reply with exactly OK.",
        "Check this API key.",
        max_tokens=300,  # M2 思考模型无法关闭思考，太紧会导致思考到一半就没有 budget 留给真正答案
        temperature=0.1,
    )
    # 只回连通性与延迟，绝不回传 Key 本身或它的任何片段。
    return {
        "ok": True,
        "latency_ms": int((time.time() - t0) * 1000),
        "sample": text[:20],
        "server_key": not (x_minimax_api_key or "").strip(),
    }


# 每个表单字段的写作要求：(字段名, 要求)。field-assist 只接受这些字段。
FIELD_ASSIST_SPECS = {
    "name": ("角色名称", "只输出一个名字，不要任何解释或标点。"),
    "name_en": ("英文名 / 副标题", "只输出一个简短的英文名，或 2-5 个词的英文副标题。"),
    "role": ("角色定位", "一句话，不超过 30 字，说明这个角色是谁、为谁服务。"),
    "background": ("背景设定", "写身份、经历、性格、专长、禁忌和目标受众，150-400 字，可以分点。"),
    "speaking_style": ("说话设定", "写语气、称呼方式、口头禅、句子长短、每次回答的长度、使用的语言或方言，100-250 字。"),
    "knowledge_request": ("知识库需求", "一两句话说明希望角色掌握哪些知识：书名、系列、主题或资料范围。"),
    "image_prompt": ("图像 Prompt", "写给 MiniMax image-01 的角色形象描述：3:4 半身像、单人、外貌、服装材质、"
                     "镜头角度、光线、干净简洁的背景；用具体可视化的词，不要空泛形容词，不要要求画面出现文字，"
                     "不超过 1500 字符。"),
    "system_prompt": ("角色 Prompt", "完整的角色 system prompt。保留原有的章节结构、语气标签规则和重要规则，"
                      f"语气标签只能使用以下拼写：{'、'.join(f'({t})' for t in MINIMAX_VOICE_TAGS)}。"),
}
FIELD_ASSIST_ACTIONS = {
    "write": "根据其他已填写的字段，为当前字段写一版内容；当前字段已有内容时可以参考，但可以重写。",
    "polish": "润色当前字段的内容：保留原意和全部信息，让表达更清楚、更生动。",
    "expand": "在当前内容的基础上扩写，补充合理的细节，与其他字段保持一致。",
    "shorten": "精简当前内容，只保留最关键的信息。",
    "custom": "按照用户的要求修改当前字段。",
}
_SHORT_FIELDS = {"name", "name_en", "role"}


@app.post("/api/create/field-assist")
async def create_field_assist(req: FieldAssistRequest, x_minimax_api_key: ApiKeyHeader = None, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    """表单里每个输入框右下角的 AI 按钮：结果直接写回该输入框。"""
    username = _require_creator_access(x_user_code, x_session_token)
    spec = FIELD_ASSIST_SPECS.get(req.field)
    task = FIELD_ASSIST_ACTIONS.get(req.action)
    if not spec or not task:
        raise HTTPException(status_code=400, detail="Unsupported field or action")
    if req.action in ("polish", "expand", "shorten") and not req.value.strip():
        raise HTTPException(status_code=400, detail="這個欄位還是空的，先寫一點內容，或者用「幫我寫」")
    if req.action == "custom" and not req.instruction.strip():
        raise HTTPException(status_code=400, detail="請先輸入你的要求")
    api_key, llm_base, used_platform_key = _creation_credentials(x_minimax_api_key, x_session_token)
    if used_platform_key:
        allowed, _used = accounts.reserve_creation_action(username, "field_assist")
        if not allowed:
            raise HTTPException(status_code=429, detail="今日使用平台服務嘅 AI 輔助次數已達上限，請稍後再試或改用自己嘅 MiniMax Key")

    label, rule = spec
    language = "English" if req.field == "name_en" else (req.language.strip() or "与其他字段相同的语言")
    context = "\n".join(
        f"{FIELD_ASSIST_SPECS[k][0]}：{v.strip()[:1500]}"
        for k, v in req.context.items()
        if k in FIELD_ASSIST_SPECS and k != req.field and (v or "").strip()
    )
    user = f"其他字段：\n{context or '（无）'}\n\n当前字段现有内容：\n{req.value.strip() or '（空）'}"
    if req.instruction.strip():
        user += f"\n\n用户要求：{req.instruction.strip()[:500]}"
    provider = MiniMaxProvider(api_key, llm_base)
    text = await provider.simple_text(
        "你是数字人角色设定助手，帮用户填写「创建角色」表单里的一个字段。\n"
        f"当前字段：{label}。字段要求：{rule}\n任务：{task}\n"
        f"输出语言：{language}。只输出这个字段的最终内容本身，不要加引号、标题、解释或开场白。",
        user,
        max_tokens=6000 if req.field == "system_prompt" else 2000,
        temperature=0.6,
    )
    text = text.strip()
    if req.field in _SHORT_FIELDS:
        text = text.strip("\"'“”「」『』").splitlines()[0].strip() if text else ""
    elif req.field == "system_prompt":
        text = _fix_invalid_voice_tags(text)
    return {"ok": True, "text": text}


@app.post("/api/create/knowledge")
async def create_extract_knowledge(file: UploadFile = File(...), x_user_code: UserCodeHeader = None,
                     x_session_token: accounts.SessionHeader = None):
    """Extract plain text from txt/pdf/docx for the prompt builder."""
    _require_creator_access(x_user_code, x_session_token)
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing filename")
    suffix = Path(file.filename).suffix.lower()
    if suffix not in {".txt", ".pdf", ".docx"}:
        raise HTTPException(status_code=400, detail="Only .txt, .pdf, and .docx knowledge files are supported")

    raw = await file.read()
    if len(raw) > MAX_KNOWLEDGE_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Knowledge file is too large; max 10MB")

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / f"knowledge{suffix}"
        p.write_bytes(raw)
        if suffix == ".txt":
            text = _extract_text_from_txt(raw)
        elif suffix == ".docx":
            text = _extract_docx_text(p)
        else:
            text = _extract_pdf_text(p)

    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    truncated = estimate_tokens(text) > KNOWLEDGE_TOKEN_BUDGET
    text = _clamp_knowledge(text)
    return {
        "ok": True,
        "filename": file.filename,
        "chars": len(text),
        "tokens": estimate_tokens(text),
        "truncated": truncated,
        "text": text,
        "preview": text[:1000],
    }


@app.post("/api/create/knowledge/search")
async def create_search_knowledge(req: GenerateKnowledgeRequest, x_minimax_api_key: ApiKeyHeader = None, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    username = _require_creator_access(x_user_code, x_session_token)
    api_key, llm_base, used_platform_key = _creation_credentials(x_minimax_api_key, x_session_token)
    if used_platform_key:
        allowed, used = accounts.reserve_creation_action(username, "knowledge_search")
        if not allowed:
            raise HTTPException(status_code=429, detail="今日使用平台服務生成知識庫次數已達上限，請稍後再試或改用自己嘅 MiniMax Key")
    query = req.query.strip() or " ".join(x for x in [req.name, req.name_en, req.role, req.background[:120]] if x).strip()
    if not query:
        raise HTTPException(status_code=400, detail="Search query or role context is required")

    provider = MiniMaxProvider(api_key, llm_base)
    text = await provider.web_search_knowledge(
        "你是数字人角色知识库整理员。请先用 web search 搜集资料，再根据搜索结果和下面的角色设定，"
        "输出不超过 6000 字的事实型知识库文本，内容要直接可以放入角色对话上下文使用。"
        "不要写搜索过程本身，不要编造搜索结果之外的具体事实，结尾列出参考来源网址。\n\n"
        f"角色名：{req.name}\n英文/副标题：{req.name_en}\n角色定位：{req.role}\n"
        f"背景：{req.background}\n说话设定：{req.speaking_style}",
        query,
    )
    text = _clamp_knowledge(text)
    # MiniMax 会将参考来源直接写在 output_text 里面（markdown 链接/纯网址），
    # 不一定会填 annotations，所以这里直接从文本中提取 URL，供前端显示条数。
    sources = [{"url": u} for u in dict.fromkeys(re.findall(r"https?://[^\s\)\]，,。]+", text))]
    return {"ok": True, "query": query, "text": text, "tokens": estimate_tokens(text), "sources": sources}


# 后台跑着的 Agent 任务要留引用，否则可能被 GC 回收掉
_KNOWLEDGE_AGENT_RUNS: set[asyncio.Task] = set()
_KNOWLEDGE_FILE_SUFFIXES = {".txt", ".pdf", ".docx"}


def _extract_knowledge_file(path: Path) -> str:
    """智能模式的文件抽取：整本书的 PDF 常常几百页，页数上限放宽到 400。"""
    suffix = path.suffix.lower()
    if suffix == ".txt":
        return _extract_text_from_txt(path.read_bytes())
    if suffix == ".docx":
        return _extract_docx_text(path)
    return _extract_pdf_text(path, max_pages=400)


def _parse_str_list(raw: str, limit: int) -> list[str]:
    try:
        items = json.loads(raw or "[]")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid list parameter")
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="Invalid list parameter")
    items = [str(x).strip()[:2000] for x in items if str(x).strip()]
    if len(items) > limit:
        raise HTTPException(status_code=400, detail=f"最多 {limit} 項")
    return items


@app.post("/api/create/knowledge/agent")
async def create_knowledge_agent(
    request: str = Form(""),
    urls: str = Form("[]"),
    directions: str = Form("[]"),
    name: str = Form(""),
    role: str = Form(""),
    background: str = Form(""),
    language: str = Form(""),
    files: list[UploadFile] | None = File(None),
    x_minimax_api_key: ApiKeyHeader = None,
    x_user_code: UserCodeHeader = None,
    x_session_token: accounts.SessionHeader = None,
):
    """智能知识库：后台跑 Agent，立即返回 task_id，前端轮询进度。只开放给高级用户。"""
    username = _require_creator_access(x_user_code, x_session_token)
    if not accounts.is_premium(accounts.resolve_session(x_session_token)):
        raise HTTPException(status_code=403, detail="智能知識庫只對高級用戶開放")
    url_list = _parse_str_list(urls, knowledge_agent.MAX_AGENT_URLS)
    direction_list = _parse_str_list(directions, 8)
    files = [f for f in (files or []) if f.filename]
    if len(files) > knowledge_agent.MAX_AGENT_FILES:
        raise HTTPException(status_code=400, detail=f"最多上傳 {knowledge_agent.MAX_AGENT_FILES} 個文件")
    for f in files:
        if Path(f.filename).suffix.lower() not in _KNOWLEDGE_FILE_SUFFIXES:
            raise HTTPException(status_code=400, detail=f"不支援的文件類型：{f.filename}")
    if not (request.strip() or url_list or files or direction_list or name.strip()):
        raise HTTPException(status_code=400, detail="請描述需要的知識，或者上傳文件、填寫網址")

    api_key, llm_base, used_platform_key = _creation_credentials(x_minimax_api_key, x_session_token)
    if used_platform_key:
        allowed, _used = accounts.reserve_creation_action(username, "knowledge_agent")
        if not allowed:
            raise HTTPException(status_code=429, detail="今日使用平台服務嘅智能知識庫次數已達上限，請聽日再試或改用自己嘅 MiniMax Key")

    task_id = uuid.uuid4().hex
    task_dir = AGENT_TASKS_DIR / task_id
    saved: list[tuple[str, Path]] = []
    for i, f in enumerate(files, start=1):
        dest = task_dir / "inputs" / f"{i}{Path(f.filename).suffix.lower()}"
        await _save_upload(f, dest, MAX_KNOWLEDGE_FILE_BYTES)
        saved.append((Path(f.filename).name, dest))

    provider = MiniMaxProvider(api_key, llm_base)
    task_dir.mkdir(parents=True, exist_ok=True)
    agent = knowledge_agent.KnowledgeAgent(
        task_dir,
        llm=provider.simple_text,
        web_search=provider.web_search_knowledge,
        extract_file=_extract_knowledge_file,
        budget=KNOWLEDGE_TOKEN_BUDGET,
    )
    agent.init_status(username)
    run = asyncio.create_task(agent.run(
        request=request.strip()[:2000],
        context={"name": name.strip(), "role": role.strip(), "background": background.strip(), "language": language.strip()},
        files=saved,
        urls=url_list,
        directions=direction_list,
    ))
    _KNOWLEDGE_AGENT_RUNS.add(run)
    run.add_done_callback(_KNOWLEDGE_AGENT_RUNS.discard)
    return {"ok": True, "task_id": task_id, "budget": KNOWLEDGE_TOKEN_BUDGET}


@app.get("/api/create/knowledge/agent/{task_id}")
async def get_knowledge_agent(task_id: str, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    username = _require_creator_access(x_user_code, x_session_token)
    status = knowledge_agent.load_status(AGENT_TASKS_DIR / _safe_job_id(task_id))
    account = accounts.resolve_session(x_session_token)
    is_admin = bool(account and account["role"] == "admin")
    if not status or (status.get("owner") != username and not is_admin):
        raise HTTPException(status_code=404, detail="Task not found")
    return {k: v for k, v in status.items() if k != "owner"} | {"budget": KNOWLEDGE_TOKEN_BUDGET}


@app.post("/api/create/image-prompt")
async def create_image_prompt(req: GenerateImagePromptRequest, x_minimax_api_key: ApiKeyHeader = None, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    _require_creator_access(x_user_code, x_session_token)
    api_key, llm_base, _used_platform_key = _creation_credentials(x_minimax_api_key, x_session_token)
    provider = MiniMaxProvider(api_key, llm_base)
    role_context = (
        f"角色名：{req.name}\n英文/副标题：{req.name_en}\n角色定位：{req.role}\n"
        f"背景：{req.background}\n说话设定：{req.speaking_style}\nSystem Prompt 摘要：{req.system_prompt[:1200]}"
    )
    if req.target == "external_en":
        # 给用户拿去 Midjourney / Stable Diffusion 等外部平台自己生成的英文版
        prompt = await provider.simple_text(
            "You write text-to-image prompts for a digital human character portrait that the user will paste "
            "into external tools such as Midjourney, Stable Diffusion, Flux or DALL-E. Write the prompt in "
            "English only, as one paragraph of concrete, visual descriptors (appearance, hairstyle, clothing and "
            "materials, expression, camera angle, lighting, background). Requirements: vertical 3:4 half-body "
            "portrait, single person, facing the camera or slightly turned, clean simple background, soft "
            "cinematic lighting, suitable as the first frame of a talking-head video; no text, logos or "
            "watermarks. Do not use tool-specific parameters. Output only the prompt, no explanation.",
            role_context,
            max_tokens=1500,
            temperature=0.5,
        )
        return {"ok": True, "prompt": prompt.strip()}
    lang_key = (req.language or "").strip().lower()
    target_lang = "中文" if (not lang_key or lang_key.startswith("chinese")) else req.language.strip()
    prompt = await provider.simple_text(
        "你是数字人角色视觉提示词设计师，为 MiniMax image-01 文生图模型撰写 prompt。"
        f"请用{target_lang}撰写这段 prompt（如果目标语言不是中文，就完全不要使用中文，"
        "全部用该语言撰写，包括所有描述词汇）；这个语言应该跟角色设定阶段用户输入内容的语言"
        "保持一致，方便用户后续自行检查和编辑这段 prompt。"
        "输出一段可以直接用于图像生成的 prompt，长度控制在 1500 字以内"
        "（image-01 的 prompt 长度上限就是 1500 字符，超长会被截断）。\n\n"
        "结合 image-01 实际能力来写：这个模型擅长逼真人像和精细光影，对具体、"
        "可视化的描述还原度很高（衣着材质、发型细节、镜头角度、光源方向），"
        "但对模糊/抽象形容词（例如「有气质」「专业感」）几乎没有提升作用，所以要"
        "尽量用具体、可以直接想象出画面的词语，不要堆砌空泛形容词。\n\n"
        "要求：3:4 半身肖像、正面或微侧脸、单人（不要要求多人同镜，容易变形）、"
        "背景干净简洁、电影级暖色调打光、适合作为后续视频 first frame；"
        "不要要求画面中出现文字/标志/logo（图像模型对文字渲染不准确）。"
        "不要输出解释，只输出 prompt 本身。",
        role_context,
        max_tokens=1500,  # 之前 450 太紧，M2 思考模型会思考到被截断、content 变空
        temperature=0.5,
    )
    return {"ok": True, "prompt": prompt.strip()}


def _ensure_job(job_id: str | None, username: str) -> tuple[str, dict]:
    """Existing jobs must belong to the caller; only an empty id creates one."""
    if job_id:
        return job_id, _owned_job(job_id, username, claim_legacy=True)
    job_id = uuid.uuid4().hex
    job = {"id": job_id, "owner": username, "created_at": time.time(), "status": "created"}
    _save_job(job_id, job)
    return job_id, job


def _credential_ref(api_key, api_base, supplied, account):
    supplied = bool((supplied or "").strip())
    source = "byok" if supplied else ("premium" if accounts.premium_credentials(account)[0] else "platform")
    digest = fingerprint([api_base, api_key])
    if supplied:
        _creation_keys[digest] = api_key
    # Default shared bucket is intentionally conservative: two API keys can be
    # the same upstream account. Separate only explicitly configured accounts.
    group = os.getenv("PREMIUM_CREATION_RATE_GROUP" if source == "premium" else "MINIMAX_CREATION_RATE_GROUP", "shared").strip() or "shared"
    return {"source": source, "fingerprint": digest, "api_base": api_base, "rate_group": group}


def _resolve_task_credentials(ref):
    source = ref["source"]
    key = (_creation_keys.get(ref["fingerprint"], "") if source == "byok" else
           accounts.PREMIUM_API_KEY if source == "premium" else MINIMAX_API_KEY)
    if not key or fingerprint([ref["api_base"], key]) != ref["fingerprint"]:
        # A process restart loses only BYOK secrets, never the task or receipt.
        key = _creation_keys.get(ref["fingerprint"], "")
    if not key:
        raise NeedsAttention("请重新提供提交任务时使用的 MiniMax Key，然后恢复任务；已有进度会保留。", "needs_key")
    return key, ref["api_base"]


async def _run_creation_task(task):
    key, base = _resolve_task_credentials(task["credential"])
    async with _job_mutation(task["job_id"], task_id=task["id"]):
        _owned_job(task["job_id"], task["owner"])
        if task["kind"] == "prompt":
            return await _generate_prompt(CreatePromptRequest(**task["payload"]), key, base)
        if task["kind"] == "images":
            return await _generate_images(CreateImagesRequest(**task["payload"]), key, base)
        return await _generate_videos(CreateVideosRequest(**task["payload"]), key, base)


async def _creation_response(task, prefer):
    if "respond-async" in (prefer or "").lower():
        return JSONResponse({"ok": True, "job_id": task["job_id"], "task_id": task["id"],
                             "task": creation_tasks.public(task)}, status_code=202,
                            headers={"Location": f"/api/create/tasks/{task['id']}", "Retry-After": "2"})
    # Compatibility for existing clients; the durable worker is independent of
    # this request, so disconnecting the browser cannot cancel paid generation.
    while task["state"] not in TERMINAL:
        await asyncio.sleep(0.1)
        task = creation_tasks.get(task["id"])
    if task["state"] == "succeeded":
        return task["result"]
    raise HTTPException(task["error_status"] if task["state"] == "failed" else 409,
                        {"message": task["error"], "task_id": task["id"], "state": task["state"]})


async def _submit_creation(kind, req, supplied_key, code, token, request_key, prefer):
    username = _require_creator_access(code, token)
    api_key, api_base, uses_platform = _creation_credentials(supplied_key, token)
    if creation_tasks is None:
        raise HTTPException(503, "Creation worker is starting")
    if request_key and not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", request_key):
        raise HTTPException(400, "Invalid X-Idempotency-Key")
    request_key = request_key or uuid.uuid4().hex
    credential = _credential_ref(api_key, api_base, supplied_key, accounts.resolve_session(token))
    request_hash = fingerprint([kind, req.model_dump(), credential["fingerprint"]])
    existing = creation_tasks.by_request(username, request_key)
    if existing:
        if existing["fingerprint"] != request_hash:
            raise HTTPException(409, "同一请求编号不能用于不同的生成内容")
        return await _creation_response(existing, prefer)
    if kind == "images" and not req.prompt.strip():
        raise HTTPException(400, "Image prompt is required")
    if kind == "prompt" and not (req.name.strip() and req.background.strip() and req.speaking_style.strip()):
        raise HTTPException(400, "Name, background, and speaking style are required")
    job_id, job = _ensure_job(req.job_id, username)
    async with _job_mutation(job_id, task_id=(creation_tasks.active(job_id) or {}).get("id", "")):
        if kind == "videos":
            _validate_video_request(req, job)
        payload = req.model_dump()
        payload["job_id"] = job_id
        def reserve(conn):
            if uses_platform and kind in ("images", "videos"):
                allowed, _ = accounts.reserve_creation_action(username, "image" if kind == "images" else "video", connection=conn)
                if not allowed:
                    raise HTTPException(429, "今日平台创作次数已达上限，请稍后再试")
        task = creation_tasks.enqueue(owner=username, job_id=job_id, kind=kind, request_key=request_key,
            request_hash=request_hash, payload=payload, credential=credential, reserve=reserve)
    return await _creation_response(task, prefer)


@app.get("/api/create/tasks/{task_id}")
async def creation_task_status(task_id: str, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    username = _require_creator_access(x_user_code, x_session_token)
    task = creation_tasks.get(_safe_job_id(task_id))
    if not task or task["owner"] != username:
        raise HTTPException(404, "Task not found")
    return {"ok": True, "task": creation_tasks.public(task)}


@app.post("/api/create/tasks/{task_id}/resume")
async def resume_creation_task(task_id: str, x_minimax_api_key: ApiKeyHeader = None,
                               x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    username = _require_creator_access(x_user_code, x_session_token)
    task = creation_tasks.get(_safe_job_id(task_id))
    if not task or task["owner"] != username:
        raise HTTPException(404, "Task not found")
    if task["state"] == "needs_attention":
        raise HTTPException(409, "上游受理结果不明，不能自动重发付费请求，请联系管理员核对")
    if task["state"] in ("needs_key", "failed"):
        active = creation_tasks.active(task["job_id"])
        if active and active["id"] != task_id:
            raise HTTPException(409, "已有另一个任务正在处理这个角色")
        _owned_job(task["job_id"], username)
        if x_minimax_api_key:
            if fingerprint([task["credential"]["api_base"], x_minimax_api_key.strip()]) != task["credential"]["fingerprint"]:
                raise HTTPException(400, "请提供提交这个任务时使用的同一个 Key")
            _creation_keys[task["credential"]["fingerprint"]] = x_minimax_api_key.strip()
        try:
            _resolve_task_credentials(task["credential"])
        except NeedsAttention as exc:
            raise HTTPException(400, exc.message)
        creation_tasks.update(task_id, state="queued", stage="recovering", error="", available_at=0)
        task = creation_tasks.get(task_id)
    return {"ok": True, "task": creation_tasks.public(task)}


@app.get("/api/create/jobs/{job_id}")
async def creation_job_status(job_id: str, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    username = _require_creator_access(x_user_code, x_session_token)
    final = creation_tasks.finalized(_safe_job_id(job_id), username)
    if final:
        return {"ok": True, "finalized": final}
    job = _owned_job(job_id, username)
    task = creation_tasks.latest(job_id)
    return {"ok": True, "job": {k: v for k, v in job.items() if k != "owner"},
            "task": creation_tasks.public(task) if task else None}


@app.post("/api/create/prompt")
async def create_prompt(req: CreatePromptRequest, x_minimax_api_key: ApiKeyHeader = None, x_user_code: UserCodeHeader = None,
                        x_session_token: accounts.SessionHeader = None, x_idempotency_key: RequestKeyHeader = None,
                        prefer: Annotated[str | None, Header()] = None):
    return await _submit_creation("prompt", req, x_minimax_api_key, x_user_code, x_session_token, x_idempotency_key, prefer)


async def _generate_prompt(req: CreatePromptRequest, api_key: str, llm_base: str):
    ctx = current_task.get()
    ctx.part = "prompt"
    prompt = await MiniMaxProvider(api_key, llm_base).improve_prompt(req)
    job_id, job = req.job_id, _load_job(req.job_id)
    job.update({
        "name": req.name.strip(), "name_en": req.name_en.strip(), "role": req.role.strip(),
        "system_prompt": prompt, "knowledge_tokens": estimate_tokens(req.knowledge_text or ""),
    })
    _save_job(job_id, job)
    return {"ok": True, "job_id": job_id, "system_prompt": prompt}


@app.post("/api/create/images")
async def create_images(req: CreateImagesRequest, x_minimax_api_key: ApiKeyHeader = None, x_user_code: UserCodeHeader = None,
                        x_session_token: accounts.SessionHeader = None, x_idempotency_key: RequestKeyHeader = None,
                        prefer: Annotated[str | None, Header()] = None):
    return await _submit_creation("images", req, x_minimax_api_key, x_user_code, x_session_token, x_idempotency_key, prefer)


async def _generate_images(req: CreateImagesRequest, api_key: str, llm_base: str):
    provider = MiniMaxProvider(api_key, llm_base)
    job_id = req.job_id
    full_prompt = req.prompt.strip()
    if req.reference_description.strip():
        full_prompt += "\n\nReference / user description: " + req.reference_description.strip()
    images = await provider.generate_images(full_prompt, req.count, job_id)
    return {"ok": True, "job_id": job_id, "images": _load_job(job_id).get("images") or images}


@app.post("/api/create/images/upload")
async def create_upload_image(
    file: UploadFile = File(...),
    job_id: str = Form(""),
    rights_ack: bool = Form(False),
    x_user_code: UserCodeHeader = None,
    x_session_token: accounts.SessionHeader = None,
):
    """用户自己的形象图（或在其他平台生成的图），与生成图共用同一个候选列表。"""
    username = _require_creator_access(x_user_code, x_session_token)
    if not rights_ack:
        raise HTTPException(status_code=400, detail="請先確認你擁有這張圖片中人物形象的使用權")
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in UPLOAD_IMAGE_SUFFIXES:
        raise HTTPException(status_code=400, detail="只支援 jpg / png / webp 圖片")
    job_id, job = _ensure_job(job_id, username)
    async with _job_mutation(job_id):
        images_dir = _job_dir(job_id) / "images"
        n = sum(1 for img in job.get("images") or [] if img.get("source") == "upload") + 1
        raw = images_dir / f"upload-{n}-raw{suffix}"
        dest = images_dir / f"upload-{n}.jpg"
        try:
            await _save_upload(file, raw, MAX_UPLOAD_IMAGE_BYTES)
            info = await _media_run(_ffprobe, raw)
            w, h = info["width"], info["height"]
            # MiniMax 视频首帧要求：短边 > 300px，宽高比在 2:5 到 5:2 之间
            if min(w, h) < 300:
                raise HTTPException(status_code=400, detail="圖片太小，短邊最少要 300 像素")
            if not 0.4 <= w / h <= 2.5:
                raise HTTPException(status_code=400, detail="圖片比例太極端，寬高比要在 2:5 到 5:2 之間（建議 3:4）")
            await _media_run(_ffmpeg_normalize_image, raw, dest)
        finally:
            raw.unlink(missing_ok=True)
        image = {
            "id": f"upload-{n}",
            "url": f"/generated/jobs/{job_id}/images/{dest.name}",
            "source_url": "",
            "source": "upload",
            "rights_ack": {"by": username, "at": datetime.datetime.now(OPS_TZ).isoformat()},
        }
        job = _load_job(job_id)
        job["images"] = (job.get("images") or []) + [image]
        _save_job(job_id, job)
        return {"ok": True, "job_id": job_id, "image": image, "images": job["images"]}


@app.post("/api/create/videos")
async def create_videos(req: CreateVideosRequest, x_minimax_api_key: ApiKeyHeader = None, x_user_code: UserCodeHeader = None,
                        x_session_token: accounts.SessionHeader = None, x_idempotency_key: RequestKeyHeader = None,
                        prefer: Annotated[str | None, Header()] = None):
    return await _submit_creation("videos", req, x_minimax_api_key, x_user_code, x_session_token, x_idempotency_key, prefer)


def _validate_video_request(req: CreateVideosRequest, job: dict):
    if req.which not in ("both", "idle", "talk"):
        raise HTTPException(400, "which must be both, idle or talk")
    if not any(img.get("id") == req.image_id for img in job.get("images") or []):
        raise HTTPException(400, "Selected image not found in creation job")
    if req.which != "both" and job.get("videos_image_id") != req.image_id:
        raise HTTPException(400, "形象圖已更換，需要重新生成 idle 和 talk 兩段視頻")


async def _generate_videos(req: CreateVideosRequest, api_key: str, llm_base: str):
    ctx = current_task.get()
    job = _load_job(req.job_id)
    images = job.get("images") or []
    selected = next((img for img in images if img.get("id") == req.image_id), None)
    if not selected:
        raise HTTPException(status_code=400, detail="Selected image not found in creation job")

    provider = MiniMaxProvider(api_key, llm_base)

    # 上传的图（以及 MiniMax 直接回 base64 的生成图）没有公网 URL，改用 data URL 作首帧
    first_frame_url = selected.get("source_url", "")
    if not first_frame_url:
        local = _job_dir(req.job_id) / "images" / Path(selected["url"]).name
        if not local.is_file():
            raise HTTPException(status_code=400, detail="Selected image file missing")
        first_frame_url = _image_data_url(local)
    raw_dir = _job_dir(req.job_id) / "videos"
    clips = {"both": ("idle", "talk"), "idle": ("idle",), "talk": ("talk",)}.get(req.which)
    if not clips:
        raise HTTPException(status_code=400, detail="which must be both, idle or talk")
    # 只重做一段的前提：另一段是用同一张形象图生成的，否则两段的人物会对不上
    if len(clips) == 1 and job.get("videos_image_id") != selected["id"]:
        raise HTTPException(status_code=400, detail="形象圖已更換，需要重新生成 idle 和 talk 兩段視頻")

    base_identity = req.image_prompt.strip() or req.character_name.strip()
    extra = f"。额外要求：{req.feedback.strip()[:500]}" if req.feedback.strip() else ""
    prompts = {
        "idle": (
            f"{base_identity} 人物轻微呼吸，胸膛缓缓起伏，眼睛每隔3-4秒缓慢闭合再睁开，"
            "头部有极其轻微的随呼吸摆动。背景保持完全静止。画面保持电影级暖色调打光，"
            f"无缝循环，画面无抖动{extra}"
        ),
        "talk": (
            f"{base_identity} 人物正在说话，嘴巴自然微微张合，节奏如同从容对话，下颌和面部肌肉有轻微联动。"
            "偶尔眨眼。头部有自然的说话伴随微动。身体和手臂保持静止，仅面部动画。背景保持完全静止。"
            f"画面保持电影级暖色调打光，无缝循环，画面无抖动，无字幕{extra}"
        ),
    }
    durations = {"idle": 5, "talk": 8}

    job["status"] = "video_generation_started"
    _save_job(req.job_id, job)

    completed = ctx.checkpoint.get("completed_clips", [])
    for kind in clips:
        ctx.part = kind
        if kind in completed and (raw_dir / f"{kind}.mp4").is_file():
            continue
        raw = raw_dir / f"{kind}_raw.mp4"
        await provider.generate_video(prompts[kind], first_frame_url, raw, durations[kind])
        ctx.stage(f"transcoding_{kind}")
        await _media_run(_ffmpeg_process_video, raw, raw_dir / f"{kind}.mp4", durations[kind])
        job = _load_job(req.job_id)
        videos = job.setdefault("videos", {})
        ids = job.setdefault("video_image_ids", {k: job.get("videos_image_id", "") for k in videos})
        videos[kind] = f"/generated/jobs/{req.job_id}/videos/{kind}.mp4"
        ids[kind] = selected["id"]
        job["videos_image_id"] = selected["id"] if all(ids.get(k) == selected["id"] for k in ("idle", "talk")) else ""
        job["selected_image"] = selected
        job["status"] = "video_partial"
        _save_job(req.job_id, job)
        completed = list(dict.fromkeys([*completed, kind]))
        ctx.save(completed_clips=completed)
        raw.unlink(missing_ok=True)

    job = _load_job(req.job_id)
    videos = job.get("videos") or {}
    for kind in clips:
        videos[kind] = f"/generated/jobs/{req.job_id}/videos/{kind}.mp4"
    job["videos"] = videos
    job["selected_image"] = selected
    # Both clips now refer to the selected image (single-clip regeneration was
    # validated before enqueue). Partial failures keep per-clip provenance.
    job["videos_image_id"] = selected["id"]
    job["status"] = "videos_ready" if all((raw_dir / f"{k}.mp4").is_file() for k in ("idle", "talk")) else "video_partial"
    _save_job(req.job_id, job)
    return {"ok": True, "job_id": req.job_id, "videos": videos, "videos_image_id": selected["id"]}


@app.post("/api/create/videos/upload")
async def create_upload_video(
    file: UploadFile = File(...),
    kind: str = Form(...),
    job_id: str = Form(""),
    rights_ack: bool = Form(False),
    x_user_code: UserCodeHeader = None,
    x_session_token: accounts.SessionHeader = None,
):
    """用户自己的 idle / talk 视频，统一转成 720p/24fps/H.264/无声轨，手机上才加载得快。"""
    username = _require_creator_access(x_user_code, x_session_token)
    if kind not in UPLOAD_VIDEO_DURATION:
        raise HTTPException(status_code=400, detail="kind must be idle or talk")
    if not rights_ack:
        raise HTTPException(status_code=400, detail="請先確認你擁有視頻中人物形象的使用權")
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in UPLOAD_VIDEO_SUFFIXES:
        raise HTTPException(status_code=400, detail="只支援 mp4 / mov / webm / m4v 視頻")
    job_id, _job = _ensure_job(job_id, username)
    async with _job_mutation(job_id):
        videos_dir = _job_dir(job_id) / "videos"
        raw = videos_dir / f"{kind}_upload{suffix}"
        dest = videos_dir / f"{kind}.mp4"
        try:
            await _save_upload(file, raw, MAX_UPLOAD_VIDEO_BYTES)
            info = await _media_run(_ffprobe, raw)
            lo, hi = UPLOAD_VIDEO_DURATION[kind]
            if not lo <= info["duration"] <= hi:
                raise HTTPException(status_code=400, detail=f"{kind} 視頻長度要在 {lo}-{hi} 秒之間（而家係 {info['duration']:.1f} 秒）")
            await _media_run(_ffmpeg_process_video, raw, dest, hi)
        finally:
            raw.unlink(missing_ok=True)
        job = _load_job(job_id)
        videos = job.get("videos") or {}
        videos[kind] = f"/generated/jobs/{job_id}/videos/{dest.name}"
        job["videos"] = videos
        job.setdefault("video_image_ids", {}).pop(kind, None)
        job["videos_image_id"] = ""
        job.setdefault("video_rights_ack", {})[kind] = {"by": username, "at": datetime.datetime.now(OPS_TZ).isoformat()}
        _save_job(job_id, job)
        return {"ok": True, "job_id": job_id, "videos": videos}


@app.post("/api/create/finalize")
async def create_finalize(req: FinalizeCharacterRequest, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    username = _require_creator_access(x_user_code, x_session_token)
    final = creation_tasks.finalized(_safe_job_id(req.job_id), username)
    if final:
        return final
    _owned_job(req.job_id, username, claim_legacy=True)
    async with _job_mutation(req.job_id):
        return await _finalize_job(req, username)


async def _finalize_job(req: FinalizeCharacterRequest, username: str):
    job = _owned_job(req.job_id, username)
    job_path = _job_dir(req.job_id)
    idle_src = job_path / "videos" / "idle.mp4"
    talk_src = job_path / "videos" / "talk.mp4"
    # 不论视频是平台生成还是用户上传，只要 idle / talk 都在就可以完成
    if not idle_src.is_file() or not talk_src.is_file():
        raise HTTPException(status_code=400, detail="請先生成或上傳 idle 和 talk 兩段視頻")

    images = job.get("images") or []
    selected = next((img for img in images if img.get("id") == req.image_id), None) or job.get("selected_image")
    image_ids = job.get("video_image_ids") or {}
    if any(image_id and image_id != (selected or {}).get("id") for image_id in image_ids.values()):
        raise HTTPException(400, "视频与当前形象图不一致，请完成两段视频的生成")
    portrait_src = job_path / "images" / Path(selected.get("url", "")).name if selected else None
    if not portrait_src or not portrait_src.is_file():
        # 只上传了视频、没选形象图：用 idle 第一帧当形象照
        portrait_src = job_path / "videos" / "portrait.jpg"
        await _media_run(_ffmpeg_extract_frame, idle_src, portrait_src)
        selected = None

    char_id = job.get("finalizing_id") or _new_character_id(req.name_en or req.name)
    job["finalizing_id"] = char_id
    _save_job(req.job_id, job)
    dest = USER_CHARACTERS_DIR / char_id
    if (dest / "character.json").is_file():
        saved = json.loads((dest / "character.json").read_text())
        if saved.get("creation_job_id") != req.job_id or saved.get("owner") != username:
            raise HTTPException(409, "角色保存状态冲突，请联系管理员")
        result = {"ok": True, "id": char_id, "name": saved["name"], "url": f"/?char={char_id}"}
        creation_tasks.save_finalized(req.job_id, username, result)
        char_mgr.register_created(dest, saved)
        shutil.rmtree(job_path, ignore_errors=True)
        return result
    knowledge = _clamp_knowledge(req.knowledge_text or "")
    tmp_dest = dest.with_name(f".{dest.name}.tmp-{uuid.uuid4().hex[:8]}")
    try:
        tmp_dest.mkdir(parents=True, exist_ok=False)
        _copy_or_make_portrait(portrait_src, tmp_dest / "portrait.jpg")
        shutil.copy2(idle_src, tmp_dest / "idle.mp4")
        shutil.copy2(talk_src, tmp_dest / "talk.mp4")
        cfg = {
            "id": char_id,
            "name": _safe_display_text(req.name),
            "name_en": _safe_display_text(req.name_en),
            "role": _safe_display_text(req.role, max_len=160),
            # 用户角色默认私有；"public" 是创建者公开给所有人（以后接社区功能）
            "owner": username,
            "visibility": "private",
            "icon": "portrait.jpg",
            "avatar_idle": "idle.mp4",
            "avatar_talk": "talk.mp4",
            "theme_color": req.theme_color or "#8A6D3B",
            "tts_voice_id": req.tts_voice_id or DEFAULT_TTS_CONFIG["voice_id"],
            "tts_language": req.tts_language or DEFAULT_TTS_CONFIG["language_boost"],
            "asr_lang": req.asr_lang.strip(),
            "created_by": username,
            "creation_job_id": req.job_id,
            "tts_speed": 1.0,
            "tts_vol": 1.0,
            "tts_pitch": 0,
            "system_prompt": req.system_prompt,
        }
        if knowledge:
            (tmp_dest / "knowledge.md").write_text(knowledge, encoding="utf-8")
            cfg["knowledge_file"] = "knowledge.md"
        # 肖像权确认留档：上传的形象图 / 视频各自的确认人和时间
        rights = {}
        if selected and selected.get("rights_ack"):
            rights["image"] = selected["rights_ack"]
        if job.get("video_rights_ack"):
            rights["videos"] = job["video_rights_ack"]
        if rights:
            cfg["image_rights_ack"] = rights
        (tmp_dest / "character.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_dest.rename(dest)
    except Exception:
        shutil.rmtree(tmp_dest, ignore_errors=True)
        raise

    result = {"ok": True, "id": char_id, "name": req.name, "url": f"/?char={char_id}"}
    creation_tasks.save_finalized(req.job_id, username, result)
    char_mgr.register_created(dest, cfg)
    shutil.rmtree(job_path, ignore_errors=True)
    return result


# ── Character API ───────────────────────────────────────
def _character_visibility(ch: dict) -> str:
    """缺省即系统角色——git 里原有的角色都没有这个字段。"""
    return ch.get("visibility") or "system"


# 这两种对所有人可见（仍受账号白名单限制）；其余都按私有处理
_OPEN_VISIBILITY = ("system", "public")


def _can_view_character(account: dict | None, ch: dict) -> bool:
    """角色可见性，大厅列表 / 详情 / WebSocket / 导出统一用这一个判断。

    - 管理员：全部可见
    - 创建者本人：可见
    - 系统角色、公开的用户角色：沿用账号白名单（白名单为空 = 不限制；未登录也可见）
    - 私有角色：只有白名单里明确勾选了它的账号可见（白名单在这里是「授权」）
    """
    if account and account.get("role") == "admin":
        return True
    owner = ch.get("owner")
    if account and owner and account["username"] == owner:
        return True
    if _character_visibility(ch) in _OPEN_VISIBILITY:
        return accounts.character_allowed(account, ch["id"])
    return bool(account) and ch["id"] in (account.get("allowed_characters") or [])


@app.get("/api/characters")
async def list_characters(x_session_token: accounts.SessionHeader = None):
    """List the characters this viewer may see, for the lobby page."""
    account = accounts.resolve_session(x_session_token)
    username = account["username"] if account else None
    return [
        {**char_mgr.summary(ch), "owned": bool(username and ch.get("owner") == username)}
        for ch in char_mgr.all()
        if _can_view_character(account, ch)
    ]


@app.get("/api/characters/{char_id}")
async def get_character(char_id: str, x_session_token: accounts.SessionHeader = None):
    """Get full character config (without system_prompt)."""
    ch = char_mgr.get(char_id)
    account = accounts.resolve_session(x_session_token)
    # 看不到的私有角色一律当作不存在，不透露「有这个角色但你没权限」
    if not ch or (_character_visibility(ch) not in _OPEN_VISIBILITY and not _can_view_character(account, ch)):
        raise HTTPException(status_code=404, detail=f"Character '{char_id}' not found")
    if not _can_view_character(account, ch):
        raise HTTPException(status_code=403, detail="你的帳號未獲授權使用呢個數字人角色")
    # Return config without system_prompt (only sent via WS)
    return {
        "id": ch["id"],
        "name": ch.get("name", ch["id"]),
        "name_en": ch.get("name_en", ""),
        "icon": char_mgr.media_url(ch, "icon", "portrait.jpg"),
        "avatar_idle": char_mgr.media_url(ch, "avatar_idle", "idle.mp4"),
        "avatar_talk": char_mgr.media_url(ch, "avatar_talk", "talk.mp4"),
        "theme_color": ch.get("theme_color", "#8A6D3B"),
        "tts_voice_id": ch.get("tts_voice_id", DEFAULT_TTS_CONFIG["voice_id"]),
        "tts_language": ch.get("tts_language", DEFAULT_TTS_CONFIG["language_boost"]),
        "asr_lang": ch.get("asr_lang", ""),
    }


@app.post("/api/characters/import")
async def import_character(file: UploadFile = File(...), x_user_code: UserCodeHeader = None,
                     x_session_token: accounts.SessionHeader = None):
    """Import a character from a .zip file.
    Expected structure: char_id/character.json + resource files.
    """
    username = _require_creator_access(x_user_code, x_session_token)
    if not file.filename or not file.filename.endswith(".zip"):
        raise HTTPException(status_code=400, detail="Only .zip files accepted")

    try:
        contents = await file.read()
        with zipfile.ZipFile(io.BytesIO(contents)) as zf:
            # Find the character directory (first subfolder)
            char_dirs: set[str] = set()
            for name in zf.namelist():
                parts = name.split("/")
                if len(parts) >= 2 and parts[0] and not parts[0].startswith("."):
                    char_dirs.add(parts[0])

            if not char_dirs:
                raise HTTPException(status_code=400, detail="Zip must contain a character folder")

            char_id = sorted(char_dirs)[0]  # Use first folder as char_id

            # Validate: must have character.json
            cfg_path = f"{char_id}/character.json"
            if cfg_path not in zf.namelist():
                raise HTTPException(status_code=400, detail="character.json not found in zip")

            cfg_data = json.loads(zf.read(cfg_path))
            if not cfg_data.get("id"):
                raise HTTPException(status_code=400, detail="character.json missing 'id' field")
            if not cfg_data.get("name"):
                raise HTTPException(status_code=400, detail="character.json missing 'name' field")
            if cfg_data["id"] != char_id:
                raise HTTPException(status_code=400, detail="character.json id must match the zip folder name")
            for name in zf.namelist():
                target = (Path(tempfile.gettempdir()) / name).resolve()
                expected = Path(tempfile.gettempdir()).resolve()
                if not str(target).startswith(str(expected)) or name.startswith("/") or ".." in Path(name).parts:
                    raise HTTPException(status_code=400, detail="Unsafe path found in zip")

            # 导入的角色一律归导入者私有，id 重新分配避免撞到别人的角色；
            # knowledge_file 只能是角色目录里的普通文件名，防止读到目录外的文件
            new_id = _new_character_id(cfg_data.get("name_en") or char_id)
            cfg_data.update({"id": new_id, "owner": username, "visibility": "private", "created_by": username})
            kfile = cfg_data.get("knowledge_file")
            if kfile and Path(kfile).name != kfile:
                cfg_data.pop("knowledge_file")
            dest = USER_CHARACTERS_DIR / new_id

            with tempfile.TemporaryDirectory() as tmp:
                for member in zf.namelist():
                    if member.endswith("/"):
                        continue
                    target = (Path(tmp) / member).resolve()
                    if not str(target).startswith(str(Path(tmp).resolve())):
                        raise HTTPException(status_code=400, detail="Unsafe path found in zip")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(zf.read(member))
                src = Path(tmp) / char_id
                if not src.is_dir():
                    raise HTTPException(status_code=400, detail="Invalid zip structure")
                (src / "character.json").write_text(json.dumps(cfg_data, ensure_ascii=False, indent=2), encoding="utf-8")
                USER_CHARACTERS_DIR.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(shutil.copytree, src, dest)

        # Reload character manager
        char_mgr.reload()
        return {"ok": True, "id": new_id, "name": cfg_data.get("name")}

    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="Invalid zip file")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Import character failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/characters/{char_id}/export")
async def export_character(char_id: str, x_user_code: UserCodeHeader = None,
                            x_session_token: accounts.SessionHeader = None):
    """Export a character as a .zip file.

    The archive includes character.json (system_prompt, TTS config) and the
    knowledge base, so this needs the same guard as character creation —
    invite code or a premium/admin session — not anonymous access.
    """
    _require_creator_access(x_user_code, x_session_token)
    ch = char_mgr.get(char_id)
    # 导出包含 Prompt 和知识库：看不到的角色（别人的私有角色、客户角色）一律当不存在；
    # 别人公开的用户角色可以聊天，但 Prompt 和知识库只有创建者和管理员能导出
    account = accounts.resolve_session(x_session_token)
    owner = (ch or {}).get("owner")
    is_admin = bool(account and account["role"] == "admin")
    if not ch or not _can_view_character(account, ch) or (
            owner and not is_admin and not (account and account["username"] == owner)):
        raise HTTPException(status_code=404, detail=f"Character '{char_id}' not found")

    char_dir = Path(ch["_dir"])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(char_dir.rglob("*")):
            if f.is_file():
                arcname = str(f.relative_to(char_dir.parent))
                zf.write(f, arcname)
    buf.seek(0)

    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename={char_id}.zip"},
    )


# ── GET /health ─────────────────────────────────────────
@app.get("/health")
async def health():
    chars = char_mgr.all()
    return {
        "status": "ok",
        "tts_model": TTS_MODEL,
        "characters_loaded": len(chars),
        # 公开接口，只列系统角色——私有角色的 id 本身也不应外泄
        "characters": [c["id"] for c in chars if _character_visibility(c) == "system"],
        "minimax_configured": bool(MINIMAX_API_KEY),
    }


# ── Auth API ──────────────────────────────────────────
@app.post("/api/auth/verify")
async def auth_verify(body: dict):
    """Verify an invite code. Returns username if valid."""
    code = (body.get("code") or "").strip()
    username = _verify_user_code(code)
    if not username:
        raise HTTPException(status_code=401, detail="Invalid invite code")
    return {"ok": True, "username": username}


@app.get("/api/auth/me")
async def auth_me(x_user_code: UserCodeHeader = None):
    """Check current auth status from header."""
    username = _verify_user_code(x_user_code)
    return {
        "authenticated": bool(username),
        "username": username or "",
        "codes_configured": bool(USER_CODES),
    }


# ── Ops API helpers ────────────────────────────────────
def _human_duration(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _read_cgroup_int(path: str) -> int | None:
    """读 cgroup 数值文件；"max"（无限制）与读取失败都返回 None。"""
    try:
        raw = Path(path).read_text(encoding="utf-8").strip()
    except Exception:
        return None
    if raw in ("max", ""):
        return None
    try:
        return int(raw.split()[0])
    except (ValueError, IndexError):
        return None


def _container_memory() -> dict | None:
    """容器自身的内存额度与用量（cgroup v2 优先，回退 v1）。

    容器里读 /proc/meminfo 拿到的是宿主机数据，对运维毫无意义，
    所以这里优先按 cgroup 限额统计。
    """
    limit = _read_cgroup_int("/sys/fs/cgroup/memory.max")
    current = _read_cgroup_int("/sys/fs/cgroup/memory.current")
    if limit is None:
        limit = _read_cgroup_int("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        current = _read_cgroup_int("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    # v1 无限制时会给一个接近 2^63 的哨兵值
    if limit and limit > (1 << 62):
        limit = None
    if not limit or current is None:
        return None
    return {
        "total": limit,
        "available": max(limit - current, 0),
        "used": current,
        "percent": round((current / limit) * 100, 1) if limit else 0,
        "scope": "container",
    }


def _container_cpu_quota() -> float | None:
    """容器可用的 CPU 核数（cpu.max = "quota period"）。"""
    try:
        raw = Path("/sys/fs/cgroup/cpu.max").read_text(encoding="utf-8").strip().split()
        if len(raw) == 2 and raw[0] != "max":
            return round(int(raw[0]) / int(raw[1]), 2)
    except Exception:
        pass
    quota = _read_cgroup_int("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
    period = _read_cgroup_int("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
    if quota and period and quota > 0:
        return round(quota / period, 2)
    return None


def _read_meminfo() -> dict:
    container = _container_memory()
    if container:
        return container
    data: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, raw = line.split(":", 1)
            data[key] = int(raw.strip().split()[0]) * 1024
    except Exception:
        return {"total": 0, "available": 0, "used": 0, "percent": 0, "scope": "host"}
    total = data.get("MemTotal", 0)
    available = data.get("MemAvailable", 0)
    used = max(total - available, 0)
    percent = round((used / total) * 100, 1) if total else 0
    return {"total": total, "available": available, "used": used, "percent": percent, "scope": "host"}


def _system_resources() -> dict:
    try:
        uptime_seconds = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except Exception:
        uptime_seconds = 0
    try:
        load1, load5, load15 = os.getloadavg()
    except Exception:
        load1 = load5 = load15 = 0
    host_cores = os.cpu_count() or 1
    quota = _container_cpu_quota()
    cores = quota or host_cores
    # 容器里 / 是镜像层，运维真正关心的是数据卷所在的挂载点
    disk_path = str(DB_PATH.parent) if DB_PATH.parent.exists() else "/"
    disk = shutil.disk_usage(disk_path)
    db_size = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    # 容器内 /proc/uptime 是宿主机的，改用本进程存活时长
    proc_uptime = max(time.time() - PROCESS_STARTED_AT, 0)
    if IS_RAILWAY:
        uptime_seconds = proc_uptime
    return {
        "time": datetime.datetime.now(OPS_TZ).isoformat(),
        "timezone": "UTC+8",
        "platform": PLATFORM,
        "uptime_seconds": int(uptime_seconds),
        "uptime": _human_duration(uptime_seconds),
        "uptime_scope": "process" if IS_RAILWAY else "host",
        "cpu": {
            "cores": cores,
            "scope": "container" if quota else "host",
            "load_1": round(load1, 2),
            "load_5": round(load5, 2),
            "load_15": round(load15, 2),
            "load_percent": round(min((load1 / max(cores, 0.1)) * 100, 999), 1),
        },
        "memory": _read_meminfo(),
        "disk": {
            "mount": disk_path,
            "total": disk.total,
            "used": disk.used,
            "free": disk.free,
            "percent": round((disk.used / disk.total) * 100, 1) if disk.total else 0,
        },
        "database": {
            "path": str(DB_PATH),
            "exists": DB_PATH.exists(),
            "size": db_size,
        },
        "process": {
            "pid": os.getpid(),
            "cwd": str(Path.cwd()),
            "python": ".".join(map(str, os.sys.version_info[:3])),
        },
        "deployment": _deployment_info(),
    }


def _deployment_info() -> dict:
    """当前部署的身份信息。Railway 通过环境变量注入这些值。"""
    if not IS_RAILWAY:
        return {"platform": "local", "host": socket.gethostname()}
    return {
        "platform": "railway",
        "project": os.getenv("RAILWAY_PROJECT_NAME", ""),
        "service": os.getenv("RAILWAY_SERVICE_NAME", ""),
        "environment": RAILWAY_ENV,
        "region": os.getenv("RAILWAY_REPLICA_REGION", ""),
        "replica": os.getenv("RAILWAY_REPLICA_ID", "")[:12],
        "deployment": os.getenv("RAILWAY_DEPLOYMENT_ID", "")[:12],
        "url": os.getenv("RAILWAY_PUBLIC_DOMAIN", ""),
    }


def _service_list() -> list[dict]:
    """Report process and platform-managed service status."""
    dep = _deployment_info()
    detail = " · ".join(x for x in (dep.get("service"), dep.get("environment"), dep.get("region")) if x)
    services = [{
        "name": "digitalhuman (Railway)" if IS_RAILWAY else "digitalhuman (local)",
        "active": "active", "enabled": detail or PLATFORM,
        "status": "ok", "managed": PLATFORM,
    }]
    if IS_RAILWAY:
        services.append({
            "name": "Railway Edge / TLS",
            "active": "active" if dep.get("url") else "unknown",
            "enabled": dep.get("url") or "platform-managed",
            "status": "ok", "managed": "railway",
        })
    return services


def _recent_logs(lines: int = 200) -> str:
    """Read the process log buffer on Railway and during local development."""
    return RING_LOGS.dump(lines)


def _conversation_summary() -> dict:
    try:
        with sqlite3.connect(str(DB_PATH)) as conn:
            conn.row_factory = sqlite3.Row
            total = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
            today = datetime.datetime.now(OPS_TZ).date()
            tomorrow = today + datetime.timedelta(days=1)
            today = conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE time >= ? AND time < ?",
                (f"{today.isoformat()}T00:00:00", f"{tomorrow.isoformat()}T00:00:00"),
            ).fetchone()[0]
            per_char = conn.execute(
                "SELECT char_id, COUNT(*) as cnt FROM conversations GROUP BY char_id ORDER BY cnt DESC"
            ).fetchall()
            recent = conn.execute(
                "SELECT time, char_id, user_ip, user_msg, assistant_msg, llm_ms, tts_ms "
                "FROM conversations ORDER BY time DESC LIMIT 12"
            ).fetchall()
        return {
            "ok": True,
            "total": total,
            "today": today,
            "per_character": dict(per_char),
            "recent": [dict(r) for r in recent],
        }
    except Exception as e:
        return {"ok": False, "error": str(e), "total": 0, "today": 0, "per_character": {}, "recent": []}


def _diagnose(logs: str, resources: dict, services: list[dict]) -> list[dict]:
    items = []
    lines = [line for line in logs.splitlines() if line.strip()]
    ws_keepalive_lines = [
        line for line in lines
        if (
            "ConnectionClosedError" in line
            or "keepalive ping timeout" in line
            or "CloseCode.INTERNAL_ERROR" in line
        )
    ]
    error_lines = [
        line for line in lines
        if ("ERROR" in line or "CRITICAL" in line)
        and line not in ws_keepalive_lines
    ]
    warn_lines = [line for line in lines if "WARNING" in line]

    for service in services:
        if service["active"] != "active":
            items.append({
                "status": "error",
                "code": f"service-{service['name']}",
                "title": f"{service['name']} is not active",
                "description": f"Service status: {service['active']}.",
                "root_cause": "The process may have crashed, failed during boot, or been stopped manually.",
                "advice": ("Check the deployment logs in the Railway dashboard before redeploying."
                           if IS_RAILWAY
                           else "Check the local process logs before restarting."),
                "log": "",
            })

    if resources["disk"]["percent"] >= 85:
        items.append({
            "status": "warning",
            "code": "disk-high",
            "title": "Disk usage is high",
            "description": f"Root disk is {resources['disk']['percent']}% used.",
            "root_cause": "Logs, generated media, or SQLite backups may be accumulating.",
            "advice": "Archive old reports/media and check journal size before it reaches 95%.",
            "log": "",
        })

    if resources["memory"]["percent"] >= 85:
        items.append({
            "status": "warning",
            "code": "memory-high",
            "title": "Memory pressure is high",
            "description": f"Memory usage is {resources['memory']['percent']}%.",
            "root_cause": "Long sessions, media generation, or another process may be holding memory.",
            "advice": "Check top processes and recent traffic before restarting the app.",
            "log": "",
        })

    if resources["cpu"]["load_percent"] >= 90:
        items.append({
            "status": "warning",
            "code": "cpu-load-high",
            "title": "CPU load is high",
            "description": f"1-minute load is {resources['cpu']['load_1']} on {resources['cpu']['cores']} cores.",
            "root_cause": "Concurrent TTS/LLM traffic or background jobs may be saturating the instance.",
            "advice": "Check active WebSocket sessions and consider rate limiting if this repeats.",
            "log": "",
        })

    if ws_keepalive_lines:
        items.append({
            "status": "warning",
            "code": "ws-keepalive-timeout",
            "title": "WebSocket idle connection closed",
            "description": f"{len(ws_keepalive_lines)} keepalive timeout log line(s) detected.",
            "root_cause": "A browser tab or network path stopped responding to WebSocket ping frames; the app process stayed healthy.",
            "advice": "If this repeats during events, keep the client page active and check visitor network stability. Server timeouts have been relaxed.",
            "log": ws_keepalive_lines[-1][:260],
        })

    for line in error_lines[:6]:
        lower = line.lower()
        if "tts" in lower:
            root = "MiniMax TTS request, voice config, or network latency likely failed."
            advice = "Verify MINIMAX_API_KEY, voice_id, and upstream TTS status; retry a short diagnostic TTS."
        elif "llm" in lower or "chatcompletion" in lower:
            root = "MiniMax LLM request likely failed or timed out."
            advice = "Check API key validity, quota, and outbound network; inspect the full stack trace."
        elif "sqlite" in lower or "database" in lower or "conversation" in lower:
            root = "SQLite write/read path may be unavailable or locked."
            advice = "Check data directory permissions and database file size/locks."
        elif "websocket" in lower or " ws " in lower:
            root = "Client WebSocket disconnected or the dialogue loop raised an exception."
            advice = "Compare the log timestamp with traffic spikes and client browser errors."
        else:
            root = "Application log contains an unclassified error."
            advice = "Open the related log line and inspect surrounding entries."
        items.append({
            "status": "error",
            "code": "log-error",
            "title": "Recent application error",
            "description": line[:180],
            "root_cause": root,
            "advice": advice,
            "log": line,
        })

    for line in warn_lines[:3]:
        items.append({
            "status": "warning",
            "code": "log-warning",
            "title": "Recent warning",
            "description": line[:180],
            "root_cause": "The application recovered but reported a degraded condition.",
            "advice": "Review repeated warnings; a single warning may be harmless.",
            "log": line,
        })

    if not items:
        items.append({
            "status": "ok",
            "code": "healthy",
            "title": "No active exceptions detected",
            "description": "Services are active and recent logs do not show ERROR entries.",
            "root_cause": "No immediate root cause to investigate.",
            "advice": "Keep monitoring response latency, disk usage, and weekly report delivery.",
            "log": "",
        })
    return items


@app.get("/api/ops/resources")
async def ops_resources(x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    """Return system resource data for the ops console."""
    _require_ops_access(x_user_code, x_session_token)
    return {"ok": True, "resources": _system_resources(),
            "creation_queue": creation_tasks.metrics() if creation_tasks else {},
            "transcoding": media_executor.metrics() if media_executor else {}}


@app.get("/api/ops/status")
async def ops_status(x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    """Return service and app status for the ops console."""
    _require_ops_access(x_user_code, x_session_token)
    chars = char_mgr.list_all()
    services = _service_list()
    return {
        "ok": True,
        "app": {
            "status": "ok",
            "tts_model": TTS_MODEL,
            "characters_loaded": len(chars),
            "characters": [c["id"] for c in chars],
            "minimax_configured": bool(MINIMAX_API_KEY),
        },
        "services": services,
        "resources": _system_resources(),
        "conversations": _conversation_summary(),
    }


@app.get("/api/ops/diagnostics")
async def ops_diagnostics(lines: int = 300, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    """Return recent logs plus rule-based operational diagnostics."""
    _require_ops_access(x_user_code, x_session_token)
    lines = max(50, min(lines, 2000))
    resources = _system_resources()
    services = _service_list()
    logs = _recent_logs(lines)
    return {
        "ok": True,
        "items": _diagnose(logs, resources, services),
        "logs": logs,
        "resources": resources,
        "services": services,
    }


@app.get("/api/ops/token-plan")
async def ops_token_plan(response: Response, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    """Proxy MiniMax token plan usage without exposing the API key to the browser."""
    _require_ops_access(x_user_code, x_session_token)
    response.headers["Cache-Control"] = "no-store"
    api_key = (MINIMAX_TOKEN_PLAN_API_KEY or "").strip()
    if not api_key:
        return {"ok": False, "configured": False, "error": "MINIMAX_TOKEN_PLAN_API_KEY is not configured"}

    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=True) as client:
            res = await client.get(
                MINIMAX_TOKEN_PLAN_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
            )
        payload = res.json() if "application/json" in res.headers.get("content-type", "") else {"text": res.text[:2000]}
        return {
            "ok": res.is_success,
            "configured": True,
            "source": "minimax.token_plan.remains",
            "key_source": "MINIMAX_TOKEN_PLAN_API_KEY",
            "fetched_at": datetime.datetime.now(OPS_TZ).isoformat(),
            "status_code": res.status_code,
            "data": payload,
        }
    except Exception as e:
        logger.warning(f"MiniMax token plan query failed: {e}")
        return {"ok": False, "configured": True, "error": str(e)}


def _build_ops_chat_prompt(req: OpsChatRequest) -> tuple[str, str, list[dict]]:
    """Build a bounded, read-only ops prompt for JSON and streaming chat responses."""
    message = (req.message or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="message is required")

    resources = _system_resources()
    services = _service_list()
    logs = _recent_logs(180)
    diagnostics = _diagnose(logs, resources, services)
    conversations = _conversation_summary()
    chars = char_mgr.list_all()

    context = {
        "services": services,
        "app": {
            "tts_model": TTS_MODEL,
            "characters_loaded": len(chars),
            "characters": [c["id"] for c in chars],
            "minimax_configured": bool(MINIMAX_API_KEY),
        },
        "resources": resources,
        "conversations": {
            "total": conversations.get("total", 0),
            "today": conversations.get("today", 0),
            "per_character": conversations.get("per_character", {}),
        },
        "diagnostics": diagnostics[:8],
        "recent_log_excerpt": "\n".join(logs.splitlines()[-40:]),
    }
    safe_history = []
    for item in (req.history or [])[-6:]:
        role = item.get("role")
        content = str(item.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            safe_history.append({"role": role, "content": content[:800]})

    answer_language = "English" if (req.language or "").lower().startswith("en") else "中文"
    system = (
        "你是 Digital Human 平台的只读运维 Chatbot，生产环境部署在 Railway。"
        "只能基于提供的 JSON 运维上下文回答服务状态、日志异常、对话统计、角色配置路径和排查建议。"
        "不要编造未提供的数据，不要声称已经连接 SSH、重启服务、修改配置、扩缩容或执行任何命令。"
        "如果用户要求写操作，只给出需要人工二次确认的建议命令，并明确你没有执行。"
        f"回答要简洁、专业，使用{answer_language}；必要时列 2-4 条要点。"
        "不要输出密钥、密码、App Password、完整环境变量或敏感凭据。"
    )
    user_payload = (
        "用户问题：\n"
        f"{message[:1200]}\n\n"
        "运维上下文 JSON：\n"
        f"{json.dumps(context, ensure_ascii=False, default=str)[:12000]}"
    )
    if safe_history:
        user_payload += "\n\n最近对话上下文：\n" + json.dumps(safe_history, ensure_ascii=False)

    return system, user_payload, safe_history


@app.post("/api/ops/chat")
async def ops_chat(req: OpsChatRequest, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    """Simple read-only ops chatbot backed by the configured MiniMax API key."""
    _require_ops_access(x_user_code, x_session_token)
    if not MINIMAX_API_KEY:
        raise HTTPException(status_code=503, detail="MINIMAX_API_KEY not configured")

    system, user_payload, _safe_history = _build_ops_chat_prompt(req)
    provider = MiniMaxProvider(MINIMAX_API_KEY)
    answer = await provider.simple_text(system, user_payload, max_tokens=700, temperature=0.2)
    return {"ok": True, "answer": answer}


@app.post("/api/ops/chat/stream")
async def ops_chat_stream(req: OpsChatRequest, x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    """Stream the read-only ops chatbot response as Server-Sent Events."""
    _require_ops_access(x_user_code, x_session_token)
    if not MINIMAX_API_KEY:
        raise HTTPException(status_code=503, detail="MINIMAX_API_KEY not configured")

    system, user_payload, safe_history = _build_ops_chat_prompt(req)

    async def event_stream():
        full_answer: list[str] = []
        try:
            async for chunk in minimax_llm_stream(user_payload, safe_history, system_prompt=system):
                if not chunk:
                    continue
                full_answer.append(chunk)
                yield f"data: {json.dumps({'delta': chunk}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'done': True, 'answer': ''.join(full_answer)}, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Ops chatbot stream failed: {e}", exc_info=True)
            yield f"data: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/ops")
async def ops_console():
    """Canonical ops console entrypoint."""
    return RedirectResponse("/ops.html")


# ── Conversation History API ────────────────────────────
def _conversation_where(char: str = "", start: str = "", end: str = "") -> tuple[str, list]:
    clauses = []
    params: list = []
    if char:
        clauses.append("char_id=?")
        params.append(char)
    if start:
        clauses.append("time >= ?")
        params.append(f"{start[:10]}T00:00:00")
    if end:
        try:
            end_next = datetime.date.fromisoformat(end[:10]) + datetime.timedelta(days=1)
            clauses.append("time < ?")
            params.append(f"{end_next.isoformat()}T00:00:00")
        except ValueError:
            clauses.append("time <= ?")
            params.append(f"{end[:10]}T23:59:59")
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _fetch_conversations(limit: int = 200, char: str = "", start: str = "", end: str = "", offset: int = 0) -> tuple[int, list[dict]]:
    limit = max(1, min(int(limit), 20000))
    offset = max(0, int(offset))
    where, params = _conversation_where(char, start, end)
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        total = conn.execute(f"SELECT COUNT(*) FROM conversations{where}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM conversations{where} ORDER BY time DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    return total, [dict(r) for r in rows]


def _conversation_analytics(char: str = "", start: str = "", end: str = "") -> dict:
    where, params = _conversation_where(char, start, end)
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        total = conn.execute(f"SELECT COUNT(*) FROM conversations{where}", params).fetchone()[0]
        per_char = conn.execute(
            f"SELECT char_id, COUNT(*) as cnt FROM conversations{where} GROUP BY char_id ORDER BY cnt DESC",
            params,
        ).fetchall()
        daily = conn.execute(
            f"SELECT substr(time, 1, 10) as day, COUNT(*) as cnt FROM conversations{where} GROUP BY day ORDER BY day",
            params,
        ).fetchall()
        hourly_rows = conn.execute(
            f"SELECT substr(time, 12, 2) as hour, COUNT(*) as cnt FROM conversations{where} GROUP BY hour ORDER BY hour",
            params,
        ).fetchall()
        latency_expr = "COALESCE(llm_ms, 0) + COALESCE(tts_ms, 0)"
        latency_where = where + (" AND " if where else " WHERE ") + f"{latency_expr} > 0"
        avg_latency = conn.execute(
            f"SELECT AVG({latency_expr}) FROM conversations{latency_where}",
            params,
        ).fetchone()[0]
        latency_rows = conn.execute(
            f"SELECT {latency_expr} as ms FROM conversations{latency_where} ORDER BY time DESC LIMIT ?",
            [*params, 5000],
        ).fetchall()

    hourly = [0] * 24
    for row in hourly_rows:
        try:
            hour = int(row["hour"])
        except (TypeError, ValueError):
            continue
        if 0 <= hour < 24:
            hourly[hour] = row["cnt"]

    return {
        "total": total,
        "per_character": {r["char_id"]: r["cnt"] for r in per_char},
        "daily": {r["day"]: r["cnt"] for r in daily if r["day"]},
        "hourly": hourly,
        "avg_latency_ms": round(avg_latency or 0),
        "latencies": [r["ms"] for r in latency_rows],
        "latencies_truncated": len(latency_rows) >= 5000,
    }


@app.get("/api/conversations")
async def list_conversations(limit: int = 20, offset: int = 0, char: str = "", start: str = "", end: str = "",
                            x_user_code: UserCodeHeader = None,
                            x_session_token: accounts.SessionHeader = None):
    """Return recent conversation records. Optionally filter by char_id/date."""
    _require_data_access(x_user_code, x_session_token)
    try:
        total, rows = _fetch_conversations(limit, char, start, end, offset)
        return {"ok": True, "total": total, "limit": limit, "offset": offset, "conversations": rows}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/conversations/analytics")
async def conversation_analytics(char: str = "", start: str = "", end: str = "",
                                 x_user_code: UserCodeHeader = None,
                                 x_session_token: accounts.SessionHeader = None):
    """Return aggregate conversation metrics for dashboards without row sampling."""
    _require_data_access(x_user_code, x_session_token)
    try:
        return {"ok": True, **_conversation_analytics(char, start, end)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/conversations/stats")
async def conversation_stats(x_user_code: UserCodeHeader = None,
                             x_session_token: accounts.SessionHeader = None):
    """Show simple stats about saved conversations."""
    _require_data_access(x_user_code, x_session_token)
    try:
        with sqlite3.connect(str(DB_PATH)) as conn:
            total = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
            per_char = conn.execute(
                "SELECT char_id, COUNT(*) as cnt FROM conversations GROUP BY char_id ORDER BY cnt DESC"
            ).fetchall()
            today_key = datetime.datetime.now(OPS_TZ).date()
            tomorrow_key = today_key + datetime.timedelta(days=1)
            today = conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE time >= ? AND time < ?",
                (f"{today_key.isoformat()}T00:00:00", f"{tomorrow_key.isoformat()}T00:00:00"),
            ).fetchone()[0]
        return {"ok": True, "total": total, "today": today, "per_character": dict(per_char)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/ops/export/conversations")
async def export_conversations(start: str = "", end: str = "", char: str = "", fmt: str = "csv", x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    """Export conversation records for the selected date range."""
    _require_ops_access(x_user_code, x_session_token)
    total, rows = _fetch_conversations(20000, char, start, end)
    stamp = datetime.datetime.now(OPS_TZ).strftime("%Y%m%d-%H%M%S")
    if fmt.lower() == "json":
        payload = json.dumps({"ok": True, "total": total, "conversations": rows}, ensure_ascii=False, indent=2).encode("utf-8")
        return StreamingResponse(
            io.BytesIO(payload),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename=conversations-{stamp}.json"},
        )

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=["time", "char_id", "user_ip", "user_msg", "assistant_msg", "llm_ms", "tts_ms"])
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in writer.fieldnames})
    data = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return StreamingResponse(
        io.BytesIO(data),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=conversations-{stamp}.csv"},
    )


@app.get("/api/ops/export/logs")
async def export_logs(lines: int = 8000, start: str = "", end: str = "", level: str = "all", q: str = "", x_user_code: UserCodeHeader = None, x_session_token: accounts.SessionHeader = None):
    """Export filtered service logs."""
    _require_ops_access(x_user_code, x_session_token)
    raw = _recent_logs(max(10, min(lines, 20000)))
    q_l = q.lower().strip()
    level_l = level.lower().strip()
    out_lines = []
    for line in raw.splitlines():
        day = line[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", line) else ""
        if start and day and day < start[:10]:
            continue
        if end and day and day > end[:10]:
            continue
        lower = line.lower()
        if q_l and q_l not in lower:
            continue
        if level_l != "all" and level_l not in lower:
            continue
        out_lines.append(line)
    stamp = datetime.datetime.now(OPS_TZ).strftime("%Y%m%d-%H%M%S")
    data = ("\n".join(out_lines) + ("\n" if out_lines else "")).encode("utf-8")
    return StreamingResponse(
        io.BytesIO(data),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=digitalhuman-logs-{stamp}.txt"},
    )


# ── Log Viewer ────────────────────────────────────────
@app.get("/api/logs")
async def api_logs(lines: int = 30,
                   x_user_code: UserCodeHeader = None,
                   x_session_token: accounts.SessionHeader = None):
    """Return recent process logs from the in-memory buffer."""
    _require_data_access(x_user_code, x_session_token)
    try:
        lines = max(10, min(lines, 8000))
        return {"logs": _recent_logs(lines).strip(), "stderr": ""}
    except Exception as e:
        return {"logs": f"Error reading logs: {e}", "stderr": ""}


@app.get("/logs")
async def log_viewer():
    """Simple auto-refreshing log viewer page."""
    from fastapi.responses import HTMLResponse
    return HTMLResponse("""<!DOCTYPE html>
<html lang="zh-HK">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>DigitalHuman Logs</title>
<style>
  * { margin:0; padding:0; box-sizing:border-box; }
  body { background:#0a0a12; color:#c8d6e5; font:13px/1.5 'SF Mono', 'Fira Code', monospace; padding:16px; min-height:100vh; }
  .bar { position:sticky; top:0; background:rgba(10,10,18,.9); padding:8px 0; border-bottom:1px solid rgba(255,255,255,.06); margin-bottom:12px; display:flex; gap:12px; align-items:center; flex-wrap:wrap; }
  .bar a { color:#6b8ab0; text-decoration:none; font-size:11px; }
  .bar a:hover { color:#a0c4e8; }
  .bar select, .bar button { background:rgba(255,255,255,.05); border:1px solid rgba(255,255,255,.1); color:#a0b8d0; padding:4px 10px; border-radius:4px; font:inherit; cursor:pointer; }
  .bar button:hover { background:rgba(255,255,255,.1); }
  pre { white-space:pre-wrap; word-break:break-all; }
  .e { color:#ff6b6b; } .w { color:#ffd93d; } .i { color:#48dbfb; } .m { color:#888; }
</style>
</head>
<body>
<div class="bar">
  <b>DigitalHuman Logs</b>
  <label>行数: <select id="lines" onchange="fetchLogs()">
    <option>20</option><option selected>30</option><option>50</option><option>100</option>
  </select></label>
  <button onclick="fetchLogs()">重新整理</button>
  <label><input type="checkbox" id="auto" checked onchange="toggleAuto()"> 自動更新 (5s)</label>
  <span style="font-size:11px;color:#555;" id="ts"></span>
  <a href="/lobby.html">← 返回</a>
</div>
<pre id="out">載入中...</pre>
<script>
let timer = null;
// /api/logs 現在只認管理員會話，帶上 token 否則會一直 401
let SESSION_TOKEN = '';
try { SESSION_TOKEN = localStorage.getItem('dh_session_token') || ''; } catch(_) {}
// 日誌原文可能含使用者輸入（對話內容等），塞入 innerHTML 前必須轉義
function escapeHtml(s) { return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function highlight(line) {
  const safe = escapeHtml(line);
  if (/ERROR|CRITICAL|FATAL/.test(line)) return '<span class="e">'+safe+'</span>';
  if (/WARNING/.test(line)) return '<span class="w">'+safe+'</span>';
  if (/INFO/.test(line)) return '<span class="i">'+safe+'</span>';
  return '<span class="m">'+safe+'</span>';
}
async function fetchLogs() {
  const n = document.getElementById('lines').value;
  try {
    const r = await fetch('/api/logs?lines='+n, { headers: SESSION_TOKEN ? {'X-Session-Token': SESSION_TOKEN} : {} });
    const d = await r.json();
    document.getElementById('out').innerHTML = d.logs.split('\\n').map(highlight).join('\\n') || '(no logs)';
    document.getElementById('ts').textContent = new Date().toLocaleTimeString();
  } catch(e) {
    document.getElementById('out').textContent = '無法載入日誌，請檢查登入狀態及服務連線';
  }
}
function toggleAuto() {
  if (document.getElementById('auto').checked) { timer = setInterval(fetchLogs, 5000); }
  else { clearInterval(timer); }
}
fetchLogs();
toggleAuto();
</script>
</body>
</html>""")


# ── Static Files ───────────────────────────────────────
class MediaStaticFiles(StaticFiles):
    """只提供图片/视频。角色目录和创作任务目录里还有 character.json、
    knowledge.md、job.json（含 Prompt 与知识库），不能经 URL 直接下载。"""

    async def get_response(self, path: str, scope):
        if Path(path).suffix.lower() not in PUBLIC_MEDIA_SUFFIXES:
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)


def _purge_stale_generated() -> None:
    """清掉超过 7 天没完成的创作任务，Volume 空间有限。"""
    cutoff = time.time() - CREATE_JOB_TTL_SECONDS
    for base in (CREATE_JOBS_DIR, AGENT_TASKS_DIR):
        if not base.is_dir():
            continue
        for d in base.iterdir():
            try:
                if base == CREATE_JOBS_DIR and creation_tasks and creation_tasks.active(d.name):
                    continue
                if d.is_dir() and d.stat().st_mtime < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                continue


for _d in (GENERATED_DIR, USER_CHARACTERS_DIR):
    _d.mkdir(parents=True, exist_ok=True)
# 系统角色（git）与用户角色（Volume）的头像/视频
app.mount("/characters", MediaStaticFiles(directory=str(SYSTEM_CHARACTERS_DIR)), name="characters")
app.mount("/user-characters", MediaStaticFiles(directory=str(USER_CHARACTERS_DIR)), name="user-characters")
# Mount generated previews for the creation wizard
app.mount("/generated", MediaStaticFiles(directory=str(GENERATED_DIR)), name="generated")
# Mount the SPA (must be last)
app.mount("/", StaticFiles(directory="static", html=True), name="static")


# ── Main ───────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    import socket

    hostname = socket.gethostname()
    try:
        local_ip = socket.gethostbyname(hostname)
    except Exception:
        local_ip = "127.0.0.1"

    port = int(os.getenv("PORT", "8080"))

    B = "\033[1m"; G = "\033[32m"; Y = "\033[33m"; R = "\033[31m"; C = "\033[36m"; D = "\033[0m"
    print(f"{Y}{'═' * 50}{D}")
    print(f"  {B}🏯 数字人平台 — Digital Human Platform{D}")
    print(f"{Y}{'═' * 50}{D}")
    print(f"  {C}本地访问:{D}     http://localhost:{port}")
    print(f"  {C}局域网访问:{D}   http://{local_ip}:{port}")
    chars = char_mgr.list_all()
    print(f"  {C}已加载角色:{D}   {len(chars)} 个 ({', '.join(c['id'] for c in chars)})")
    print(f"  {C}TTS 模型:{D}     {TTS_MODEL}")
    mm_status = f"{G}✅ 已配置{D}" if MINIMAX_API_KEY else f"{R}❌ 未配置{D}"
    print(f"  {C}MiniMax:{D}      {mm_status}")
    print(f"{Y}{'═' * 50}{D}")

    uvicorn.run(
        "server:app",
        host="0.0.0.0",
        port=port,
        reload=False,
        workers=1,  # single worker for per-connection state safety
        log_level="info",
    )
