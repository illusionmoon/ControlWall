# -*- coding: utf-8 -*-
"""手机网页控制端 —— 内嵌在被控端 HTTP 服务里的一整页（单文件，零外部依赖）。

为什么是「内嵌一页」而不是另做一个前端工程：
  · 手机在局域网里要能直接开，被控端必须自己吐页面 —— 现场经常没有外网，
    任何 CDN / npm 构建产物都会变成白屏；
  · 页面**只发 /input 的 op**，注入逻辑一份不写，全在被控端 handle_input
    → _apply（同源铁律）。网页里绝不允许出现第二套"怎么点鼠标"的实现；
  · 零构建、零第三方库，随 exe 一起走，拷过去就能用。

⛔ 安全边界（必须让用户看见）：
  页面本身不做鉴权，鉴权在被控端 handle_input（启动参数 --token）。
  **没设口令时，局域网内任何设备打开这个地址都能操作这台电脑。**
  所以无口令时页面顶部必须挂一条明确警告 —— 不能让它看起来像个私密入口。

⛔ 为什么页面里自带一个「指针圈」：
  MJPEG/桌面复制出来的画面**不含鼠标指针**（DXGI Desktop Duplication 不画
  cursor）。不自己画一个圈，用户在手机上根本不知道光标在哪，触摸板模式
  完全没法用。

坐标系：/input 的 x,y 是 0..1，服务端 _send_mouse_abs 按**主屏**映射
（无 MOUSEEVENTF_VIRTUALDESK），与 /stream 采集的是同一块屏，所以这里只要
按画面实际绘制区域（object-fit:contain 去掉黑边后）归一化就准。
"""

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#0b0d10">
<title>手机控制 · ControlWall</title>
<style>
:root{--bg:#0b0d10;--bar:#151a20;--line:#232a33;--fg:#e8edf2;--dim:#8b98a6;--acc:#2f9cf4;--ok:#3fbf7f;--bad:#e0573b}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;height:100%;background:var(--bg);color:var(--fg);
  font:14px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",sans-serif;
  overscroll-behavior:none}
#app{display:flex;flex-direction:column;height:100vh;height:100dvh}
#bar{display:flex;align-items:center;gap:6px;padding:6px 8px;
  padding-top:calc(6px + env(safe-area-inset-top));
  background:var(--bar);border-bottom:1px solid var(--line);flex:0 0 auto}
#dot{width:8px;height:8px;border-radius:4px;background:var(--dim);flex:0 0 auto}
#dot.on{background:var(--ok)}#dot.bad{background:var(--bad)}
#ttl{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:34vw}
#sp{flex:1 1 auto}
.btn{appearance:none;border:1px solid var(--line);background:#1d242c;color:var(--fg);
  border-radius:7px;padding:7px 9px;font-size:13px;line-height:1;white-space:nowrap}
.btn.on{border-color:var(--acc);background:#12344f;color:#bfe0ff}
#stage{position:relative;flex:1 1 auto;min-height:0;background:#000;overflow:hidden;touch-action:none}
#v{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;display:block;
  -webkit-user-select:none;user-select:none}
#cvs{position:absolute;left:0;top:0;display:none;background:#000}
#hint{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
  color:var(--dim);font-size:13px;text-align:center;padding:20px;pointer-events:none}
#ptr{position:absolute;width:22px;height:22px;border-radius:11px;
  border:2px solid rgba(47,156,244,.9);background:rgba(47,156,244,.16);
  pointer-events:none;display:none;box-shadow:0 0 0 1px rgba(0,0,0,.55);z-index:5}
#warn{flex:0 0 auto;background:#3a2c08;color:#ffd98a;font-size:12px;padding:6px 9px;
  border-bottom:1px solid #4a3a0d;display:none;line-height:1.35}
#warn b{color:#ffc042}
#pads{flex:0 0 auto;background:var(--bar);border-top:1px solid var(--line);padding:8px;
  padding-bottom:calc(8px + env(safe-area-inset-bottom));display:none}
#pads.open{display:block}
#pads .row{display:flex;gap:6px;margin-bottom:6px;flex-wrap:wrap}
#pads .row:last-child{margin-bottom:0}
#txt{flex:1 1 auto;min-width:0;background:#0e1216;border:1px solid var(--line);color:var(--fg);
  border-radius:7px;padding:8px;font-size:14px}
