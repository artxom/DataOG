"""Data.O.G Wiki 影视级录屏、磁性男声配音、苹果风字幕与截图母带引擎 (media_engine.py).

能力：
1. Henry Cavill 磁性低沉中文男声配音：edge-tts (`zh-CN-YunjianNeural`, `-10Hz`, `-5%`)
   + FFmpeg 影院级低音炮母带调音 (`highpass + warm bass + presence + compressor + EBU R128 loudnorm`)
   + 毫秒级词边界时间戳提取；
2. 苹果 PingFang SC 磨砂胶囊中文字幕 PNG 渲染器（零 libass 依赖，视网膜级抗锯齿排版）；
3. Playwright 丝滑鼠标光标 + 苹果蓝点击波纹注入器；
4. 单通道精确音画同步合成（`adelay` 逐镜精确落位 + 开篇磨砂标题卡 + H.264 High Profile + faststart）；
5. Retina 级高保真 WebP 截图保存与海报抽帧。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import math
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import edge_tts
from PIL import Image, ImageDraw, ImageFilter, ImageFont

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


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    candidates = [
        (PINGFANG_PATH, 2 if bold else 0),
        (HEITI_PATH, 0),
        ("/System/Library/Fonts/PingFang.ttc", 2 if bold else 0),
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
    """优化中英混排朗读流畅度，同时保持字幕原样专业展示."""
    s = text
    s = s.replace("Data.O.G", "Data O G")
    s = s.replace(".dataog.db", " dataog 点 db")
    s = s.replace(".dogapp", " dogapp")
    s = s.replace("v4.8.1", "四点八点一")
    s = s.replace("v4.9.0", "四点九点零")
    s = s.replace("DWS", "D W S")
    s = s.replace("SQL", "S Q L")
    s = s.replace("XML", "X M L")
    s = s.replace("DDL", "D D L")
    s = s.replace("JDBC", "J D B C")
    s = s.replace("SVN", "S V N")
    s = s.replace("Git/SVN", "Git 和 S V N")
    s = s.replace("NVARCHAR2", "N VARCHAR 2")
    s = s.replace("EXPLAIN", "Explain")
    s = s.replace("CONFIRM", "Confirm")
    s = s.replace("⌘K", "Command K")
    s = s.replace("/goal", "goal 模式")
    s = s.replace("FTS5", "F T S 5")
    s = s.replace("AI", "A I")
    return s


def _split_subtitle_phrases(subtitle_text: str, total_dur: float) -> List[Tuple[float, float, str]]:
    """将一句解说按自然标点与中文语块切分为每条 12–26 字的电影级短字幕条，杜绝词中硬断."""
    raw = subtitle_text.strip()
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

    # 对超过 26 字的单个长分句，在自然连接字（的/与/和/并/将/在/对/可/以/由/空格）处优先切分，绝不拦腰劈开双字词或英文词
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
                        # 避开英文/数字词中间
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


async def _synth_one_edge_tts(spoken_text: str, mp3_path: str) -> None:
    for attempt in range(4):
        try:
            comm = edge_tts.Communicate(
                spoken_text,
                voice=VOICE_NAME,
                pitch=VOICE_PITCH,
                rate=VOICE_RATE,
            )
            await comm.save(mp3_path)
            if os.path.isfile(mp3_path) and os.path.getsize(mp3_path) > 512:
                return
        except Exception:
            if attempt == 3:
                raise
            await asyncio.sleep(1.5 * (attempt + 1))


def synthesize_scenes(scenes: Sequence[SceneSpec], work_dir: str) -> List[SynthesizedScene]:
    os.makedirs(work_dir, exist_ok=True)
    from tools.wiki_studio.paths import get_work_root

    tts_cache_dir = get_work_root("tts_cache")
    results: List[SynthesizedScene] = []
    for idx, sc in enumerate(scenes):
        raw_mp3 = os.path.join(work_dir, f"scene_{idx:02d}_{sc.scene_id}_raw.mp3")
        master_wav = os.path.join(work_dir, f"scene_{idx:02d}_{sc.scene_id}_master.wav")
        spoken = _clean_tts_text(sc.spoken or sc.subtitle)
        cache_key = hashlib.sha256(f"{VOICE_NAME}|{VOICE_PITCH}|{VOICE_RATE}|{spoken}".encode("utf-8")).hexdigest()[:24]
        cached_wav = tts_cache_dir / f"{cache_key}.wav"
        if cached_wav.is_file() and cached_wav.stat().st_size >= 1024:
            shutil.copy2(cached_wav, master_wav)
        if not os.path.isfile(master_wav) or os.path.getsize(master_wav) < 1024:
            asyncio.run(_synth_one_edge_tts(spoken, raw_mp3))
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
        local_cues = _split_subtitle_phrases(sc.subtitle, dur)
        results.append(SynthesizedScene(spec=sc, audio_path=master_wav, duration=dur, local_cues=local_cues))
    return results


def render_subtitle_pill_png(text: str, out_png: str, width: int = OUT_W, height: int = OUT_H) -> None:
    """渲染苹果 TV+ 质感磨砂深色圆角字幕胶囊（Retina 清晰度，完美避让底部视觉区）."""
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = _load_font(24, bold=True)

    # 测量文字尺寸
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

    # 轻微外投影
    shadow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    sdraw.rounded_rectangle([x0, y0 + 3, x1, y1 + 3], radius=14, fill=(0, 0, 0, 110))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=6))
    img = Image.alpha_composite(img, shadow)

    draw = ImageDraw.Draw(img)
    # 磨砂暗色底 + 1px 苹果质感高光描边
    draw.rounded_rectangle(
        [x0, y0, x1, y1],
        radius=14,
        fill=(12, 18, 30, 214),
        outline=(255, 255, 255, 42),
        width=1,
    )

    tx = x0 + (box_w - tw) // 2 - bbox[0]
    ty = y0 + (box_h - th) // 2 - bbox[1]
    # 轻微文字阴影 + 锐利纯白文字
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
) -> None:
    """渲染 1.5s Apple Keynote 风格极简开篇标题卡."""
    img = Image.new("RGBA", (width, height), (10, 15, 26, 255))
    draw = ImageDraw.Draw(img)

    # 柔和极光深蓝渐变光晕
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse([width * 0.15, -height * 0.2, width * 0.85, height * 0.65], fill=(0, 113, 227, 62))
    gdraw.ellipse([width * 0.45, height * 0.35, width * 1.05, height * 1.1], fill=(99, 102, 241, 46))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=95))
    img = Image.alpha_composite(img, glow)
    draw = ImageDraw.Draw(img)

    f_badge = _load_font(18, bold=True)
    f_title = _load_font(46, bold=True)
    f_sub = _load_font(22, bold=False)
    f_brand = _load_font(16, bold=True)

    # 居中胶囊徽标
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

    # 主标题
    tb = draw.textbbox((0, 0), title, font=f_title)
    tw = tb[2] - tb[0]
    ty = by0 + bh + 28
    draw.text(((width - tw) // 2 - tb[0], ty - tb[1]), title, font=f_title, fill=(255, 255, 255, 255))

    # 副标题
    sb = draw.textbbox((0, 0), subtitle, font=f_sub)
    sw = sb[2] - sb[0]
    sy = ty + (tb[3] - tb[1]) + 22
    draw.text(((width - sw) // 2 - sb[0], sy - sb[1]), subtitle, font=f_sub, fill=(203, 213, 225, 235))

    # 底部极简品牌署名
    brand_txt = "Data.O.G v4.8.1  ·  实景操作演示手册"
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
      #__wiki_cursor {
        position: fixed; left: 720px; top: 450px; width: 24px; height: 24px;
        pointer-events: none; z-index: 2147483647;
        transform: translate(-2px, -2px);
        transition: transform 0.08s ease;
        filter: drop-shadow(0 2px 4px rgba(0,0,0,0.45));
      }
      .__wiki_ripple {
        position: fixed; width: 34px; height: 34px; border-radius: 50%;
        border: 2.5px solid rgba(0, 113, 227, 0.92);
        background: rgba(0, 113, 227, 0.22);
        pointer-events: none; z-index: 2147483646;
        transform: translate(-50%, -50%) scale(0.35);
        opacity: 1;
        transition: transform 0.36s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.36s ease;
      }
      .__wiki_ripple.is-out {
        transform: translate(-50%, -50%) scale(1.75);
        opacity: 0;
      }
    `;
    (document.head || document.documentElement).appendChild(style);
    const cur = document.createElement('div');
    cur.id = '__wiki_cursor';
    cur.innerHTML = `<svg viewBox="0 0 24 24" width="24" height="24" xmlns="http://www.w3.org/2000/svg"><path d="M4 2.5L4 19.5L8.6 15.1L12.1 21.6L14.5 20.3L11.1 13.9L17.4 13.9L4 2.5Z" fill="#0f172a" stroke="#ffffff" stroke-width="1.6" stroke-linejoin="round"/></svg>`;
    (document.body || document.documentElement).appendChild(cur);
    document.addEventListener('mousemove', (e) => {
      cur.style.left = e.clientX + 'px';
      cur.style.top = e.clientY + 'px';
    }, { passive: true, capture: true });
    document.addEventListener('mousedown', (e) => {
      cur.style.transform = 'translate(-2px, -2px) scale(0.86)';
      const r = document.createElement('div');
      r.className = '__wiki_ripple';
      r.style.left = e.clientX + 'px';
      r.style.top = e.clientY + 'px';
      (document.body || document.documentElement).appendChild(r);
      requestAnimationFrame(() => r.classList.add('is-out'));
      setTimeout(() => r.remove(), 420);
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
    """丝滑自然的人类鼠标移动与点击辅助类."""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.x = 720.0
        self.y = 450.0

    def move_xy(self, tx: float, ty: float, steps: int = 18, step_ms: int = 14) -> None:
        sx, sy = self.x, self.y
        for i in range(1, steps + 1):
            t = i / float(steps)
            # easeInOutCubic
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

    def click(self, locator: Any, pause_ms: int = 260, offset_x: Optional[float] = None) -> None:
        try:
            locator.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        box = locator.bounding_box()
        if box:
            tx = (box["x"] + min(offset_x, box["width"] * 0.45)) if offset_x is not None else (box["x"] + box["width"] / 2.0)
            ty = box["y"] + box["height"] / 2.0
            self.move_xy(tx, ty, steps=16)
            self.page.mouse.down()
            self.page.wait_for_timeout(70)
            self.page.mouse.up()
        else:
            locator.click(timeout=5000)
        if pause_ms > 0:
            self.page.wait_for_timeout(pause_ms)

    def hide_cursor(self) -> None:
        self.page.evaluate("() => { const el = document.getElementById('__wiki_cursor'); if (el) el.style.display = 'none'; }")

    def show_cursor(self) -> None:
        self.page.evaluate("() => { const el = document.getElementById('__wiki_cursor'); if (el) el.style.display = 'block'; }")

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
        """隐藏模拟光标，截取视网膜级清晰 WebP 截图后恢复光标."""
        os.makedirs(os.path.dirname(out_webp), exist_ok=True)
        tmp_png = out_webp + ".tmp.png"
        self.hide_cursor()
        self.page.wait_for_timeout(80)
        self.page.screenshot(path=tmp_png)
        self.show_cursor()
        with Image.open(tmp_png) as im:
            # 2x Retina 截屏降采样至 1600×1000 或 1440×900 保证极高锐度且体积小巧
            im_resized = im.resize((1440, 900), Image.Resampling.LANCZOS)
            im_resized.save(out_webp, "WEBP", quality=88, method=6)
        try:
            os.remove(tmp_png)
        except OSError:
            pass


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
) -> Dict[str, Any]:
    """将录屏 WebM、开篇标题卡、精准时间戳配音与 PingFang 磨砂中文字幕合成为最终高清 MP4."""
    os.makedirs(os.path.dirname(out_mp4), exist_ok=True)
    os.makedirs(os.path.dirname(poster_webp), exist_ok=True)
    os.makedirs(work_dir, exist_ok=True)

    intro_dur = 1.5
    intro_png = os.path.join(work_dir, "intro_card.png")
    render_intro_card_png(chapter_badge, chapter_title, chapter_subtitle, intro_png)

    # 先截取干净主视频片段（去掉首屏加载空白，缩放至 1280×800 24fps）
    raw_dur = ffprobe_duration(raw_webm)
    body_mp4 = os.path.join(work_dir, "body_scaled.mp4")

    # 计算总尾声时长，确保最后一句语音完整说完并多留 0.8s 呼吸感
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

    # 拼接开篇 1.5s 标题卡（带淡出转场）+ 实景视频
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

    # 合成主音轨：每个场景配音按 intro_dur + t_scene 毫秒精确延迟混音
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

    # 生成全部时间同步中文字幕 PNG 并叠加至最终 MP4（保证任何离线/file:// 播放器都原生带清晰中文字幕）
    all_cues: List[Dict[str, Any]] = []
    png_inputs: List[str] = ["-i", concat_mp4, "-i", master_audio]
    overlay_steps: List[str] = []
    cur_v = "[0:v]"
    cue_idx = 0
    for syn, t_rel in scene_starts:
        for l_start, l_end, txt in syn.local_cues:
            g_start = round(intro_dur + t_rel + l_start, 3)
            g_end = round(intro_dur + t_rel + l_end, 3)
            if g_end <= g_start + 0.05:
                continue
            cue_png = os.path.join(work_dir, f"sub_{cue_idx:03d}.png")
            render_subtitle_pill_png(txt, cue_png, width=OUT_W, height=OUT_H)
            in_idx = 2 + cue_idx
            png_inputs.extend(["-i", cue_png])
            next_v = f"[vo{cue_idx}]"
            overlay_steps.append(
                f"{cur_v}[{in_idx}:v]overlay=0:0:enable='between(t,{g_start:.3f},{g_end:.3f})'{next_v}"
            )
            cur_v = next_v
            all_cues.append(
                {
                    "start": g_start,
                    "end": g_end,
                    "text": txt,
                    "scene": syn.spec.label,
                }
            )
            cue_idx += 1

    # 最终高画质、小体积 H.264 编码
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        *png_inputs,
    ]
    if overlay_steps:
        cmd.extend(["-filter_complex", ";".join(overlay_steps), "-map", cur_v, "-map", "1:a"])
    else:
        cmd.extend(["-map", "0:v", "-map", "1:a"])
    cmd.extend(
        [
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
        ]
    )
    subprocess.run(cmd, check=True)

    # 抽取一张代表性高清 WebP 封面海报（取实景开场后第 3 秒）
    poster_t = min(max(intro_dur + 2.5, 2.0), max(1.0, total_video_dur - 1.5))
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
