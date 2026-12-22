/** WeChat (iLink bot) Source: polls the iLink long-poll endpoint and replies through the same bot identity. */
import type { Context } from '@deepseek-ai/cordis'
import { setTimeout as delay } from 'node:timers/promises'
import { readFile } from 'node:fs/promises'
import { randomBytes } from 'node:crypto'
import { z } from 'zod'
import { key, threadKey, type OutboundMessage, type Trigger } from '../core/index.ts'
import { KV } from '../kv.ts'
import { sourceContext, type SourceContext } from './host.ts'
import type { ChannelHost, SourceKind } from './kind.ts'
import { downloadInboundMedia, inboundMediaText, MediaItemSchema, prepareOutboundMedia, sendPreparedMedia, type WechatItem }
  from './wechat-media.ts'
import { deployPages, isDeployShortcut } from './wechat-deploy.ts'
import { reverseCallPrompt, runOldAgent, splitReply } from './wechat-oldagent.ts'

export const SOURCE = 'wechat'
const CLIENT_VERSION = '132104'
const DEFAULT_BASE = 'https://ilinkai.weixin.qq.com'
const BASE_INFO = { channel_version: '2.4.8', bot_agent: 'dsh-superagent/0.1.0' }

const ConfigSchema = z.object({
  /** JSON file holding this bot's identity: {"token": "…", "base_url": "…", "user_id": "…"}. Never inlined here. */
  stateFile: z.string().trim().min(1).default('/srv/wxbot/sa-home/wechat.json'),
  /** Direct chats the Source listens to; `id` is the sender's WeChat id as iLink reports it. */
  users: z.array(z.object({ id: z.string().trim().min(1), listen: z.enum(['mentions', 'all']) }).strict()).default([]),
  /** 回复目标：留空则回到发信人；填 ID 则所有回复都发给它 */
  replyTo: z.string().trim().default(''),
  /** 抄送凭证文件：主号所在 bot 的身份文件（该 bot 与主号已有会话，才发得出去） */
  relayStateFile: z.string().trim().default(''),
  /** 抄送目标：通常是主号用户 ID */
  relayTo: z.string().trim().default(''),
  /** 入站图片/文件/视频解密后的保存目录；默认在 superagent 状态目录下。 */
  mediaDir: z.string().trim().min(1).default('/srv/wxbot/sa-home/state/superagent/media'),
  pollSeconds: z.number().int().min(10).max(3600).default(30),
}).strict()
export type WechatConfig = z.infer<typeof ConfigSchema>

