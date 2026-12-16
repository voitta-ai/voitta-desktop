import { atom, read, update } from 'claude-code'
import type { Hook, Register, Timer } from 'claude-code'

const frame = atom({ plugin: 'voitta-washer', key: 'frame' } as const, 0)
// Whether the machine is shown. Off until the person says `/washer on`; the
// choice is kept for every window in `$.store`, and read again as a turn starts.
const shown = atom({ plugin: 'voitta-washer', key: 'on' } as const, false)
const STORE_KEY = 'on'

type Run = { text: string; color?: string }
type Cell = { ch: string; color?: string }

const SPIN = ['◴', '◷', '◶', '◵']

// --- The small machine, for a short terminal -------------------------------

const SMALL_DRUM = ['◴≈≈', '≈◷≈', '≈≈◶', '≈◵≈']
const SMALL_ROWS = 6
const SMALL_COLUMNS = 9

const small = (n: number): Run[][] =>
  [
    '╭───────╮',
    `│▫▫   ${n % 2 === 0 ? '◉' : '○'} │`,
    '│ ╭───╮ │',
    `│ │${SMALL_DRUM[n % SMALL_DRUM.length]}│ │`,
    '│ ╰───╯ │',
    '╰───────╯',
  ].map(text => [{ text }])

// --- The big machine ---------------------------------------------------------

const BIG_ROWS = 11
const BIG_COLUMNS = 20 // 19 drawn, one to shake in

// One cycle: wash, then spin. In ticks of 200 ms.
const WASH = 50
const CYCLE = 70

// The window is 4 rows by 13 columns; its top and bottom rows are narrower.
const WINDOW_COLUMNS = 13
const NARROW_FROM = 2
const NARROW_TO = 10

// Where the laundry goes round, [row, column], clockwise.
const ORBIT: [number, number][] = [
  [0, 6],
  [0, 9],
  [1, 11],
  [2, 11],
  [3, 9],
  [3, 6],
  [3, 3],
  [2, 1],
  [1, 1],
  [0, 3],
]

const LAUNDRY: Cell[] = [
  { ch: '▓', color: 'red' },
  { ch: '▚', color: 'yellow' },
  { ch: '▞', color: 'magenta' },
  { ch: '▒', color: 'green' },
]

const WATER = 'cyan'

const water = (row: number, column: number, n: number): Cell => {
  if (row === 0) {
    // Air above the water line, with suds drifting through it.
    const isBubble = (column * 5 + n * 3) % 11 === 0
    return isBubble ? { ch: n % 2 === 0 ? '°' : 'o', color: WATER } : { ch: ' ' }
  }
  if (row === 1) {
    return { ch: '≈~~≈'.charAt((column + n) % 4), color: WATER }
  }
  return { ch: (column * 3 + n) % 7 === 0 ? '~' : '≈', color: WATER }
}

const drumWindow = (n: number): Cell[][] => {
  const tick = n % CYCLE
  const isSpinning = tick >= WASH
  const grid: Cell[][] = []

  for (let row = 0; row < 4; row += 1) {
    const cells: Cell[] = []
    for (let column = 0; column < WINDOW_COLUMNS; column += 1) {
      cells.push(
        isSpinning
          ? { ch: (row + column + n) % 5 === 0 ? '·' : ' ', color: WATER }
          : water(row, column, n),
      )
    }
    grid.push(cells)
  }

  // Tumbling slowly in the wash, flung round in the spin.
  const step = isSpinning ? n * 2 : Math.floor(n / 2)
  LAUNDRY.forEach((item, index) => {
    const at = (step + Math.floor((index * ORBIT.length) / LAUNDRY.length)) % ORBIT.length
    const spot = ORBIT[at]
    const cells = spot === undefined ? undefined : grid[spot[0]]
    if (spot !== undefined && cells !== undefined) {
      cells[spot[1]] = item
    }
  })

  return grid
}

// Joins neighbouring cells of one color into a run.
const runs = (cells: Cell[]): Run[] => {
  const out: Run[] = []
  for (const cell of cells) {
    const last = out[out.length - 1]
    if (last !== undefined && last.color === cell.color) {
      last.text += cell.ch
    } else {
      out.push({ text: cell.ch, color: cell.color })
    }
  }
  return out
}

