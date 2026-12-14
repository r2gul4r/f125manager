import {useLayoutEffect, useRef, useState, type ReactNode} from 'react';
import {PitStrategy, RaceInfo} from './MyRace';
import {StrategyDdu} from './StrategyDdu';
import {upcomingStops} from './RaceAnalysis';
import {PracticeDdu, practiceTabs} from './PracticeDdu';
import {TyreBadge} from './TyreBadge';
import {confirmedPrice,drivingReason} from './strategyEvidence';
import {currentDecision} from './dduForecast';
import {TyreLifeDdu,useTyreLife} from './TyreLifeDdu';
import {isWaitingInPits, PitTiming} from './PitTiming';
import {usePitRecording} from './usePitRecording';
import {useRaceControls, type UdpAction} from './useRaceControls';
import type {Frame, PracticeMenu, UdpInfo} from './timing';
import './ddu.css';

type Props = {practiceMenu?:PracticeMenu|null;frame:Frame|null; status:string; error:string; send:(command:object)=>boolean; udp:UdpInfo|null; idleKeys:string[]};
const screens = ['f1', 'strategy', 'life', 'info'] as const;
type DduScreen = typeof screens[number] | 'practice' | 'life';
const formulaTemplate = 'F1 26 Dashboard PFM21 - v1.2 NO LEDs';

function StrategyStatus({notice, sync, frame}: {notice?:string; sync?:string; frame:Frame}) {
  const state=frame.pitExecution;
  const revision=frame.planRevision;
  if (state && revision && state.revision===revision) {
    const label = {pending:'MFD pending',confirmed:'MFD confirmed',failed:'Check MFD',
      fitted:'Fitted',different:'Tyre mismatch',unknown:'Check tyres',deferred:'Check MFD',idle:'Plan active'}[state.phase];
    return <span className="ddu-strategy-status" role="status" title={[notice,sync].filter(Boolean).join(' · ')}>
      R{revision} · {label} {state.target ?? state.fitted ?? ''}{state.attempts>1?' · Retry':''}
    </span>;
  }
  const plan = notice?.replace('대시보드 전략 적용됨','전략 적용')
    .replace(/(?:녹화|재생) 시뮬레이션에 적용됨/,'재생에 적용');
  const mfd = sync?.replace(/^게임 MFD 확인 · 다음 타이어 (\S+)$/,'MFD 확인 $1')
    .replace(/^게임 MFD 미확인 · 목표 (\S+) · .+$/,'MFD 미확인 $1')
    .replace('게임 창에서 다음 타이어 설정 대기','MFD 설정 대기')
    .replace('게임 입력 대기 · 주행 중 플랜을 다시 확정해','주행 중 플랜 재확정 필요');
  return <span className="ddu-strategy-status" role="status" lang="ko"
    title={[notice,sync].filter(Boolean).join(' · ')}>{[plan,mfd].filter(Boolean).join(' · ')}</span>;
}

function FitStrategy({children}: {children:ReactNode}) {
  const viewport = useRef<HTMLDivElement>(null);
  const sheet = useRef<HTMLDivElement>(null);
  useLayoutEffect(()=>{
    const outer = viewport.current!, inner = sheet.current!;
    function fit() {
      // Transforms leave the measured layout intact as telemetry changes the sheet height.
      const scale = Math.min(1, outer.clientHeight / Math.max(1,inner.offsetHeight));
      inner.style.transform = `scale(${scale})`;
    }
    fit();
    const observer = new ResizeObserver(fit);
    observer.observe(outer);
    observer.observe(inner);
    return ()=>observer.disconnect();
  },[]);
  return <div className="ddu-strategy-viewport" ref={viewport}><div className="ddu-strategy-sheet" ref={sheet}>{children}</div></div>;
}

function formulaUrl() {
  const referrer = document.referrer && new URL(document.referrer);
  const origin = window.parent!==window && referrer && referrer.protocol==='http:' && referrer.hostname==='127.0.0.1' && referrer.origin!==location.origin
    ? referrer.origin : 'http://127.0.0.1:8888';
  return origin+'/Dash#'+encodeURIComponent(formulaTemplate)+'|nocontrols|nostartup|nomessages';
}

