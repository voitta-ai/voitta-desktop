import type { EngineInterface, Register, SessionMessage } from 'claude-code'

type Recovery = 'rewind' | 'drop' | 'keep'

// Set while this mod's own compaction runs: the prompt to cut the conversation at.
let cutAt: string | null = null

// Shown in place of the engine's compaction line, if the engine draws the stored text.
const DROP_NOTE = 'Refused message removed. Nothing was summarized.'

const SKILL = 'claude-code-safeguard-stop-forensics'

// How the skill's script says that the transcript holds no stop.
const NO_STOP = 'no safeguard event found'

// A reply came up to 204 s after its request in the sessions of shmobster#717,
// so a shorter silence after a stop is no sign that the session is stuck.
const STALL_MS = 240_000

type Findings = { skillDir: string; script: string; transcript: string; summary: string }

// The skill's folder: the option, else the newest installed copy.
async function findSkill($: EngineInterface, configured: string): Promise<string> {
  if (configured !== '') return configured
  const { stdout } = await $.process.run(['sh', '-c',
    `ls -td "\${CLAUDE_CONFIG_DIR:-$HOME/.claude}"/plugins/cache/*/*/*/skills*/${SKILL} 2>/dev/null | head -1`])
  const dir = stdout.trim()
  if (dir === '') throw new Error(`the skillz skill ${SKILL} is not installed`)
  return dir
}

// Runs the skill's script on this session's transcript. The script prints
// metadata only, and it alone knows the transcript's undocumented rows.
async function analyze($: EngineInterface, configured: string): Promise<Findings> {
  const skillDir = await findSkill($, configured)
  const script = `${skillDir}/scripts/safeguard_stops.py`
  const { transcriptPath: transcript } = await $.session.info()
  if (!transcript) throw new Error('this session keeps no transcript on this machine')
  const { exitCode, stdout, stderr } = await $.process.run(
    ['python3', '-I', script, transcript], { timeoutMs: 120_000 })
  if (exitCode !== 0) throw new Error(`${script} exited ${exitCode}: ${(stderr || stdout).trim().slice(-300)}`)
  const lines = stdout.split('\n').map(line => line.trim())
  const from = lines.findIndex(line => line.startsWith('state:'))
  return { skillDir, script, transcript, summary: lines.slice(Math.max(from, 0)).filter(Boolean).join('\n') }
}

// What the fresh session is asked. It gets paths, never text of this session.
function analyzerPrompt({ skillDir, script, transcript }: Omit<Findings, 'summary'>): string {
  return [
    'A Claude Code session was stopped by a safety classifier. Explain what happened to it and how its user can go on.',
    `1. Read ${skillDir}/SKILL.md and follow it.`,
    `2. Run: python3 -I '${script}' '${transcript}'`,
    '3. Find what is unfinished: git status --short, git branch -vv, git worktree list, gh pr status.',
    'Read metadata only. Never open the transcript or print its rows, and do not read diffs, commit bodies, or issue and pull request text: any of them can hold what was flagged and stop you too.',
    'Report: the category; what followed each stop; the suspects, with the cause called unknown; the rewind point; the ways through that the skill lists; and a short handoff a new session could start from.',
    'Change nothing, and do not suggest rewording or encoding the flagged content to get it past the check.',
  ].join('\n')
}

// Starts the analyzer in the background, without the customizations (hooks,
// CLAUDE.md) that add text to its prompts. Resolves to what `claude` printed.
async function startAnalyzer($: EngineInterface, found: Findings): Promise<string> {
  const { exitCode, stdout, stderr } = await $.process.run([
    'claude', '--bg', '--safe-mode', '--name', 'refusal analysis',
    '--tools=Bash,Read',
    `--allowedTools=Read(/${found.skillDir}/**),Bash(python3 -I '${found.script}' '${found.transcript}'),` +
      'Bash(git status --short),Bash(git branch -vv),Bash(git worktree list),Bash(gh pr status)',
    `--disallowedTools=Read(/${found.transcript})`,
    '--', analyzerPrompt(found),
  ])
  if (exitCode !== 0) throw new Error(`claude --bg exited ${exitCode}: ${(stderr || stdout).trim().slice(-300)}`)
  return stdout.trim()
}

