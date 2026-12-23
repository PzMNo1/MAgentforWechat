#!/usr/bin/env python3
"""Minimal AISenyu image/video API client using values from the project's .env export."""
import base64
import json
import math
import mimetypes
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_IMAGE_BASE = "https://api.aisenyu.com/v1"
DEFAULT_IMAGE_MODEL = "gpt-image-2.6-sunburst"
DEFAULT_IMAGE_SIZE = ""
DEFAULT_IMAGE_QUALITY = "max"
DEFAULT_IMAGE_RESOLUTION = "4k"
DEFAULT_IMAGE_HD_RESOLUTION = "4k"
DEFAULT_IMAGE_HD_QUALITY = "max"
DEFAULT_IMAGE_EDIT_COMPLEXITY = "medium"
DEFAULT_IMAGE_EDIT_PROMPT_TEMPLATE = (
    "基于参考图进行修改：{prompt}。只改动上述要求修改的内容，"
    "参考图中未要求修改的主体、构图、位置和文字保持不变。"
)
DEFAULT_IMAGE_PROMPT_ENHANCE = False
IMAGE_PROMPT_ENHANCE_SYSTEM = (
    "你是生图提示词优化器。把用户的简短需求扩写成一段可直接交给图像生成模型的中文提示词。"
    "只做画面表达上的润色，不改主题、不加限制。\n"
    "规则：\n"
    "1. 保留用户要求的主题、风格、构图意图和所有要出现的文字；指定文字必须逐字保留，并说明位置与字体风格。"
    "除用户明确要求的文字外，不添加任何文字、标语、副标题、印章、徽章或水印。\n"
    "2. 不新增用户没提到的对象、口号或硬性条件；不要套用固定模板或堆砌陈词滥调"
    "（如红绸、麦穗、华表、天安门、长城、日出云海、祥云、印章、行草书法加多行标语等）。\n"
    "3. 用户提到“新时代”“现代”“党政风”等风格时，用当代审美呈现：利落版式与留白、克制高级的配色、"
    "现代城市/建筑/科技/生态/青年等新时代意象、细腻质感与电影级光影；以尺度、构图和光影营造震撼感。\n"
    "4. 普通题材只补充主体细节、构图、光线、色彩、镜头、材质和氛围，保持简洁自然。\n"
    "5. 只输出优化后的提示词正文，不要解释、不要标题、不要 Markdown；长度 80-220 个汉字。"
    "画面里需要出现的文字直接用中文引号“”写出即可，不要把“用引号标注”之类的话写进提示词。"
)
DEFAULT_IMAGE_TIMEOUT = 300
IMAGE_MAX_EDGE = 4096
IMAGE_QUALITIES = {"auto", "low", "medium", "high", "xhigh", "max"}
IMAGE_COMPLEXITIES = {"low", "medium", "high"}
IMAGE_RESOLUTIONS = {"2k", "4k"}
IMAGE_OUTPUT_FORMATS = {"png", "jpeg", "webp", "gif", "svg"}
# 2K 画幅预设（长边约 2048，宽高均为 16 的倍数，满足上游像素约束；可设 IMAGE_RESOLUTION=2k 使用）。
IMAGE_ASPECT_PRESETS = {
    "9:16": {"ratio": "9:16", "width": 1152, "height": 2048, "orientation": "竖版"},
    "3:4": {"ratio": "3:4", "width": 1536, "height": 2048, "orientation": "竖版"},
    "1:1": {"ratio": "1:1", "width": 2048, "height": 2048, "orientation": "方形"},
    "4:3": {"ratio": "4:3", "width": 2048, "height": 1536, "orientation": "横版"},
    "16:9": {"ratio": "16:9", "width": 2048, "height": 1152, "orientation": "横版"},
}
# 4K 画幅预设（默认；与 www.paomian233.com 生图模式的高清画幅一致）。
IMAGE_ASPECT_PRESETS_4K = {
    "9:16": {"ratio": "9:16", "width": 2160, "height": 3840, "orientation": "竖版"},
    "3:4": {"ratio": "3:4", "width": 2480, "height": 3312, "orientation": "竖版"},
    "1:1": {"ratio": "1:1", "width": 2880, "height": 2880, "orientation": "方形"},
    "4:3": {"ratio": "4:3", "width": 3312, "height": 2480, "orientation": "横版"},
    "16:9": {"ratio": "16:9", "width": 3840, "height": 2160, "orientation": "横版"},
}
IMAGE_RESOLUTION_PRESETS = {
    "2k": IMAGE_ASPECT_PRESETS,
    "4k": IMAGE_ASPECT_PRESETS_4K,
}
IMAGE_RESOLUTION_LONG_EDGE = {"2k": 2048, "4k": 3840}
_IMG_HD_FLAG_RE = re.compile(
    r"^\s*(?:4k|uhd|高清模式|超清模式|高清|超清)(?:\s*[：:,，、\-—]\s*|\s+)([\s\S]+)$",
    re.IGNORECASE,
)
_IMG_EXPLICIT_PORTRAIT_RE = re.compile(r"竖屏|竖版|竖构图|竖图|纵向构图|手机壁纸|手机海报|portrait", re.IGNORECASE)
_IMG_EXPLICIT_LANDSCAPE_RE = re.compile(r"横屏|横版|横构图|横图|横向构图|宽屏|宽幅|横幅|banner|宽银幕|桌面壁纸|landscape", re.IGNORECASE)
_IMG_EXPLICIT_SQUARE_RE = re.compile(r"正方形|方形|方图|square", re.IGNORECASE)
_IMG_SQUARE_CONTENT_RE = re.compile(r"头像|图标|icon|logo|标志|徽章|表情包|贴纸|二维码|产品主图|电商主图", re.IGNORECASE)
_IMG_PORTRAIT_CONTENT_RE = re.compile(r"人像|肖像|写真|模特|婚纱|半身|全身|立绘|封面|插画|漫画|绘本|角色设定|人物设定|人物|角色|海报|手机壁纸|抖音|快手|小红书|朋友圈|条漫|长图")
_IMG_LANDSCAPE_CONTENT_RE = re.compile(r"风景|山水|山峦|大海|海洋|草原|森林|星空|宇宙|城市|天际线|街景|建筑群|全景|长卷|战场|史诗|电影感|电影画面|宽幅|横幅|banner|桌面壁纸|静物|美食|食物|菜品|室内|家具|房间|客厅|卧室|合影|合照|产品图|商品图", re.IGNORECASE)
_IMG_PORTRAIT_SCREEN_RE = re.compile(r"竖屏|竖版|竖构图|竖图|手机壁纸|手机海报|抖音|快手|小红书|朋友圈|条漫|长图|海报")
_IMG_LANDSCAPE_WIDE_RE = re.compile(r"横屏|横版|横构图|横图|宽屏|宽幅|横幅|banner|宽银幕|桌面壁纸|全景|长卷|电影感|电影画面|风景|山水|城市|天际线|海洋|大海|草原|山脉|战场|宇宙|星空", re.IGNORECASE)
DEFAULT_VIDEO_BASE = "https://api.aisenyu.com/v1"
DEFAULT_VIDEO_MODEL = "muse-video-2"
DEFAULT_VIDEO_ASPECT = "16:9"
DEFAULT_VIDEO_TIMEOUT = 180
DEFAULT_ENV_FILE = "/srv/wxbot/workspace/weixin-runtime-bot/aisenyu.env"


