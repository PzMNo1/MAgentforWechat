/**
 * Media transfer for the WeChat (iLink) Source: inbound CDN download and outbound CDN upload, both AES-128-ECB.
 *
 * iLink carries images, files, videos and voice through the same CDN: the message item names the kind, a
 * `CDNMedia` reference names the encrypted object, and the plaintext never appears in the message. This module
 * holds the protocol constants, the item shapes, the two AES encodings the protocol uses, path safety and the
 * model-facing lines the Source gives a worker for one inbound message.
 */
import { createCipheriv, createDecipheriv, createHash, randomBytes } from 'node:crypto'
import { mkdir, readFile, realpath, stat, writeFile } from 'node:fs/promises'
import { get as httpGet, request as httpRequest, type IncomingHttpHeaders } from 'node:http'
import { get as httpsGet, request as httpsRequest } from 'node:https'
import { basename, extname, join, resolve } from 'node:path'
import { z } from 'zod'

/** The CDN base shared by every bot identity; uploads and downloads use its two paths. */
export const CDN_BASE = 'https://novac2c.cdn.weixin.qq.com/c2c'
/** Protocol item types (`MessageItem.type`). */
export const ITEM_IMAGE = 2
export const ITEM_VOICE = 3
export const ITEM_FILE = 4
export const ITEM_VIDEO = 5
/** `getuploadurl.media_type`, deliberately distinct from `MessageItem.type` for video and file. */
const UPLOAD_IMAGE = 1
const UPLOAD_VIDEO = 2
const UPLOAD_FILE = 3
/** One message carries at most this many media items; a larger message is truncated by the Source. */
export const MAX_MEDIA_ITEMS = 20
/** WeChat refuses larger attachments, and downloading or encrypting a larger one would exhaust the process. */
export const MAX_MEDIA_BYTES = 100 * 1024 * 1024
const DOWNLOAD_TIMEOUT_MS = 120_000
/** Uploads are often slower than downloads; a large APK can take several minutes on the CDN uplink. */
const UPLOAD_TIMEOUT_MS = 600_000
const SEND_ROOTS = ['/srv/wxbot/workspace', '/srv/wxbot/sa-home', '/tmp'] as const

/** One `CDNMedia` reference; exactly the fields the protocol documents, and the extra server-signed `full_url` inbound messages carry. */
export const CdnMediaSchema = z.looseObject({
  encrypt_query_param: z.string().optional(),
  aes_key: z.string().optional(),
  encrypt_type: z.number().optional(),
  full_url: z.string().optional(),
  url: z.string().optional(),
})
export type CdnMedia = z.infer<typeof CdnMediaSchema>

/** One `MessageItem`; only the sub-structure matching `type` is expected, but inbound messages may carry several. */
export const MediaItemSchema = z.looseObject({
  type: z.number().optional(),
  text_item: z.looseObject({ text: z.string().optional() }).optional(),
  image_item: z.looseObject({ media: CdnMediaSchema.optional(), aeskey: z.string().optional(), mid_size: z.number().optional(),
    thumb_media: CdnMediaSchema.optional() }).optional(),
  file_item: z.looseObject({ media: CdnMediaSchema.optional(), file_name: z.string().optional(), len: z.union([z.string(), z.number()]).optional(),
    md5: z.string().optional() }).optional(),
  video_item: z.looseObject({ media: CdnMediaSchema.optional(), video_size: z.number().optional(), play_length: z.number().optional(),
    video_md5: z.string().optional(), thumb_media: CdnMediaSchema.optional() }).optional(),
  voice_item: z.looseObject({ media: CdnMediaSchema.optional(), text: z.string().optional(), encode_type: z.number().optional(),
    playtime: z.number().optional() }).optional(),
})
export type WechatItem = z.infer<typeof MediaItemSchema>

/** A media kind as both directions name it. */
export type MediaKind = 'image' | 'file' | 'video' | 'voice'
const KIND_ITEM: Record<MediaKind, number> = { image: ITEM_IMAGE, file: ITEM_FILE, video: ITEM_VIDEO, voice: ITEM_VOICE }
const KIND_LABEL: Record<MediaKind, string> = { image: '图片', file: '文件', video: '视频', voice: '语音' }

