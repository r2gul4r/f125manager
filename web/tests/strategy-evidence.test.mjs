import {test} from 'node:test';
import assert from 'node:assert/strict';
import {acceptedText,committedAverage,comparisonText,cycleText,drivingReason,outcomeText,places} from '../src/strategyEvidence.ts';

test('driving reasons are short and prefer committed actions',()=>{
  assert.equal(drivingReason('neutral_pit','inside_error','VSC'),'VSC');
  assert.equal(drivingReason('cover',undefined,'TRACK CLEAR'),'COVER');
  assert.equal(drivingReason(null,'awaiting_crossover'),'GRIP CHECK');
  assert.equal(drivingReason(null,'position_risk'),'HOLD');
  assert.equal(drivingReason('other'),'');
});

test('a weighted decision reports expected places even when the central ranks tie',()=>{
  const expected={holdRank:3,attackRank:2.35,gain:.65,gainAfterError:.32,
    gainProbability:.75,sameProbability:.20,lossProbability:.05};
  const c={expected,change:true,attackStops:[{lap:13,tyre:'H'}],holdRanks:[3,3,3,3,3],attackRanks:[2,2,3,3,5]};
  assert.match(comparisonText({...c,change:false}),/Alt L13 H/);
  assert.match(comparisonText(c,'unchanged_evidence'),/Alt L13 H/);
  assert.equal(comparisonText(c),'Est. avg P3.00 → L13 H P2.35 · +0.65 pos');
  assert.equal(outcomeText(c),'Model · Gain 75% · Same 20% · Loss 5%');
  assert.equal(outcomeText({expected:{...expected,sameProbability:.65}}),'');
  assert.equal(outcomeText({}),'');
  assert.equal(comparisonText({...c,expected:{...expected,gain:NaN}}),'');
});

test('the decision-lap display survives a commit without attributing a gain to a missed stop',()=>{
  const risk={holdExpectation:{rank:9.29296875},expectation:{rank:8.94921875},places:1};
  assert.equal(acceptedText('position_gain',risk),'Est. avg P9.29 → P8.95 · +0.34 pos');
  assert.equal(acceptedText('missed_stop',risk),'Est. avg P8.95');
  assert.equal(acceptedText('neutral_pit',risk),'Est. avg P8.95');
  assert.equal(acceptedText('position_gain',{places:1}),'');
  assert.equal(acceptedText('position_gain',{expectation:{rank:NaN}}),'');
  assert.equal(acceptedText(undefined,risk),'');
});

test('session averages compare the executed call with its real incumbent, including no stop',()=>{
  const before=[{lap:13,tyre:'H'}], after=[{lap:14,tyre:'M'}];
  const expected={holdRank:2.75,attackRank:2.6,gain:.15};
  const c={change:true,expected,holdStops:before,attackStops:after};
  assert.equal(committedAverage(c,8,before,[{lap:6,tyre:'S'},...after]),expected);
  assert.equal(committedAverage({...c,attackStops:[]},8,before,[]),expected);
  assert.equal(committedAverage({...c,holdStops:[]},8,[],after),expected);
  assert.equal(committedAverage(c,14,before,after),undefined);
  assert.equal(committedAverage(c,8,after,after),undefined);
  assert.equal(committedAverage(c,8,before,before),undefined);
  assert.equal(committedAverage({...c,change:false},8,before,after),undefined);
  assert.equal(committedAverage({...c,expected:{...expected,gain:.1}},8,before,after),undefined);
  assert.equal(places(.001),'+<0.01 pos');
});

test('a pit scenario is not an observed stop, and gaps use the player perspective',()=>{
  const c={target:'RIV',observed:false,rivalLap:13,boxGapMs:802,waitGapMs:-621};
  assert.equal(cycleText(c),'RIV · if pit L13 · Est. box now 0.80s ahead / wait 1L 0.62s behind');
  assert.match(cycleText({...c,rivalLap:0}),/if no stop/);
  assert.match(cycleText({...c,observed:true,waitGapMs:0,thresholdMs:620}),/pit seen.*level · Margin 0.62s/);
});

test('only quote a hold comparison with two priced central ranks and an explicit schedule',()=>{
  const c={gainMs:1710,thresholdMs:800,holdRanks:[3,4,4,5,5],attackRanks:[2,2,3,3,4],attackStops:[{lap:15,tyre:'M'}]};
  assert.equal(comparisonText(c),'Est. hold P4 / L15 M P3 · +1.71s · Margin 0.80s');
  assert.equal(comparisonText({...c,gainMs:0,attackStops:[]}),'Est. hold P4 / Stay out P3 · 0.00s · Margin 0.80s');
  for (const e of [{thresholdMs:null},{attackStops:undefined},{holdRanks:[1]},{attackRanks:[]}])
    assert.equal(comparisonText({...c,...e}),'');
});