def load_env(path=DEFAULT_ENV_FILE):
    values = {}
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            values[key.strip()] = val
    return values


def _base_url(value, default):
    value = (value or "").strip()
    return (value or default).rstrip("/")


def _status(body):
    if not isinstance(body, dict):
        return "", {}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    status = body.get("status") or body.get("task_status") or data.get("status") or data.get("task_status") or ""
    return str(status).strip().lower(), data


def _normalize_status(value):
    status = (value or "").strip().lower()
    if status in ("completed", "complete", "success", "succeeded", "done", "finished"):
        return "completed"
    if status in ("failed", "failure", "error", "cancelled", "canceled", "expired"):
        return "failed"
    if status in ("in_progress", "in-progress", "processing", "running", "generating"):
        return "processing"
    if status in ("queued", "pending", "submitted", "created", "waiting") or not status:
        return "queued"
    return status


class AISenyuError(RuntimeError):
    pass


def _request_json(url, api_key, *, method="GET", payload=None, timeout=60, accept="application/json"):
    data = None
    headers = {"Authorization": "Bearer " + api_key, "Accept": accept}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:1000]
        raise AISenyuError(f"HTTP {exc.code} from {urllib.parse.urlsplit(url).path}: {body}") from None
    except Exception as exc:
        raise AISenyuError(f"request failed: {exc}") from None
    if "json" in ctype or raw.lstrip().startswith((b"{", b"[")):
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            pass
    return raw


def _first(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _image_item(body):
    if not isinstance(body, dict):
        return {}
    data = body.get("data")
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, dict):
            return first
    images = body.get("images")
    if isinstance(images, list) and images:
        first = images[0]
        if isinstance(first, dict):
            return first
    output = body.get("output")
    if isinstance(output, dict):
        data = output.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0]
        if any(k in output for k in ("url", "image_url", "b64_json", "base64")):
            return output
    if isinstance(data, dict):
        return data
    return body