function useChangeNotice(frame:Frame|null) {
  const d=frame && currentDecision(frame);
  const change=frame?.decisionDisplay===undefined ? frame?.planChangeReason : d?.reason;
  const reason=drivingReason(change,undefined,frame?.flag);
  const key=reason && frame ? [frame.session,frame.planRevision,frame.lap,reason].join('/') : '';
  const last=useRef({key:'',until:0});
  const [visible,setVisible]=useState('');
  // Stay mounted across screen switches. Repeated telemetry or returning
  // to the dash must not restart a notice for the same committed revision.
  useLayoutEffect(()=>{
    if (!key) return;
    const now=performance.now();
    if (key!==last.current.key) last.current={key,until:now+6000};
    const left=last.current.until-now;
    if (left<=0) {setVisible('');return;}
    setVisible(key);
    const timer=window.setTimeout(()=>setVisible(''),left);
    return ()=>window.clearTimeout(timer);
  },[key]);
  if (!key || visible!==key) return '';
  const price=confirmedPrice(d);
  return change==='position_gain' && price && price.gain>=.005
    ? '+'+price.gain.toFixed(2)+' POS' : reason;
}

function DrivingPitCall({frame,notice}:{frame:Frame;notice:string}) {
  const reason=notice || (frame.holdReason==='awaiting_crossover'?'GRIP CHECK':'');
  const car=frame.cars[frame.player];
  if (frame.mode!=='race' || frame.isRace===false || frame.raceFinished || frame.paused || frame.flag==='RED' ||
      !car || car.retired) return null;
  if (car.pit) {
    const estimate=frame.laneForecast;
    if (!estimate) return null;
    return <div className="ddu-pit-call" role="status" aria-label="Estimated pit exit">
      <b>EST. EXIT P{estimate.rank}</b>
    </div>;
  }
  if (frame.rainWatch && !frame.awaitingStint) {
    return <div className="ddu-pit-call" role="status" aria-label="Estimated rain">
      <b>STAY OUT</b><small>{frame.rainWatch.lap ? 'RAIN EST. L'+frame.rainWatch.lap : 'RAIN WATCH'}</small>
    </div>;
  }
  if (frame.awaitingStint || frame.pendingPitReview) return null;
  // Automatic frames only have a committed schedule after the strategy engine accepts it.
  if (frame.acceptedStops==null && (frame.automaticStrategy || !frame.selectedPlan)) return null;
  const next=(frame.acceptedStops ?? upcomingStops(frame))[0];
  if (!next || next.lap<frame.lap) return null;
  const left=next.lap-frame.lap;
  const execution=frame.pitExecution;
  const checkMfd=left<=1 && execution && execution.revision===frame.planRevision &&
    (execution.phase==='deferred' || execution.phase==='failed');
  let call='PIT L'+next.lap;
  if (left===0) call='BOX THIS LAP';
  else if (left===1) call='BOX NEXT LAP';
  else if (left<=3) call+=' · '+left+' LAPS';
  return <div className="ddu-pit-call" role="status" data-revision={frame.planRevision} aria-label="Driving pit call" data-box={left===0}>
    <b>{call}</b><TyreBadge compound={next.tyre}/>
    {checkMfd ? <small>CHECK MFD</small> : reason && <small>{reason}</small>}
  </div>;
}

