export type SectorTimes = [number, number, number];
export type MiniSplit = 'normal' | 'personal' | 'fastest';

export interface PendingPenalty {
  kind: 'time' | 'drive_through' | 'stop_go';
  seconds: number;
}

export interface Car {
  code: string;
  color: string;
  position: number;
  change: number|null;
  pendingPenalties?: PendingPenalty[];
  gapMs: number|null;
  intervalMs: number|null;
  lastMs: number;
  bestMs: number;
  sectors: SectorTimes;
  personal: SectorTimes;
  tyre: Compound|null;
  age: number|null;
  stints?: {tyre:Compound|null; laps:number}[];
  minis?: (MiniSplit | 'pending')[];
  miniLastLap?: boolean;
  miniProgress?: number[] | null;
  sectorStatus?: (MiniSplit | 'pending')[];
  stintAge?:boolean; wheelWear?: number[] | null;
  liveSectors?: (number|null)[];
  speed: number|null;
  pit: boolean;
  retired?: boolean;
  world?:[number,number]|null;
  phase: number|null;
}

export interface RaceEvent {
  id: string;
  lap: number;
  driver: string;
  label: string;
  detail?: string;
  ruling?: 'black_white' | 'time' | 'drive_through' | 'stop_go';
  seconds?: number;
}

