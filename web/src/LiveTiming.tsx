import type {ReactNode} from 'react';
import type {CircuitMap} from './circuits';
import {TyreBadge} from './TyreBadge';
import {RankDriver} from './RankDriver';
import {WorldMap} from './WorldMap';
import {Circuit} from './Circuit';
import {EventLog} from './EventLog';
import {formatGap, formatLapTime, formatSectorTime} from './vendor/utils/formatters';
import {sectorLeaders, type Car, type Frame} from './timing';

export function TimingHeader({frame,status,venue,demo=false,navigation,actions}: {
  frame:Frame|null; status:string; venue:ReactNode; demo?:boolean; navigation?:ReactNode; actions?:ReactNode;
}) {
  return <header>
    <div className="session"><strong>F1 25</strong><h1>{venue}</h1><b>{frame?.sessionName ?? (demo ? "Race" : "")}</b><small role="status">{status}</small></div>
    {navigation}
    <div className="race-state"><b>LAP {frame?.lap??'–'} {frame?.isRace===false ? <> · <time aria-label="Session time remaining">{frame.timeLeft==null?'—':Math.floor(frame.timeLeft/60)+':'+String(frame.timeLeft%60).padStart(2,'0')}</time></> : '/ '+(frame?.totalLaps ?? (demo?27:'–'))}</b><strong data-flag={frame?.flag} className={frame?.flag==='RED'?'red-flag':frame?.flag==='TRACK CLEAR'?'clear':'caution'}>{frame?.flag??'Waiting'}{frame?.flag==='YELLOW' && !frame.marshalZones && frame.yellowSectors?.map(s=>' S'+s).join('')}</strong>
      {actions}
    </div>
  </header>;
}

export function SectorBoard({leaders}: {leaders: Car[][]}) {
  return <section className="sectors panel" aria-label="Last lap sector rankings">
    {leaders.map((cars, sector) => <div key={sector}><h2>S{sector+1}</h2>
      <ol>{cars.map((car, i) => <li key={car.code}><RankDriver car={car} rank={i+1}/>
        <span>{formatSectorTime(car.sectors[sector], false)}</span></li>)}</ol>
    </div>)}
  </section>;
}

const headings = ['DRIVER','±','LAST LAP','BEST LAP','INT','GAP','Sector 1','Sector 2','Sector 3','Tyre history','km/h'];

function TyreHistory({car}: {car:Car}) {
  const stints = car.stints ?? [{tyre:car.tyre, laps:car.age}];
  return <div className="tyre-history" title={stints.map(s=>s.laps+' laps · '+s.tyre).join(' → ')}>
    {Array.from({length:Math.max(3,stints.length)},(_,i)=>{
      const stint = stints[i];
      return <span className="tyres" key={i} data-empty={!stint || undefined}
        aria-label={stint ? `Stint ${i+1}: ${stint.laps} laps, ${stint.tyre}` : undefined} aria-hidden={!stint}>
        <small>{stint?.laps ?? 0}</small><TyreBadge compound={stint?.tyre}/>
      </span>;
    })}
  </div>;
}

export function SectorCell({car,index,demoMode}: {car:Car; index:number; demoMode:boolean}) {
  const time = car.liveSectors?.[index];
  const splits = car.minis?.slice(index*8,(index+1)*8) ?? [];
  const progress=car.miniProgress?.[index];
  const miniLabel=demoMode?'Demo mini-sectors':(car.miniLastLap?'Last lap':'Current lap')+' · UDP split estimates · purple: field best · green: personal best · yellow: completed · grey: unmeasured';
  const status = demoMode ? (splits.length===8 && splits.every(s=>s==='fastest')?'fastest':
    splits.length===8 && splits.every(s=>s!=='normal')?'personal':'normal') : car.sectorStatus?.[index];
  return <td className="live-sector" title={miniLabel}>
    <span className={status==='fastest'?'purple':status==='personal'?'gain':status==='normal'?'yellow':'muted'}>{time ? formatSectorTime(time,false) : '—'}</span>
    {(demoMode || progress!=null) && <div className="mini-strip" aria-label={`Sector ${index+1}: ${demoMode?splits.length:splits.filter(s=>s!=='pending').length} of 8`}>
      {Array.from({length:8},(_,i)=><i key={i} data-split={splits[i] ?? (i<(progress??0)?'distance':'pending')}/>)}
    </div>}</td>;
}

