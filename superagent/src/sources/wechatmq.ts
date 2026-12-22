/** 文件队列 Source：读 mq.jsonl（由外部桥接写入），把每行当成一条微信私聊消息。 */
import type { Context } from '@deepseek-ai/cordis'
import { setTimeout as delay } from 'node:timers/promises'
import { readFile, stat } from 'node:fs/promises'
import { z } from 'zod'
import { key, threadKey, type OutboundMessage, type Trigger } from '../core/index.ts'
import { KV } from '../kv.ts'
import { sourceContext, type SourceContext } from './host.ts'
import type { SourceKind } from './kind.ts'

export const SOURCE = 'wechatmq'

const ConfigSchema = z.object({
  /** 队列文件：每行一个 JSON 对象 {user, text, at} */
  queueFile: z.string().trim().min(1).default('/srv/wxbot/sa-home/mq.jsonl'),
  /** 发送端地址（适配层的 /send 接口） */
  replyUrl: z.string().trim().default('http://127.0.0.1:8849/send'),
  /** 回复加的前缀，用来和主号日常对话区分 */
  replyPrefix: z.string().trim().default('m '),
  pollSeconds: z.number().int().min(2).max(3600).default(5),
}).strict()
export type WechatMqConfig = z.infer<typeof ConfigSchema>

export const wechatMqKind: SourceKind<WechatMqConfig> = {
  kind: SOURCE,
  title: { zh: '微信队列', en: 'WeChat queue' },
  description: { zh: '读取桥接写入的 mq.jsonl，把每行当成一条微信私聊。', en: 'Reads mq.jsonl written by the bridge; each line is one direct message.' },
  schema: ConfigSchema,
  fields: [
    { key: 'queueFile', type: 'text', advanced: true, label: { zh: '队列文件', en: 'Queue file' } },
    { key: 'replyUrl', type: 'text', advanced: true, label: { zh: '发送接口', en: 'Send endpoint' } },
    { key: 'replyPrefix', type: 'text', advanced: true, label: { zh: '回复前缀', en: 'Reply prefix' } },
    { key: 'pollSeconds', type: 'number', advanced: true, min: 2, max: 3600, label: { zh: '轮询间隔 / 秒', en: 'Polling interval / seconds' } },
  ],
  health: [SOURCE],
  scope: () => ({ listened: true, observed: true, row: 'wechatmq' }),
  channel: {
    send: sendReply,
    link: address => ({ url: '', label: { zh: `微信线路 ${address.user}`, en: `WeChat line ${address.user}` } }),
  },
  policy: {
    schema: z.object({ allowed: z.array(z.object({ id: z.string().min(1), name: z.string().trim().max(100).optional() }).strict())
      .default([]) }).strict(),
    fields: [{ key: 'allowed', type: 'rows', label: { zh: '能发起工作的发送者', en: 'Senders who may originate work' }, columns: [
      { key: 'id', type: 'text', label: { zh: '发送者', en: 'Sender' } },
      { key: 'name', type: 'text', label: { zh: '名字', en: 'Name' }, optional: true }] }],
    explicit: { zh: '名单里的人通过队列发来消息。', en: 'Someone on the list sends a message through the queue.' },
  },
}

interface QueueLine { at?: number; user: string; text: string }

/** 把一行队列记录变成 Trigger。 */
export function mqTrigger(line: QueueLine, index: number): Trigger {
  const id = `${line.user}-${line.at ?? 0}-${index}`
  const at = new Date((line.at ? line.at * 1000 : Date.now())).toISOString()
  return {
    id: key(SOURCE, id),
    source: SOURCE,
    threads: [{ source: SOURCE, id: `${line.user}:${line.user}` }],
    actor: { source: SOURCE, id: line.user },
    human: true,
    addressed: 'direct' as const,
    at,
    text: line.text,
    channel: { source: SOURCE, thread: `wechatmq:${line.user}`, address: { user: line.user } },
    meta: { user: line.user },
  }
}