/** What one inbound media item became: a saved local path, or a failure the worker is told about. */
export interface InboundMedia {
  kind: MediaKind
  /** Absolute path of the decrypted file; absent when its download or decryption failed. */
  path?: string
  /** The display name: the sender's file name, or one derived from the kind and message id. */
  name: string
  /** Plaintext size in bytes, when known. */
  size?: number
  /** One line for the trigger text: where the file is, or why it is unavailable. */
  note: string
}

interface Descriptor {
  kind: MediaKind
  media: CdnMedia
  name?: string
  /** `image_item.aeskey`, which some inbound images carry in place of `media.aes_key`. */
  aeskey?: string
}

/** One response read whole into memory, with the status and headers the CDN returned. */
interface HttpResponse { status: number; headers: IncomingHttpHeaders; body: Buffer }

/**
 * Reads one CDN response with Node's HTTP client rather than global `fetch`. Undici's default connect timeout is
 * 10 s; this CDN's TLS handshake from the deployment host can take longer than that, so `fetch` aborts before the
 * server even answers. The socket timeout here is the caller's full budget, and a slow handshake is not a failure.
 */
function requestBuffer(url: string, options: { method?: 'GET' | 'POST'; body?: Buffer; timeoutMs: number; maxBytes: number;
  signal?: AbortSignal; redirects?: number }): Promise<HttpResponse> {
  const { method = 'GET', body, timeoutMs, maxBytes, signal, redirects = 3 } = options
  return new Promise((resolve, reject) => {
    let target: URL
    try { target = new URL(url) } catch { reject(new Error(`无效的 CDN 地址：${url}`)); return }
    const requester = target.protocol === 'https:' ? httpsRequest : httpRequest
    let settled = false
    const finish = (error: Error | undefined, value?: HttpResponse): void => {
      if (settled) return
      settled = true
      if (error) reject(error)
      else resolve(value!)
    }
    const headers: Record<string, string> = { Accept: '*/*', 'User-Agent': 'dsh-superagent/0.1.0' }
    if (body) { headers['Content-Type'] = 'application/octet-stream'; headers['Content-Length'] = String(body.length) }
    const request = requester(target, { method, timeout: timeoutMs, headers }, response => {
      const status = response.statusCode ?? 0
      const location = response.headers.location
      if (status >= 300 && status < 400 && location && redirects > 0) {
        response.resume()
        requestBuffer(new URL(location, target).toString(), { ...options, redirects: redirects - 1 }).then(value => finish(undefined, value), error => finish(error as Error))
        return
      }
      const chunks: Buffer[] = []
      let size = 0
      response.on('data', (chunk: Buffer) => {
        size += chunk.length
        if (size > maxBytes) { request.destroy(new Error(`文件超过 ${formatBytes(maxBytes)} 上限`)); return }
        chunks.push(chunk)
      })
      response.on('end', () => finish(undefined, { status, headers: response.headers, body: Buffer.concat(chunks) }))
      response.on('error', error => finish(error))
    })
    request.on('timeout', () => request.destroy(new Error(`CDN 连接/读取超时（${Math.round(timeoutMs / 1000)}s）`)))
    request.on('error', error => finish(error))
    if (signal) {
      if (signal.aborted) request.destroy(new Error('aborted'))
      else signal.addEventListener('abort', () => request.destroy(new Error('aborted')), { once: true })
    }
    if (body) request.write(body)
    request.end()
  })
}

/**
 * Decodes the two AES key encodings the protocol uses: 32 hex characters, `base64(raw 16 bytes)`, or
 * `base64(hex string)` (44 characters). Returns undefined when the value is neither.
 */
export function parseAesKey(value: string | undefined | null): Buffer | undefined {
  const raw = String(value ?? '').trim()
  if (!raw) return undefined
  if (/^[0-9a-f]{32}$/i.test(raw)) return Buffer.from(raw, 'hex')
  let decoded: Buffer
  try { decoded = Buffer.from(raw, 'base64') } catch { return undefined }
  if (decoded.length === 16) return decoded
  const hex = decoded.toString('utf8')
  if (decoded.length === 32 && /^[0-9a-f]{32}$/i.test(hex)) return Buffer.from(hex, 'hex')
  return undefined
}

