/** WeChat media: AES key encodings, inbound download and decryption, outbound item shapes and attachment path safety. */
import { createCipheriv, randomBytes } from 'node:crypto'
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, expect, it } from 'vitest'
import {
  aesEcbPaddedSize, checkSendableMedia, downloadInboundMedia, downloadUrl, inboundMediaText, MediaItemSchema,
  parseAesKey, prepareOutboundMedia, sendPreparedMedia, uploadMediaType, outboundKind, type WechatItem,
} from '../src/sources/wechat-media.ts'
import { wechatText, wechatTrigger } from '../src/sources/wechat.ts'

const servers: Server[] = []
const directories: string[] = []
afterEach(async () => {
  await Promise.all(servers.splice(0).map(server => new Promise<void>(resolve => server.close(() => resolve()))))
  await Promise.all(directories.splice(0).map(directory => rm(directory, { recursive: true, force: true })))
})

function encrypt(plaintext: Buffer, key: Buffer): Buffer {
  const cipher = createCipheriv('aes-128-ecb', key, null)
  return Buffer.concat([cipher.update(plaintext), cipher.final()])
}

async function directory(): Promise<string> {
  const path = await mkdtemp(join(tmpdir(), 'wechat-media-'))
  directories.push(path)
  return path
}

/** A server whose handler reads the whole request first, then answers; it records what each call asked. */
async function serve(handler: (request: IncomingMessage, body: Buffer, response: ServerResponse) => void): Promise<{ base: string; calls: { url: string; body: Buffer }[] }> {
  const calls: { url: string; body: Buffer }[] = []
  const server = createServer((request, response) => {
    const chunks: Buffer[] = []
    request.on('data', (chunk: Buffer) => chunks.push(chunk))
    request.on('end', () => {
      const body = Buffer.concat(chunks)
      calls.push({ url: request.url ?? '', body })
      handler(request, body, response)
    })
  })
  servers.push(server)
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', () => resolve()))
  const address = server.address()
  if (!address || typeof address === 'string') throw new Error('no server address')
  return { base: `http://127.0.0.1:${address.port}`, calls }
}

it('decodes both AES key encodings the protocol uses', () => {
  const key = Buffer.from('00112233445566778899aabbccddeeff', 'hex')
  expect(parseAesKey('00112233445566778899aabbccddeeff')).toEqual(key)
  expect(parseAesKey(Buffer.from('00112233445566778899aabbccddeeff').toString('base64'))).toEqual(key)
  expect(parseAesKey(Buffer.from('00112233445566778899aabbccddeeff').toString('base64'))).toEqual(key)
  expect(parseAesKey('')).toBeUndefined()
  expect(parseAesKey('not a key')).toBeUndefined()
})

it('computes the padded ciphertext size and the upload type separately from the item type', () => {
  expect(aesEcbPaddedSize(0)).toBe(16)
  expect(aesEcbPaddedSize(15)).toBe(16)
  expect(aesEcbPaddedSize(16)).toBe(32)
  expect(aesEcbPaddedSize(248731)).toBe(((Math.floor(248731 / 16) + 1) * 16))
  expect([uploadMediaType('image'), uploadMediaType('video'), uploadMediaType('file')]).toEqual([1, 2, 3])
  expect([outboundKind('a.PNG'), outboundKind('a.mp4'), outboundKind('a.stl'), outboundKind('a.pdf')]).toEqual(['image', 'video', 'file', 'file'])
})

it('accepts only the CDN origin as a media download source', () => {
  const media = { encrypt_query_param: 'AAFF', full_url: 'https://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param=x' }
  expect(downloadUrl(media)).toBe(media.full_url)
  expect(downloadUrl({ ...media, full_url: 'https://evil.example/c2c/download' })).toBe('https://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param=AAFF')
  expect(downloadUrl({ ...media, full_url: 'http://novac2c.cdn.weixin.qq.com/c2c/download' })).toBe('https://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param=AAFF')
})

it('downloads, decrypts and names every media item of one message', async () => {
  const plaintext = Buffer.from('a WeChat file body, long enough to see the padding')
  const key = randomBytes(16)
  const ciphertext = encrypt(plaintext, key)
  const { base } = await serve((_request, _body, response) => { response.writeHead(200); response.end(ciphertext) })
  const root = await directory()
  const item: WechatItem = MediaItemSchema.parse({ type: 4, file_item: { media: {
    encrypt_type: 1, encrypt_query_param: 'param', aes_key: Buffer.from(key.toString('hex')).toString('base64') },
  file_name: '../../report 2026Q1.pdf' } })
  const media = await downloadInboundMedia([item], { directory: root, prefix: 'msg-1', cdnBase: base })
  expect(media).toHaveLength(1)
  expect(media[0]?.kind).toBe('file')
  expect(media[0]?.size).toBe(plaintext.length)
  expect(media[0]?.name).toBe('report 2026Q1.pdf')
  expect(media[0]?.path).toBeDefined()
  expect(await readFile(media[0]!.path!)).toEqual(plaintext)
  expect(media[0]?.note).toContain(media[0]!.path!)
  expect(inboundMediaText(media)).toBe(media[0]!.note)
  // The saved name cannot leave the media directory even though the sender named a parent directory.
  expect(media[0]!.path!.startsWith(root)).toBe(true)
})

