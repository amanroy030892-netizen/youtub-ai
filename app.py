"""StoryCraft AI — All-in-One Single-File YouTube Storytelling Automation Web App.
Upload this flat folder directly to GitHub and deploy free on Streamlit Community Cloud (share.streamlit.io).
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import textwrap
import threading
import time
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import edge_tts
import numpy as np
import requests
import streamlit as st
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer

load_dotenv()

st.set_page_config(
    page_title="StoryCraft AI — Web Automation Studio",
    page_icon="🎬",
    layout="wide",
)

# ============================================================
# Config & Constants
# ============================================================
BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "outputs"
DB_PATH = BASE_DIR / "storycraft_history.db"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

SUB_NICHES = {
    "Mystery & Unsolved Events": "cinematic moody noir lighting, atmospheric fog, historical mystery photography",
    "History & Historical Storytelling": "epic historical documentary cinematography, golden hour drama, authentic period details",
    "Psychology & Human Behavior": "minimalist editorial conceptual illustration, dramatic silhouettes, warm-cool contrast",
    "Business Origin & Rise-and-Fall": "modern editorial documentary photography, sleek boardrooms, vintage archives (narrative only, no financial advice)",
    "Philosophy & Stoicism Life Lessons": "serene marble sculpture aesthetic, warm candlelit library, timeless painterly lighting",
}

VOICE_PRESETS = {
    "Hindi": ["hi-IN-MadhurNeural", "hi-IN-SwaraNeural"],
    "English": ["en-IN-PrabhatNeural", "en-IN-NeerjaNeural", "en-US-AndrewMultilingualNeural", "en-GB-RyanNeural"],
}


def get_secret(key: str, default: str = "") -> str:
    """Read from session state (if active), Streamlit Secrets, or environment (thread-safe)."""
    try:
        if st.session_state.get(f"cfg_{key}"):
            return str(st.session_state[f"cfg_{key}"]).strip()
    except Exception:
        pass
    try:
        if key in st.secrets:
            return str(st.secrets[key]).strip()
    except Exception:
        pass
    return os.getenv(key, default).strip()


# ============================================================
# Local SQLite History (Deduplication + Analytics Feedback)
# ============================================================
def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(str(DB_PATH))
    c.row_factory = sqlite3.Row
    return c


def init_db() -> None:
    with _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS stories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                topic_hash TEXT UNIQUE NOT NULL,
                topic_title TEXT NOT NULL,
                niche TEXT NOT NULL,
                language TEXT NOT NULL,
                hook_line TEXT,
                script_json TEXT NOT NULL,
                viral_json TEXT,
                policy_json TEXT,
                monetization_json TEXT,
                long_video_path TEXT,
                short_video_path TEXT,
                thumbnail_path TEXT,
                youtube_long_id TEXT,
                youtube_short_id TEXT,
                privacy_status TEXT DEFAULT 'private',
                status TEXT DEFAULT 'generated'
            );
            CREATE TABLE IF NOT EXISTS metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT NOT NULL,
                video_title TEXT NOT NULL,
                niche TEXT,
                language TEXT,
                views INTEGER DEFAULT 0,
                ctr_percent REAL DEFAULT 0.0,
                retention_percent REAL DEFAULT 0.0,
                subs_gained INTEGER DEFAULT 0,
                notes TEXT
            );
            """
        )


def _topic_hash(title: str) -> str:
    return hashlib.sha256(" ".join(title.lower().split()).encode("utf-8")).hexdigest()[:24]


