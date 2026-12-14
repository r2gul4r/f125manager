import {useEffect, useRef, useState} from 'react';
import {liveVenue} from './circuits';
import type {PitComparison} from './timing';
import {TelemetryComparison} from './TelemetryComparison';
import {PitReview} from './PitReview';
import {committedAverage,comparisonText,cycleText,outcomeText,places,type Comparison,type PitCondition} from './strategyEvidence';

type Recording = {id:string;sessionName:string;track:number|null;startedMs:number;durationMs:number;stops:PitComparison[];observedStops?:PitComparison[];careerSeason?:string;careerSave?:string|null};
export interface Playback {ms:number;duration:number;speed:number}
const clock=(ms:number)=>Math.floor(ms/60000)+':'+String(Math.floor(ms/1000)%60).padStart(2,'0');

const parts:Record<string,string>={frontLeft:'왼쪽 앞날개',frontRight:'오른쪽 앞날개',rearWing:'리어윙',floor:'바닥',diffuser:'디퓨저',sidepod:'사이드포드'};

function serviceLabel(stop:PitComparison) {
  const work=[];
  if(stop.tyreChanged) work.push('타이어 교체');
  if(stop.wingRepair) work.push('앞날개 수리');
  for(const part of stop.repairs??[]) if(part!=='frontLeft' && part!=='frontRight') work.push((parts[part]??part)+' 손상 감소');
  if(stop.repairs?.length===0) work.push('차체 수리 없음');
  if(stop.actual!=null && stop.tyreChanged==null && 'tyreChanged' in stop) work.push('타이어 교체 미확인');
  if(stop.pitExperience!=null) work.push(['Automatic','Broadcast','Immersive'][stop.pitExperience]??'Unknown');
  if(stop.serviceDelayed) work.push('같은 조건보다 긴 정차 · 지연 의심');
  if(stop.serviceVerdict==='overlap') work.push('정상·지연 범위 겹침');
  if(stop.serviceVerdict==='outsideProfile') work.push('게임 기준 불일치');
  if(stop.actual!=null && stop.serviceIncluded!=null) {
    const phase = stop.safetyChanged && stop.serviceSafety!=null ? (['Green','SC','VSC','Formation','Mixed'][stop.serviceSafety]??'Unknown')+' ' : '';
    work.push(phase+(stop.serviceIncluded?'정차 평균 포함':'정차 평균 제외'));
    if(stop.measuredLossMs!=null) work.push('피트 손실 '+(stop.measuredLossMs/1000).toFixed(2)+'초'+(stop.transitReferences?' · 같은 구간 '+stop.transitReferences+'대 비교':''));
    if(stop.serviceIncluded && !stop.lossIncluded) work.push(stop.safetyChanged?'깃발 전환 · 복귀 손실 평균 제외':'복귀 손실 미측정');
  }
  if(stop.penalty) work.push('페널티');
  if(stop.safety!=null) work.push((stop.safetyStates??[stop.safety]).map(s=>['Green','SC','VSC','Formation'][s]??'Unknown').join(' → '));
  return work.length?' · '+work.join(' · '):'';
}

export function PitResults({stops,heading="Pit rejoin comparison",inPit=false}:{stops:PitComparison[];heading?:string;inPit?:boolean}) {
  const backtest=stops.some(s=>'recalculated' in s);
  const rankCell=(rank:number|null|undefined,actual:number|null)=> <td>{rank==null?'—':'P'+rank}
    {rank!=null && actual!=null && <small lang="ko"> · {rank===actual?'일치':Math.abs(actual-rank)+'자리 '+(actual<rank?'앞':'뒤')}</small>}</td>;
  return <section className="pit-results" aria-label={heading}><h3>{heading}</h3>
    {stops.length ? <table><thead><tr><th>Entry lap</th><th>Recorded forecast</th>{backtest && <th>Replay estimate</th>}<th>Observed exit</th></tr></thead>
      <tbody>{stops.slice().reverse().map(s=><tr key={s.entryMs}><td>L{s.lap}{s.serviceMs ? ' · '+(s.serviceMs/1000).toFixed(1)+' s':''}{serviceLabel(s)}
        {s.entryScenarios && <small style={{display:'block'}}>{backtest?'Replay':'Entry'} · Tyres P{s.entryScenarios[0][0]} / + Wing P{s.entryScenarios[1][0]}</small>}
        {backtest && s.recordedScenarios && <small style={{display:'block'}}>Recorded · Tyres P{s.recordedScenarios[0][0]} / + Wing P{s.recordedScenarios[1][0]}</small>}</td>
        {rankCell(s.predicted,s.actual)}{backtest && rankCell(s.recalculated,s.actual)}
        <td>{s.actual!=null?'P'+s.actual:inPit && s===stops.at(-1)?'복귀 대기':'출구 순위 미기록'}</td></tr>)}</tbody></table>:
      <p lang="ko">기록된 피트 진입 없음</p>}</section>;
}

