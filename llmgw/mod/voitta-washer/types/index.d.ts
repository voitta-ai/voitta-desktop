/** The animation's tick, one every 200 ms while a turn runs and the washer is on. */
export type Frame = number

declare module 'claude-code' {
  interface PluginState {
    'voitta-washer': { frame: Frame; on: boolean }
  }
}
