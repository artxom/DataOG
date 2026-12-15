"""Data.O.G Wiki 实景录屏、配音合成、内嵌字幕与步骤轨迹微视频母带引擎 (media_engine.py).

能力：
1. 双轨中文神经配音合成 + 汉语多音字发音纠偏：
   - 默认零配置通道 (`DATAOG_TTS_PROVIDER=edge`)：edge-tts (`zh-CN-YunjianNeural`, `-10Hz`, `-5%`)
     配合 `pronunciation.py` 单音同音字纠偏与中英混排读音优化；
   - 原生 SSML 通道 (`DATAOG_TTS_PROVIDER=azure`)：零额外依赖调用微软 Azure Speech REST API，
     直接注入 `<phoneme alphabet="sapi" ph="...">` 精确音素，保持原字语义韵律与 100% 准确读音；
   - 配套 FFmpeg 音频母带调音与响度归一化，按 `provider|voice|pitch|rate|payload` 哈希复用缓存；
2. 清晰的圆角中文字幕 PNG 渲染器（零 libass 依赖，自动剥离内联注音标记，视网膜级抗锯齿排版）；
3. Playwright 丝滑鼠标光标 + 柔和光晕 + 苹果蓝点击波纹注入器（支持拟真逐字输入）；
4. 单通道精确音画同步合成（`adelay` 逐镜精确落位 + 开篇极简标题卡 + H.264 + faststart）；
5. 静音循环步骤操作轨迹微视频切分器（1280×800 @ 20fps H.264 无音轨 + 关键结果帧 WebP 封面）。
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import re
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import edge_tts
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from tools.wiki_studio.pronunciation import (
    prepare_azure_ssml,
    prepare_edge_tts_text,
    strip_pronunciation_markup,
)

PINGFANG_PATH = "/System/Library/AssetsV2/com_apple_MobileAsset_Font8/86ba2c91f017a3749571a82f2c6d890ac7ffb2fb.asset/AssetData/PingFang.ttc"
HEITI_PATH = "/System/Library/Fonts/STHeiti Medium.ttc"
VOICE_NAME = "zh-CN-YunjianNeural"
VOICE_PITCH = "-10Hz"
VOICE_RATE = "-5%"

CAVILL_AUDIO_FILTER = (
    "highpass=f=60,"
    "bass=g=3.2:f=135:w=0.7,"
    "equalizer=f=320:t=q:w=1.2:g=-1.5,"
    "equalizer=f=2800:t=q:w=1.1:g=2.0,"
    "equalizer=f=6500:t=q:w=1.4:g=-1.0,"
    "acompressor=threshold=-20dB:ratio=2.6:attack=12:release=140:makeup=2,"
    "loudnorm=I=-16:TP=-1.5:LRA=9"
)

VIDEO_W = 1440
VIDEO_H = 900
OUT_W = 1280
OUT_H = 800


def _current_wiki_version() -> str:
    return os.environ.get("DATAOG_WIKI_VERSION", "5.0.0").strip().lstrip("v") or "5.0.0"


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    # 优先显式探测 PingFang SC（简体中文），避免 macOS PingFang.ttc 不同版本下 index=0/2 落到 HK/TC 导致「杀/杂/迟」等简体字缺字
    for pf_path in (PINGFANG_PATH, "/System/Library/Fonts/PingFang.ttc"):
        if os.path.isfile(pf_path):
            want_styles = ("Semibold", "Medium", "Bold") if bold else ("Regular", "Medium")
            fallback_sc = None
            for idx in range(24):
                try:
                    f = ImageFont.truetype(pf_path, size=size, index=idx)
                except Exception:
                    break
                fam, sty = f.getname()
                if fam == "PingFang SC":
                    if sty in want_styles:
                        return f
                    if fallback_sc is None:
                        fallback_sc = f
            if fallback_sc is not None:
                return fallback_sc

    candidates = [
        (HEITI_PATH, 0),
        (r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc", 0),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc" if bold else "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
    ]
    for path, idx in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size, index=idx)
            except Exception:
                try:
                    return ImageFont.truetype(path, size=size)
                except Exception:
                    continue
    return ImageFont.load_default()


def ffprobe_duration(path: str) -> float:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            path,
        ],
        text=True,
    ).strip()
    return float(out or "0")


def _clean_tts_text(text: str) -> str:
    """将解说文本编译为 Edge TTS 口播稿（含中英混排优化与汉语多音字同音纠偏，不改字幕原稿）."""
    return prepare_edge_tts_text(text)


def _resolve_tts_config() -> Tuple[str, str, str, str]:
    """解析当前 TTS 通道与声线配置（支持 DATAOG_TTS_PROVIDER=edge|azure|auto 及声线覆盖）."""
    raw_provider = os.environ.get("DATAOG_TTS_PROVIDER", "edge").strip().lower()
    has_azure = bool(os.environ.get("AZURE_SPEECH_KEY", "").strip() and os.environ.get("AZURE_SPEECH_REGION", "").strip())
    if raw_provider == "auto":
        provider = "azure" if has_azure else "edge"
    elif raw_provider in ("edge", "azure"):
        provider = raw_provider
    else:
        provider = "edge"
    voice = os.environ.get("DATAOG_TTS_VOICE", VOICE_NAME).strip() or VOICE_NAME
    pitch = os.environ.get("DATAOG_TTS_PITCH", VOICE_PITCH).strip() or VOICE_PITCH
    rate = os.environ.get("DATAOG_TTS_RATE", VOICE_RATE).strip() or VOICE_RATE
    return provider, voice, pitch, rate


def _split_subtitle_phrases(subtitle_text: str, total_dur: float) -> List[Tuple[float, float, str]]:
    """将一句解说按自然标点与中文语块切分为每条 12–26 字的短字幕条，杜绝词中硬断."""
    raw = strip_pronunciation_markup(subtitle_text).strip()
    if not raw:
        return []
    parts = [p.strip() for p in re.split(r"(?<=[。！？；，、：])", raw) if p.strip()]
    merged: List[str] = []
    buf = ""
    for p in parts:
        clean_p = p.rstrip("。！？；，、：")
        if not clean_p:
            continue
        cand = (buf + "，" + clean_p) if buf else clean_p
        if len(cand) <= 24:
            buf = cand
        else:
            if buf:
                merged.append(buf)
            buf = clean_p
    if buf:
        merged.append(buf)
    if not merged:
        merged = [raw]

    break_after = set("的与和并将以由在到从为或及， ")
    final_parts: List[str] = []
    for seg in merged:
        while len(seg) > 26:
            ideal = min(22, max(12, len(seg) // 2))
            cut = -1
            for delta in range(0, 8):
                for pos in (ideal + delta, ideal - delta):
                    if 10 <= pos <= len(seg) - 6:
                        ch = seg[pos - 1]
                        nxt = seg[pos]
                        if ch.isascii() and ch.isalnum() and nxt.isascii() and nxt.isalnum():
                            continue
                        if ch in break_after:
                            cut = pos
                            break
                if cut != -1:
                    break
            if cut == -1:
                cut = ideal
                while cut < len(seg) - 4 and seg[cut - 1].isascii() and seg[cut - 1].isalnum() and seg[cut].isascii() and seg[cut].isalnum():
                    cut += 1
            final_parts.append(seg[:cut].strip())
            seg = seg[cut:].strip()
        if seg:
            final_parts.append(seg)

    weights = [max(4, len(seg)) for seg in final_parts]
    total_w = float(sum(weights))
    cues: List[Tuple[float, float, str]] = []
    cur = 0.0
    for idx, (seg, w) in enumerate(zip(final_parts, weights)):
        dur = total_dur * (w / total_w)
        end = total_dur if idx == len(final_parts) - 1 else (cur + dur)
        cues.append((round(cur, 3), round(end, 3), seg))
        cur = end
    return cues


@dataclass
class SceneSpec:
    scene_id: str
    label: str
    subtitle: str
    spoken: Optional[str] = None
    action: Optional[Callable[[Any, "CursorHelper", float], None]] = None
    extra_hold: float = 0.55


@dataclass
class SynthesizedScene:
    spec: SceneSpec
    audio_path: str
    duration: float
    local_cues: List[Tuple[float, float, str]] = field(default_factory=list)


@dataclass
class StepClipSpec:
    clip_id: str
    title: str
    action: Callable[[Any, "CursorHelper"], None]
    pre_hold: float = 0.35
    post_hold: float = 1.55


async def _synth_one_edge_tts(
    spoken_text: str,
    mp3_path: str,
    *,
    voice: str = VOICE_NAME,
    pitch: str = VOICE_PITCH,
    rate: str = VOICE_RATE,
) -> None:
    for attempt in range(4):
        try:
            comm = edge_tts.Communicate(
                spoken_text,
                voice=voice,
                pitch=pitch,
                rate=rate,
            )
            await comm.save(mp3_path)
            if os.path.isfile(mp3_path) and os.path.getsize(mp3_path) > 512:
                return
        except Exception:
            if attempt == 3:
                raise
            await asyncio.sleep(1.5 * (attempt + 1))


def _synth_one_azure_tts(ssml_xml: str, mp3_path: str) -> None:
    """纯标准库调用微软 Azure Speech REST API，原生支持 SSML <phoneme alphabet="sapi"> 精确多音字注音."""
    key = os.environ.get("AZURE_SPEECH_KEY", "").strip()
    region = os.environ.get("AZURE_SPEECH_REGION", "").strip()
    if not key or not region:
        raise RuntimeError("使用 DATAOG_TTS_PROVIDER=azure 时必须配置环境变量 AZURE_SPEECH_KEY 与 AZURE_SPEECH_REGION")
    endpoint = f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1"
    payload = ssml_xml.encode("utf-8")
    headers = {
        "Ocp-Apim-Subscription-Key": key,
        "Content-Type": "application/ssml+xml",
        "X-Microsoft-OutputFormat": "audio-24khz-96kbitrate-mono-mp3",
        "User-Agent": "DataOGWikiStudio/5.0",
    }
    for attempt in range(4):
        try:
            req = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            if len(data) > 512:
                Path(mp3_path).write_bytes(data)
                return
            raise RuntimeError(f"Azure Speech 返回音频过短 ({len(data)} bytes)")
        except Exception:
            if attempt == 3:
                raise
            time.sleep(1.5 * (attempt + 1))


def synthesize_scenes(scenes: Sequence[SceneSpec], work_dir: str) -> List[SynthesizedScene]:
    os.makedirs(work_dir, exist_ok=True)
    from tools.wiki_studio.paths import get_work_root

    provider, voice, pitch, rate = _resolve_tts_config()
    tts_cache_dir = get_work_root("tts_cache")
    results: List[SynthesizedScene] = []
    for idx, sc in enumerate(scenes):
        raw_mp3 = os.path.join(work_dir, f"scene_{idx:02d}_{sc.scene_id}_raw.mp3")
        master_wav = os.path.join(work_dir, f"scene_{idx:02d}_{sc.scene_id}_master.wav")
        raw_spoken = sc.spoken or sc.subtitle
        if provider == "azure":
            tts_payload = prepare_azure_ssml(raw_spoken, voice=voice, pitch=pitch, rate=rate)
        else:
            tts_payload = _clean_tts_text(raw_spoken)
        cache_key = hashlib.sha256(
            f"{provider}|{voice}|{pitch}|{rate}|{tts_payload}".encode("utf-8")
        ).hexdigest()[:24]
        cached_wav = tts_cache_dir / f"{cache_key}.wav"
        if cached_wav.is_file() and cached_wav.stat().st_size >= 1024:
            shutil.copy2(cached_wav, master_wav)
        if not os.path.isfile(master_wav) or os.path.getsize(master_wav) < 1024:
            if provider == "azure":
                _synth_one_azure_tts(tts_payload, raw_mp3)
            else:
                asyncio.run(_synth_one_edge_tts(tts_payload, raw_mp3, voice=voice, pitch=pitch, rate=rate))
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    raw_mp3,
                    "-af",
                    CAVILL_AUDIO_FILTER,
                    "-ar",
                    "44100",
                    "-ac",
                    "1",
                    master_wav,
                ],
                check=True,
            )
        if os.path.isfile(master_wav) and not cached_wav.is_file():
            shutil.copy2(master_wav, cached_wav)
        dur = ffprobe_duration(master_wav)
        local_cues = _split_subtitle_phrases(strip_pronunciation_markup(sc.subtitle), dur)
        results.append(SynthesizedScene(spec=sc, audio_path=master_wav, duration=dur, local_cues=local_cues))
    return results


def render_subtitle_pill_png(text: str, out_png: str, width: int = OUT_W, height: int = OUT_H) -> None:
    """渲染深色圆角中文字幕胶囊（视网膜清晰度，避让底部视觉区）."""
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = _load_font(24, bold=True)

    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]

    pad_x = 26
    pad_y = 12
    box_w = min(width - 80, tw + pad_x * 2)
    box_h = th + pad_y * 2
    x0 = (width - box_w) // 2
    y0 = height - box_h - 94
    x1 = x0 + box_w
    y1 = y0 + box_h

    shadow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    sdraw.rounded_rectangle([x0, y0 + 3, x1, y1 + 3], radius=14, fill=(0, 0, 0, 110))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=6))
    img = Image.alpha_composite(img, shadow)

    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [x0, y0, x1, y1],
        radius=14,
        fill=(12, 18, 30, 214),
        outline=(255, 255, 255, 42),
        width=1,
    )

    tx = x0 + (box_w - tw) // 2 - bbox[0]
    ty = y0 + (box_h - th) // 2 - bbox[1]
    draw.text((tx, ty + 1), text, font=font, fill=(0, 0, 0, 140))
    draw.text((tx, ty), text, font=font, fill=(248, 250, 252, 255))
    img.save(out_png, "PNG")


def render_intro_card_png(
    chapter_badge: str,
    title: str,
    subtitle: str,
    out_png: str,
    width: int = OUT_W,
    height: int = OUT_H,
    version: Optional[str] = None,
) -> None:
    """渲染 1.5s Apple Keynote 风格极简开篇标题卡."""
    img = Image.new("RGBA", (width, height), (10, 15, 26, 255))
    draw = ImageDraw.Draw(img)

    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse([width * 0.15, -height * 0.2, width * 0.85, height * 0.65], fill=(0, 113, 227, 62))
    gdraw.ellipse([width * 0.45, height * 0.35, width * 1.05, height * 1.1], fill=(99, 102, 241, 46))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=95))
    img = Image.alpha_composite(img, glow)
    draw = ImageDraw.Draw(img)

    f_badge = _load_font(18, bold=True)
    f_title = _load_font(44, bold=True)
    f_sub = _load_font(22, bold=False)
    f_brand = _load_font(16, bold=True)

    bb = draw.textbbox((0, 0), chapter_badge, font=f_badge)
    bw = (bb[2] - bb[0]) + 34
    bh = (bb[3] - bb[1]) + 16
    bx0 = (width - bw) // 2
    by0 = int(height * 0.33)
    draw.rounded_rectangle(
        [bx0, by0, bx0 + bw, by0 + bh],
        radius=bh // 2,
        fill=(0, 113, 227, 52),
        outline=(96, 165, 250, 140),
        width=1,
    )
    draw.text(
        (bx0 + (bw - (bb[2] - bb[0])) // 2 - bb[0], by0 + (bh - (bb[3] - bb[1])) // 2 - bb[1]),
        chapter_badge,
        font=f_badge,
        fill=(147, 197, 253, 255),
    )

    tb = draw.textbbox((0, 0), title, font=f_title)
    tw = tb[2] - tb[0]
    ty = by0 + bh + 28
    draw.text(((width - tw) // 2 - tb[0], ty - tb[1]), title, font=f_title, fill=(255, 255, 255, 255))

    sb = draw.textbbox((0, 0), subtitle, font=f_sub)
    sw = sb[2] - sb[0]
    sy = ty + (tb[3] - tb[1]) + 22
    draw.text(((width - sw) // 2 - sb[0], sy - sb[1]), subtitle, font=f_sub, fill=(203, 213, 225, 235))

    ver = (version or _current_wiki_version()).lstrip("v")
    brand_txt = f"Data.O.G v{ver}  ·  国发银行实战指南"
    brb = draw.textbbox((0, 0), brand_txt, font=f_brand)
    brw = brb[2] - brb[0]
    draw.text(
        ((width - brw) // 2 - brb[0], height - 68),
        brand_txt,
        font=f_brand,
        fill=(148, 163, 184, 190),
    )

    img.convert("RGB").save(out_png, "PNG")


CURSOR_INIT_JS = r"""
(() => {
  if (window.__dataogWikiCursorInstalled) return;
  window.__dataogWikiCursorInstalled = true;
  const install = () => {
    if (document.getElementById('__wiki_cursor')) return;
    const style = document.createElement('style');
    style.textContent = `
      #__wiki_cursor_halo {
        position: fixed; left: 720px; top: 450px; width: 32px; height: 32px;
        border-radius: 50%;
        background: radial-gradient(circle, rgba(0,113,227,0.22) 0%, rgba(0,113,227,0.06) 55%, rgba(0,113,227,0) 72%);
        pointer-events: none; z-index: 2147483645;
        transform: translate(-11px, -11px);
      }
      #__wiki_cursor {
        position: fixed; left: 720px; top: 450px; width: 26px; height: 26px;
        pointer-events: none; z-index: 2147483647;
        transform: translate(-2px, -2px);
        transition: transform 0.08s ease;
        filter: drop-shadow(0 2px 5px rgba(0,0,0,0.45));
      }
      .__wiki_ripple {
        position: fixed; width: 38px; height: 38px; border-radius: 50%;
        border: 3px solid rgba(0, 113, 227, 0.95);
        background: rgba(0, 113, 227, 0.24);
        pointer-events: none; z-index: 2147483646;
        transform: translate(-50%, -50%) scale(0.32);
        opacity: 1;
        transition: transform 0.42s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.42s ease;
      }
      .__wiki_ripple.is-out {
        transform: translate(-50%, -50%) scale(1.9);
        opacity: 0;
      }
    `;
    (document.head || document.documentElement).appendChild(style);
    const halo = document.createElement('div');
    halo.id = '__wiki_cursor_halo';
    (document.body || document.documentElement).appendChild(halo);
    const cur = document.createElement('div');
    cur.id = '__wiki_cursor';
    cur.innerHTML = `<svg viewBox="0 0 24 24" width="26" height="26" xmlns="http://www.w3.org/2000/svg"><path d="M4 2.5L4 19.5L8.6 15.1L12.1 21.6L14.5 20.3L11.1 13.9L17.4 13.9L4 2.5Z" fill="#0f172a" stroke="#ffffff" stroke-width="1.8" stroke-linejoin="round"/></svg>`;
    (document.body || document.documentElement).appendChild(cur);
    document.addEventListener('mousemove', (e) => {
      cur.style.left = e.clientX + 'px';
      cur.style.top = e.clientY + 'px';
      halo.style.left = e.clientX + 'px';
      halo.style.top = e.clientY + 'px';
    }, { passive: true, capture: true });
    document.addEventListener('mousedown', (e) => {
      cur.style.transform = 'translate(-2px, -2px) scale(0.84)';
      const r = document.createElement('div');
      r.className = '__wiki_ripple';
      r.style.left = e.clientX + 'px';
      r.style.top = e.clientY + 'px';
      (document.body || document.documentElement).appendChild(r);
      requestAnimationFrame(() => r.classList.add('is-out'));
      setTimeout(() => r.remove(), 460);
    }, { passive: true, capture: true });
    document.addEventListener('mouseup', () => {
      cur.style.transform = 'translate(-2px, -2px) scale(1)';
    }, { passive: true, capture: true });
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', install, { once: true });
  } else {
    install();
  }
})();
"""


class CursorHelper:
    """丝滑自然的人类鼠标移动、点击波纹与拟真输入辅助类."""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.x = 720.0
        self.y = 450.0

    def move_xy(self, tx: float, ty: float, steps: int = 18, step_ms: int = 15) -> None:
        sx, sy = self.x, self.y
        for i in range(1, steps + 1):
            t = i / float(steps)
            e = 4 * t * t * t if t < 0.5 else 1 - math.pow(-2 * t + 2, 3) / 2
            nx = sx + (tx - sx) * e
            ny = sy + (ty - sy) * e
            self.page.mouse.move(nx, ny)
            self.page.wait_for_timeout(step_ms)
        self.x, self.y = tx, ty

    def move_to(self, locator: Any, steps: int = 18) -> Tuple[float, float]:
        box = locator.bounding_box()
        if not box:
            return self.x, self.y
        tx = box["x"] + box["width"] / 2.0
        ty = box["y"] + box["height"] / 2.0
        self.move_xy(tx, ty, steps=steps)
        return tx, ty

    def click(self, locator: Any, pause_ms: int = 300, offset_x: Optional[float] = None) -> None:
        try:
            locator.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        box = locator.bounding_box()
        if box:
            tx = (box["x"] + min(offset_x, box["width"] * 0.45)) if offset_x is not None else (box["x"] + box["width"] / 2.0)
            ty = box["y"] + box["height"] / 2.0
            self.move_xy(tx, ty, steps=18)
            self.page.mouse.down()
            self.page.wait_for_timeout(80)
            self.page.mouse.up()
        else:
            locator.click(timeout=5000)
        if pause_ms > 0:
            self.page.wait_for_timeout(pause_ms)

    def dblclick(self, locator: Any, pause_ms: int = 450) -> None:
        try:
            locator.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        box = locator.bounding_box()
        if box:
            tx = box["x"] + box["width"] / 2.0
            ty = box["y"] + box["height"] / 2.0
            self.move_xy(tx, ty, steps=16)
            self.page.mouse.click(tx, ty, click_count=2)
        else:
            locator.dblclick(timeout=5000)
        if pause_ms > 0:
            self.page.wait_for_timeout(pause_ms)

    def type_text(self, locator: Any, text: str, delay_ms: int = 38, clear_first: bool = True, pause_ms: int = 240) -> None:
        self.click(locator, pause_ms=140)
        if clear_first:
            locator.fill("")
        locator.press_sequentially(text, delay=delay_ms)
        if pause_ms > 0:
            self.page.wait_for_timeout(pause_ms)

    def hide_cursor(self) -> None:
        self.page.evaluate(
            """() => {
                const el = document.getElementById('__wiki_cursor');
                const h = document.getElementById('__wiki_cursor_halo');
                if (el) el.style.display = 'none';
                if (h) h.style.display = 'none';
            }"""
        )

    def show_cursor(self) -> None:
        self.page.evaluate(
            """() => {
                const el = document.getElementById('__wiki_cursor');
                const h = document.getElementById('__wiki_cursor_halo');
                if (el) el.style.display = 'block';
                if (h) h.style.display = 'block';
            }"""
        )

    def close_modal_if_open(self, pause_ms: int = 300) -> None:
        dlg = self.page.locator("#global-modal[open]")
        if dlg.count() > 0:
            for lbl in ("取消", "关闭"):
                b = dlg.locator("button:visible", has_text=lbl).first
                if b.count() > 0:
                    self.click(b, pause_ms=pause_ms)
                    return
            self.page.keyboard.press("Escape")
            self.page.wait_for_timeout(pause_ms)

    def screenshot_webp(self, out_webp: str) -> None:
        """隐藏模拟光标，截取高清 WebP 图像后恢复光标."""
        os.makedirs(os.path.dirname(out_webp), exist_ok=True)
        tmp_png = out_webp + ".tmp.png"
        self.hide_cursor()
        self.page.wait_for_timeout(80)
        self.page.screenshot(path=tmp_png)
        self.show_cursor()
        with Image.open(tmp_png) as im:
            im_resized = im.resize((OUT_W, OUT_H), Image.Resampling.LANCZOS)
            im_resized.save(out_webp, "WEBP", quality=86, method=6)
        try:
            os.remove(tmp_png)
        except OSError:
            pass


def extract_step_clip(
    *,
    raw_webm: str,
    start_sec: float,
    end_sec: float,
    out_mp4: str,
    out_poster_webp: str,
    work_dir: str,
) -> Dict[str, Any]:
    """从原始录屏精确切出单步静音循环 MP4 微视频，并抽取清晰结果帧 WebP 封面."""
    os.makedirs(os.path.dirname(out_mp4), exist_ok=True)
    os.makedirs(os.path.dirname(out_poster_webp), exist_ok=True)
    os.makedirs(work_dir, exist_ok=True)

    raw_dur = ffprobe_duration(raw_webm)
    s_t = max(0.0, min(start_sec, max(0.0, raw_dur - 0.5)))
    e_t = max(s_t + 1.2, min(end_sec, raw_dur))
    clip_dur = max(1.2, e_t - s_t)

    vf = f"scale={OUT_W}:{OUT_H}:flags=lanczos,fps=20"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{s_t:.3f}",
            "-i",
            raw_webm,
            "-t",
            f"{clip_dur:.3f}",
            "-vf",
            vf,
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "slow",
            "-crf",
            "24",
            "-tune",
            "stillimage",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            out_mp4,
        ],
        check=True,
    )

    final_dur = ffprobe_duration(out_mp4)
    poster_t = max(0.15, final_dur - 0.55)
    tmp_png = os.path.join(work_dir, f"{Path(out_mp4).stem}_poster.png")
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{poster_t:.2f}",
            "-i",
            out_mp4,
            "-frames:v",
            "1",
            tmp_png,
        ],
        check=True,
    )
    with Image.open(tmp_png) as im:
        im.save(out_poster_webp, "WEBP", quality=84, method=6)
    try:
        os.remove(tmp_png)
    except OSError:
        pass

    return {
        "duration": round(final_dur, 2),
        "size_bytes": os.path.getsize(out_mp4),
    }


def record_chapter_step_clips(
    *,
    chapter_id: str,
    steps: Sequence[StepClipSpec],
    setup_fn: Optional[Callable[[Any, CursorHelper], None]] = None,
    base_url: str,
    edge_path: str,
    work_root: Path,
    clips_dir: Path,
) -> Dict[str, Any]:
    """在单次 Playwright 会话中连续录制章节内全部步骤微视频并分别导出 MP4 与封面."""
    from playwright.sync_api import sync_playwright

    work_dir = work_root / chapter_id
    raw_dir = work_dir / "raw_video"
    raw_dir.mkdir(parents=True, exist_ok=True)
    clips_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n[微视频] === {chapter_id} ({len(steps)} 个操作步骤) ===", flush=True)
    recorded_spans: List[Tuple[StepClipSpec, float, float]] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=edge_path,
            headless=True,
            args=["--no-sandbox", "--disable-gpu-sandbox"],
        )
        ctx = browser.new_context(
            viewport={"width": VIDEO_W, "height": VIDEO_H},
            device_scale_factor=2,
            record_video_dir=str(raw_dir),
            record_video_size={"width": VIDEO_W, "height": VIDEO_H},
        )
        ctx.add_init_script(CURSOR_INIT_JS)
        page = ctx.new_page()
        page.set_default_timeout(12000)
        video_t0 = time.monotonic()

        page.goto(base_url, wait_until="networkidle")
        page.wait_for_timeout(650)
        cur = CursorHelper(page)
        cur.move_xy(720, 450, steps=2, step_ms=5)

        if setup_fn:
            setup_fn(page, cur)
            page.wait_for_timeout(350)

        for st in steps:
            t_start = max(0.0, time.monotonic() - video_t0)
            if st.pre_hold > 0:
                page.wait_for_timeout(int(st.pre_hold * 1000))
            print(f"  -> 录制步骤轨迹 [{st.clip_id}] {st.title}", flush=True)
            st.action(page, cur)
            if st.post_hold > 0:
                page.wait_for_timeout(int(st.post_hold * 1000))
            t_end = time.monotonic() - video_t0
            recorded_spans.append((st, t_start, t_end))
            page.wait_for_timeout(180)

        page.wait_for_timeout(350)
        raw_webm = page.video.path()
        ctx.close()
        browser.close()

    clip_items: List[Dict[str, Any]] = []
    for st, t_s, t_e in recorded_spans:
        out_mp4 = str(clips_dir / f"{st.clip_id}.mp4")
        out_poster = str(clips_dir / f"{st.clip_id}.webp")
        meta = extract_step_clip(
            raw_webm=raw_webm,
            start_sec=t_s,
            end_sec=t_e,
            out_mp4=out_mp4,
            out_poster_webp=out_poster,
            work_dir=str(work_dir / "slices"),
        )
        print(
            f"     [OK] {st.clip_id}.mp4 ({meta['duration']:.1f}s, {meta['size_bytes']/1024:.0f} KB)",
            flush=True,
        )
        clip_items.append(
            {
                "clip_id": st.clip_id,
                "title": st.title,
                "src": f"media/clips/{st.clip_id}.mp4",
                "poster": f"media/clips/{st.clip_id}.webp",
                "duration": meta["duration"],
                "size_bytes": meta["size_bytes"],
            }
        )

    return {
        "chapter_id": chapter_id,
        "clips": clip_items,
    }


def compose_final_video(
    *,
    raw_webm: str,
    trim_start_sec: float,
    chapter_badge: str,
    chapter_title: str,
    chapter_subtitle: str,
    scene_starts: List[Tuple[SynthesizedScene, float]],
    out_mp4: str,
    poster_webp: str,
    work_dir: str,
    version: Optional[str] = None,
    poster_scene_idx: int = 0,
) -> Dict[str, Any]:
    """将录屏 WebM、开篇标题卡、精准时间戳配音与清晰中文字幕合成为最终高清 MP4."""
    os.makedirs(os.path.dirname(out_mp4), exist_ok=True)
    os.makedirs(os.path.dirname(poster_webp), exist_ok=True)
    os.makedirs(work_dir, exist_ok=True)

    intro_dur = 1.5
    intro_png = os.path.join(work_dir, "intro_card.png")
    render_intro_card_png(chapter_badge, chapter_title, chapter_subtitle, intro_png, version=version)

    raw_dur = ffprobe_duration(raw_webm)
    body_mp4 = os.path.join(work_dir, "body_scaled.mp4")

    last_sc, last_t = scene_starts[-1]
    body_needed_dur = max(raw_dur - trim_start_sec, last_t + last_sc.duration + 0.85)
    pad_extra = max(0.0, body_needed_dur - max(0.1, raw_dur - trim_start_sec)) + 0.4

    vf_body = (
        f"scale={OUT_W}:{OUT_H}:flags=lanczos,fps=24,"
        f"tpad=stop_mode=clone:stop_duration={pad_extra:.2f}"
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, trim_start_sec):.3f}",
            "-i",
            raw_webm,
            "-vf",
            vf_body,
            "-t",
            f"{body_needed_dur:.3f}",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            body_mp4,
        ],
        check=True,
    )

    concat_mp4 = os.path.join(work_dir, "concat_nosub.mp4")
    total_video_dur = intro_dur + body_needed_dur
    fade_out_start = max(0.5, total_video_dur - 0.55)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-loop",
            "1",
            "-t",
            f"{intro_dur:.3f}",
            "-i",
            intro_png,
            "-i",
            body_mp4,
            "-filter_complex",
            (
                f"[0:v]fps=24,format=yuv420p,fade=t=in:st=0:d=0.35,fade=t=out:st={intro_dur - 0.35:.3f}:d=0.35[v0];"
                f"[1:v]fps=24,format=yuv420p,fade=t=in:st=0:d=0.25[v1];"
                f"[v0][v1]concat=n=2:v=1:a=0,fade=t=out:st={fade_out_start:.3f}:d=0.55[vout]"
            ),
            "-map",
            "[vout]",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            concat_mp4,
        ],
        check=True,
    )

    audio_inputs: List[str] = []
    audio_filters: List[str] = []
    mix_labels: List[str] = []
    for idx, (syn, t_rel) in enumerate(scene_starts):
        audio_inputs.extend(["-i", syn.audio_path])
        delay_ms = max(0, int(round((intro_dur + t_rel) * 1000)))
        lbl = f"a{idx}"
        audio_filters.append(f"[{idx}:a]adelay={delay_ms}|{delay_ms},apad=whole_dur={total_video_dur:.3f}[{lbl}]")
        mix_labels.append(f"[{lbl}]")

    master_audio = os.path.join(work_dir, "master_narration.m4a")
    if len(mix_labels) == 1:
        af_str = f"{audio_filters[0]};[a0]anull[aout]"
    else:
        af_str = (
            ";".join(audio_filters)
            + f";{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=longest:dropout_transition=0:normalize=0[aout]"
        )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            *audio_inputs,
            "-filter_complex",
            af_str,
            "-map",
            "[aout]",
            "-t",
            f"{total_video_dur:.3f}",
            "-c:a",
            "aac",
            "-b:a",
            "112k",
            "-ar",
            "44100",
            master_audio,
        ],
        check=True,
    )

    # 分批叠加字幕 PNG（防止长串讲视频 40+ 条字幕超过单个 FFmpeg 命令句柄上限）
    all_cues: List[Dict[str, Any]] = []
    cue_png_list: List[Tuple[str, float, float]] = []
    cue_idx = 0
    for syn, t_rel in scene_starts:
        for l_start, l_end, txt in syn.local_cues:
            g_start = round(intro_dur + t_rel + l_start, 3)
            g_end = round(intro_dur + t_rel + l_end, 3)
            if g_end <= g_start + 0.05:
                continue
            cue_png = os.path.join(work_dir, f"sub_{cue_idx:03d}.png")
            render_subtitle_pill_png(txt, cue_png, width=OUT_W, height=OUT_H)
            cue_png_list.append((cue_png, g_start, g_end))
            all_cues.append(
                {
                    "start": g_start,
                    "end": g_end,
                    "text": txt,
                    "scene": syn.spec.label,
                }
            )
            cue_idx += 1

    # 按每批最多 24 条字幕逐轮叠加，既保证画质也彻底避免长视频命令行/内存超载
    batch_size = 24
    current_video = concat_mp4
    if cue_png_list:
        batches = [cue_png_list[i : i + batch_size] for i in range(0, len(cue_png_list), batch_size)]
        for b_idx, batch in enumerate(batches):
            is_last = b_idx == len(batches) - 1
            out_step = out_mp4 if is_last else os.path.join(work_dir, f"sub_pass_{b_idx:02d}.mp4")
            inputs: List[str] = ["-i", current_video]
            if is_last:
                inputs.extend(["-i", master_audio])
                png_start_idx = 2
            else:
                png_start_idx = 1

            overlay_steps: List[str] = []
            cur_v = "[0:v]"
            for j, (png_path, g_start, g_end) in enumerate(batch):
                inputs.extend(["-i", png_path])
                in_idx = png_start_idx + j
                next_v = f"[vo{j}]"
                overlay_steps.append(
                    f"{cur_v}[{in_idx}:v]overlay=0:0:enable='between(t,{g_start:.3f},{g_end:.3f})'{next_v}"
                )
                cur_v = next_v

            cmd = ["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(overlay_steps), "-map", cur_v]
            if is_last:
                cmd.extend(
                    [
                        "-map",
                        "1:a",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "slow",
                        "-crf",
                        "25",
                        "-tune",
                        "stillimage",
                        "-pix_fmt",
                        "yuv420p",
                        "-movflags",
                        "+faststart",
                        "-c:a",
                        "copy",
                        "-shortest",
                        out_step,
                    ]
                )
            else:
                cmd.extend(
                    [
                        "-an",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "fast",
                        "-crf",
                        "16",
                        "-pix_fmt",
                        "yuv420p",
                        out_step,
                    ]
                )
            subprocess.run(cmd, check=True)
            current_video = out_step
    else:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                concat_mp4,
                "-i",
                master_audio,
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-c:v",
                "libx264",
                "-preset",
                "slow",
                "-crf",
                "25",
                "-tune",
                "stillimage",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-c:a",
                "copy",
                "-shortest",
                out_mp4,
            ],
            check=True,
        )

    # 抽取一张代表性高清 WebP 封面海报（默认取实景开场后第 3 秒，可指定 poster_scene_idx 锁定代表场景）
    if 0 < poster_scene_idx < len(scene_starts):
        target_base = intro_dur + scene_starts[poster_scene_idx][1] + 3.0
    else:
        target_base = intro_dur + 3.0
    poster_t = min(max(target_base, 2.0), max(1.0, total_video_dur - 1.5))
    tmp_poster_png = os.path.join(work_dir, "poster.png")
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{poster_t:.2f}",
            "-i",
            concat_mp4,
            "-frames:v",
            "1",
            tmp_poster_png,
        ],
        check=True,
    )
    with Image.open(tmp_poster_png) as im:
        im.save(poster_webp, "WEBP", quality=86, method=6)

    final_dur = ffprobe_duration(out_mp4)
    final_size = os.path.getsize(out_mp4)
    chapters = [
        {"time": round(intro_dur + t_rel, 2), "label": syn.spec.label}
        for syn, t_rel in scene_starts
    ]
    return {
        "duration": round(final_dur, 2),
        "size_bytes": final_size,
        "chapters": chapters,
        "cues": all_cues,
    }