def _guess_image_ext(data, mime=""):
    mime = (mime or "").lower().split(";")[0]
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8"):
        return ".jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    if "jpeg" in mime or "jpg" in mime:
        return ".jpg"
    if "webp" in mime:
        return ".webp"
    return ".png"


def _normalize_image_prompt_text(value):
    text = str(value or "").replace("：", ":")
    text = re.sub(r"(\d)\s*比\s*(\d)", r"\1:\2", text)
    return text.strip()


def _image_preset(ratio, resolution=DEFAULT_IMAGE_RESOLUTION):
    presets = IMAGE_RESOLUTION_PRESETS.get(resolution) or IMAGE_ASPECT_PRESETS
    preset = presets.get(ratio) or IMAGE_ASPECT_PRESETS.get(ratio)
    if not preset:
        return None
    result = dict(preset)
    result["size"] = f"{preset['width']}x{preset['height']}"
    return result


def _pixel_size_for_ratio(ratio, resolution=DEFAULT_IMAGE_RESOLUTION):
    resolution = _normalize_image_resolution(resolution)
    preset = _image_preset(ratio, resolution)
    if preset:
        return preset["size"], preset
    try:
        a, b = [int(part) for part in str(ratio).split(":", 1)]
    except Exception:
        return "", None
    if a <= 0 or b <= 0 or a > 64 or b > 64:
        return "", None
    long_edge = IMAGE_RESOLUTION_LONG_EDGE.get(resolution, IMAGE_RESOLUTION_LONG_EDGE[DEFAULT_IMAGE_RESOLUTION])
    if a >= b:
        width = long_edge
        height = int(round((long_edge * b / a) / 16.0)) * 16
    else:
        height = long_edge
        width = int(round((long_edge * a / b) / 16.0)) * 16
    if width < 256 or height < 256 or width > IMAGE_MAX_EDGE or height > IMAGE_MAX_EDGE:
        return "", None
    return f"{width}x{height}", {
        "ratio": f"{a}:{b}",
        "width": width,
        "height": height,
        "orientation": "横版" if width > height else ("竖版" if height > width else "方形"),
    }


def _detect_image_explicit_size(text):
    match = re.search(r"(?<!\d)(\d{3,5})\s*[xX×*]\s*(\d{3,5})(?!\d)", str(text or ""))
    if not match:
        return ""
    try:
        width, height = int(match.group(1)), int(match.group(2))
    except ValueError:
        return ""
    if width < 256 or height < 256:
        return ""
    if max(width, height) > IMAGE_MAX_EDGE:
        scale = IMAGE_MAX_EDGE / float(max(width, height))
        width = int(width * scale)
        height = int(height * scale)
    width = max(256, int(round(width / 16.0)) * 16)
    height = max(256, int(round(height / 16.0)) * 16)
    max_aligned = IMAGE_MAX_EDGE - (IMAGE_MAX_EDGE % 16)
    width = min(width, max_aligned)
    height = min(height, max_aligned)
    return f"{width}x{height}"


def _detect_image_explicit_aspect(text, resolution=DEFAULT_IMAGE_RESOLUTION):
    normalized = _normalize_image_prompt_text(text)
    for match in re.finditer(r"(?:^|[^0-9])(1|3|4|9|16)\s*:\s*(1|3|4|9|16)(?![0-9])", normalized):
        ratio = f"{match.group(1)}:{match.group(2)}"
        if ratio in IMAGE_ASPECT_PRESETS:
            return ratio
    custom = re.search(
        r"(?:宽高比|尺寸比例|比例|画幅|aspect\s*ratio|ratio|aspect)\s*[:：]?\s*(\d{1,2})\s*[:：]\s*(\d{1,2})",
        normalized,
        re.IGNORECASE,
    )
    if custom:
        ratio = f"{int(custom.group(1))}:{int(custom.group(2))}"
        size, preset = _pixel_size_for_ratio(ratio, resolution)
        if preset and size:
            return ratio
    if _IMG_EXPLICIT_SQUARE_RE.search(normalized):
        return "1:1"
    if _IMG_EXPLICIT_LANDSCAPE_RE.search(normalized):
        return "16:9"
    if _IMG_EXPLICIT_PORTRAIT_RE.search(normalized):
        return "9:16"
    return ""


