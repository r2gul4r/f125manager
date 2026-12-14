import {test} from 'node:test';
import assert from 'node:assert/strict';
import {confirmedPrice, outcomeSplit, tyreReserve, validRank} from '../src/strategyEvidence.ts';
import {currentDecision, cutWarning, delayedExit, finishEstimate, firstChange, pitWindow, rejoinTraffic, reviewedOption, undercutPace, withinThree} from '../src/dduForecast.ts';

const old=[{lap:13,tyre:'H'}], chosen=[{lap:15,tyre:'H'}];
const expected={holdRank:9.29296875,attackRank:8.94921875,gain:.34375,gainAfterError:.22265625,
  gainProbability:.32421875,sameProbability:.578125,lossProbability:.09765625};
const display={lap:4,average:expected.attackRank,previous:old,reason:'position_gain',expected};
const frame={lap:4,flag:'TRACK CLEAR',decisionDisplay:display,acceptedStops:chosen,cars:[{}],player:0};

test('confirmed model probabilities belong to the displayed revision price',()=>{
  assert.deepEqual(confirmedPrice(currentDecision(frame)),expected);
  assert.deepEqual(outcomeSplit(expected),[32,58,10]);
  assert.equal(confirmedPrice({...display,average:8}),undefined);
  assert.equal(confirmedPrice({...display,previous:undefined}),undefined);
  assert.equal(confirmedPrice({...display,expected:{...expected,gain:1}}),undefined);
  assert.equal(outcomeSplit({...expected,gainProbability:null}),undefined);
  assert.equal(outcomeSplit({...expected,sameProbability:1}),undefined);
  assert.equal(validRank(NaN),undefined);
  assert.equal(validRank(25),undefined);
  for (const patch of [{lap:5},{flag:'RED'},{acceptedStops:undefined},{pendingPitReview:true},
    {cars:[{pit:true}]},{raceFinished:true},{rainWatch:{lap:5}}])
    assert.equal(currentDecision({...frame,...patch}),undefined);
});

test('a held option requires the full incumbent and is never a confirmed change',()=>{
  const comparison={holdStops:old,attackStops:chosen,expected};
  assert.equal(reviewedOption({...frame,decisionComparison:comparison}),undefined);
  assert.equal(reviewedOption({...frame,acceptedStops:[...old,...chosen],decisionComparison:comparison}),undefined);
  assert.deepEqual(reviewedOption({...frame,acceptedStops:old,decisionComparison:comparison}),{stops:chosen,price:expected});
  assert.deepEqual(firstChange(old,chosen),{from:old[0],to:chosen[0]});
  assert.deepEqual(firstChange(old,[]),{from:old[0],to:undefined});
  assert.deepEqual(firstChange([],old),{from:undefined,to:old[0]});
  const from={lap:25,tyre:'S'},to={lap:25,tyre:'M'};
  assert.deepEqual(firstChange([...old,from],[...old,to]),{from,to});
  assert.equal(firstChange(old,old),undefined);
});

test('the finish badge rounds once and keeps odds from the unrounded pair',()=>{
  const f={...frame,acceptedFinishPosition:8};
  assert.deepEqual(finishEstimate(f),{label:'Est. finish',rank:9});
  assert.equal(finishEstimate({...f,decisionDisplay:{...display,average:expected.holdRank}}).rank,9);
  assert.deepEqual(outcomeSplit(confirmedPrice(currentDecision(f))),[32,58,10]);
  assert.equal(f.decisionDisplay.average,8.94921875);
  assert.deepEqual(finishEstimate({...f,lap:5}),{label:'Central est.',rank:8});
  for (const [average,rank] of [[1,1],[1.499,1],[1.5,2],[23.99,24],[0,8],[NaN,8],[25,8]]) {
    assert.equal(finishEstimate({...f,decisionDisplay:{...display,average}}).rank,rank);
  }
  assert.equal(finishEstimate({...frame,lap:5}).rank,undefined);
});