const big = (n: number): Run[][] => {
  const tick = n % CYCLE
  const isSpinning = tick >= WASH
  const stage = isSpinning ? 2 : tick < WASH / 2 ? 0 : 1
  const light = (index: number): Run =>
    index === stage
      ? { text: n % 4 < 3 ? '●' : '○', color: 'green' }
      : { text: index < stage ? '●' : '○' }
  const grid = drumWindow(n)
  const narrow = (row: number): Run[] => runs((grid[row] ?? []).slice(NARROW_FROM, NARROW_TO + 1))

  return [
    [{ text: '╭─────────────────╮' }],
    [
      { text: '│ ▬▬▬   ' },
      light(0),
      { text: ' ' },
      light(1),
      { text: ' ' },
      light(2),
      { text: '   ' },
      { text: SPIN[Math.floor(n / (isSpinning ? 1 : 4)) % SPIN.length] ?? '', color: 'yellow' },
      { text: ' │' },
    ],
    [{ text: '├─────────────────┤' }],
    [{ text: '│    ▄▄▀▀▀▀▀▄▄    │' }],
    [{ text: '│  ▄▀' }, ...narrow(0), { text: '▀▄  │' }],
    [{ text: '│ █' }, ...runs(grid[1] ?? []), { text: '█ │' }],
    [{ text: '│ █' }, ...runs(grid[2] ?? []), { text: '█ │' }],
    [{ text: '│  ▀▄' }, ...narrow(3), { text: '▄▀  │' }],
    [{ text: '│    ▀▀▄▄▄▄▄▀▀    │' }],
    [{ text: '╰─────────────────╯' }],
    [{ text: '  ▀▀           ▀▀  ' }],
  ]
}

// --- The drawn machine, for the VS Code panel ---------------------------------
// The panel has no fixed-width grid to draw characters on, so it gets a vector
// drawing that animates by itself: 10 s of wash, then 4 s of spin, as above.

const SVG_WIDTH = 132
const SVG_HEIGHT = 150