export const wechatKind: SourceKind<WechatConfig> = {
  kind: SOURCE,
  title: { zh: '微信（iLink）', en: 'WeChat (iLink)' },
  description: { zh: '接收 iLink 机器人账号收到的私聊消息。', en: 'Receives direct messages of an iLink bot account.' },
  schema: ConfigSchema,
  fields: [
    { key: 'stateFile', type: 'text', advanced: true,
      label: { zh: '凭证文件', en: 'Credential file' },
      hint: { zh: '含 token 与 base_url 的 JSON；不要填在配置里。', en: 'JSON with token and base_url; never inline credentials.' } },
    { key: 'users', type: 'rows', label: { zh: '接收的私聊', en: 'Direct chats' }, columns: [
      { key: 'id', type: 'text', label: { zh: '用户 ID', en: 'User ID' } },
      { key: 'listen', type: 'select', label: { zh: '接收', en: 'Receive' }, options: [
        { value: 'mentions', label: { zh: '仅 @', en: '@ only' } },
        { value: 'all', label: { zh: '全部消息', en: 'All messages' } }] },
    ] },
    { key: 'replyTo', type: 'text', advanced: true,
      label: { zh: '统一回复到', en: 'Always reply to' },
      hint: { zh: '填微信用户 ID 时，所有回复都发给他；留空则回到发信人', en: 'When set, every reply goes to this user; empty replies to the sender' } },
    { key: 'relayStateFile', type: 'text', advanced: true,
      label: { zh: '抄送凭证文件', en: 'Relay credential file' },
      hint: { zh: '主号那个 bot 的身份文件；与主号有会话才发得出', en: 'Credential file of the bot that already talks to the relay target' } },
    { key: 'relayTo', type: 'text', advanced: true,
      label: { zh: '抄送给', en: 'Relay to' },
      hint: { zh: '微信用户 ID，回复会额外发一份给他', en: 'Replies are also delivered to this user' } },
    { key: 'mediaDir', type: 'text', advanced: true,
      label: { zh: '媒体保存目录', en: 'Media directory' },
      hint: { zh: '入站图片/文件/视频解密后保存到这里，路径会交给执行者', en: 'Decrypted inbound media is saved here and its path given to the worker' } },
    { key: 'pollSeconds', type: 'number', advanced: true, min: 10, max: 3600,
      label: { zh: '轮询间隔 / 秒', en: 'Polling interval / seconds' } },
  ],
  health: [SOURCE],
  scope({ meta }, config) {
    const user = config.users.find(item => item.id === meta.user)
    if (!user) return { listened: false, reason: 'chat_not_listed' }
    return { listened: true, observed: user.listen === 'all', row: user.id }
  },
  channel: {
    allowed: (address, config) => config.users.some(item => item.id === address.user)
      || (!!config.replyTo && address.replyUser === config.replyTo),
    send: sendWechat,
    link: address => ({ url: '', label: { zh: `微信私聊 ${address.user}`, en: `WeChat chat ${address.user}` } }),
  },
  threadContext: {
    messageId: trigger => String(trigger.meta.messageId ?? ''),
    // iLink exposes no history read here, so an assessment sees the Trigger's own text and nothing else.
    read: async (_commands, trigger) => {
      const messages = [{ id: String(trigger.meta.messageId ?? ''), from: String(trigger.meta.user ?? ''),
        at: trigger.at, text: trigger.text }]
      return { messages, body: { messages } }
    },
  },
  policy: {
    schema: z.object({ allowed: z.array(z.object({ id: z.string().min(1), name: z.string().trim().max(100).optional() }).strict())
      .default([]) }).strict(),
    fields: [{ key: 'allowed', type: 'rows', label: { zh: '能发起工作的发送者', en: 'Senders who may originate work' }, columns: [
      { key: 'id', type: 'text', label: { zh: '发送者', en: 'Sender' } },
      { key: 'name', type: 'text', label: { zh: '名字', en: 'Name' }, optional: true }] }],
    explicit: { zh: '名单里的人直接发消息给机器人。', en: 'Someone on the list sends the bot a direct message.' },
    rows: config => ConfigSchema.parse(config).users.map(user => ({
      id: user.id, label: user.id, note: user.listen === 'all' ? { zh: '全部消息', en: 'All' } : { zh: '仅 @', en: '@ only' },
      cells: { listedUnaddressed: user.listen === 'all', unlistedAddressed: true, unlistedUnaddressed: false },
    })),
  },
  environment: {
    variables: [{ key: 'DSH_SUPERAGENT_WECHAT_USER', description: {
      zh: '发起工单的微信用户；工单不是从微信来的时为空', en: 'The WeChat user that started the ticket; empty otherwise' } }],
    values: ({ trigger }) => ({ DSH_SUPERAGENT_WECHAT_USER: trigger?.source === SOURCE ? String(trigger.meta.user ?? '') : '' }),
  },
}

interface Identity { token: string; baseUrl: string; userId: string }

async function identity(config: WechatConfig): Promise<Identity> {
  const raw = JSON.parse(await readFile(config.stateFile, 'utf8')) as Record<string, unknown>
  const token = String(raw.token ?? '').trim()
  if (!token) throw new Error(`${config.stateFile} carries no token`)
  return { token, baseUrl: String(raw.base_url ?? DEFAULT_BASE).replace(/\/+$/, ''),
    userId: String(raw.bot_id ?? raw.user_id ?? '') }
}

