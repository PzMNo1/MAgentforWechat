#!/usr/bin/env python3
"""Root helper: map a WeChat group message to its local media and decode/copy it.

Usage:
  wx-media-bridge.py --chat CHAT --local-id N --type-code C --create-time TS --kind image|video --media-dir DIR --out JSON

Outputs one JSON object to --out (owned by caller after wrapper chown). Never prints keys.
"""
import argparse
import glob
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except Exception as exc:  # pragma: no cover
    raise SystemExit(f"cryptography unavailable: {exc}")

BASE = Path(os.environ.get("WECHAT_RUNTIME_CONFIG", "/opt/wechat-agent/weixin-runtime/config"))
CACHE_DIR = BASE / ".wx-cli" / "cache"
XWECHAT = BASE / "xwechat_files"
V2_MAGIC = b"\x07\x08V2\x08\x07"
V1_MAGIC = b"\x07\x08V1\x08\x07"
FORMAT_KEY = b"xwechat_crypt_ke"
V1_AES_KEY = b"cfcd208495d565ef"


def aes_cfb128_decrypt(key, iv, data):
    decryptor = Cipher(algorithms.AES(key), modes.CFB(iv)).decryptor()
    return decryptor.update(data) + decryptor.finalize()


def aes_ecb_decrypt(key, data):
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return decryptor.update(data) + decryptor.finalize()


def varint(data, offset):
    value = 0
    for index in range(10):
        if offset >= len(data):
            raise ValueError("Truncated MMKV value")
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << (index * 7)
        if not byte & 128:
            return value, offset
    raise ValueError("Invalid MMKV varint")


def span(data, offset):
    size, offset = varint(data, offset)
    end = offset + size
    if end > len(data):
        raise ValueError("Truncated MMKV span")
    return data[offset:end], end


def find_account(chat, local_id, create_time, type_code):
    """Find the account dir and resource md5 for a group message (md5 may be empty)."""
    chat_md5 = hashlib.md5(chat.encode("utf-8")).hexdigest()
    candidate_md5 = ""
    for db_path in sorted(CACHE_DIR.glob("*.db")):
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "MessageResourceInfo" not in tables or "ChatName2Id" not in tables:
                con.close()
                continue
            row = con.execute("SELECT rowid FROM ChatName2Id WHERE user_name = ?", (chat,)).fetchone()
            if not row:
                con.close()
                continue
            chat_id = row[0]
            packed = None
            row = con.execute(
                """SELECT packed_info FROM MessageResourceInfo
                   WHERE chat_id = ? AND message_local_id = ?
                     AND (message_local_type = ? OR message_local_type % 4294967296 = ?)
                     AND message_create_time = ?
                   ORDER BY rowid DESC LIMIT 1""",
                (chat_id, local_id, type_code, type_code, create_time),
            ).fetchone()
            if row:
                packed = row[0]
            if not packed:
                row = con.execute(
                    """SELECT packed_info FROM MessageResourceInfo
                       WHERE chat_id = ? AND message_local_id = ?
                         AND (message_local_type = ? OR message_local_type % 4294967296 = ?)
                       ORDER BY message_create_time DESC LIMIT 1""",
                    (chat_id, local_id, type_code, type_code),
                ).fetchone()
                if row:
                    packed = row[0]
            con.close()
            if packed:
                md5 = extract_md5(packed)
                if md5:
                    candidate_md5 = md5
                    break
        except Exception:
            continue
    accounts = [
        item for item in XWECHAT.iterdir()
        if item.is_dir() and item.name.startswith("wxid_") and (item / "db_storage").is_dir()
    ]
    if not accounts:
        return None, None, None
    # Prefer the account that has the chat's attach dir.
    chosen = None
    for account in accounts:
        if (account / "msg" / "attach" / chat_md5).exists():
            chosen = account
            break
    chosen = chosen or accounts[0]
    return chosen, None, candidate_md5


def extract_md5(blob):
    if not isinstance(blob, (bytes, bytearray)):
        return ""
    blob = bytes(blob)
    marker = b"\x12\x22\x0a\x20"
    idx = blob.find(marker)
    if idx >= 0 and idx + 4 + 32 <= len(blob):
        candidate = blob[idx + 4:idx + 4 + 32]
        if re.fullmatch(rb"[0-9a-fA-F]{32}", candidate):
            return candidate.decode().lower()
    match = re.search(rb"[0-9a-fA-F]{32}", blob)
    return match.group(0).decode().lower() if match else ""


