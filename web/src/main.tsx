import {useEffect, useRef, useState} from 'react';
import {Recordings, ReplayTools, type Playback} from './Recordings';
import {MyRace} from './MyRace';
import {Ddu} from './Ddu';
import {PlanDisplay} from './planDisplay';
import {usePitRecording} from './usePitRecording';
import {PitReview} from './PitReview';
import {LiveTiming, TimingHeader} from './LiveTiming';
import {useRaceControls} from './useRaceControls';
import {screens, screenOrder} from './screens';
import {SessionAnalysis} from './WeekendPanels';
import {createRoot} from 'react-dom/client';
import {liveVenue, suzuka, venues} from './circuits';
import {getTrackInfo} from './vendor/constants/f1';
import type {Frame, PracticeMenu, UdpInfo} from './timing';
import './screen.css';
import './analysis.css';

const demoMode = new URLSearchParams(location.search).get('source')==='demo';
const replayId = new URLSearchParams(location.search).get('replay');
const display = new URLSearchParams(location.search).get('display');
function useTiming() {
  const [playback,setPlayback]=useState<Playback|null>(null);
  const [practiceMenu,setPracticeMenu]=useState<PracticeMenu|null>(null);
  const [idleKeys,setIdleKeys]=useState<string[]>([]);
  const [error,setError]=useState('');
  const [udp,setUdp]=useState<UdpInfo|null>(null);
  const pendingSeek = useRef<number|null>(null);
  const connection = useRef<WebSocket|null>(null);
  const planDisplay=useRef<PlanDisplay|null>(null);
  const [frame, setFrame] = useState<Frame | null>(null);
  const [status, setStatus] = useState('Connecting');
  useEffect(() => {
    let stopped = false;
    let socket: WebSocket;
    let retry: ReturnType<typeof setTimeout>;
    let lastReceived = 0;
    function connect() {
      pendingSeek.current=null;
      planDisplay.current=new PlanDisplay();
      socket = new WebSocket(location.origin.replace(/^http/, 'ws') + (replayId ? '/ws/replay/'+encodeURIComponent(replayId) : demoMode ? '/ws/demo' : '/ws/live'));
      connection.current = socket;
      let failed=false;
      let accepted:number|undefined;
      let telemetryMs=performance.now();
      socket.onmessage = e => {
        if (stopped) return;
        const data = JSON.parse(e.data);
        if (data.playback) {
          if (pendingSeek.current!==null && data.playback.ms!==pendingSeek.current) return;
          pendingSeek.current=null;
          setPlayback(data.playback);
        }
        setPracticeMenu(data.practiceMenu ?? null);
        if (!data.frame && data.wheelKeys?.length) setIdleKeys(data.wheelKeys);
        if (data.error){failed=true;clearInterval(timer);setError(data.error);}
        if (demoMode && !replayId) {setFrame(planDisplay.current!.update(data)); setStatus('Demo');}
        else {
          if (data.udp?.accepted!==accepted) {
            accepted=data.udp?.accepted;
            telemetryMs=performance.now();
          }
          const frame=data.status==='Last recording' && data.frame ? {...data.frame,recordingHold:true} : data.frame;
          setFrame(planDisplay.current!.update(frame,data.playback?.ms ?? telemetryMs));
          setStatus(data.status);
          setUdp(data.udp);
        }
        lastReceived = Date.now();
      };
      socket.onclose = () => {
        if (stopped || failed) return;
        lastReceived = 0;
        setStatus('Reconnecting');
        retry = setTimeout(connect, 1000);
      };
    }
    connect();
    const timer = setInterval(() => {
      if (lastReceived && Date.now()-lastReceived > 2000) setStatus('Stale data');
    }, 1000);
    return () => {stopped = true; clearTimeout(retry); clearInterval(timer); socket.close();};
  }, []);
  function send(data:object) {
    if (connection.current?.readyState !== WebSocket.OPEN) return false;
    if ('type' in data && data.type==='playback' && 'ms' in data && typeof data.ms==='number') {
      const ms=data.ms;
      pendingSeek.current='speed' in data && data.speed===0 ? data.ms : null;
      setPlayback(current=>current && {...current,ms,speed:0});
      planDisplay.current=new PlanDisplay();
    }
    connection.current.send(JSON.stringify(data));
    return true;
  }
  return {frame, status, send,udp,playback,idleKeys,error,practiceMenu};
}

