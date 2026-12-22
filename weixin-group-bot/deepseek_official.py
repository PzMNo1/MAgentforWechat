#!/usr/bin/env python3
"""DeepSeek official API client (standard library only).

Covers the official API families used by the WeChat group bot:

- Chat Completions: thinking switch/effort, server-side web tools
  (deepseek_web_search / deepseek_read_url), safety_check, title, vision and
  file references via content blocks.
- Tools API: web search, fetch, ASR, TTS, OCR.
- Files API: upload, list, retrieve, delete.
- Responses API, Anthropic-compatible Messages API, FIM completions.
- Models list and account balance.

Credentials are read from the bot's 0600 env file and are never logged.
"""
import base64
import json
import mimetypes
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEFAULT_BASE = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-flash"
WEB_TOOL_DEFS = [
    {"type": "deepseek_web_search"},
    {"type": "deepseek_read_url"},
]


class DeepSeekAPIError(RuntimeError):
    def __init__(self, message, *, status=None, code=None, error_type=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.error_type = error_type


class DeepSeekSafetyRefusal(DeepSeekAPIError):
    """The official content safety check refused the input or the output."""


def _parse_error_body(body):
    text = (body or "").strip()
    if not text:
        return "", None, None
    try:
        parsed = json.loads(text)
    except Exception:
        return text[:600], None, None
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or err.get("detail") or "").strip()
            if not msg:
                msg = json.dumps(err, ensure_ascii=False)[:600]
            return msg, err.get("code"), err.get("type")
        if isinstance(err, str) and err.strip():
            return err.strip()[:600], None, None
        for key in ("message", "msg", "detail"):
            if parsed.get(key):
                return str(parsed[key])[:600], parsed.get("code"), parsed.get("type")
    return text[:600], None, None


def _is_safety_error(message, code):
    text = f"{message or ''} {code or ''}".lower()
    return "content exists risk" in text or "content_filter" in text or "safety" in text and "refus" in text


def _multipart(fields, files):
    """Build a multipart/form-data body. fields/files order is preserved."""
    boundary = "----deepseek-" + uuid.uuid4().hex
    chunks = []
    for name, value in fields:
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    for name, filename, content_type, data in files:
        safe_name = (filename or name).replace('"', "").replace("\r", "").replace("\n", "")
        ctype = content_type or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"; filename="{safe_name}"\r\n'.encode("utf-8")
        )
        chunks.append(f"Content-Type: {ctype}\r\n\r\n".encode("utf-8"))
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), "multipart/form-data; boundary=" + boundary


