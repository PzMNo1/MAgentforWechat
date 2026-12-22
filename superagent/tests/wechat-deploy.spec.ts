/** The lone "g" shortcut: it deploys Pages and never becomes a Trigger; any other text with a g stays a message. */
import { chmod, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, expect, it } from 'vitest'
import { isDeployShortcut } from '../src/sources/wechat-deploy.ts'
import { pollWechat } from '../src/sources/wechat.ts'

const user = 'wxid_example_user'
const realFetch = globalThis.fetch
const realPath = process.env.PATH
const directories: string[] = []

afterEach(async () => {
  globalThis.fetch = realFetch
  process.env.PATH = realPath
  delete process.env.GH_LOG
  delete process.env.GH_FAIL
  await Promise.all(directories.splice(0).map(directory => rm(directory, { recursive: true, force: true })))
})

/** A temp gh on PATH: it logs every call, succeeds for `workflow run`, and reports one finished successful run. */
async function fakeGh(): Promise<{ log: string }> {
  const directory = await mkdtemp(join(tmpdir(), 'wechat-deploy-'))
  directories.push(directory)
  const bin = join(directory, 'bin')
  await mkdir(bin)
  const log = join(directory, 'gh.log')
  const gh = join(bin, 'gh')
  await writeFile(gh, `#!/bin/sh
printf '%s\\n' "$*" >> "$GH_LOG"
if [ "$1 $2" = "workflow run" ]; then
  if [ "\${GH_FAIL:-}" = "1" ]; then echo "HTTP 403: Resource not accessible by integration" >&2; exit 1; fi
  exit 0
fi
if [ "$1 $2" = "run list" ]; then
  printf '[{"status":"completed","conclusion":"success","url":"https://github.com/PzMNo1/PzMCiphertool/actions/runs/123","createdAt":"%s","event":"workflow_dispatch"}]\\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  exit 0
fi
echo "unexpected gh call: $*" >&2
exit 1
`)
  await chmod(gh, 0o755)
  process.env.PATH = `${bin}:${realPath ?? ''}`
  process.env.GH_LOG = log
  return { log }
}

/** A WeChat Source context whose long poll returns one message text and whose replies are captured. */
async function source(text: string) {
  const directory = await mkdtemp(join(tmpdir(), 'wechat-deploy-state-'))
  directories.push(directory)
  const stateFile = join(directory, 'wechat.json')
  await writeFile(stateFile, JSON.stringify({ token: 'test-token', base_url: 'https://wechat.test', bot_id: 'bot-1' }))
  const sent: { msg: { item_list: { text_item: { text: string } }[] } }[] = []
  const received: { text: string }[] = []
  const described: unknown[] = []
  globalThis.fetch = (async (url: string, init: { body: string }) => {
    const body = JSON.parse(init.body) as { msg?: unknown }
    if (String(url).endsWith('/ilink/bot/getupdates')) {
      return {
        ok: true, status: 200,
        json: async () => ({
          ret: 0, get_updates_buf: 'cursor-test',
          msgs: [{ message_id: 9001, from_user_id: user, message_type: 1, context_token: 'ctx-test',
            item_list: [{ type: 1, text_item: { text } }] }],
        }),
      }
    }
    if (String(url).endsWith('/ilink/bot/sendmessage')) {
      sent.push(body as { msg: { item_list: { text_item: { text: string } }[] } })
      return { ok: true, status: 200, json: async () => ({ ret: 0 }) }
    }
    throw new Error(`unexpected fetch ${url}`)
  }) as typeof fetch
  const cursor = new Map<string, string>()
  const ctx = {
    config: () => ({ stateFile, users: [{ id: user, listen: 'all' }], replyTo: '', relayStateFile: '', relayTo: '',
      mediaDir: directory, pollSeconds: 30 }),
    state: { get: (key: string) => cursor.get(key), set: (key: string, value: string) => cursor.set(key, value) },
    receive: (trigger: { text: string }) => { received.push(trigger) },
    threads: { describe: (key: string, description: string) => described.push({ key, description }) },
    ready: Promise.resolve(),
    report: () => {},
  }
  return { ctx, sent, received, described }
}

it('matches only a whole message of one letter g', () => {
  for (const text of ['g', ' g ', '\ng\n']) expect(isDeployShortcut(text)).toBe(true)
  for (const text of ['', 'gg', 'G', 'good', 'g g', 'g!', '发个 g', 'm g']) expect(isDeployShortcut(text)).toBe(false)
})

it('runs the Pages workflow for a lone g, replies with the site, and starts no Ticket', async () => {
  const { log } = await fakeGh()
  const { ctx, sent, received, described } = await source('g')
  const result = await pollWechat(ctx as never, new AbortController().signal)
  expect(received).toHaveLength(0)
  expect(described).toHaveLength(0)
  expect(sent).toHaveLength(1)
  expect(sent[0]!.msg.item_list[0]!.text_item.text).toContain('https://pzmno1.github.io/PzMCiphertool/')
  const calls = (await readFile(log, 'utf8')).trim().split('\n')
  expect(calls[0]).toBe('workflow run pages.yml --ref main --repo PzMNo1/PzMCiphertool')
  expect(result.read).toBe(1)
}, 20_000)

it('leaves a message that merely contains a g as an ordinary message', async () => {
  const { log } = await fakeGh()
  const { ctx, sent, received } = await source('gg')
  await pollWechat(ctx as never, new AbortController().signal)
  expect(received).toHaveLength(1)
  expect(received[0]!.text).toBe('gg')
  expect(sent).toHaveLength(0)
  await expect(readFile(log, 'utf8')).rejects.toThrow()
}, 20_000)

it('replies with the gh error when the workflow cannot be triggered', async () => {
  await fakeGh()
  process.env.GH_FAIL = '1'
  const { ctx, sent, received } = await source('g')
  await pollWechat(ctx as never, new AbortController().signal)
  expect(received).toHaveLength(0)
  expect(sent).toHaveLength(1)
  expect(sent[0]!.msg.item_list[0]!.text_item.text).toContain('Pages 部署触发失败')
  expect(sent[0]!.msg.item_list[0]!.text_item.text).toContain('403')
}, 20_000)