def _detect_image_content_aspect(text):
    normalized = _normalize_image_prompt_text(text)
    has_square = bool(_IMG_SQUARE_CONTENT_RE.search(normalized))
    has_portrait = bool(_IMG_PORTRAIT_CONTENT_RE.search(normalized))
    has_landscape = bool(_IMG_LANDSCAPE_CONTENT_RE.search(normalized))
    if has_square and not has_portrait:
        return "1:1"
    if has_portrait and not has_landscape:
        return "9:16" if _IMG_PORTRAIT_SCREEN_RE.search(normalized) else "3:4"
    if has_landscape and not has_portrait:
        return "16:9" if _IMG_LANDSCAPE_WIDE_RE.search(normalized) else "4:3"
    return ""


def _nearest_image_aspect(width, height):
    try:
        aspect = float(width) / float(height)
    except Exception:
        return ""
    if aspect <= 0:
        return ""
    best_ratio = ""
    best_distance = None
    for ratio, preset in IMAGE_ASPECT_PRESETS.items():
        preset_aspect = float(preset["width"]) / float(preset["height"])
        distance = abs(math.log(aspect / preset_aspect))
        if best_distance is None or distance < best_distance:
            best_distance = distance
            best_ratio = ratio
    return best_ratio


def image_dimensions(data):
    """Read image width/height from PNG/JPEG/GIF/WebP bytes without external libs."""
    if not data or not isinstance(data, (bytes, bytearray)):
        return None
    buf = bytes(data[:131072])
    try:
        if buf[:8] == b"\x89PNG\r\n\x1a\n" and len(buf) >= 24:
            return int.from_bytes(buf[16:20], "big"), int.from_bytes(buf[20:24], "big")
        if buf[:6] in (b"GIF87a", b"GIF89a") and len(buf) >= 10:
            return int.from_bytes(buf[6:8], "little"), int.from_bytes(buf[8:10], "little")
        if buf[:2] == b"\xff\xd8":
            index = 2
            while index + 9 < len(buf):
                if buf[index] != 0xFF:
                    index += 1
                    continue
                while index < len(buf) and buf[index] == 0xFF:
                    index += 1
                if index >= len(buf):
                    break
                marker = buf[index]
                index += 1
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    continue
                if index + 2 > len(buf):
                    break
                seg_len = int.from_bytes(buf[index:index + 2], "big")
                if seg_len < 2:
                    break
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    if index + 7 <= len(buf):
                        height = int.from_bytes(buf[index + 3:index + 5], "big")
                        width = int.from_bytes(buf[index + 5:index + 7], "big")
                        if width > 0 and height > 0:
                            return width, height
                    break
                index += seg_len
        if buf[:4] == b"RIFF" and buf[8:12] == b"WEBP":
            chunk = buf[12:16]
            if chunk == b"VP8X" and len(buf) >= 30:
                return 1 + int.from_bytes(buf[24:27], "little"), 1 + int.from_bytes(buf[27:30], "little")
            if chunk == b"VP8 " and len(buf) >= 30:
                width = int.from_bytes(buf[26:28], "little") & 0x3FFF
                height = int.from_bytes(buf[28:30], "little") & 0x3FFF
                if width and height:
                    return width, height
            if chunk == b"VP8L" and len(buf) >= 25:
                bits = int.from_bytes(buf[21:25], "little")
                width = (bits & 0x3FFF) + 1
                height = ((bits >> 14) & 0x3FFF) + 1
                if width and height:
                    return width, height
    except Exception:
        return None
    return None


def _reference_image_dimensions(reference_image):
    if not isinstance(reference_image, dict):
        return None
    return image_dimensions(reference_image.get("data"))


_IMAGE_TEXT_REQUEST_RE = re.compile(
    r"(?<![a-z])(text|typography|caption|slogan|title)(?![a-z])|"
    r"文字|标题|字幕|标语|口号|文案|字样|写着|写上|写一句|写一行|印着|印上|签名|水印|logo",
    re.IGNORECASE,
)
_IMAGE_NO_TEXT_RE = re.compile(
    r"(?:不要|别|禁止|无需|不用|无)\s*(?:出现|添加|加|带|任何)?\s*"
    r"(?:文字|标题|字幕|标语|口号|文案|字样|水印|签名|logo)|"
    r"(?:no|without|do not|don't)\s+(?:any\s+)?(?:text|caption|title|logo|watermark)",
    re.IGNORECASE,
)
_IMAGE_NO_TEXT_GUARD = (
    "画面要求：除非提示中明确要求出现文字，否则不要添加任何文字、字母、数字、标题、字幕、"
    "标语、水印、签名或LOGO，只呈现画面内容。"
)


_IMAGE_DENSE_LAYOUT_RE = re.compile(
    r"信息图|图表|流程图|思维导图|架构图|海报|封面设计|版式",
    re.IGNORECASE,
)


