import {useEffect, useLayoutEffect, useRef, useState} from 'react';
import {editPlan, type Editor} from './raceEditor';
import {DisplaySettings} from './DisplaySettings';
import {RadioVolume} from './RadioVolume';
import {Diagnostics} from './WeekendPanels';
import {operateTool, screenOrder, screens, type Screen} from './screens';
import type {Action, Frame, UdpInfo} from './timing';

type WheelAction = Action | Screen | 'nextScreen' | 'previousScreen';
export type UdpAction = WheelAction;
const labels: Record<WheelAction,string> = {...screens, previousScreen:'Previous screen', nextScreen:'Next screen', up:'Move up', down:'Move down', left:'Decrease', right:'Increase', ok:'Confirm', back:'Cancel'};
const shortcuts: Record<string,WheelAction> = {'1':'A','2':'B','[':'previousScreen',']':'nextScreen',ArrowUp:'up',ArrowDown:'down',ArrowLeft:'left',ArrowRight:'right',Enter:'ok',Escape:'back'};
const storageKey = 'pitwall.sdl.bindings';
type Bindings = Record<string,WheelAction>;
const udpBindings: Record<string,UdpAction> = {
  'udp/1':'previousScreen', 'udp/2':'nextScreen', 'udp/4':'back',
  'udp/5':'up', 'udp/6':'down', 'udp/7':'left', 'udp/8':'right', 'udp/9':'ok',
};
function validBindings(value:unknown): Bindings {
  if (!value || typeof value !== 'object') return {};
  return Object.fromEntries(Object.entries(value).filter(([,v])=>Object.hasOwn(labels,v)));
}
function readBindings(legacy?:Record<string,string>): Bindings {
  const saved = localStorage.getItem(storageKey);
  return validBindings(saved ? JSON.parse(saved) : legacy);
}

export function canInteract(status:string) {
  return ['Demo','Live','Paused','Stale data','UDP disconnected','Last recording','Replay'].includes(status);
}

