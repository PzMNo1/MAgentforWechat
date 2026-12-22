import { createServer, type Server } from 'node:http'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, expect, it } from 'vitest'
import { sendWechat } from '../src/sources/wechat.ts'

const servers: Server[] = []
const directories: string[] = []
afterEach(async () => {
  await Promise.all(servers.splice(0).map(server => new Promise<void>(resolve => server.close(() => resolve()))))
  await Promise.all(directories.splice(0).map(directory => rm(directory, { recursive: true, force: true })))
})

async function server(): Promise<{ base: string; messages: Record<string, any>[] }> {
  const messages: Record<string, any>[] = []
  const instance = createServer((request, response) => {
    const chunks: Buffer[] = []
    request.on('data', (chunk: Buffer) => chunks.push(chunk))
    request.on('end', () => {
      messages.push(JSON.parse(Buffer.concat(chunks).toString('utf8')))
      response.writeHead(200, { 'content-type': 'application/json' })
      response.end(JSON.stringify({ ret: 0 }))
    })
  })
  servers.push(instance)
  await new Promise<void>(resolve => instance.listen(0, '127.0.0.1', resolve))
  const address = instance.address()
  if (!address || typeof address === 'string') throw new Error('No test server address')
  return { base: `http://127.0.0.1:${address.port}`, messages }
}

it('refreshes a WeChat reply with the conversation\'s latest human context token', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'wechat-send-'))
  directories.push(directory)
  const stateFile = join(directory, 'state.json')
  const { base, messages } = await server()
  await writeFile(stateFile, JSON.stringify({ token: 'bot-token', base_url: base, bot_id: 'bot' }))
  const old = { source: 'wechat', thread: 'wechat:u', address: { user: 'u', messageId: 'old', contextToken: 'old-token', stateFile, replyUser: 'u' } }
  const latest = { human: true, channel: { source: 'wechat', thread: 'wechat:u',
    address: { user: 'u', messageId: 'new', contextToken: 'fresh-token', stateFile, replyUser: 'u' } } }
  await sendWechat({ commands: {} as never, triggers: { get: () => undefined, latest: () => latest as never } },
    { id: 'reply-1', channel: old, text: 'hello', kind: 'reply' } as never)
  expect(messages[0]!.msg.context_token).toBe('fresh-token')
})

it('keeps the original context token when no newer human message exists', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'wechat-send-'))
  directories.push(directory)
  const stateFile = join(directory, 'state.json')
  const { base, messages } = await server()
  await writeFile(stateFile, JSON.stringify({ token: 'bot-token', base_url: base, bot_id: 'bot' }))
  const old = { source: 'wechat', thread: 'wechat:u', address: { user: 'u', messageId: 'old', contextToken: 'old-token', stateFile, replyUser: 'u' } }
  await sendWechat({ commands: {} as never }, { id: 'reply-2', channel: old, text: 'hello', kind: 'reply' } as never)
  expect(messages[0]!.msg.context_token).toBe('old-token')
})
