import type {Action, Frame, ForecastPlan, Plan} from './timing.ts';

export interface Editor {cursor:number; message?:string}

export function pitSchedule(plan:Omit<ForecastPlan,'id'>,frame:Frame) {
  if (plan.stops) return plan.stops;
  const later = frame.mode==='grid'?[]:frame.plan.stops.filter(s=>s.lap>=frame.lap).slice(1).filter(s=>s.lap>plan.stop.lap);
  return [plan.stop,...later];
}

export function editPlan(state:Editor,action:Action,frame:Frame): {editor:Editor;confirm?:Plan;replaceFuture?:boolean} {
  const {cursor}=state;
  const count=frame.mode==='grid'?0:((frame.forecast ?? frame.previousPlans)?.plans.length ?? 0);
  if (action==='back' || !count || frame.canPlan===false || !frame.cars[frame.player] || frame.cars[frame.player].retired)
    return {editor:{cursor:0}};
  if (action!=='ok') {
    const step=action==='up' || action==='left'?-1:1;
    for (let offset=1;offset<=count;offset++) {
      const next=(cursor+step*offset+count)%count;
      const row=(frame.forecast ?? frame.previousPlans)?.plans[next];
      if (row?.directionAvailable!==false) return {editor:{cursor:next}};
    }
    return {editor:state};
  }
  if (frame.automaticStrategy) return {editor:state};
  const strategy=frame.forecast?.plans[cursor];
  if (strategy?.directionAvailable===false) return {editor:state};
  const stops=strategy ? pitSchedule(strategy,frame) : undefined;
  if (!stops) return {editor:state};
  if (stops.some(s=>s.lap<Math.max(1,frame.lap) || (frame.availableTyres && !frame.availableTyres.includes(s.tyre))))
    return {editor:{cursor,message:'랩 또는 가용 타이어 변경 · 플랜을 다시 선택해'}};
  return {editor:{cursor},confirm:{start:frame.plan.start,
    stops:structuredClone(frame.source || frame.mode==='grid'?stops:stops.slice(0,1))},replaceFuture:!!frame.source};
}
