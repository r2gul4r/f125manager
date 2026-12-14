import type {Frame, RaceSimState} from './timing';
import {formatLapTime} from './vendor/utils/formatters';
import './practiceDdu.css';

export const practiceTabs = ['Tyres', 'Fuel', 'Pace'] as const;
const headings = ['Tyre Life', 'Fuel Burn per Lap', 'Lap Pace'];
const units = ['Four-wheel average (%)', 'kg/lap', 'Lap time'];
const tyreNames:Record<string,string> = {M:'Medium',H:'Hard',S:'Soft',I:'Intermediate',W:'Wet'};

function Graph({state,tab}:{state:RaceSimState;tab:number}) {
  const key = (['life','fuel','ms'] as const)[tab];
  const points=state.points;
  const values=points.flatMap(p=>p[key]==null?[]:[p[key]]);
  if (!values.length) return <div className="fp-empty">{state.phase==='armed'?'Awaiting pit exit':state.phase==='running'?'Waiting for a completed lap':'No lap measurements'}</div>;
  const minStep=[1,.01,100][tab];
  const unit=10**Math.floor(Math.log10(Math.max(minStep,(Math.max(...values)-Math.min(...values))/3)));
  const step=Math.max(minStep,Math.ceil((Math.max(...values)-Math.min(...values))/3/unit)*unit);
  const low=Math.floor(Math.min(...values)/step)*step;
  const high=Math.max(low+step,Math.ceil(Math.max(...values)/step)*step);
  const x=(i:number)=>70+346*i/Math.max(1,points.length-1);
  const y=(v:number)=>158-126*(v-low)/(high-low);
  const format=(v:number)=>tab===2?formatLapTime(Math.round(v)):v.toFixed(tab===1?2:0)+(tab===0?'%':'');
  const ticks=Array.from({length:Math.round((high-low)/step)+1},(_,i)=>low+i*step);
  return <svg viewBox="0 0 445 196" role="img" aria-label={headings[tab]+' by lap'}>
    {ticks.map((v,i)=><g key={i}><path d={`M65 ${y(v)}H419`} stroke="#393a43"/><text x="60" y={y(v)+4} textAnchor="end">{format(v)}</text></g>)}
    {points.map((p,i)=>{
      const v=p[key],prev=points[i-1]?.[key];
      return <g key={i}>
        {v!=null && prev!=null && <path d={`M${x(i-1)} ${y(prev)} L${x(i)} ${y(v)}`} stroke={p.used?'#ffe469':'#858894'} strokeWidth="3"/>}
        {v!=null && <circle cx={x(i)} cy={y(v)} r="4" fill={p.used?'#ffe469':'#858894'}/>}
        {(i===points.length-1 || i%Math.ceil(points.length/6)===0) && <text x={x(i)} y="182" textAnchor="middle">L{p.lap}</text>}
      </g>;
    })}
  </svg>;
}

export function PracticeDdu({frame,tab,select,start,enabled}:{frame:Pick<Frame,'sessionName'|'raceSim'>;tab:number;select:(tab:number)=>void;start:()=>void;enabled:boolean}) {
  const s=frame.raceSim;
  if (!s) return null;
  const label={idle:'Ready',armed:'Awaiting pit exit',running:'Recording',complete:'Run complete'}[s.phase];
  return <section className="fp-dash" lang="en" aria-label="Practice Analysis">
    <header><strong>{frame.sessionName}</strong><span>Practice Analysis</span>
      <button onClick={start} disabled={!enabled}>{s.phase==='armed'|| s.phase==='running'?label:'▶ Start Race Sim'}</button></header>
    <div className="fp-body"><section className="fp-chart"><nav aria-label="Telemetry channel">{practiceTabs.map((t,i)=>
      <button key={t} aria-pressed={tab===i} onClick={()=>select(i)}>{t}</button>)}</nav>
      <h2>{headings[tab]}<small>{units[tab]}</small></h2><Graph state={s} tab={tab}/>
      <div className="fp-legend">● Laps used <span>● Other laps</span></div></section>
      <aside><h2>Race Sim <small>{label}</small></h2>
      <b className="fp-compound">{tyreNames[s.compound??'']??'—'}</b>
      <dl><dt>Laps used</dt><dd>{s.lapsUsed} / {s.total}</dd>
      <dt>Avg. lap time</dt><dd>{formatLapTime(s.paceMs??undefined)}</dd>
      <dt>Avg. fuel burn</dt><dd>{s.kgPerLap?.toFixed(2)??'—'} <small>kg/lap</small></dd>
      <dt>Avg. tyre wear</dt><dd>{s.wearPct?.toFixed(1)??'—'} <small>pp/lap</small></dd></dl>
      <footer>{s.phase==='complete'?(s.lapsUsed?'Race strategy · measured laps':'No usable laps'):label}</footer></aside></div>
  </section>;
}