it('keeps one failed media item from hiding the rest of the message', async () => {
  const root = await directory()
  const { base } = await serve((_request, _body, response) => { response.writeHead(500); response.end() })
  const image: WechatItem = MediaItemSchema.parse({ type: 2, image_item: { media: {
    encrypt_query_param: 'param', aes_key: Buffer.from('00112233445566778899aabbccddeeff').toString('base64') }, aeskey: '00112233445566778899aabbccddeeff' } })
  const media = await downloadInboundMedia([image], { directory: root, cdnBase: base })
  expect(media).toHaveLength(1)
  expect(media[0]?.path).toBeUndefined()
  expect(media[0]?.note).toContain('下载失败')
})

it('builds and sends an image, a video and a file with the documented item shapes', async () => {
  const root = await directory()
  const image = join(root, 'photo.png')
  const video = join(root, 'clip.mp4')
  const file = join(root, 'plan.stl')
  await writeFile(image, Buffer.from([0x89, 0x50, 0x4e, 0x47, 1, 2, 3]))
  await writeFile(video, Buffer.from('pretend-video'))
  await writeFile(file, Buffer.from('solid demo'))
  const uploads: { key: Buffer; body: Buffer }[] = []
  const sent: Record<string, unknown>[] = []
  let aeskey = ''
  const { base } = await serve((request, body, response) => {
    if (request.url === '/ilink/bot/getuploadurl') {
      aeskey = String((JSON.parse(body.toString()) as { aeskey: string }).aeskey)
      response.writeHead(200, { 'Content-Type': 'application/json' })
      response.end(JSON.stringify({ ret: 0, upload_param: 'upload-param' }))
      return
    }
    if (request.url?.startsWith('/c2c/upload')) {
      uploads.push({ key: Buffer.from(aeskey, 'hex'), body })
      response.writeHead(200, { 'x-encrypted-param': 'encrypted-param' })
      response.end()
      return
    }
    if (request.url === '/ilink/bot/sendmessage') {
      sent.push(JSON.parse(body.toString()))
      response.writeHead(200, { 'Content-Type': 'application/json' })
      response.end(JSON.stringify({ ret: 0 }))
      return
    }
    response.writeHead(404); response.end()
  })
  const options = { toUser: 'user', contextToken: 'ctx', clientId: 'client', apiBase: base, headers: {}, baseInfo: {}, cdnBase: `${base}/c2c` }
  for (const [index, path] of [image, video, file].entries()) {
    const prepared = await prepareOutboundMedia({ ...options, path })
    expect(prepared.item.type).toBe([2, 5, 4][index])
    const media = (prepared.item.image_item ?? prepared.item.video_item ?? prepared.item.file_item) as { media: { aes_key: string } }
    expect(Buffer.from(media.media.aes_key, 'base64').toString()).toMatch(/^[0-9a-f]{32}$/)
    await sendPreparedMedia({ ...options, path }, prepared)
  }
  expect(uploads).toHaveLength(3)
  expect(uploads[0]!.body).toEqual(encrypt(await readFile(image), uploads[0]!.key))
  expect(sent.map(message => ((message.msg as { item_list: { type: number }[] }).item_list[0]!.type))).toEqual([2, 5, 4])
  const fileItem = (sent[2]!.msg as { item_list: { file_item: { file_name: string; len: string } }[] }).item_list[0]!.file_item
  expect(fileItem).toMatchObject({ file_name: 'plan.stl', len: '10' })
})

it('refuses to send a file from outside the deployment and accepts a ticket or temporary file', async () => {
  const root = await directory()
  const path = join(root, 'ok.txt')
  await writeFile(path, 'ok')
  expect(await checkSendableMedia(path)).toBe(path)
  await expect(checkSendableMedia('/etc/passwd')).rejects.toThrow('must be under')
  await expect(checkSendableMedia(join(root, 'missing.txt'))).rejects.toThrow('not found')
})

it('builds a Trigger for a media-only message and keeps voice transcription as text', () => {
  expect(wechatText({ item_list: [MediaItemSchema.parse({ type: 3, voice_item: { text: '语音转写' } })] })).toBe('语音转写')
  const message = { message_id: 'm1', from_user_id: 'user', message_type: 1, context_token: 't',
    item_list: [MediaItemSchema.parse({ type: 2, image_item: { media: { encrypt_query_param: 'x' } } })] }
  const trigger = wechatTrigger(message, 'bot', '/srv/wxbot/sa-home/wechat.json', '', '[用户发来图片] /tmp/a.jpg')
  expect(trigger?.text).toBe('[用户发来图片] /tmp/a.jpg')
  expect(trigger?.meta.user).toBe('user')
  expect(wechatTrigger(message, 'bot')).toBeUndefined()
})