/** 调适配层把回复发回微信，并按配置加前缀。 */
export async function sendReply(_host: Pick<SourceContext, 'commands'>, message: OutboundMessage): Promise<'sent' | 'gone'> {
  const user = String(message.channel.address.user ?? '')
  if (!user) throw new Error('Missing WeChat reply target')
  const config = (globalThis as { __wechatMqConfig?: WechatMqConfig }).__wechatMqConfig
    ?? { replyUrl: 'http://127.0.0.1:8849/send', replyPrefix: 'm ' }
  const text = `${config.replyPrefix}${message.text}`
  const response = await fetch(config.replyUrl, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ user, text }),
  })
  if (!response.ok) throw new Error(`send failed: ${response.status}`)
  return 'sent'
}

/** 从上次偏移往后读队列，把新行转成 Trigger。 */
export async function pollQueue(ctx: SourceContext, signal: AbortSignal): Promise<{ read: number; unreadable: number }> {
  const config = ctx.config<WechatMqConfig>(SOURCE)
  if (!config) throw new Error('The queue Source is off')
  ;(globalThis as { __wechatMqConfig?: WechatMqConfig }).__wechatMqConfig = config
  let size = 0
  try { size = (await stat(config.queueFile)).size } catch { return { read: 0, unreadable: 0 } }
  const offset = ctx.state.get(KV.wechatmq.offset) ?? 0
  if (size <= offset) {
    if (size < offset) ctx.state.set(KV.wechatmq.offset, 0)
    return { read: 0, unreadable: 0 }
  }
  const raw = await readFile(config.queueFile, 'utf8')
  const chunk = raw.slice(offset)
  const lines = chunk.split('\n')
  const tail = lines.pop() ?? ''
  let read = 0
  let unreadable = 0
  for (const [index, line] of lines.entries()) {
    const text = line.trim()
    if (!text) continue
    if (signal.aborted) throw new Error('The queue Source stopped during the read')
    try {
      const parsed = JSON.parse(text) as QueueLine
      if (!parsed.user || !parsed.text) { unreadable++; continue }
      await ctx.receive(mqTrigger(parsed, index))
      read++
    } catch { unreadable++ }
  }
  ctx.state.set(KV.wechatmq.offset, offset + (chunk.length - tail.length))
  return { read, unreadable }
}

async function watch(ctx: SourceContext, signal: AbortSignal): Promise<void> {
  await ctx.ready
  console.log('[wechatmq] watch started')
  let failures = 0
  while (!signal.aborted) {
    const config = ctx.config<WechatMqConfig>(SOURCE)
    if (!config) {
      ctx.report(SOURCE, { state: 'paused', detail: 'Off' })
    } else {
      try {
        const { read, unreadable } = await pollQueue(ctx, signal)
        if (read) console.log('[wechatmq] ingested', read)
        failures = 0
        ctx.report(SOURCE, { state: 'ready', detail: `${read} queued, ${unreadable} unreadable`, at: new Date().toISOString() })
      } catch (error) {
        failures++
        if (!signal.aborted && failures >= 3) {
          ctx.report(SOURCE, { state: 'error', detail: `${failures} failed polls; ${String(error)}` })
        }
      }
    }
    await delay((config?.pollSeconds ?? 5) * 1000, undefined, { signal }).catch(() => {})
  }
}

export const name = 'dsh-superagent-wechatmq'
export const inject = ['orchestrator']
export function apply(ctx: Context): void {
  console.log('[wechatmq] apply() called')
  ctx.effect(() => ctx.orchestrator.sources.register(wechatMqKind), 'wechatmq: source kind')
  ctx.effect(() => {
    const source = sourceContext(ctx.orchestrator, wechatMqKind)
    const controller = new AbortController()
    const running = watch(source, controller.signal)
      .catch((error: unknown) => { source.report(SOURCE, { state: 'error', detail: String(error) }) })
    return async () => { controller.abort(); await running }
  })
}