const MACHINE_SVG = `<svg xmlns="http://www.w3.org/2000/svg" width="${SVG_WIDTH}" height="${SVG_HEIGHT}" viewBox="0 0 132 150">
<defs>
  <clipPath id="glass"><circle cx="66" cy="88" r="33"/></clipPath>
  <linearGradient id="body" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="#f4f6f8"/><stop offset="1" stop-color="#cfd5dc"/>
  </linearGradient>
  <radialGradient id="drum" cx="0.5" cy="0.5" r="0.5">
    <stop offset="0" stop-color="#2b3440"/><stop offset="1" stop-color="#141a21"/>
  </radialGradient>
</defs>
<g>
  <animateTransform attributeName="transform" type="translate" dur="14s" repeatCount="indefinite"
    calcMode="discrete"
    values="0 0;0 0;-1.5 0;1.5 0;-1.5 0;1.5 0;-1.5 0;1.5 0;-1.5 0;1.5 0;-1.5 0;1.5 0;-1.5 0;1.5 0;-1.5 0;1.5 0;-1.5 0;1.5 0;-1.5 0;1.5 0;0 0"
    keyTimes="0;0.71;0.72;0.735;0.75;0.765;0.78;0.795;0.81;0.825;0.84;0.855;0.87;0.885;0.9;0.915;0.93;0.945;0.96;0.975;0.99"/>
  <rect x="22" y="140" width="16" height="7" rx="2" fill="#5d6570"/>
  <rect x="94" y="140" width="16" height="7" rx="2" fill="#5d6570"/>
  <rect x="8" y="4" width="116" height="138" rx="9" fill="url(#body)" stroke="#7d8692" stroke-width="2"/>
  <line x1="9" y1="36" x2="123" y2="36" stroke="#9aa3ae" stroke-width="1.5"/>
  <rect x="17" y="13" width="30" height="14" rx="3" fill="#dfe4e9" stroke="#8d96a1"/>
  <rect x="23" y="18" width="18" height="3" rx="1.5" fill="#8d96a1"/>
  <circle cx="60" cy="20" r="3.5" fill="#35c46b"/>
  <circle cx="72" cy="20" r="3.5" fill="#35c46b">
    <animate attributeName="fill" dur="14s" repeatCount="indefinite" calcMode="discrete"
      values="#aab2bc;#35c46b;#aab2bc;#35c46b;#aab2bc;#35c46b;#35c46b" keyTimes="0;0.07;0.14;0.21;0.28;0.35;0.5"/>
  </circle>
  <circle cx="84" cy="20" r="3.5" fill="#aab2bc">
    <animate attributeName="fill" dur="14s" repeatCount="indefinite" calcMode="discrete"
      values="#aab2bc;#35c46b;#aab2bc;#35c46b;#aab2bc;#35c46b" keyTimes="0;0.71;0.77;0.83;0.89;0.95"/>
  </circle>
  <g>
    <animateTransform attributeName="transform" type="rotate" dur="14s" repeatCount="indefinite"
      values="0 106 20;360 106 20;1440 106 20" keyTimes="0;0.71;1"/>
    <circle cx="106" cy="20" r="8.5" fill="#f0c53a" stroke="#a8861c" stroke-width="1.5"/>
    <line x1="106" y1="20" x2="106" y2="13.5" stroke="#5a4708" stroke-width="2" stroke-linecap="round"/>
  </g>
  <circle cx="66" cy="88" r="43" fill="#bfc6ce" stroke="#737c88" stroke-width="2"/>
  <circle cx="66" cy="88" r="36" fill="#8b949f"/>
  <circle cx="66" cy="88" r="33" fill="url(#drum)"/>
  <g clip-path="url(#glass)">
    <g>
      <animate attributeName="opacity" dur="14s" repeatCount="indefinite" values="1;1;0;0;1" keyTimes="0;0.69;0.74;0.97;1"/>
      <path fill="#2aa7d8" fill-opacity="0.85" d="M-14 84 q10 -7 20 0 t20 0 t20 0 t20 0 t20 0 t20 0 t20 0 t20 0 V130 H-14 Z">
        <animateTransform attributeName="transform" type="translate" dur="1.6s" repeatCount="indefinite" values="0 0;-40 0"/>
      </path>
      <path fill="#7fd4f2" fill-opacity="0.55" d="M-14 90 q10 6 20 0 t20 0 t20 0 t20 0 t20 0 t20 0 t20 0 t20 0 V130 H-14 Z">
        <animateTransform attributeName="transform" type="translate" dur="2.3s" repeatCount="indefinite" values="-40 0;0 0"/>
      </path>
      <circle cx="52" cy="80" r="2.2" fill="none" stroke="#d8f3fc">
        <animate attributeName="cy" dur="1.9s" repeatCount="indefinite" values="82;62"/>
        <animate attributeName="opacity" dur="1.9s" repeatCount="indefinite" values="1;0"/>
      </circle>
      <circle cx="78" cy="80" r="1.6" fill="none" stroke="#d8f3fc">
        <animate attributeName="cy" dur="2.6s" repeatCount="indefinite" values="84;64"/>
        <animate attributeName="opacity" dur="2.6s" repeatCount="indefinite" values="1;0"/>
      </circle>
      <circle cx="66" cy="80" r="1.2" fill="none" stroke="#d8f3fc">
        <animate attributeName="cy" dur="1.4s" repeatCount="indefinite" values="80;66"/>
        <animate attributeName="opacity" dur="1.4s" repeatCount="indefinite" values="1;0"/>
      </circle>
    </g>
    <g>
      <animateTransform attributeName="transform" type="rotate" dur="14s" repeatCount="indefinite"
        values="0 66 88;720 66 88;4320 66 88" keyTimes="0;0.71;1"/>
      <path d="M60 64 q10 -6 16 2 q-2 9 -12 8 q-8 -3 -4 -10z" fill="#e5484d"/>
      <path d="M88 84 q6 8 -1 15 q-9 2 -11 -7 q3 -8 12 -8z" fill="#f2c230"/>
      <path d="M62 104 q9 4 5 13 q-9 5 -15 -2 q0 -9 10 -11z" fill="#b04ad8"/>
      <path d="M42 80 q8 -4 12 4 q-1 9 -9 9 q-8 -4 -3 -13z" fill="#3fbf6f"/>
    </g>
    <g opacity="0">
      <animate attributeName="opacity" dur="14s" repeatCount="indefinite" values="0;0;1;1;0" keyTimes="0;0.71;0.75;0.96;1"/>
      <g fill="#bfeaf9">
        <animateTransform attributeName="transform" type="rotate" dur="0.5s" repeatCount="indefinite" values="0 66 88;360 66 88"/>
        <circle cx="66" cy="59" r="1.5"/><circle cx="92" cy="74" r="1.2"/><circle cx="92" cy="102" r="1.5"/>
        <circle cx="66" cy="117" r="1.2"/><circle cx="40" cy="102" r="1.5"/><circle cx="40" cy="74" r="1.2"/>
      </g>
    </g>
    <path d="M44 70 q8 -14 24 -15" fill="none" stroke="#ffffff" stroke-opacity="0.35" stroke-width="3" stroke-linecap="round"/>
  </g>
  <circle cx="66" cy="88" r="33" fill="none" stroke="#4d5661" stroke-width="2"/>
  <rect x="106" y="82" width="5" height="12" rx="2" fill="#737c88"/>
</g>
</svg>`

type Engine = Parameters<Hook<'command.run'>>[0]

// One window's: the tick while a turn runs and the washer is on.
let timer: Timer | undefined
let isTurnRunning = false

function stop(): void {
  timer?.cancel()
  timer = undefined
}

function start($: Engine): void {
  stop()
  timer = $.clock.every(200, () => {
    void update($, frame, n => (n + 1) % (CYCLE * 1000))
  })
}