export function Ddu({frame,practiceMenu,status,error,send,udp,idleKeys}:Props) {
  const [url] = useState(formulaUrl);
  const [page,setPage] = useState<DduScreen>('f1');
  const current = useRef<DduScreen>('f1');
  const [detailsFor,setDetailsFor]=useState<string|null>(null);
  const notice=useChangeNotice(frame);
  const params=new URLSearchParams(location.search);
  const liveDdu=!params.has('replay') && params.get('source')!=='demo';
  const red = liveDdu && !frame?.recordingHold && frame?.dduStrategyPhase==='red';
  const [plannedLaps,setPlannedLaps] = useState<number>();
  const [softWear,setSoftWear] = useState(0);
  const life = useTyreLife(liveDdu && page==='life',plannedLaps,softWear);
  const weekend = life?.chart?.preview?.weekend;
  const lastWeekend = useRef<string|undefined>(undefined);
  useLayoutEffect(()=>{
    if (weekend && lastWeekend.current && lastWeekend.current!==weekend) {
      setPlannedLaps(undefined);setSoftWear(0);
    }
    if (weekend) lastWeekend.current=weekend;
  },[weekend]);
  function adjustPreview(axis:'laps'|'wear',step:number) {
    if (axis==='laps') setPlannedLaps(n=>Math.min(100,Math.max(2,(n ?? life?.chart?.total ?? 2)+step)));
    else setSoftWear(n=>Math.min(100,Math.max(0,n+5*step)));
  }
  const phaseKey = red ? frame.session+'/red' : null;
  const previousPhase=useRef<string|null>(null);
  const info = useRef<HTMLDivElement>(null);
  const car = frame?.cars[frame.player];
  const receiving = status==='Live' || status==='Replay' || status==='Demo';
  const overview=frame?.automaticStrategy && frame.mode==='race' && frame.isRace!==false &&
    !frame.raceFinished && car && !car.retired ? String(frame.session)+'/'+frame.planRevision : null;
  const details=receiving && overview!==null && detailsFor===overview;
  const waitingInPits = frame ? receiving && isWaitingInPits(frame) : null;
  const practiceFrame=frame?.raceSim ? frame : practiceMenu;
  const practice = practiceFrame?.raceSim;
  const [practiceTab,setPracticeTab] = useState(0);
  const inGarage = !!practice && !!(waitingInPits || practice.canStart || practice.phase==='armed');
  const canStart = !['Reconnecting','Connecting','UDP error'].includes(status) && !!practice?.canStart;
  function startRaceSim() {
    if (canStart && practiceFrame) send({type:'startRaceSim',session:practiceFrame.session});
  }
  const previousPitWait = useRef(false);
  const lastPractice = useRef<string|undefined>(undefined);
  useLayoutEffect(()=>{
    if (!practice && current.current==='practice') {current.current='f1';setPage('f1');}
    const key = practice && practiceFrame ? practiceFrame.session+'/'+practice.phase+'/'+inGarage : undefined;
    if (current.current!=='life' && key!==lastPractice.current && inGarage && (practice?.phase==='complete' || practice?.phase==='idle')) {
      current.current='practice';setPage('practice');
    }
    if (lastPractice.current?.includes('/armed/') && practice?.phase==='running') {current.current='f1';setPage('f1');}
    lastPractice.current=key;
  },[practice,practiceFrame,inGarage]);
  useLayoutEffect(()=>{
    if (waitingInPits===null || previousPitWait.current===waitingInPits) return;
    previousPitWait.current=waitingInPits;
    if (phaseKey || current.current==='life') return;
    current.current=waitingInPits && practice ? 'practice':'f1';
    setPage(current.current);
  },[waitingInPits,practice,phaseKey]);
  useLayoutEffect(()=>{
    if (phaseKey && phaseKey!==previousPhase.current) {current.current='life';setPage('life');}
    if (!phaseKey && previousPhase.current && current.current==='life') {current.current='f1';setPage('f1');}
    previousPhase.current=phaseKey;
  },[phaseKey]);

  function handleAction(action:UdpAction) {
    if (action==='nextScreen' || action==='previousScreen') {
      // Multiple F1 button edges may arrive in the same telemetry frame.
      const step=action==='nextScreen'?1:-1;
      const pages:DduScreen[]=practice?['f1','practice','life','strategy','info']:[...screens];
      const index=(pages.indexOf(current.current)+step+pages.length)%pages.length;
      setDetailsFor(null);
      current.current=pages[index];
      setPage(current.current);
      return true;
    }
    if (current.current==='life' && life?.chart?.preview) {
      if (action==='up' || action==='down') adjustPreview('laps',action==='up'?1:-1);
      if (action==='left' || action==='right') adjustPreview('wear',action==='right'?1:-1);
      return true;
    }
    if (current.current==='practice') {
      if (action==='left' || action==='right') setPracticeTab(i=>(i+(action==='right'?1:2))%practiceTabs.length);
      if (action==='ok') startRaceSim();
      return true;
    }
    if (current.current==='info' && (action==='up' || action==='down') && info.current) {
      info.current.scrollBy({top:(action==='up'?-1:1)*info.current.clientHeight*0.75});
    }
    if (current.current==='strategy' && overview) {
      if (action==='ok' || action==='back') {
        setDetailsFor(previous=>action==='back' || previous===overview ? null : overview);
        return true;
      }
      if (!details) return true;
    }
    // Only the strategy page may operate the underlying plan editor.
    return current.current!=='strategy' || action==='A' || action==='B' || action==='analysis';
  }
  const controls=useRaceControls(frame,status,send,udp,idleKeys,false,'ddu',handleAction);
  usePitRecording(frame,status,page,controls.editor.cursor);
  const timing = !receiving || !car || waitingInPits || frame?.mode==='grid' || frame?.dduStrategyPhase==='grid' || frame?.raceFinished;
  const showPitTiming = timing && page==='f1';
  // The chart is polled independently. Never pair it with a new lap or
  // revision from the faster timing stream while waiting for the next poll.
  const sameRace=!frame || (life?.chart?.revision===frame.planRevision &&
    (life?.chart?.lap==null || life.chart.lap===frame.lap) && !frame.pendingPitReview && !frame.awaitingStint);
  const matchingLife=life && (!frame || life.session.join('/')===frame.session || (life.source==='menu' && status!=='Live')) &&
    (!red || life.phase==='red') && (life.phase!=='race' || sameRace);
  return <div className="ddu" data-screen={showPitTiming?'pit-timing':page} aria-label="Race Engineer DDU">
    <div hidden={page!=='f1' || !!timing} className="ddu-driving">
      <iframe className="ddu-external" title="PFM21 F1 26" src={url}/>
      {page==='f1' && frame && receiving && !waitingInPits &&
        <DrivingPitCall frame={frame} notice={notice}/>}
    </div>
    {showPitTiming && <PitTiming frame={frame} player={car} status={status}/>}
    {page==='practice' && practiceFrame && <PracticeDdu frame={practiceFrame} tab={practiceTab} select={setPracticeTab} start={startRaceSim} enabled={canStart}/>}
    {page==='life' && <TyreLifeDdu phase={life?.phase} adjust={adjustPreview} softWear={softWear} chart={matchingLife ? life.chart : null}/>}
    {page!=='life' && page!=='practice' && page!=='f1' && (frame && car ? (page==='strategy' ? <FitStrategy>
        {overview && !details ? <StrategyDdu frame={frame} receiving={receiving}/> : <PitStrategy compact frame={frame} {...controls}/>}
      </FitStrategy> :
        <div ref={info} className="ddu-info my-race"><RaceInfo compact frame={frame} cars={[...frame.cars].sort((a,b)=>a.position-b.position)}
          source={status} ready={controls.ready || (status==='Replay' && !frame.paused && !frame.raceFinished)}/></div>) :
        <section className="ddu-idle"><h2>{page==='strategy'?'Pit Strategy':'My Race'}</h2><p>{error || (frame?'플레이어 차량 대기 중':'게임 텔레메트리 대기 중')}</p></section>)}
    {page!=='life' && page!=='practice' && page!=='f1' && <div className="ddu-footer">
      {page==='strategy' && overview && <button type="button" className="ddu-plans-toggle" aria-pressed={details}
        onClick={()=>setDetailsFor(details?null:overview)}>UDP 9 · {details?'Overview':'Plans A / B / C'}</button>}
      {page==='strategy' && frame && car && <StrategyStatus frame={frame} notice={controls.editor.message ?? frame.notice} sync={frame.gameSync}/>}
      {status!=='Live' && <span role="status" aria-label="Telemetry status">{status}</span>}
    </div>}
  </div>;
}