def get_existing_topics(limit: int = 40) -> list[str]:
    init_db()
    with _conn() as c:
        return [r["topic_title"] for r in c.execute("SELECT topic_title FROM stories ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]


def get_winning_patterns() -> str:
    init_db()
    with _conn() as c:
        rows = c.execute(
            "SELECT video_title, niche, views, ctr_percent, retention_percent, notes FROM metrics ORDER BY (ctr_percent + retention_percent) DESC LIMIT 6"
        ).fetchall()
    if not rows:
        return "No channel analytics yet. Focus on strong 3-5s curiosity-gap hooks and crisp pacing."
    return "\n".join(
        f"- {r['video_title']} [{r['niche']}]: {r['views']} views, CTR {r['ctr_percent']}%, Retention {r['retention_percent']}%. {r['notes'] or ''}"
        for r in rows
    )


def save_story(pack: dict[str, Any]) -> int:
    init_db()
    now = datetime.utcnow().isoformat()
    title = pack["script"].get("topic_title", "Untitled Story")
    th = _topic_hash(title)
    with _conn() as c:
        if c.execute("SELECT 1 FROM stories WHERE topic_hash=?", (th,)).fetchone():
            th = _topic_hash(f"{title}_{now}")
        cur = c.execute(
            """INSERT INTO stories (created_at, topic_hash, topic_title, niche, language, hook_line,
               script_json, viral_json, policy_json, monetization_json, long_video_path, short_video_path,
               thumbnail_path, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                now,
                th,
                title,
                pack["niche"],
                pack["language"],
                pack["script"].get("hook_line", ""),
                json.dumps(pack["script"], ensure_ascii=False),
                json.dumps(pack["viral"], ensure_ascii=False),
                json.dumps(pack["policy"], ensure_ascii=False),
                json.dumps(pack["monetization"], ensure_ascii=False),
                pack.get("long_result", {}).get("video_path", ""),
                pack.get("short_result", {}).get("video_path", ""),
                pack.get("thumbnail_path", ""),
                pack["policy"].get("status", "WARNING"),
            ),
        )
        return int(cur.lastrowid)


def list_stories(limit: int = 25) -> list[dict[str, Any]]:
    init_db()
    with _conn() as c:
        rows = c.execute("SELECT * FROM stories ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for k in ("script_json", "viral_json", "policy_json", "monetization_json"):
            try:
                d[k.replace("_json", "")] = json.loads(d[k] or "{}")
            except Exception:
                d[k.replace("_json", "")] = {}
        out.append(d)
    return out


# ============================================================
# Multi-Provider Free LLM Wrapper (Gemini -> Groq -> OpenRouter)
# ============================================================
def _extract_json(text: str) -> dict[str, Any]:
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned, strict=False)
    except json.JSONDecodeError:
        m = re.search(r"(\{.*\})", cleaned, flags=re.DOTALL)
        if m:
            return json.loads(m.group(1), strict=False)
        raise ValueError("LLM did not return valid JSON.")


def llm_json(prompt: str, system_prompt: str = "Return ONLY valid JSON.", temperature: float = 0.75) -> tuple[dict[str, Any], str]:
    gemini_key = get_secret("GEMINI_API_KEY")
    groq_key = get_secret("GROQ_API_KEY")
    openrouter_key = get_secret("OPENROUTER_API_KEY")

    providers = []
    if gemini_key:
        providers.append(("gemini", gemini_key))
    if groq_key:
        providers.append(("groq", groq_key))
    if openrouter_key:
        providers.append(("openrouter", openrouter_key))
    if not providers:
        raise RuntimeError("No free LLM API key configured. Enter GEMINI_API_KEY, GROQ_API_KEY, or OPENROUTER_API_KEY in the sidebar.")

    errors = []
    for name, key in providers:
        for attempt in range(2):
            try:
                if name == "gemini":
                    model = get_secret("GEMINI_MODEL", "gemini-2.5-flash")
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
                    payload = {
                        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                        "systemInstruction": {"parts": [{"text": system_prompt}]},
                        "generationConfig": {"temperature": temperature, "responseMimeType": "application/json"},
                    }
                    r = requests.post(url, json=payload, timeout=90)
                    r.raise_for_status()
                    raw = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                elif name == "groq":
                    model = get_secret("GROQ_MODEL", "openai/gpt-oss-120b")
                    r = requests.post(
                        "https://api.groq.com/openai/v1/chat/completions",
                        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                        json={
                            "model": model,
                            "temperature": temperature,
                            "max_tokens": 4096,
                            "response_format": {"type": "json_object"},
                            "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}],
                        },
                        timeout=90,
                    )
                    r.raise_for_status()
                    raw = r.json()["choices"][0]["message"]["content"]
                else:
                    model = get_secret("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free")
                    r = requests.post(
                        "https://openrouter.ai/api/v1/chat/completions",
                        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                        json={"model": model, "temperature": temperature, "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}]},
                        timeout=90,
                    )
                    r.raise_for_status()
                    raw = r.json()["choices"][0]["message"]["content"]
                return _extract_json(raw), name
            except Exception as exc:
                errors.append(f"{name}: {exc}")
                time.sleep(1.5)
    raise RuntimeError("All AI providers failed: " + " | ".join(errors))


# ============================================================
# 4-Agent AI Pipeline
# ============================================================
def run_all_agents(niche: str, language: str, target_mins: float, custom_topic: str, status_box) -> tuple[dict, dict, dict, dict, dict]:
    existing = get_existing_topics()
    patterns = get_winning_patterns()
    style_hint = SUB_NICHES.get(niche, "cinematic documentary")
    num_scenes = max(12, min(32, round((target_mins * 60) / 10)))
    lang_rule = (
        "Write all narration_text, hook_line, and short_cta in natural conversational Hindi (Devanagari). Keep visual_prompt fields in detailed English."
        if language == "Hindi"
        else "Write all narration_text, hook_line, and short_cta in crisp cinematic English. Keep visual_prompt fields in detailed English."
    )
    amazon_tag = get_secret("AMAZON_AFFILIATE_TAG_IN", "yourtag-21")
    feedback = ""
    script_d, viral_d, policy_d = {}, {}, {}
    used = {}

    for attempt in range(1, 4):
        status_box.info(f"Agent 1 (Storyteller) — Attempt {attempt}/3...")
        script_p = f"""Create an original, monetization-safe YouTube story pack.
Niche: {niche} | Language: {language} | Style: {style_hint} | Scenes: {num_scenes}
Topic Seed: {custom_topic if custom_topic and attempt == 1 else "Invent ONE fresh lesser-known story"}
Avoid repeating: {existing[:20]}
Winning patterns: {patterns}
{feedback}
{lang_rule}
Rules: 3-5s curiosity-gap hook (no "Hello guys"), open loop every 4 scenes, NO medical/legal/financial advice.
Return JSON:
{{"topic_title":"str","core_angle":"str","hook_line":"str","bilingual_summary_other":"str",
"scenes":[{{"scene_number":1,"narration_text":"14-20 words","visual_prompt":"detailed English image prompt, no text","camera_motion":"zoom_in|zoom_out|pan_left|pan_right"}}],
"short_clip":{{"short_cta":"str","scenes":[{{"scene_number":1,"narration_text":"str","visual_prompt":"vertical 9:16 English prompt, no text","camera_motion":"zoom_in|zoom_out"}}]}}}}"""
        script_d, p1 = llm_json(script_p, temperature=0.82)
        used["story"] = p1

        status_box.info("Agent 2 (Viral Growth & SEO)...")
        viral_p = f"""Optimize packaging for YouTube storytelling video:
Topic: {script_d.get('topic_title')} | Niche: {niche} | Language: {language}
Hook: {script_d.get('hook_line')}
Return JSON:
{{"titles":["t1","t2","t3"],"thumbnail_image_prompt":"English 16:9 prompt no text","thumbnail_overlay_text":"2-3 words",
"seo_description":"str","chapters":"00:00 The Hook\\n00:45 Backstory\\n02:15 Turning Point\\n03:45 Lesson",
"tags":["tag1","tag2"],"hashtags":["#tag1","#tag2"],"short_title":"str","pinned_comment_poll":"Question + A/B/C"}}"""
        viral_d, p2 = llm_json(viral_p, temperature=0.7)
        used["viral"] = p2

        status_box.info("Agent 3 (Policy Guard Audit)...")
        narration = " ".join(s.get("narration_text", "") for s in script_d.get("scenes", []))
        bad_hits = [w for w in ["cure cancer", "buy this stock", "double your money", "100% profit", "evade tax"] if w in narration.lower()]
        pol_p = f"""Audit for YouTube Community Guidelines & Monetization (reject inauthentic/repetitive content, copyright risk, misleading clickbait, graphic violence, medical/legal/financial advice).
Titles: {viral_d.get('titles')}
Script: {narration[:3000]}
Return JSON:
{{"status":"PASS|WARNING|FAIL","risk_score":15,"ai_disclosure_required":true,"reasons":["str"],"exact_fixes":["str"]}}"""
        policy_d, p3 = llm_json(pol_p, temperature=0.2)
        used["policy"] = p3
        if bad_hits:
            policy_d["status"] = "FAIL"
            policy_d["risk_score"] = 85
            policy_d.setdefault("reasons", []).extend(bad_hits)
        if policy_d.get("status") != "FAIL":
            break
        feedback = f"FIX POLICY FAILURES: {policy_d.get('reasons')} | {policy_d.get('exact_fixes')}"

    status_box.info("Agent 4 (Monetization & Affiliates)...")
    mon_p = f"""Suggest Day-1 monetization assets for: {script_d.get('topic_title')} ({niche}, {language}).
Return JSON:
{{"affiliate_items":[{{"product_name":"str","why_it_fits":"str","amazon_query":"str"}}],
"affiliate_disclosure":"Disclosure: Some links may be affiliate links at no extra cost to you.",
"description_top_block":"str","reels_caption":"str","sponsor_cold_email":"str"}}"""
    mon_d, p4 = llm_json(mon_p, temperature=0.65)
    used["monetization"] = p4
    for item in mon_d.get("affiliate_items", []):
        q = quote_plus(item.get("amazon_query") or item.get("product_name", "books"))
        item["amazon_in_url"] = f"https://www.amazon.in/s?k={q}&tag={amazon_tag}"
    return script_d, viral_d, policy_d, mon_d, used


# ============================================================
# Media Pipeline (TTS + Images + Ken Burns Video + PDF eBook)
# ============================================================
def gen_tts(text: str, voice: str, out_path: Path) -> Path:
    """Generate voiceover via edge-tts with retries + alternate voice + gTTS fallback."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    clean_text = text.strip() or "..."
    alt_voice = "hi-IN-SwaraNeural" if voice.startswith("hi-") else "en-US-AriaNeural"
    voices_to_try = [voice] if alt_voice == voice else [voice, alt_voice]

    for v in voices_to_try:
        for attempt in range(4):
            try:
                async def _run(_v=v):
                    comm = edge_tts.Communicate(text=clean_text, voice=_v)
                    await comm.save(str(out_path))
                try:
                    asyncio.run(_run())
                except RuntimeError:
                    loop = asyncio.new_event_loop()
                    try:
                        loop.run_until_complete(_run())
                    finally:
                        loop.close()
                if out_path.exists() and out_path.stat().st_size > 1000:
                    return out_path
            except Exception:
                time.sleep(1.5 * (attempt + 1))

    # Rock-solid free fallback: gTTS (never fails due to Edge WebSocket blocks)
    from gtts import gTTS
    lang_code = "hi" if voice.startswith("hi-") else "en"
    gTTS(text=clean_text, lang=lang_code, slow=False).save(str(out_path))
    return out_path


def gen_image(prompt: str, out_path: Path, width: int = 1280, height: int = 720, label: str = "") -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    seed = random.randint(1000, 999999)
    try:
        url = f"https://image.pollinations.ai/prompt/{quote(prompt + ', cinematic, no text, no watermark')}?width={width}&height={height}&seed={seed}&nologo=true"
        r = requests.get(url, timeout=40)
        r.raise_for_status()
        img = Image.open(BytesIO(r.content)).convert("RGB").resize((width, height), Image.Resampling.LANCZOS)
        img.save(str(out_path), "JPEG", quality=90)
        return out_path
    except Exception:
        pass

    hf_key = get_secret("HF_API_KEY")
    if hf_key:
        try:
            r = requests.post(
                "https://api-inference.huggingface.co/models/black-forest-labs/FLUX.1-schnell",
                headers={"Authorization": f"Bearer {hf_key}"},
                json={"inputs": prompt + ", cinematic, no text"},
                timeout=45,
            )
            r.raise_for_status()
            img = Image.open(BytesIO(r.content)).convert("RGB").resize((width, height), Image.Resampling.LANCZOS)
            img.save(str(out_path), "JPEG", quality=90)
            return out_path
        except Exception:
            pass

    # Clean stylized local fallback so rendering never crashes
    c1, c2 = random.choice([((15, 23, 42), (79, 70, 229)), ((28, 18, 36), (134, 65, 110)), ((16, 40, 36), (45, 120, 108))])
    img = Image.new("RGB", (width, height), c1)
    draw = ImageDraw.Draw(img)
    for y in range(height):
        t = y / max(1, height - 1)
        draw.line([(0, y), (width, y)], fill=(int(c1[0]*(1-t)+c2[0]*t), int(c1[1]*(1-t)+c2[1]*t), int(c1[2]*(1-t)+c2[2]*t)))
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", max(22, width // 36))
    except Exception:
        font = ImageFont.load_default()
    draw.multiline_text((width // 2, height // 2), f"{label}\n" + "\n".join(textwrap.wrap(prompt[:100], 34)), fill=(240, 244, 250), font=font, anchor="mm", align="center")
    img.save(str(out_path), "JPEG", quality=90)
    return out_path


def render_mp4(assets: list[dict], out_mp4: Path, width: int, height: int) -> dict[str, Any]:
    from moviepy.editor import AudioFileClip, VideoClip, concatenate_videoclips
    clips, auds = [], []
    for i, a in enumerate(assets):
        aud = AudioFileClip(a["audio"])
        auds.append(aud)
        dur = max(2.5, float(aud.duration) + 0.15)
        img = Image.open(a["image"]).convert("RGB").resize((int(width * 1.1), int(height * 1.1)), Image.Resampling.LANCZOS)
        arr = np.array(img)
        sw, sh = img.size
        def make_frame(t, _arr=arr, _dur=dur, _sw=sw, _sh=sh, _i=i):
            p = max(0.0, min(1.0, t / _dur))
            z = (1.0 + 0.07 * p) if _i % 2 == 0 else (1.07 - 0.07 * p)
            cw, ch = int(_sw / z), int(_sh / z)
            x0, y0 = (_sw - cw) // 2, (_sh - ch) // 2
            crop = _arr[y0:y0+ch, x0:x0+cw]
            return np.array(Image.fromarray(crop).resize((width, height), Image.Resampling.BILINEAR))
        clip = VideoClip(make_frame, duration=dur).set_audio(aud)
        if i > 0:
            clip = clip.crossfadein(0.25)
        clips.append(clip)
    final = concatenate_videoclips(clips, method="compose", padding=-0.2)
    final.write_videofile(str(out_mp4), fps=24, codec="libx264", audio_codec="aac", threads=2, logger=None)
    dur_total = float(final.duration)
    final.close()
    for x in auds:
        try: x.close()
        except Exception: pass
    return {"video_path": str(out_mp4), "duration_sec": round(dur_total, 1)}


def build_ebook_pdf(stories: list[dict], out_pdf: Path, title: str) -> Path:
    doc = SimpleDocTemplate(str(out_pdf), pagesize=A4, rightMargin=0.75*inch, leftMargin=0.75*inch, topMargin=0.75*inch, bottomMargin=0.75*inch)
    styles = getSampleStyleSheet()
    h_style = ParagraphStyle("H", parent=styles["Heading1"], textColor=colors.HexColor("#1E3A8A"))
    b_style = ParagraphStyle("B", parent=styles["Normal"], fontSize=11, leading=16, spaceAfter=8)
    elems = [Spacer(1, 2*inch), Paragraph(title, styles["Title"]), PageBreak()]
    for i, s in enumerate(stories, 1):
        elems.append(Paragraph(f"{i}. {s.get('topic_title', 'Story')}", h_style))
        for sc in s.get("script", {}).get("scenes", []):
            elems.append(Paragraph(sc.get("narration_text", "").replace("&", "&amp;"), b_style))
        elems.append(PageBreak())
    doc.build(elems)
    return out_pdf


def _ensure_yt_files() -> tuple[Path, Path]:
    """Ensure client_secrets.json and token.json exist from uploads or Streamlit Secrets."""
    cs_path = BASE_DIR / "client_secrets.json"
    tok_path = BASE_DIR / "token.json"
    cs_secret = get_secret("YOUTUBE_CLIENT_SECRETS_JSON")
    if cs_secret and not cs_path.exists():
        cs_path.write_text(cs_secret, encoding="utf-8")
    tok_secret = get_secret("YOUTUBE_TOKEN_JSON")
    if tok_secret and not tok_path.exists():
        tok_path.write_text(tok_secret, encoding="utf-8")
    return cs_path, tok_path


def _yt_connected() -> bool:
    _, tok_path = _ensure_yt_files()
    return tok_path.exists() and tok_path.stat().st_size > 20


def build_mobile_oauth_url(cs_path: Path) -> str:
    """Create a Google OAuth consent URL usable directly on mobile (localhost redirect copy-back)."""
    from google_auth_oauthlib.flow import Flow
    flow = Flow.from_client_secrets_file(
        str(cs_path),
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
        redirect_uri="http://localhost",
    )
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    return auth_url


def finish_mobile_oauth(cs_path: Path, tok_path: Path, pasted_url_or_code: str) -> str:
    """Exchange pasted localhost redirect URL (or raw code) for a permanent refresh token."""
    from urllib.parse import parse_qs, urlparse
    from google_auth_oauthlib.flow import Flow

    raw = pasted_url_or_code.strip()
    if raw.startswith("http"):
        qs = parse_qs(urlparse(raw).query)
        auth_code = (qs.get("code") or [""])[0]
    else:
        auth_code = raw
    if not auth_code:
        raise ValueError("URL mein 'code=' nahi mila. Poora address bar URL copy karke paste karein.")

    flow = Flow.from_client_secrets_file(
        str(cs_path),
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
        redirect_uri="http://localhost",
    )
    flow.fetch_token(code=auth_code)
    tok_json = flow.credentials.to_json()
    tok_path.write_text(tok_json, encoding="utf-8")
    return tok_json


def upload_youtube_api(video_path: Path, title: str, desc: str, tags: list[str], privacy: str, synthetic: bool, client_secrets_file: Path, token_file: Path) -> str:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
    if not token_file.exists():
        raise FileNotFoundError("YouTube abhi link nahi hai. Tab 2 mein jaakar 'Connect YouTube' complete karein.")
    creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            token_file.write_text(creds.to_json(), encoding="utf-8")
        else:
            raise RuntimeError("YouTube token expire ho gaya. Tab 2 mein dobara connect karein.")

    yt = build("youtube", "v3", credentials=creds)
    body = {
        "snippet": {"title": title[:100], "description": desc[:4900], "tags": tags[:20], "categoryId": "24"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False, "containsSyntheticMedia": bool(synthetic)},
    }
    media = MediaFileUpload(str(video_path), chunksize=-1, resumable=True, mimetype="video/mp4")
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return resp.get("id", "")

# ============================================================
# Background Job Runner (survives mobile app switching / reload)
# ============================================================
JOB_FILE = BASE_DIR / "job_status.json"


@st.cache_resource
def _get_job_lock() -> threading.Lock:
    return threading.Lock()


def read_job_status() -> dict[str, Any]:
    if JOB_FILE.exists():
        try:
            return json.loads(JOB_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"state": "idle", "message": "", "progress": 0.0, "error": "", "pack": None, "updated_at": ""}


def write_job_status(data: dict[str, Any]) -> None:
    data["updated_at"] = datetime.now().strftime("%H:%M:%S")
    tmp = JOB_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(JOB_FILE)


class _BgStatusBox:
    """Thread-safe status reporter writing progress directly to job_status.json."""
    def info(self, msg: str) -> None:
        st_data = read_job_status()
        st_data.update({"state": "running", "message": msg, "error": ""})
        write_job_status(st_data)

    def progress(self, pct: float, text: str = ""):
        st_data = read_job_status()
        st_data.update({"state": "running", "message": text or st_data.get("message", ""), "progress": float(pct)})
        write_job_status(st_data)
        return self


def _snapshot_secrets() -> dict[str, str]:
    keys = ["GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY", "GEMINI_MODEL", "GROQ_MODEL", "OPENROUTER_MODEL", "HF_API_KEY", "AMAZON_AFFILIATE_TAG_IN", "YOUTUBE_CLIENT_SECRETS_JSON", "YOUTUBE_TOKEN_JSON"]
    return {k: get_secret(k) for k in keys if get_secret(k)}


def _bg_worker(niche: str, language: str, voice: str, target_mins: float, custom_topic: str, render_videos: bool, auto_upload: bool, auto_privacy: str, secrets_env: dict[str, str]) -> None:
    # Inject secrets into os.environ for thread-safe access outside Streamlit ScriptRunContext
    for k, v in secrets_env.items():
        if v:
            os.environ[k] = v
    box = _BgStatusBox()
    try:
        box.progress(0.05, "Starting 4 AI Agents in background...")
        script_d, viral_d, policy_d, mon_d, used = run_all_agents(niche, language, target_mins, custom_topic, box)
        run_dir = OUTPUT_DIR / datetime.now().strftime("%Y%m%d_%H%M%S")
        run_dir.mkdir(parents=True, exist_ok=True)
        box.progress(0.30, "Generating thumbnail image...")
        thumb = gen_image(viral_d.get("thumbnail_image_prompt", script_d.get("topic_title", "story")), run_dir / "thumb.jpg", 1280, 720, "THUMBNAIL")
        long_res, short_res = {}, {}
        if render_videos:
            scenes = script_d.get("scenes", [])
            l_assets = []
            for i, sc in enumerate(scenes, 1):
                box.progress(0.32 + 0.25 * (i / max(1, len(scenes))), f"Long scene {i}/{len(scenes)} (image + voice)...")
                im = gen_image(sc.get("visual_prompt", "cinematic"), run_dir / f"l_{i}.jpg", 1280, 720, f"Scene {i}")
                au = gen_tts(sc.get("narration_text", ""), voice, run_dir / f"l_{i}.mp3")
                l_assets.append({"image": str(im), "audio": str(au)})
            box.progress(0.62, "Rendering 16:9 Long video (keep waiting or switch apps freely)...")
            long_res = render_mp4(l_assets, run_dir / "long_16x9.mp4", 1280, 720)

            s_scenes = script_d.get("short_clip", {}).get("scenes", []) or scenes[:6]
            s_assets = []
            for i, sc in enumerate(s_scenes, 1):
                box.progress(0.75 + 0.12 * (i / max(1, len(s_scenes))), f"Short scene {i}/{len(s_scenes)} (image + voice)...")
                im = gen_image(sc.get("visual_prompt", "vertical cinematic"), run_dir / f"s_{i}.jpg", 720, 1280, f"Short {i}")
                au = gen_tts(sc.get("narration_text", ""), voice, run_dir / f"s_{i}.mp3")
                s_assets.append({"image": str(im), "audio": str(au)})
            box.progress(0.90, "Rendering 9:16 Short video...")
            short_res = render_mp4(s_assets, run_dir / "short_9x16.mp4", 720, 1280)

        pack = {
            "niche": niche, "language": language, "providers": used,
            "script": script_d, "viral": viral_d, "policy": policy_d, "monetization": mon_d,
            "thumbnail_path": str(thumb), "long_result": long_res, "short_result": short_res,
        }
        pack["id"] = save_story(pack)

        # Optional 1-click Auto-Upload right after rendering completes
        if auto_upload and policy_d.get("status") != "FAIL" and long_res.get("video_path"):
            cs_p, tok_p = _ensure_yt_files()
            if tok_p.exists():
                try:
                    box.progress(0.95, f"Auto-uploading 16:9 Long video to YouTube ({auto_privacy})...")
                    long_id = upload_youtube_api(
                        Path(long_res["video_path"]),
                        viral_d.get("titles", [script_d.get("topic_title", "Story")])[0],
                        f"{mon_d.get('description_top_block','')}\n\n{viral_d.get('seo_description','')}\n\n{viral_d.get('chapters','')}",
                        viral_d.get("tags", []),
                        auto_privacy,
                        bool(policy_d.get("ai_disclosure_required", True)),
                        cs_p,
                        tok_p,
                    )
                    pack["youtube_long_id"] = long_id
                    if short_res.get("video_path"):
                        box.progress(0.98, f"Auto-uploading 9:16 Short to YouTube ({auto_privacy})...")
                        short_id = upload_youtube_api(
                            Path(short_res["video_path"]),
                            viral_d.get("short_title", script_d.get("topic_title", "Short")[:55]),
                            f"{viral_d.get('short_description', '')}\n\n#Shorts",
                            viral_d.get("tags", [])[:12],
                            auto_privacy,
                            bool(policy_d.get("ai_disclosure_required", True)),
                            cs_p,
                            tok_p,
                        )
                        pack["youtube_short_id"] = short_id
                except Exception as up_exc:
                    pack["upload_error"] = str(up_exc)

        write_job_status({"state": "done", "message": "Complete video pack generated!", "progress": 1.0, "error": "", "pack": pack})
    except Exception as e:
        write_job_status({"state": "error", "message": "Generation failed.", "progress": 0.0, "error": str(e), "pack": None})

# ============================================================
# Streamlit Web Dashboard UI
# ============================================================
init_db()

with st.sidebar:
    st.title("StoryCraft AI")
    st.caption("Flat Single-Folder Web Studio")
    niche = st.selectbox("Niche", list(SUB_NICHES.keys()))
    language = st.radio("Language", ["Hindi", "English"], horizontal=True)
    voice = st.selectbox("Voice (edge-tts)", VOICE_PRESETS[language])
    target_mins = st.slider("Length (mins)", 2.0, 5.5, 2.5, 0.5)
    custom_topic = st.text_input("Optional Topic Seed")
    render_videos = st.checkbox("Render MP4 Videos", value=True)
    st.divider()
    st.subheader("Free AI Keys (Enter any 1)")
    st.text_input("Gemini API Key", type="password", key="cfg_GEMINI_API_KEY", value=os.getenv("GEMINI_API_KEY", ""))
    st.text_input("Groq API Key", type="password", key="cfg_GROQ_API_KEY", value=os.getenv("GROQ_API_KEY", ""))
    st.text_input("OpenRouter API Key", type="password", key="cfg_OPENROUTER_API_KEY", value=os.getenv("OPENROUTER_API_KEY", ""))
    st.text_input("Amazon India Tag", key="cfg_AMAZON_AFFILIATE_TAG_IN", value=os.getenv("AMAZON_AFFILIATE_TAG_IN", "yourtag-21"))

tab_create, tab_yt, tab_monet, tab_hist = st.tabs(["1. Create Pack", "2. Link YouTube (Auto Upload)", "3. Monetize & eBook", "4. History"])

with tab_create:
    st.title("1-Click YouTube Storytelling Web App")
    st.caption("Background mode ON — आप बीच में दूसरा ऐप खोलें या फ़ोन लॉक करें, काम सर्वर पर चलता रहेगा।")

    job = read_job_status()
    is_running = (job.get("state") == "running")

    yt_ready = _yt_connected()
    au1, au2 = st.columns([2, 1])
    auto_upload = au1.checkbox(
        "Auto-upload to YouTube right after video finishes",
        value=yt_ready,
        disabled=not yt_ready,
        help="Link YouTube in Tab 2 first to enable 1-click auto-upload.",
    )
    auto_privacy = au2.selectbox("Privacy", ["private", "unlisted", "public"], index=0, key="tab1_priv")
    if not yt_ready:
        st.caption("ℹ️ Auto-upload ON karne ke liye pehle **Tab 2 (Link YouTube)** mein ek baar apna channel connect karein.")

    col_btn1, col_btn2 = st.columns([3, 1])
    start_clicked = col_btn1.button(
        "🚀 Generate Full Video Pack (Runs in Background)",
        type="primary",
        disabled=is_running,
        use_container_width=True,
    )
    if col_btn2.button("🔄 Refresh Status", use_container_width=True):
        st.rerun()

    if start_clicked:
        lock = _get_job_lock()
        with lock:
            cur = read_job_status()
            if cur.get("state") != "running":
                secrets_env = _snapshot_secrets()
                if not any(secrets_env.get(k) for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY")):
                    st.error("Add GEMINI_API_KEY, GROQ_API_KEY, or OPENROUTER_API_KEY in Secrets or sidebar first.")
                else:
                    write_job_status({"state": "running", "message": "Starting background job...", "progress": 0.02, "error": "", "pack": None})
                    t = threading.Thread(
                        target=_bg_worker,
                        args=(niche, language, voice, target_mins, custom_topic, render_videos, auto_upload, auto_privacy, secrets_env),
                        daemon=True,
                    )
                    t.start()
                    st.rerun()

    job = read_job_status()
    if job.get("state") == "running":
        st.info(f"⏳ Background mein chal raha hai ({job.get('updated_at', '')}): {job.get('message', '')}")
        st.progress(max(0.0, min(1.0, float(job.get("progress", 0.05)))))
        st.caption("Ab aap doosra app khol sakte hain — wapas aakar **Refresh Status** dabayein ya wait karein.")
        time.sleep(4)
        st.rerun()
    elif job.get("state") == "error":
        st.error(f"Error: {job.get('error', 'Unknown error')}")
    elif job.get("state") == "done" and job.get("pack"):
        st.session_state["pack"] = job["pack"]
        st.success(f"✅ Video pack ready! (Completed at {job.get('updated_at', '')})")
        if job["pack"].get("youtube_long_id"):
            st.success(f"📺 YouTube Long Uploaded! https://www.youtube.com/watch?v={job['pack']['youtube_long_id']}")
        if job["pack"].get("youtube_short_id"):
            st.success(f"📱 YouTube Short Uploaded! https://www.youtube.com/watch?v={job['pack']['youtube_short_id']}")
        if job["pack"].get("upload_error"):
            st.warning(f"YouTube auto-upload error: {job['pack']['upload_error']}")

    pack = st.session_state.get("pack")
    if pack:
        pol = pack["policy"]
        if pol.get("status") == "PASS":
            st.success(f"POLICY GUARD: PASS (Risk {pol.get('risk_score', 15)}/100)")
        elif pol.get("status") == "WARNING":
            st.warning(f"POLICY GUARD: WARNING (Risk {pol.get('risk_score', 40)}/100)")
        else:
            st.error(f"POLICY GUARD: FAIL (Risk {pol.get('risk_score', 80)}/100)")

        c1, c2 = st.columns(2)
        with c1:
            st.subheader(pack["script"].get("topic_title", ""))
            st.write(f"**Hook:** {pack['script'].get('hook_line', '')}")
            st.write("**Titles:**", pack["viral"].get("titles", []))
            st.text_area("SEO Description", value=f"{pack['monetization'].get('description_top_block','')}\n\n{pack['viral'].get('seo_description','')}\n\n{pack['viral'].get('chapters','')}", height=180)
        with c2:
            tp = pack.get("thumbnail_path", "")
            if tp and Path(tp).exists():
                st.image(tp, caption="Thumbnail Preview")
                st.download_button("⬇️ Download Thumbnail", data=Path(tp).read_bytes(), file_name="thumbnail.jpg", mime="image/jpeg")
            lv = pack.get("long_result", {}).get("video_path", "")
            if lv and Path(lv).exists():
                st.video(lv)
                st.download_button("⬇️ Download 16:9 Long Video (MP4)", data=Path(lv).read_bytes(), file_name="long_16x9.mp4", mime="video/mp4")
            sv = pack.get("short_result", {}).get("video_path", "")
            if sv and Path(sv).exists():
                st.video(sv)
                st.download_button("⬇️ Download 9:16 Short (MP4)", data=Path(sv).read_bytes(), file_name="short_9x16.mp4", mime="video/mp4")

with tab_yt:
    st.header("YouTube Linking & Safe Auto-Upload (Mobile Friendly — No PC Needed!)")
    cs_path, tok_path = _ensure_yt_files()

    if tok_path.exists():
        st.success("✅ YouTube Channel Connected! Ab Tab 1 mein **Auto-upload** checkbox ON karke 1-click mein video banakar upload karein.")
    else:
        st.warning("YouTube abhi connected nahi hai. Niche 2 easy steps se **mobile par hi** connect karein:")

    st.subheader("Step A: Upload client_secrets.json")
    cs_up = st.file_uploader("Upload client_secrets.json (Google Cloud Console -> Desktop app OAuth JSON)", type=["json"], key="cs_uploader")
    if cs_up:
        cs_path.write_bytes(cs_up.getvalue())
        st.success("client_secrets.json saved!")

    st.subheader("Step B: Mobile Se 1-Time Login (Token Banayein)")
    if cs_path.exists():
        if st.button("🔗 Generate Google Login Link"):
            try:
                auth_url = build_mobile_oauth_url(cs_path)
                st.session_state["yt_auth_url"] = auth_url
            except Exception as e:
                st.error(f"Error generating login link: {e}")

        if st.session_state.get("yt_auth_url"):
            st.markdown(f"1. **[👉 Tap Here to Sign in with Google]({st.session_state['yt_auth_url']})**")
            st.caption("2. Allow karne ke baad browser `http://localhost/?code=...` kholega (page load na ho toh bilkul normal hai!). **Address bar se poora URL copy karo** aur niche paste karo:")
            pasted = st.text_input("Paste localhost redirect URL (ya code) here", key="yt_paste_url")
            if st.button("✅ Finish Connecting YouTube"):
                try:
                    tok_json = finish_mobile_oauth(cs_path, tok_path, pasted)
                    st.success("🎉 YouTube Channel Connected Permanently!")
                    st.download_button("⬇️ Download token.json (backup ke liye)", data=tok_json, file_name="token.json", mime="application/json")
                    st.info("Reboot ke baad bhi linked rakhne ke liye `token.json` ka text Streamlit Secrets mein YOUTUBE_TOKEN_JSON ke roop mein save kar sakte hain.")
                except Exception as e:
                    st.error(f"Token error: {e}")
    else:
        st.caption("Step B tab khulega jab aap upar `client_secrets.json` upload kar denge.")

    with st.expander("Ya purana token.json seedha upload karein"):
        tok_up = st.file_uploader("Upload token.json", type=["json"], key="tok_uploader")
        if tok_up:
            tok_path.write_bytes(tok_up.getvalue())
            st.success("token.json saved!")

    st.divider()
    st.subheader("Manual Upload (Current Ready Pack)")
    privacy = st.selectbox("Default Privacy Status (Recommended: private)", ["private", "unlisted", "public"], key="tab2_priv")
    ai_flag = st.checkbox("Set 'Altered or synthetic content' disclosure (containsSyntheticMedia)", value=True)
    if st.button("✅ Approve & Upload Current Pack to YouTube", use_container_width=True):
        p = st.session_state.get("pack")
        if not p:
            st.warning("Generate a pack in Tab 1 first.")
        elif p["policy"].get("status") == "FAIL":
            st.error("Blocked by Policy Guard (FAIL).")
        elif not p.get("long_result", {}).get("video_path"):
            st.warning("No rendered MP4 video found.")
        else:
            try:
                vid = upload_youtube_api(
                    Path(p["long_result"]["video_path"]),
                    p["viral"].get("titles", [p["script"].get("topic_title", "Story")])[0],
                    f"{p['monetization'].get('description_top_block','')}\n\n{p['viral'].get('seo_description','')}",
                    p["viral"].get("tags", []),
                    privacy,
                    ai_flag,
                    cs_path,
                    tok_path,
                )
                st.success(f"Uploaded as {privacy.upper()}! https://www.youtube.com/watch?v={vid}")
            except Exception as e:
                st.error(f"YouTube upload error: {e}")

with tab_monet:
    st.header("Early Monetization & 1-Click PDF eBook")
    p = st.session_state.get("pack")
    if p:
        for it in p["monetization"].get("affiliate_items", []):
            st.markdown(f"- **{it.get('product_name')}** — {it.get('why_it_fits')} ([Link]({it.get('amazon_in_url')}))")
        st.text_area("Pinned Comment Poll", value=str(p["viral"].get("pinned_comment_poll", "")), height=90)
        st.text_area("Instagram / FB Reels Caption", value=str(p["monetization"].get("reels_caption", "")), height=90)
    if st.button("📚 Export All Saved Scripts as eBook PDF"):
        all_s = list_stories(20)
        if not all_s:
            st.warning("Generate at least 1 story first.")
        else:
            pdf_p = OUTPUT_DIR / "StoryCraft_eBook.pdf"
            build_ebook_pdf(all_s, pdf_p, "StoryCraft Stories Collection")
            st.download_button("Download eBook PDF", data=pdf_p.read_bytes(), file_name="StoryCraft_eBook.pdf", mime="application/pdf")

with tab_hist:
    st.header("Saved Story History")
    for s in list_stories(25):
        with st.expander(f"#{s['id']} | {s['topic_title']} ({s['language']}) — {s['status']}"):
            st.write(f"Created: {s['created_at']} | Hook: {s.get('hook_line','')}")