function headers(token: string): Record<string, string> {
  return {
    'Content-Type': 'application/json',
    'iLink-App-Id': 'bot',
    'iLink-App-ClientVersion': CLIENT_VERSION,
    AuthorizationType: 'ilink_bot_token',
    Authorization: `Bearer ${token}`,
    'X-WECHAT-UIN': Buffer.from(String(randomBytes(4).readUInt32BE(0))).toString('base64'),
  }
}

const MessageSchema = z.looseObject({
  message_id: z.union([z.string(), z.number()]).optional(),
  from_user_id: z.string().optional(),
  message_type: z.number().optional(),
  context_token: z.string().optional(),
  item_list: z.array(MediaItemSchema).optional(),
})
export type WechatMessage = z.infer<typeof MessageSchema>

/** Joins the text of one inbound message: text items and the transcription of a voice item. */
export function wechatText(message: WechatMessage): string {
  return (message.item_list ?? [])
    .map(item => item.type === 1 ? item.text_item?.text ?? '' : item.type === 3 ? item.voice_item?.text ?? '' : '')
    .filter(Boolean).join('\n').trim()
}

/** Builds the Trigger of one inbound direct message; the bot's own messages produce none. */
export function wechatTrigger(message: WechatMessage, botId: string, stateFile = '', replyTo = '', mediaText = ''): Trigger | undefined {
  if (message.message_type !== 1) return undefined
  const user = message.from_user_id ?? ''
  if (!user || user === botId) return undefined
  const text = [wechatText(message), mediaText].filter(Boolean).join('\n').trim()
  if (!text) return undefined
  const id = String(message.message_id ?? `${user}:${Date.now()}`)
  const at = new Date().toISOString()
  return {
    id: key(SOURCE, id),
    source: SOURCE,
    threads: [{ source: SOURCE, id: `${user}:${user}` }],
    actor: { source: SOURCE, id: user },
    human: true,
    addressed: 'direct' as const,
    at,
    text,
    channel: { source: SOURCE, thread: `wechat:${user}`,
      address: { user, messageId: id, contextToken: message.context_token ?? '', stateFile, replyUser: replyTo || user } },
    meta: { user, messageId: id, contextToken: message.context_token ?? '' },
  }
}

/** Replies once per outbound message id; iLink itself does not deduplicate, so the id rides along as the client id. */
export async function sendWechat(host: ChannelHost, message: OutboundMessage): Promise<'sent' | 'gone'> {
  const user = String(message.channel.address.replyUser ?? message.channel.address.user ?? '')
  if (!user) throw new Error('Missing WeChat reply target')
  const stateFile = String(message.channel.address.stateFile ?? '') || '/srv/wxbot/sa-home/wechat.json'
  const id = await identity({ stateFile } as WechatConfig)
  // A ticket's reply keeps the address of the message that opened it. iLink context tokens expire, and an
  // expired token can still be accepted without delivery, so use the conversation's latest human message when
  // there is one; the ordinary address remains the fallback for a reply with no newer message.
  const latest = host.triggers?.latest(message.channel.thread)
  const latestToken = latest?.human && latest.channel?.thread === message.channel.thread
    ? String(latest.channel.address.contextToken ?? '') : ''
  const contextToken = latestToken || String(message.channel.address.contextToken ?? '')
  const media = message.media ?? []
  // Upload every attachment before the text, so a missing or oversized file fails the reply before its text is out.
  const prepared = []
  for (const [index, path] of media.entries()) {
    prepared.push(await prepareOutboundMedia({ path, toUser: user, contextToken, clientId: `${message.id}-media-${index}`,
      apiBase: id.baseUrl, headers: headers(id.token), baseInfo: BASE_INFO }))
  }
  const response = await fetch(`${id.baseUrl}/ilink/bot/sendmessage`, {
    method: 'POST',
    headers: headers(id.token),
    body: JSON.stringify({
      msg: { from_user_id: '', to_user_id: user, client_id: `dsh-${message.id}`.slice(0, 64),
        message_type: 2, message_state: 2, context_token: contextToken,
        item_list: [{ type: 1, text_item: { text: message.text } }] },
      base_info: BASE_INFO,
    }),
  })
  if (response.status === 404) return 'gone'
  const body = await response.json().catch(() => null) as { ret?: number; errcode?: number } | null
  if (!response.ok || !body || typeof body !== 'object' || Array.isArray(body) || Number(body.ret ?? 0) !== 0 || Number(body.errcode ?? 0) !== 0) {
    throw new Error(`sendmessage failed: HTTP ${response.status}, ret=${Number(body?.ret ?? 0)}, errcode=${Number(body?.errcode ?? 0)}`)
  }
  for (const [index, item] of prepared.entries()) {
    await sendPreparedMedia({ path: media[index]!, toUser: user, contextToken, clientId: `${message.id}-media-${index}`,
      apiBase: id.baseUrl, headers: headers(id.token), baseInfo: BASE_INFO }, item)
  }
  await relay(message.text)
  return 'sent'
}