def _prompt_requests_visible_text(text):
    value = str(text or "")
    if _IMAGE_NO_TEXT_RE.search(value):
        return False
    return bool(_IMAGE_TEXT_REQUEST_RE.search(value))


def _parse_image_hd_mode(prompt):
    """Strip a leading 4K/高清 mode flag from the prompt, if present."""
    text = str(prompt or "").strip()
    match = _IMG_HD_FLAG_RE.match(text)
    if not match:
        return text, False
    rest = match.group(1).strip()
    if not rest:
        return text, False
    return rest, True


def _apply_image_edit_template(prompt, template):
    text = str(prompt or "").strip()
    tpl = str(template or "").strip()
    if not tpl or "{prompt}" not in tpl:
        return text
    return tpl.replace("{prompt}", text)


def _select_image_edit_complexity(prompt, env):
    value = str(prompt or "")
    if _prompt_requests_visible_text(value) or _IMAGE_DENSE_LAYOUT_RE.search(value):
        return "high"
    configured = str((env or {}).get("IMAGE_EDIT_COMPLEXITY") or "").strip().lower()
    return configured if configured in IMAGE_COMPLEXITIES else DEFAULT_IMAGE_EDIT_COMPLEXITY


def prepare_image_request(prompt, reference_image=None, explicit_size="", resolution=DEFAULT_IMAGE_RESOLUTION):
    """Resolve the output size/aspect for the selected resolution tier.

    The user's prompt text is never rewritten here. Reference-image edits are
    wrapped with the configurable edit template in generate_image().
    """
    resolution = _normalize_image_resolution(resolution)
    original = str(prompt or "").strip()
    explicit_size = str(explicit_size or "").strip()
    if explicit_size and explicit_size.lower() != "auto":
        return {"prompt": original, "size": explicit_size, "aspect": None, "source": "explicit", "resolution": resolution}
    custom_size = _detect_image_explicit_size(original)
    if custom_size:
        return {"prompt": original, "size": custom_size, "aspect": None, "source": "prompt-size", "resolution": resolution}
    ratio = _detect_image_explicit_aspect(original, resolution)
    source = "prompt"
    has_reference = bool(reference_image)
    if not ratio and reference_image:
        dims = _reference_image_dimensions(reference_image)
        if dims:
            ratio = _nearest_image_aspect(dims[0], dims[1])
            source = "reference"
    if not ratio:
        ratio = _detect_image_content_aspect(original)
        source = "content"
    if not ratio:
        ratio = "3:4"
        source = "default"
    size, preset = _pixel_size_for_ratio(ratio, resolution)
    if preset and size:
        aspect = dict(preset)
        aspect["size"] = size
        return {"prompt": original, "size": size, "aspect": aspect, "source": source, "resolution": resolution}
    return {"prompt": original, "size": "auto", "aspect": None, "source": "auto", "resolution": resolution}


def _normalize_image_quality(value, default=DEFAULT_IMAGE_QUALITY):
    normalized = str(value or "").strip().lower()
    return normalized if normalized in IMAGE_QUALITIES else default


def _normalize_image_resolution(value):
    normalized = str(value or "").strip().lower()
    return normalized if normalized in IMAGE_RESOLUTIONS else DEFAULT_IMAGE_RESOLUTION


def _image_prompt_enhance_enabled(env):
    value = (env or {}).get("IMAGE_PROMPT_ENHANCE")
    if value is None:
        return DEFAULT_IMAGE_PROMPT_ENHANCE
    return str(value).strip().lower() not in ("", "0", "false", "no", "off")


def enhance_image_prompt(prompt, llm, log=None):
    """Expand a short generation prompt into a detailed image prompt via LLM."""
    text = str(prompt or "").strip()
    if not text or llm is None:
        return ""
    messages = [
        {"role": "system", "content": IMAGE_PROMPT_ENHANCE_SYSTEM},
        {"role": "user", "content": text},
    ]
    try:
        result = llm.chat(
            messages,
            max_tokens=800,
            temperature=0.4,
            timeout=60,
            web_tools=False,
        )
    except Exception as exc:
        if log:
            log(f"image prompt enhance failed: {exc}")
        return ""
    if isinstance(result, dict):
        result = result.get("content") or ""
    enhanced = str(result or "").strip()
    enhanced = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", enhanced).strip()
    enhanced = re.sub(r"^(?:优化后的?)?(?:生图|图像)?提示词\s*[：:]\s*", "", enhanced).strip()
    if len(enhanced) < 20:
        return ""
    if len(enhanced) > 1200:
        enhanced = enhanced[:1200].rstrip()
    if log:
        log(f"image prompt enhanced chars={len(text)}->{len(enhanced)} preview={enhanced[:80]!r}")
    return enhanced