type ReviewedStop = {lap:number;tyre:string|null};
type TraceEvent = {
  lap:number;kind:'assessment'|'mfd'|'radio';
  detail:{phase?:string;target?:string;fitted?:string;status?:string;message?:string;reason?:string;flag?:string;
    thresholdMs?:number|null;gainMs?:number|null;candidate?:ReviewedStop[];condition?:PitCondition;
    weather?:string;late?:boolean;shadow?:{different:boolean;restricted:ReviewedStop[];expanded:ReviewedStop[]}};
};
type Change = {
  revision?:number;replaces?:number;action?:string;lap:number;start:string;reason:string;
  restarts?:ReviewedStop[];previous?:ReviewedStop[];next?:ReviewedStop|null;actualNext?:ReviewedStop|null;stops:ReviewedStop[];
  estimated:number|null;hold:number|null;matched:boolean;gainMs:number|null;fuelErrorKg:number|null;
  observedBurnKg?:number|null;forecastBurnKg?:number|null;estimatedFuelKg?:number|null;finishError?:number|null;
  rivalWindows:{hit:boolean}[];fittedLife:number|null;lapsToService:number|null;
  comparison?:Comparison;condition?:PitCondition;events?:TraceEvent[];
};
type Visit = {lap:number;class:string;serviceMs:number|null;laneMs:number|null;measuredMs:number|null;
  beforeMs:number|null;afterMs:number|null;movingMs:number|null;verified:boolean;safety:number|null};
type Price = {lap:number;revision:number;rank:number;status:string;origin:string;strategy:ReviewedStop[];
  finishError:number|null;pitGroup:string|null};
type Review = {restarts?:(ReviewedStop & {from:string})[];finish:number|null;finishFuelKg?:number|null;
  finishSource?:string;actual:ReviewedStop[];changes:Change[];validation?:Price[];pits?:Visit[]};
const scheduleText=(stops:ReviewedStop[])=>stops.map(s=>'L'+s.lap+'\u00a0'+(s.tyre??'?')).join(' → ') || 'Stay out';
const visitNames:Record<string,string>={
  long_service:'Long service',extended_wait:'Extended wait',long_service_and_wait:'Long service + wait',
  routine:'Routine range',repair:'Repair',penalty:'Penalty',flag_change:'Flag change',
  incomplete:'Incomplete',unknown:'Unconfirmed',mixed:'Mixed',no_more_stops:'No stops left'
};
const seconds=(n:number|null)=>n==null?'—':(n/1000).toFixed(3)+' s';
function Validation({report}:{report:Review}){
  const saved=report.validation??[];
  const checked=saved.filter(p=>p.status==='observed' && p.finishError!=null);
  const different=saved.filter(p=>p.status==='other_path').length;
  const other=saved.length-checked.length-different;
  return <div className="validation">
    {!!report.pits?.length && <ul aria-label="Observed pit timing">{report.pits.map((p,i)=>
      <li key={i}>
        <b>L{p.lap} · {visitNames[p.class]??'Unconfirmed'}{p.safety===1?' · SC':p.safety===2?' · VSC':''}</b>
        <span>Service {seconds(p.verified?p.serviceMs:null)}</span>
        <span title="Time at or below 2 km/h, outside the service timer">≤2 km/h before / after {seconds(p.beforeMs)} / {seconds(p.afterMs)}</span>
        <span>Lane {seconds(p.laneMs)}</span><span>Net loss {seconds(p.measuredMs)}</span>
      </li>)}</ul>}
    {!!saved.length && <details>
      <summary>{saved[0].origin==='live'?'Live log':'Replay estimates'} · {checked.length} scored
        {different>0?' · '+different+' on other plans':''}{other>0?' · '+other+' unscored':''}</summary>
      <p>Finish errors use the schedule driven. Estimated gains remain unverified.</p>
      <ol>{saved.map((p,i)=><li key={i} className={p.status==='observed'?'scored':undefined}>
        <b>L{p.lap} · R{p.revision}</b>
        <span>{scheduleText(p.strategy)} · Est. P{p.rank}</span>
        <span>{p.status==='observed' && p.finishError!=null
          ? 'Error '+Math.abs(p.finishError)+' pos. · '+(visitNames[p.pitGroup??'']??'Unconfirmed')
          :p.status==='other_path'?'Other plan · simulation only'
          :p.status==='late'?'After pit entry · unscored'
          :p.status==='no_result'?'No verified finish · unscored':'Unscored'}</span>
      </li>)}</ol>
    </details>}
  </div>;
}
const strategyText=(c:Change)=>c.stops.map(s=>
  (c.restarts?.some(r=>r.lap===s.lap && r.tyre===s.tyre)?'Restart ':'')+scheduleText([s])).join(' → ');
