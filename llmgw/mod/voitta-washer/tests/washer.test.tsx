import { expect, test } from 'claude-code/testing'
import type { On } from 'claude-code'

const BAND = {
  plugin: 'voitta-washer',
  component: 'AbovePrompt',
  props: {
    hasSurvey: false,
    isCollapsed: false,
    isWorking: true,
    maxRows: 20,
    bodyColumns: 80,
    scroll: { offset: 0, bodyRows: 20 },
    view: {},
  },
} as const

/** The engine beneath the mod: a store, a session, and a band that draws nothing of its own. */
function engine(on: On, stored: Record<string, unknown> = {}) {
  const store = { ...stored }
  let ticking = 0
  on('command.register', () => ({ value: { command: 'washer' } }))
  on('session.start', (_$, e) => ({ cwd: e.cwd }))
  on('store.get', (_$, e) => ({ value: store[e.key] }))
  on('store.set', (_$, e) => {
    store[e.key] = e.value
    return { value: undefined }
  })
  on('clock.every', () => {
    ticking += 1
    return { value: undefined }
  })
  on('ui.render', ($, e) => {
    const { Text } = $.ui.resolve(e)

    return <Text>engine</Text>
  })
  return { store, ticks: () => ticking }
}

test('a fresh install draws nothing: the washer is off until asked', async ($, on) => {
  const eng = engine(on)
  await $.session.start({ cwd: '/', surface: 'vscode', isInteractive: true })

  const ui = await $.ui.mount({ ...BAND, surface: 'vscode' })
  expect(await ui.find({ type: 'Svg' })).toBeUndefined()
  expect((await ui.find({ type: 'Text' }))?.text).toBe('engine')
  await ui.unmount()

  const r = await $.command.run({ command: 'washer', args: '' })
  expect(r.text).toContain('The washer is off')
  expect(eng.store).toEqual({})
})

test('/washer on shows the machine and is remembered; /washer off hides it', async ($, on) => {
  const eng = engine(on)
  await $.session.start({ cwd: '/', surface: 'vscode', isInteractive: true })

  const turnedOn = await $.command.run({ command: 'washer', args: ' ON ' })
  expect(turnedOn.text).toContain('Washer on')
  expect(eng.store).toEqual({ on: true })

  const shown = await $.ui.mount({ ...BAND, surface: 'vscode' })
  expect(await ui_has(shown, 'Svg')).toBe(true)
  await shown.unmount()

  const terminal = await $.ui.mount({ ...BAND, surface: 'terminal', viewport: { columns: 100, rows: 40, isFullscreen: false } })
  expect((await terminal.find({ type: 'Text', text: /╭─+╮/ }))?.text).toContain('╭')
  await terminal.unmount()

  const turnedOff = await $.command.run({ command: 'washer', args: 'off' })
  expect(turnedOff.text).toBe('Washer off.')
  expect(eng.store).toEqual({ on: false })

  const hidden = await $.ui.mount({ ...BAND, surface: 'vscode' })
  expect(await ui_has(hidden, 'Svg')).toBe(false)
  await hidden.unmount()
})

test('a window started after another switched it on shows the machine', async ($, on) => {
  engine(on, { on: true })
  await $.session.start({ cwd: '/', surface: 'vscode', isInteractive: true })

  const ui = await $.ui.mount({ ...BAND, surface: 'vscode' })
  expect(await ui_has(ui, 'Svg')).toBe(true)
  await ui.unmount()
})

test('idle, nothing is drawn even when on', async ($, on) => {
  engine(on, { on: true })
  await $.session.start({ cwd: '/', surface: 'vscode', isInteractive: true })

  const ui = await $.ui.mount({ ...BAND, props: { ...BAND.props, isWorking: false }, surface: 'vscode' })
  expect(await ui_has(ui, 'Svg')).toBe(false)
  await ui.unmount()
})

async function ui_has(ui: { find: (q: { type: 'Svg' }) => Promise<unknown> }, type: 'Svg'): Promise<boolean> {
  return (await ui.find({ type })) !== undefined
}