def image_key(db_storage):
    config = db_storage.parent.parent / "all_users" / "config"
    data = (config / "global_config").read_bytes()
    metadata = (config / "global_config.crc").read_bytes()
    if len(metadata) < 40 or struct.unpack_from("<I", metadata, 4)[0] != 4:
        raise ValueError("Unsupported MMKV identity metadata")
    size = struct.unpack_from("<I", metadata, 28)[0]
    encrypted = data[4:4 + size]
    if len(encrypted) != size or (zlib.crc32(encrypted) & 0xFFFFFFFF) != struct.unpack_from("<I", metadata)[0]:
        raise ValueError("MMKV identity snapshot CRC mismatch")
    plain = aes_cfb128_decrypt(FORMAT_KEY, metadata[12:28], encrypted)
    _, at = varint(plain, 0)
    entries = {}
    while at < len(plain):
        key, at = span(plain, at)
        value, at = span(plain, at)
        if value:
            entries[key.decode()] = value
        else:
            entries.pop(key.decode(), None)
    username_raw, _ = span(entries["mmkv_key_user_name"], 0)
    username = username_raw.decode()
    uin, end = varint(entries["mmkv_key_latest_login_uin"], 0)
    if end != len(entries["mmkv_key_latest_login_uin"]) or not uin or uin > 0xFFFFFFFF:
        raise ValueError("Invalid image identity")
    account = db_storage.parent.name
    if not (account == username or account.startswith(username + "_")):
        raise ValueError("Image identity does not match selected account")
    aes = hashlib.md5((str(uin) + username).encode()).hexdigest()[:16].encode("ascii")
    xor = next(((uin >> shift) & 255 for shift in range(4) if (uin >> shift) & 255), 0)
    return aes, xor


