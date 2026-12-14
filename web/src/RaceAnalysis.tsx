import {Fragment, useEffect, useRef} from 'react';
import {pitSchedule} from './raceEditor';
import {TyreBadge} from './TyreBadge';
import {LapReference} from './LapReference';
import {delayedExit, finishEstimate} from './dduForecast';
import {ServiceComparison, AfterPit, ExitNeighbour, RiskDetails, crossoverText} from './PitOutlook';
import {compounds, type Car, type Frame, type ForecastPlan, type TyreExit, type Stop, type Plan} from './timing';

export const directionTitles = {A:'오버컷', B:'언더컷', C:'변수 대응'};
const titles = {A:'Balanced', B:'Undercut', C:'Overcut'};
function centralFinish(plan:Omit<ForecastPlan,'id'>) {
  // Rust's five pace scenarios are ordered from -4 to +4, with zero in the middle.
  const rank = plan.scenarioRanks?.[2] ?? (plan.finish[0]===plan.finish[1] ? plan.finish[0] : null);
  return rank==null?'—':'P'+rank;
}

export function paceWait(frame:Frame, ready:boolean, other?:Car) {
  const me=frame.cars[frame.player];
  if (!ready) return 'No laps to compare';
  if (frame.mode==='grid') return 'Waiting for the first lap';
  if (me.retired) return 'Retired · analysis ended';
  if (!other) return 'No opponent';
  if (me.pit || other.pit) return 'Pit lap excluded · waiting for a clean lap';
  if (other.retired) return 'Opponent retired';
  if (frame.flag==='RED' || (!frame.source && frame.flag!=='TRACK CLEAR')) return frame.flag+' · Waiting for green';
  return frame.source?'Waiting for lap times and gaps from the same lap':'Need more clean laps against this car';
}

export function StintBar({plan,total=27,fromLap}: {plan:Plan;total?:number;fromLap?:number}) {
  const starts=plan.start || fromLap!=null ? [{lap:fromLap ?? 1,tyre:plan.start},...plan.stops] : plan.stops;
  return <span className="stint-bar" aria-label="Planned tyre stints">{starts.map((s,i)=>{
    const end=(starts[i+1]?.lap ?? total+1)-1;
    if(end<s.lap) return null;
    return <span key={i} data-compound={s.tyre} style={{flexGrow:end-s.lap+1}}
      title={(s.tyre ? compounds[s.tyre] : 'Unknown')+' · L'+s.lap+'–'+end}><TyreBadge compound={s.tyre}/> <small>{s.lap}–{end}</small></span>;
  })}</span>;
}

function StopSequence({stops,count=false}:{stops:Stop[];count?:boolean}) {
  return <span className="stop-sequence">{stops.map((s,i)=><span className="schedule-stop" key={s.lap}>{i>0 && <span className="schedule-arrow">→</span>}<span className="schedule-lap">L{s.lap}</span> <TyreBadge compound={s.tyre}/></span>)}
    {!stops.length && 'Stay out'}{count && <small>{stops.length} {stops.length===1?'stop':'stops'}</small>}</span>;
}

function wearRisk(plan:Omit<ForecastPlan,'id'>, from:number, to:number) {
  const estimate = plan.wearRisk?.[from];
  const life = estimate?.excessPct!=null ? `잔여 수명 ${estimate.excessPct}% 초과` : `수명 ${to-from+1}랩 초과`;
  return <>{estimate?.wearPct!=null && <span className="risk-fact">예상 마모 {estimate.wearPct}%</span>} <span className="risk-fact">{life}</span></>;
}

function PlanRisk({plan,frame}:{plan:Omit<ForecastPlan,'id'>;frame:Frame}) {
  if (!plan.lifeShortfall) return <>{plan.risk}</>;
  if (plan.tyreIssues?.length) return <span className="tyre-risk" lang="ko">{plan.tyreIssues.map(([from,to,tyre,reason])=>
    <span key={from}><span className="risk-fact">L{from}{to>from?'–'+to:''} <TyreBadge compound={tyre}/></span> {reason==='stock'?'세트 없음':reason==='weather'?'노면용 세트 없음':wearRisk(plan,from,to)}</span>)}</span>;
  // Earlier forecasts only carry the total deficit. Attribute it only when the fitted set explains it all.
  const first = plan.stop.lap - plan.lifeShortfall;
  if (!frame.previousPlans && frame.fittedLife!=null && first===frame.lap+frame.fittedLife) {
    return <span className="tyre-risk" lang="ko">L{first}{first<plan.stop.lap-1?'–'+(plan.stop.lap-1):''} <TyreBadge compound={frame.cars[frame.player].tyre}/> · 수명 {plan.lifeShortfall}랩 초과</span>;
  }
  return <span className="tyre-risk" lang="ko">세트 수명 {plan.lifeShortfall}랩 부족 · 구간 미확인</span>;
}