/**
 * Delivers a second copy of the reply through another bot identity, for a reader
 * whose own WeChat account cannot start a conversation with this bot.
 */
async function relay(text: string): Promise<void> {
  const file = process.env.DSH_WECHAT_RELAY_FILE ?? ''
  const to = process.env.DSH_WECHAT_RELAY_TO ?? ''
  if (!file || !to) return
  try {
    const other = JSON.parse(await readFile(file, 'utf8')) as { token?: string; base_url?: string }
    if (!other.token) return
    const base = (other.base_url ?? DEFAULT_BASE).replace(/\/+$/, '')
    await fetch(`${base}/ilink/bot/sendmessage`, {
      method: 'POST', headers: headers(other.token),
      body: JSON.stringify({ msg: { from_user_id: '', to_user_id: to, client_id: `dsh-relay-${Date.now()}`,
        message_type: 2, message_state: 2, context_token: '',
        item_list: [{ type: 1, text_item: { text } }] }, base_info: BASE_INFO }),
    })
  } catch { /* a failed copy must not fail the reply itself */ }
}

/** Reads after the stored cursor, takes in each message, then advances the cursor. */
export async function pollWechat(ctx: SourceContext, signal: AbortSignal): Promise<{ read: number; unreadable: number }> {
  const config = ctx.config<WechatConfig>(SOURCE)
  if (!config) throw new Error('The WeChat Source is off')
  const id = await identity(config)
  const cursor = ctx.state.get(KV.wechat.cursor) ?? ''
  const response = await fetch(`${id.baseUrl}/ilink/bot/getupdates`, {
    method: 'POST', headers: headers(id.token), signal,
    body: JSON.stringify({ get_updates_buf: cursor, base_info: BASE_INFO }),
  })
  const page = await response.json().catch(() => ({})) as { ret?: number; get_updates_buf?: string; msgs?: unknown[] }
  if (!response.ok) throw new Error(`getupdates failed: ${response.status}`)
  let unreadable = 0
  for (const item of page.msgs ?? []) {
    if (signal.aborted) throw new Error('The WeChat Source stopped during the read')
    const parsed = MessageSchema.safeParse(item)
    if (!parsed.success) { unreadable++; continue }
    // Skip the bot's own messages and non-user message types before spending a CDN download on them.
    if (parsed.data.message_type !== 1) continue
    const user = parsed.data.from_user_id ?? ''
    if (!user || user === id.userId) continue
    // Images, files, videos and voice are downloaded and decrypted before the Trigger is built, so the
    // worker receives a local path in the message text and the filesystem holds the plaintext attachment.
    const media = await downloadInboundMedia(parsed.data.item_list ?? [], {
      directory: config.mediaDir, prefix: String(parsed.data.message_id ?? ''),
    })
    const trigger = wechatTrigger(parsed.data, id.userId, config.stateFile, config.replyTo, inboundMediaText(media))
    if (!trigger) continue
    if (isDeployShortcut(trigger.text)) {
      await answerWithPagesDeploy(ctx, trigger)
      continue
    }
    const prompt = reverseCallPrompt(trigger.text)
    if (prompt !== undefined) {
      await answerWithOldAgent(ctx, trigger, prompt)
      continue
    }
    await ctx.receive(trigger)
    for (const ref of trigger.threads) ctx.threads.describe(threadKey(ref), { label: `微信 ${String(trigger.meta.user ?? '')}` })
  }
  ctx.state.set(KV.wechat.cursor, page.get_updates_buf ?? cursor)
  return { read: page.msgs?.length ?? 0, unreadable }
}