def decrypt_v2(data, aes, xor):
    if len(data) < 15 or data[:6] not in (V2_MAGIC, V1_MAGIC):
        return None, None
    aes_size, xor_size = struct.unpack_from("<II", data, 6)
    aligned = (aes_size // 16 + 1) * 16
    offset = 15
    if not aes_size or offset + aligned > len(data) or xor_size > len(data) - offset - aligned:
        return None, None
    key = V1_AES_KEY if data[:6] == V1_MAGIC else aes
    try:
        prefix = aes_ecb_decrypt(key[:16], data[offset:offset + aligned])
        pad = prefix[-1]
        if not 1 <= pad <= 16 or prefix[-pad:] != bytes([pad]) * pad:
            return None, None
        prefix = prefix[:-pad]
    except Exception:
        return None, None
    if len(prefix) != aes_size:
        return None, None
    offset += aligned
    raw_end = len(data) - xor_size
    if raw_end < offset:
        return None, None
    out = prefix + data[offset:raw_end] + bytes(b ^ xor for b in data[raw_end:])
    fmt = detect_format(out)
    if not fmt:
        return None, None
    return out, fmt


def detect_format(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"wxgf"):
        return "hevc"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "heic"
    return None


def month_candidates(ts):
    from datetime import datetime
    dt = datetime.fromtimestamp(ts)
    out = []
    for delta in (0, -1, 1):
        y, m = dt.year, dt.month + delta
        while m < 1:
            y -= 1
            m += 12
        while m > 12:
            y += 1
            m -= 12
        out.append(f"{y:04d}-{m:02d}")
    return out


def find_image_file(account, chat, md5, create_time):
    chat_hash = hashlib.md5(chat.encode("utf-8")).hexdigest()
    base = account / "msg" / "attach" / chat_hash
    if md5:
        candidates = []
        for ym in month_candidates(create_time):
            candidates.append(base / ym / "Img")
        if base.is_dir():
            candidates.extend(sorted(p for p in base.iterdir() if p.is_dir()))
        fallback_thumb = None
        for img_dir in candidates:
            if not img_dir.is_dir():
                continue
            for prefix in ("", "_h", "_t"):
                path = img_dir / f"{md5}{prefix}.dat"
                if not path.is_file():
                    continue
                if prefix == "":
                    return path
                if fallback_thumb is None:
                    fallback_thumb = path
        # WeChat can expose only the thumbnail first and download the full image
        # shortly afterwards; give it a brief chance rather than using the thumb.
        if fallback_thumb is not None:
            for _ in range(4):
                time.sleep(0.5)
                for img_dir in candidates:
                    full = img_dir / f"{md5}.dat"
                    if full.is_file():
                        return full
            return fallback_thumb
        for path in (account / "msg" / "attach").rglob(f"{md5}*.dat"):
            return path
        return None
    # Fallback: closest full-image .dat by mtime
    best = None
    for path in (account / "msg" / "attach").rglob("*.dat"):
        if path.stem.endswith(("_t", "_h")):
            continue
        try:
            delta = abs(path.stat().st_mtime - create_time)
        except OSError:
            continue
        if best is None or delta < best[0]:
            best = (delta, path)
    if best and best[0] <= 600:
        return best[1]
    return None


def find_video_file(account, md5, create_time=None):
    if md5:
        for path in (account / "msg" / "video").rglob(f"{md5}*.mp4"):
            return path
        return None
    best = None
    for path in (account / "msg" / "video").rglob("*.mp4"):
        if path.stem.endswith("_raw"):
            continue
        try:
            delta = abs(path.stat().st_mtime - create_time)
        except OSError:
            continue
        if best is None or delta < best[0]:
            best = (delta, path)
    if best and best[0] <= 600:
        return best[1]
    return None


def ffmpeg_exe():
    vendor_dir = Path(os.environ.get("WEIXIN_BOT_DIR", "/opt/wechat-agent/weixin-group-bot")) / "vendor" / "imageio_ffmpeg" / "binaries"
    configured = os.environ.get("WECHAT_FFMPEG_BIN", "").strip()
    if configured and Path(configured).is_file():
        return configured
    candidates = sorted(vendor_dir.glob("ffmpeg-*")) if vendor_dir.is_dir() else []
    for path in candidates:
        if path.is_file():
            return str(path)
    return shutil.which("ffmpeg") or ""


def decode_wxgf(raw, out_base):
    """wxgf = magic + raw HEVC Annex-B; extract the stream and decode the first frame via ffmpeg."""
    pos = raw.find(b"\x00\x00\x00\x01\x40\x01")
    if pos < 0:
        pos = raw.find(b"\x00\x00\x00\x01")
    if pos < 0:
        return None
    ffmpeg = ffmpeg_exe()
    if not ffmpeg:
        return None
    tmp = out_base.with_suffix(".hevc")
    out = out_base.with_suffix(".jpg")
    tmp.write_bytes(raw[pos:])
    import subprocess
    proc = subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "hevc", "-i", str(tmp),
         "-frames:v", "1", "-update", "1", "-q:v", "2", str(out)],
        capture_output=True, text=True, timeout=60,
    )
    try:
        tmp.unlink()
    except OSError:
        pass
    if proc.returncode != 0 or not out.is_file():
        return None
    return out


def extract_video_frame(video_path, out_base):
    ffmpeg = ffmpeg_exe()
    if not ffmpeg:
        return None
    out = out_base.with_suffix(".jpg")
    import subprocess
    proc = subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", "0", "-i", str(video_path),
         "-frames:v", "1", "-update", "1", "-q:v", "2", str(out)],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0 or not out.is_file():
        return None
    return out


