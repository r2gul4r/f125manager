import {useEffect, useState} from 'react';

interface Career {
  season: string;
  save: string | null;
  saves: string[];
  sessions: {sessionName:string; track:number; uid:string}[];
}

export function CareerPractice({season}:{season:string}) {
  const [career,setCareer] = useState<Career|null>(null);
  const [name,setName] = useState('');
  const [error,setError] = useState('');
  useEffect(() => {
    const abort = new AbortController();
    fetch('/api/career',{signal:abort.signal}).then(async response => {
      if (!response.ok) throw new Error();
      const data:Career = await response.json();
      if (!abort.signal.aborted && data.season===season) { setCareer(data); setName(data.save??''); }
    }).catch(() => { if(!abort.signal.aborted) setError('세이브 목록을 불러오지 못함'); });
    return () => abort.abort();
  },[season]);
  async function save() {
    try {
      const response=await fetch('/api/career',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({season,save:name.trim()})});
      if (!response.ok) throw new Error();
      setCareer(await response.json()); setError('');
    } catch { setError('현재 시즌과 세이브 이름을 다시 확인해'); }
  }
  return <details className="race-note"><summary>마이팀 · {career?.save??'시즌별 분리 보관'}</summary>
    <label>세이브 이름 <input list="my-team-saves" value={name} maxLength={80} onChange={e=>setName(e.target.value)}/></label>
    <datalist id="my-team-saves">{career?.saves.map(s=><option key={s} value={s}/>)}</datalist>
    <button type="button" disabled={!name.trim() || !career} onClick={save}>이 시즌 연결</button>
    {career && <small>이 세이브에 기록된 세션 {career.sessions.length}개</small>}
    {error && <span role="status">{error}</span>}
  </details>;
}
