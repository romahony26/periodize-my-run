let REC=null;async function loadRec(){try{REC=await api("recovery"),view==="rec"&&render()}catch{}}setInterval(()=>{view==="rec"&&!document.hidden&&!holdUI()&&loadRec()},3e5);function recView(){if(!REC)return`<div class="grid"><div class="card c12 loading">${skel(4)}</div></div>`;const a=REC,s=a.night,c={green:["green","Good"],amber:["amber","Below normal"],red:["red","Poor"],unknown:["","Waiting for data"]}[a.level]||["",""],h=e=>e==null?"\u2014":Math.floor(e)+" h "+String(Math.round(e%1*60)).padStart(2,"0")+" min",p=(e,l,m,v)=>e==null||l==null?"":`<span class="xs ${(v?e>l:e<l)?"amber":"mute"}"> \xB7 normal ${l}${m||""}</span>`,g=e=>(e>0?"+":e<0?"\u2212":"")+Math.abs(e)+" min",u={red:"red",amber:"amber",green:"green",info:""},$=a.actions.map(e=>`<li style="margin:0 0 12px"><span class="tag ${u[e.kind]||""}">${e.kind==="info"?"Worth knowing":e.kind==="green"?"All good":e.kind==="red"?"Act now":"Look at"}</span> <b>${E(e.title)}</b><p class="small" style="margin:4px 0 0">${E(e.body)}</p></li>`).join(""),t=a.regularity,n=a.week,i=a.illness,r=a.late_runs,d=a.after_long,o=(e,l)=>m=>nice(m[7])+": "+e+" "+l(m);return`<div class="grid">
  <div class="card c12" id="recnow"><p class="eyebrow">Recovery this morning <span class="mute" style="text-transform:none;letter-spacing:0">\xB7 read from your watch, refreshed each time it syncs</span></p>
    <div class="big ${c[0]}">${c[1]}</div>
    ${a.reasons&&a.level!=="unknown"?`<p class="small" style="margin:4px 0 12px">${E(a.reasons.join("; ").replace(/^./,e=>e.toUpperCase()).replace(/\.$/,""))}.</p>`:""}
    <ul class="steps" style="list-style:none;padding:0;margin:12px 0 0">${$}</ul></div>
  <div class="card" id="recnight"><p class="eyebrow">Last night${a.night_date?` <span class="mute" style="text-transform:none;letter-spacing:0">\xB7 wake-up ${nice(a.night_date)}</span>`:""}</p>
    ${s?`<div class="big num">${h(s.sleep_h)}</div><p class="small ${s.vs_need_min<-30?"amber":"mute"}" style="margin:2px 0 8px">${g(s.vs_need_min)} against your need of ${h(a.need_h)}${s.score!=null?` \xB7 sleep score ${s.score}`:""}</p>
    <table>${s.bed||s.wake?`<tr><td>Asleep to wake</td><td class="r num">${s.bed||"\u2014"} to ${s.wake||"\u2014"}</td></tr>`:""}
      ${s.awake_min!=null?`<tr><td>Awake in the night</td><td class="r num">${s.awake_min} min${s.awake_n!=null?` (${s.awake_n}\xD7)`:""}</td></tr>`:""}
      <tr><td>HRV, overnight</td><td class="r num">${s.hrv??"\u2014"}${p(s.hrv,a.norm.hrv,"",!1)}</td></tr>
      <tr><td>Resting heart rate</td><td class="r num">${s.rhr??"\u2014"}${p(s.rhr,a.norm.rhr,"",!0)}</td></tr>
      ${s.resp!=null?`<tr><td>Breathing, asleep</td><td class="r num">${s.resp}${p(s.resp,a.norm.resp,"",!0)}</td></tr>`:""}</table>
    <details style="margin-top:8px"><summary class="xs" style="cursor:pointer">Shown for context only</summary>
      <table style="margin-top:6px">${s.deep_min!=null?`<tr><td>Deep sleep</td><td class="r num">${s.deep_min} min</td></tr><tr><td>REM sleep</td><td class="r num">${s.rem_min} min</td></tr>`:""}
      ${s.bb_gain!=null?`<tr><td>Body Battery gained</td><td class="r num">+${s.bb_gain}</td></tr>`:""}${s.sleep_stress!=null?`<tr><td>Stress asleep</td><td class="r num">${s.sleep_stress}</td></tr>`:""}</table>
      <p class="xs mute hint">Sleep stages from a wrist watch are only moderately accurate against a sleep laboratory, and Body Battery and the stress score have no independent validation. They never change your plan.</p></details>
    `:'<p class="small mute">No sleep recorded for last night yet. It appears when your watch syncs.</p>'}</div>
  <div class="card" id="recweek"><p class="eyebrow">Sleep this week</p>
    ${n.avg_h!=null?`<div class="big num ${n.short_h>=3?"amber":"green"}">${n.avg_h} h</div><p class="small mute" style="margin:2px 0 8px">average of the last ${n.nights} nights</p>
    <div class="stats" style="margin-top:0"><div class="stat"><div class="v num">${a.need_h}</div><div class="k">h you need</div></div><div class="stat"><div class="v num ${n.short_h>=3?"amber":""}">${n.short_h??"\u2014"}</div><div class="k">h short this week</div></div></div>`:'<p class="small mute">Needs four nights of sleep.</p>'}
    <p class="xs mute" style="margin:8px 0 0">Your need is taken from ${E(a.need_source)}.${a.garmin_need_h?` Your watch's own estimate is ${a.garmin_need_h} h.`:""} Short sleep slows endurance running from a single night, mostly by making it feel harder.</p></div>
  <div class="card" id="recreg"><p class="eyebrow">Your sleep habits</p>
    ${t?`<div class="big num">${t.typical_bed}</div><p class="small mute" style="margin:2px 0 8px">typical time you fall asleep${t.typical_wake?`, waking about ${t.typical_wake}`:""}</p>
      <table><tr><td>Bedtime varies by</td><td class="r num ${t.label==="irregular"?"amber":""}">\xB1${t.bed_sd_min} min <span class="tag ${t.label==="regular"?"green":t.label==="irregular"?"amber":""}">${E(t.label)}</span></td></tr>
      ${t.weekend_shift_min!=null?`<tr><td>Weekend nights are</td><td class="r num">${Math.abs(t.weekend_shift_min)} min ${t.weekend_shift_min>0?"later":"earlier"}</td></tr>`:""}</table>
      <p class="xs mute" style="margin:8px 0 0">Regular sleep timing predicts health outcomes at least as well as sleep length (Windred and colleagues, 2024). Under 45 minutes of spread is regular, over 60 irregular.</p>`:'<p class="small mute">Needs a week of nights.</p>'}</div>
  ${a.alarms?`<div class="card" id="rectonight"><p class="eyebrow">Bed and alarm</p><div class="big num">${a.alarms.nights[0].bed_by}</div>
    <p class="small" style="margin:2px 0 8px">is when to be asleep tonight, with the alarm at <b class="num">${a.alarms.nights[0].alarm}</b>.${a.tonight&&a.tonight.session?` <b>${E(a.tonight.session)}</b> is tomorrow, so this one counts.`:""}</p>
    <table>${a.alarms.nights.map(e=>`<tr><td>${E(e.day)} morning</td><td class="r num">asleep ${e.bed_by} \xB7 alarm ${e.alarm}${e.session?` <span class="tag">${E(e.session)}</span>`:""}</td></tr>`).join("")}</table>
    <p class="xs mute" style="margin:8px 0 0">${a.alarms.nights[0].at_target?`You are at your target: asleep by ${a.alarms.target_bed}, alarm ${a.alarms.target_alarm} (${a.alarms.target_alarm_weekend} at the weekend).`:`You have been falling asleep about ${a.alarms.recent_bed}. Each night steps 15 minutes earlier until you reach ${a.alarms.target_bed}, with the alarm at your own usual wake time (${a.alarms.target_alarm}, ${a.alarms.target_alarm_weekend} at the weekend).`} The alarm never goes earlier than you already wake: an earlier bedtime is what adds sleep, and an earlier alarm alone only takes it away.</p></div>`:""}
  <div class="card" id="recill"><p class="eyebrow">Illness watch</p>
    <div class="big ${i.on?"red":"green"}">${i.on?"Possible":"Clear"}</div>
    <p class="small" style="margin:4px 0 0">${i.on?E(i.reason)+".":"Resting heart rate, breathing rate and HRV are not moving together the wrong way."}</p>
    <p class="xs mute" style="margin:8px 0 0">Looks at the last three nights against your own normal, and flags it when two of the three move the wrong way. Resting heart rate and breathing rate rose before symptoms in wearable studies (Mishra and colleagues, 2020; Renter\xEDa and colleagues, 2024). It cannot tell a cold from anything else, and it is a prompt to take care, not a diagnosis.</p></div>
  <div class="card c12" id="rectrends"><p class="eyebrow">Last six weeks</p>
    ${lineChart(a.series,1,"var(--brand)","Sleep (hours)",e=>e.toFixed(1),!1,o("slept",e=>e[1]==null?"\u2014":e[1].toFixed(1)+" h"))}
    ${lineChart(a.series,2,"var(--green)","Overnight HRV",e=>Math.round(e),!1,o("HRV",e=>e[2]))}
    ${lineChart(a.series,3,"var(--amber)","Resting heart rate",e=>Math.round(e),!1,o("resting heart rate",e=>e[3]))}
    ${lineChart(a.series,4,"var(--red)","Breathing rate asleep",e=>e.toFixed(1),!1,o("breathing",e=>e[4]))}</div>
  <div class="card c8" id="recdow"><p class="eyebrow">By day of the week <span class="mute" style="text-transform:none;letter-spacing:0">\xB7 last eight weeks, night ending that morning</span></p>
    <div id="dowgrid" style="display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:6px;text-align:center">${a.pattern.map(e=>`<div class="mute xs">${e.d}</div>`).join("")}
      ${a.pattern.map(e=>`<div class="num" title="Average sleep">${e.sleep_h==null?"\u2014":e.sleep_h+" h"}</div>`).join("")}
      ${a.pattern.map(e=>`<div class="num mute" title="Average HRV">${e.hrv??"\u2014"}</div>`).join("")}</div>
    <p class="xs mute hint">Top row: average sleep. Bottom row: average overnight HRV.</p>
    <p class="xs mute" style="margin:8px 0 0">A dip on the same morning each week is usually a habit: a late night, or alcohol, which lowers overnight HRV in a dose-dependent way even in people who train (Pietil\xE4 and colleagues, 2018). The app does not ask about either.</p></div>
  <div class="card" id="recown"><p class="eyebrow">Your own patterns</p>
    ${r?`<p class="small" style="margin:0 0 8px"><b>Late hard runs:</b> ${r.n} nights followed a hard run ending within 4 hours of sleep. You slept <b class="num">${r.late_h} h</b> on those, <b class="num">${r.other_h} h</b> on the others (${r.diff_min>0?"+":"\u2212"}${Math.abs(r.diff_min)} min).</p>`:""}
    ${d?`<p class="small" style="margin:0 0 8px"><b>After long runs:</b> over ${d.n} runs of 10 miles or more (16 km), your resting heart rate took a median of <b class="num">${d.median_days}</b> mornings to return to normal.</p>`:""}
    ${!r&&!d?'<p class="small mute">These appear once there are enough nights and long runs to compare (three late hard runs and ten other nights; four long runs with resting heart rate readings).</p>':""}</div>
  </div>`}
