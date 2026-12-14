import {useTyreLife} from './TyreLifeDdu';
import {cutWarning, pitWindow, withinThree} from './dduForecast';
import type {CSSProperties} from 'react';
import {RankDriver} from './RankDriver';
import {CareerPractice} from './CareerPractice';
import {TyreBadge} from './TyreBadge';
import {paceWait, StrategyAnalysis, SelectedPlan} from './RaceAnalysis';
import {LapReference} from './LapReference';
import type {Editor} from './raceEditor';
import {compounds, type Car, type Compound, type Frame, type Pace, type RivalForecast} from './timing';
import {formatGap, formatLapTime} from './vendor/utils/formatters';
import './myRace.css';

function TyreLabel({compound, age, stintAge}: {compound:Compound|null; age?:number|null; stintAge?:boolean}) {
  return <span className="tyres race-tyre"><TyreBadge compound={compound}/>{' '}
    <span>{compound ? compounds[compound] : '—'}{age != null &&
      <small>{age} {age===1?'lap':'laps'} {stintAge?'this stint':'used'}</small>}</span></span>;
}

function GapStat({label, car, gap}: {label:string; car?:Car; gap?:number|null}) {
  return <div><h2>{label} <em>{car?.code ?? '—'}</em></h2>
    <strong>{gap == null ? '—' : <>{(gap/1000).toFixed(1)}<small>s</small></>}</strong></div>;
}

function RivalLine({estimate}: {estimate?:RivalForecast}) {
  if (!estimate?.stopProbabilities || estimate.expectedStops==null) return null;
  const {expectedStops,stopProbabilities,nextPitLap}=estimate;
  const chance = stopProbabilities.find(([n])=>n===expectedStops)?.[1];
  const detail = stopProbabilities.map(([n,p])=>`${n} stops ${p}%`).join(' · ');
  return <small className="rival-plan" title={detail}>
    {expectedStops}-stop {chance}% · {nextPitLap==null?'Stay out':`Pit L${nextPitLap}`}
  </small>;
}

function DduPaceDelta({pace, defending}: {pace:Pace; defending:boolean}) {
  // Rust reports leader time minus follower time. Positive here always means we're quicker.
  const tenths = Math.round(Math.abs(pace.deltaMs)/100);
  const faster = defending ? pace.deltaMs<0 : pace.deltaMs>0;
  const sign = !tenths ? '' : faster ? '+' : '−';
  return <span className="ddu-pace-delta" data-pace={!tenths?'even':faster?'faster':'slower'} data-wide={tenths>=100}
    title={`Player pace · ${pace.sampleLaps}-lap average`}>
    {sign}{(tenths/10).toFixed(1)}s/lap
  </span>;
}