def extract_media(chat, local_id, type_code, create_time, kind, media_dir, md5_override=""):
    result = {"ok": False, "kind": kind, "local_id": int(local_id)}
    account, db_path, md5 = find_account(chat, local_id, create_time, type_code)
    if md5_override:
        md5 = md5_override
    result["account"] = account.name if account else None
    result["md5"] = md5
    if not account:
        result["error"] = "WeChat account dir not found"
        return result
    media_dir = Path(media_dir)
    media_dir.mkdir(parents=True, exist_ok=True)
    try:
        if kind == "image":
            aes, xor = image_key(account / "db_storage")
            dat = find_image_file(account, chat, md5, create_time)
            if not dat:
                raise RuntimeError("local .dat file not found")
            result["thumbnail"] = dat.stem.endswith(("_t", "_h"))
            raw, fmt = decrypt_v2(dat.read_bytes(), aes, xor)
            if not raw:
                raise RuntimeError("V2 image decrypt failed")
            result["format"] = fmt
            if fmt == "hevc":
                out_path = decode_wxgf(raw, media_dir / f"wx_img_{local_id}")
                if not out_path:
                    raise RuntimeError("wxgf HEVC decode failed")
                result.update({"ok": True, "source": "wechat-v2-local", "format": "jpg",
                               "path": str(out_path), "bytes": out_path.stat().st_size,
                               "mime": "image/jpeg"})
            else:
                out_path = media_dir / f"wx_img_{local_id}.{fmt}"
                out_path.write_bytes(raw)
                result.update({
                    "ok": True, "source": "wechat-v2-local", "md5": md5, "format": fmt,
                    "path": str(out_path), "bytes": len(raw),
                    "mime": {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp",
                             "gif": "image/gif", "heic": "image/heic"}.get(fmt, "application/octet-stream"),
                })
        elif kind in ("video", "video_frame"):
            video = find_video_file(account, md5, create_time)
            if not video:
                raise RuntimeError("local mp4 not found")
            if kind == "video":
                out_path = media_dir / f"wx_vid_{local_id}.mp4"
                shutil.copyfile(video, out_path)
                result.update({
                    "ok": True, "source": "wechat-local-video", "md5": md5,
                    "path": str(out_path), "bytes": out_path.stat().st_size, "mime": "video/mp4",
                })
            else:
                frame = extract_video_frame(video, media_dir / f"wx_vframe_{local_id}")
                if not frame:
                    raise RuntimeError("video frame extraction failed")
                result.update({
                    "ok": True, "source": "wechat-video-frame", "md5": md5,
                    "path": str(frame), "bytes": frame.stat().st_size, "mime": "image/jpeg",
                })
        else:
            raise RuntimeError(f"unsupported kind: {kind}")
    except Exception as exc:
        result["error"] = str(exc)
    return result


CACHE_ROOT = BASE / ".wx-cli" / "cache"


def _cache_db_paths():
    try:
        return sorted(CACHE_ROOT.glob("*.db"))
    except Exception:
        return []


def _query_cache_messages(where_sql, params, limit=30):
    if not where_sql:
        return []
    results = []
    for path in _cache_db_paths():
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
        except Exception:
            continue
        try:
            try:
                tables = [r[0] for r in con.execute(
                    "select name from sqlite_master where type='table' and name like 'Msg_%'"
                ).fetchall()]
            except Exception:
                continue
            for table in tables:
                try:
                    cols = [r[1] for r in con.execute(f"pragma table_info({table})")]
                except Exception:
                    continue
                colset = set(cols)
                if not {"local_id", "message_content", "create_time", "packed_info_data"}.issubset(colset):
                    continue
                if "server_id" in where_sql and "server_id" not in colset:
                    continue
                select = "local_id, local_type, create_time, real_sender_id, message_content, packed_info_data"
                select += ", server_id" if "server_id" in colset else ", 0 as server_id"
                try:
                    rows = con.execute(
                        f"select {select} from {table} where {where_sql} limit ?",
                        list(params) + [int(limit)],
                    ).fetchall()
                except Exception:
                    continue
                for row in rows:
                    results.append({
                        "local_id": int(row[0] or 0),
                        "local_type": int(row[1] or 0) if isinstance(row[1], (int, float)) else 0,
                        "create_time": int(row[2] or 0),
                        "real_sender_id": row[3],
                        "message_content": row[4],
                        "packed_info_data": row[5],
                        "server_id": row[6],
                    })
        finally:
            try:
                con.close()
            except Exception:
                pass
    return results


def _decompress_message_content(blob):
    if not blob:
        return ""
    raw = bytes(blob) if isinstance(blob, (bytes, bytearray)) else str(blob).encode("utf-8", "replace")
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        try:
            proc = subprocess.run(["/usr/bin/zstd", "-d", "-c"], input=raw, capture_output=True, timeout=5)
            if proc.returncode == 0:
                raw = proc.stdout
            else:
                return ""
        except Exception:
            return ""
    return raw.decode("utf-8", "replace")