const missed=(c:Change)=>c.reason==='missed_stop' || (c.previous?.[0]?.lap??c.lap)<c.lap;
const average=(c:Change)=>missed(c)?undefined:committedAverage(c.comparison,c.lap,c.previous,c.stops);
function ForecastCell({change:c}:{change:Change}) {
  const e=average(c);
  const central=(c.hold && !missed(c)?'P'+c.hold:'—')+' → '+(c.estimated?'P'+c.estimated:'—');
  if (e) return <td>
    <span>Avg P{e.holdRank.toFixed(2)} → P{e.attackRank.toFixed(2)}</span>
    <small className="review-secondary">{places(e.gain)}{e.timeGainMs!=null &&
      ' · '+(e.timeGainMs>0?'+':'')+(e.timeGainMs/1000).toFixed(2)+'s'}</small>
    {c.hold!=null && c.estimated!=null && <small className="review-secondary">Central {central}</small>}
  </td>;
  return <td>{central}
    {missed(c)?<small className="review-secondary">Prior stop missed</small>:
      c.gainMs!=null && <small className="review-secondary">{(c.gainMs>0?'+':'')+(c.gainMs/1000).toFixed(2)+'s'}</small>}</td>;
}
function DecisionTrace({change:c}:{change:Change}) {
  const e=average(c);
  const price=missed(c) || (c.comparison?.expected && !e)?'':comparisonText(c.comparison);
  const odds=price && outcomeText(c.comparison);
  if (!c.events?.length && !price && !c.condition && c.observedBurnKg==null) return null;
  return <details className="decision-trace"><summary>Evidence &amp; execution</summary>
    {price && <p>{price}</p>}
    {odds && <p>{odds}</p>}
    {e?.gainAfterError!=null && c.comparison?.thresholdMs!=null &&
      <p>After {(c.comparison.thresholdMs/1000).toFixed(2)}s margin · {places(e.gainAfterError)}</p>}
    {c.condition && <p>{cycleText(c.condition)}</p>}
    {c.observedBurnKg!=null && <p>Fuel used {c.observedBurnKg.toFixed(2)} kg{c.forecastBurnKg!=null && ' · Est. '+c.forecastBurnKg.toFixed(2)+' kg'}</p>}
    <ol>{c.events?.map(({lap,kind,detail:d},i)=>{
      const title=kind==='radio'?'Radio · '+d.status+' · '+d.message:
        kind==='mfd'?'MFD · '+d.phase+(d.target?' · Target '+d.target:'')+(d.fitted?' · Fitted '+d.fitted:''):
        [d.late?'Entry closed':d.reason==='inside_error' && d.gainMs!=null && d.gainMs<=0?'Slower':
           (d.weather || d.reason || d.condition?.state || 'Reviewed').replaceAll('_',' '),
          d.candidate && 'Alternative '+scheduleText(d.candidate),
          d.gainMs!=null && 'Est. '+(d.gainMs/1000).toFixed(2)+'s',
          d.thresholdMs!=null && 'Margin '+(d.thresholdMs/1000).toFixed(2)+'s'].filter(Boolean).join(' · ');
      return <li key={i}>L{lap} · {title}
        {d.condition && <small>{cycleText(d.condition)}{d.condition.blocked && ' · '+d.condition.blocked.replaceAll('_',' ')}</small>}
        {d.shadow?.different && <small>Simulated · A/B/C {scheduleText(d.shadow.restricted)} · Expanded {scheduleText(d.shadow.expanded)}</small>}
      </li>;
    })}</ol></details>;
}
function StrategyReview({id}:{id:string}){
  const [report,update]=useState<Review|null>(null);
  useEffect(()=>{
    const controller=new AbortController();
    update(null);
    fetch('/api/recordings/'+encodeURIComponent(id)+'/strategy-review',{signal:controller.signal})
      .then(r=>r.ok?r.json():null).then(r=>{if(!controller.signal.aborted && r?.changes) update(r);}).catch(()=>{});
    return ()=>controller.abort();
  },[id]);
  if(!report || (!report.changes.length && !report.pits?.length)) return null;
  return <section className="pit-results strategy-review" aria-label="Strategy review">
    <h3>Strategy review · {report.finish?(report.finishSource==='timing'?'Timing P':'Recorded P')+report.finish:'Finish unconfirmed'}</h3>
    <p>Observed stops · {report.actual.length?scheduleText(report.actual):'None'}{report.finishFuelKg!=null && ' · Finish fuel '+report.finishFuelKg.toFixed(2)+' kg'}</p>
    {report.restarts?.map(r=><p key={r.lap}>Red flag · Restart L{r.lap} · {r.from} → {r.tyre}</p>)}
    <Validation report={report}/>
    {!!report.changes.length && <table><thead><tr><th>Decision</th><th>Plan</th><th>Est. hold → plan</th><th>Actual check</th></tr></thead>
    <tbody>{report.changes.map((c,i)=><tr key={c.revision??i}>
      <td>{c.revision?'R'+c.revision+' · ':''}L{c.lap} · {c.reason.replaceAll('_',' ')}
        <DecisionTrace change={c}/></td><td>{c.start}{c.stops.length?' → '+strategyText(c):' · No stop'}
        {c.previous && c.action==='revise' && <small className="review-secondary">Prior · {scheduleText(c.previous)}</small>}</td>
      <ForecastCell change={c}/>
      <td>{c.matched?'Schedule matched':'Unverified'}{c.finishError!=null && ' · Δ '+(c.finishError>0?'+':'')+c.finishError+' pos.'+(average(c)?' vs central':'')}
        {c.actualNext && <small className="review-secondary">Observed next · {scheduleText([c.actualNext])}</small>}
        {c.fuelErrorKg!=null && <small className="review-secondary">Fuel Δ {c.fuelErrorKg.toFixed(2)} kg</small>}
        {c.rivalWindows?.length>0 && <small className="review-secondary">Rival pit windows {c.rivalWindows.filter(w=>w.hit).length}/{c.rivalWindows.length}</small>}
        {c.fittedLife!=null && c.lapsToService!=null && <small className="review-secondary">Est. life {c.fittedLife} L · Ran {c.lapsToService} L</small>}</td>
    </tr>)}</tbody></table>}</section>
}

