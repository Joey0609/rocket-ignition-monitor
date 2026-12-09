'use strict';
const $ = id => document.getElementById(id);
let running=false, busy=false, authed=false, channels=[], currentSources=[], maxSources=10, windowInfo=null, clockOffset=0, editingIndex=null, selection=null, dragStart=null, roiImageUrl=null, linkHost='127.0.0.1', linkPort=5000, previewBase='http://120.79.3.2:5000';
const states={IDLE:'待机',WARMUP:'建立背景',ARMED:'持续监测',VERIFYING:'疑似点火',CONFIRMED:'点火已确认',REVIEW:'点火已确认',PAUSED:'画面复核',COOLDOWN:'纠错冷却',STOPPED:'已停止',DETECTION_OFF:'识别已停止'};
async function api(path,options={}){const response=await fetch('/api/'+path,{...options,headers:{'Content-Type':'application/json',...(options.headers||{})}});const data=await response.json();if(!response.ok){const err=Error(data.detail||'请求失败');err.status=response.status;throw err}return data}
function setAuth(ok){authed=ok;$('login-view').hidden=ok;$('dashboard').hidden=!ok;if(!ok)$('login-password').focus()}
$('login-form').onsubmit=async e=>{
  e.preventDefault();$('login-error').textContent='';
  const password=$('login-password').value;
  try{
    await api('login',{method:'POST',body:JSON.stringify({password})});
    $('login-password').value='';
    setAuth(true);
    await refresh();
  }catch(err){$('login-error').textContent=err.message}
};
$('logout-btn').onclick=async()=>{try{await api('logout',{method:'POST'})}catch{}setAuth(false)};
function clockNow(){return Date.now()/1000-clockOffset}
function remain(seconds){const t=Math.max(0,Math.ceil(seconds||0));const h=Math.floor(t/3600),m=Math.floor(t/60)%60,s=t%60;return [h,m,s].map(v=>String(v).padStart(2,'0')).join(':')}
function renderWindow(){
  const el=$('detect-state');if(!el)return;
  el.className='detect-state';
  if(!windowInfo)return;
  if(windowInfo.state==='invalid'){el.textContent=windowInfo.error||'识别时间范围无效';el.classList.add('ended');return}
  if(!windowInfo.enabled){el.textContent='正在监测';el.classList.add('active');return}
  const now=clockNow();
  if(windowInfo.state==='waiting'){el.textContent='距开始 '+remain(windowInfo.start_ts-now);el.classList.add('waiting')}
  else if(windowInfo.state==='active'){el.textContent='正在监测'+(windowInfo.end_ts?' · 剩 '+remain(windowInfo.end_ts-now):'');el.classList.add('active')}
  else {el.textContent='监测结束';el.classList.add('ended')}
}
function windowActive(){return windowInfo&&(!windowInfo.enabled||windowInfo.state==='active')}
function openDetect(){
  const w=windowInfo||{};
  $('detect-enabled').checked=!!w.enabled;
  $('detect-start').value=w.start_at||'';
  $('detect-end').value=w.end_at||'';
  $('detect-error').textContent='';
  $('detect-dialog').showModal();
}
$('detect-config-open').onclick=openDetect;
$('detect-close').onclick=()=>$('detect-dialog').close();
$('detect-cancel').onclick=()=>$('detect-dialog').close();
$('detect-dialog').onclick=e=>{if(e.target===$('detect-dialog'))$('detect-dialog').close()};
function updateSourceRowControls(){
  const rows=$('sources-list').querySelectorAll('.source-row');
  rows.forEach((row,i)=>{
    row.querySelector('.source-index').textContent=String(i+1);
    row.querySelector('.source-remove').disabled=rows.length<=1;
  });
  $('add-source-btn').disabled=rows.length>=maxSources;
}
function appendSourceRow(name='',url=''){
  const rows=$('sources-list').querySelectorAll('.source-row');
  if(rows.length>=maxSources)return;
  const row=document.createElement('div');
  row.className='source-row';
  row.innerHTML='<span class="source-index"></span><input class="source-name" type="text" maxlength="40" placeholder="拉流名称" required><input class="source-url" type="text" maxlength="512" placeholder="rtmp://... 或 rtsp://..." required><button type="button" class="secondary source-remove">删除</button>';
  row.querySelector('.source-name').value=name||('拉流'+(rows.length+1));
  row.querySelector('.source-url').value=url||'';
  row.querySelector('.source-remove').onclick=()=>{if($('sources-list').querySelectorAll('.source-row').length>1){row.remove();updateSourceRowControls()}};
  $('sources-list').appendChild(row);
  updateSourceRowControls();
}
async function openSources(){
  $('sources-error').textContent='';
  let list=currentSources;
  try{
    const res=await api('multi/sources');
    if(Array.isArray(res.sources)&&res.sources.length)list=res.sources;
    if(res.max_sources)maxSources=res.max_sources;
  }catch{}
  $('sources-list').replaceChildren();
  (list.length?list:[{name:'拉流1',url:''}]).forEach(s=>appendSourceRow(s.name,s.url));
  $('sources-dialog').showModal();
}
$('sources-config-open').onclick=openSources;
$('sources-close').onclick=()=>$('sources-dialog').close();
$('sources-cancel').onclick=()=>$('sources-dialog').close();
$('sources-dialog').onclick=e=>{if(e.target===$('sources-dialog'))$('sources-dialog').close()};
$('add-source-btn').onclick=()=>appendSourceRow();
$('sources-form').onsubmit=async e=>{
  e.preventDefault();$('sources-error').textContent='';
  const rows=[...$('sources-list').querySelectorAll('.source-row')];
  const sources=rows.map(r=>({name:r.querySelector('.source-name').value.trim(),url:r.querySelector('.source-url').value.trim()}));
  if(!sources.length||sources.length>maxSources){$('sources-error').textContent='拉流服务器数量须在 1 到 '+maxSources+' 个之间';return}
  if(sources.some(s=>!s.name||!s.url)){$('sources-error').textContent='请填写每路的名称和拉流地址';return}
  const btn=$('sources-save');btn.disabled=true;
  try{
    await api('multi/sources',{method:'PUT',body:JSON.stringify({sources})});
    $('sources-dialog').close();
    await refresh();
  }catch(err){$('sources-error').textContent=err.message}finally{btn.disabled=false}
};
$('detect-form').onsubmit=async e=>{
  e.preventDefault();$('detect-error').textContent='';
  const enabled=$('detect-enabled').checked,start=$('detect-start').value,end=$('detect-end').value;
  if(enabled&&(!start||!end)){$('detect-error').textContent='请选择开始与结束时间';return}
  if(enabled&&new Date(end)<=new Date(start)){$('detect-error').textContent='结束时间必须晚于开始时间';return}
  try{
    await api('multi/detect-window',{method:'PUT',body:JSON.stringify({enabled,start,end})});
    $('detect-dialog').close();await refresh();
  }catch(err){$('detect-error').textContent=err.message}
};
function openLinkDialog(focusField){$('link-host').value='127.0.0.1';$('link-port').value=String(linkPort);$('link-error').textContent='';$('link-dialog').showModal();if(focusField)$(focusField).focus()}
$('link-open').onclick=()=>openLinkDialog('username');$('link-config-open').onclick=()=>openLinkDialog('link-port');$('close-dialog').onclick=()=>$('link-dialog').close();$('link-dialog').onclick=e=>{if(e.target===$('link-dialog'))$('link-dialog').close()};
$('save-link-config').onclick=async()=>{$('link-error').textContent='';const port=Number($('link-port').value);try{await api('multi/link-config',{method:'PUT',body:JSON.stringify({host:'127.0.0.1',port})});$('link-dialog').close();await refresh()}catch(err){$('link-error').textContent=err.message}};
$('link-form').onsubmit=async e=>{e.preventDefault();$('link-error').textContent='';const port=Number($('link-port').value),username=$('username').value.trim(),password=$('password').value;if(!username||!password){$('link-error').textContent='请输入管理员账号和密码';return}try{if(port!==linkPort)await api('multi/link-config',{method:'PUT',body:JSON.stringify({host:'127.0.0.1',port})});await api('multi/login',{method:'POST',body:JSON.stringify({username,password})});$('password').value='';$('link-dialog').close();await refresh()}catch(err){$('link-error').textContent=err.message}};
$('reset-ignition').onclick=async()=>{if(busy)return;busy=true;$('reset-ignition').disabled=true;try{await api('multi/reset',{method:'POST'});await refresh()}catch(e){$('control-error').textContent=e.message}finally{busy=false;$('reset-ignition').disabled=!running}};
function card(index){const div=document.createElement('article');div.className='channel panel';div.innerHTML='<div class="channel-top"><span class="signal-dot" role="img" aria-label="未监测" title="未监测"></span><strong></strong><span class="badge"></span><span class="metric"></span><button class="channel-toggle" type="button">暂停该路</button><button class="record-toggle" type="button">开始录制</button><button class="roi-open" type="button">标定 ROI</button></div><div class="screen"><span>等待信号</span><img alt="" hidden draggable="false"><div class="roi" hidden><span>ROI</span></div></div>';div.querySelector('img').ondragstart=e=>e.preventDefault();div.querySelector('.roi-open').onclick=()=>openROI(index);div.querySelector('.channel-toggle').onclick=()=>toggleChannel(index,div);div.querySelector('.record-toggle').onclick=()=>toggleRecording(index,div);return div}
async function toggleRecording(index,card){
  const button=card.querySelector('.record-toggle');if(button.dataset.busy)return;
  button.dataset.busy='1';button.disabled=true;$('control-error').textContent='';
  try{await api('multi/recording/'+index,{method:'PUT',body:JSON.stringify({enabled:channels[index]?.recording?.state!=='recording'})});await refresh()}
  catch(e){$('control-error').textContent=e.message}finally{delete button.dataset.busy;await refresh()}
}
async function toggleChannel(index,card){
  if(!windowActive())return;
  const button=card.querySelector('.channel-toggle');if(button.dataset.busy)return;
  button.dataset.busy='1';button.disabled=true;$('control-error').textContent='';
  const c=channels[index], active=c&&c.detection_enabled!==false;
  try{await api('multi/channel/'+index,{method:'PUT',body:JSON.stringify({enabled:!active})});await refresh()}
  catch(e){$('control-error').textContent=e.message}finally{delete button.dataset.busy;button.disabled=false}
}
async function refresh(){try{
  const data=await api('multi/status');
  if(!authed)setAuth(true);
  $('connection').textContent=data.scheduler_error?'● 画面接入失败：'+data.scheduler_error:'● 服务已连接';
  $('ignition').textContent=data.triggered?'点火已确认':'等待点火';
  $('ignition').parentElement.classList.toggle('fired',data.triggered);
  $('trigger-source').textContent=data.triggered?'触发画面：'+data.trigger_source:'';
  $('trigger-source').hidden=!data.triggered;
  $('link-status').textContent=data.link_status;
  if(data.link_host)linkHost=data.link_host;
  if(data.link_port)linkPort=data.link_port;
  if(data.preview_base&&data.preview_base!==previewBase){previewBase=data.preview_base;$('countdown-window').href=previewBase+'/';$('countdown-frame').src=previewBase+'/'}
  windowInfo=data.window||null;
  if(windowInfo)clockOffset=Date.now()/1000-windowInfo.now;
  renderWindow();
  channels=data.channels;
  if(Array.isArray(data.sources))currentSources=data.sources;
  if(data.max_sources)maxSources=data.max_sources;
  running=!!data.running||data.channels.length>0;
  $('reset-ignition').disabled=!running||busy;
  const root=$('channels');
  const cardCount=data.channels.length||6;
  if(root.children.length!==cardCount){root.replaceChildren();for(let i=0;i<cardCount;i++)root.appendChild(card(i))}
  Array.from(root.children).forEach((el,i)=>{
    const c=data.channels[i];
    el.querySelector('strong').textContent=c?.name||(['拉流一','拉流二','拉流三','拉流四','拉流五','总拉流'][i]||'画面');
    const img=el.querySelector('img'),placeholder=el.querySelector('.screen > span'),roi=el.querySelector('.roi');
    const live=c?.phase==='running'&&c.frames>0;
    const channelButton=el.querySelector('.channel-toggle');
    const active=c&&c.detection_enabled!==false;
    channelButton.textContent=active?'暂停该路':'恢复该路';
    channelButton.disabled=!!channelButton.dataset.busy||!windowActive()||!live;
    const dot=el.querySelector('.signal-dot');
    const connecting=c&&['connecting','reconnecting'].includes(c.phase);
    const signal=live?'画面正常':connecting?'连接中':c?.phase==='error'?'连接异常':'无画面';
    dot.className='signal-dot '+(live?'good':connecting?'pending':'offline');
    dot.title=signal;dot.setAttribute('aria-label',signal);
    el.querySelector('.roi-open').disabled=!live;
    img.hidden=!live;placeholder.hidden=live;
    placeholder.textContent=c?.error||(connecting?'信号连接中':'等待信号');
    img.dataset.live=live?'1':'0';
    if(live&&c?.fps)el.querySelector('.metric').textContent=c.fps.toFixed(1)+' FPS · '+Number(c.score||0).toFixed(4);
    else el.querySelector('.metric').textContent='';
    const recording=c?.recording,recordButton=el.querySelector('.record-toggle');
    const isRecording=recording?.state==='recording';
    recordButton.textContent=isRecording?'停止录制':'开始录制';
    recordButton.classList.toggle('recording',isRecording);
    recordButton.disabled=!!recordButton.dataset.busy||(!live&&!isRecording);
    recordButton.title=recording?.error||recording?.filename||'';
    el.querySelector('.badge').textContent=recording?.error||states[c?.state]||c?.state||'';
    const region=active?c?.active_roi:null;
    roi.hidden=!region;
    if(region)Object.assign(roi.style,{left:region[0]*100+'%',top:region[1]*100+'%',width:(region[2]-region[0])*100+'%',height:(region[3]-region[1])*100+'%'});
  });
}catch(e){if(e.status===401){setAuth(false);return}$('connection').textContent='● 服务连接中断'}}
const roiFields=['roi-x1','roi-y1','roi-x2','roi-y2'];
function drawSelection(){
  const box=$('roi-selection');box.hidden=!selection;
  if(!selection)return;
  const [x1,y1,x2,y2]=selection;
  Object.assign(box.style,{left:(x1*100)+'%',top:(y1*100)+'%',width:((x2-x1)*100)+'%',height:((y2-y1)*100)+'%'});
  roiFields.forEach((id,i)=>$(id).value=selection[i].toFixed(3));
}
async function openROI(index){
  editingIndex=index;$('roi-error').textContent='';$('roi-title').textContent=(channels[index]?.name||'画面')+' · 标定 ROI';
  try {
    const response=await fetch('/api/multi/frame/'+index,{cache:'no-store'});
    if(response.status!==200)throw Error('当前画面不可用');
    if(roiImageUrl)URL.revokeObjectURL(roiImageUrl);
    roiImageUrl=URL.createObjectURL(await response.blob());$('roi-image').src=roiImageUrl;
    selection=channels[index]?.active_roi?.slice()||null;drawSelection();$('roi-dialog').showModal();
  }catch(e){$('control-error').textContent=e.message}
}
function closeROI(){$('roi-dialog').close();if(roiImageUrl){URL.revokeObjectURL(roiImageUrl);roiImageUrl=null}}
$('roi-close').onclick=closeROI;$('roi-cancel').onclick=closeROI;
$('roi-dialog').onclick=e=>{if(e.target===$('roi-dialog'))closeROI()};
$('roi-dialog').addEventListener('close',()=>{if(roiImageUrl){URL.revokeObjectURL(roiImageUrl);roiImageUrl=null}});
function point(e){const r=$('roi-editor').getBoundingClientRect();return [Math.max(0,Math.min(1,(e.clientX-r.left)/r.width)),Math.max(0,Math.min(1,(e.clientY-r.top)/r.height))]}
$('roi-image').ondragstart=e=>e.preventDefault();
$('roi-editor').onpointerdown=e=>{e.preventDefault();dragStart=point(e);e.currentTarget.setPointerCapture(e.pointerId);selection=[...dragStart,...dragStart];drawSelection()};
$('roi-editor').onpointermove=e=>{if(!dragStart)return;const p=point(e);selection=[Math.min(p[0],dragStart[0]),Math.min(p[1],dragStart[1]),Math.max(p[0],dragStart[0]),Math.max(p[1],dragStart[1])];drawSelection()};
$('roi-editor').onpointerup=()=>{dragStart=null};$('roi-editor').onpointercancel=()=>{dragStart=null};
roiFields.forEach(id=>$(id).onchange=()=>{const values=roiFields.map(key=>Number($(key).value));if(values.every(Number.isFinite)){selection=values;drawSelection()}});
$('roi-save').onclick=async()=>{const values=roiFields.map(id=>Number($(id).value));const [x1,y1,x2,y2]=values;if(!values.every(Number.isFinite)||x1<0||y1<0||x2>1||y2>1||x1>=x2||y1>=y2||(x2-x1)*(y2-y1)>=.98){$('roi-error').textContent='请选择有效的检测区域';return}const button=$('roi-save');button.disabled=true;try{await api('multi/roi/'+editingIndex,{method:'PUT',body:JSON.stringify({roi:values})});closeROI();await refresh()}catch(e){$('roi-error').textContent=e.message}finally{button.disabled=false}};
async function updateFrames(){
  if(!authed)return;
  await Promise.all([...document.querySelectorAll('.channel img')].map(async(img,index)=>{
    if(img.dataset.live!=='1'||img.dataset.loading)return;
    img.dataset.loading='1';
    try {
      const response=await fetch('/api/multi/frame/'+index,{cache:'no-store'});
      if(response.status!==200||img.dataset.live!=='1')return;
      const blob=await response.blob();
      if(img.dataset.live!=='1')return;
      const url=URL.createObjectURL(blob),old=img.dataset.objectUrl;
      img.src=url;img.dataset.objectUrl=url;
      if(old) URL.revokeObjectURL(old);
    }catch{}finally{delete img.dataset.loading}
  }));
}
new ResizeObserver(entries=>{document.documentElement.style.setProperty('--video-height',entries[0].contentRect.height+'px')}).observe(document.querySelector('.video-area'));
refresh();setInterval(()=>{if(authed)refresh()},1000);setInterval(updateFrames,200);setInterval(renderWindow,250);
