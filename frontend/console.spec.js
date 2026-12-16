import {test,expect} from '@playwright/test'

const base=process.env.PE7_URL

test('teclado, diálogo accesible y navegación móvil',async({page})=>{
  await page.setViewportSize({width:360,height:760})
  const create=page.getByRole('button',{name:'Nuevo análisis'})
  await create.focus()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('dialog',{name:'Nuevo análisis'})).toBeVisible()
  await expect(page.getByLabel('Tema')).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(create).toBeFocused()
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy()
})

test('Swagger documenta ambos contratos de aprobación',async({page})=>{
  await page.goto(base+'/docs')
  await expect(page.locator('.swagger-ui .opblock')).toHaveCount(7,{timeout:15000})
  for (const path of ['/tasks/{id}/approve','/tasks/{id}/approval']){
    await expect(page.locator('.opblock-summary-path').filter({hasText:path})).toHaveCount(1)
  }
})
test.beforeEach(async({page})=>{
  await page.goto(base+'/ui/')
  await expect(page.getByText('API en línea')).toBeVisible()
})

test('muestra concurrente, latencia y costos reales',async({page})=>{
  await page.getByText('Buscar por ID').click()
  await page.getByRole('textbox').fill(process.env.PE7_IDS)
  await page.getByRole('button',{name:'Recuperar'}).click()
  await expect(page.locator('.row')).toHaveCount(5)
  await expect(page.locator('.DONE')).toHaveCount(4)
  await expect(page.getByText('USD 0.00')).toBeVisible()
  await expect(page.locator('.summary')).toContainText('ms')
  await page.evaluate(()=>document.fonts.ready)
  await page.screenshot({path:'../screenshots/metrics.png',fullPage:true})
  await page.setViewportSize({width:390,height:844})
  await expect(page.locator('.row')).toHaveCount(5)
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy()
  await page.screenshot({path:'../screenshots/mobile.png',fullPage:true})
  await page.locator('.DONE').first().click()
  await expect(page.locator('article')).toContainText('GB')
})

for(const action of ['Aprobar','Rechazar']){
  test('crear y '+action,async({page})=>{
    await page.getByText('Nuevo análisis').click()
    await page.getByLabel('Tema').fill('Evaluar almacenamiento')
    for(const [i,value] of ['120','15','10'].entries())
      await page.getByRole('spinbutton').nth(i).fill(value)
    await page.getByText('Iniciar análisis').click()
    await page.locator('.AWAITING_APPROVAL').click()
    await expect(page.locator('.risk')).toContainText('30 GB')
    await expect(page.locator('article')).toHaveCount(0)
    if(action==='Aprobar') await page.screenshot({path:'../screenshots/review.png'})
    const field=page.getByLabel('Credencial de aprobación')
    await field.fill('invalida')
    await page.getByRole('button',{name:action}).click()
    await expect(page.getByRole('alert')).toContainText('Credencial inválida')
    await expect(field).toHaveValue('')
    await field.fill(process.env.PE7_TEST_KEY)
    await page.getByRole('button',{name:action}).click()
    await expect(page.locator(action==='Aprobar'?'.DONE':'.REJECTED')).toHaveCount(1)
    expect(await page.evaluate(()=>localStorage.length+sessionStorage.length)).toBe(0)
  })
}