function TimingTable({cars, player, selected, onSelect, demoMode}: {
  cars: Car[]; player:string; selected:string; demoMode:boolean; onSelect:(code:string)=>void;
}) {
  const fastest = Math.min(...cars.filter(c=>c.bestMs>0).map(car => car.bestMs));
  return <section className="tower panel" aria-label="Live Timing">
    <table aria-label="Driver standings"><colgroup><col className="driver-column"/>{[3.6,9.8,9.8,7.4,7.8,8.4,8.4,8.4,14,4.2].map((width,i) =>
      <col key={i} style={{width:width+'%'}}/>)}</colgroup>
      <thead><tr>{headings.map(label => <th scope="col" key={label}>{label}</th>)}</tr></thead>
      <tbody>{cars.map(car => <tr key={car.code} data-driver={car.code} className={[
        car.code===player?'player':'', car.code===selected?'selected':''
      ].join(' ')} onClick={()=>onSelect(car.code)}>
        <td><div className="driver-cell">
          <button className="driver-select" aria-label={'Select '+car.code}
            aria-pressed={car.code===selected} onClick={e=>{e.stopPropagation();onSelect(car.code);}}>
            <RankDriver car={car} rank={car.position}/>
          </button>
          {!!car.pendingPenalties?.length && <small className="driver-penalties" title={car.pendingPenalties.map(p=>p.kind==='time'?`+${p.seconds}s`:p.kind==='drive_through'?'Drive-through':'Stop-go').join(' · ')}>
            {car.pendingPenalties.map(p=>p.kind==='time'?`+${p.seconds}s`:p.kind==='drive_through'?'DT':'SG').join(' · ')}
          </small>}
        </div></td>
        <td className={(car.change ?? 0)>0?'gain':(car.change ?? 0)<0?'loss':'muted'}>{(car.change ?? 0)>0?'▴':(car.change ?? 0)<0?'▾':'–'} {car.change==null?'':Math.abs(car.change)}</td>
        <td className={car.lastMs>0 && car.lastMs===car.bestMs?'gain':''}>{formatLapTime(car.lastMs)}</td>
        <td><span className={car.bestMs===fastest?'fastest':''}>{formatLapTime(car.bestMs)}</span></td>
        <td>{car.position===1 || car.intervalMs==null?'—':'+'+formatGap(car.intervalMs)}</td><td>{car.position===1 || car.gapMs==null?'—':'+'+formatGap(car.gapMs)}</td>
        {[0,1,2].map(i=><SectorCell key={i} car={car} index={i} demoMode={demoMode}/>)}
        <td><TyreHistory car={car}/></td>
        <td>{car.retired ? <strong aria-label="Retired">DNF</strong> : car.pit?<strong className="pit">PIT</strong>:car.speed ?? '—'}</td>
      </tr>)}</tbody>
    </table>
  </section>;
}

export function LiveTiming({frame,cars,track,selected,onSelect,demoMode=false}: {
  frame:Frame; cars:Car[]; track?:CircuitMap; selected?:Car; onSelect:(code:string)=>void; demoMode?:boolean;
}) {
  return <main>
    <TimingTable cars={cars} player={frame.cars[frame.player]?.code ?? ''} selected={selected?.code ?? ''} onSelect={onSelect} demoMode={demoMode}/>
    <aside>{track ? <Circuit key={`${frame.session}-${frame.trackId ?? track.id}`} venue={track} flag={frame.flag} yellowSectors={frame.yellowSectors} marshalZones={frame.source==='Live' ? frame.marshalZones ?? [] : frame.marshalZones} cars={frame.cars.filter(c=>c.phase!=null)} lap={frame.lap} selected={selected}/> : <WorldMap key={String(frame.session)} cars={cars} selected={selected?.code ?? ''}/>}<SectorBoard leaders={sectorLeaders(cars)}/>
      <EventLog events={frame.events} cars={new Map(cars.map(car=>[car.code,car]))}/></aside>
  </main>;
}
