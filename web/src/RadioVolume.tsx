import {useEffect, useRef, useState} from 'react';

const labels = {voice:'Bono voice'} as const;
type Channel = keyof typeof labels;
type Levels = Record<Channel,number>;

export function RadioVolume() {
  const [levels,setLevels] = useState<Levels|null>(null);
  const [error,setError] = useState('');
  const [playing,setPlaying] = useState<Channel|null>(null);
  const player = useRef<{channel:Channel, audio:HTMLAudioElement}|null>(null);
  const pending = useRef(new Map<Channel,number>());
  const saving = useRef(false);
  useEffect(()=>{
    const controller = new AbortController();
    fetch('/api/settings/radio-volume',{signal:controller.signal}).then(async r=>{
      if (!r.ok) throw Error();
      setLevels(await r.json());
    }).catch(()=>{if (!controller.signal.aborted) setError('볼륨 설정을 불러오지 못했어.');});
    return ()=>{
      controller.abort();
      player.current?.audio.pause();
      player.current=null;
    };
  },[]);

  function preview(channel:Channel) {
    if (!levels) return;
    const previous=player.current;
    previous?.audio.pause();
    player.current=null;
    setPlaying(null);
    if (previous?.channel===channel) return;

    const audio=new Audio('/api/settings/radio-preview/'+channel);
    audio.volume=levels[channel]/100;
    player.current={channel,audio};
    setPlaying(channel);
    const finish=(failed:boolean)=>{
      if (player.current?.audio!==audio) return;
      player.current=null;
      setPlaying(null);
      if (failed) setError(labels[channel]+' 미리듣기를 재생할 수 없어.');
    };
    audio.onended=()=>finish(false);
    audio.onerror=()=>finish(true);
    setError('');
    void audio.play().catch(()=>finish(true));
  }

  async function change(channel:Channel, percent:number) {
    if (player.current?.channel===channel) player.current.audio.volume=percent/100;
    setLevels(current=>current && {...current,[channel]:percent});
    pending.current.set(channel,percent);
    if (saving.current) return;
    saving.current=true;
    setError('');
    try {
      while (pending.current.size) {
        const [key,value] = pending.current.entries().next().value!;
        pending.current.delete(key);
        try {
          const r=await fetch('/api/settings/radio-volume/'+key,{method:'PUT',
            headers:{'Content-Type':'application/json'},body:JSON.stringify({percent:value})});
          if (!r.ok) throw Error();
        } catch {setError('볼륨을 저장하지 못했어. 다시 조절해.');}
      }
    } finally {saving.current=false;}
  }

  return <div className="radio-volume">
    {(Object.keys(labels) as Channel[]).map(key=><div className="radio-volume-row" key={key}>
      <label htmlFor={'radio-volume-'+key}>{labels[key]}</label><input id={'radio-volume-'+key} type="range" min={0} max={100} step={1}
        disabled={!levels} value={levels?.[key]??100} onChange={e=>void change(key,Number(e.target.value))}/>
      <output>{levels ? levels[key]+'%' : '—'}</output>
      <button type="button" disabled={!levels} aria-label={'Preview '+labels[key]} aria-pressed={playing===key}
        onClick={()=>preview(key)}>{playing===key?'Stop':'Preview'}</button>
    </div>)}
    {error && <small role="alert">{error}</small>}
  </div>;
}
