import {useEffect, useLayoutEffect, useRef, useState} from 'react';
import type {Compound} from './timing';
import './tyreLife.css';
import {acceptedText,comparisonText,confirmedPrice,cycleText,outcomeSplit,places,tyreReserve,validRank,
  type DecisionDisplay,type PitCondition,type Comparison,type RankEstimate} from './strategyEvidence';
import {changeLabels} from './dduForecast';

type Point = [lap:number,life:number,lapMs:number|null];
type Segment = {tyre:Compound;start:number;end:number;points:Point[]};
type Preview = {distance:string;stage:string;scenario:string;detached:boolean;weekend:string;sets:{slot:number;tyre:Compound;wear:number;modelWear?:number;allocation:string}[]};
export type Projection = {
  lap?:number; fittedLife?:number|null; decisionDisplay?:DecisionDisplay|null;
  comparison?:Comparison|null;condition?:PitCondition|null;holdReason?:string;projectionBasis?:{distance:string;sets:string;rules:string};fuelBalanceKg?:number|null;fuelSamples?:{practiceLaps:number;raceLaps:number;source:string}[];revision?:number;target?:number;change?:string;locked?:boolean;risk?:RankEstimate;saveKgLap?:number;softValue?:{slot:number;costMs:number|null};planSource?:string;onGrid:boolean;preview?:Preview;gridMessage?:string;carried?:boolean;history?:{start:number;end:number;tyre:Compound;restartLap?:number}[];rule?:string|null;fuelSource?:string|null;overCapacity?:boolean;total:number|null;segments:Segment[];durationMs:number|null;fuel:{kg:number;reserveLaps:number}|null};
export type LifeView = {session:[string,number|null];phase:'weekend'|'grid'|'red'|'race'|null;chart:Projection|null;source?:'telemetry'|'menu'|'weekend'};
const colours = {S:'#f34b4b',M:'#ffdb22',H:'#ececed',I:'#54bf62',W:'#458ee0'};

export function useTyreLife(enabled:boolean, laps?:number, softWear=0) {
  const [view,setView]=useState<LifeView|null>(null);
  useEffect(()=>{
    if (!enabled) {setView(null);return;}
    const controller=new AbortController();
    let timer:ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const query=new URLSearchParams();
        if (laps) query.set('laps',String(laps));
        if (softWear) query.set('soft_wear',String(softWear));
        const response=await fetch('/api/ddu/tyre-life'+(query.size?'?'+query:''),{signal:controller.signal,cache:'no-store'});
        if (!response.ok) throw Error(String(response.status));
        const value:LifeView=await response.json();
        if (!controller.signal.aborted) setView(value);
      } catch {
        if (!controller.signal.aborted) setView(null);
      } finally {
        if (!controller.signal.aborted) timer=setTimeout(poll,1000);
      }
    }
    void poll();
    return ()=>{controller.abort();clearTimeout(timer);};
  },[enabled,laps,softWear]);
  return enabled ? view : null;
}

function lapTime(ms:number) {
  return Math.floor(ms/60000)+':'+(Math.floor(ms/1000)%60).toString().padStart(2,'0')+'.'+
    (ms%1000).toString().padStart(3,'0');
}

const tyreNames = {S:'Soft',M:'Medium',H:'Hard',I:'Intermediate',W:'Wet'};