export function useRaceControls(frame:Frame|null, status:string, send:(data:object)=>boolean, udp:UdpInfo|null,idleKeys:string[],replay:boolean,
  role:'dashboard'|'monitor'|'ddu'='dashboard', handleDduAction?:(action:UdpAction)=>boolean) {
  const ready=role==='ddu' ? (status==='Live' || status==='Demo') && !frame?.paused && !frame?.raceFinished : canInteract(status);
  const initial = role==='ddu' || (replay && role!=='monitor') ? 'B' : 'A';
  const [tab,setTab] = useState<Screen>(initial);
  const raceScreen = useRef<'A'|'B'>(initial);
  const [editor,setEditor] = useState<Editor>({cursor:0});
  const [mapping,setMapping] = useState(false);
  const [target,setTarget] = useState<WheelAction|null>(null);
  const [bindings,setBindings] = useState<Bindings>(()=>{try{return readBindings();}catch{return {};}});
  const [feedback,setFeedback] = useState('');
  const [direct,setDirect] = useState(()=>localStorage.getItem('pitwall.liveInput')==='direct');
  const liveInput = !replay && status!=='Demo';
  const useUdp = role==='ddu' || (liveInput && !direct);
  function switchInput(value:boolean) {
    localStorage.setItem('pitwall.liveInput',value?'direct':'udp');
    setDirect(value); listen(null);
  }
  const state = useRef({tab,editor,target});
  const lastToken = useRef<string | undefined>(undefined);
  const lastPhase = useRef('');
  const initialized = useRef(false);
  const directionCursor = useRef<Frame['session']|null>(null);
  function update(e:Editor) {state.current.editor = e; setEditor(e);}
  function navigate(t:Screen) {
    if (t==='A' || t==='B') raceScreen.current=t;
    state.current.tab = t;
    setTab(t);
  }
  function act(action:UdpAction) {
    if (role==='monitor') return;
    if (handleDduAction?.(action)) return;
    if (mapping || document.querySelector('dialog[open], #race-menu:popover-open')) return;
    if (action==='A' || action==='B' || action==='analysis') {navigate(action); return;}
    const current = state.current.tab;
    if (action==='nextScreen' || action==='previousScreen') {
      const step=action==='nextScreen'?1:-1;
      navigate(screenOrder[(screenOrder.indexOf(current)+step+screenOrder.length)%screenOrder.length]);
      return;
    }
    if (current!=='A' && current!=='B') {
      if (action==='back') navigate(raceScreen.current);
      else operateTool(action);
      return;
    }
    if(replay){
      if(action==='back') navigate('analysis');
      else operateTool(action,current==='B'?':is(.replay-tools,.plan-comparison)':'.replay-tools');
      return;
    }
    if (!ready || !frame || !frame.cars[frame.player] || state.current.tab!=='B') return;
    choose(action);
  }
  function choose(action:Action) {
    if (!ready || !frame) return;
    const result = editPlan(state.current.editor,action,frame);
    update(result.editor);
    requestAnimationFrame(()=>document.querySelector('.race-strategy :is(button[aria-pressed="true"],button[data-current="true"])')?.scrollIntoView({block:'nearest'}));
    if (result.confirm && !send({type:'confirm',token:frame.token,planId:frame.forecast?.plans[state.current.editor.cursor]?.id,replaceFuture:!!result.replaceFuture,...result.confirm}))
      update({cursor:0,message:'연결 대기 · 적용 실패'});
  }
  function listen(t:WheelAction|null) {state.current.target=t; setTarget(t);}
  function save(next:Bindings) {
    try {
      localStorage.setItem(storageKey,JSON.stringify(next)); setBindings(next); setFeedback('매핑 저장됨');
    } catch {setFeedback('브라우저 저장소에 매핑을 저장할 수 없음');}
    listen(null);
  }
  function wheelKey(key:string) {
    if (role==='monitor') return;
    if (key.startsWith('udp/') !== useUdp) return;
    if (mapping) {
      const action=state.current.target;
      if (action && !useUdp) save({...bindings,[key]:action});
      return;
    }
    const action=(useUdp ? udpBindings : bindings)[key];
    if (useUdp && role!=='ddu' && (action==='nextScreen' || action==='previousScreen')) return;
    if (action) act(action);
  }
  useLayoutEffect(()=>{idleKeys.forEach(wheelKey);},[idleKeys]);
  useLayoutEffect(()=>{
    if (!frame) return;
    if (lastToken.current !== frame.token) {
      lastToken.current = frame.token;
      const phase = frame.session + ':' + frame.mode;
      if (lastPhase.current !== phase) update({cursor:0});
      lastPhase.current = phase;
    }
    if (frame.directionMode && frame.forecast?.recommended && directionCursor.current!==frame.session) {
      directionCursor.current=frame.session;
      const slot=frame.forecast.plans.findIndex(p=>p.id===(frame.activeDirection ?? frame.forecast?.recommended));
      if (slot>=0) update({cursor:slot});
    }
    if (!initialized.current) {
      initialized.current=true;
      try {setBindings(readBindings(frame.wheel?.bindings));}
      catch {setBindings(validBindings(frame.wheel?.bindings));setFeedback('저장 매핑 읽기 실패 · 기본 매핑 사용');}
    }
    frame.wheel?.keys.forEach(wheelKey);
  },[frame]); // Process each received batch once, including several edges between snapshots.
  useEffect(()=>{
    if (role==='monitor') return;
    function onKey(e:KeyboardEvent) {
      if (mapping || document.querySelector('dialog[open], #race-menu:popover-open') || e.altKey || e.ctrlKey || e.metaKey) return;
      if (e.target instanceof HTMLInputElement && e.target.type!=='range' && e.key!=='Escape') return;
      const action = shortcuts[e.key];
      const current=state.current.tab;
      if (!action) return;
      const navigation=action==='A' || action==='B' || action==='previousScreen' || action==='nextScreen';
      if (!navigation && ((!replay && current==='A') || (current==='analysis' && action!=='back') ||
        (!replay && current==='B' && e.target instanceof HTMLSelectElement))) return;
      if (e.key==='Enter' && e.target instanceof HTMLElement && e.target.matches('summary,button:focus-visible')) return;
      e.preventDefault();
      if (!replay && (action==='up' || action==='down')) {
        if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
      }
      if (!e.repeat) act(action);
    }
    window.addEventListener('keydown',onKey);
    return ()=>window.removeEventListener('keydown',onKey);
  });
  return {tab,navigate,ready,editor,select:(cursor:number, action?:'open')=>{
    update({cursor});
    if (action==='open') choose('ok');
  },act,
    openSettings:()=>{listen(null);setFeedback('');setMapping(true);}, dialog:mapping && <SettingsDialog udp={udp} status={status} device={frame?.wheel?.device}
      liveInput={liveInput} useUdp={useUdp} switchInput={switchInput} bindings={bindings} target={target} listen={listen} feedback={feedback}
      clear={a=>save(Object.fromEntries(Object.entries(bindings).filter(([,v])=>v!==a)))}
      close={()=>{setMapping(false);listen(null);document.getElementById('race-menu-button')?.focus();}}/>};
}

