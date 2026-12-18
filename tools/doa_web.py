"""
doa_web.py — doa.py 옆에 붙는 실시간 화면.

UDP 포트는 한 프로세스만 잡을 수 있어서, 모니터를 따로 띄우면 doa.py 와 충돌합니다.
그래서 doa.py 안에서 이 모듈을 띄우고 **같은 상태를 들여다보는** 구조로 만들었습니다.

    python tools/doa.py --web 8080 ...   →  http://127.0.0.1:8080

보여주는 것
  · 마이크 4개의 실시간 크기와 극성 경고
  · 울음 판별 결과 (YAMNet)
  · 마이크 쌍마다의 도착 시간차
  · 방위각과 나침반
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<title>소리 방향 모니터</title>
<style>
 :root{--bg:#0f1115;--card:#171a21;--line:#262b36;--fg:#e6e9ef;--dim:#8b93a7;
       --ok:#35c46b;--warn:#f0a93b;--bad:#ef5350;--acc:#4c9aff}
 *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--fg);
   font:14px/1.5 "Malgun Gothic","Apple SD Gothic Neo",sans-serif;padding:16px}
 h1{font-size:17px;margin:0 0 12px} h2{font-size:13px;color:var(--dim);
   margin:0 0 10px;font-weight:600;letter-spacing:.3px}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(310px,1fr));gap:12px}
 .card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
 .card.clickable{cursor:pointer;transition:border-color .12s,background .12s}
 .card.clickable:hover{border-color:var(--acc);background:#1c2029}
 .row{display:flex;justify-content:space-between;align-items:center;padding:3px 0}
 .dim{color:var(--dim)} .big{font-size:30px;font-weight:700;letter-spacing:-.5px}
 .bar{height:10px;background:#20242e;border-radius:5px;overflow:hidden}
 .bar>i{display:block;height:100%;background:var(--acc);width:0;transition:width .12s}
 table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
 td{padding:4px 0;border-bottom:1px solid var(--line)} td:last-child{text-align:right}
 .pill{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600}
 .ok{background:rgba(53,196,107,.16);color:var(--ok)}
 .bad{background:rgba(239,83,80,.16);color:var(--bad)}
 .warn{background:rgba(240,169,59,.16);color:var(--warn)}
 button{background:#232834;color:var(--fg);border:1px solid var(--line);border-radius:7px;
   padding:7px 14px;font:inherit;cursor:pointer;margin-right:6px}
 button:hover{background:#2b3140} canvas{width:100%;height:76px;display:block}
 /* 증폭 버튼 — 지금 값이 어느 것인지 색으로 보입니다 */
 .gb{min-width:44px;text-align:center;transition:background .12s,border-color .12s}
 .gb.on{background:rgba(76,154,255,.22);border-color:var(--acc);color:#cfe2ff;
   font-weight:700}
 .gb.on.auto{background:rgba(53,196,107,.22);border-color:var(--ok);color:#bdf0d0}
 .gb.edge{border-style:dashed;opacity:.5}
 #agb.on{background:rgba(53,196,107,.2);border-color:var(--ok);color:#bdf0d0;
   font-weight:700}
 .mic{display:flex;align-items:center;gap:9px;margin:7px 0}
 .mic b{width:18px;color:var(--dim);font-weight:600} .mic .bar{flex:1}
 .mic span{width:52px;text-align:right;font-variant-numeric:tabular-nums}
 .nav{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px}
 .nav a{display:inline-block;padding:8px 16px;border-radius:8px;background:#171a21;border:1px solid #262b36;color:#8b93a7;text-decoration:none;font-size:13.5px;font-weight:600}
 .nav a:hover{background:#232834;color:#e6e9ef;border-color:#4c9aff}
 .nav a.cur{background:#4c9aff;border-color:#4c9aff;color:#fff}
</style></head><body>
<div class="nav"><a href="/" class="cur">전체</a><a href="/cry">울음 판정</a><a href="/doa">방위각</a><a href="/calib">보정</a><a href="/rec">녹음</a></div><h1>소리 방향 모니터 <span class="dim" id="node"></span></h1>
<div class="card" style="margin-bottom:12px;display:flex;align-items:center;gap:16px;flex-wrap:wrap">
 <span id="rx" class="pill bad" style="font-size:15px;padding:7px 16px">확인 중…</span>
 <span><span class="dim">초당 </span><b id="pps">-</b><span class="dim"> 패킷</span></span>
 <span><span class="dim">마지막 수신 </span><b id="since">-</b></span>
 <span><span class="dim">누적 </span><b id="tot">-</b></span>
 <span><span class="dim">UDP </span><b id="port">-</b></span>
 <button onclick="ping()" style="margin-left:auto">지금 확인</button>
 <span id="pingmsg" class="dim"></span>
</div>
<div class="grid">

 <div class="card"><h2>실시간 음량 (300~1500Hz)</h2>
  <canvas id="wave" width="600" height="76"></canvas>
  <div class="row"><span class="dim">패킷</span><span id="pkt">-</span></div>
  <div class="row"><span class="dim">모드</span><span id="mode">-</span></div>
  <div style="margin-top:10px">
   <button onclick="cmd('STREAM')">연속 전송</button>
   <button onclick="cmd('AUTO')">울음 때만</button>
   <button onclick="cmd('OFF')">음량만</button>
  </div>
 </div>

 <div class="card" style="grid-column:1/-1"><h2>증폭 조절 — 파형을 보면서 맞추세요</h2>
  <canvas id="wv" width="900" height="150"></canvas>
  <div class="row" style="margin-top:8px">
   <span><span class="dim">최근 최대 </span><b id="pk">-</b>
         <span class="dim"> / 32768 </span><b id="pkp">-</b></span>
   <span id="clip"></span>
  </div>
  <div class="bar" style="margin:4px 0 12px"><i id="pkb"></i></div>
  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
   <span class="dim">GAIN_SHIFT</span>
   <button class="gb" data-n="10" onclick="gain(10)">10</button>
   <button class="gb" data-n="11" onclick="gain(11)">11</button>
   <button class="gb" data-n="12" onclick="gain(12)">12</button>
   <button class="gb" data-n="13" onclick="gain(13)">13</button>
   <button class="gb" data-n="14" onclick="gain(14)">14</button>
   <button class="gb" data-n="15" onclick="gain(15)">15</button>
   <button class="gb" data-n="16" onclick="gain(16)">16</button>
   <span class="dim" style="margin-left:4px">← 작을수록 <b style="color:#e6e9ef">크게</b> 들립니다</span>
   <button id="agb" onclick="agc()" style="margin-left:auto">자동</button>
   <span id="gnow" class="pill"></span>
  </div>
  <div id="agwhy" class="dim" style="font-size:12px;margin-top:8px"></div>
  <div class="dim" style="font-size:12px;margin-top:4px">
   파형이 위아래 점선(포화선)에 닿으면 소리가 깨집니다 — 숫자를 <b>올리세요</b>.
   거의 평평하면 너무 작은 것이니 <b>내리세요</b>.
   <b>자동</b>을 켜면 깨지지 않는 선에서 가장 크게 맞춥니다.</div>
 </div>

 <div class="card"><h2>마이크 4개</h2>
  <div id="mics"></div>
  <div id="pol" style="margin-top:10px"></div>
 </div>

 <div class="card clickable" onclick="location.href='/cry'" title="판정 화면으로">
  <h2>울음 판별 <span style="float:right;color:#4c9aff">자세히 →</span></h2>
  <div id="cry" class="big">-</div>
  <div class="row"><span class="dim">마지막 버스트</span><span id="btime">-</span></div>
  <div class="row"><span class="dim">길이</span><span id="bdur">-</span></div>
  <div class="row"><span class="dim">onset 창</span><span id="bons">-</span></div>
  <div class="row"><span class="dim">서버 전송</span><span id="bsent">-</span></div>
  <div class="row"><span class="dim">temi 소음</span><span id="ego">-</span></div>
 </div>

 <div class="card clickable" onclick="location.href='/doa'" title="방위각 상세">
  <h2>방위각 <span style="float:right;color:#4c9aff">자세히 →</span></h2>
  <div style="display:flex;align-items:center;gap:14px">
   <svg width="104" height="104" viewBox="-54 -54 108 108">
    <circle r="48" fill="none" stroke="#262b36" stroke-width="1.5"/>
    <line x1="0" y1="-48" x2="0" y2="-40" stroke="#4c9aff" stroke-width="2"/>
    <text x="0" y="-32" fill="#8b93a7" font-size="9" text-anchor="middle">정면</text>
    <line id="nd" x1="0" y1="0" x2="0" y2="-44" stroke="#ef5350" stroke-width="3"
          stroke-linecap="round"/>
    <circle r="3.5" fill="#ef5350"/>
   </svg>
   <div><div class="big" id="theta">-</div>
    <div class="dim" id="side">측정 없음</div>
    <div style="margin-top:7px"><span class="dim">신뢰도 </span><span id="conf">-</span></div>
    <div><span class="dim">turnBy </span><span id="turn">-</span></div></div>
  </div>
 </div>

 <div class="card" style="grid-column:1/-1"><h2>마이크 쌍별 도착 시간차</h2>
  <table id="taus"><tr><td class="dim">아직 측정 없음</td></tr></table>
  <div class="dim" style="margin-top:8px;font-size:12px">
   15cm 정사각에서 이웃 쌍은 ±21샘플(±437µs), 대각은 ±30샘플을 넘을 수 없습니다.
   넘으면 배선이나 보정이 틀린 것입니다.</div>
 </div>
</div>
<script>
const $=i=>document.getElementById(i), W=$('wave'), X=W.getContext('2d');
let hist=[];
let prev={}, pps=0;
function gain(n){ fetch('/cmd?c=GAIN%20'+n).then(()=>{$('gnow').textContent='보냄 '+n;}); }
let agOn=false;
function agc(){ fetch('/cmd?c=AGC%20'+(agOn?'OFF':'ON')); }
// 지금 값과 자동 여부를 버튼 색으로 칠합니다.
function paintGain(d){
 const a=d.ag||{}, cur=(a.shift!=null?a.shift:d.gain);
 agOn=!!a.on;
 const ab=$('agb');
 if(ab){ ab.className=agOn?'on':''; ab.textContent=agOn?'자동 켜짐':'자동'; }
 document.querySelectorAll('.gb').forEach(b=>{
   const n=+b.dataset.n;
   let c='gb';
   if(n===cur) c+=agOn?' on auto':' on';
   // 자동이 넘지 않는 범위는 점선으로 — 눌러도 되지만 자동은 안 씁니다
   if(agOn && a.lo!=null && (n<a.lo||n>a.hi)) c+=' edge';
   b.className=c;
 });
 const g=$('gnow');
 if(g){ g.className='pill '+(agOn?'ok':'');
        g.textContent=(cur!=null?('지금 '+cur):'알 수 없음'); }
 const w=$('agwhy');
 if(!w) return;
 if(!agOn){ w.innerHTML=a.why?('수동 — '+a.why):'수동'; return; }
 const Z={down:['증폭 줄이는 중','bad'],up:['증폭 키우는 중','warn'],
          band:['유지','ok'],silent:['유지 (소리 없음)','ok'],
          busy:['유지 (울음 분석 중)','ok']};
 const z=Z[a.zone]||['유지','ok'];
 let s='<span class="pill '+z[1]+'">'+z[0]+'</span> '+(a.why||'');
 if(a.clips) s+='   깨짐 '+a.clips+'/'+a.hits+'회';
 if(a.silent_sec>3) s+='   무음 '+a.silent_sec.toFixed(0)+'초';
 else if(a.quiet_sec>3) s+='   작음 '+a.quiet_sec.toFixed(0)+'초/'+a.low_sec+'초';
 if(a.left!=null) s+='   남은 조절 '+a.left+'/'+a.budget+'회';
 if(a.log&&a.log.length) s+='<br>이력 '+a.log.map(x=>x.t+' → '+x.n).join(', ');
 w.innerHTML=s;
}
const WV=document.getElementById('wv'), WC=WV?WV.getContext('2d'):null;
function wave(d){
 if(!WC) return;
 const w=WV.width,h=WV.height,m=h/2, FS=32768;
 WC.clearRect(0,0,w,h);
 WC.strokeStyle='#262b36'; WC.beginPath(); WC.moveTo(0,m); WC.lineTo(w,m); WC.stroke();
 WC.setLineDash([4,4]); WC.strokeStyle='#ef5350';
 [0.08,0.92].forEach(f=>{WC.beginPath();WC.moveTo(0,h*f);WC.lineTo(w,h*f);WC.stroke()});
 WC.setLineDash([]);
 WC.fillStyle='#5f6368'; WC.font='10px sans-serif'; WC.fillText('포화', 4, h*0.08-4);
 const a=d.wave||[]; if(!a.length) return;
 WC.strokeStyle='#4c9aff'; WC.lineWidth=1.3; WC.beginPath();
 a.forEach((v,i)=>{const x=w*i/Math.max(1,a.length-1), y=m-(v/FS)*(h*0.42);
  i?WC.lineTo(x,y):WC.moveTo(x,y)}); WC.stroke();
}
async function ping(){
 const m=$('pingmsg'); m.textContent='…';
 const a=await (await fetch('/data')).json();
 await new Promise(r=>setTimeout(r,1000));
 const b=await (await fetch('/data')).json();
 const got=b.pkt-a.pkt, age=b.last_rx?(b.now-b.last_rx):1e9;
 m.textContent = got>0 ? `1초 동안 ${got}개 — 정상` :
   (age<1e8 ? `1초 동안 0개 (마지막 ${age.toFixed(0)}초 전) — 노드를 확인하세요`
            : '한 번도 못 받았습니다 — 노드 IP·포트·방화벽을 확인하세요');
 setTimeout(()=>m.textContent='', 8000);
}
function cmd(c){fetch('/cmd?c='+c)}
function draw(){
 const w=W.width,h=W.height; X.clearRect(0,0,w,h);
 X.strokeStyle='#262b36'; X.beginPath(); X.moveTo(0,h-1); X.lineTo(w,h-1); X.stroke();
 if(!hist.length) return;
 const m=Math.max(900,...hist); X.strokeStyle='#4c9aff'; X.lineWidth=1.6; X.beginPath();
 hist.forEach((v,i)=>{const x=w*i/Math.max(1,hist.length-1), y=h-2-(h-6)*v/m;
   i?X.lineTo(x,y):X.moveTo(x,y)}); X.stroke();
}
async function tick(){
 let d; try{ d=await (await fetch('/data')).json() }catch(e){ return }
 $('node').textContent = d.ip ? `노드 ${d.node} · ${d.ip}` : '노드 대기 중';
 $('port').textContent = d.port || 5005;
 $('tot').textContent = d.pkt.toLocaleString();
 const age = d.last_rx ? (d.now - d.last_rx) : 1e9;
 if(prev.pkt!==undefined && d.now>prev.now){
   const r=(d.pkt-prev.pkt)/(d.now-prev.now); pps=0.6*pps+0.4*r;
 }
 prev={pkt:d.pkt, now:d.now};
 $('pps').textContent = age<2 ? Math.round(pps) : 0;
 $('since').textContent = !d.last_rx ? '없음'
   : (age<1 ? '방금' : (age<120 ? age.toFixed(1)+'초 전' : '오래 전'));
 const rx=$('rx');
 if(age<1){ rx.className='pill ok'; rx.textContent='● UDP 수신 중'; }
 else if(age<5){ rx.className='pill warn'; rx.textContent='● 끊김 — '+age.toFixed(1)+'초'; }
 else { rx.className='pill bad'; rx.textContent='● 신호 없음'; }
 $('pkt').textContent = `${d.pkt} 개 (유실 ${d.lost})`;
 $('mode').textContent = d.mode;
 hist=d.level; draw();
 wave(d);
 const FS=32768, pk=d.peak||0, pct=100*pk/FS;
 if($('pk')){ $('pk').textContent=Math.round(pk); $('pkp').textContent=pct.toFixed(1)+'%'; }
 if($('pkb')){ $('pkb').style.width=Math.min(100,pct)+'%';
 $('pkb').style.background = pct>85?'var(--bad)':(pct>8?'var(--ok)':'var(--warn)');
 }
 if($('clip')) $('clip').innerHTML = (d.clip && d.now-d.clip<3)
   ? '<span class="pill bad">포화 — 숫자를 올리세요</span>'
   : (pct<2 ? '<span class="pill warn">너무 작음 — 숫자를 내리세요</span>'
            : (pct<60?'<span class="pill ok">적당</span>':''));
 paintGain(d);
 $('mics').innerHTML = d.ch.map((v,i)=>{
   const pct=Math.min(100,100*v/Math.max(400,...d.ch));
   return `<div class="mic"><b>${i+1}</b><div class="bar"><i style="width:${pct}%"></i></div>
           <span>${Math.round(v)}</span></div>`}).join('');
 $('pol').innerHTML = d.bad_pol && d.bad_pol.length
   ? `<span class="pill bad">극성 이상: ${d.bad_pol.map(p=>(p[0]+1)+'번').join(', ')}</span>
      <div class="dim" style="margin-top:6px;font-size:12px">L/R 배선을 확인하세요.
      이 상태의 각도는 의미가 없어 서버로 보내지 않습니다.</div>`
   : (d.burst?`<span class="pill ok">배선 정상</span>`:'');
 const eg=d.noise;
 $('ego').innerHTML = !eg ? '<span class="pill warn">빼지 않음</span>'
   : (eg.ready ? `<span class="pill ok">빼는 중</span> ${eg.sec}초 배움`
               : '<span class="pill warn">배우는 중</span>');
 const b=d.burst;
 if(b){
  $('cry').innerHTML = b.cry===false ? '<span class="pill bad">울음 아님</span>'
    : (b.cry===true ? '<span class="pill ok">울음</span>' : '<span class="pill warn">판별 안 함</span>');
  $('btime').textContent=b.t; $('bdur').textContent=b.dur.toFixed(2)+'초';
  $('bons').textContent=b.onsets>=0?b.onsets+'개':'-';
  $('bsent').textContent=b.sent?'보냄':(b.why||'안 보냄');
  const ha = b.has_angle!==false;
  $('theta').textContent = ha?((b.theta>=0?'+':'')+b.theta.toFixed(1)+'°'):'—';
  $('side').textContent = ha?b.side:'울음이 아니라 계산 안 함';
  $('conf').textContent = ha?b.conf.toFixed(2):'—';
  $('turn').textContent = ha?((b.turn_by>=0?'+':'')+b.turn_by.toFixed(0)+'°'):'—';
  const a=(ha?b.theta:0-90)*Math.PI/180, L=ha?44:0;
  $('nd').setAttribute('x2',(L*Math.cos((b.theta-90)*Math.PI/180)).toFixed(1));
  $('nd').setAttribute('y2',(L*Math.sin((b.theta-90)*Math.PI/180)).toFixed(1));
  $('taus').innerHTML = Object.keys(b.tau).length===0
   ? '<tr><td class="dim">울음이 아니라 시간차를 계산하지 않았습니다</td></tr>'
   : Object.entries(b.tau).map(([k,v])=>
    `<tr><td>${k[0]} ↔ ${k[1]}</td><td>${v>=0?'+':''}${v.toFixed(2)} 샘플
     <span class="dim">(${(v/48).toFixed(0)} µs)</span></td></tr>`).join('');
 }
}
setInterval(tick,250); tick();
</script></body></html>"""