export function Recordings({initialRecording,allowMyRace=true}:{initialRecording:string|null;allowMyRace?:boolean}){
  const [rows,setRows]=useState<Recording[]>([]);
  const [selected,select]=useState(initialRecording??'');
  const [track,pickTrack]=useState('');
  const [career,pickCareer]=useState('');
  const [status,setStatus]=useState('Loading…');
  useEffect(()=>{
    const abort=new AbortController();
    let fetching=false;
    async function refresh(){
      if(fetching)return;
      fetching=true;
      try {
        const response=await fetch('/api/recordings',{signal:abort.signal,cache:'no-store'});
        if(!response.ok) throw new Error();
        const data:Recording[]=await response.json();
        setRows(data);setStatus(data.length?'':'게임에서 주행하면 세션이 자동으로 저장됨');
      } catch {if(!abort.signal.aborted)setStatus('녹화 목록을 읽을 수 없음');} finally {fetching=false;}
    }
    void refresh();const timer=setInterval(refresh,3000);
    return ()=>{clearInterval(timer);abort.abort();};
  },[]);
  const careerLabel=(r:Recording)=>r.careerSave??(r.careerSeason?'시즌 '+r.careerSeason:'');
  const saves=[...new Set(rows.map(careerLabel).filter(Boolean))];
  const careerRows=rows.filter(r=>!career || careerLabel(r)===career);
  const filtered=careerRows.filter(r=>!track || String(r.track)===track);
  const row=filtered.find(r=>r.id===selected);
  return <><h3>Sessions</h3>{status && <p role="status">{status}</p>}
    <div className="panel-tools">{!!saves.length && <label>마이팀 세이브 <select value={career} onChange={e=>{pickCareer(e.target.value);pickTrack('');select('');}}>
      <option value="">전체</option>{saves.map(s=><option key={s}>{s}</option>)}</select></label>}
      <label>Grand Prix <select value={track} onChange={e=>{pickTrack(e.target.value);select(careerRows.find(r=>String(r.track)===e.target.value)?.id??'');}}>
      <option value="">All circuits</option>{[...new Set(careerRows.map(r=>r.track))].filter(t=>t!=null).map(t=><option key={t} value={t}>{liveVenue(t)?.officialName??'Track '+t}</option>)}</select></label>
      <label>Session <select aria-label="Recorded session" value={row?.id??''} onChange={e=>select(e.target.value)}>
      <option value="">Current session · Live</option>{filtered.map(r=><option key={r.id} value={r.id}>{new Date(r.startedMs).toLocaleString()} · {liveVenue(r.track??-1)?.officialName??'Track '+(r.track??'—')} · {r.sessionName}</option>)}</select></label>
      {row && <>{allowMyRace && <button onClick={()=>{location.search='?replay='+encodeURIComponent(row.id);}}>Open in My Race</button>}<span>{clock(row.durationMs)}</span></>}</div>
    {row?.stops.some(s=>s.exitMs!=null) && <PitReview key={'pit-'+row.id} recording={row.id} revision={row.stops.filter(s=>s.exitMs!=null).length}/>}
    {row && <StrategyReview key={'strategy-'+row.id} id={row.id}/>}
    <TelemetryComparison key={'telemetry-'+(selected||'live')} recording={selected||'live'}/>{row && <PitResults stops={row.stops}/>}
    {!!row?.observedStops?.length && <><PitResults stops={row.observedStops} heading="Live pit result"/><p lang="ko">원본 녹화가 끊긴 구간에서 실시간 화면으로 확인한 기록</p></>}</>;
}