function RejoinForecast({frame,exit,pitLap}:{frame:Frame;exit?:TyreExit;pitLap:number}) {
  if (!exit) return <small lang="ko">피트 복귀 예측 대기 중</small>;
  const delayed=delayedExit(frame,exit,pitLap);
  return <div className="rejoin-forecast" aria-label="Pit exit forecast" data-shown-exit={pitLap}>
    <div className="rejoin-summary"><small>Est. rejoin · L{pitLap}</small><b>P{exit.position}</b>
      {delayed && <small aria-label="Pit delay scenario">If +2s · P{delayed}</small>}
      {exit.crossoverPosition && <small>{crossoverText(exit)}</small>}</div>
    <div className="rejoin-neighbours">{(['ahead','behind'] as const).map(side=>{
      const label = side==='ahead'?'Ahead':'Behind';
      return <span key={side} aria-label={label}><small>{label}</small><ExitNeighbour frame={frame} exit={exit} side={side}/></span>;
    })}</div>
  </div>;
}

export function upcomingStops(frame:Frame) {
  if (frame.automaticStrategy && frame.acceptedStops) return frame.acceptedStops;
  const observed=frame.observedStints ?? [];
  return frame.plan.stops.filter(s=>!observed.some(actual=>actual.lap===s.lap && actual.tyre===s.tyre)
    && !frame.pitComparisons?.some(p=>p.exitMs!=null && p.lap===s.lap && s.tyre===frame.cars[frame.player].tyre));
}

export function SelectedPlan({frame,compact=false}:{frame:Frame;compact?:boolean}) {
  const car=frame.cars[frame.player];
  const lane=frame.mode==='race' && frame.isRace!==false && car?.pit && !car.retired && !frame.paused &&
    !frame.raceFinished && frame.flag!=='RED' ? frame.laneForecast : undefined;
  const observed=frame.observedStints ?? [];
  const unserved=upcomingStops(frame);
  const next=unserved.find(s=>frame.mode==='grid' || s.lap>=frame.lap);
  const selected=!!frame.selectedPlan || frame.acceptedStops!=null || !!frame.plan.stops.length;
  const changes:Record<string,string>={weather:'노면 변화',observed_stop:'실제 타이어 교체',tyre_life:'타이어 수명',
    inventory_or_rules:'타이어 재고·교체 조건',missed_stop:'예정 피트 미실행',position_gain:'예상 순위 이득',
    tyre_life_recovered:'현재 타이어로 완주 가능',neutral_pit:'SC·VSC 피트 기회'};
  const exit=next && frame.forecast?.tyreExits?.[next.lap-(frame.predictionLap ?? frame.lap)];
  const showTarget=compact && selected && !lane && !frame.awaitingStint && !frame.pendingPitReview;
  const matching=showTarget && !frame.automaticStrategy && frame.forecast?.plans.find(plan=>{
    const stops=pitSchedule(plan,frame);
    return plan.id===frame.selectedPlan && stops.length===unserved.length &&
      stops.every((s,i)=>s.lap===unserved[i].lap && s.tyre===unserved[i].tyre);
  });
  const automatic=compact && frame.automaticStrategy;
  const estimate=automatic ? finishEstimate(frame) : undefined;
  const rank=estimate ? estimate.rank : frame.acceptedFinishPosition;
  const target=rank!=null ? 'P'+rank : matching ? centralFinish(matching) : '—';
  return <section className="weather-call current-plan" aria-label="Selected strategy"><small>{frame.automaticStrategy ? (frame.pitLocked && !frame.rainWatch ? 'Pit call locked' : 'Automatic race plan') : 'Current plan'}</small><div className="recommended-stops">
    {frame.selectedPlan && <b>Plan {frame.selectedPlan}</b>}
    {lane ? <span className="plan-waiting">In pit lane</span> :
      frame.rainWatch && !frame.awaitingStint ? <span className="plan-waiting">Stay out · {frame.rainWatch.lap ? 'Rain est. L'+frame.rainWatch.lap : 'Rain watch'}</span> :
      frame.awaitingStint || frame.pendingPitReview ? <span className="plan-waiting">{frame.awaitingStint?'Waiting for tyre history':'Checking pit strategy'}</span> :
      next ? <span className="next-compound"><StopSequence stops={[next]}/> {compounds[next.tyre]}</span> : selected ? <span>{unserved.length?'No upcoming stop':'Stay out'} · <TyreBadge compound={frame.cars[frame.player].tyre}/></span> : <span className="plan-waiting">Awaiting plan</span>}</div>
    {showTarget && !(automatic && (frame.rainWatch || car.pit || frame.planUnavailable)) &&
      <div className="plan-finish-target" aria-label="Projected finish target">
        <small>{estimate?.label ?? '목표 완주 · 예측'}</small><strong>{target}</strong>
      </div>}
    {!automatic && frame.planChangeReason && changes[frame.planChangeReason] && <small role="status">전략 변경 · {changes[frame.planChangeReason]}</small>}
    {lane ? <div className="rejoin-forecast" aria-label="Live pit exit estimate">
      <div className="rejoin-summary"><small>Est. exit</small><b>P{lane.rank}</b></div>
      <div className="rejoin-neighbours">
        <span><small>{lane.released?'Service':'Service so far'}</small><b>{lane.workMs==null?'—':(lane.workMs/1000).toFixed(2)+'s'}</b></span>
        <span><small>Hold so far</small><b>{lane.holdMs==null?'—':(lane.holdMs/1000).toFixed(2)+'s'}</b></span>
      </div>
    </div> : next && !frame.rainWatch && !frame.awaitingStint && !frame.pendingPitReview && <RejoinForecast frame={frame} exit={exit} pitLap={next.lap}/>}
    {observed.length>0 && <small>Last stop · L{observed[observed.length-1].lap} <TyreBadge compound={observed[observed.length-1].tyre}/></small>}
  </section>;
}

