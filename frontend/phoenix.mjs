// Ejecutar únicamente con el proyecto de prueba y la muestra de verify_pe7.py.
import {chromium} from 'playwright'
import {readFile} from 'node:fs/promises'
import {fileURLToPath} from 'node:url'
import assert from 'node:assert/strict'

const base = new URL(process.env.PE7_PHOENIX_URL)
assert.equal(base.hostname, '127.0.0.1')
const report = JSON.parse(process.env.PE7_REPORT ||
  await readFile(new URL('../PE7-evidence.json', import.meta.url), 'utf8'))
async function data(path) {
  const response = await fetch(new URL('/v1/'+path, base), {redirect:'error'})
  assert.ok(response.ok)
  return (await response.json()).data
}
const project = (await data('projects')).find(p=>p.name==='nexo-pe7')
assert.ok(project)
const spans = await data('projects/nexo-pe7/spans?limit=1000')
assert.equal(new Set(report.traces.map(t=>t.trace_id)).size, 5)
for (const trace of report.traces) {
  const group = spans.filter(s=>s.context.trace_id===trace.trace_id)
  assert.equal(group.length, trace.count)
  assert.deepEqual([...new Set(group.map(s=>s.name))].sort(), trace.nodes)
}
const prefix = process.env.NEXO_FINAL === '1' ? 'final-' : ''
const external = report.samples[0].mode !== 'local'
const browser = await chromium.launch()
try {
  const page = await browser.newPage({viewport:{width:1540,height:1120}})
  await page.route('**/*', route=>new URL(route.request().url()).origin===base.origin
    ? route.continue() : route.abort())
  for (const action of (external ? ['approve','reject','llm'] : ['approve','reject'])) {
    const sample = report.traces.find(t=>t.nodes.includes('HITL.'+(action==='llm'?'approve':action)))
    assert.ok(sample.nodes.includes('HITL.interrupt'))
    assert.equal(sample.nodes.includes('sintesis'), action!=='reject')
    assert.equal(sample.nodes.includes('ARQ.resume'), action!=='reject')
    await page.goto(new URL('/projects/'+project.id+'/traces/'+sample.trace_id,base).href)
    const decision = page.getByText(action==='llm'?'OpenAI · clasificación':'HITL.'+action,{exact:true}).first()
    await decision.waitFor()
    const attempt = action==='llm'?'OpenAI · clasificación':action==='approve' ? 'ARQ.resume' : 'HITL.reject'
    await page.getByText(attempt,{exact:true}).first().click()
    await page.mouse.move(0,0)
    await page.waitForLoadState('networkidle')
    await decision.evaluate(el=>el.scrollIntoView({block:'center',behavior:'instant'}))
    await page.evaluate(()=>document.fonts.ready)
    await page.screenshot({
      path:fileURLToPath(new URL('../screenshots/'+prefix+'phoenix-'+(external?'external-':'')+action+'.png',import.meta.url)),
      animations:'disabled'
    })
  }
} finally {
  await browser.close()
}