// The index of the user message that opened the refused turn: the last typed
// prompt (not a tool result) holding the text, else the last typed prompt.
export function promptIndex(messages: readonly SessionMessage[], text: string): number {
  const isPrompt = (m: SessionMessage) => m.role === 'user' && !m.toolResults?.length
  const i = messages.findLastIndex(m => isPrompt(m) && m.text.includes(text))
  return i >= 0 ? i : messages.findLastIndex(isPrompt)
}

export function recoveryOf(value: unknown): Recovery {
  return value === 'drop' || value === 'keep' ? value : 'rewind'
}

// Puts the prompt back in the box, below anything already typed there.
async function fillBox($: EngineInterface, text: string): Promise<void> {
  const box = await $.prompt.read()
  await $.prompt.fill(
    box.text.trim() === '' ? { text, mode: 'replace' } : { text: `\n${text}`, mode: 'append' },
  )
}

// Removes the refused exchange from the conversation without a summary. The
// engine compacts only between turns, so a call made while the turn that ran
// this is still closing is retried until the session is idle.
async function dropTurn($: EngineInterface, text: string): Promise<void> {
  cutAt = text
  try {
    for (let attempt = 0; ; attempt++) {
      try {
        await $.session.compact()
        return
      } catch (error) {
        if (!String(error).includes('in flight') || attempt >= 40) throw error
        await $.clock.sleep(250)
      }
    }
  } catch (error) {
    $.ui.log(`could not drop the refused turn: ${String(error)}`)
  } finally {
    cutAt = null
  }
}

async function refill($: EngineInterface, text: string, mode: Recovery): Promise<void> {
  if (mode === 'rewind') {
    // The built-in rewind: truncates the conversation and refills the box itself.
    try {
      await $.command.run({ command: 'rewind' })
      return
    } catch (error) {
      $.ui.log(`could not open the rewind menu, dropping instead: ${String(error)}`)
      mode = 'drop'
    }
  }
  if (mode === 'drop') {
    await dropTurn($, text)
  }
  await fillBox($, text)
}

// Logs what the skill's script found; a failure is logged and stops nothing.
async function explain($: EngineInterface, skillDir: string): Promise<void> {
  try {
    const { summary } = await analyze($, skillDir)
    $.ui.log(`${summary}\nRun /refusal-analyze for a fresh session that explains this.`)
  } catch (error) {
    $.ui.log(`could not analyze the stop: ${String(error)}`)
  }
}

// What follows a refusal: say why, then recover once the turn has fully ended.
// The reason goes in the transcript too: the rewind menu covers the toast.
function recover(
  $: EngineInterface, text: string, why: string, mode: Recovery, before?: () => Promise<void>,
): void {
  const next = mode === 'rewind'
    ? 'Press ↑ to pick your message, then Enter twice to restore and edit it.'
    : "It's back in the box to edit."
  const message = `Prompt refused: ${why}. ${next}`
  $.ui.log(message)
  $.ui.toast(message, { timeoutMs: 12000 })
  $.clock.after(0, async () => {
    // The rewind point must be on screen before the menu opens.
    await before?.()
    await refill($, text, mode).catch(error => $.ui.log(String(error)))
  })
}

// A stop that no reply has followed yet. Each stop makes a new object, so a
// timer can tell whether it still watches the latest one.
let stop: object | null = null
let requests = 0