test('one-lap undercut pace uses the sign of rival lap minus our new lap',()=>{
  const rival={nextPitLap:10,undercutMs:-914};
  assert.equal(undercutPace(frame,rival),'0.91s slower');
  assert.equal(undercutPace(frame,{...rival,undercutMs:1230}),'1.23s faster');
  assert.equal(undercutPace(frame,{...rival,undercutMs:0}),'Level');
  assert.equal(undercutPace({...frame,flag:'SC'},rival),undefined);
  assert.equal(undercutPace(frame,{...rival,nextPitLap:null}),undefined);
  assert.equal(undercutPace(frame,{...rival,undercutMs:NaN}),undefined);
});

test('delayed rejoin belongs to the same pit call and exit prediction',()=>{
  const f={...frame,mode:'race',delayPreview:{lap:4,normal:12,plusTwo:14}};
  const exit={position:12};
  assert.equal(delayedExit(f,exit,4),14);
  assert.equal(delayedExit(f,exit,5),undefined);
  assert.equal(delayedExit(f,{position:11},4),undefined);
  assert.equal(delayedExit(f,{...exit,crossoverPosition:8},4),undefined);
  assert.equal(delayedExit({...f,paused:true},exit,4),undefined);
});

test('fitted set reserve includes the pit lap and allows a negative margin',()=>{
  assert.deepEqual(tyreReserve(4,12,15),{limit:15,margin:0});
  assert.deepEqual(tyreReserve(4,9,15),{limit:12,margin:-3});
  assert.deepEqual(tyreReserve(4,1,4),{limit:4,margin:0});
  assert.deepEqual(tyreReserve(4,0,4),{limit:3,margin:-1});
  for (const left of [null,undefined,NaN,-1]) assert.equal(tyreReserve(4,left,12),undefined);
  assert.equal(tyreReserve(4,12,2),undefined);
});

test('traffic is indexed at the planned exit, including an empty pack',()=>{
  const forecast={trafficWindowMs:3000,tyreExits:[{}, {trafficAhead:[['AAA',450]]}, {trafficAhead:[]}]};
  const f={...frame,forecast,predictionLap:14};
  assert.deepEqual(rejoinTraffic(f,chosen[0]),{cars:1,seconds:3});
  assert.deepEqual(rejoinTraffic({...f,predictionLap:13},chosen[0]),{cars:0,seconds:3});
  assert.equal(rejoinTraffic(f),undefined);
  assert.equal(rejoinTraffic(f,old[0]),undefined);
});

test('pit warnings need an engine comparison, not just fresh tyre pace',()=>{
  const rival={probability:[0,6,31],window:[7,11],nextPitLap:10,undercutMs:720,overcutMs:-430};
  assert.equal(pitWindow(rival),'L7–11');
  assert.equal(pitWindow({...rival,nextPitLap:null}),undefined);
  assert.equal(withinThree(rival),'6%');
  assert.equal(withinThree({...rival,probability:[10,0]}),'0%');
  assert.equal(withinThree({}),undefined);
  const f={...frame,forecast:{rivals:{ANT:rival}}};
  assert.equal(cutWarning(f,'ANT',false),undefined);
  f.forecast.tactic={strong:true,kind:'undercut',target:'ANT',at:4};
  assert.equal(cutWarning(f,'ANT',false),'Cut chance');
  assert.equal(cutWarning(f,'ANT',true),undefined);
  assert.equal(cutWarning({...f,acceptedStops:[]},'ANT',false),undefined);
  f.forecast.tactic.kind='cover';
  assert.equal(cutWarning(f,'ANT',true),'Cut risk');
  assert.equal(cutWarning({...f,flag:'SC'},'ANT',true),undefined);
  assert.equal(cutWarning({...f,lap:5},'ANT',true),undefined);
  assert.equal(cutWarning({...f,conditionalPit:{observed:true,target:'ANT',state:'call',kind:'cover'}},'ANT',true),'Cover');
});