function PlanCells({plan,stops,lateRank}:{plan:Omit<ForecastPlan,'id'>;stops:Stop[];lateRank?:number}) {
  const [open,close]=plan.window;
  return <><td><StopSequence stops={stops} count/></td>
    <td><span className="pit-window">{!stops.length?'—':'L'+open+(open!==close?'–'+close:'')}</span></td>
    <td className="finish-range">{lateRank!=null ? 'P'+lateRank : centralFinish(plan)}</td><td data-risk={plan.risk.toLowerCase()}>{plan.risk}</td></>;
}

export function StrategyAnalysis({frame,ready,index,select,apply,compact=false}:{
  frame:Frame;ready:boolean;index:number;select:(n:number)=>void;apply:(n:number)=>void;compact?:boolean;

}) {

  const hoverTimer=useRef<number | undefined>(undefined);
  const pointerFocus=useRef(false);
  const clearHover=()=>window.clearTimeout(hoverTimer.current);
  useEffect(()=>clearHover,[]);
  const forecast=frame.forecast;
  const strategies=forecast?.plans ?? frame.previousPlans?.plans ?? [];
  const basis=forecast ? frame.predictionLap ?? frame.lap : frame.previousPlans?.lap ?? frame.lap;
  const pitPreview=!forecast && frame.cars[frame.player].pit ? frame.previousPlans : undefined;
  const fromLap=Math.max(1,!forecast && frame.previousPlans ? basis : frame.lap);
  const committed = upcomingStops(frame);
  const preview=forecast ?? frame.previousPlans;
  const outlook=forecast ? frame : {...frame,forecast:preview,predictionLap:basis,serviceForecast:null};

  return <section className="plan-comparison" aria-label="Strategy comparison">
    <div className="panel-tools"><h3>Plans {strategies.length && frame.mode!=='grid' ? <LapReference label={forecast?'Forecast from':pitPreview?'Before pit entry':'Last forecast'} lap={basis}/> : <small>{strategies.length?'Pre-race forecast':frame.forecastWait ?? 'Awaiting forecast'}</small>}</h3></div>
    <div className="work-scroll">{!compact && <>{frame.automaticStrategy ? <p>{frame.activeDirection ? '주행 데이터를 반영해 확정한 일정' : '스타트 타이어와 주행 데이터 수신 대기'}</p> : frame.directionMode && <p>{frame.activeDirection
        ? `Plan ${frame.activeDirection} · ${directionTitles[frame.activeDirection]} 운용 중. 피트 일정은 자동 갱신돼.`
        : forecast?.recommended ? `추천 · Plan ${forecast.recommended} ${directionTitles[forecast.recommended]}. 방향을 한 번 선택해.` : '방향 추천을 위한 레이스 데이터 대기'}
        {forecast?.directionTarget && ` · ${forecast.directionTarget[0]} 예상 피트 L${forecast.directionTarget[1]}`}</p>}{frame.strategyCall ? <p aria-label="Race strategy call">{frame.strategyCall.speech}</p> : frame.holdingPlan && <p>수락한 전략 유지</p>}
      {frame.attackUnavailable && <p>{frame.attackUnavailable}</p>}
      {frame.attackComparison?.attackRanks && <p aria-label="Accepted and attack comparison">
        {frame.attackComparison.overdue?'지금 피트로 보정한 기존 일정':'수락안'} P{frame.attackComparison.holdRanks[2]} · 공격안 P{frame.attackComparison.attackRanks[2]}
        {' · '}5개 시나리오에서 최대 {frame.attackComparison.upside}자리 이득 / {frame.attackComparison.downside}자리 손실
        {' · '}{frame.attackComparison.thresholdMs==null?'비교할 과거 오차 표본 부족':
        `예상 ${(frame.attackComparison.gainMs ?? 0)<0?'손실':'이득'} ${(Math.abs(frame.attackComparison.gainMs ?? 0)/1000).toFixed(1)}초 / 변경 기준 ${(frame.attackComparison.thresholdMs/1000).toFixed(1)}초`}</p>}
      {Object.entries(frame.raceAdvice ?? {}).map(([kind,text])=><p key={kind}>{text}</p>)}</>}<table className="plan-table"><thead><tr>{['Plan','Pit schedule','Pit window',compact && frame.automaticStrategy?'Central est.':'Est. finish','Risk'].map(h=><th scope="col" key={h}>{h}</th>)}</tr></thead>
      <tbody>{strategies.map((s,i)=>{
        const expanded = s.directionAvailable!==false && frame.mode==='race' && i===index;
        const stops = pitSchedule(s,frame).filter(stop=>stop.lap>=fromLap);
        const selected = frame.activeDirection && !frame.automaticStrategy ? s.id===frame.activeDirection : s.id===frame.selectedPlan && stops.length===committed.length
          && stops.every((stop,n)=>stop.lap===committed[n].lap && stop.tyre===committed[n].tyre);
        const late=forecast?.lateStint;
        const boxNow=late && stops.length===1 && stops[0].lap===frame.lap && stops[0].tyre===late.tyre;
        const lateRank=late && (!stops.length ? late.stayFinish : boxNow ? late.boxFinish : undefined);
        const title = frame.automaticStrategy && s.id==='A' ? '기본 전략 / 스테이 아웃' : frame.directionMode ? directionTitles[s.id] : late && !stops.length ? 'Stay out' : boxNow ? 'Box now' : s.id==='C' && stops.length===1 && (strategies[0]?.stops?.length ?? 0)>1
          ? 'One-stop' : titles[s.id];
        const target = stops[0];
        const exit = target && preview?.tyreExits?.[target.lap-basis];
        const hover = () => {if (s.directionAvailable!==false && frame.mode==='race' && i!==index) select(i);};
        return <Fragment key={s.id}><tr data-active={i===index} onPointerEnter={e=>{clearHover(); if(e.pointerType==='mouse') hoverTimer.current=window.setTimeout(hover,140);}}
          onPointerLeave={()=>{clearHover();pointerFocus.current=false;}} onPointerDown={()=>{clearHover();pointerFocus.current=true;}} onPointerUp={()=>{pointerFocus.current=false;}}>
          <td><button className="plan-choice" disabled={s.directionAvailable===false} aria-label={`Plan ${s.id} · ${title}`} aria-pressed={i===index}
            aria-expanded={frame.mode==='race'?expanded:undefined} onFocus={()=>{if(!pointerFocus.current) hover();}} onClick={()=>{clearHover();if(ready && forecast && !frame.automaticStrategy) apply(i); else select(i);}}>{selected && <span className="plan-check" aria-label="Selected">✓ </span>}Plan {s.id}
            {s.id===(forecast ?? frame.previousPlans)?.recommended && <span className="plan-rec">Recommended</span>}<small>{title}</small></button></td>
          {s.directionAvailable===false ? <td colSpan={4}>현재 실행 가능한 일정 없음</td> : <PlanCells plan={s} stops={stops} lateRank={lateRank}/>}</tr>
          {expanded && <tr className="plan-preview"><td colSpan={5}><section aria-label={'Plan '+s.id+' preview'}>
            <div className="preview-heading"><strong>Stints</strong></div>
            <StintBar fromLap={fromLap} total={frame.totalLaps} plan={{start:pitPreview?.startTyre ?? frame.cars[frame.player].tyre,stops}}/>
            {target && !compact && <><div className="pit-outlooks">
              <ServiceComparison frame={outlook} lap={target.lap}/>
              <AfterPit frame={frame} lap={target.lap} exit={exit}/>
            </div><RiskDetails frame={outlook} exit={exit}
              counts={preview?.cutScenarios?.[target.tyre]?.[target.lap-basis]}/></>}
            {!compact && !!s.lifeShortfall && <div className="plan-context"><PlanRisk plan={s} frame={frame}/></div>}
          </section></td></tr>}</Fragment>;
      })}
        {!strategies.length && Object.entries(frame.directionMode ? directionTitles : titles).map(([id,title])=><tr key={id}><td>Plan {id} · {title}</td>{['stop','time','finish','risk'].map(k=><td key={k}>—</td>)}</tr>)}</tbody></table></div>
  </section>;
}