def _parse_message_xml(text):
    raw = str(text or "").strip()
    idx = raw.find("<?xml")
    if idx < 0:
        idx = raw.find("<msg")
    if idx > 0:
        raw = raw[idx:]
    if not raw.startswith("<"):
        return None
    try:
        return ET.fromstring(raw)
    except Exception:
        return None


def _text_of(element, path):
    node = element.find(path)
    return (node.text or "").strip() if node is not None and node.text else ""


def _media_info_from_content(content_text, kind):
    root = _parse_message_xml(content_text)
    if root is None:
        return {}
    if kind == "image":
        node = root.find(".//img")
    elif kind == "video":
        node = root.find(".//video")
    else:
        node = None
    if node is None:
        return {}
    return dict(node.attrib)


def _find_quote_original(refer, refer_content, media_kind):
    svrid = str(refer.get("svrid") or "").strip()
    if svrid:
        try:
            svrid_int = int(svrid)
        except Exception:
            svrid_int = None
        if svrid_int is not None:
            rows = _query_cache_messages("server_id = ?", (svrid_int,), limit=10)
            for row in rows:
                xml_text = _decompress_message_content(row["message_content"])
                if not xml_text:
                    continue
                if media_kind == "image" and "<img" in xml_text:
                    return row, xml_text
                if media_kind == "video" and "<video" in xml_text:
                    return row, xml_text
    try:
        refer_type = str(refer.get("type") or "")
        refer_createtime = int(refer.get("createtime") or 0)
    except Exception:
        refer_type = ""
        refer_createtime = 0
    if refer_createtime:
        rows = _query_cache_messages("create_time = ?", (refer_createtime,), limit=80)
        for row in rows:
            xml_text = _decompress_message_content(row["message_content"])
            if not xml_text:
                continue
            if media_kind == "image":
                if "<img" not in xml_text:
                    continue
                attrs = _media_info_from_content(xml_text, "image")
                quote_attrs = _media_info_from_content(refer_content, "image")
                if quote_attrs.get("aeskey") and attrs.get("aeskey") and quote_attrs["aeskey"] != attrs["aeskey"]:
                    continue
                return row, xml_text
            if media_kind == "video" and "<video" in xml_text:
                return row, xml_text
    return None, ""


