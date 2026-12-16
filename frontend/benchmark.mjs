import {chromium} from 'playwright'
import {fileURLToPath} from 'node:url'
import assert from 'node:assert/strict'

const base = new URL(process.env.PE7_URL)
assert.equal(base.hostname, '127.0.0.1')
const browser = await chromium.launch()
try {
  const page = await browser.newPage({viewport:{width:1480,height:1050}})
  await page.goto(base.origin+'/ui/')
  await page.getByText('Buscar por ID').click()
  await page.getByRole('textbox').fill(process.env.PE7_IDS)
  await page.getByRole('button',{name:'Recuperar'}).click()
  await page.locator('.row').nth(4).waitFor()
  await page.evaluate(()=>document.fonts.ready)
  assert.equal(await page.getByText(/entrada · .*salida/).count(),5)
  await page.screenshot({path:fileURLToPath(new URL('../screenshots/external.png', import.meta.url)),fullPage:true})
} finally {
  await browser.close()
}
