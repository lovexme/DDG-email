const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')
const html = fs.readFileSync(path.join(__dirname, '../duck_webui.html'), 'utf8')
function fixture() {
  const els = {}
  const reads = []
  const writes = []
  const ctx = vm.createContext({
    URLSearchParams, clearTimeout, setTimeout, confirm: () => true, esc: String,
    $: id => els[id] ||= {value:'', textContent:'', innerHTML:''},
    j: url => new Promise((resolve, reject) => reads.push({url, resolve, reject})),
    post: async (_url, body) => (writes.push(body), {ok:false}), pageBtns: () => '',
    toast: () => {}, refreshStats: () => {}
  })
  vm.runInContext(html.slice(html.indexOf('let addrState ='), html.indexOf('let editing =')), ctx)
  return {ctx, els, reads, writes}
}
test('latest address query owns result and deletion is limited to visible selections', async () => {
  const {ctx, els, reads, writes} = fixture()
  ctx.$('#addrSearch').value = 'first'
  const first = ctx.loadAddr()
  ctx.$('#addrSearch').value = 'second'
  const second = ctx.loadAddr()
  assert.match(reads[0].url, /search=first/)
  assert.match(reads[1].url, /search=second/)
  reads[1].resolve({ok:true,total:1,items:[{address:'new@example.invalid'}]})
  await second
  reads[0].resolve({ok:true,total:1,items:[{address:'old@example.invalid'}]})
  await first
  assert.match(els['#addrBody'].innerHTML, /new@example.invalid/)
  assert.doesNotMatch(els['#addrBody'].innerHTML, /old@example.invalid/)
  ctx.toggleAddrOne('old@example.invalid', true)
  ctx.toggleAddrOne('new@example.invalid', true)
  await ctx.addrDeleteSel()
  assert.equal(JSON.stringify(writes), '[{"addresses":["new@example.invalid"]}]')
})
test('failed refresh disables old selection and provides feedback', async () => {
  const {ctx, els, reads} = fixture()
  const load = ctx.loadAddr()
  reads[0].reject(Error('offline'))
  await load
  assert.equal(els['#addrDelete'].disabled, true)
  assert.match(els['#addrNotice'].textContent, /加载失败/)
})
test('address interface no longer calls the retired inbox endpoint', () => {
  assert.doesNotMatch(html, /\/api\/addresses\/[^\n]+\/inbox/)
  assert.doesNotMatch(html, /id="drawMails"/)
})

test('admin UI only references local archive and reversible cleanup endpoints', () => {
  assert.doesNotMatch(html, /setInterval\s*\(/)
  const routes = new Set(html.match(/\/api\/[a-z_/]+/g))
  assert.deepEqual(routes, new Set(['/api/addresses','/api/addresses/','/api/addresses/delete',
    '/api/accounts','/api/cleanup/options','/api/cleanup/preview','/api/cleanup/apply',
    '/api/cleanup/history','/api/cleanup/restore']))
})

test('used rows cannot be selected and deleted rows are read only', async () => {
  const {ctx, els, reads, writes} = fixture()
  const load = ctx.loadAddr()
  reads[0].resolve({ok:true, total:2, items:[
    {address:'old',used_for:'deleted:time'}, {address:'busy',used_for:'work'}
  ]})
  await load
  assert.equal(els['#addrAll'].disabled, true)
  assert.doesNotMatch(els['#addrBody'].innerHTML, /data-addr="old"|标记已用/)
  ctx.toggleAddrOne('busy', true)
  await ctx.addrDeleteSel()
  assert.equal(writes.length, 0)
})

test('editor prefills both fields and submits only the changed one with the original snapshot', async () => {
  const {ctx, els, reads, writes} = fixture()
  const load = ctx.loadAddr()
  reads[0].resolve({ok:true, total:1, items:[{address:'a',tags:'x',note:'keep'}]})
  await load
  ctx.$('#editor').showModal = () => {}
  vm.runInContext(html.slice(html.indexOf('let editing ='), html.indexOf("$('#metaForm').addEventListener")), ctx)
  ctx.editMeta('a')
  assert.equal(els['#editNote'].value, 'keep')
  assert.equal(els['#editTags'].value, 'x')
  els['#editTags'].value = 'changed'
  await ctx.saveMeta({preventDefault(){}})
  assert.deepEqual(JSON.parse(JSON.stringify(writes)), [
    {tags:'changed',expected_tags:'x',expected_note:'keep'}
  ])
  assert.match(els['#editorError'].textContent, /失败/)
})