async function setShown($: Engine, isOn: boolean): Promise<void> {
  await update($, shown, () => isOn)
  if (isOn && isTurnRunning) {
    start($)
  } else {
    stop()
  }
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'washer',
      description: 'Show a washing machine while Claude works',
      argumentHint: '[on | off]',
      immediate: true,
    })
    await setShown($, (await $.store.get(STORE_KEY)) === true)

    return next(e)
  })

  on('command.run', { command: 'washer' }, async ($, e) => {
    const arg = e.args.trim().toLowerCase()
    if (arg !== 'on' && arg !== 'off') {
      const isOn = (await $.store.get(STORE_KEY)) === true
      return { text: `The washer is ${isOn ? 'on' : 'off'}. Use /washer on or /washer off.` }
    }

    const isOn = arg === 'on'
    await $.store.set(STORE_KEY, isOn)
    await setShown($, isOn)

    return {
      text: isOn
        ? 'Washer on: the machine runs by the prompt while Claude works, in every window.'
        : 'Washer off.',
    }
  })

  on('turn.start', async ($, e, next) => {
    if (e.agentId === undefined) {
      isTurnRunning = true
      // Another window may have switched it since this one last looked.
      await setShown($, (await $.store.get(STORE_KEY)) === true)
    }

    return next(e)
  })

  on('turn.complete', ($, e, next) => {
    if (e.agentId === undefined) {
      isTurnRunning = false
      stop()
    }

    return next(e)
  })

  // Where nothing draws beside the prompt (the terminal's classic layout, the
  // VS Code panel): the machine at the right end of the band above the prompt.
  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const hasBesidePrompt =
      e.surface === 'desktop' || (e.surface === 'terminal' && e.viewport?.isFullscreen !== false)
    if (!e.props.isWorking || e.props.hasSurvey || hasBesidePrompt || e.surface === 'mobile') {
      return next(e)
    }
    if (!(await read($, shown))) {
      return next(e)
    }

    const { maxRows, bodyColumns } = e.props

    // The editor's panel: the drawing, which animates without a redraw.
    if (e.surface === 'vscode') {
      const { Box, Svg } = $.ui.resolve(e)
      return (
        <Box flexDirection="row" justifyContent="flex-end" flexGrow={1}>
          <Svg
            source={MACHINE_SVG}
            alt="A washing machine, running while Claude works"
            width={SVG_WIDTH}
            height={SVG_HEIGHT}
          />
        </Box>
      )
    }

    const isBig = maxRows >= BIG_ROWS && bodyColumns >= BIG_COLUMNS
    const isSmall = maxRows >= SMALL_ROWS && bodyColumns >= SMALL_COLUMNS
    if (!isBig && !isSmall) {
      return next(e)
    }

    const { Box, Text } = $.ui.resolve(e)
    const n = await read($, frame)
    const rows = isBig ? big(n) : small(n)
    const shake = isBig && n % CYCLE >= WASH ? n % 2 : 0

    return (
      <Box mono width={bodyColumns} justifyContent="flex-end">
        <Box flexDirection="column" marginRight={shake}>
          {rows.map(row => (
            <Box>
              {row.map(run => (
                <Box width={run.text.length}>
                  <Text color={run.color}>{run.text}</Text>
                </Box>
              ))}
            </Box>
          ))}
        </Box>
      </Box>
    )
  })

  on('ui.render', { component: 'BesidePrompt' }, async ($, e, next) => {
    if (!e.props.isWorking || !(await read($, shown))) {
      return next(e)
    }

    const { Box, Text } = $.ui.resolve(e)
    const n = await read($, frame)
    const { floatRows, floatColumns, maxColumns } = e.props
    const isBig = floatRows >= BIG_ROWS && floatColumns >= BIG_COLUMNS
    const isSmall = floatRows >= SMALL_ROWS && floatColumns >= SMALL_COLUMNS

    // No room to float over the transcript: one small glyph beside the prompt.
    if (!isBig && !isSmall) {
      return maxColumns < 3 ? next(e) : <Text>[{SPIN[n % SPIN.length]}]</Text>
    }

    const rows = isBig ? big(n) : small(n)
    // The spin shakes the big machine a column side to side.
    const shake = isBig && n % CYCLE >= WASH ? n % 2 : 0

    return (
      <Box width={0}>
        <Box mono position="absolute" anchor="above" right={shake} flexDirection="column">
          {rows.map(row => (
            <Box>
              {row.map(run => (
                <Box width={run.text.length}>
                  <Text color={run.color}>{run.text}</Text>
                </Box>
              ))}
            </Box>
          ))}
        </Box>
      </Box>
    )
  })
}