CRY_PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<title>울음 판정</title>
<style>
 :root{--bg:#0f1115;--card:#171a21;--line:#262b36;--fg:#e6e9ef;--dim:#8b93a7;
       --ok:#35c46b;--bad:#ef5350;--acc:#4c9aff}
 *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--fg);
   font:15px/1.5 "Malgun Gothic","Apple SD Gothic Neo",sans-serif;padding:20px;
   display:flex;flex-direction:column;gap:14px;min-height:100vh}
 .verdict{flex:1;min-height:230px;border-radius:14px;display:flex;flex-direction:column;
   align-items:center;justify-content:center;gap:10px;background:var(--card);
   border:2px solid var(--line);transition:background .15s,border-color .15s}
 .verdict.on{background:rgba(53,196,107,.14);border-color:var(--ok)}
 .verdict b{font-size:64px;letter-spacing:-2px}
 .verdict small{font-size:15px;color:var(--dim)}
 .card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
 .row{display:flex;justify-content:space-between;padding:4px 0}
 .dim{color:var(--dim)} .bar{height:12px;background:#20242e;border-radius:6px;overflow:hidden}
 .bar>i{display:block;height:100%;width:0;background:var(--acc);transition:width .1s}
 canvas{width:100%;height:90px;display:block}
 table{width:100%;border-collapse:collapse} td{padding:3px 0;border-bottom:1px solid var(--line)}
 td:last-child{text-align:right} a{color:var(--acc)}
 .grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
 .nav{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px}
 .nav a{display:inline-block;padding:8px 16px;border-radius:8px;background:#171a21;border:1px solid #262b36;color:#8b93a7;text-decoration:none;font-size:13.5px;font-weight:600}
 .nav a:hover{background:#232834;color:#e6e9ef;border-color:#4c9aff}
 .nav a.cur{background:#4c9aff;border-color:#4c9aff;color:#fff}
</style></head><body>
<div class="nav"><a href="/">전체</a><a href="/cry" class="cur">울음 판정</a><a href="/doa">방위각</a><a href="/calib">보정</a><a href="/rec">녹음</a></div><div id="v" class="verdict"><b id="vt">—</b><small id="vs">연결 중…</small></div>
<div class="grid">
 <div class="card">
  <div class="row"><span class="dim">최종 점수</span><b id="sc">-</b></div>
  <div class="bar"><i id="scb"></i></div>
  <div class="row" style="margin-top:8px"><span class="dim">YAMNet 울음</span><b id="ym">-</b></div>
  <div class="bar"><i id="ymb" style="background:#7b61ff"></i></div>
  <div class="row" style="margin-top:8px"><span class="dim">임계값</span><span>점수 0.60 · YAMNet 0.09</span></div>
 </div>
 <div class="card">
  <table>
   <tr><td class="dim">대역비 300~1500Hz</td><td id="bd">-</td></tr>
   <tr><td class="dim">기본 주파수 F0</td><td id="f0">-</td></tr>
   <tr><td class="dim">주기성</td><td id="pr">-</td></tr>
   <tr><td class="dim">울음 후보 <small>(느슨한 판정)</small></td><td id="cd">-</td></tr>
   <tr><td class="dim">상태</td><td id="rs">-</td></tr>
   <tr><td class="dim">UDP</td><td id="rx">-</td></tr>
  </table>
 </div>
</div>
<div class="card"><div class="dim" style="font-size:13px;margin-bottom:6px">최근 점수 (0~1)</div>
 <canvas id="g" width="800" height="90"></canvas></div>
<div class="card"><div class="dim" style="font-size:13px;margin-bottom:6px">울음으로 판정된 시각</div>
 <table id="hits"><tr><td class="dim">아직 없음</td></tr></table></div>

<script>
const $=i=>document.getElementById(i), G=$('g'), C=G.getContext('2d');
function draw(h){
 const w=G.width,ht=G.height; C.clearRect(0,0,w,ht);
 C.strokeStyle='#262b36'; C.beginPath();
 const y6=ht-ht*0.6; C.moveTo(0,y6); C.lineTo(w,y6); C.stroke();
 if(!h.length) return;
 C.strokeStyle='#4c9aff'; C.lineWidth=1.8; C.beginPath();
 h.forEach((v,i)=>{const x=w*i/Math.max(1,h.length-1), y=ht-ht*Math.min(1,v);
  i?C.lineTo(x,y):C.moveTo(x,y)}); C.stroke();
}
async function tick(){
 let d; try{ d=await (await fetch('/data')).json() }catch(e){ return }
 const age = d.last_rx ? (d.now-d.last_rx) : 1e9;
 $('rx').textContent = age<1 ? '수신 중' : (age<1e8 ? age.toFixed(0)+'초 끊김' : '없음');
 if(!d.live_on){
  $('vt').textContent='—'; $('vs').textContent='--live 모드가 아닙니다';
  $('v').className='verdict'; return;
 }
 const lage = d.live_rx ? (d.now-d.live_rx) : 1e9;
 if(d.quiet){
  $('v').className='verdict'; $('vt').textContent='측정 멈춤';
  $('vt').style.color='var(--acc)';
  $('vs').textContent='로봇이 돌거나 말하는 중입니다 — 끝나면 자동으로 다시 듣습니다';
  $('rs').textContent='QUIET'; return;
 }
 if(lage>1.5){
  $('v').className='verdict'; $('vt').textContent='대기';
  $('vt').style.color='var(--dim)';
  $('vs').textContent = age<1 ? '원본 오디오가 안 옵니다 — 노드를 연속 전송으로 두세요'
                              : 'UDP 신호가 끊겼습니다';
  $('rs').textContent='원본 없음'; return;
 }
 const L=d.live;
 if(!L){ $('vt').textContent='…'; $('vs').textContent='소리를 기다리는 중'; return; }
 const on=L.is_cry;
 $('v').className = 'verdict'+(on?' on':'');
 $('vt').textContent = on ? '울음' : '조용함';
 $('vt').style.color = on ? 'var(--ok)' : 'var(--dim)';
 $('vs').textContent = on ? '울음으로 판정했습니다' : L.reason;
 $('sc').textContent = L.score.toFixed(2);
 $('scb').style.width = Math.min(100,L.score*100)+'%';
 $('scb').style.background = on ? 'var(--ok)' : 'var(--acc)';
 $('ym').textContent = L.yam==null ? '모으는 중' : L.yam.toFixed(3);
 $('ymb').style.width = L.yam==null ? '0%' : Math.min(100,L.yam/0.3*100)+'%';
 $('bd').textContent = L.band.toFixed(2);
 $('f0').textContent = L.f0 ? L.f0+' Hz' : '-';
 $('pr').textContent = L.per.toFixed(2);
 $('rs').textContent = L.reason;
 const cand = d.cand_last && (d.now-d.cand_last) < 3;
 $('cd').innerHTML = cand ? '<b style="color:var(--warn,#ffb020)">후보 있음</b> <span class="dim">'+(d.cand_why||'')+'</span>' : '<span class="dim">없음</span>';
 if(cand && !on){ $('vt').textContent='울음 후보'; $('vt').style.color='var(--warn,#ffb020)'; $('vs').textContent='확정은 아니지만 울음일 수 있는 소리입니다 — '+(d.cand_why||''); }
 draw(d.cryhist||[]);
 $('hits').innerHTML = (d.cryhits&&d.cryhits.length)
  ? d.cryhits.map(h=>`<tr><td>${h.t}</td><td>점수 ${h.score.toFixed(2)}</td></tr>`).join('')
  : '<tr><td class="dim">아직 없음</td></tr>';
}
setInterval(tick,200); tick();
</script></body></html>"""


DOA_PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<title>방위각</title>
<style>
 :root{--bg:#0f1115;--card:#171a21;--line:#262b36;--fg:#e6e9ef;--dim:#8b93a7;
       --ok:#35c46b;--warn:#f0a93b;--bad:#ef5350;--acc:#4c9aff}
 *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--fg);
   font:14px/1.5 "Malgun Gothic","Apple SD Gothic Neo",sans-serif;padding:18px}
 h2{font-size:13px;color:var(--dim);margin:0 0 10px;font-weight:600}
 .wrap{display:grid;grid-template-columns:minmax(330px,1fr) minmax(300px,1fr);gap:14px}
 .card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
 .row{display:flex;justify-content:space-between;padding:4px 0}
 .dim{color:var(--dim)} .big{font-size:46px;font-weight:700;letter-spacing:-1.5px}
 .bar{height:10px;background:#20242e;border-radius:5px;overflow:hidden}
 .bar>i{display:block;height:100%;width:0;background:var(--acc);transition:width .12s}
 table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
 td{padding:4px 0;border-bottom:1px solid var(--line)} td:last-child{text-align:right}
 .over{color:var(--bad);font-weight:700}
 canvas{display:block;width:100%}
 .pill{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600}
 .ok{background:rgba(53,196,107,.16);color:var(--ok)}
 .warn{background:rgba(240,169,59,.16);color:var(--warn)}
 .bad{background:rgba(239,83,80,.16);color:var(--bad)}
 a{color:var(--acc)}
 .nav{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px}
 .nav a{display:inline-block;padding:8px 16px;border-radius:8px;background:#171a21;border:1px solid #262b36;color:#8b93a7;text-decoration:none;font-size:13.5px;font-weight:600}
 .nav a:hover{background:#232834;color:#e6e9ef;border-color:#4c9aff}
 .nav a.cur{background:#4c9aff;border-color:#4c9aff;color:#fff}
</style></head><body>
<div class="nav"><a href="/">전체</a><a href="/cry">울음 판정</a><a href="/doa" class="cur">방위각</a><a href="/calib">보정</a><a href="/rec">녹음</a></div><h2>방위각 — 각도마다 그럴듯함을 뿌린 지도</h2>
<div class="card" style="margin-bottom:14px;display:flex;gap:14px;align-items:center;flex-wrap:wrap">
 <button id="dn" onclick="fetch('/cmd?c='+(dnOn?'DENOISE%20OFF':'DENOISE%20ON'))"
  style="background:#232834;color:var(--fg);border:1px solid var(--line);border-radius:7px;padding:8px 16px;font:inherit;cursor:pointer;font-weight:700">라이다 소음 빼기: 꺼짐</button>
 <span id="dnst" class="dim" style="font-size:13px"></span>
</div>
<div class="wrap">
 <div class="card"><h2>방향 지도 (SRP-PHAT)</h2>
  <canvas id="pol" width="520" height="520"></canvas>
  <div class="row"><span class="dim">봉우리</span><b id="pk">-</b></div>
  <div class="row"><span class="dim">봉우리 폭</span><b id="wd">-</b></div>
  <div class="dim" style="font-size:12px;margin-top:6px">
   폭이 좁을수록 또렷합니다. 60° 를 넘으면 소리가 약하거나 배선이 틀린 것입니다.</div>
 </div>
 <div>
  <div class="card" style="margin-bottom:14px">
   <h2>지금 각도</h2>
   <div class="big" id="th">-</div>
   <div class="row"><span class="dim">turnBy</span><b id="tb">-</b></div>
   <div class="row"><span class="dim">신뢰도</span><b id="cf">-</b></div>
   <div class="bar"><i id="cfb"></i></div>
   <table style="margin-top:10px">
    <tr><td class="dim">선명도</td><td id="p0">-</td></tr>
    <tr><td class="dim">중복 쌍 일치</td><td id="p1">-</td></tr>
    <tr><td class="dim">대각 교차검증</td><td id="p2">-</td></tr>
    <tr><td class="dim">축 불일치</td><td id="mm">-</td></tr>
   </table>
  </div>
  <div class="card">
   <h2>쌍별 시간차 <span id="lim" class="dim" style="float:right;font-weight:400"></span></h2>
   <table id="taus"><tr><td class="dim">측정 대기</td></tr></table>
   <div id="warn" style="margin-top:8px"></div>
  </div>
 </div>
</div>
<div class="card" style="margin-top:14px"><h2>각도 기록 — 흔들리는 정도가 신뢰도입니다</h2>
 <canvas id="hist" width="1000" height="130"></canvas></div>
<script>
const $=i=>document.getElementById(i);
const P=$('pol'), Q=P.getContext('2d'), H=$('hist'), R=H.getContext('2d');
function polar(m, conf){
 const w=P.width, h=P.height, cx=w/2, cy=h/2, rad=Math.min(w,h)/2-46;
 Q.clearRect(0,0,w,h);
 Q.strokeStyle='#262b36'; Q.fillStyle='#8b93a7'; Q.font='11px sans-serif';
 Q.textAlign='center'; Q.textBaseline='middle';
 [0.25,0.5,0.75,1].forEach(f=>{Q.beginPath();Q.arc(cx,cy,rad*f,0,7);Q.stroke()});
 for(let a=0;a<360;a+=30){
  const r=(a-90)*Math.PI/180;
  Q.beginPath();Q.moveTo(cx,cy);Q.lineTo(cx+rad*Math.cos(r),cy+rad*Math.sin(r));Q.stroke();
  const d=a>180?a-360:a;
  Q.fillText((d>0?'+':'')+d+'°', cx+(rad+22)*Math.cos(r), cy+(rad+22)*Math.sin(r));
 }
 Q.fillStyle='#4c9aff'; Q.fillText('정면', cx, cy-rad-38);
 if(!m) return;
 Q.beginPath();
 m.ang.forEach((a,i)=>{
  const r=(a-90)*Math.PI/180, rr=rad*Math.max(0.02,m.p[i]);
  const x=cx+rr*Math.cos(r), y=cy+rr*Math.sin(r);
  i?Q.lineTo(x,y):Q.moveTo(x,y);
 });
 Q.closePath();
 Q.fillStyle='rgba(76,154,255,.22)'; Q.fill();
 Q.strokeStyle='#4c9aff'; Q.lineWidth=1.8; Q.stroke();
 const pr=(m.peak-90)*Math.PI/180;
 Q.strokeStyle = conf>=0.35 ? '#ef5350' : '#f0a93b'; Q.lineWidth=3;
 Q.beginPath();Q.moveTo(cx,cy);Q.lineTo(cx+rad*Math.cos(pr),cy+rad*Math.sin(pr));Q.stroke();
 Q.fillStyle=Q.strokeStyle; Q.beginPath();Q.arc(cx,cy,4,0,7);Q.fill();
}
function hist(hs){
 const w=H.width,h=H.height; R.clearRect(0,0,w,h);
 R.strokeStyle='#262b36'; R.beginPath(); R.moveTo(0,h/2); R.lineTo(w,h/2); R.stroke();
 R.fillStyle='#8b93a7'; R.font='10px sans-serif'; R.textAlign='left';
 R.fillText('+180°',3,10); R.fillText('0°',3,h/2-3); R.fillText('-180°',3,h-4);
 if(!hs||!hs.length) return;
 hs.forEach((v,i)=>{
  const x=w*i/Math.max(1,hs.length-1), y=h/2-(v[0]/180)*(h/2-8);
  R.fillStyle = v[1]>=0.35 ? 'rgba(53,196,107,.9)' : 'rgba(240,169,59,.55)';
  R.beginPath(); R.arc(x,y,2.4,0,7); R.fill();
 });
}
let dnOn=false;
function paintDn(d){
 dnOn=!!d.denoise;
 const b=$('dn'); b.textContent='라이다 소음 빼기: '+(dnOn?'켜짐':'꺼짐');
 b.style.background=dnOn?'rgba(53,196,107,.22)':'#232834';
 b.style.borderColor=dnOn?'var(--ok)':'var(--line)';
 const nz=d.noise;
 let s=nz?('소음 학습 '+(nz.ready?'완료':'중')+' · '+nz.sec+'초분'+(nz.db!=null?' · '+nz.db+' dB':'')):'';
 if(dnOn&&d.doa_note) s='<b style="color:var(--warn)">'+d.doa_note+'</b> · '+s;
 if(dnOn&&d.doa&&d.doa.den) s='<span class="pill ok">소음 뺀 값</span> '+s;
 $('dnst').innerHTML=s;
}
async function tick(){
 let d; try{ d=await (await fetch('/data')).json() }catch(e){ return }
 const o=d.doa, m=d.map;
 paintDn(d);
 polar(m, o?o.conf:0); hist(d.doahist);
 if(m){ $('pk').textContent=(m.peak>=0?'+':'')+m.peak.toFixed(1)+'°';
   $('wd').innerHTML = m.width.toFixed(0)+'° '+
    (m.width<60?'<span class="pill ok">또렷</span>'
     :(m.width<110?'<span class="pill warn">퍼짐</span>'
       :'<span class="pill bad">봉우리 없음</span>')); }
 if(!o){ $('th').textContent='-'; return; }
 $('th').textContent=(o.theta>=0?'+':'')+o.theta.toFixed(1)+'°';
 $('tb').textContent=(o.turn_by>=0?'+':'')+o.turn_by.toFixed(0)+'°';
 $('cf').textContent=o.conf.toFixed(2);
 $('cfb').style.width=Math.min(100,o.conf*100)+'%';
 $('cfb').style.background = o.conf>=0.35?'var(--ok)':'var(--warn)';
 $('p0').textContent=o.parts[0].toFixed(2);
 $('p1').textContent=o.parts[1].toFixed(2);
 $('p2').textContent=o.parts[2].toFixed(2);
 $('mm').textContent=o.mismatch.toFixed(2)+' 샘플';
 $('lim').textContent='한계 ±'+o.limit.toFixed(0)+' 샘플';
 $('taus').innerHTML = Object.entries(o.tau).map(([k,v])=>{
  const bad=o.over.includes(k);
  return `<tr><td>${k[0]} ↔ ${k[1]}</td><td class="${bad?'over':''}">`+
   `${v>=0?'+':''}${v.toFixed(2)} 샘플 <span class="dim">(${(v/48).toFixed(0)} µs)</span>`+
   (bad?' ⚠':'')+'</td></tr>'; }).join('');
 $('warn').innerHTML = o.over.length
  ? '<span class="pill bad">물리적으로 불가능한 시간차</span>'
    +'<div class="dim" style="margin-top:6px;font-size:12px">마이크 간격으로 낼 수 있는 '
    +'최대 지연을 넘었습니다. 실제 소리로는 나올 수 없는 값이라 배선이나 채널 순서 문제입니다.</div>'
  : '';
}
setInterval(tick,300); tick();
</script></body></html>"""


CALIB_PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<title>어레이 보정</title>
<style>
 :root{--bg:#0f1115;--card:#171a21;--line:#262b36;--fg:#e6e9ef;--dim:#8b93a7;
       --ok:#35c46b;--warn:#f0a93b;--bad:#ef5350;--acc:#4c9aff}
 *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--fg);
   font:14px/1.6 "Malgun Gothic","Apple SD Gothic Neo",sans-serif;padding:18px;
   max-width:1080px;margin:0 auto}
 h1{font-size:19px;margin:0 0 4px} .sub{color:var(--dim);font-size:13px;margin-bottom:16px}
 .step{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--line);
   border-radius:10px;padding:16px;margin-bottom:12px}
 .step.on{border-left-color:var(--acc)} .step.good{border-left-color:var(--ok)}
 .step.bad{border-left-color:var(--bad)}
 .step h2{font-size:15px;margin:0 0 4px;display:flex;align-items:center;gap:9px}
 .n{display:inline-flex;width:23px;height:23px;border-radius:50%;background:#262b36;
   color:var(--dim);font-size:12px;align-items:center;justify-content:center;flex:0 0 auto}
 .step.good .n{background:var(--ok);color:#0f1115} .step.on .n{background:var(--acc);color:#fff}
 .step.bad .n{background:var(--bad);color:#fff}
 .how{color:var(--dim);font-size:13px;margin:6px 0 10px}
 table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:13px}
 td{padding:4px 0;border-bottom:1px solid var(--line)} td:last-child{text-align:right}
 .pill{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:700}
 .ok{background:rgba(53,196,107,.16);color:var(--ok)}
 .warn{background:rgba(240,169,59,.16);color:var(--warn)}
 .bad{background:rgba(239,83,80,.16);color:var(--bad)}
 code{background:#20242e;padding:2px 7px;border-radius:5px;font-size:12.5px}
 .bar{height:9px;background:#20242e;border-radius:5px;overflow:hidden;margin:5px 0}
 .bar>i{display:block;height:100%;width:0}
 button{background:#232834;color:var(--fg);border:1px solid var(--line);border-radius:7px;
   padding:6px 12px;font:inherit;cursor:pointer;margin:2px 4px 2px 0}
 button:hover{background:#2b3140} a{color:var(--acc)}
 .gb{min-width:42px;text-align:center;transition:background .12s,border-color .12s}
 .gb.on{background:rgba(76,154,255,.22);border-color:var(--acc);color:#cfe2ff;font-weight:700}
 .gb.on.auto{background:rgba(53,196,107,.22);border-color:var(--ok);color:#bdf0d0}
 .gb.edge{border-style:dashed;opacity:.5}
 #agb.on{background:rgba(53,196,107,.2);border-color:var(--ok);color:#bdf0d0;font-weight:700}
 .two{display:grid;grid-template-columns:1fr 1fr;gap:16px}
 .nav{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px}
 .nav a{display:inline-block;padding:8px 16px;border-radius:8px;background:#171a21;border:1px solid #262b36;color:#8b93a7;text-decoration:none;font-size:13.5px;font-weight:600}
 .nav a:hover{background:#232834;color:#e6e9ef;border-color:#4c9aff}
 .nav a.cur{background:#4c9aff;border-color:#4c9aff;color:#fff}
</style></head><body>
<div class="nav"><a href="/">전체</a><a href="/cry">울음 판정</a><a href="/doa">방위각</a><a href="/calib" class="cur">보정</a><a href="/rec">녹음</a></div><h1>어레이 보정</h1>
<div class="sub">위에서부터 차례로. 앞 단계가 초록이 되기 전에는 다음으로 가지 마세요 —
 틀린 값 위에 보정하면 오차가 보정값에 녹아들어 나중에 분리가 안 됩니다.
</div>

<div class="step" id="s0"><h2><span class="n">0</span>소리가 들어오나</h2>
 <div class="how">UDP 가 끊겨 있으면 아래는 전부 의미가 없습니다.</div>
 <table><tr><td>UDP</td><td id="v-udp">-</td></tr>
  <tr><td>원본 오디오</td><td id="v-pcm">-</td></tr>
  <tr><td>채널 4개</td><td id="v-ch">-</td></tr></table>
</div>

<div class="step" id="s1"><h2><span class="n">1</span>증폭</h2>
 <div class="how">박수를 쳐 보세요. 피크가 <b>10~60%</b> 면 좋습니다.
  85% 를 넘으면 깨지고, 2% 밑이면 너무 작습니다.</div>
 <div class="bar"><i id="v-pkb"></i></div>
 <table><tr><td>최근 피크</td><td id="v-pk">-</td></tr></table>
 <div style="margin-top:8px;display:flex;align-items:center;gap:6px;flex-wrap:wrap">
  <span class="dim" style="color:var(--dim)">GAIN_SHIFT</span>
  <button class="gb" data-n="10" onclick="g(10)">10</button>
  <button class="gb" data-n="11" onclick="g(11)">11</button>
  <button class="gb" data-n="12" onclick="g(12)">12</button>
  <button class="gb" data-n="13" onclick="g(13)">13</button>
  <button class="gb" data-n="14" onclick="g(14)">14</button>
  <button class="gb" data-n="15" onclick="g(15)">15</button>
  <button class="gb" data-n="16" onclick="g(16)">16</button>
  <span style="color:var(--dim);font-size:12.5px">← 작을수록 크게</span>
  <button id="agb" onclick="agc()" style="margin-left:auto">자동</button>
 </div>
 <div id="agwhy" class="dim" style="font-size:12px;margin-top:6px;color:var(--dim)"></div>
</div>

<div class="step" id="s2"><h2><span class="n">2</span>어레이 건강</h2>
 <div class="how"><b>박수나 처프</b> 같은 광대역 소리를 내세요. 웅웅거리는 소음으로는 판정이 안 됩니다.<br>
  같은 축의 두 쌍은 어느 방향에서 와도 거의 같아야 합니다.</div>
 <div class="two"><div>
  <table>
   <tr><td>τ12 vs τ34</td><td id="v-m1">-</td></tr>
   <tr><td>τ13 vs τ24</td><td id="v-m2">-</td></tr>
   <tr><td>대각 교차검증</td><td id="v-dg">-</td></tr>
   <tr><td>피크 선명도</td><td id="v-sh">-</td></tr>
  </table></div><div>
  <table id="v-tau"><tr><td style="color:var(--dim)">측정 대기</td></tr></table>
 </div></div>
 <div id="v-s2" style="margin-top:10px"></div>
</div>

<div class="step" id="s3"><h2><span class="n">3</span>간격 — 소리로 역산</h2>
 <div class="how">멀리 있는 음원이면 지연 크기가 기하학적 최대와 같아야 합니다.
  <b>자 없이</b> 소리만으로 간격을 되짚습니다. 설정값과 10% 안으로 맞으면 기하가 맞는 것입니다.</div>
 <table>
  <tr><td>설정한 간격</td><td id="v-dset">-</td></tr>
  <tr><td>소리로 역산한 간격</td><td id="v-dest">-</td></tr>
  <tr><td>반지름 (1.0 이어야 함)</td><td id="v-rad">-</td></tr>
 </table>
 <div id="v-s3" style="margin-top:10px"></div>
</div>

<div class="step" id="s4"><h2><span class="n">4</span>방향 부호</h2>
 <div class="how">앞뒤·좌우가 뒤집혀 꽂혔는지 소리로 정합니다. 단추를 누른 뒤
  <b>박수</b>를 또렷하게 15번쯤 치세요. 소리는 어레이에서 1~2m, 같은 방향에서.</div>
 <button onclick="cal('START FRONT')">① 정면에서 측정</button>
 <button onclick="cal('START RIGHT')">② 오른쪽에서 측정</button>
 <table style="margin-top:8px">
  <tr><td>정면 결과</td><td id="v-front">-</td></tr>
  <tr><td>오른쪽 결과</td><td id="v-right">-</td></tr>
  <tr><td>지금 적용 중</td><td id="v-sign">-</td></tr></table>
</div>

<div class="step" id="s5"><h2><span class="n">5</span>버스 오프셋</h2>
 <div class="how">①②(I2S0)와 ③④(I2S1)가 몇 샘플 어긋나 시작하는지 뺍니다.
  <b>4번을 먼저 적용</b>해야 합니다 — 안 하면 오프셋을 두 배로 잘못 저장합니다.
  소리를 <b>정면</b>에 두고 박수를 15번쯤 치세요.</div>
 <button onclick="cal('START OFFSET')">정면에서 오프셋 측정</button>
 <table style="margin-top:8px">
  <tr><td>측정 결과</td><td id="v-off">-</td></tr>
  <tr><td>저장된 보정</td><td id="v-cal">-</td></tr></table>
</div>

<div class="step" id="s6"><h2><span class="n">6</span>적용</h2>
 <div class="how">측정 결과를 <code>doa_calib.json</code> 에 저장하고 <b>서버를 끄지 않고 바로</b> 씁니다.
  적용하기 전에는 아무것도 바뀌지 않습니다.</div>
 <div id="cal-prog" style="font-size:15px;font-weight:700;color:var(--acc);min-height:22px"></div>
 <div id="cal-msg" class="how"></div>
 <button id="cal-apply" onclick="cal('APPLY')">적용하고 저장</button>
 <button onclick="cal('CANCEL')">측정 취소</button>
 <button onclick="cal('CLEAR')">결과 버리기</button>
 <div id="cal-done" class="how"></div>
</div>

<script>
const $=i=>document.getElementById(i);
function g(n){fetch('/cmd?c=GAIN%20'+n)}
function cal(c){fetch('/cmd?c='+encodeURIComponent('CAL '+c))}
function paintCal(d){
 const c=d.cal||{}, r=c.res||{};
 const dir=(m,sd)=>`${m>=0?'+':''}${m.toFixed(0)}° (흩어짐 ${sd.toFixed(0)}°)`
   +(sd>35?' <span class="pill warn">흩어짐 큼 — 다시</span>':'');
 $('v-front').innerHTML = r.y_sign==null ? '-' : dir(r.front_med,r.front_sd)
   +` → 앞뒤 <b>${r.y_sign>0?'그대로':'뒤집음'}</b>`;
 $('v-right').innerHTML = r.x_sign==null ? '-' : dir(r.right_med,r.right_sd)
   +` → 좌우 <b>${r.x_sign>0?'그대로':'뒤집음'}</b>`;
 $('v-off').innerHTML = r.bus_offset==null ? '-'
   : `버스 오프셋 ${r.bus_offset>=0?'+':''}${r.bus_offset.toFixed(2)} 샘플`;
 const sg=d.signs||[1,1];
 $('v-sign').innerHTML = `x_sign ${sg[0]>0?'+':'-'}1 · y_sign ${sg[1]>0?'+':'-'}1 `
   +(d.signs_ok?pill('측정값 적용 중','ok'):pill('기본값(측정 안 함)','warn'));
 $('cal-prog').textContent = c.step ? `측정 중 ${c.n||0}/${c.need||15}` : '';
 $('cal-msg').textContent = c.msg||'';
 $('cal-apply').disabled = !((r.x_sign!=null&&r.y_sign!=null)||r.bus_offset!=null);
 $('cal-done').textContent = c.applied ? ('마지막 적용 '+c.applied) : '';
 cls($('s4'), d.signs_ok?'good':((c.step==='front'||c.step==='right')?'on':''));
 cls($('s5'), c.step==='offset'?'on':'');
 cls($('s6'), (r.x_sign!=null&&r.y_sign!=null)||r.bus_offset!=null?'on':(d.calib_ok?'good':''));
}
let agOn=false;
function agc(){ fetch('/cmd?c=AGC%20'+(agOn?'OFF':'ON')); }
function paintGain(d){
 const a=d.ag||{}, cur=(a.shift!=null?a.shift:d.gain);
 agOn=!!a.on;
 const ab=$('agb');
 if(ab){ ab.className=agOn?'on':''; ab.textContent=agOn?'자동 켜짐':'자동'; }
 document.querySelectorAll('.gb').forEach(b=>{
   const n=+b.dataset.n;
   let c='gb';
   if(n===cur) c+=agOn?' on auto':' on';
   if(agOn && a.lo!=null && (n<a.lo||n>a.hi)) c+=' edge';
   b.className=c;
 });
 const w=$('agwhy');
 if(!w) return;
 if(!agOn){ w.innerHTML='수동'+(cur!=null?(' — 지금 '+cur):'')
                        +(a.why?' ('+a.why+')':''); return; }
 const Z={down:['증폭 줄이는 중','bad'],up:['증폭 키우는 중','warn'],
          band:['유지','ok'],silent:['유지 (소리 없음)','ok'],
          busy:['유지 (울음 분석 중)','ok']};
 const z=Z[a.zone]||['유지','ok'];
 let s='<span class="pill '+z[1]+'">'+z[0]+'</span> 지금 '+cur+' — '+(a.why||'');
 if(a.clips) s+='   깨짐 '+a.clips+'/'+a.hits+'회';
 if(a.left!=null) s+='   남은 조절 '+a.left+'/'+a.budget+'회';
 w.innerHTML=s;
}
function cls(el, s){ el.className='step'+(s?' '+s:''); }
function pill(t,c){ return `<span class="pill ${c}">${t}</span>`; }
async function tick(){
 let d; try{ d=await (await fetch('/data')).json() }catch(e){ return }
 const age=d.last_rx?(d.now-d.last_rx):1e9, lage=d.live_rx?(d.now-d.live_rx):1e9;
 $('v-udp').innerHTML = age<1?pill('수신 중','ok'):(age<1e8?pill(age.toFixed(0)+'초 끊김','bad'):pill('없음','bad'));
 $('v-pcm').innerHTML = lage<1.5?pill('들어옴','ok'):pill('없음 — 연속 전송으로 두세요','warn');
 const ch=d.ch||[0,0,0,0], alive=ch.filter(v=>v>5).length;
 $('v-ch').innerHTML = alive===4?pill('4개 다 살아 있음','ok'):pill(alive+'개만 신호','bad');
 cls($('s0'), (age<1&&lage<1.5&&alive===4)?'good':'bad');

 const pk=d.peak||0, pct=100*pk/32768;
 $('v-pk').textContent=Math.round(pk)+' / 32768  ('+pct.toFixed(1)+'%)';
 $('v-pkb').style.width=Math.min(100,pct)+'%';
 const pg = pct>=10&&pct<=60;
 $('v-pkb').style.background = pct>85?'var(--bad)':(pg?'var(--ok)':'var(--warn)');
 cls($('s1'), pct>85?'bad':(pg?'good':'on'));
 paintGain(d);          // 아래 early return 보다 먼저 — 각도가 없어도 칠해야 합니다
 paintCal(d);

 const o=d.doa;
 if(!o){ $('v-s2').innerHTML=pill('측정 대기','warn'); return; }
 const m1=Math.abs(o.tau['12']-o.tau['34']), m2=Math.abs(o.tau['13']-o.tau['24']);
 const f=(v,lim)=>`${v.toFixed(2)} 샘플 ${v<lim?pill('좋음','ok'):pill('안 맞음','bad')}`;
 $('v-m1').innerHTML=f(m1,2); $('v-m2').innerHTML=f(m2,2);
 $('v-dg').innerHTML=f(o.diag,2);
 $('v-sh').innerHTML=(o.peak||0).toFixed(2)+' '+((o.peak||0)>1.8?pill('뚜렷','ok'):pill('흐림 — 광대역 소리를 내세요','warn'));
 $('v-tau').innerHTML=Object.entries(o.tau).map(([k,v])=>
  `<tr><td>${k[0]} ↔ ${k[1]}</td><td class="${o.over.includes(k)?'':''}">${v>=0?'+':''}${v.toFixed(2)}`
  +(o.over.includes(k)?' ⚠ 한계 밖':'')+'</td></tr>').join('');
 const s2ok = m1<2 && m2<2 && o.diag<2 && o.over.length===0;
 $('v-s2').innerHTML = s2ok?pill('어레이 정상 — 다음으로','ok')
   :(o.over.length?pill('불가능한 시간차 — 펌웨어 DIAG 로 극성 확인','bad')
                  :pill('축이 안 맞습니다 — 광대역 소리로 다시','bad'));
 cls($('s2'), s2ok?'good':'bad');

 $('v-dset').textContent=(o.d_mm||0)+' mm';
 $('v-dest').textContent=(o.spacing_mm||0)+' mm';
 const rad=o.radius||0, rok=rad>0.9&&rad<1.1;
 $('v-rad').innerHTML=rad.toFixed(3)+' '+(rok?pill('맞음','ok'):pill('어긋남','warn'));
 $('v-s3').innerHTML = !s2ok ? pill('2번이 먼저입니다','warn')
   : (rok?pill('기하 확인됨','ok')
        :pill(`설정 ${o.d_mm}mm 와 역산 ${o.spacing_mm}mm 가 다릅니다 — --spacing 으로 맞추세요`,'warn'));
 cls($('s3'), !s2ok?'':(rok?'good':'on'));

 $('v-cal').innerHTML = o.uncal?pill('없음','warn'):pill('적용 중','ok');
 if(!(d.cal&&d.cal.step==='offset')) cls($('s5'), o.uncal?'':'good');
}
setInterval(tick,400); tick();
</script></body></html>"""


REC_PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<title>녹음</title>
<style>
 :root{--bg:#0f1115;--card:#171a21;--line:#262b36;--fg:#e6e9ef;--dim:#8b93a7;
       --ok:#35c46b;--warn:#f0a93b;--bad:#ef5350;--acc:#4c9aff}
 *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--fg);
   font:14px/1.6 "Malgun Gothic","Apple SD Gothic Neo",sans-serif;padding:18px;max-width:1080px;margin:0 auto}
 h1{font-size:19px;margin:0 0 4px} .sub{color:var(--dim);font-size:13px;margin-bottom:14px}
 .card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:12px}
 .card h2{font-size:15px;margin:0 0 8px}
 .how{color:var(--dim);font-size:13px;margin:4px 0 10px}
 table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:13px}
 td,th{padding:5px 6px;border-bottom:1px solid var(--line);text-align:left} th{color:var(--dim);font-weight:600}
 .pill{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:700}
 .ok{background:rgba(53,196,107,.16);color:var(--ok)} .warn{background:rgba(240,169,59,.16);color:var(--warn)}
 .bad{background:rgba(239,83,80,.16);color:var(--bad)}
 button{background:#232834;color:var(--fg);border:1px solid var(--line);border-radius:7px;
   padding:7px 13px;font:inherit;cursor:pointer;margin:2px 4px 2px 0}
 button:hover:not(:disabled){background:#2b3140} button:disabled{opacity:.4;cursor:default}
 button.on{background:rgba(76,154,255,.25);border-color:var(--acc);color:#cfe2ff;font-weight:700}
 button.go{background:var(--ok);border-color:var(--ok);color:#0f1115;font-weight:700}
 button.stop{background:var(--bad);border-color:var(--bad);color:#fff;font-weight:700}
 input,select{background:#20242e;color:var(--fg);border:1px solid var(--line);border-radius:7px;padding:6px 9px;font:inherit}
 .big{font-size:46px;font-weight:800;font-variant-numeric:tabular-nums;line-height:1.1}
 .bar{height:10px;background:#20242e;border-radius:5px;overflow:hidden;margin:8px 0}
 .bar>i{display:block;height:100%;width:0;background:var(--acc)}
 .dim{color:var(--dim)}
 .nav{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px}
 .nav a{display:inline-block;padding:8px 16px;border-radius:8px;background:#171a21;border:1px solid #262b36;color:#8b93a7;text-decoration:none;font-size:13.5px;font-weight:600}
 .nav a:hover{background:#232834;color:#e6e9ef;border-color:#4c9aff}
 .nav a.cur{background:#4c9aff;border-color:#4c9aff;color:#fff}
 .row{display:flex;gap:18px;flex-wrap:wrap;align-items:baseline}
</style></head><body>
<div class="nav"><a href="/">전체</a><a href="/cry">울음 판정</a><a href="/doa">방위각</a><a href="/calib">보정</a><a href="/rec" class="cur">녹음</a></div>
<h1>녹음 · 저장 · 재생</h1>
<div class="sub">노드에서 오는 4채널 원본을 저장하고, 저장한 파일을 서버 안에서 다시 틀어 같은 경로로 분석합니다.</div>

<div class="card" id="cnet"><h2>네트워크 (UDP) 상태</h2>
 <div id="net-v" style="margin-bottom:6px"></div>
 <table>
  <tr><td>받은 패킷</td><td id="n-rx">-</td><td class="dim">초당 375개가 정상</td></tr>
  <tr><td>유실 (seq 가 건너뜀)</td><td id="n-lost">-</td><td class="dim">망에서 잃은 것</td></tr>
  <tr><td>읽는 간격이 0.1초 넘게 벌어진 횟수</td><td id="n-gaps">-</td><td class="dim" id="n-gaps2"></td></tr>
  <tr><td>서버가 0.1초 넘게 바빴던 횟수</td><td id="n-stall">-</td><td class="dim" id="n-stall2"></td></tr>
  <tr><td>노드 버스 정렬 (①② ↔ ③④)</td><td id="n-al">-</td><td class="dim">실패면 앞뒤·좌우가 통째로 틀어집니다</td></tr>
  <tr><td>노드 안에서 소리가 빠진 횟수</td><td id="n-hole">-</td><td class="dim" id="n-hole2">노드 시각(t_us)이 건너뜀</td></tr>
 </table>
 <button onclick="send('NET RESET')">카운터 초기화</button>
</div>

<div class="card" id="crec"><h2>녹음</h2>
 <div id="rec-off" class="how" style="display:none">녹음 폴더가 없습니다. redeploy.ps1 로 올리면 켜집니다.</div>
 <div id="rec-idle">
  <div class="how">무엇을 녹음할지 고르세요. 이름이 파일에 붙어 나중에 구분됩니다.</div>
  <div id="labels"></div>
  <div style="margin:8px 0">
   직접 쓰기 <input id="lab" placeholder="예: 정면_울음" style="width:200px">
   길이 <select id="dur"><option value="30">30초</option><option value="60">1분</option>
    <option value="120" selected>2분</option><option value="180">3분</option>
    <option value="300">5분</option><option value="0">직접 멈출 때까지</option></select>
  </div>
  <button class="go" id="rec-go" onclick="recStart()">● 녹음 시작</button>
 </div>
 <div id="rec-on" style="display:none">
  <div class="row"><span class="pill bad">● 녹음 중</span><span id="rec-lab" class="dim"></span></div>
  <div class="big" id="rec-t">00:00</div>
  <div class="bar"><i id="rec-bar"></i></div>
  <div class="dim" id="rec-w" style="font-size:13px"></div>
  <div class="dim" id="rec-f" style="font-size:12.5px"></div>
  <button class="stop" onclick="send('REC STOP')">■ 중지하고 저장</button>
 </div>
 <div id="rec-log" class="how" style="margin-top:8px"></div>
</div>

<div class="card" id="crp" style="display:none"><h2>재생 중 <span class="pill warn" id="rp-st"></span></h2>
 <div class="how">재생하는 동안 실제 노드 소리는 무시합니다. 결과는 <a href="/cry" style="color:var(--acc)">울음 판정</a>·<a href="/doa" style="color:var(--acc)">방위각</a> 화면에서 그대로 보입니다.</div>
 <div class="big" id="rp-t">0:00</div>
 <div class="bar"><i id="rp-bar"></i></div>
 <div class="dim" id="rp-f" style="font-size:12.5px"></div>
 <table style="margin-top:8px"><tr><td>방위각</td><td id="rp-th">-</td><td>신뢰도</td><td id="rp-cf">-</td><td>울음</td><td id="rp-cry">-</td></tr></table>
 <button class="stop" onclick="send('PLAY STOP')">■ 재생 중지</button>
</div>

<div class="card"><h2>저장된 녹음</h2>
 <table id="lib"><tr><th>이름</th><th>메모</th><th>길이</th><th>크기</th><th>시각</th><th></th></tr></table>
 <div class="how" id="lib-empty">아직 없습니다.</div>
</div>

<script>
const $=i=>document.getElementById(i);
const LABELS=['정면','오른쪽','뒤','왼쪽','라이다만','울음'];
let picked='';
function send(c){ return fetch('/cmd?c='+encodeURIComponent(c)); }
function mmss(s){ s=Math.max(0,Math.floor(s)); return String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0'); }
function pill(t,c){ return `<span class="pill ${c}">${t}</span>`; }
(function(){ $('labels').innerHTML=LABELS.map(l=>`<button data-l="${l}" onclick="pick('${l}')">${l}</button>`).join(''); })();
function pick(l){ picked=(picked===l?'':l); document.querySelectorAll('#labels button').forEach(b=>b.className=(b.dataset.l===picked?'on':'')); if(picked) $('lab').value=''; }
function recStart(){
 const lab=($('lab').value.trim()||picked||'').replace(/\\s+/g,'_');
 send('REC START '+$('dur').value+' '+lab);
}
function play(f){ send('PLAY '+f); }
async function tick(){
 let d; try{ d=await (await fetch('/data')).json() }catch(e){ return }
 const n=d.net;
 if(n){
  $('n-rx').textContent=n.rx.toLocaleString()+'  ('+n.secs+'초 동안)';
  $('n-lost').innerHTML=n.lost.toLocaleString()+'  ('+n.loss_pct+'%) '+(n.lost===0?pill('없음','ok'):(n.loss_pct>0.5?pill('많음','bad'):pill('조금','warn')));
  $('n-gaps').textContent=n.gaps+'번';
  $('n-gaps2').textContent='가장 긴 간격 '+n.max_gap_ms+'ms, 그중 유실이 있던 것 '+n.gaps_lost+'번';
  $('n-stall').textContent=n.stalls+'번';
  $('n-stall2').textContent='가장 오래 바빴던 시간 '+n.max_proc_ms+'ms';
  $('n-al').innerHTML = d.align_ok==null?'-':(d.align_ok?pill('성공','ok'):pill('실패','bad'));
  $('n-hole').innerHTML=n.holes+'번 '+(n.holes===0?pill('없음','ok'):pill(n.hole_ms+'ms 빠짐','bad'));
  $('n-hole2').textContent='받은 소리 '+(n.audio_ms/1000).toFixed(0)+'초 중 노드가 건너뛴 비율 '+(n.audio_ms?(100*n.hole_ms/(n.audio_ms+n.hole_ms)).toFixed(1):0)+'%';
  let v;
  if(n.rx<500) v=pill('모으는 중','warn');
  else if(n.hole_ms>0.02*(n.audio_ms+n.hole_ms)) v=pill('노드가 소리를 건너뛰고 있습니다 (노드 쪽 문제)','bad');
  else if(n.loss_pct>0.5) v=pill('망에서 패킷을 잃고 있습니다','bad');
  else if(n.stalls>0||n.gaps>0) v=pill('유실은 없는데 읽는 쪽이 늦었습니다 (서버 처리 지연)','warn');
  else v=pill('망·서버 모두 정상','ok');
  $('net-v').innerHTML=v;
 }
 const r=d.rec, rp=d.replay;
 $('rec-off').style.display = r===null||r===undefined ? '' : 'none';
 $('crec').querySelectorAll('#rec-idle,#rec-on').forEach(e=>e.style.display='none');
 if(r){
  if(r.on){
   $('rec-on').style.display='';
   const tg=r.target||0;
   $('rec-t').textContent=mmss(r.sec)+(tg?' / '+mmss(tg):'');
   $('rec-w').textContent='받은 소리 '+mmss(r.sec)+' · 시계로 흐른 시간 '+mmss(r.wall||0)
     +(r.wall-r.sec>3?' · 노드가 소리를 건너뛴 만큼 소리 시간이 느리게 갑니다':'');
   $('rec-bar').style.width=(tg?Math.min(100,100*r.sec/tg):0)+'%';
   $('rec-lab').textContent=(r.label||'(이름 없음)')+(r.marks?'  · 울음 표시 '+r.marks+'개':'');
   $('rec-f').textContent=r.file;
  } else { $('rec-idle').style.display=''; $('rec-go').disabled=!!rp; }
  $('rec-log').innerHTML=(r.log&&r.log.length)?('방금 저장: '+r.log.map(x=>`${x.t} ${x.file} (${x.sec}초)`).join(' · ')):'';
 }
 $('crp').style.display=rp?'':'none';
 if(rp){
  $('rp-st').textContent=rp.state;
  $('rp-t').textContent=mmss(rp.sec)+' / '+mmss(rp.total);
  $('rp-bar').style.width=(rp.total?Math.min(100,100*rp.sec/rp.total):0)+'%';
  $('rp-f').textContent=rp.file;
  const o=d.doa, L=d.live;
  $('rp-th').textContent=o?((o.theta>=0?'+':'')+o.theta+'°'):'-';
  $('rp-cf').textContent=o?o.conf.toFixed(2):'-';
  $('rp-cry').innerHTML=L?(L.is_cry?pill('울음','ok'):(d.cand_last&&d.now-d.cand_last<3?pill('후보','warn'):'<span class="dim">조용</span>')):'-';
 }
 const lib=d.recs||[];
 $('lib-empty').style.display=lib.length?'none':'';
 const busy=!!(r&&r.on)||!!rp;
 $('lib').innerHTML='<tr><th>이름</th><th>메모</th><th>길이</th><th>크기</th><th>시각</th><th></th></tr>'+lib.map(x=>
  `<tr><td>${x.file}</td><td>${x.label||''}${x.marks?' <span class="pill warn">울음 '+x.marks+'</span>':''}</td><td>${mmss(x.sec)}</td><td>${x.mb}MB</td><td>${x.started}</td>`
  +`<td><button ${busy?'disabled':''} onclick="play('${x.file}')">▶ 재생</button></td></tr>`).join('');
}
setInterval(tick,500); tick();
</script></body></html>"""


def start(port, state, cmd_fn):
    """대시보드를 백그라운드 스레드로 띄웁니다. state 는 doa.py 가 갱신하는 dict."""

    class H(BaseHTTPRequestHandler):
        def _send(self, body, ctype):
            # 브라우저가 새로고침하거나 탭을 닫으면 응답 도중에 연결이 끊기고,
            # 윈도우에서는 10053/10054 로 올라옵니다. 이게 터미널에 추적을
            # 쏟아내서 정작 봐야 할 측정 출력이 묻힙니다. 조용히 넘깁니다.
            try:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionAbortedError, ConnectionResetError,
                    BrokenPipeError):
                pass

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/data":
                import time as _t
                payload = dict(state, now=_t.time())
                self._send(json.dumps(payload, ensure_ascii=False).encode(),
                           "application/json; charset=utf-8")
            elif u.path.rstrip("/") == "/api/cry":
                # SoundSense 의 공개 창구. /data 는 화면용이라 내부 값이 다 들어
                # 있고 모양도 언제든 바뀝니다. 밖에서 쓰는 쪽은 이쪽만 보세요.
                try:
                    import soundsense
                    body = json.dumps(soundsense.snapshot(state),
                                      ensure_ascii=False).encode()
                except Exception as e:
                    body = json.dumps({"error": str(e)}).encode()
                self._send(body, "application/json; charset=utf-8")
            elif u.path == "/cmd":
                raw = (parse_qs(u.query).get("c") or ["AUTO"])[0].strip()
                c = raw.upper()
                if c.startswith("REC ") or c.startswith("PLAY ") or c in ("NET RESET", "DENOISE ON", "DENOISE OFF"):
                    cmd_fn(raw)
                elif c in ("STREAM", "AUTO", "OFF", "QUIET", "GO"):
                    cmd_fn(c)
                    state["mode"] = c
                elif c.startswith("CAL "):
                    # 웹 보정 — 측정 시작/취소/적용. 실제 처리는 doa.py 가 합니다.
                    cmd_fn(c)
                elif c in ("AGC ON", "AGC OFF"):
                    # 증폭 자동 조절 — 실제 상태는 doa.py 의 AutoGain 이 들고
                    # 있습니다. 여기서 state 를 건드리면 둘이 어긋납니다.
                    cmd_fn(c)
                elif c.startswith("GAIN"):
                    # 펌웨어의 GAIN_SHIFT — 작을수록 크게 들립니다 (10~16)
                    parts = c.split()
                    if len(parts) == 2 and parts[1].isdigit():
                        n = int(parts[1])
                        if 10 <= n <= 16:
                            cmd_fn(f"GAIN {n}")
                self._send(b"ok", "text/plain")
            elif u.path.rstrip("/") == "/rec":
                self._send(REC_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif u.path.rstrip("/") == "/calib":
                self._send(CALIB_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif u.path.rstrip("/") == "/doa":
                self._send(DOA_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif u.path.rstrip("/") == "/cry":
                self._send(CRY_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            else:
                self._send(PAGE.encode("utf-8"), "text/html; charset=utf-8")

        def log_message(self, *a):
            pass                       # 콘솔을 어지럽히지 않습니다

    srv = ThreadingHTTPServer(("0.0.0.0", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
