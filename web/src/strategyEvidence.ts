import type {Stop as ScheduledStop} from './timing.ts';

export type PitCondition = {
  target:string; state:'watch'|'hold'|'call'; kind:string; observed:boolean;
  boxGapMs:number; waitGapMs:number; rivalLap:number; blocked?:string; thresholdMs?:number|null;
};
export type Comparison = {
  attackRanks?:number[]; holdRanks?:number[]; gainMs?:number|null; thresholdMs?:number|null;
  holdStops?:ScheduledStop[];
  attackStops?:ScheduledStop[]; change?:boolean;
  expected?:{
    holdRank:number; attackRank:number; gain:number; gainAfterError:number|null;
    gainProbability:number; sameProbability:number; lossProbability:number;
    timeGainMs?:number;
  };
};

export type DecisionDisplay = {
  lap:number; average:number|null; previous?:ScheduledStop[];
  reason?:string|null; expected?:Comparison['expected'];
};

export function validRank(rank?:number|null) {
  return rank!=null && Number.isFinite(rank) && rank>=1 && rank<=24 ? rank : undefined;
}

export function confirmedPrice(display?:DecisionDisplay|null) {
  const e=display?.expected;
  if (!e || !display?.previous || !validRank(e.holdRank) || !validRank(e.attackRank)
      || e.attackRank!==display.average || !Number.isFinite(e.gain)
      || Math.abs(e.holdRank-e.attackRank-e.gain)>1e-6) return;
  return e;
}

// A pit on L15 includes driving L15. The first counted lap is the current lap.
export function tyreReserve(lap:number, life:number|null|undefined, until?:number|null) {
  if (life==null || !Number.isInteger(life) || life<0 || !Number.isInteger(lap) || lap<1
      || until==null || !Number.isInteger(until) || until<lap) return;
  const limit=lap+life-1;
  return {limit, margin:limit-until};
}

const reasons:Record<string,string>={
  neutral_pit:'SC', weather:'WEATHER', cover:'COVER', overcut:'OVERCUT',
  tyre_life:'TYRE LIFE', inventory_or_rules:'SET LIMIT', missed_stop:'REPLAN',
  tyre_life_recovered:'STAY OUT', position_gain:'POSITION', observed_stop:'NEW SET'
};

export function drivingReason(change?:string|null, hold?:string, flag?:string) {
  if (change==='neutral_pit' && flag==='VSC') return 'VSC';
  if (change && reasons[change]) return reasons[change];
  if (hold==='awaiting_crossover') return 'GRIP CHECK';
  if (hold==='inside_error' || hold==='position_risk') return 'HOLD';
  return '';
}

export function cycleText(c:PitCondition) {
  const gap=(ms:number)=>ms===0?'level':(Math.abs(ms)/1000).toFixed(2)+'s '+(ms>0?'ahead':'behind');
  const signal=c.observed?'pit seen':c.rivalLap?'if pit L'+c.rivalLap:'if no stop';
  const margin=c.thresholdMs==null?'':' · Margin '+(c.thresholdMs/1000).toFixed(2)+'s';
  return c.target+' · '+signal+' · Est. box now '+gap(c.boxGapMs)+' / wait 1L '+gap(c.waitGapMs)+margin;
}

export function places(gain:number) {
  return (gain>0?'+':gain<0?'−':'')+
    (gain && Math.abs(gain)<.005?'<0.01':Math.abs(gain).toFixed(2))+' pos';
}

export type RankEstimate = {
  expectation?:{rank:number}; holdExpectation?:{rank:number};
  places?:number; best?:number; worst?:number;
};

export function acceptedText(reason?:string,risk?:RankEstimate) {
  // Once a new revision is committed, the next render has no open comparison.
  // Its saved price belongs to this decision lap only. A repair may have been
  // priced against a provisional replacement, so only quote its own rank.
  const after=risk?.expectation?.rank, before=risk?.holdExpectation?.rank;
  if (!reason || after==null || !(after>=1 && after<=24)) return '';
  if (['position_gain','cover','overcut'].includes(reason) &&
      before!=null && before>after && before<=24) {
    return 'Est. avg P'+before.toFixed(2)+' → P'+after.toFixed(2)+' · '+places(before-after);
  }
  return 'Est. avg P'+after.toFixed(2);
}

type Stop={lap:number;tyre:string|null};
export function committedAverage(c:Comparison|undefined, lap:number, prior:Stop[]|undefined, schedule:Stop[]) {
  // A repair can compare two new alternatives, even though the superseded
  // schedule was already impossible. Never give that gain to the old plan.
  if (!c?.change || !c.expected || !c.holdStops || !c.attackStops || !prior) return;
  const same=(a:Stop[], b:Stop[])=>a.length===b.length &&
    a.every((s,i)=>s.lap===b[i].lap && s.tyre===b[i].tyre);
  if (prior.some(s=>s.lap<lap) || !same(c.holdStops,prior)
      || !same(c.attackStops,schedule.filter(s=>s.lap>=lap))) return;
  const e=c.expected;
  if ([e.holdRank,e.attackRank,e.gain].every(Number.isFinite) &&
      Math.abs(e.holdRank-e.attackRank-e.gain)<1e-6) return e;
}

export function comparisonText(c?:Comparison|null,holdReason?:string|null) {
  if (!c?.attackStops) return '';
  const first=c.attackStops[0];
  const choice=first?'L'+first.lap+' '+first.tyre:'Stay out';
  const e=c.expected;
  if (e) {
    if (![e.holdRank,e.attackRank,e.gain].every(Number.isFinite)) return '';
    // Price eligibility can precede the evidence or notice required for a call.
    const option=c.change && !holdReason?' → ':' / Alt ';
    return 'Est. avg P'+e.holdRank.toFixed(2)+option+choice+' P'+e.attackRank.toFixed(2)+' · '+places(e.gain);
  }
  if (c.gainMs==null || c.thresholdMs==null || !c.holdRanks?.[2] || !c.attackRanks?.[2]) return '';
  const gain=(c.gainMs>0?'+':'')+(c.gainMs/1000).toFixed(2)+'s';
  return 'Est. hold P'+c.holdRanks[2]+' / '+choice+' P'+c.attackRanks[2]+' · '+gain+' · Margin '+(c.thresholdMs/1000).toFixed(2)+'s';
}

export function outcomeSplit(e?:Comparison['expected']) {
  if (!e) return;
  const p=[e.gainProbability,e.sameProbability,e.lossProbability];
  if (!p.every(x=>Number.isFinite(x) && x>=0 && x<=1) || Math.abs(p[0]+p[1]+p[2]-1)>1e-6) return;
  // Rounded cumulative boundaries keep the displayed split at 100%.
  const gain=Math.round(100*p[0]),through=Math.round(100*(p[0]+p[1]));
  return [gain,through-gain,100-through];
}

export function outcomeText(c?:Comparison|null) {
  const split=outcomeSplit(c?.expected);
  return split ? 'Model · Gain '+split[0]+'% · Same '+split[1]+'% · Loss '+split[2]+'%' : '';
}