export interface UdpInfo {
  recordError?:string; recordDropped?:number; address:string; status:string; ageMs:number|null; format:number; accepted:number; rejected:number; error:string|null;
}
type ServiceEstimate = [rank:number, lossMs:number, samples:number];
export type ServiceForecast = [tyres:ServiceEstimate, frontWing:ServiceEstimate];
export interface PitComparison {lap:number; predicted:number|null; recalculated?:number|null; actual:number|null; entryMs:number; exitMs:number|null; serviceMs?:number; wingRepair?:boolean; penalty?:boolean; safety?:number; safetyChanged?:boolean; safetyStates?:number[]; serviceDelayed?:boolean|null; pitExperience?:number|null; serviceSafety?:number|null; serviceVerdict?:"normal"|"suspectedDelay"|"overlap"|"outsideProfile"|null; serviceIncluded?:boolean; lossIncluded?:boolean; measuredLossMs?:number|null; transitReferences?:number; tyreChanged?:boolean|null; repairs?:string[]; entryScenarios?:ServiceForecast|null; recordedScenarios?:ServiceForecast|null}
export type PracticeMenu = {session:string;sessionName:string;raceSim:RaceSimState};
export interface RaceSimState {
  phase:'idle'|'armed'|'running'|'complete'; canStart:boolean; compound?:string|null;
  points:{lap:number;used:boolean;fuel:number|null;ms:number|null;life:number|null}[];
  lapsUsed:number; total:number; kgPerLap:number|null; paceMs:number|null; wearPct:number|null;
}
export interface Frame {
  raceSim?:RaceSimState;
  careerSeason?:string;
  practiceAdjustedLife?:boolean;
  previousDecisionReason?:string;
  programmeResult?:{fuelText:string; wearText:string; raceFuelKg?:number};
  directionMode?:boolean; activeDirection?:'A'|'B'|'C'|null;
  automaticStrategy?:boolean; pitLocked?:boolean; acceptedStops?:Stop[];
  acceptedFinishPosition?:number;
  awaitingStint?:boolean; pendingPitReview?:boolean;
  rainWatch?:{lap:number|null;tyre:'I'|'W'};
  planChangeReason?:string|null;
  holdReason?:string;
  conditionalPit?:import('./strategyEvidence').PitCondition;
  decisionComparison?:import('./strategyEvidence').Comparison;
  decisionDisplay?:import('./strategyEvidence').DecisionDisplay|null;
  strategyCall?: {kind:string; target?:string; speech:string; at:number; tyre:Compound; strong:boolean; evidence?:string}|null;
  holdingPlan?: boolean;
  attackUnavailable?: string;
  attackComparison?: {holdRanks:number[]; attackRanks?:number[]; upside?:number; downside?:number; gainMs?:number; thresholdMs?:number|null; overdue?:boolean};
  raceAdvice?: Record<string,string>;
  damagePercent?: Record<"frontLeft"|"frontRight"|"rearWing"|"floor"|"diffuser"|"sidepod",number>|null;
  practiceEvidence?: {
    fieldLaps:number; playerLaps:number; fuelLaps?:number; paceLaps?:number; wearLaps?:number;
    tyres: Partial<Record<Compound,{paceMs:number|null; trendMs:number|null; pairs:number; source:string;
      trendSource:string; laps:number; wearPct:number|null; wearSource:string|null; wearLaps:number}>>;
  };
  recordingId?:string; raceFinished?:boolean;
  lastPitExit?:MeasuredExit|null;
  displayStamp?:{at:number;branch:number;tick:number};
  selectedPlan?: ForecastPlan["id"] | null; observedStints?: Stop[];
  recordingHold?: boolean;
  dduStrategyPhase?: 'grid'|'red'|null;
  gameSync?: string;
  planRevision?:number;
  decisionAction?:'initial'|'revise'|'renew'|'serviced'|null;
  pitExecution?:{revision:number;phase:'idle'|'pending'|'confirmed'|'failed'|'deferred'|'fitted'|'different'|'unknown';target?:Compound|null;fitted?:Compound|null;attempts:number};
  pitApproach?:{etaMs:number;noticeMs:number;metres:number;source:'timing_line'|'pit_flags';late:boolean;samples:number}|null;
  entryDeferred?:boolean; planUnavailable?:boolean;
  neutralPitLoss?:[number,number]|null;
  availableTyres?:Compound[]|null; fittedLife?:number|null;
  gamePitWindow?:[number,number]|null; gameRejoin?:number|null;
  lastRejoin?: [number,number]|null;
  pitLossMs?: number; pitLossSamples?: number; gamePitPriorMs?: number|null;
  serviceAverages?:([number,number]|null)[];
  serviceTimes?:([tyres:[number,number],wing:[number,number]]|null)[]|null;
  serviceForecast?:ServiceForecast|null;
  boxNowPosition?:number|null; predictionLap?:number; paused?:boolean; pitComparisons?:PitComparison[];
  laneForecast?:{rank:number;workMs:number|null;holdMs:number|null;released:boolean;recovered:boolean;tick:number};
  delayPreview?:{lap:number;normal:number;plusTwo:number;tick:number};
  isRace?:boolean; timeLeft?:number; source?: 'Live'|'Replay'; totalLaps?:number; sessionName?:string; trackId?:number; canPlan?:boolean;
  weather: RaceWeather;
  forecast?: RaceForecast | null;
  forecastWait?: string|null;
  previousPlans?: RaceForecast & {lap:number;startTyre?:Compound|null};
  paceHistory?: [number, number, string][];
  session: number|string;
  mode: 'grid' | 'race' | 'dnf';
  token: string;
  plan: Plan;
  notice: string;
  wheel: {device: string; keys: string[]; bindings: Record<string,string>};
  lapAnalysis?: {chase:Pace|null; defend:Pace|null};
  analysis: {
    chase: Pace | null; defend: Pace | null;
  };
  lap: number;
  scene: string;
  flag: string;
  yellowSectors?: number[];
  marshalZones?: [startFraction:number, flag:number][];
  player: number;
  events: RaceEvent[];
  cars: Car[];
}

