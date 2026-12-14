import type {Frame, RivalForecast, Stop, TyreExit} from './timing.ts';
import {validRank} from './strategyEvidence.ts';

export const changeLabels:Record<string,string>={
  initial:'Opening plan', position_gain:'Position gain', cover:'Cover', overcut:'Overcut',
  neutral_pit:'Safety car', weather:'Weather change', tyre_life:'Tyre life',
  inventory_or_rules:'Tyre availability / rules', missed_stop:'Missed stop',
  tyre_life_recovered:'Stay out', observed_stop:'New tyres fitted'
};

export function currentDecision(frame:Frame) {
  const d=frame.decisionDisplay;
  if (d?.lap===frame.lap && !frame.pendingPitReview && !frame.awaitingStint && !frame.rainWatch
      && !frame.planUnavailable && !frame.cars[frame.player]?.pit && !frame.raceFinished
      && frame.flag!=='RED' && frame.acceptedStops!=null) return d;
}

// Never round the two plans before comparing them. Both may display P9.
export function finishEstimate(frame:Frame) {
  const average=validRank(currentDecision(frame)?.average);
  if (average!=null) return {label:'Est. finish',rank:Math.round(average)};
  const central=validRank(frame.acceptedFinishPosition);
  return {label:central!=null?'Central est.':'Est. finish',rank:central==null?undefined:Math.round(central)};
}

export function delayedExit(frame:Frame,exit:TyreExit,pitLap:number) {
  const risk=frame.delayPreview;
  if (risk && frame.mode==='race' && !frame.paused && !frame.raceFinished && frame.flag!=='RED' &&
      !frame.cars[frame.player]?.pit && !frame.cars[frame.player]?.retired && frame.lap===pitLap && risk.lap===pitLap &&
      !exit.crossoverPosition && risk.normal===exit.position && risk.plusTwo>risk.normal) return risk.plusTwo;
}

export function reviewedOption(frame:Frame) {
  const c=frame.decisionComparison, stops=frame.acceptedStops;
  const e=c?.expected;
  // Open alternatives are priced against the current plan. Recovery options
  // can have a different, provisional baseline and must not be labelled "hold".
  if (!c?.attackStops || !c.holdStops || !stops || !e || !validRank(e.holdRank)
      || !validRank(e.attackRank) || !Number.isFinite(e.gain)
      || Math.abs(e.holdRank-e.attackRank-e.gain)>1e-6
      || c.holdStops.length!==stops.length || c.holdStops.some((s,i)=>
        s.lap!==stops[i].lap || s.tyre!==stops[i].tyre || s.lap<frame.lap)) return;
  return {stops:c.attackStops, price:e};
}

export function firstChange(before:Stop[],after:Stop[]) {
  let i=0;
  while (i<before.length && i<after.length && before[i].lap===after[i].lap
      && before[i].tyre===after[i].tyre) i++;
  if (i===before.length && i===after.length) return;
  return {from:before.at(i),to:after.at(i)};
}

export function undercutPace(frame:Frame, rival?:RivalForecast) {
  if (frame.flag!=='TRACK CLEAR' || rival?.nextPitLap==null || !Number.isFinite(rival.undercutMs)) return;
  // Rust reports the rival's existing lap minus our lap on replacement tyres.
  const ms=rival.undercutMs;
  if (Math.abs(ms)<5) return 'Level';
  return (Math.abs(ms)/1000).toFixed(2)+'s '+(ms>0?'faster':'slower');
}

export function pitWindow(r?:RivalForecast) {
  const span=r?.window;
  if (!span || !r?.nextPitLap || !Number.isInteger(span[0]) || span[0]<1
      || !Number.isInteger(span[1]) || span[1]<span[0]) return;
  return 'L'+span[0]+(span[0]===span[1]?'':'–'+span[1]);
}

export function withinThree(r?:RivalForecast) {
  const p=r?.probability?.[1];
  return p!=null && Number.isFinite(p) && p>=0 && p<=100 ? p+'%' : undefined;
}

export function cutWarning(frame:Frame, code:string, defending:boolean) {
  if (frame.flag!=='TRACK CLEAR' || frame.pendingPitReview || frame.awaitingStint
      || frame.rainWatch || !frame.forecast || frame.raceFinished || frame.paused) return;
  const c=frame.conditionalPit;
  if (c?.target===code && c.observed) return c.state==='call'
    ? (c.kind==='overcut'?'Overcut':'Cover') : 'Pit seen';
  // Rust compares the order after both drivers have pitted. A faster
  // fresh lap by itself cannot establish an undercut.
  const tactic=frame.forecast.tactic;
  if (!tactic?.strong || tactic.target!==code || tactic.at!==frame.lap ||
      !frame.forecast.rivals?.[code] || !frame.acceptedStops?.length) return;
  if (defending && tactic.kind==='cover') return 'Cut risk';
  if (!defending && tactic.kind==='undercut') return 'Cut chance';
}

export function rejoinTraffic(frame:Frame, next?:Stop) {
  const fc=frame.forecast;
  const offset=next ? next.lap-(frame.predictionLap ?? frame.lap) : -1;
  const exit=fc?.tyreExits?.[offset];
  if (!exit?.trafficAhead || !fc?.trafficWindowMs) return;
  return {cars:exit.trafficAhead.length, seconds:fc.trafficWindowMs/1000};
}