export function ReplayTools({state,send}:{state:Playback|null;send:(msg:object)=>boolean}){
  const [draft,setDraft] = useState<number|null>(null);
  const dragging = useRef(false);
  const seek = (ms:number) => {
    setDraft(null);
    send({type:'playback',ms,speed:0});
  };
  return <div className="panel-tools replay-tools" aria-label="Replay controls">
    {state && <><button onClick={()=>send({type:'playback',speed:state.speed?0:1,...(state.ms===state.duration?{ms:0}:{})})}>{state.speed?'Pause':'Play'}</button>
      <select aria-label="Playback speed" value={state.speed} onChange={e=>send({type:'playback',speed:+e.target.value})}>
        {[0,1,4,16].map(n=><option key={n} value={n}>{n?n+'×':'Paused'}</option>)}</select>
      <input aria-label="Replay time" type="range" min={0} max={state.duration} step={1} value={draft ?? state.ms}
        onPointerDown={e=>{
          if (!e.isPrimary || e.button!==0) return;
          dragging.current=true;
          e.currentTarget.setPointerCapture(e.pointerId);
          setDraft(e.currentTarget.valueAsNumber);
        }}
        onChange={e=>{if (dragging.current) setDraft(e.target.valueAsNumber); else seek(e.target.valueAsNumber);}}
        onPointerUp={e=>{if (dragging.current && e.isPrimary) {dragging.current=false;seek(e.currentTarget.valueAsNumber);}}}
        onLostPointerCapture={()=>{dragging.current=false;setDraft(null);}}/>
      <small>{clock(draft ?? state.ms)} / {clock(state.duration)}</small>
      <button onClick={()=>send({type:'playback',ms:state.duration,speed:0})}>Race result</button></>}
    <button onClick={()=>{location.search='';}}>Return to live</button></div>;
}