function StintChart({segments,total,limit}:{segments:Segment[];total:number;limit?:number}) {
  const svg = useRef<SVGSVGElement>(null);
  const [width,setWidth] = useState(700);
  useLayoutEffect(()=>{
    const node = svg.current;
    if (!node) return;
    const resize = () => {
      const bounds = node.getBoundingClientRect();
      if (bounds.height > 0) setWidth(207 * bounds.width / bounds.height);
    };
    resize();
    const observer = new ResizeObserver(resize);
    observer.observe(node);
    return () => observer.disconnect();
  },[]);
  const times=segments.flatMap(s=>s.points.flatMap(p=>p[2]===null?[]:[p[2]]));
  const lo=times.length ? Math.floor(Math.min(...times)/500)*500 : 0;
  const hi=Math.max(lo+1000, Math.ceil(Math.max(...times)/500)*500);
  const first=segments[0].start;
  // Keep the plot wide on tall screens. Compact landscape uses larger
  // axis labels and has room for extra padding at each edge.
  const left=width<330?36:44, right=width-(width<330?62:72);
  const x=(lap:number)=>left+(right-left)*(lap-first)/(total-first);
  const y=(pct:number)=>196-164*pct/100;
  const paceY=(ms:number)=>y(100*(ms-lo)/(hi-lo));
  return <div className="life-chart">
    <svg ref={svg} viewBox={`0 22 ${width} 207`} role="img" aria-label="Projected tyre life, pit laps and lap time">
      {[0,50,100].map(n=><g key={n}>
        <path className="life-gridline" d={`M${left} ${y(n)}H${right}`}/>
        <text x={left-5} y={y(n)+4} textAnchor="end">{n}%</text>
      </g>)}
      {times.length>0 && [hi,(lo+hi)/2,lo].map(ms=><text key={ms} x={right+7} y={paceY(ms)+4}>{lapTime(Math.round(ms))}</text>)}
      {segments.map((s,i)=>{
        const stroke=colours[s.tyre];
        const line=s.points.map(([lap,life])=>x(lap)+','+y(life)).join(' ');
        const last=i===segments.length-1;
        const laps=s.end-Math.floor(s.start);
        return <g key={s.start}>
          <polygon points={x(s.start)+',196 '+line+' '+x(s.end)+',196'} fill={stroke} opacity=".22"/>
          <polyline points={line} fill="none" stroke={stroke} strokeWidth="2.6"/>
          {s.points.some(p=>p[2]!==null) && <path className="pace-line" d={s.points.map(([lap,,ms],j,arr)=>
            ms===null?'':((j===0||arr[j-1][2]===null)?'M':'L')+x(lap)+' '+paceY(ms)).join(' ')}/>}
          {!last && <path className="pit-mark" d={'M'+x(s.end)+' 32V196'}/>}
          {x(s.end)-x(s.start)>String(laps).length*8 && <text className="life-stint-laps" x={(x(s.start)+x(s.end))/2} y="186" textAnchor="middle">{laps}</text>}
          <text className="life-lap" x={x(s.end)} y={i%2 && x(s.end)-x(s.start)<44 ? 226 : 211} textAnchor={last?'end':'middle'}>{last?'L'+total:'Pit L'+s.end}</text>
          <title>{tyreNames[s.tyre]} · {laps} {laps===1?'lap':'laps'} · {last?'Finish':'Pit'} L{s.end}</title>
        </g>;
      })}
      {limit!=null && limit>first && limit<=segments[0].end && <g className="life-limit" data-short={limit<segments[0].end}>
        <title>Fitted set · estimated limit L{limit}</title>
        <path d={'M'+x(limit)+' 32V196'} strokeDasharray="4 3" strokeWidth="1.7"/>
        <path d={'M'+(x(limit)-5)+' 28h10l-5 8Z'} fill="currentColor" stroke="none"/>
      </g>}
    </svg>
  </div>;
}

