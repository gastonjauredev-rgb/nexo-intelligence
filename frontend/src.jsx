import React,{useState,useEffect,useRef} from 'react'
import {createRoot} from 'react-dom/client'
import '@fontsource-variable/manrope/index.css'
import {Activity, ArrowUpRight, Plus, Layers3, ShieldCheck, Server, Clock3, ChevronRight, X, Copy, Search, CircleCheck, CircleAlert, ArrowRight, Inbox} from 'lucide-react'
import './style.css'

const label={DONE:'Completado',FAILED:'Error',PENDING:'En cola',RUNNING:'En curso',AWAITING_APPROVAL:'Revisión',REJECTED:'Rechazado'}
const terminal = r=>['DONE','FAILED','REJECTED'].includes(r.status)
const uuid=/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i
async function api(path,data,key,inference){
  const headers={'Content-Type':'application/json'}
  if(inference) headers["X-Inference-Token"]=inference
  if(key) headers.Authorization='Bearer '+key
  const r=await fetch(path,{method:data?'POST':'GET',headers,body:JSON.stringify(data),cache:'no-store',redirect:'error',signal:AbortSignal.timeout(10000)})
  if(!r.ok){
    const location=r.headers.get('Location')?.split('/').pop()
    if(r.status===503 && uuid.test(location)) return {job_id:location}
    throw Error(({401:'Credencial inválida.',404:'No encontramos el análisis.',409:'La decisión ya no está disponible.',422:'Revisá los datos ingresados.',503:'Servicio temporalmente no disponible.'})[r.status]||'No se pudo completar la solicitud.')
  }
  if(path==="/ready")return r.headers.get("X-Inference-Mode")
  return r.json()
}
function Modal({close,title,children}){
  const ref=useRef()
  useEffect(()=>{ref.current.showModal()},[])
  return <dialog aria-label={title} ref={ref} onCancel={close}><div className="line"><h2>{title}</h2><button className="icon" aria-label="Cerrar" onClick={close}><X/></button></div>{children}</dialog>
}
function App(){
  const [paid,setPaid]=useState(false)
  const [ids,setIds]=useState([]),[rows,setRows]=useState([]),[mode,setMode]=useState('all')
  const [modal,setModal]=useState(''),[selected,select]=useState(''),[busy,setBusy]=useState(false)
  const [error,setError]=useState(''),[live,setLive]=useState(null),[titles,setTitles]=useState({})
  const [notice,setNotice]=useState(''),[tick,update]=useState(0)
  const current=rows.find(r=>r.job_id===selected)
  const waiting=rows.filter(r=>r.approval)
  const done=rows.filter(terminal)
  const visible=mode==='all'?rows:mode==='waiting'?waiting:done
  useEffect(()=>{
    let gone=false,timer
    async function refresh(){
      let delay=4000
      try{
        const profile=await api('/ready')
        if(!gone)setPaid(profile==='external')
        if(ids.length){
          const metrics=await api('/tasks/metrics',ids)
          const data=await Promise.all(ids.map(async (id,i)=>({...metrics[i],...await api('/tasks/'+id)})))
          if(!gone) setRows(data)
          if(data.some(r=>!terminal(r)))delay=1300
        }
        if(!gone)setLive(true)
      }catch{if(!gone)setLive(false)}
      if(!gone)timer=setTimeout(refresh,delay)
    }
    refresh()
    return ()=>{gone=true;clearTimeout(timer)}
  },[ids,tick])
  function open(name){setError('');setNotice('');setModal(name)}
  function remember(keys){
    setIds(prev=>[...new Set([...keys,...prev])].slice(0,100))
    setMode('all');open('')
  }
  async function submit(e){
    e.preventDefault()
    const form=e.currentTarget
    setBusy(true);setError('')
    try{
      if(modal==='create'){
        const tema=form.tema.value.trim()
        const datos=Object.fromEntries(['libres_gb','crecimiento_gb_dia','intervencion_dias'].map(k=>[k,Number(form.elements[k].value)]))
        if(paid&&!window.isSecureContext)throw Error("La inferencia requiere HTTPS o localhost.")
        const auth=form.elements.inference?.value
        if(auth)form.elements.inference.value=""
        const {job_id}=await api('/tasks',{tema,datos},null,auth)
        setTitles(prev=>({...prev,[job_id]:tema}));remember([job_id])
      }else if(modal==='find'){
        const keys=form.keysInput.value.trim().split(/[\s,]+/)
        if(keys.length>100||!keys.every(k=>uuid.test(k)))throw Error('Ingresá hasta 100 identificadores válidos.')
        await api('/tasks/metrics',keys);remember(keys)
      }else{
        if(!window.isSecureContext)throw Error('La revisión requiere HTTPS o localhost.')
        const key=form.credential.value
        form.credential.value=''
        await api('/tasks/'+selected+'/approval',{approved:e.nativeEvent.submitter.value==='yes'},key)
        update(t=>t+1);open('')
      }
    }catch(err){setError(err instanceof TypeError?'No hay conexión con la API.':err.message)}
    finally{setBusy(false)}
  }
  const external=rows.some(r=>r.mode!=='local')
  const price=n=>n==null?'Sin dato':'USD '+n.toFixed(external?8:2)
  const p95=done.map(r=>r.elapsed_ms).sort((a,b)=>a-b)[Math.ceil(done.length*.95)-1]
  const ms=n=>Number.isFinite(n)?Math.round(n).toLocaleString('es-UY')+' ms':'—'
  return <><header><div className="brand"><svg width="34" height="34" viewBox="0 0 36 36" aria-hidden="true"><path d="M3 31V5h7l16 17V5h7v26h-7L10 14v17z" fill="#29dba0"/><path d="M14 5h8v8zM14 23v8h8z" fill="#fff"/></svg>Nexo <span>Intelligence</span></div>
    <div className="tools"><span role="status" className={live?'online':'offline'}>{live===null?'Conectando':live?'API en línea':'Sin conexión'}</span><a href={'http://127.0.0.1:'+ (import.meta.env.VITE_PHOENIX_PORT||'6006')} aria-label="Abrir Phoenix" target="_blank" rel="noreferrer">Phoenix <ArrowUpRight size={16}/></a></div></header>
  <main>
    <section className="line title"><div><div className="eyebrow">OPERACIONES &nbsp; / &nbsp; ALMACENAMIENTO</div><h1>Panel de capacidad</h1></div>
    <button disabled={!live} className="primary" onClick={()=>open('create')}><Plus/> Nuevo análisis</button></section>
    <section className="summary">
      <div className="lead"><svg viewBox="0 0 300 160" preserveAspectRatio="none" aria-hidden="true">{Array.from({length:25},(_,i)=><path key={i} d={`M0 ${150+i*3} C 120 ${130-i*6}, 130 ${260-i*5}, 320 ${-20+i*6}`} stroke="#29dba0" opacity={.24+i*.018} fill="none"/>)}</svg><h3><Layers3/> Análisis</h3><strong>{ids.length}</strong><small>En esta vista</small></div>
      <div><h3><ShieldCheck/> Por revisar</h3><strong>{waiting.length}</strong><small>Riesgo crítico</small></div>
      <div><h3><Clock3/> Latencia p95</h3><strong>{ms(p95)}</strong><small>Incluye espera humana</small></div>
      <div><h3><Activity/> Costo estimado</h3><strong>{done.length?price(done.some(r=>r.estimated_usd==null)?null:done.reduce((a,r)=>a+r.estimated_usd,0)):'—'}</strong><small>{done.length} cierres · {external?'OpenAI':'modo local'}</small></div>
    </section>
    {live===false&&<p role="alert">No se pudo actualizar el panel. Reintentando… <button onClick={()=>{setIds([]);setRows([])}}>Limpiar vista</button></p>}
    <section className="panel"><div className="line filters"><nav>{[['all','Todos'],['waiting','En revisión'],['closed','Finalizados']].map(([key,name])=><button key={key} aria-pressed={mode===key} onClick={()=>setMode(key)}>{name}</button>)}</nav>
      <button className="quiet" onClick={()=>open('find')}><Search size={17}/> Buscar por ID</button></div>
      <div className="grid headings"><span>Análisis</span><span>Estado</span><span>Proceso</span><span>Latencia</span><span>{external?'Costo estimado':'Creación'}</span><span/></div>
      {visible.map(r=><button className="grid row" key={r.job_id} onClick={()=>{select(r.job_id);open('detail')}}>
        <span className="topic"><Server/><span>{titles[r.job_id]||'Volumen '+r.job_id.slice(0,8)}<small>{external? (r.input_tokens==null?'Consumo pendiente':r.input_tokens+' entrada · '+r.output_tokens+' salida'):r.job_id.slice(0,8)}</small></span></span>
        <span className={'badge '+r.status}>{r.approval?<CircleAlert/>:r.status==='DONE'?<CircleCheck/>:null}{label[r.status]}</span>
        <span>{ms(r.processing_ms)}</span><span>{terminal(r)?ms(r.elapsed_ms):'—'}</span><span>{external?price(r.estimated_usd):new Date(r.created_at).toLocaleTimeString('es-UY')}</span><ChevronRight size={17}/></button>)}
      {!visible.length&&<div className="empty"><Inbox/><h2>{ids.length&&!rows.length?'Actualizando…':'Sin análisis en esta vista'}</h2><p>Creá un análisis o recuperá uno con su identificador.</p></div>}
    </section>
    <footer>Vista temporal · Guardá los identificadores para recuperar tus análisis al volver.</footer>
  </main>
  {modal&&<Modal title={modal==='create'?'Nuevo análisis':modal==='find'?'Recuperar análisis':'Detalle del análisis'} close={()=>open('')}>
    <form onSubmit={submit}>
    {modal==='create'&&<><label>Tema<input name="tema" required maxLength="600" placeholder="Ej. Revisar capacidad del volumen de datos"/></label>
      {[['libres_gb','Espacio libre (GB)'],['crecimiento_gb_dia','Crecimiento diario (GB/día)'],['intervencion_dias','Intervención en (días)']].map(([k,n])=><label key={k}>{n}<input required type="number" step="any" min="0" name={k}/></label>)}
      {paid&&<label>Credencial de inferencia · una llamada a OpenAI<input name="inference" type="password" autoComplete="off" required/></label>}
      <button className="primary" disabled={busy}>{busy?'Enviando…':'Iniciar análisis'}<ArrowRight/></button></>}
    {modal==='find'&&<><label>Identificadores separados por coma<textarea required name="keysInput" rows="4"/></label><button className="primary" disabled={busy}>Recuperar</button></>}
    {modal==='detail'&&current&&<>
      <button aria-label="Copiar identificador" className="quiet copy" type="button" onClick={async()=>{try{await navigator.clipboard.writeText(selected);setNotice('ID copiado')}catch{setNotice('Seleccioná el ID para copiarlo')}}}>{selected}<Copy size={16}/></button>
      <small role="status">{notice}</small><h3>{label[current.status]}</h3>
      {external&&<p>{current.mode} · {price(current.estimated_usd)} · {current.input_tokens} tokens de entrada · {current.output_tokens} de salida</p>}
      <p>Cola {ms(current.queue_ms)} · Proceso {ms(current.processing_ms)} · Espera humana {ms(current.human_ms)}</p>
      {current.result&&<article>{current.result}</article>}
      {current.error&&<p role="alert">La ejecución falló ({current.error}).</p>}
      {current.approval&&<><div className="risk"><b>Riesgo crítico</b><p>Agotamiento en {current.approval.agotamiento_dias} días. Intervención en {current.approval.intervencion_dias} días. Faltante de {current.approval.faltante_gb} GB.</p></div>
      <label>Credencial de aprobación<input type="password" name="credential" onKeyDown={e=>{if(e.key==="Enter")e.preventDefault()}} required autoComplete="off"/></label>
      <div className="line"><button value="no" className="danger" disabled={busy}>Rechazar</button><button className="primary" value="yes" disabled={busy}>Aprobar</button></div></>}
    </>}
    {error&&<p role="alert">{error}</p>}
    </form></Modal>}</>
}
createRoot(document.getElementById('root')).render(<App/>)