def generate_image(prompt, env, out_dir, filename_base, log=None, reference_image=None, llm=None):
    api_key = env.get("IMAGE_API_KEY", "").strip()
    if not api_key:
        raise AISenyuError("IMAGE_API_KEY is missing")
    base = _base_url(env.get("IMAGE_BASE_URL"), DEFAULT_IMAGE_BASE)
    model = (env.get("IMAGE_MODEL") or "").strip() or DEFAULT_IMAGE_MODEL
    explicit_size = (env.get("IMAGE_SIZE") or "").strip()
    output_format = (env.get("IMAGE_OUTPUT_FORMAT") or "").strip().lower()
    if output_format not in IMAGE_OUTPUT_FORMATS:
        output_format = ""
    prompt_text, hd_mode = _parse_image_hd_mode(prompt)
    if hd_mode:
        resolution = DEFAULT_IMAGE_HD_RESOLUTION
        quality = DEFAULT_IMAGE_HD_QUALITY
    else:
        resolution = _normalize_image_resolution(env.get("IMAGE_RESOLUTION") or DEFAULT_IMAGE_RESOLUTION)
        quality = _normalize_image_quality(env.get("IMAGE_QUALITY") or DEFAULT_IMAGE_QUALITY)
    timeout = int((env.get("IMAGE_TIMEOUT_SECONDS") or "").strip() or DEFAULT_IMAGE_TIMEOUT)
    timeout = max(30, min(timeout, 300))
    prepared = prepare_image_request(
        prompt_text, reference_image=reference_image, explicit_size=explicit_size, resolution=resolution
    )
    final_prompt = prepared["prompt"]
    complexity = ""
    if reference_image:
        edit_template = env.get("IMAGE_EDIT_PROMPT_TEMPLATE", DEFAULT_IMAGE_EDIT_PROMPT_TEMPLATE)
        final_prompt = _apply_image_edit_template(final_prompt, edit_template)
        complexity = _select_image_edit_complexity(prompt_text, env)
    elif _image_prompt_enhance_enabled(env):
        enhanced = enhance_image_prompt(final_prompt, llm, log=log)
        if enhanced:
            final_prompt = enhanced
    size = prepared["size"]
    aspect = prepared.get("aspect") or {}
    aspect_label = f"{aspect.get('ratio')}({aspect.get('orientation')})" if aspect else "-"
    payload = {
        "model": model,
        "prompt": final_prompt,
        "size": size,
        "n": 1,
        "quality": quality,
    }
    if output_format:
        payload["output_format"] = output_format
    if ":" in size:
        payload["resolution"] = resolution
    # The project backend only sends response_format for DALL-E-style models.
    if model.lower().startswith(("dall-e-", "dalle-")):
        payload["response_format"] = "b64_json"
    endpoint = base + "/images/generations"
    if reference_image:
        ref_data = reference_image.get("data") if isinstance(reference_image, dict) else None
        ref_mime = (reference_image.get("mime") if isinstance(reference_image, dict) else "") or "image/png"
        if isinstance(reference_image, str):
            data_url = reference_image
        elif ref_data:
            data_url = "data:" + ref_mime + ";base64," + base64.b64encode(ref_data).decode("ascii")
        else:
            data_url = ""
        if data_url:
            payload["images"] = [{"image_url": data_url}]
            payload["complexity"] = complexity
            endpoint = base + "/images/edits"
            if log:
                log(
                    f"image edit request model={model} size={size} quality={quality} complexity={complexity} "
                    f"format={output_format or 'default'} "
                    f"tier={resolution} resolution={payload.get('resolution') or '-'} aspect={aspect_label} "
                    f"source={prepared.get('source')} reference={ref_mime} prompt={final_prompt[:80]!r}"
                )
    if log and not (reference_image and payload.get("images")):
        log(
            f"image request model={model} size={size} quality={quality} format={output_format or 'default'} tier={resolution} "
            f"resolution={payload.get('resolution') or '-'} aspect={aspect_label} source={prepared.get('source')} "
            f"prompt={final_prompt[:80]!r}"
        )
    body = _request_json(endpoint, api_key, method="POST", payload=payload, timeout=timeout)
    item = _image_item(body)
    url = _first(
        item.get("url") if isinstance(item, dict) else "",
        item.get("image_url") if isinstance(item, dict) else "",
        item.get("imageUrl") if isinstance(item, dict) else "",
        item.get("public_url") if isinstance(item, dict) else "",
        item.get("publicUrl") if isinstance(item, dict) else "",
    )
    b64 = _first(
        item.get("b64_json") if isinstance(item, dict) else "",
        item.get("base64") if isinstance(item, dict) else "",
        item.get("image_base64") if isinstance(item, dict) else "",
        item.get("imageBase64") if isinstance(item, dict) else "",
    )
    mime = _first(item.get("mime_type") if isinstance(item, dict) else "", item.get("mimeType") if isinstance(item, dict) else "", "image/png")
    raw = None
    if b64:
        if b64.startswith("data:") and ";base64," in b64:
            b64 = b64.split(";base64,", 1)[1]
        try:
            raw = base64.b64decode(b64)
        except Exception as exc:
            raise AISenyuError(f"bad image base64: {exc}") from None
    elif url:
        if url.startswith("data:") and ";base64," in url:
            raw = base64.b64decode(url.split(";base64,", 1)[1])
        else:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            try:
                with urllib.request.urlopen(req, timeout=90) as resp:
                    raw = resp.read()
                    mime = resp.headers.get("Content-Type", mime)
            except Exception as exc:
                raise AISenyuError(f"image download failed: {exc}") from None
    else:
        raise AISenyuError(f"image response contained no url/base64: {str(body)[:400]}")
    if not raw:
        raise AISenyuError("image API returned empty data")
    ext = _guess_image_ext(raw, mime)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, filename_base + ext)
    with open(path, "wb") as fh:
        fh.write(raw)
    if log:
        log(f"image saved {path} ({len(raw)} bytes)")
    return path, {
        "bytes": len(raw),
        "mime": mime,
        "model": model,
        "size": size,
        "quality": quality,
        "complexity": complexity,
        "output_format": output_format or "png",
        "tier": resolution,
        "hd": hd_mode,
        "prompt_enhanced": bool(not reference_image and final_prompt != prepared["prompt"]),
        "resolution": payload.get("resolution") or "",
        "aspect": aspect_label,
        "aspect_source": prepared.get("source") or "",
    }