export function TyreLifeDdu({chart,phase,adjust,softWear=0}:{chart:Projection|null;phase?:LifeView['phase'];adjust?:(axis:'laps'|'wear',step:number)=>void;softWear?:number}) {
  if (!chart) return <section className="life-ddu life-waiting">Waiting for race strategy</section>;
  const {segments, total, fuel, durationMs, projectionBasis:basis}=chart;
  const running=phase==='race' || phase==='red';
  const sample=(chart.fuelSamples??[])[0];
  const fuelLaps=sample && (sample.source==='Race sim'?sample.practiceLaps:sample.raceLaps);
  const atFinish=running && chart.fuelBalanceKg!=null ? chart.fuelBalanceKg : null;
  const note=chart.overCapacity?'Exceeds tank capacity':
    running && chart.saveKgLap && chart.saveKgLap>0 ? 'Save '+chart.saveKgLap.toFixed(3)+' kg/lap' :
    atFinish!=null ? 'Est. green finish '+atFinish.toFixed(2)+' kg' :
    fuel ? '+'+fuel.reserveLaps+' lap reserve' : 'Awaiting fuel data';
  const active=phase==='race' && !chart.carried;
  const display=active && chart.decisionDisplay?.lap===chart.lap ? chart.decisionDisplay : null;
  const confirmed=confirmedPrice(display);
  const split=outcomeSplit(confirmed);
  const reason=chart.decisionDisplay===undefined ? chart.change : display?.reason;
  const saved=active && chart.decisionDisplay===undefined ? acceptedText(chart.change,chart.risk) : '';
  const average=active ? validRank(display?.average ?? (chart.decisionDisplay===undefined ?
    chart.comparison?.expected?.holdRank ?? (saved ? chart.risk?.expectation?.rank : null) : null)) : undefined;
  const reserve=active && chart.lap ? tyreReserve(chart.lap,chart.fittedLife,segments[0]?.end) : undefined;
  const detail=!active ? '' : confirmed ? 'Est. avg P'+confirmed.holdRank.toFixed(2)+' → P'+confirmed.attackRank.toFixed(2)+' · '+places(confirmed.gain)
    : chart.condition ? cycleText(chart.condition) : comparisonText(chart.comparison,chart.holdReason) || saved;
  const soft=chart.softValue;
  const softHint=soft ? soft.costMs==null ? 'Keep S #'+soft.slot+' · no alternative'
    : soft.costMs>0 ? 'Keep S #'+soft.slot+' · est. '+(soft.costMs/1000).toFixed(1)+'s' : 'S #'+soft.slot+' optional' : '';
  return <section className="life-ddu"><div className="life-layout">
    <div className="life-plan">
      <div className="life-summary">
        <h1>{chart.preview?'Race preview':phase==='red'?'Restart':chart.onGrid?'Starting strategy':'Race strategy'}</h1>
        <ol className="life-stints">{segments.map((s,i)=>
          <li key={s.start}><span>{i===0 ? (chart.onGrid || chart.preview?'Start':'Current') : 'Pit · L'+s.start}</span>
            <strong><i style={{background:colours[s.tyre]}}/>{tyreNames[s.tyre]}</strong></li>
        )}</ol>
        <dl className="life-stats">
          {average!=null ? <div className="life-expected"><dt>Est. avg finish</dt><dd>P{average.toFixed(2)}</dd></div> :
            active && chart.target ? <div><dt>Central est.</dt><dd>P{chart.target}</dd></div> :
            <div><dt>Stops left</dt><dd>{segments.length?segments.length-1:'—'}</dd></div>}
          <div><dt>Race laps</dt><dd>{total ?? '—'}</dd></div>
          <div><dt>Est. time left</dt><dd>{durationMs!=null?lapTime(durationMs):'—'}</dd></div>
        </dl>
      </div>
      {basis && !chart.preview && phase!=='race' && <div className="life-context">{basis.distance} · {basis.sets} · {basis.rules}</div>}
      {chart.preview && <div className="life-preview">
        <div className="life-context">{chart.preview.detached?'Last observed · ':''}{chart.preview.stage} set wear · {chart.preview.scenario} · {chart.preview.distance}{basis && ' · '+basis.sets+' · '+basis.rules}{softHint && <b>{softHint}</b>}</div>
        <div className="life-stock">{(['S','M','H'] as const).map(t=><span key={t}><b style={{color:colours[t]}}>{tyreNames[t]}</b>{chart.preview!.sets.filter(s=>s.tyre===t).map(s=><span key={s.slot} title={s.allocation+' allocation'}>#{s.slot} {s.wear}%{s.modelWear!=null?' → '+s.modelWear+'%':''}</span>)}</span>)}</div>
        {adjust && chart.preview.scenario!=='Game menu' && <div className="life-whatif">
          <span>GP laps <button aria-label="Decrease race laps" onClick={()=>adjust('laps',-1)}>−</button>{total ?? '—'}<button aria-label="Increase race laps" onClick={()=>adjust('laps',1)}>+</button></span>
          {chart.preview.sets.some(s=>s.tyre==='S' && s.allocation==='Qualifying') && <span>Best soft · extra wear <button aria-label="Decrease simulated wear" onClick={()=>adjust('wear',-1)}>−</button>{softWear}%<button aria-label="Increase simulated wear" onClick={()=>adjust('wear',1)}>+</button></span>}
        </div>}
      </div>}
      {(chart.carried || !!chart.history?.length || chart.locked || reserve || (reason && changeLabels[reason])) && <div className="life-context">
        {chart.locked && <b>Pit locked</b>}
        {!chart.carried && reason && changeLabels[reason] && <b>{changeLabels[reason]}</b>}
        {chart.history?.map(s=>
        <span key={s.start}>L{s.start}{s.start!==s.end && '–'+s.end} · {tyreNames[s.tyre]}{s.restartLap && ' · Restart L'+s.restartLap}</span>)}{chart.carried && <span>Last plan · awaiting update</span>}
        {reserve && <b className="life-limit" data-short={reserve.margin<0}>{chart.fittedLife===0?'Tyre limit reached':
          'Est. tyre limit L'+reserve.limit+' · '+(reserve.margin>0?'+':'')+reserve.margin+'L'}</b>}
      </div>}
      {detail && <div className="life-context life-detail"><span>{detail}</span>
        {split && <b>Gain {split[0]}% · Same {split[1]}% · Loss {split[2]}%</b>}
      </div>}
      {segments.length && total ? <StintChart segments={segments} total={total} limit={reserve?.limit}/> : <p role="status">{chart.gridMessage ?? "No feasible schedule with the reported tyre sets"}</p>}
    </div>
    <div className="life-fuel">
      <span>{chart.onGrid || chart.preview?'Starting fuel':'Fuel to finish'}</span>
      <strong>{fuel?<>{fuel.kg.toFixed(1)} <small>kg</small></>:'—'}</strong>
      <span>{chart.fuelSource && <>{chart.fuelSource}{fuelLaps && chart.fuelSamples?.length===1 ? ' · '+fuelLaps+'L':''}<br/></>}{note}</span>
    </div>
  </div></section>;
}
