// The prototype's CSS is the source of truth for the theme, font stacks, and density.
export function designTokens(read) {
  const base = read('base.css')
  function vars(css, selector) {
    const start = css.indexOf(selector + ' {')
    if (start === -1) throw new Error('Missing CSS rule ' + selector)
    return Object.fromEntries(
      [...css.slice(start, css.indexOf('}', start)).matchAll(/--([\w-]+):\s*([^;]+);/g)].map(
        ([, k, value]) => [k, value.replace(/\s+/g, ' ').trim()]
      )
    )
  }
  const normal = vars(base, ':root')
  const dark = { ...normal, ...vars(base, ":root[data-theme='dark']") }
  const compact = vars(base, ":root[data-density='compact']")
  const windows = vars(read('panels.css'), ":root[data-os='windows']")
  const colors = (obj) => Object.fromEntries(Object.entries(obj).filter(([, v]) => /^(#|rgba?\()/.test(v)))
  const depth = (theme) => ({ card: theme.shadow, raised: theme.lift, dialog: theme.modal })
  const values = (vars) => ({ row: parseInt(vars.row), control: parseInt(vars.ctrl) })
  return {
    name: 'Lite Loop',
    revision: '2.0',
    units: { sizes: 'CSS px', motion: 'ms' },
    colors: { light: colors(normal), dark: colors(dark) },
    shadows: { light: depth(normal), dark: depth(dark) },
    fonts: { mac: normal.sans, windows: windows.sans, mono: normal.mono },
    typography: [
      { name: '页面标题', size: 25, weight: 600 },
      { name: '区域标题', size: 16, weight: 600 },
      { name: '行标题', size: 14, weight: 600 },
      { name: '正文', size: 14, weight: 400 },
      { name: '说明与操作', size: 13, weight: 400 },
      { name: '元信息', size: 12, weight: 400 },
    ],
    spacing: [4, 8, 12, 16, 20, 24, 32],
    radius: {
      windowsButton: 6,
      macButton: parseInt(normal.rsm),
      surface: parseInt(normal.r),
      overview: 15,
      dialog: 16,
    },
    density: { normal: values(normal), compact: values(compact), wideNormalRow: 66, coarseTarget: 44 },
    layout: {
      max: parseInt(normal.max),
      gutter: normal.gutter,
      navigationColumns: ['minWidth', 'maxWidthInclusive', 'inlineWidth'],
      navigation: [
        [0, 720, 0],
        [721, 1020, 62],
        [1021, 1130, 187],
        [1131, 1290, 202],
        [1291, 1549, parseInt(normal.sideW)],
        [1550, null, 242],
      ],
      navigationOverlay: 248,
      collapsed: 64,
      drawer: { min: 440, max: 580, viewportFraction: 0.37 },
      readingDrawer: { max: 920, viewportFraction: 0.94 },
      focusReading: {
        max: 1180,
        viewportFraction: 0.96,
        heightFraction: 0.94,
        fullScreenUntil: 740,
        measureEm: 42,
        lineHeight: 1.95,
        fontSizes: [14, 16, 19],
        initialSize: 16,
      },
      focusRing: 2,
    },
    motion: { control: 140, dialog: 180, drawer: 200, reduce: 0 },
    contrastPairs: [
      ['标题', 'ink', 'bg'],
      ['正文', 'body', 'card'],
      ['辅助文字', 'sub', 'side'],
      ['主按钮', 'on-solid', 'solid'],
      ['执行中', 'link', 'bluebg'],
      ['待合基线', 'violet', 'violetbg'],
      ['待规划', 'teal', 'tealbg'],
      ['待我确认', 'amber', 'amberbg'],
      ['有阻塞', 'red', 'redbg'],
      ['已核实', 'green', 'greenbg'],
    ],
  }
}