function TimingScreen() {
  const [venue, setVenue] = useState(suzuka);
  const {frame, status, send,udp,playback,idleKeys,error} = useTiming();
  const controls = useRaceControls(frame,status,send,udp,idleKeys,!!replayId,display==='timing'?'monitor':'dashboard');
  usePitRecording(display==='timing'?null:frame,status,controls.tab,controls.editor.cursor);
  const resultRecording = frame?.isRace && (frame.raceFinished || playback && playback.ms===playback.duration)
    ? replayId ?? frame.recordingId : null;
  const [selection, setSelection] = useState<string | null>(null);
  const cars = frame ? [...frame.cars].sort((a,b)=>a.position-b.position) : [];
  const player = frame?.cars[frame.player];
  const track = demoMode ? venue : liveVenue(frame?.trackId ?? -1);
  const selected = cars.find(car=>car.code===selection) ?? player ?? cars[0];
  return <><TimingHeader frame={frame} status={status} demo={demoMode} venue={demoMode ? <select aria-label="Demo circuit" value={venue.id}
      onChange={e=>setVenue(venues.find(v=>v.id===e.target.value)!)}>
      {venues.map(v=><option key={v.id} value={v.id}>R{v.round} · {v.officialName}</option>)}
    </select> : track?.officialName ?? getTrackInfo(frame?.trackId)?.name ?? (frame ? "Track "+frame.trackId : "Game UDP")}
    navigation={    <nav aria-label="Race screens">{screenOrder.filter(tab=>display!=='timing' || tab!=='B').map(tab=><button key={tab}
      aria-current={controls.tab===tab?'page':undefined} onClick={()=>controls.navigate(tab)}>
      {screens[tab]}</button>)}</nav>} actions={<>
      <button type="button" className="header-refresh" aria-label="새로고침" title="새로고침" onClick={() => window.location.reload()}>
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M20 5v5h-5M20 10a8 8 0 1 0 0 5"/>
        </svg>
      </button>
      {display!=='timing' && <><button id="race-menu-button" className="header-menu" popoverTarget="race-menu">Menu</button>
      <div id="race-menu" popover="auto">
      <button aria-haspopup="dialog" onClick={e=>{
        e.currentTarget.parentElement?.hidePopover();
        controls.openSettings();
      }}>Settings</button></div></>}
    </>}/>
  {replayId && <ReplayTools state={playback} send={send}/>}
  {controls.tab==='analysis' ? <main className="tool-screen" aria-label={screens[controls.tab]}>
    <div className="work-panel"><div className="panel-heading"><h2>{screens[controls.tab]}</h2></div>
      {demoMode ? <SessionAnalysis/> : <Recordings initialRecording={replayId ?? resultRecording ?? null} allowMyRace={display!=='timing'}/>}
    </div>
  </main> : controls.tab==='B' && resultRecording ? <main className="tool-screen"><div className="work-panel"><PitReview key={resultRecording} recording={resultRecording}
    expectedStops={frame?.pitComparisons?.filter(s=>s.exitMs!=null).length}/></div></main>
  : frame && selected ? controls.tab==='B' ? player ? <MyRace frame={frame} cars={cars} {...controls}/> : <p lang="ko">플레이어 차량 대기 · 관전 중에는 순위표 사용</p> : <LiveTiming frame={frame} cars={cars} track={track} selected={selected} onSelect={setSelection} demoMode={demoMode}/> : <p lang="ko" role="status">{error || (replayId ? (playback ? '이 재생 시점에 기록된 차량 타이밍 없음' : '녹화본 여는 중') : udp?.error || (demoMode?'경기 데이터 대기 중':(udp?.address ?? '127.0.0.1:20777')+' · 게임 텔레메트리 대기 중'))}</p>}{controls.dialog}
  </>;
}

function DduScreen() {
  const {frame, status, error, send,udp,idleKeys,practiceMenu} = useTiming();
  return <Ddu frame={frame} practiceMenu={practiceMenu} status={status} error={error} send={send} udp={udp} idleKeys={idleKeys}/>;
}

createRoot(document.getElementById('root')!).render(
  display === 'ddu' ? <DduScreen/> : <TimingScreen/>
);
