import {RankDriver} from './RankDriver';
import {SelectedPlan} from './RaceAnalysis';
import {TyreBadge} from './TyreBadge';
import {
  changeLabels, currentDecision, delayedExit, finishEstimate, firstChange, rejoinTraffic,
  reviewedOption, undercutPace, withinThree
} from './dduForecast';
import {confirmedPrice, outcomeSplit, tyreReserve, validRank} from './strategyEvidence';
import {compounds, type Car, type Frame, type Stop} from './timing';
import './strategyDdu.css';

const holds:Record<string,string>={
  inside_error:'Gain within error', position_risk:'Position risk', unchanged_evidence:'No new evidence',
  no_alternative:'No better option', insufficient_data:'Limited data', awaiting_crossover:'Waiting for grip',
  no_price:'Awaiting estimates', notice_locked:'Pit call locked', confirm_delay:'Checking pit delay'
};

function lapCount(n:number) {
  return n+(n===1?' lap':' laps');
}

function PlanBand({frame,next}:{frame:Frame;next?:Stop}) {
  const finish=finishEstimate(frame);
  const tyre=tyreReserve(frame.lap,frame.fittedLife,next?.lap ?? frame.totalLaps);
  const label=!next?'To finish':frame.pitLocked?'Pit call locked':'Next stop';
  return <section className="plan-band" aria-label="Selected strategy">
    <div className="plan-call">
      <span>{frame.selectedPlan && <>Plan {frame.selectedPlan}<i/></>}{label}</span>
      <strong>{next ? <>L{next.lap} <TyreBadge compound={next.tyre}/> {next.tyre==='I'?'Inter':compounds[next.tyre]}</>
        : <>Stay out <TyreBadge compound={frame.cars[frame.player].tyre}/></>}</strong>
    </div>
    <div className="plan-life">
      <span>{tyre && !frame.fittedLife?'Limit reached':'Est. tyre limit'+(tyre?' · L'+tyre.limit:'')}</span>
      <strong data-short={tyre && tyre.margin<0}>{tyre
        ? lapCount(Math.abs(tyre.margin))+(tyre.margin<0?' short':' spare') : '—'}</strong>
    </div>
    <div className="plan-finish" aria-label="Projected finish target">
      <span>{finish.label}</span><strong>{finish.rank?'P'+finish.rank:'—'}</strong>
    </div>
  </section>;
}

function Neighbour({ahead=false,car,rank,ms}:{ahead?:boolean;car?:Car;rank?:number;ms?:number|null}) {
  return <div className="order-pair">
    <span>{ahead?'Ahead':'Behind'}</span>
    {car ? <RankDriver car={car} rank={rank ?? car.position}/> : <span>—</span>}
    <strong>{car && ms!=null && Number.isFinite(ms) && ms>=0 ? <>{(ms/1000).toFixed(3)}<small>s</small></> : '—'}</strong>
  </div>;
}

function OnTrack({frame}:{frame:Frame}) {
  const me=frame.cars[frame.player];
  const at=(position:number)=>frame.cars.find(c=>c.position===position && !c.retired);
  const ahead=me.position>1?at(me.position-1):undefined;
  const behind=me.position>0?at(me.position+1):undefined;
  function outlook(car:Car|undefined, front:boolean) {
    if (!car) return '—';
    if (car.pit) return 'In pit';
    if (frame.conditionalPit?.target===car.code && frame.conditionalPit.observed) return 'Pit seen';
    const rival=frame.forecast?.rivals?.[car.code];
    return (front?undercutPace(frame,rival):withinThree(rival)) ?? '—';
  }
  // An interval belongs to the following car, not to the leader of the pair.
  return <section className="order-panel" aria-label="On track">
    <div className="order-strip"><span>On track</span><small>Lap {frame.lap}</small><b>{me.position?'P'+me.position:'—'}</b></div>
    <Neighbour ahead car={ahead} ms={me.intervalMs}/>
    <Neighbour car={behind} ms={behind?.intervalMs}/>
    <div className="order-stats">
      <div><span>Undercut pace</span><strong>{outlook(ahead,true)}</strong></div>
      <div><span>{behind?behind.code+' pit':'Pit'} within 3L</span><strong>{outlook(behind,false)}</strong></div>
    </div>
  </section>;
}

function Rejoin({frame,next}:{frame:Frame;next?:Stop}) {
  const exit=next && frame.forecast?.tyreExits?.[next.lap-(frame.predictionLap ?? frame.lap)];
  const rank=validRank(exit?.position);
  const traffic=rejoinTraffic(frame,next);
  const delay=next && exit && delayedExit(frame,exit,next.lap);
  const find=(code:string|null)=>frame.cars.find(c=>c.code===code);
  return <section className="order-panel projected" aria-label="Pit exit forecast" data-shown-exit={next?.lap}>
    <div className="order-strip rejoin-summary">
      <span>Est. rejoin</span>{next && <small>Lap {next.lap}</small>}<b>{rank?'P'+rank:'—'}</b>
    </div>
    {!exit || !rank ? <div className="order-empty">{next?'Awaiting exit forecast':'No pit planned'}</div> : <>
      <Neighbour ahead car={find(exit.before)} rank={rank-1} ms={exit.aheadGapMs}/>
      <Neighbour car={find(exit.after)} rank={rank+1} ms={exit.behindGapMs}/>
      <div className="order-stats">
        <div>
          <span>{traffic?'Traffic within '+traffic.seconds+'s':'Rejoin traffic'}</span>
          <strong>{traffic?traffic.cars+(traffic.cars===1?' car':' cars')+' ahead':'—'}</strong>
        </div>
        {delay && <div className="delay-risk" aria-label="Pit delay scenario">
          <span>If +2s · P{delay}</span>
        </div>}
        {exit.crossoverPosition && <div><span>Weather response</span><strong>P{exit.crossoverPosition}</strong></div>}
      </div>
    </>}
  </section>;
}