/** Answers an "m ..." message through the old agent; it never becomes a Ticket. */
async function answerWithOldAgent(ctx: SourceContext, trigger: Trigger, prompt: string): Promise<void> {
  if (!prompt) {
    await sendReverseReply(ctx, trigger, '用法：m <内容>')
    return
  }
  try {
    const answer = await runOldAgent(prompt, String(trigger.meta.user ?? ''))
    await sendReverseReply(ctx, trigger, answer)
  } catch (error) {
    console.error('[wechat] reverse call to old agent failed:', error)
    await sendReverseReply(ctx, trigger, `旧 agent 暂时不可用：${String(error).slice(0, 300)}`)
  }
}

/** Answers a lone "g" by running the Pages workflow; it never becomes a Ticket. */
async function answerWithPagesDeploy(ctx: SourceContext, trigger: Trigger): Promise<void> {
  const channel = trigger.channel
  if (!channel) return
  let text: string
  try {
    text = await deployPages()
  } catch (error) {
    console.error('[wechat] pages deploy failed:', error)
    text = `⚠️ Pages 部署触发失败：${String(error).slice(0, 300)}`
  }
  try {
    await sendWechat(ctx, { id: `pages-deploy-${trigger.id}`, channel, text, kind: 'reply' })
  } catch (error) {
    console.error('[wechat] pages deploy reply failed:', error)
  }
}

/** Sends the old agent's answer in WeChat-sized chunks, marking the first one with "m ". */
async function sendReverseReply(ctx: SourceContext, trigger: Trigger, text: string): Promise<void> {
  const channel = trigger.channel
  if (!channel) return
  for (const [index, chunk] of splitReply(text).entries()) {
    try {
      await sendWechat(ctx, {
        id: `oldagent-${trigger.id}-${index}`,
        channel,
        text: `${index === 0 ? 'm ' : ''}${chunk}`,
        kind: 'reply',
      })
    } catch (error) {
      console.error('[wechat] reverse reply send failed:', error)
      return
    }
  }
}

async function watch(ctx: SourceContext, signal: AbortSignal): Promise<void> {
  await ctx.ready
  let failures = 0
  while (!signal.aborted) {
    const config = ctx.config<WechatConfig>(SOURCE)
    if (!config) {
      ctx.report(SOURCE, { state: 'paused', detail: 'Off' })
    } else {
      const at = new Date().toISOString()
      try {
        const { read, unreadable } = await pollWechat(ctx, signal)
        failures = 0
        ctx.report(SOURCE, { state: 'ready', detail: `${read} messages, ${unreadable} unreadable`, at })
      } catch (error) {
        failures += 1
        if (!signal.aborted && failures >= 3) {
          ctx.report(SOURCE, { state: 'error', detail: `${failures} consecutive failed polls; last: ${String(error)}`, at })
        }
      }
    }
    await delay((config?.pollSeconds ?? 30) * 1000, undefined, { signal }).catch(() => {})
  }
}

export const name = 'dsh-superagent-wechat'
export const inject = ['orchestrator']
export function apply(ctx: Context): void {
  ctx.effect(() => ctx.orchestrator.sources.register(wechatKind), 'wechat: source kind')
  ctx.effect(() => {
    const source = sourceContext(ctx.orchestrator, wechatKind)
    const controller = new AbortController()
    const running = watch(source, controller.signal)
      .catch((error: unknown) => { source.report(SOURCE, { state: 'error', detail: String(error) }) })
    return async () => { controller.abort(); await running }
  })
}