function PaceLine({label, pace, other,waiting,remaining,estimate,compact,warning}: {compact?:boolean; label:'Chase'|'Defend'; pace?:Pace|null; other?:Car; waiting:string; remaining:number; estimate?:RivalForecast;warning?:string}) {
  if (!other) return <div className="pace-empty">{label} — {label==='Chase'?'No car ahead':'No car behind'}</div>;
  const delta = pace?.deltaMs ?? 0;
  const eta = pace?.laps;
  const rival = !other.pit && !other.retired && estimate?.stopProbabilities ? estimate : null;
  if (compact) {
    const plan = rival?.expectedStops != null ? rival : null;
    const window=pitWindow(plan ?? undefined);
    const chance=withinThree(plan ?? undefined);
    let message = plan ? 'No pace yet' : 'Awaiting pace data';
    if (eta===0) message = 'Within 1s';
    else if (pace && pace.sampleLaps!==0) {
      if (eta!=null) message = eta>remaining ? 'Finish >1s' : `1s in ~${eta} ${eta===1?'lap':'laps'}`;
      else message = delta===0 ? 'Gap steady' : delta>0 ? 'Gap closing' : 'Gap opening';
    }
    return <div className="pace-line">
      <span className="pace-opponent">{label}<RankDriver car={other} rank={other.position}/></span>
      {pace && (pace.sampleLaps ?? 0)>0 && <DduPaceDelta pace={pace} defending={label==='Defend'}/>}
      <strong>{message}</strong>
      {!pace && !plan && <small>{waiting}</small>}
      {plan && <div className="rival-plan">
        <span>{plan.expectedStops} {plan.expectedStops===1?'stop':'stops'}</span>
        <b>{plan.nextPitLap==null?'Stay out':`Pit L${plan.nextPitLap}`}</b>
      </div>}
      {(warning || window || chance) && <div className="rival-window">
        {window && <span>Window {window}</span>}
        {warning ? <em>{warning}</em> : chance && <span>Pit in 3L · {chance}</span>}
      </div>}
    </div>;
  }
  const seconds = Math.abs(delta) < 100 ? '<0.1' : (Math.abs(delta)/1000).toFixed(1);
  const rate = delta===0?'Gap steady':`Gap ${delta>0?'closing':'opening'} ${seconds}s/lap`;
  let headline = 'Awaiting pace data';
  let detail = waiting;
  if (pace) {
    if (eta===0) headline = 'Within 1s now';
    else if (pace.sampleLaps===0) headline = 'Awaiting lap average';
    else if (eta!=null && eta>remaining) headline = 'Over 1s at the finish';
    else if (eta!=null) headline = `Within 1s in ~${eta} ${eta===1?'lap':'laps'}`;
    else headline = rate;

    let basis = `L${pace.lap} · ${pace.partialLap?'partial lap estimate':'completed lap'}`;
    if (pace.sampleLaps!==undefined) basis = pace.sampleLaps
      ? `${pace.sampleLaps}-lap average · L${pace.lap}` : 'Collecting valid laps';
    else if (pace.windowMs) basis = `Last ${(pace.windowMs/1000).toFixed(1)}s`;
    detail = [pace.gapMs!=null ? `Gap ${(pace.gapMs/1000).toFixed(1)}s` : null,
      eta!=null && pace.sampleLaps!==0 ? rate : null, basis].filter(Boolean).join(' · ');
  }
  return <div className="pace-line"><span className="pace-opponent">{label}
    <RankDriver car={other} rank={other.position}/>{rival && <RivalLine estimate={rival}/>}</span>
    <strong>{headline}</strong><small>{detail}</small>
    {rival && <small className="rival-estimate">Pit now {rival.probability[0]}% · Next {rival.nextLapProbability}% · Within 3 laps {rival.probability[1]}%</small>}</div>;
}

type StrategyProps = {
  frame:Frame; editor:Editor; ready:boolean;
  select:(n:number,action?:'open')=>void;
};

export function MyRace({frame, cars, ...controls}:StrategyProps & {cars:Car[]}) {
  return <div className="my-race"><main className="race-body" aria-label="My Race">
    <RaceInfo frame={frame} cars={cars} ready={controls.ready}/>
    <PitStrategy frame={frame} {...controls}/>
  </main></div>;
}

export function RaceInfo({frame, cars, ready, compact=false,source}:{compact?:boolean; frame:Frame; cars:Car[]; ready:boolean;source?:string}) {
  const me = frame.cars[frame.player], index = cars.findIndex(c=>c.code===me.code);
  const ahead = cars[index-1], behind = cars[index+1];
  const grid = frame.mode==='grid', retired = me.retired;
  const valid = !grid && !retired && !me.pit && (frame.source ? frame.flag!=='RED' : frame.flag==='TRACK CLEAR');
  const pace = frame.lapAnalysis ?? frame.analysis;
  const rivals = valid && ready ? frame.forecast?.rivals : undefined;
  const observedGap = !grid && !retired;
  const frontGap = ahead && observedGap && !ahead.retired ? me.intervalMs : null;
  const rearGap = behind && observedGap && !behind.retired ? behind.intervalMs : null;
  const gapDigits = (Math.max(frontGap ?? 0,rearGap ?? 0)/1000).toFixed(1).split('.')[0].length;
  return <section className="race-observations" aria-label="My Race info">
      <div className="race-caption"><span className="signal-dot"/>Observed · {frame.recordingHold?'Last recording':source ?? frame.source ?? 'Demo'} {frame.lap>0 ? <LapReference label="Current lap" lap={frame.lap}/> : <span>Grid</span>}</div>
      <div className="battle-stats" style={{'--gap-digits':gapDigits} as CSSProperties}><div><h2>Position</h2><strong>{retired?'DNF':'P'+me.position}</strong></div>
        <GapStat label="Ahead" car={ahead} gap={frontGap}/>
        <GapStat label="Behind" car={behind} gap={rearGap}/></div>
      <section className="neighbors"><h2>Nearby Drivers</h2><table aria-label="Nearby Drivers"><thead><tr>
        {['DRIVER','GAP','INT','LAST LAP'].map(n=><th key={n}>{n}</th>)}</tr></thead><tbody>
        {cars.slice(Math.max(0,index-2),index+3).map(car=><tr key={car.code} data-driver={car.code} className={car===me?'me':''}>
          <td><RankDriver car={car} rank={car.position}/></td>
          <td>{grid || car.position===1 || car.gapMs==null?'—':'+'+formatGap(car.gapMs)}</td><td>{grid || car.position===1 || car.intervalMs==null?'—':'+'+formatGap(car.intervalMs)}</td>
          <td>{car.retired?'DNF':car.pit?'PIT':grid?'—':formatLapTime(car.lastMs)}</td></tr>)}</tbody></table></section>
      {frame.isRace!==false && <section className="pace"><h2>Pace <small>Forecast</small></h2><div className="pace-calls">
          <PaceLine compact={compact} label="Chase" other={ahead} estimate={ahead && rivals?.[ahead.code]}
            warning={compact && rivals && ahead && !ahead.retired ? cutWarning(frame,ahead.code,false) : undefined}
            remaining={(frame.totalLaps??27)-frame.lap+1} waiting={paceWait(frame,ready,ahead)} pace={valid && !ahead?.retired && !ahead?.pit && pace?.chase?.leader===ahead?.code ? pace?.chase:null}/>
          <PaceLine compact={compact} label="Defend" other={behind} estimate={behind && rivals?.[behind.code]}
            warning={compact && rivals && behind && !behind.retired ? cutWarning(frame,behind.code,true) : undefined}
            remaining={(frame.totalLaps??27)-frame.lap+1} waiting={paceWait(frame,ready,behind)} pace={valid && !behind?.retired && !behind?.pit && pace?.defend?.follower===behind?.code ? pace?.defend:null}/>
        </div></section>}
      <section className="tyre-summary"><h2>Current Tyre</h2><div className="current-set"><TyreLabel compound={me.tyre} age={me.age} stintAge={me.stintAge}/>
        <div className="tyre-life">{frame.fittedLife!=null && <b title={frame.practiceAdjustedLife?'이번 주말 마모 계수를 적용한 추정':'Game estimate'}>{frame.fittedLife} laps left</b>}
        {me.wheelWear && <small>Max wear · {Math.max(...me.wheelWear).toFixed(1)}%</small>}</div></div></section>
    </section>;
}