def resolve_quote(chat, local_id, create_time, media_dir):
    """Resolve the exact referenced message/media of a quoted WeChat appmsg.

    Reads only the quote metadata and the referenced original message from the
    local decrypted message cache; never scans unrelated chat history.
    """
    media_dir = Path(media_dir)
    result = {"ok": False, "source": "quote", "local_id": int(local_id), "create_time": int(create_time)}
    if not chat or not local_id or not create_time:
        result["error"] = "invalid quote request"
        return result
    rows = _query_cache_messages(
        "local_id = ? and abs(create_time - ?) <= 10",
        (int(local_id), int(create_time)),
        limit=10,
    )
    xml_text = ""
    for row in rows:
        text = _decompress_message_content(row["message_content"])
        if text and "<refermsg" in text:
            xml_text = text
            break
    if not xml_text:
        result["error"] = "quote message not found in decrypted cache"
        return result
    root = _parse_message_xml(xml_text)
    if root is None:
        result["error"] = "quote xml parse failed"
        return result
    appmsg = root.find("appmsg")
    if appmsg is None:
        appmsg = root
    title = _text_of(appmsg, "title") or _text_of(root, "title")
    refer_node = appmsg.find("refermsg")
    if refer_node is None:
        result["error"] = "refermsg missing"
        return result
    refer_type = _text_of(refer_node, "type")
    refer_content = _text_of(refer_node, "content")
    displayname = _text_of(refer_node, "displayname")
    chatusr = _text_of(refer_node, "chatusr")
    svrid = _text_of(refer_node, "svrid")
    refer_createtime = _text_of(refer_node, "createtime")
    try:
        refer_createtime_int = int(refer_createtime or 0)
    except Exception:
        refer_createtime_int = 0
    refer_xml = _parse_message_xml(refer_content)
    finder = refer_xml.find(".//finderFeed") if refer_xml is not None else None
    media_kind = ""
    if refer_type == "3":
        media_kind = "image"
    elif refer_type == "43":
        media_kind = "video"
    elif refer_type == "49":
        media_kind = "video" if finder is not None else "file"
    refer_text = ""
    file_name = ""
    if finder is not None:
        finder_nick = _text_of(finder, "nickname")
        finder_desc = _text_of(finder, "desc")
        duration = _text_of(finder, ".//videoPlayDuration")
        pieces = ["[视频号]"]
        if finder_nick:
            pieces.append(f"{finder_nick}：")
        if finder_desc:
            pieces.append(finder_desc)
        if duration:
            pieces.append(f"（视频 {duration} 秒）")
        refer_text = "".join(pieces)[:400]
    elif media_kind == "file":
        if refer_xml is not None:
            app = refer_xml.find("appmsg")
            rtitle = _text_of(app, "title") if app is not None else _text_of(refer_xml, "title")
            if rtitle:
                refer_text = rtitle
                file_name = os.path.basename(rtitle)
        if not refer_text:
            plain = html.unescape(re.sub(r"<[^>]+>", " ", refer_content)).strip()
            refer_text = re.sub(r"\s+", " ", plain)[:400]
    elif media_kind in ("image", "video"):
        refer_text = "[图片]" if media_kind == "image" else "[视频]"
    else:
        cleaned = html.unescape(re.sub(r"<[^>]+>", " ", refer_content)).strip()
        refer_text = re.sub(r"\s+", " ", cleaned)[:400]
    result.update({
        "ok": True,
        "message": {"title": title, "body": title},
        "refer": {
            "type": refer_type,
            "svrid": svrid,
            "chatusr": chatusr,
            "displayname": displayname,
            "createtime": refer_createtime_int,
            "media_kind": media_kind,
            "text": refer_text,
            "file_name": file_name,
            "raw_content": refer_content,
        },
    })
    if finder is not None:
        cover_url = _text_of(finder, ".//thumbUrl") or _text_of(finder, ".//coverUrl")
        if not cover_url:
            result["media_error"] = "finder cover url missing"
            return result
        try:
            req = urllib.request.Request(
                html.unescape(cover_url),
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                image_bytes = resp.read()
            if not image_bytes:
                raise RuntimeError("empty finder cover")
            out_path = media_dir / f"wx_vframe_{int(local_id)}.jpg"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(image_bytes)
            result["media"] = {
                "ok": True,
                "kind": "video_frame",
                "media_kind": "video",
                "source": "weixin-finder-cover",
                "format": "jpg",
                "path": str(out_path),
                "bytes": len(image_bytes),
                "mime": "image/jpeg",
                "orig_local_id": int(local_id),
                "orig_create_time": int(create_time),
            }
        except Exception as exc:
            result["media_error"] = f"finder cover download failed: {exc}"
        return result
    if media_kind in ("image", "video"):
        original, _original_xml = _find_quote_original(result["refer"], refer_content, media_kind)
        if original is not None:
            md5 = extract_md5(original.get("packed_info_data"))
            kind = "image" if media_kind == "image" else "video_frame"
            type_code = 3 if media_kind == "image" else 43
            extracted = extract_media(
                chat,
                original["local_id"],
                type_code,
                original["create_time"],
                kind,
                media_dir,
                md5_override=md5,
            )
            if extracted.get("ok"):
                extracted["media_kind"] = media_kind
                extracted["orig_local_id"] = original["local_id"]
                extracted["orig_create_time"] = original["create_time"]
                result["media"] = extracted
            else:
                result["media_error"] = extracted.get("error") or "extract failed"
                result["orig_local_id"] = original["local_id"]
                result["orig_create_time"] = original["create_time"]
        else:
            result["media_error"] = "quoted original message not found"
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chat", required=True)
    ap.add_argument("--local-id", type=int, required=True)
    ap.add_argument("--type-code", type=int, required=True)
    ap.add_argument("--create-time", type=int, required=True)
    ap.add_argument("--kind", required=True, choices=["image", "video", "video_frame"])
    ap.add_argument("--media-dir", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    result = extract_media(args.chat, args.local_id, args.type_code, args.create_time,
                           args.kind, args.media_dir)
    out = Path(args.out)
    out.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
