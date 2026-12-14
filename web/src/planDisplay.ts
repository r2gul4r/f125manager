import type {Frame, RaceForecast, ServiceForecast, TyreExit} from './timing.ts';

const confirmExitMs = 2000;
const maxExitHoldMs = 4000;

interface DisplayedExit {
  row: TyreExit;
  service: ServiceForecast|null;
  lastMatch: number;
  candidate?: string;
  since: number;
}

// Publish one comparable A/B/C set per lap.
export class PlanDisplay {
  private context = '';
  private stock?:string;
  private published?: Pick<RaceForecast,'plans'|'recommended'|'cleanSamples'>;
  private exits: DisplayedExit[] = [];
  private exitContext = '';
  private lastSample = 0;

  update(frame:Frame|null, sampleMs=performance.now()):Frame|null {
    const me=frame?.cars[frame.player];
    if (!frame || !me || frame.mode!=='race' || me.retired) {
      this.context='';
      this.stock=undefined;
      this.published=undefined;
      this.exits=[];
      return frame;
    }
    const context=JSON.stringify([frame.directionMode,frame.activeDirection,frame.directionMode && frame.forecast?.plans.map(p=>[p.directionAvailable,p.stops]),frame.session,frame.recordingHold,me.code,frame.lap,frame.flag,
      frame.weather.surface,frame.weather.rain,frame.weather.outlook?.map(x=>x.rain),
      me.pit,me.tyre,frame.forecast?.lateStint?.action,frame.forecast?.lateStint?.tyre,
      frame.holdingPlan,frame.holdingPlan && frame.plan?.stops,frame.strategyCall?.kind,frame.strategyCall?.target,frame.strategyCall?.at,frame.strategyCall?.tyre,
      frame.strategyCall && frame.holdingPlan===false && frame.forecast?.plans.find(p=>p.id===frame.forecast?.recommended)?.stops]);
    const stock=frame.availableTyres?.slice().sort().join(',');
    if (context!==this.context || (stock!==undefined && stock!==this.stock)) {
      this.context=context;
      this.stock=stock;
      this.published=undefined;
      this.exits=[];
    }
    const forecast=frame.forecast;
    if (!forecast?.plans.length) {
      this.exits=[];
      return frame.previousPlans && this.published ?
        {...frame,previousPlans:{...frame.previousPlans,...this.published}} : frame;
    }
    if (!this.published) {
      this.published={plans:forecast.plans,recommended:forecast.recommended,cleanSamples:forecast.cleanSamples};
    } else if (forecast.plans.length===this.published.plans.length && this.published.plans.every((old,i)=>{
      const live=forecast.plans[i];
      const before=old.stops ?? [old.stop], after=live.stops ?? [live.stop];
      return old.id===live.id && before.length===after.length &&
        before.every((s,n)=>s.lap===after[n].lap && s.tyre===after[n].tyre);
    })) {
      // Reprice comparable schedules together at the new timing point.
      this.published={...this.published,plans:forecast.plans,cleanSamples:forecast.cleanSamples};
    }
    return {...frame,forecast:{...this.displayExits(frame,forecast,sampleMs),...this.published}};
  }

  private displayExits(frame:Frame,forecast:RaceForecast,now:number):RaceForecast {
    if (!forecast.tyreExits?.length) {
      this.exits=[];
      return forecast;
    }
    const context=JSON.stringify([frame.predictionLap ?? frame.lap,
      frame.cars.filter(car=>car.retired || car.pit).map(car=>[car.code,!!car.retired]).sort()]);
    if (context!==this.exitContext || now<this.lastSample || now-this.lastSample>maxExitHoldMs) this.exits=[];
    this.exitContext=context;
    this.lastSample=now;

    // Rank, gaps, traffic and service ranks must describe the same simulated exit.
    this.exits=forecast.tyreExits.map((row,offset)=>{
      const shown=this.exits[offset];
      const service=forecast.serviceRejoins?.[offset] ?? (offset===0 ? frame.serviceForecast ?? null : null);
      if (shown && (row.position!==shown.row.position || row.before!==shown.row.before || row.after!==shown.row.after)) {
        const candidate=JSON.stringify([row.position,row.before,row.after]);
        if (candidate!==shown.candidate) {
          shown.candidate=candidate;
          shown.since=now;
        }
        if (now-shown.since<confirmExitMs && now-shown.lastMatch<maxExitHoldMs) return shown;
      }
      return {row,service,lastMatch:now,since:now};
    });
    return {...forecast,tyreExits:this.exits.map(exit=>exit.row),serviceRejoins:this.exits.map(exit=>exit.service)};
  }
}
