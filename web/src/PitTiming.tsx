import {SectorBoard, SectorCell} from './LiveTiming';
import {Circuit} from './Circuit';
import {WorldMap} from './WorldMap';
import {liveVenue} from './circuits';
import {RankDriver} from './RankDriver';
import {TyreBadge} from './TyreBadge';
import {sectorLeaders, type Car, type Frame} from './timing';
import {formatGap, formatLapTime} from './vendor/utils/formatters';

// Session names from the live and replay frame contract.
const pitTimingSessions = new Set(['FP1','FP2','FP3','Practice','Q1','Q2','Q3','Qualifying','One-shot qualifying',
  'SQ1','SQ2','SQ3','Sprint qualifying']);

export function isWaitingInPits(frame:Frame) {
  const player = frame.cars[frame.player];
  return pitTimingSessions.has(frame.sessionName ?? '') && player?.pit===true && player.speed===0;
}

function PitStandings({cars,player,demo}: {cars:Car[]; player?:Car; demo:boolean}) {
  const fastest = Math.min(...cars.filter(car=>car.bestMs>0).map(car=>car.bestMs));
  return <table className="quali-standings" aria-label="Driver standings">
    <thead><tr>{['Driver','Best lap','Int','Gap','S1','S2','S3','Tyre','km/h'].map(label=>
      <th key={label} scope="col">{label}</th>)}</tr></thead>
    <tbody>{cars.map(car=><tr key={car.code} className={car===player?'player':undefined}>
      <th scope="row"><RankDriver car={car} rank={car.position}/></th>
      <td className={car.bestMs===fastest?'fastest':undefined}>{car.bestMs>0?formatLapTime(car.bestMs):'—'}</td>
      <td>{car.position===1 || car.intervalMs==null?'—':'+'+formatGap(car.intervalMs)}</td>
      <td>{car.position===1 || car.gapMs==null?'—':'+'+formatGap(car.gapMs)}</td>
      {[0,1,2].map(i=><SectorCell key={i} car={car} index={i} demoMode={demo}/>)}
      <td>{car.tyre?<TyreBadge compound={car.tyre}/>: '—'}</td>
      <td>{car.retired?'DNF':car.pit?<span className="pit">PIT</span>:car.speed ?? '—'}</td>
    </tr>)}</tbody>
  </table>;
}

export function PitTiming({frame,player,status}:{frame:Frame|null; player?:Car; status:string}) {
  const cars = [...(frame?.cars ?? [])].sort((a,b)=>a.position-b.position);
  const track = liveVenue(frame?.trackId ?? -1);
  const left = frame?.timeLeft;
  return <section className="quali-timing" aria-label="Pit live timing">
    <PitStandings cars={cars} player={player} demo={status==='Demo'}/>
    <div className="quali-side">
      <div className="quali-session"><b>{frame?.sessionName || 'Live Timing'}</b><small role="status">{status}</small>
        {frame?.flag && frame.flag!=='TRACK CLEAR' && <strong className="quali-flag" data-flag={frame.flag}>{frame.flag}</strong>}
        <time aria-label="Session time remaining">{left==null?'—':Math.floor(left/60)+':'+String(left%60).padStart(2,'0')}</time>
      </div>
      {track && frame && player ? <Circuit key={frame.session+'-'+track.id} venue={track} fitArtwork cars={frame.cars.filter(c=>c.phase!=null)}
        selected={player} lap={frame.lap} flag={frame.flag} yellowSectors={frame.yellowSectors}
        marshalZones={frame.source==='Live'?frame.marshalZones ?? []:frame.marshalZones}/> :
        frame && cars.length ? <WorldMap key={frame.session+'-'+frame.trackId} cars={cars} selected={player?.code ?? ''}/> : <div className="quali-map-wait">Waiting for circuit</div>}
      <SectorBoard leaders={sectorLeaders(cars)}/>
      <section className="quali-personal" aria-label="My session result">
        <div><small>Position</small><strong>P{player?.position ?? '—'}</strong></div>
        <div><small>Personal best</small><strong>{player && player.bestMs>0?formatLapTime(player.bestMs):'—'}</strong></div>
      </section>
    </div>
  </section>;
}
