/** Reverse call: an "m ..." message is handed to the old WeChat agent (the wxbot DSH session). */
import { spawn } from 'node:child_process'

const DEFAULT_COMMAND = '/srv/wxbot/workspace/ops/oldagent.sh'
const DEFAULT_TIMEOUT_MS = 300_000

/**
 * Returns the prompt of an "m ..." message, or undefined when the message is not for the old agent.
 * "m" may be followed by a space or directly by Chinese text/punctuation ("m整理…", "m：…"),
 * which is how the main account usually types it. "m" alone returns an empty string so the
 * caller can answer with the usage hint.
 */
export function reverseCallPrompt(text: string): string | undefined {
  const match = /^m(?=\s|$|[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef:])/i.exec(text)
  if (!match) return undefined
  return text.slice(1).trim()
}

/** Runs one old-agent turn; resolves to its final answer and rejects with its diagnostics. */
export async function runOldAgent(prompt: string, user: string): Promise<string> {
  const command = process.env.DSH_OLD_AGENT_CMD || DEFAULT_COMMAND
  const timeoutMs = Number(process.env.DSH_OLD_AGENT_TIMEOUT_MS ?? DEFAULT_TIMEOUT_MS)
  return await new Promise<string>((resolve, reject) => {
    const child = spawn(command, ['--user', user], { stdio: ['pipe', 'pipe', 'pipe'], env: process.env })
    let stdout = ''
    let stderr = ''
    let settled = false
    let timer: NodeJS.Timeout | undefined
    const finish = (error: Error | undefined, answer?: string): void => {
      if (settled) return
      settled = true
      if (timer) clearTimeout(timer)
      if (error) reject(error)
      else resolve(answer ?? '')
    }
    timer = setTimeout(() => {
      child.kill('SIGKILL')
      finish(new Error(`old agent timed out after ${Math.round(timeoutMs / 1000)}s`))
    }, timeoutMs)
    child.stdout.setEncoding('utf8')
    child.stderr.setEncoding('utf8')
    child.stdout.on('data', (chunk: string) => { stdout += chunk })
    child.stderr.on('data', (chunk: string) => { stderr += chunk })
    child.on('error', error => finish(error))
    child.on('close', code => {
      const answer = stdout.trim()
      if (code === 0 && answer) finish(undefined, answer)
      else finish(new Error((stderr.trim() || `old agent exited with code ${code}`).slice(-600)))
    })
    try { child.stdin.end(prompt) } catch { /* the close/error handler reports the failure */ }
  })
}

/** Splits a long answer into WeChat-sized messages, preferring line boundaries. */
export function splitReply(text: string, size = 1700): string[] {
  const chunks: string[] = []
  let rest = text.trim()
  while (rest.length > size) {
    let cut = rest.lastIndexOf('\n', size)
    if (cut < Math.floor(size / 2)) cut = size
    chunks.push(rest.slice(0, cut).trim())
    rest = rest.slice(cut).trim()
  }
  if (rest) chunks.push(rest)
  return chunks
}