/** Returns the descriptor of a media item, or undefined for text, empty, or malformed items. */
export function mediaDescriptor(item: WechatItem): Descriptor | undefined {
  switch (item.type) {
    case ITEM_IMAGE: return item.image_item?.media
      ? { kind: 'image', media: item.image_item.media, aeskey: item.image_item.aeskey } : undefined
    case ITEM_FILE: return item.file_item?.media
      ? { kind: 'file', media: item.file_item.media, name: item.file_item.file_name } : undefined
    case ITEM_VIDEO: return item.video_item?.media
      ? { kind: 'video', media: item.video_item.media } : undefined
    case ITEM_VOICE: return item.voice_item?.media
      ? { kind: 'voice', media: item.voice_item.media } : undefined
    default: return undefined
  }
}

/** Whether a message item is media the Source can download. */
export function isMediaItem(item: WechatItem): boolean {
  return mediaDescriptor(item) !== undefined
}

/** The protocol name of a media kind's item type, for tests and diagnostics. */
export function itemType(kind: MediaKind): number { return KIND_ITEM[kind] }

/** The `getuploadurl.media_type` matching a media kind. */
export function uploadMediaType(kind: MediaKind): number {
  return kind === 'image' ? UPLOAD_IMAGE : kind === 'video' ? UPLOAD_VIDEO : UPLOAD_FILE
}

/** The padded ciphertext size of `size` plaintext bytes under PKCS#7, which the protocol reports as the CDN size. */
export function aesEcbPaddedSize(size: number): number { return (Math.floor(size / 16) + 1) * 16 }

function encryptAesEcb(data: Buffer, key: Buffer): Buffer {
  const cipher = createCipheriv('aes-128-ecb', key, null)
  return Buffer.concat([cipher.update(data), cipher.final()])
}

function decryptAesEcb(data: Buffer, key: Buffer): Buffer {
  const decipher = createDecipheriv('aes-128-ecb', key, null)
  return Buffer.concat([decipher.update(data), decipher.final()])
}

