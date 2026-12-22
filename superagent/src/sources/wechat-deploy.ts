/** The "g" deploy shortcut: a message that is only one letter g runs the Pages workflow and reports its result. */
import { execFile } from 'node:child_process'

const REPO = 'PzMNo1/PzMCiphertool'
const WORKFLOW = 'pages.yml'
const REF = 'main'
const SITE = 'https://pzmno1.github.io/PzMCiphertool/'
const ACTIONS = `https://github.com/${REPO}/actions/workflows/${WORKFLOW}`
const CALL_TIMEOUT_MS = 30_000
const POLL_MS = 4_000
const WAIT_MS = 150_000

/**
 * True only when the whole message is a single letter g. Anything else that merely contains a g
 * ("gg", "good", "g g", "g!") stays an ordinary message, so it can never deploy by accident.
 */
export function isDeployShortcut(text: string): boolean {
  return text.trim() === 'g'
}

interface WorkflowRun {
  status: string
  conclusion: string | null
  url: string
  createdAt: string
  event: string
}

/** Runs one gh call and resolves with its stdout; a failed call rejects with gh's own message. */
function gh(args: string[]): Promise<string> {
  return new Promise((resolve, reject) => {
    execFile('gh', args, { timeout: CALL_TIMEOUT_MS, maxBuffer: 4 * 1024 * 1024 }, (error, stdout, stderr) => {
      if (error) reject(new Error((stderr || error.message).trim().slice(0, 400)))
      else resolve(stdout)
    })
  })
}

const wait = (ms: number): Promise<void> => new Promise(resolve => setTimeout(resolve, ms))

/** Triggers the Pages workflow on main, waits for the run it started, and returns the line to reply with. */
export async function deployPages(): Promise<string> {
  const started = Date.now()
  await gh(['workflow', 'run', WORKFLOW, '--ref', REF, '--repo', REPO])
  let run: WorkflowRun | undefined
  let listError = ''
  while (Date.now() - started < WAIT_MS) {
    await wait(POLL_MS)
    try {
      const listed = JSON.parse(await gh(['run', 'list', '--workflow', WORKFLOW, '--repo', REPO, '--limit', '10',
        '--json', 'status,conclusion,url,createdAt,event'])) as WorkflowRun[]
      // The run this dispatch started is the earliest one that appeared after the call; older runs stay out.
      run = listed.filter(item => item.event === 'workflow_dispatch' && Date.parse(item.createdAt) >= started - 2_000)
        .sort((a, b) => Date.parse(a.createdAt) - Date.parse(b.createdAt))[0]
      listError = ''
      if (run?.status === 'completed') break
    } catch (error) {
      listError = String(error)
    }
  }
  if (!run) {
    return listError
      ? `🚀 Pages 部署已触发，但查询运行状态失败：${listError}\n${ACTIONS}`
      : `🚀 Pages 部署已触发，但暂时查不到运行记录：${ACTIONS}`
  }
  if (run.status !== 'completed') return `🚀 Pages 部署已触发，仍在进行：${run.url}`
  if (run.conclusion === 'success') return `✅ Pages 已更新：${SITE}`
  return `⚠️ Pages 部署未成功（${run.conclusion ?? 'unknown'}）：${run.url}`
}