.key{flex:1 1 0;min-width:52px;text-align:center}
#gate{position:fixed;inset:0;background:rgba(6,8,10,.94);display:none;
  align-items:center;justify-content:center;padding:24px;z-index:30}
#gate .box{width:100%;max-width:330px;background:#151a20;border:1px solid var(--line);
  border-radius:12px;padding:16px}
#gate h3{margin:0 0 6px;font-size:15px}
#gate p{margin:0 0 12px;color:var(--dim);font-size:12px}
#gate input{width:100%;padding:9px;border-radius:7px;border:1px solid var(--line);
  background:#0e1216;color:var(--fg);font-size:15px}
#gate .row{display:flex;gap:8px;margin-top:10px}
#gate .btn{flex:1 1 0;padding:10px;text-align:center}
</style>
</head>
<body>
<div id="app">
  <div id="bar">
    <span id="dot"></span>
    <span id="ttl">连接中…</span>
    <span id="sp"></span>
    <button class="btn" id="q">清晰度</button>
    <button class="btn" id="mode">触摸板</button>
    <button class="btn" id="kbd">键盘</button>
    <button class="btn" id="fs">全屏</button>
  </div>
  <div id="warn">⚠ 这台被控端<b>没有设口令</b>：局域网内任何设备都能打开这个地址并操作它。要到被控端面板设一个「控制口令」才算关上门。</div>
  <div id="stage">
    <img id="v" alt="">
    <div id="hint">正在连接画面…</div>
    <div id="ptr"></div>
  </div>
  <div id="pads">
    <div class="row">
      <input id="txt" placeholder="在这里打字，回车发送到被控机" autocomplete="off" autocapitalize="off" autocorrect="off">
      <button class="btn key" id="send" style="flex:0 0 62px">发送</button>
    </div>
    <div class="row">
      <button class="btn key" data-k="esc">Esc</button>
      <button class="btn key" data-k="tab">Tab</button>
      <button class="btn key" data-k="win">Win</button>
      <button class="btn key" data-k="backspace">⌫</button>
      <button class="btn key" data-k="enter">Enter</button>
    </div>
    <div class="row">
      <button class="btn key" data-k="up">↑</button>
      <button class="btn key" data-k="down">↓</button>
      <button class="btn key" data-k="left">←</button>
      <button class="btn key" data-k="right">→</button>
      <button class="btn key" data-k="ctrl+alt+delete">Ctrl+Alt+Del</button>
      <button class="btn key" data-k="alt+tab">Alt+Tab</button>
    </div>
  </div>
</div>
<div id="gate"><div class="box">
  <h3>需要控制口令</h3>
  <p>这台被控端设了口令（启动参数 --token）。输入后才能操作。</p>
  <input id="gtok" type="password" inputmode="text" placeholder="控制口令">
  <div class="row"><button class="btn" id="gok">确定</button></div>