/** Formats bytes for a model-facing line, keeping it short. */
export function formatBytes(size: number): string {
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / (1024 * 1024)).toFixed(1)} MB`
}

/** Keeps a sender-supplied name readable while it cannot escape the media directory or break a path. */
export function safeFileName(name: string, fallback: string): string {
  const cleaned = basename(String(name ?? '')).replace(/[\u0000-\u001f\u007f/\\:*?"<>|]/g, '_').replace(/^\.+/, '').trim()
  const shortened = cleaned.length > 80 ? cleaned.slice(0, 80) : cleaned
  return shortened || fallback
}

/** Picks a file extension from the plaintext magic when the protocol gives no trustworthy name. */
export function sniffExtension(data: Buffer, kind: MediaKind): string {
  if (kind === 'image') {
    if (data.length > 2 && data[0] === 0xff && data[1] === 0xd8) return '.jpg'
    if (data.length > 8 && data.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))) return '.png'
    if (data.length > 4 && data.subarray(0, 4).toString('latin1') === 'GIF8') return '.gif'
    if (data.length > 12 && data.subarray(0, 4).toString('latin1') === 'RIFF' && data.subarray(8, 12).toString('latin1') === 'WEBP') return '.webp'
    return '.jpg'
  }
  if (kind === 'video') {
    if (data.length > 12 && data.subarray(4, 8).toString('latin1') === 'ftyp') return '.mp4'
    if (data.length > 4 && data.subarray(0, 4).equals(Buffer.from([0x1a, 0x45, 0xdf, 0xa3]))) return '.webm'
    return '.mp4'
  }
  return ''
}

/** Builds the download URL of one media reference, accepting only the CDN origin or the configured test base. */
export function downloadUrl(media: CdnMedia, cdnBase = CDN_BASE): string | undefined {
  const base = new URL(cdnBase)
  const trusted = (raw: string | undefined): string | undefined => {
    if (!raw) return undefined
    let url: URL
    try { url = new URL(raw) } catch { return undefined }
    if (url.protocol !== base.protocol) return undefined
    const known = url.hostname === base.hostname || url.hostname === 'novac2c.cdn.weixin.qq.com'
    return known ? url.toString() : undefined
  }
  const signed = trusted(media.full_url) ?? trusted(media.url)
  if (signed) return signed
  const param = String(media.encrypt_query_param ?? '').trim()
  if (!param) return undefined
  return `${cdnBase}/download?encrypted_query_param=${encodeURIComponent(param)}`
}

/** Options for one inbound message's media downloads. */
export interface DownloadOptions {
  /** Root directory; the Source uses its configured media directory and each day gets a subdirectory. */
  directory: string
  /** The message id, so names stay stable and unique across a conversation. */
  prefix?: string
  cdnBase?: string
  fetchImpl?: typeof fetch
  /** The poll's abort signal, so a stop cancels a slow CDN read. */
  signal?: AbortSignal
  maxBytes?: number
  timeoutMs?: number
}

/**
 * Downloads and decrypts every media item of one inbound message, saving each file under `directory`.
 * A failed item becomes an `InboundMedia` without a path and a note that says why, so one bad attachment
 * never hides the message's text or its other attachments.
 */
export async function downloadInboundMedia(items: readonly WechatItem[], options: DownloadOptions): Promise<InboundMedia[]> {
  const fetchImpl = options.fetchImpl ?? fetch
  const cdnBase = options.cdnBase ?? CDN_BASE
  const maxBytes = options.maxBytes ?? MAX_MEDIA_BYTES
  const timeoutMs = options.timeoutMs ?? DOWNLOAD_TIMEOUT_MS
  const prefix = /^[A-Za-z0-9_-]{1,64}$/.test(options.prefix ?? '') ? options.prefix! : randomBytes(4).toString('hex')
  const day = new Date().toISOString().slice(0, 10)
  const directory = join(options.directory, day)
  const saved: InboundMedia[] = []
  const descriptors = items.map(item => mediaDescriptor(item)).filter((descriptor): descriptor is Descriptor => descriptor !== undefined)
    .slice(0, MAX_MEDIA_ITEMS)
  for (const [index, descriptor] of descriptors.entries()) {
    const fallback = `wx-${descriptor.kind}-${prefix}-${index}${descriptor.kind === 'file' ? '.bin' : ''}`
    const name = safeFileName(descriptor.name ?? fallback, fallback)
    const label = KIND_LABEL[descriptor.kind]
    const url = downloadUrl(descriptor.media, cdnBase)
    if (!url) {
      saved.push({ kind: descriptor.kind, name, note: `[${label}下载失败：消息没有可用的 CDN 地址]` })
      continue
    }
    try {
      let ciphertext: Buffer | undefined
      let declared = 0
      let lastError: unknown
      // Two attempts: this CDN's TLS handshake is sometimes slow enough that the first socket attempt is lost.
      for (let attempt = 0; attempt < 2 && !ciphertext; attempt++) {
        try {
          if (options.fetchImpl) {
            const response = await options.fetchImpl(url, { headers: { Accept: '*/*' }, signal: AbortSignal.timeout(timeoutMs) })
            if (!response.ok) throw new Error(`CDN 返回 ${response.status}`)
            declared = Number(response.headers.get('content-length') ?? 0)
            ciphertext = Buffer.from(await response.arrayBuffer())
          } else {
            const response = await requestBuffer(url, { timeoutMs, maxBytes, ...(options.signal ? { signal: options.signal } : {}) })
            if (response.status < 200 || response.status >= 300) throw new Error(`CDN 返回 ${response.status}`)
            declared = Number(response.headers['content-length'] ?? 0)
            ciphertext = response.body
          }
        } catch (error) {
          lastError = error
          if (attempt === 0) await new Promise(resolve => setTimeout(resolve, 1000))
        }
      }
      if (!ciphertext) throw lastError
      if (declared > maxBytes) throw new Error(`文件超过 ${formatBytes(maxBytes)} 上限`)
      if (ciphertext.length > maxBytes) throw new Error(`文件超过 ${formatBytes(maxBytes)} 上限`)
      const key = parseAesKey(descriptor.aeskey) ?? parseAesKey(descriptor.media.aes_key)
      const encrypted = descriptor.media.encrypt_type !== 0
      const plaintext = key && encrypted ? decryptAesEcb(ciphertext, key) : ciphertext
      const extension = sniffExtension(plaintext, descriptor.kind) || extname(name)
      const base = name.slice(0, name.length - extname(name).length) || `wx-${descriptor.kind}`
      const path = join(directory, `${prefix}-${index}-${safeFileName(`${base}${extension}`, `${base}${extension}`)}`)
      await mkdir(directory, { recursive: true, mode: 0o700 })
      await writeFile(path, plaintext, { mode: 0o600 })
      saved.push({ kind: descriptor.kind, path, name: safeFileName(name, fallback), size: plaintext.length,
        note: `[用户发来${label}${descriptor.kind === 'file' ? `：${safeFileName(name, fallback)}` : ''}] ${path} (${formatBytes(plaintext.length)})` })
    } catch (error) {
      saved.push({ kind: descriptor.kind, name, note: `[${label}下载失败：${String(error instanceof Error ? error.message : error).slice(0, 160)}]` })
    }
  }
  return saved
}

/** Joins the model-facing lines of one message's inbound media; empty when it had none. */
export function inboundMediaText(media: readonly InboundMedia[]): string {
  return media.map(item => item.note).join('\n').trim()
}

/** Resolves a path the main Session asks the WeChat channel to send, refusing anything outside the deployment's shareable roots. */
export async function checkSendableMedia(path: string): Promise<string> {
  const absolute = await realpath(resolve(String(path ?? ''))).catch(() => { throw new Error(`Media file not found: ${path}`) })
  if (!SEND_ROOTS.some(root => absolute === root || absolute.startsWith(`${root}/`))) {
    throw new Error(`Media file must be under ${SEND_ROOTS.join(', ')}: ${path}`)
  }
  const info = await stat(absolute)
  if (!info.isFile()) throw new Error(`Not a regular file: ${path}`)
  if (info.size === 0) throw new Error(`Media file is empty: ${path}`)
  if (info.size > MAX_MEDIA_BYTES) throw new Error(`Media file exceeds ${formatBytes(MAX_MEDIA_BYTES)}: ${path}`)
  return absolute
}

/** The outbound kind of a local file, by extension; anything unknown travels as a file so every format is sendable. */
export function outboundKind(path: string): Exclude<MediaKind, 'voice'> {
  const extension = extname(path).toLowerCase()
  if (/\.(jpe?g|png|gif|webp|bmp|heic|heif)$/.test(extension)) return 'image'
  if (/\.(mp4|mov|m4v|webm|mkv|avi|3gp)$/.test(extension)) return 'video'
  return 'file'
}

/** Options shared by the upload and send steps of one outbound media file. */
export interface OutboundOptions {
  path: string
  toUser: string
  /** The current inbound message's token; media replies associate with the same conversation window. */
  contextToken?: string
  clientId: string
  apiBase: string
  headers: Record<string, string>
  baseInfo: Record<string, string>
  cdnBase?: string
  fetchImpl?: typeof fetch
  maxBytes?: number
}

/** An uploaded media item waiting for its `sendmessage`, and what to report about it. */
export interface PreparedMedia {
  item: Record<string, unknown>
  name: string
  size: number
  kind: Exclude<MediaKind, 'voice'>
}

async function postJson(fetchImpl: typeof fetch, url: string, headers: Record<string, string>, body: unknown): Promise<Record<string, unknown>> {
  const response = await fetchImpl(url, { method: 'POST', headers: { ...headers, 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  const data = await response.json().catch(() => ({})) as Record<string, unknown>
  if (!response.ok) throw new Error(`iLink ${new URL(url).pathname} failed: ${response.status} ${String(data.errmsg ?? '')}`)
  const ret = data.ret ?? data.errcode
  if (ret !== undefined && ret !== 0) throw new Error(`iLink ${new URL(url).pathname} failed: ret=${String(ret)} ${String(data.errmsg ?? '')}`)
  return data
}

/** Uploads one local file to the CDN and builds the `MessageItem` that will reference it. */
export async function prepareOutboundMedia(options: OutboundOptions): Promise<PreparedMedia> {
  const fetchImpl = options.fetchImpl ?? fetch
  const cdnBase = options.cdnBase ?? CDN_BASE
  const maxBytes = options.maxBytes ?? MAX_MEDIA_BYTES
  const path = await checkSendableMedia(options.path)
  const plaintext = await readFile(path)
  if (plaintext.length > maxBytes) throw new Error(`Media file exceeds ${formatBytes(maxBytes)}: ${options.path}`)
  const kind = outboundKind(path)
  const mediaType = uploadMediaType(kind)
  const key = randomBytes(16)
  const keyHex = key.toString('hex')
  const filekey = randomBytes(16).toString('hex')
  const ciphertext = encryptAesEcb(plaintext, key)
  const upload = await postJson(fetchImpl, `${options.apiBase}/ilink/bot/getuploadurl`, options.headers, {
    filekey, media_type: mediaType, to_user_id: options.toUser, rawsize: plaintext.length,
    rawfilemd5: createHash('md5').update(plaintext).digest('hex'), filesize: ciphertext.length, no_need_thumb: true,
    aeskey: keyHex, base_info: options.baseInfo,
  })
  const uploadParam = typeof upload.upload_param === 'string' ? upload.upload_param : ''
  const full = typeof upload.upload_full_url === 'string' && upload.upload_full_url
    ? upload.upload_full_url
    : uploadParam ? `${cdnBase}/upload?encrypted_query_param=${encodeURIComponent(uploadParam)}&filekey=${encodeURIComponent(filekey)}` : ''
  if (!full) throw new Error('iLink getuploadurl returned no upload URL')
  let uploadStatus = 0
  let uploadErrorCode = ''
  let encryptedParam = ''
  if (options.fetchImpl) {
    const uploaded = await options.fetchImpl(full, { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' },
      body: new Uint8Array(ciphertext) })
    uploadStatus = uploaded.status
    uploadErrorCode = uploaded.headers.get('x-error-code') ?? ''
    encryptedParam = uploaded.headers.get('x-encrypted-param') ?? ''
  } else {
    // The same slow TLS applies to uploads; use the long-budget HTTP client rather than fetch's 10 s connect timeout.
    const uploaded = await requestBuffer(full, { method: 'POST', body: ciphertext, timeoutMs: UPLOAD_TIMEOUT_MS, maxBytes: 1024 * 1024 })
    uploadStatus = uploaded.status
    uploadErrorCode = String(uploaded.headers['x-error-code'] ?? '')
    encryptedParam = String(uploaded.headers['x-encrypted-param'] ?? '')
  }
  if (uploadStatus < 200 || uploadStatus >= 300) throw new Error(`CDN upload failed: ${uploadStatus} ${uploadErrorCode}`)
  if (!encryptedParam) throw new Error('CDN upload returned no x-encrypted-param')
  const media = { encrypt_query_param: encryptedParam, aes_key: Buffer.from(keyHex).toString('base64'), encrypt_type: 1 }
  const name = basename(path)
  const item = kind === 'image'
    ? { type: ITEM_IMAGE, image_item: { media, mid_size: ciphertext.length } }
    : kind === 'video'
      ? { type: ITEM_VIDEO, video_item: { media, video_size: ciphertext.length } }
      : { type: ITEM_FILE, file_item: { media, file_name: name, len: String(plaintext.length) } }
  return { item, name, size: plaintext.length, kind }
}

/** Sends one prepared media item as its own message, so the text already delivered keeps its place. */
export async function sendPreparedMedia(options: OutboundOptions, prepared: PreparedMedia): Promise<void> {
  const fetchImpl = options.fetchImpl ?? fetch
  await postJson(fetchImpl, `${options.apiBase}/ilink/bot/sendmessage`, options.headers, {
    msg: { from_user_id: '', to_user_id: options.toUser, client_id: `dsh-${options.clientId}`.slice(0, 64),
      message_type: 2, message_state: 2, context_token: options.contextToken ?? '', item_list: [prepared.item] },
    base_info: options.baseInfo,
  })
}

/** Uploads and sends one file in one call, for a caller that needs no text-first ordering. */
export async function sendOutboundMedia(options: OutboundOptions): Promise<PreparedMedia> {
  const prepared = await prepareOutboundMedia(options)
  await sendPreparedMedia(options, prepared)
  return prepared
}