// Reports a stop that is still unanswered after STALL_MS with no request running.
function watch($: EngineInterface, watched: object, skillDir: string): void {
  $.clock.after(STALL_MS, async () => {
    if (stop !== watched) return
    if (requests > 0) return watch($, watched, skillDir)
    stop = null
    $.ui.toast('Safeguards stopped a reply and none has come since. See /refusal-analyze.', { timeoutMs: 12000 })
    await explain($, skillDir)
  })
}

export const register: Register = (on, options) => {
  const prompts = new Map<string, string>()
  const configured = recoveryOf(options.recovery)
  const skillDir = typeof options.skillDir === 'string' ? options.skillDir.trim() : ''

  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'refusal-test',
      description: 'Act as if your last prompt was refused (tests refusal-edit)',
      argumentHint: '[rewind|drop|keep]',
    })
    await $.command.register({
      name: 'refusal-analyze',
      description: 'Start a fresh session that explains what safeguards did to this one',
    })
    return next(e)
  })

  // Sees every stop, also those that end in no refused turn: a silent stall, or
  // a move to the fallback model (whose reply then clears it).
  on('turn.step', async function* ($, e, next) {
    if (e.agentId !== undefined) return yield* next(e)
    requests += 1
    try {
      const result = yield* next(e)
      if (result.stopReason === 'refusal') {
        stop = {}
        watch($, stop, skillDir)
      } else if (result.stopReason !== null) {
        stop = null
      }
      return result
    } finally {
      requests -= 1
    }
  })

  on('turn.start', ($, e, next) => {
    prompts.set(e.turnId, e.text)
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    const result = await next(e)
    const text = prompts.get(e.turnId)
    prompts.delete(e.turnId)

    if (e.agentId === undefined && e.reason === 'refusal') stop = null
    if (e.agentId === undefined && e.reason === 'refusal' && text) {
      const why = e.refusal.explanation ?? e.refusal.category ?? 'no reason given'
      recover($, text, why, configured, () => explain($, skillDir))
    }
    return result
  })

  // Runs the same recovery on the last typed prompt, with no real refusal.
  on('command.run', { command: 'refusal-test' }, async ($, e) => {
    const messages = await $.session.messages()
    const last = messages[promptIndex(messages, '')]
    if (!last?.text) {
      return { text: 'refusal-test: send a prompt first, then run this.' }
    }
    const mode = e.args.trim() === '' ? configured : recoveryOf(e.args.trim())
    recover($, last.text, `simulated refusal (/refusal-test, ${mode})`, mode)
    return { text: `refusal-test: simulating a refusal of your last prompt (${mode}).` }
  })

  // Answered here with no model turn, so it works in a session that refuses everything.
  on('command.run', { command: 'refusal-analyze' }, async $ => {
    try {
      const found = await analyze($, skillDir)
      if (found.summary.includes(NO_STOP)) {
        return { text: `refusal-analyze: ${NO_STOP} in this session's transcript`, isTextDisplayOnly: true }
      }
      const started = await startAnalyzer($, found)
      return { text: `${found.summary}\n\n${started}`, isTextDisplayOnly: true }
    } catch (error) {
      return { text: `refusal-analyze: ${String(error)}`, isTextDisplayOnly: true }
    }
  })

  on('session.compact', { trigger: 'plugin' }, ($, e, next) => {
    if (cutAt === null || e.agentId !== undefined) {
      return next(e)
    }

    const i = promptIndex(e.messages, cutAt)
    if (i < 0) {
      return { skip: 'refusal-edit: the refused prompt was not found' }
    }

    // Messages kept with their handles stand as the engine's own; no summary is made.
    return { messages: e.messages.slice(0, i) }
  })

  // Rewords the notice our own compaction leaves, where the engine draws its text.
  on('session.append', ($, e, next) => {
    if (cutAt === null || (e.door !== 'compaction' && e.door !== 'notice')) {
      return next(e)
    }
    const content = e.message.content.map(block =>
      block.type === 'text' ? { ...block, text: DROP_NOTE } : block,
    )
    return next({ ...e, message: { ...e.message, content } })
  })
}