function StartingStrategy({session}:{session:string}) {
  const view=useTyreLife(true);
  const chart=view?.phase==='grid' && view.session.join('/')===session ? view.chart : null;
  if (!chart) return <p>Starting strategy · Awaiting race data</p>;
  const schedule=chart.segments.map((s,i)=>(i?'Pit L'+s.start:'Start')+' · '+s.tyre).join(' → ') || chart.gridMessage || 'No feasible tyre schedule';
  return <p>{schedule}<br/>Starting fuel · {chart.fuel?chart.fuel.kg.toFixed(1)+' kg':'—'}</p>;
}

export function PitStrategy({frame, editor, select, ready, compact=false}:StrategyProps & {compact?:boolean}) {
  const grid = frame.mode==='grid', retired = frame.cars[frame.player].retired;
  const {cursor} = editor;
  const waitingForStart = grid && frame.isRace!==false;
  return <section className="race-strategy"><div className="strategy-title"><h2>Pit Strategy</h2>
      <span role="status" aria-label="Race phase">{frame.isRace===false?frame.sessionName:retired?'DNF':grid?'Pre-race':frame.sessionName ?? 'Racing'}</span></div>
      {frame.isRace!==false && !retired && !waitingForStart && <SelectedPlan frame={frame} compact={compact}/>}
      {waitingForStart && !retired && (frame.source==='Live' && !frame.recordingHold && !new URLSearchParams(location.search).has('replay')
        ? <StartingStrategy session={String(frame.session)}/> : <p>Pre-race</p>)}
      {!compact && frame.careerSeason && <CareerPractice key={frame.careerSeason} season={frame.careerSeason}/>}
      {!compact && frame.previousDecisionReason && frame.previousDecisionReason!=='initial' && <small>이 서킷의 이전 경기에서도 같은 사유로 전략을 변경한 기록이 있음.</small>}
      {!compact && frame.programmeResult && <p className="race-note">이번 주말 레이스 전략 프로그램 · 평균 연료 {frame.programmeResult.fuelText} · 마모 계수 {frame.programmeResult.wearText}</p>}
      {!grid && !retired && (frame.forecast || (frame.isRace && frame.lap<(frame.totalLaps??0))) && <StrategyAnalysis frame={frame} compact={compact} ready={ready} index={cursor} select={i=>select(i)}
        apply={i=>select(i,'open')}/>}
      {!compact && <p className="race-note" lang="ko" role="status">{editor.message ?? frame.notice}</p>}
      {!compact && frame.gameSync && <p className="race-note" lang="ko" role="status">{frame.gameSync}</p>}
    </section>;
}