function SettingsDialog({udp,status,device,liveInput,useUdp,switchInput,bindings,target,listen,feedback,clear,close}: {
  liveInput:boolean; useUdp:boolean; switchInput:(direct:boolean)=>void;
  udp:UdpInfo|null; status:string; device?:string; bindings:Bindings; target:WheelAction|null; listen:(a:WheelAction|null)=>void;
  feedback:string; clear:(a:WheelAction)=>void; close:()=>void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [diagnostics,showDiagnostics]=useState(false);
  useEffect(()=>{ref.current?.showModal();},[]);
  return <dialog ref={ref} className="wheel-dialog" aria-label="Settings" onCancel={e=>{e.preventDefault();ref.current?.close();}} onClose={close}>
    <div className="settings-heading"><h2>Settings</h2><button aria-pressed={diagnostics} onClick={()=>{listen(null);showDiagnostics(!diagnostics);}}>
      {diagnostics?'Back to settings':'Diagnostics'}</button></div>
    {diagnostics ? <section aria-label="Diagnostics"><h3>Diagnostics</h3>{udp ? <dl className="metric-list">{Object.entries({Address:udp.address,Status:udp.status,Format:udp.format || '—',Accepted:udp.accepted,Rejected:udp.rejected,'Timing age':udp.ageMs==null?'—':udp.ageMs+' ms','Recording drops':udp.recordDropped??0,'Recording error':udp.recordError || '—',Error:udp.error || '—'}).map(([k,v])=><div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}</dl> : status==='Demo'?<Diagnostics status={status}/>:<p>{status} · Live UDP diagnostics unavailable</p>}</section> : <div className="settings-sections"><div className="settings-display"><DisplaySettings/><section><h3>Race radio</h3><p>랩마다 보노가 다음 피트 랩과 타이어를 알려줘. 전략이 바뀌면 같은 랩에도 알려줘.</p><RadioVolume/></section></div>
    {liveInput && <label>Live input <select value={useUdp?'udp':'direct'} onChange={e=>switchInput(e.target.value==='direct')}>
      <option value="udp">In-game UDP Actions</option><option value="direct">Direct wheel</option></select></label>}
    {!useUdp && <details onToggle={e=>{if(!e.currentTarget.open) listen(null);}}><summary>Direct wheel bindings</summary><p>{device || '휠 상태 대기'}</p>{Object.entries(labels).map(([id,label])=>{const action=id as WheelAction;
      return <div key={id} className="wheel-row"><b>{label}</b>
        <span>{Object.entries(bindings).filter(([,a])=>a===action).map(([k])=>k.split('/').pop()).join(', ') || 'Unassigned'}</span>
        <button aria-label={'Bind '+label} onClick={()=>listen(action)}>Bind</button>
        <button aria-label={'Clear '+label} onClick={()=>clear(action)}>Clear</button></div>;})}
    <p lang="ko" role="status">{target ? labels[target]+' · 다이얼을 돌리거나 스틱을 눌러 입력' : feedback || 'Bind를 선택한 뒤 다이얼을 돌리거나 버튼을 한 번 눌러'}</p></details>}
    <div className="settings-help"><details><summary>My Race controls</summary>
      <p lang="ko">라이브 레이스에서는 피트 일정이 자동으로 확정돼. 위아래로 다른 일정의 예측을 볼 수 있어.</p>
    </details></div></div>}<button onClick={()=>ref.current?.close()}>Close</button></dialog>;
}