export const compounds = {S:'Soft', M:'Medium', H:'Hard', I:'Intermediate', W:'Wet'};
export type Compound = keyof typeof compounds;
export interface RaceWeather {
  rain: 'Unknown'|'Light cloud'|'Overcast'|'Storm'|'Clear'|'Light rain'|'Heavy rain'|'Clearing';
  surface: 'Dry'|'Damp'|'Standing water'|'Unknown';
  condition: 'Dry'|'Wet'|'Unknown';
  approximate?:boolean;trackTemp?:number|null; airTemp?:number|null;
  outlook?:{minutes:number;rain:string;chance:number}[];
}
export interface ForecastPlan {
  directionAvailable?:boolean;
  scenarioRanks?:number[];
  id: 'A'|'B'|'C'; stop: Stop; remainingMs: number; wearMs: number; wearObserved?: boolean; net: number;
  finish: [number, number]; risk: string; traffic: boolean; window: [number, number];
  lifeShortfall?:number; timeLeftMs?:number;
  wearRisk?:Record<number,{wearPct:number|null;excessPct:number|null}>;
  tyreIssues?:[firstLap:number,lastLap:number,tyre:Compound,reason:'life'|'stock'|'weather'][];
  stops?:Stop[];
}
export interface RivalForecast {
  probability: number[]; window: [number, number]|null; undercutMs: number; overcutMs: number;
  driverLap?: number; nextPitLap?: number|null; nextLapProbability?: number;
  expectedStops?: number; stopProbabilities?: [number,number][]; noMoreStops?: number;
  pitByLap?: [number,number][]; peerStints?: number;
}
export interface RaceForecast {
  tactic?:{kind:string;target?:string;strong:boolean;at:number};
  lateStint?: {action:'stay'|'box'; lap:number; tyre:Compound; speech:string; stayFinish:number; boxFinish:number};
  partialLap?:boolean;
  inventoryKnown?:boolean;
  privateRivals?:number;
  plans: ForecastPlan[]; recommended: ForecastPlan['id']|null; cleanSamples: number; rejoins: Rejoin[];
  directionTarget?:[string,number]|null;
  cutScenarios?:Partial<Record<Compound,[under:number,over:number,scenarios:number][]>>;
  trafficWindowMs?:number;
  cutRivals?:string[];
  tyreExits?:TyreExit[];
  serviceRejoins?:(ServiceForecast|null)[];
  rivals: Record<string, RivalForecast>;
}
export interface Stop {lap: number; tyre: Compound}
export interface Plan {start: Compound|null; stops: Stop[]}
export interface Pace {sampleLaps?:number;leader: string; follower: string; deltaMs: number; laps: number | null; lap: number; windowMs?:number|null; gapMs?:number;partialLap?:boolean}
export interface TyreExit extends Rejoin {entryPosition:number; crossoverPosition?:number; aheadTrend?:GapTrend; behindTrend?:GapTrend;rivalMargins?:[string,number][];penaltyMs?:number;lapPaceMs?:[string,number][];validation?:[boolean,number,number|null,number|null]|null}
export type MeasuredExit = Pick<Rejoin,'position'|'before'|'after'|'aheadGapMs'|'behindGapMs'> & {waiting?:boolean};
export type GapTrend = "closing" | "opening" | "steady";
export interface Rejoin {aheadGapMs?:number|null; behindGapMs?:number|null; trafficAhead?:[string,number][]; position: number; before: string | null; after: string | null; lossMs: number}
export type Action = 'A' | 'B' | 'up' | 'down' | 'left' | 'right' | 'ok' | 'back';

export function sectorLeaders(cars: Car[]) {
  return [0, 1, 2].map(index =>
    cars.filter(c=>c.sectors[index]>0).sort((a, b) => a.sectors[index] - b.sectors[index] || a.position - b.position).slice(0, 4)
  );
}

export const EVENT_ROWS = 6;
export const EVENT_COLUMNS = 2;

export function visibleEvents(events: RaceEvent[]) {
  return events.slice(0, EVENT_ROWS * EVENT_COLUMNS).map((event, index) => ({
    event, column: Math.floor(index / EVENT_ROWS), row: index % EVENT_ROWS,
  }));
}