class DeepSeekOfficialClient:
    def __init__(self, api_key, base_url=None, model=None):
        self.api_key = (api_key or "").strip()
        self.model = (model or DEFAULT_MODEL).strip()
        base = (base_url or DEFAULT_BASE).strip().rstrip("/")
        for suffix in ("/chat/completions", "/v1"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
        self.root = base
        self.api_base = self.root + "/v1"

    # ------------------------------------------------------------------ core
    def _headers(self, extra=None):
        headers = {
            "Accept": "application/json",
            "User-Agent": "weixin-runtime-bot/deepseek-official/1.0",
        }
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        if extra:
            headers.update(extra)
        return headers

    def _request(self, method, url, *, payload=None, raw_body=None, headers=None, timeout=60, raw=False):
        if not self.api_key:
            raise DeepSeekAPIError("OPENAI_API_KEY is missing")
        hdrs = self._headers(headers)
        data = raw_body
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                status = resp.status
                content_type = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            message, code, error_type = _parse_error_body(raw)
            if _is_safety_error(message, code):
                raise DeepSeekSafetyRefusal(
                    message or "content safety refusal", status=exc.code, code=code, error_type=error_type
                ) from None
            raise DeepSeekAPIError(
                f"HTTP {exc.code}: {message[:500]}", status=exc.code, code=code, error_type=error_type
            ) from None
        except DeepSeekAPIError:
            raise
        except Exception as exc:
            raise DeepSeekAPIError(f"request failed: {exc}") from None

        if raw:
            return body, content_type, status

        text = body.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text)
        except Exception:
            raise DeepSeekAPIError(f"non-JSON response: {text[:300]}", status=status) from None
        if isinstance(parsed, dict) and parsed.get("error"):
            err = parsed.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or json.dumps(err, ensure_ascii=False))[:600]
                code = err.get("code")
                error_type = err.get("type")
            else:
                message, code, error_type = str(err)[:600], None, None
            if _is_safety_error(message, code):
                raise DeepSeekSafetyRefusal(message, status=status, code=code, error_type=error_type)
            raise DeepSeekAPIError(message, status=status, code=code, error_type=error_type)
        return parsed

    # -------------------------------------------------------- Chat Completions
    def chat(
        self,
        messages,
        *,
        model=None,
        max_tokens=1200,
        temperature=0.7,
        timeout=60,
        thinking="disabled",
        reasoning_effort=None,
        web_tools=False,
        tools=None,
        response_format=None,
        safety_check=None,
        title=False,
        extra=None,
    ):
        payload = {
            "model": (model or self.model).strip(),
            "messages": messages,
            "stream": False,
        }
        if max_tokens is not None:
            payload["max_tokens"] = int(max_tokens)
        if thinking is not None:
            if isinstance(thinking, dict):
                payload["thinking"] = thinking
            elif isinstance(thinking, str) and thinking:
                payload["thinking"] = {"type": thinking}
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        if temperature is not None and not (isinstance(thinking, str) and thinking == "enabled"):
            payload["temperature"] = temperature
        if web_tools:
            if tools:
                raise ValueError("web_tools cannot be combined with custom tools")
            payload["tools"] = [dict(tool) for tool in WEB_TOOL_DEFS]
        elif tools is not None:
            payload["tools"] = tools
        if response_format:
            payload["response_format"] = response_format
        if safety_check:
            payload["safety_check"] = (
                dict(safety_check) if isinstance(safety_check, dict) else {"level": str(safety_check)}
            )
        if title:
            payload["title"] = {"enabled": True}
        if extra:
            payload.update(extra)

        data = self._request("POST", self.api_base + "/chat/completions", payload=payload, timeout=timeout)
        choices = data.get("choices") or []
        if not choices:
            raise DeepSeekAPIError("chat completion returned no choices")
        choice = choices[0] or {}
        message = choice.get("message") or {}
        finish_reason = str(choice.get("finish_reason") or "")
        refusal = str(message.get("refusal") or "")
        content = str(message.get("content") or "").strip()
        if finish_reason == "content_filter" or refusal:
            raise DeepSeekSafetyRefusal(
                refusal or "model output refused by content safety", status=200, code="content_filter"
            )
        return {
            "content": content,
            "reasoning_content": str(message.get("reasoning_content") or ""),
            "annotations": message.get("annotations") or [],
            "server_tool_calls": message.get("server_tool_calls") or [],
            "title": str(message.get("title") or ""),
            "refusal": refusal,
            "finish_reason": finish_reason,
            "usage": data.get("usage") or {},
            "model": str(data.get("model") or payload["model"]),
            "raw": data,
        }

    # ------------------------------------------------------------- Tools API
    def search(self, query, *, count=10, need_content=False, ori_question=None, localization=None, timeout=30):
        q = str(query or "").strip()
        if not q:
            raise DeepSeekAPIError("search query is empty")
        payload = {
            "query": q,
            "count": max(1, min(50, int(count))),
            "need_content": bool(need_content),
        }
        if ori_question:
            payload["ori_question"] = str(ori_question)
        if localization is not None:
            payload["localization"] = str(localization)
        data = self._request("POST", self.api_base + "/tools/search", payload=payload, timeout=timeout)
        return {"results": data.get("results") or []}

    def fetch(self, url, *, timeout=45):
        target = str(url or "").strip()
        if not target:
            raise DeepSeekAPIError("fetch url is empty")
        if not target.lower().startswith(("http://", "https://")):
            target = "https://" + target
        return self._request("POST", self.api_base + "/tools/fetch", payload={"url": target}, timeout=timeout)

    def asr(self, audio, filename="audio.wav", content_type=None, *, timeout=120):
        body, ctype = _multipart([], [("file", filename, content_type or "audio/wav", audio)])
        return self._request(
            "POST",
            self.api_base + "/tools/asr",
            raw_body=body,
            headers={"Content-Type": ctype},
            timeout=timeout,
        )

    def tts(self, text, *, voice_id="stella", fmt="wav", filter_markdown=True, timeout=120):
        payload = {
            "text": str(text or ""),
            "voice_id": voice_id,
            "format": fmt,
            "filter_markdown": bool(filter_markdown),
        }
        audio, content_type, _ = self._request(
            "POST", self.api_base + "/tools/tts", payload=payload, timeout=timeout, raw=True
        )
        if not audio:
            raise DeepSeekAPIError("TTS returned empty audio")
        return audio, content_type

    def ocr(self, data, filename, content_type=None, *, purpose="text_recognition", timeout=180):
        if purpose not in ("text_recognition", "rich_layout_recognition"):
            raise ValueError("invalid OCR purpose")
        body, ctype = _multipart(
            [("purpose", purpose)],
            [("file", filename, content_type, data)],
        )
        result = self._request(
            "POST",
            self.api_base + "/tools/ocr",
            raw_body=body,
            headers={"Content-Type": ctype},
            timeout=timeout,
        )
        pages = result.get("pages") or []
        result["text"] = "\n\n".join(str(page.get("text") or "") for page in pages if isinstance(page, dict)).strip()
        return result

    # ------------------------------------------------------------- Files API
    def upload_file(self, data, filename, content_type=None, *, purpose="user_data", expires_seconds=None, timeout=180):
        if purpose not in ("user_data", "text_recognition", "rich_layout_recognition"):
            raise ValueError("invalid file purpose")
        fields = [("purpose", purpose)]
        if expires_seconds is not None:
            seconds = max(3600, min(2592000, int(expires_seconds)))
            fields.append(("expires_after[anchor]", "created_at"))
            fields.append(("expires_after[seconds]", str(seconds)))
        body, ctype = _multipart(fields, [("file", filename, content_type, data)])
        return self._request(
            "POST",
            self.root + "/files",
            raw_body=body,
            headers={"Content-Type": ctype},
            timeout=timeout,
        )

    def list_files(self, *, limit=1000, order="asc", purpose=None, after=None, timeout=30):
        params = {"limit": max(1, min(1000, int(limit))), "order": order}
        if purpose:
            params["purpose"] = purpose
        if after:
            params["after"] = after
        url = self.root + "/files?" + urllib.parse.urlencode(params)
        return self._request("GET", url, timeout=timeout)

    def retrieve_file(self, file_id, *, timeout=30):
        fid = urllib.parse.quote(str(file_id), safe="")
        return self._request("GET", self.root + "/files/" + fid, timeout=timeout)

    def delete_file(self, file_id, *, timeout=30):
        fid = urllib.parse.quote(str(file_id), safe="")
        return self._request("DELETE", self.root + "/files/" + fid, timeout=timeout)

    # ------------------------------------------------------ other API families
    def responses(self, payload, *, timeout=120):
        body = dict(payload or {})
        body.setdefault("model", self.model)
        return self._request("POST", self.root + "/responses", payload=body, timeout=timeout)

    def anthropic_messages(self, payload, *, timeout=120, beta=None):
        body = dict(payload or {})
        body.setdefault("model", self.model)
        headers = {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}
        if beta:
            headers["anthropic-beta"] = beta
        return self._request(
            "POST", self.root + "/anthropic/v1/messages", payload=body, headers=headers, timeout=timeout
        )

    def fim(self, prompt, *, suffix=None, max_tokens=128, echo=False, stop=None, timeout=60):
        payload = {
            "model": self.model,
            "prompt": prompt,
            "max_tokens": int(max_tokens),
            "echo": bool(echo),
            "stream": False,
        }
        if suffix is not None:
            payload["suffix"] = suffix
        if stop is not None:
            payload["stop"] = stop
        return self._request("POST", self.root + "/beta/completions", payload=payload, timeout=timeout)

    def balance(self, *, timeout=30):
        return self._request("GET", self.api_base + "/user/balance", timeout=timeout)

    def models(self, *, timeout=30):
        return self._request("GET", self.api_base + "/models", timeout=timeout)

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def image_data_url(data, mime="image/jpeg"):
        return "data:" + (mime or "image/jpeg") + ";base64," + base64.b64encode(data).decode("ascii")

    @staticmethod
    def extract_responses_text(response):
        parts = []
        for item in (response or {}).get("output") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "message":
                for block in item.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "output_text":
                        parts.append(str(block.get("text") or ""))
        return "".join(parts).strip()

    @staticmethod
    def extract_anthropic_text(message):
        parts = []
        for block in (message or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "".join(parts).strip()