def _video_urls(body, task_id, base):
    urls = []

    def add_url(val):
        if not isinstance(val, str):
            return
        url = val.strip()
        if not url:
            return
        if "/videos/" + task_id + "/content" in url:
            return  # prefer authenticated content endpoint below
        if url.startswith("http://") or url.startswith("https://"):
            urls.append(url)
        elif url.startswith("/"):
            parts = urllib.parse.urlsplit(base)
            urls.append(parts.scheme + "://" + parts.netloc + url)

    def collect(obj):
        if isinstance(obj, dict):
            for key in ("url", "video_url", "videoUrl", "output_url", "outputUrl", "file_url", "fileUrl", "content_url", "contentUrl", "uri"):
                if key in obj:
                    add_url(obj.get(key))
            for key in ("data", "result", "videos", "output"):
                if key in obj:
                    collect(obj[key])
        elif isinstance(obj, list):
            for item in obj:
                collect(item)
        elif isinstance(obj, str):
            add_url(obj)

    collect(body)
    seen = []
    for url in urls:
        if url not in seen:
            seen.append(url)
    return seen


def video_status(env, task_id, timeout=60):
    api_key = (env.get("VIDEO_API_KEY") or env.get("IMAGE_API_KEY") or "").strip()
    if not api_key:
        raise AISenyuError("VIDEO_API_KEY is missing")
    base = _base_url(env.get("VIDEO_BASE_URL"), DEFAULT_VIDEO_BASE)
    body = _request_json(base + "/videos/" + urllib.parse.quote(task_id, safe=""), api_key, timeout=timeout)
    status_raw, data = _status(body)
    status = _normalize_status(status_raw)
    return status, body, base


def _media_data_url(item):
    if isinstance(item, dict):
        data = item.get("data")
        if isinstance(data, (bytes, bytearray)) and data:
            mime = item.get("mime") or "application/octet-stream"
            return "data:" + mime + ";base64," + base64.b64encode(bytes(data)).decode("ascii")
        value = item.get("data_url") or item.get("url")
        if isinstance(value, str) and value.startswith("data:"):
            return value
        return ""
    if isinstance(item, str):
        value = item.strip()
        return value if value.startswith("data:") else ""
    return ""