</div></div>
<script>
(function(){
'use strict';
function $(s){return document.querySelector(s);}
var qs=new URLSearchParams(location.search);
var TOKEN=qs.get('token')||'';
try{ if(TOKEN) localStorage.setItem('cw_token',TOKEN); else TOKEN=localStorage.getItem('cw_token')||''; }catch(e){}
var DEV=(function(){
  var ua=navigator.userAgent||'',n='Phone';
  if(/iPad/i.test(ua))n='iPad'; else if(/iPhone|iPod/i.test(ua))n='iPhone'; else if(/Android/i.test(ua))n='Android';
  /* ⛔ 必须是纯 ASCII：HTTP 头只允许 latin-1，写成「iPhone-网页」会让
     fetch 直接抛 TypeError（实测），表现为"点了完全没反应"。 */
  return n+'-Web';
})();
var stage=$('#stage'),img=$('#v'),ptr=$('#ptr'),hint=$('#hint'),dot=$('#dot'),ttl=$('#ttl');
var warn=$('#warn'),gate=$('#gate'),gtok=$('#gtok');

/* ---------- 参数（记住上次选择） ---------- */
var SCALES=[{v:0.35,t:'省流'},{v:0.5,t:'标准'},{v:0.67,t:'清晰'},{v:1,t:'原尺寸'}];
var scale=0.5, si=1;
try{ scale=parseFloat(localStorage.getItem('cw_scale'))||0.5; }catch(e){}
for(var i=0;i<SCALES.length;i++) if(Math.abs(SCALES[i].v-scale)<0.001) si=i;
scale=SCALES[si].v;
var mode='pad';
try{ mode=localStorage.getItem('cw_mode')||'pad'; }catch(e){}
if(mode!=='pad'&&mode!=='direct') mode='pad';

var FPS=15;                      /* 15fps ≈ 66ms/帧，手机解码和流量都合适 */

/* ---------- 发送：两条独立通道 ---------- */
/* move 只保最新一条（低延迟优先）；其它 op 串行不丢弃（顺序 + 不丢 down/up）。 */
var mb=false, mn=null;
function r3(v){ return Math.round(v*1000)/1000; }
function post(op){
  var body=op;
  if(TOKEN){ body.token=TOKEN; }
  return fetch('/input',{method:'POST',
      headers:{'Content-Type':'application/json','X-Client-Name':DEV},
      body:JSON.stringify(body)})
    .then(function(r){
      /* ⛔ 不能用 403 判口令错：被控端对 bad token 回的是 **400**
         （handle_input 抛 PermissionError，do_POST 统一 400）。只认 403
         的话，口令输错永远不弹框 —— 用户看到的只是"点了完全没反应"。
         这里任何非 2xx 都当"可能要口令"，状态轮询会兜底确认。 */
      if(!r.ok){ needGate(); }
      return true;
    },function(){ return false; });      /* 网络失败也 resolve：绝不卡住队列 */
}
function sendMove(x,y){
  if(mb){ mn=[x,y]; return; }
  mb=true;
  post({op:'move',x:r3(x),y:r3(y)}).then(function(){
    mb=false;
    if(mn){ var p=mn; mn=null; sendMove(p[0],p[1]); }
  });
}
var qq=[], qb=false;
function sendOp(op){ qq.push(op); pump(); }
function pump(){
  if(qb||!qq.length) return;
  qb=true;
  post(qq[0]).then(function(){ qq.shift(); qb=false; pump(); });
}

/* ---------- 画面 ---------- */
function streamURL(){
  return '/stream?fps='+FPS+'&scale='+scale;
}

/* ⛔⛔ 两条渲染路径，缺一条就等于一半手机打不开：
   iOS Safari 从 15 起**彻底禁用** multipart/x-mixed-replace（<img> 直接拉
   MJPEG），连接几秒后主动关闭；UC/QQ 等国产内核也会拦。表现为"安卓能看、
   iPhone 一片黑"，而我在电脑上永远复现不出来。
   所以：先用 <img>（安卓原生实现，最省电）；4 秒内一张图都没拿到
   （naturalWidth 还是 0）= 这个浏览器不吃 MJPEG → 自动切 fetch+canvas
   自己解析 multipart 帧。两条路画的是同一路 /stream，不存在两套服务端。 */
var canvasMode=false, cvs=null, c2=null, cvGen=0;
var pendingBlob=null, decoding=false;

function ensureCanvas(){
  if(cvs) return;
  cvs=document.createElement('canvas');
  cvs.id='cvs';
  stage.appendChild(cvs);
  c2=cvs.getContext('2d',{alpha:false});
}
function layoutCanvas(){
  if(!canvasMode||!cvs||!cvs.width) return;
  var r=stage.getBoundingClientRect();
  var s=Math.min(r.width/cvs.width, r.height/cvs.height);
  var w=Math.round(cvs.width*s), h=Math.round(cvs.height*s);
  cvs.style.width=w+'px';
  cvs.style.height=h+'px';
  cvs.style.left=Math.round((r.width-w)/2)+'px';
  cvs.style.top=Math.round((r.height-h)/2)+'px';
}
function decodeBlob(b){
  if(window.createImageBitmap) return createImageBitmap(b);
  return new Promise(function(res,rej){
    var u=URL.createObjectURL(b), im=new Image();
    im.onload=function(){ URL.revokeObjectURL(u); res(im); };
    im.onerror=function(){ URL.revokeObjectURL(u); rej(new Error('decode')); };
    im.src=u;
  });
}
function drainFrames(){
  if(decoding) return;
  decoding=true;
  (function step(){
    if(!pendingBlob){ decoding=false; return; }
    var b=pendingBlob; pendingBlob=null;
    decodeBlob(b).then(function(bm){
      var w=bm.width||bm.naturalWidth, h=bm.height||bm.naturalHeight;
      if(w&&h&&(cvs.width!==w||cvs.height!==h)){
        cvs.width=w; cvs.height=h; layoutCanvas();
      }
      try{ c2.drawImage(bm,0,0); }catch(e){}
      if(bm.close) bm.close();
      step();
    },function(){ step(); });
  })();
}
function pushFrame(jpg){
  pendingBlob=new Blob([jpg],{type:'image/jpeg'});
  drainFrames();
}
function enterCanvasMode(){
  if(canvasMode) return;
  canvasMode=true;
  img.style.display='none';
  ensureCanvas();
  cvs.style.display='block';
  hint.style.display='flex';
  hint.textContent='（该浏览器不支持 MJPEG，已切脚本解码）正在连接…';
  canvasLoop();
}
function canvasLoop(){
  var my=++cvGen;
  fetch(streamURL()+'&_='+Date.now(),{cache:'no-store'}).then(function(r){
    if(!r.ok||!r.body) throw new Error('no body');
    var reader=r.body.getReader();
    var buf=new Uint8Array(0);
    (function pump(){
      reader.read().then(function(res){
        if(my!==cvGen) return;                 /* 被新一轮取代，别再画 */
        if(res.done) throw new Error('eof');
        var v=res.value, nb=new Uint8Array(buf.length+v.length);
        nb.set(buf); nb.set(v,buf.length); buf=nb;
        var s=-1, e=-1, i, j;
        for(i=0;i<buf.length-1;i++){ if(buf[i]===0xFF&&buf[i+1]===0xD8){ s=i; break; } }
        if(s>=0){
          for(j=s+2;j<buf.length-1;j++){ if(buf[j]===0xFF&&buf[j+1]===0xD9){ e=j+2; break; } }
          if(e>s){ pushFrame(buf.slice(s,e)); buf=buf.slice(e); }
        }
        if(buf.length>4*1024*1024) buf=new Uint8Array(0);   /* 异常保护 */
        hint.style.display='none';
        pump();
      }).catch(function(){ throw new Error('read'); });
    })();
  }).catch(function(){
    if(my!==cvGen) return;
    hint.style.display='flex';
    hint.textContent='画面中断，正在重连…';
    setTimeout(function(){ if(my===cvGen) canvasLoop(); },1200);
  });
}

function loadStream(){
  if(canvasMode){ canvasLoop(); return; }
  img.src=streamURL()+'&_='+Date.now();
}
function reload(){
  hint.textContent='正在重新连接…';
  hint.style.display='flex';
  if(canvasMode){ cvGen++; canvasLoop(); return; }
  img.src='';
  setTimeout(loadStream,80);
}
var probeMJPEG=setTimeout(function(){
  /* 4 秒还没解出任何一帧（naturalWidth 仍为 0）→ 这个浏览器不吃 MJPEG */
  if(!canvasMode && (!img.naturalWidth || img.naturalWidth<2)) enterCanvasMode();
},4000);
img.addEventListener('load',function(){
  hint.style.display='none';
  if(img.naturalWidth>1) clearTimeout(probeMJPEG);
});
img.addEventListener('error',function(){
  if(canvasMode) return;
  hint.textContent='画面中断，正在重连…';
  hint.style.display='flex';
  setTimeout(reload,900);
});

/* 状态轮询：标题、口令闸、以及"/status 通但画面死了"的兜底重连 */
var lastOk=Date.now(), coolUntil=0;
function applyStatus(st){
  dot.className='on';
  var nm=String((st&&st.name)||'')||'被控端';
  ttl.textContent=nm;
  ttl.title=nm;
  if(st&&st.screen&&st.screen[0]){ ttl.title=nm+'　'+st.screen[0]+'×'+st.screen[1]; }
  if(st&&st.token){
    warn.style.display='none';
    /* 设了口令又还没输入 → 一进页面就弹，别让用户先点几下才反应过来 */
    if(!TOKEN) needGate();
  }else{
    warn.style.display='block';
  }
}
function poll(){
  fetch('/status',{cache:'no-store'}).then(function(r){ return r.json(); })
    .then(function(st){ lastOk=Date.now(); applyStatus(st); })
    .catch(function(){});
  setTimeout(poll,3000);
  if(Date.now()-lastOk>9000 && Date.now()>coolUntil){
    coolUntil=Date.now()+4000;
    handleDead();
  }
}
var deadN=0;
function handleDead(){
  deadN++;
  if(deadN>=2){ deadN=0; /* 连续两轮再重连，避免抖动 */ }
  reload();
}
setTimeout(poll,600);

/* ---------- 坐标映射（去掉 contain 黑边） ---------- */
/* canvas 兜底时画面尺寸在 canvas 里，不在 img 里 —— 统一从这里取，
   否则 iOS 一切到 canvas，触摸点位就全偏了。 */
function srcSize(){
  if(canvasMode && cvs && cvs.width>1) return [cvs.width, cvs.height];
  return [img.naturalWidth||16, img.naturalHeight||9];
}
function geom(){
  var r=stage.getBoundingClientRect();
  var sz=srcSize(), nw=sz[0], nh=sz[1];
  var s=Math.min(r.width/nw,r.height/nh);
  var dw=nw*s, dh=nh*s;
  return {l:r.left+(r.width-dw)/2, t:r.top+(r.height-dh)/2, w:dw, h:dh, rl:r.left, rt:r.top};
}
function mapPoint(cx,cy){
  var g=geom();
  var x=(cx-g.l)/Math.max(1,g.w), y=(cy-g.t)/Math.max(1,g.h);
  return [x<0?0:(x>1?1:x), y<0?0:(y>1?1:y)];
}
var vx=0.5, vy=0.5, known=false;
function setPtr(x,y){
  var g=geom();
  ptr.style.left=(g.l-g.rl+x*g.w)+'px';
  ptr.style.top =(g.t-g.rt+y*g.h)+'px';
  ptr.style.display='block';
}
function buzz(){ try{ if(navigator.vibrate) navigator.vibrate(18); }catch(e){} }

/* ---------- 触摸会话 ---------- */
var S=null, SC=null;
function findTouch(list,id){
  for(var i=0;i<list.length;i++) if(list[i].identifier===id) return list[i];
  return null;
}
function clamp1(v){ return v<0?0:(v>1?1:v); }
function bump(v){ return v<-3?-3:(v>3?3:v); }

function cancelSingle(){
  if(!S) return;
  if(S.long){ clearTimeout(S.long); S.long=null; }
  if(S.down){ sendOp({op:'up',x:r3(vx),y:r3(vy),button:'left'}); S.down=false; }
  S=null;
}

function startSingle(e){
  var t=e.touches[0];
  var p=mapPoint(t.clientX,t.clientY);
  if(!known){ vx=p[0]; vy=p[1]; known=true; }
  S={id:t.identifier,x0:t.clientX,y0:t.clientY,x:t.clientX,y:t.clientY,
     t0:Date.now(),moved:false,down:false,long:null};
  if(mode==='direct'){
    vx=p[0]; vy=p[1]; setPtr(vx,vy);
    sendMove(vx,vy);
    sendOp({op:'down',x:r3(vx),y:r3(vy),button:'left'});
    S.down=true;
  }else{
    setPtr(vx,vy);
  }
  /* 长按 = 右键（对上桌面习惯）。先撤左键再点右键，避免卡着拖拽。 */
  S.long=setTimeout(function(){
    if(!S||S.moved) return;
    S.long=null;
    if(S.down){ sendOp({op:'up',x:r3(vx),y:r3(vy),button:'left'}); S.down=false; }
    sendOp({op:'click',x:r3(vx),y:r3(vy),button:'right'});
    buzz();
  },620);
}

function onStart(e){
  if(e.touches.length>=2){
    e.preventDefault();
    if(!SC){ cancelSingle(); startScroll(e); }
    return;
  }
  if(e.touches.length===1){ e.preventDefault(); startSingle(e); }
}
function onMove(e){
  if(!SC && !S) return;
  e.preventDefault();
  if(SC){ doScroll(e); return; }
  var t=findTouch(e.touches,S.id); if(!t) return;
  var dx=t.clientX-S.x, dy=t.clientY-S.y;
  S.x=t.clientX; S.y=t.clientY;
  if(!S.moved && (Math.abs(S.x-S.x0)+Math.abs(S.y-S.y0))>8){
    S.moved=true;
    if(S.long){ clearTimeout(S.long); S.long=null; }
  }
  if(mode==='direct'){
    var p=mapPoint(t.clientX,t.clientY);
    vx=p[0]; vy=p[1];
  }else{
    var g=geom();
    vx=clamp1(vx+dx/Math.max(140,g.w)*2.2);
    vy=clamp1(vy+dy/Math.max(140,g.h)*2.2);
  }
  setPtr(vx,vy);
  sendMove(vx,vy);
}
function onEnd(e){
  if(SC){
    if(!e.touches.length) endScroll();
    return;
  }
  if(!S) return;
  var t=findTouch(e.changedTouches,S.id);
  if(!t) return;
  var dt=Date.now()-S.t0, moved=S.moved;
  if(S.long){ clearTimeout(S.long); S.long=null; }
  if(mode==='direct'){
    if(S.down){ sendOp({op:'up',x:r3(vx),y:r3(vy),button:'left'}); S.down=false; }
  }else if(!moved&&dt<500){
    sendOp({op:'click',x:r3(vx),y:r3(vy),button:'left'});
    buzz();
  }
  S=null;
}

function startScroll(e){
  var a=e.touches[0], b=e.touches[1];
  SC={x:(a.clientX+b.clientX)/2, y:(a.clientY+b.clientY)/2,
      acc:0, accX:0, t0:Date.now(), moved:false};
}
function doScroll(e){
  if(e.touches.length<2){ endScroll(); return; }
  var a=e.touches[0], b=e.touches[1];
  var cx=(a.clientX+b.clientX)/2, cy=(a.clientY+b.clientY)/2;
  var dy=cy-SC.y, dx=cx-SC.x;
  SC.y=cy; SC.x=cx;
  if(Math.abs(dy)+Math.abs(dx)>6) SC.moved=true;
  SC.acc+=dy; SC.accX+=dx;
  /* 40px 一格：手指下滑(dy>0) = 内容跟着下移 = 滚轮向上(正值)，和 Qt 的
     angleDelta().y()>0 同一约定，也和主控端鼠标滚轮一致。 */
  var step=Math.trunc(SC.acc/40);
  if(step){ SC.acc-=step*40; sendOp({op:'scroll',dy:bump(step),dx:0,x:r3(vx),y:r3(vy)}); }
  var sx=Math.trunc(SC.accX/40);
  if(sx){ SC.accX-=sx*40; sendOp({op:'scroll',dy:0,dx:bump(sx),x:r3(vx),y:r3(vy)}); }
}
function endScroll(){
  var s=SC; SC=null;
  if(s && !s.moved && Date.now()-s.t0<280){
    sendOp({op:'click',x:r3(vx),y:r3(vy),button:'right'});
    buzz();
  }
}

stage.addEventListener('touchstart',onStart,{passive:false});
stage.addEventListener('touchmove',onMove,{passive:false});
stage.addEventListener('touchend',onEnd,{passive:false});
stage.addEventListener('touchcancel',function(e){ cancelSingle(); SC=null; },{passive:false});

/* 桌面浏览器/调试用：鼠标也映射成同一套 op（手机上走不到这里） */
var mouseDown=false;
stage.addEventListener('mousedown',function(e){
  e.preventDefault();
  var p=mapPoint(e.clientX,e.clientY);
  vx=p[0]; vy=p[1]; known=true; setPtr(vx,vy);
  sendMove(vx,vy);
  /* ⛔ 这里刻意不写 `op:(e.button===2?'click':'down')` —— 三元表达式会让
     「网页用到的 op」无法被静态校验（判据 A4 要逐个比对服务端认的 kind）。
     显式两个分支，判据就能在打包前抓住拼错的 op 名。 */
  if(e.button===2){
    sendOp({op:'click',x:r3(vx),y:r3(vy),button:'right'});
    mouseDown=false;
  }else{
    sendOp({op:'down',x:r3(vx),y:r3(vy),button:'left'});
    mouseDown=true;
  }
});
stage.addEventListener('mousemove',function(e){
  if(!mouseDown) return;
  var p=mapPoint(e.clientX,e.clientY);
  vx=p[0]; vy=p[1]; setPtr(vx,vy); sendMove(vx,vy);
});
stage.addEventListener('mouseup',function(e){
  if(mouseDown){ sendOp({op:'up',x:r3(vx),y:r3(vy),button:'left'}); mouseDown=false; }
});
stage.addEventListener('contextmenu',function(e){ e.preventDefault(); });

/* ---------- 顶栏按钮 ---------- */
$('#q').addEventListener('click',function(){
  si=(si+1)%SCALES.length;
  scale=SCALES[si].v;
  try{ localStorage.setItem('cw_scale',String(scale)); }catch(e){}
  this.textContent=SCALES[si].t;
  reload();
});
$('#q').textContent=SCALES[si].t;

$('#mode').addEventListener('click',function(){
  mode=(mode==='pad')?'direct':'pad';
  try{ localStorage.setItem('cw_mode',mode); }catch(e){}
  this.textContent=(mode==='pad')?'触摸板':'直接触摸';
  this.classList.toggle('on',mode==='direct');
  hint.style.display='flex';
  hint.textContent=(mode==='pad')
    ? '触摸板模式：滑动移动光标，轻点=左键，双指滚动，长按=右键'
    : '直接触摸模式：点哪按哪，可拖动';
  setTimeout(function(){ hint.style.display='none'; },2600);
});
if(mode==='direct'){
  $('#mode').textContent='直接触摸';
  $('#mode').classList.add('on');
}

$('#kbd').addEventListener('click',function(){
  var p=$('#pads');
  p.classList.toggle('open');
  this.classList.toggle('on',p.classList.contains('open'));
});
$('#fs').addEventListener('click',function(){
  var d=document.documentElement;
  if(!document.fullscreenElement){
    (d.requestFullscreen||d.webkitRequestFullscreen||function(){}).call(d);
  }else{
    (document.exitFullscreen||document.webkitExitFullscreen||function(){}).call(document);
  }
});

/* 键盘：文字整段发 / 特殊键走 hotkey */
var txt=$('#txt');
$('#send').addEventListener('click',function(){
  var v=txt.value;
  if(!v) return;
  sendOp({op:'text',text:v});
  txt.value='';
});
txt.addEventListener('keydown',function(e){
  if(e.key==='Enter'){ e.preventDefault(); $('#send').click(); }
});
var ks=document.querySelectorAll('[data-k]');
for(var ki=0;ki<ks.length;ki++){
  (function(b){
    b.addEventListener('click',function(){
      sendOp({op:'hotkey',keys:b.getAttribute('data-k').split('+')});
    });
  })(ks[ki]);
}

/* ---------- 口令闸 ---------- */
var gateShown=false;
function needGate(){
  if(gateShown) return;
  gateShown=true;
  gate.style.display='flex';
  setTimeout(function(){ gtok.focus(); },120);
}
$('#gok').addEventListener('click',function(){
  var v=gtok.value.trim();
  if(!v){ gtok.focus(); return; }
  TOKEN=v;
  try{ localStorage.setItem('cw_token',v); }catch(e){}
  gate.style.display='none';
  gateShown=false;
  /* 立刻验一次：错了再弹回来 */
  post({op:'ping'}).then(function(){
    fetch('/status',{cache:'no-store'}).then(function(r){ return r.json(); })
      .then(function(st){ applyStatus(st); });
  });
});
gtok.addEventListener('keydown',function(e){
  if(e.key==='Enter'){ e.preventDefault(); $('#gok').click(); }
});

/* ---------- 启动 ---------- */
window.addEventListener('resize',function(){ layoutCanvas(); });
window.addEventListener('orientationchange',function(){
  setTimeout(function(){ layoutCanvas(); },260);
});
loadStream();
hint.textContent='正在连接画面…';
})();
</script>
</body>
</html>
"""


def render_html() -> bytes:
    """返回整页字节（UTF-8）。纯常量，不做任何服务端注入。

    ⛔ 刻意不注入任何变量：机器名/分辨率/是否要口令全部由页面自己
       GET /status 拿。少一处字符串拼接就少一处转义事故，也让这一页
       在任何被控端版本上都能用（不会因为服务端改字段而白屏）。
    """
    return PAGE.encode("utf-8")
