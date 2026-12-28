export type Index = {
  state: 'fresh' | 'stale' | 'not indexed' | 'not set up' | 'damaged'
  changed: number
  files: number
  updated: string | null
}

export type Task = {
  mimry: number
  grep: number
  answered: number
  edited: number
  hits: number
  query: string | null
  top: string[]
  context: string | null
}

// What `mimry stats --bar` prints.
export type Report = { root: string; index: Index; task: Task | null }

export type Page = { title: string; text: string; isMarkdown: boolean }

declare module 'claude-code' {
  interface PluginState {
    'mimry-bar': {
      report: Shaped<Report | null>
      work: string | null
      isOpen: boolean
      isHidden: boolean
      page: Page | null
    }
  }
}