def submit_video(prompt, env, log=None, reference_images=None, reference_videos=None,
                 reference_audios=None, reference_files=None, duration=None, resolution=None):
    api_key = (env.get("VIDEO_API_KEY") or env.get("IMAGE_API_KEY") or "").strip()
    if not api_key:
        raise AISenyuError("VIDEO_API_KEY is missing")
    base = _base_url(env.get("VIDEO_BASE_URL"), DEFAULT_VIDEO_BASE)
    model = (env.get("VIDEO_MODEL") or "").strip() or DEFAULT_VIDEO_MODEL
    aspect = (env.get("VIDEO_ASPECT_RATIO") or "").strip() or DEFAULT_VIDEO_ASPECT
    timeout = int((env.get("VIDEO_TIMEOUT_SECONDS") or "").strip() or DEFAULT_VIDEO_TIMEOUT)
    timeout = max(30, min(timeout, 300))
    payload = {"model": model, "prompt": prompt, "aspect_ratio": aspect}
    image_urls = [url for url in (_media_data_url(item) for item in (reference_images or [])) if url][:4]
    video_urls = [url for url in (_media_data_url(item) for item in (reference_videos or [])) if url][:2]
    audio_urls = [url for url in (_media_data_url(item) for item in (reference_audios or [])) if url][:2]
    file_urls = [url for url in (_media_data_url(item) for item in (reference_files or [])) if url][:2]
    if image_urls:
        payload["images"] = image_urls
    if video_urls:
        payload["videos"] = video_urls
    if audio_urls:
        payload["audios"] = audio_urls
    if file_urls:
        payload["files"] = file_urls
    if duration:
        payload["duration"] = duration
    if resolution:
        payload["resolution"] = resolution
    if log:
        log(
            f"video submit model={model} aspect={aspect} images={len(image_urls)} videos={len(video_urls)} "
            f"audios={len(audio_urls)} files={len(file_urls)} prompt={prompt[:80]!r}"
        )
    body = _request_json(base + "/videos/generations", api_key, method="POST", payload=payload, timeout=timeout)
    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
    task_id = _first(
        body.get("task_id") if isinstance(body, dict) else "",
        body.get("taskId") if isinstance(body, dict) else "",
        body.get("id") if isinstance(body, dict) else "",
        data.get("task_id") if isinstance(data, dict) else "",
        data.get("taskId") if isinstance(data, dict) else "",
        data.get("id") if isinstance(data, dict) else "",
    )
    if not task_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", task_id):
        raise AISenyuError(f"video submit returned no valid task_id: {str(body)[:400]}")
    if log:
        log(f"video task submitted {task_id}")
    return task_id


def wait_and_download_video(task_id, env, out_dir, filename_base, *, poll_interval=6, max_wait=900, log=None):
    api_key = (env.get("VIDEO_API_KEY") or env.get("IMAGE_API_KEY") or "").strip()
    base = _base_url(env.get("VIDEO_BASE_URL"), DEFAULT_VIDEO_BASE)
    timeout = int((env.get("VIDEO_TIMEOUT_SECONDS") or "").strip() or DEFAULT_VIDEO_TIMEOUT)
    timeout = max(30, min(timeout, 300))
    deadline = time.time() + max_wait
    last_status = None
    final_body = None
    while time.time() < deadline:
        status, body, base = video_status(env, task_id, timeout=timeout)
        final_body = body
        if status != last_status:
            if log:
                log(f"video task {task_id} status={status}")
            last_status = status
        if status == "completed":
            break
        if status == "failed":
            msg = ""
            if isinstance(body, dict):
                msg = _first(body.get("error_message", ""), body.get("message", ""), str(body.get("error", "")))
            raise AISenyuError(f"video task {task_id} failed: {msg[:300]}")
        time.sleep(poll_interval)
    else:
        raise AISenyuError(f"video task {task_id} timed out after {max_wait}s (last status={last_status})")

    candidates = _video_urls(final_body or {}, task_id, base)
    # The authenticated content endpoint is the canonical source for the project's backend.
    content_url = base + "/videos/" + urllib.parse.quote(task_id, safe="") + "/content"
    urls = [content_url] + [u for u in candidates if u != content_url]
    raw = None
    last_error = None
    for url in urls:
        headers = {"Authorization": "Bearer " + api_key, "Accept": "video/mp4"}
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=max(60, timeout)) as resp:
                raw = resp.read()
                if raw:
                    break
        except Exception as exc:
            last_error = exc
            continue
    if not raw:
        raise AISenyuError(f"video download failed: {last_error}")
    if len(raw) > 200 * 1024 * 1024:
        raise AISenyuError(f"video too large: {len(raw)} bytes")
    if len(raw) < 1024:
        raise AISenyuError(f"video response too small: {len(raw)} bytes")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, filename_base + ".mp4")
    with open(path, "wb") as fh:
        fh.write(raw)
    if log:
        log(f"video saved {path} ({len(raw)} bytes)")
    return path, {"bytes": len(raw), "task_id": task_id}
