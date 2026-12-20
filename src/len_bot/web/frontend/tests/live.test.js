// Run from the frontend directory with node --test tests/live.test.js
import assert from 'node:assert/strict'
import { mkdtemp, rm } from 'node:fs/promises'
import { after, test } from 'node:test'
import { clearImmediate, setImmediate } from 'node:timers'
import { setImmediate as tick } from 'node:timers/promises'
import { build } from 'vite'
import vue from '@vitejs/plugin-vue'
import { createRenderer, markRaw, reactive } from 'vue'
import { createI18n } from 'vue-i18n'
import { routeLocationKey, routerKey } from 'vue-router'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'

// Compile the real live tab and list, leaving out unrelated controls and message content.
const outDir = await mkdtemp('node_modules/live-test-')
after(() => rm(outDir, { recursive: true }))
await build({
  configFile: false,
  logLevel: 'error',
  plugins: [
    {
      name: 'stub-controls',
      load(id) {
        if (id.endsWith('.vue') && !/(LiveTab|VirtualList)\.vue$/.test(id))
          return '<script>export default { render: () => null }</script>'
      },
    },
    vue(),
  ],
  build: {
    outDir,
    lib: { entry: 'src/views/groups/live/LiveTab.vue', formats: ['es'], fileName: () => 'live.mjs' },
    rollupOptions: { external: /^(vue|@)/, output: { inlineDynamicImports: true } },
  },
})
const { default: LiveTab } = await import('../' + outDir + '/live.mjs')

// A four-row viewport. Deliver late measurements through the virtualizer's ResizeObserver.
class Box extends EventTarget {
  classList = { add() {}, remove() {} }
  ownerDocument = { defaultView: globalThis, body: { offsetHeight: 288 } }
  isConnected = true
  top = 0
  get scrollTop() {
    return this.top
  }
  set scrollTop(y) {
    this.top = Math.max(0, Math.min(y, this.scrollHeight - this.clientHeight))
  }
  clientHeight = 288
  offsetWidth = 600
  get offsetHeight() {
    return this.onScrollPassive ? this.clientHeight : 72
  }
  getAttribute(key) {
    return String(this[key])
  }
  getBoundingClientRect() {
    return {
      top:
        (parseFloat(this.style?.transform?.replace('translateY(', '')) || 0) -
        (this.parent?.parent?.scrollTop || 0),
    }
  }
  closest() {
    return null
  }
}
globalThis.Element = Box
globalThis.window = Object.assign(new EventTarget(), { innerHeight: 288, getComputedStyle: () => ({}) })
globalThis.ResizeObserver = class {
  constructor(callback) {
    this.callback = callback
  }
  observe(target) {
    target.resize = (blockSize) => this.callback([{ target, borderBoxSize: [{ blockSize }] }])
  }
  unobserve() {}
  disconnect() {}
}
globalThis.requestAnimationFrame = setImmediate
globalThis.cancelAnimationFrame = clearImmediate

async function settle() {
  for (let i = 0; i < 4; i++) await tick()
}

async function open(t, { cached, early } = {}) {
  let list
  const rows = []
  const { createApp } = createRenderer({
    createElement: () => markRaw(new Box()),
    createText: () => ({}),
    createComment: () => ({}),
    setElementText() {},
    insert(el, parent) {
      el.parent = parent
      if (el.height) parent.scrollHeight = el.height
    },
    parentNode: (el) => el.parent,
    nextSibling: () => null,
    remove() {},
    patchProp(el, key, _, value) {
      el[key] = value
      if (key === 'onScrollPassive') {
        list = el
        list.querySelector = (selector) => rows[Number(selector.match(/\d+/)[0])]
      }
      if (key === 'data-index') rows[value] = el
      if (key === 'style' && value?.height && !value.height.includes('%')) {
        el.height = parseFloat(value.height)
        if (el.parent) el.parent.scrollHeight = el.height
      }
    },
  })
  const requests = []
  const page = (start, count) => ({
    scene: 'demo',
    next_before: start ? 'older' : null,
    items: Array.from({ length: count }, (_, i) => ({
      type: 'message',
      message_seq: start + i,
      status: i === count - 1 ? 'received' : 'failed',
      sender: { uid: 'demo' },
    })),
  })
  t.mock.method(globalThis, 'fetch', async (url) => {
    if (!url.includes('/timeline')) return Response.json({ roles: [] })
    const older = url.includes('before=')
    requests.push(older ? 'older' : 'latest')
    return Response.json(older ? page(0, 8) : page(8, 8))
  })
  const queryClient = new QueryClient()
  if (cached)
    queryClient.setQueryData(['scene', 'demo', 'timeline'], { pages: [page(8, 7)], pageParams: [undefined] })
  const route = reactive({ query: {} })
  const app = createApp(LiveTab, { scene: 'demo', timeZone: 'UTC', persona: 'Demo' })
  app
    .use(VueQueryPlugin, { queryClient })
    .use(createI18n({ legacy: false, missingWarn: false, fallbackWarn: false }))
  app.provide(routeLocationKey, route).provide(routerKey, {})
  app.mount({})
  t.after(() => app.unmount())
  if (early) await tick()
  else await settle()
  return { list, rows, requests, route }
}

test('opening the timeline goes straight to the latest row without fetching history', async (t) => {
  const { list, requests } = await open(t)
  assert.equal(list.scrollTop, 288)
  list.onScrollPassive()
  assert.deepEqual(requests, ['latest'])
})

test('changing filters positions the existing list at the last matching row', async (t) => {
  const { list, route } = await open(t)
  list.scrollTop = 240
  list.onScrollPassive()
  route.query.filter = 'errors'
  await settle()
  assert.equal(list.scrollTop, 216)
  delete route.query.filter
  await settle()
  assert.equal(list.scrollTop, 288)
})

test('a cached timeline is refreshed once on open', async (t) => {
  const { requests, list } = await open(t, { cached: true })
  assert.deepEqual(requests, ['latest'])
  assert.equal(list.scrollTop, 288)
})

test('delayed row measurements still follow the bottom after the opening frames', async (t) => {
  const { list, rows } = await open(t)
  list.onScrollPassive()
  rows[7].resize(200)
  await settle()
  assert.equal(list.scrollTop, 416)
})

test('scrolling up before an image loads keeps the reader in history', async (t) => {
  const { list, rows, requests } = await open(t, { early: true })
  list.onWheelPassive({ deltaY: -48 })
  list.scrollTop = 240
  list.onScrollPassive()
  rows[7].resize(200)
  await settle()
  assert.equal(list.scrollTop, 240)
  assert.deepEqual(requests, ['latest'])
  list.scrollTop = 0
  list.onScrollPassive()
  await settle()
  assert.deepEqual(requests, ['latest', 'older'])
  assert.equal(list.scrollTop, 576)
})

for (const event of ['onPointerdownCapture', 'onKeydownCapture']) {
  test(event + ' lets the user expand a row without being pulled down', async (t) => {
    const { list, rows } = await open(t)
    list[event]()
    rows[7].resize(200)
    await settle()
    assert.equal(list.scrollTop, 288)
  })
}

test('PageUp during the opening frames cancels the pending pin', async (t) => {
  const { list } = await open(t, { early: true })
  list.onKeydownCapture({ key: 'PageUp' })
  list.scrollTop = 240
  list.onScrollPassive()
  await settle()
  assert.equal(list.scrollTop, 240)
})