function StopMark({stop}:{stop?:Stop}) {
  return stop ? <>L{stop.lap} <TyreBadge compound={stop.tyre}/></> : <>Stay out</>;
}

function gap(ms:number) {
  return (ms<0?'−':ms>0?'+':'')+(Math.abs(ms)/1000).toFixed(2)+'s';
}

function Decision({frame,stops}:{frame:Frame;stops:Stop[]}) {
  const display=currentDecision(frame);
  const change=display?.previous && firstChange(display.previous,stops);
  const option=!change && frame.holdReason ? reviewedOption(frame) : undefined;
  const alternative=option && firstChange(stops,option.stops);
  const price=change ? confirmedPrice(display) : alternative ? option?.price : undefined;
  const split=outcomeSplit(price);
  const reason=change ? changeLabels[display?.reason ?? ''] :
    holds[frame.holdReason ?? ''] ?? (frame.pitLocked?'Pit call locked':frame.decisionAction==='initial'?'Opening plan':'Current schedule');
  const c=frame.conditionalPit;
  const until=stops[0]?.lap ?? frame.totalLaps;
  const tyre=tyreReserve(frame.lap,frame.fittedLife,until);
  // A rejected alternative is priced against the active plan. Never show it as a new call.
  const baseline=!change?'active plan':!display?.previous?.length?'no stop':
    display.previous.length===1 && stops.length<=1 && change.from?.lap!==change.to?.lap
      ? 'L'+display.previous[0].lap+' stop' : 'old plan';
  return <section className="order-panel ddu-decision" aria-label="Strategy decision">
    <div className="order-strip">
      <span>{change?'Plan changed':alternative?'Plan held':'Active plan'}</span>
      <small>{reason}</small>
      {change ? <div className="plan-delta">
        <span><StopMark stop={change.from}/></span>
        <svg viewBox="0 0 24 18" aria-label="to"><path d="M0 9h21M14 2l7 7-7 7" stroke="currentColor" fill="none" strokeWidth="2.75"/></svg>
        <StopMark stop={change.to}/>
      </div> : alternative ? <div className="plan-delta"><small>Alt.</small><StopMark stop={alternative.to}/></div> : null}
    </div>
    {price && split ? <div className="finish-odds">
      <div>{change?'Finish odds':'Alt. odds'}<span>vs. {baseline}</span></div>
      <div className="decision-outcomes" aria-label="Modelled outcome probabilities">
        {['Higher','Same','Lower'].map((label,i)=><div key={label}>{label}<b>{split[i]}%</b></div>)}
        <div className="odds-bar" aria-hidden="true">
          {[price.gainProbability,price.sameProbability,price.lossProbability].map((n,i)=><i key={i} style={{width:n*100+'%'}}/>)}
        </div>
      </div>
    </div> : <div className="order-stats">
      {c ? <>
        <div><span>{c.target} · {c.observed?'Pit seen':'Predicted stop'}</span><strong>{c.rivalLap?'L'+c.rivalLap:'Stay out'}</strong></div>
        <div><span>Box now · Est. gap</span><strong>{gap(c.boxGapMs)}</strong></div>
        <div><span>Wait 1L · Est. gap</span><strong>{gap(c.waitGapMs)}</strong></div>
      </> : <>
        <div><span>Stops left</span><strong>{stops.length}</strong></div>
        <div><span>To {stops.length?'pit':'finish'}</span><strong>{until?lapCount(until-frame.lap+1):'—'}</strong></div>
        <div><span>Est. life left</span><strong>{tyre?lapCount(tyre.limit-frame.lap+1):'—'}</strong></div>
      </>}
    </div>}
  </section>;
}

export function StrategyDdu({frame,receiving}:{frame:Frame;receiving:boolean}) {
  const me=frame.cars[frame.player];
  const stops=frame.acceptedStops;
  const waiting=!receiving?'Waiting for telemetry':frame.paused?'Session paused':
    frame.flag==='RED'?'Red flag · Check restart plan':me.pit?'In pit lane':
    frame.awaitingStint?'Waiting for tyre history':
    frame.rainWatch?'Stay out · '+(frame.rainWatch.lap?'Rain est. L'+frame.rainWatch.lap:'Rain watch'):
    frame.pendingPitReview || frame.planUnavailable?'Checking pit strategy':
    stops?.some(s=>s.lap<frame.lap)?'Awaiting plan':'';
  if (waiting || !stops) {
    // Older recordings can contain a selected plan without a committed schedule.
    const lane=receiving && me.pit && frame.laneForecast && !frame.paused && frame.flag!=='RED';
    if (lane || (!waiting && !stops && frame.selectedPlan)) {
      return <section className="race-strategy"><SelectedPlan frame={frame} compact/></section>;
    }
    return <section className="decision-waiting" aria-label="Selected strategy"><span role="status">{waiting || 'Awaiting plan'}</span></section>;
  }
  return <section className="ddu-decisions">
    <PlanBand frame={frame} next={stops[0]}/>
    <div className="order-compare"><OnTrack frame={frame}/><Rejoin frame={frame} next={stops[0]}/></div>
    <Decision frame={frame} stops={stops}/>
  </section>;
}
