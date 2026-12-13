(() => {
 'use strict';
 const IDLE = 5 * 60 * 1000;
 let state = null, lastInput = 0, lastRenew = 0, context = null, inCall = false;
 let authLost=false,epoch=0;
 let checking = false, rerun = false, stopped = false, reauth = null, dialog = null, notice = null;
 const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('prosto5-auth') : null;
 const isBoard = location.pathname.startsWith('/board/room/');
 const privatePage = isBoard || /\/(account|admin|finance|reports|materials)[^/]*\.html$/.test(location.pathname);
 let writes=Promise.resolve();
 const withLock=task=>{
  if(navigator.locks?.request)return navigator.locks.request('prosto5-session-write',task);
  const next=writes.then(task,task);writes=next.catch(()=>{});return next;
 };
 const api = async (path, body) => {
  const execute = () => fetch('/api/auth/' + path, {cache:'no-store', credentials:'same-origin',
   signal:AbortSignal.timeout(10000), ...(body === undefined ? {} : {method:'POST',
    headers:{'Content-Type':'application/json','X-Requested-With':'KrugPi'},body:JSON.stringify(body)})});
  const response=await (body===undefined ? execute() : withLock(execute));
  let data; try {data = await response.json();} catch {throw Error('Сервер временно недоступен. Повторите попытку.');}
  if (!response.ok) {const error = Error(typeof data.detail === 'string' ? data.detail : 'Не удалось проверить вход.');
   error.status=response.status;error.reason=response.headers.get('X-Session-Reason');throw error;}
  return data;
 };
 function showNotice(message, action) {
  if (!notice) {
   notice=document.createElement('aside');notice.setAttribute('role','status');
   notice.style.cssText='position:fixed;bottom:80px;left:12px;right:12px;z-index:2000;padding:12px;background:#fff8df;border:1px solid #d6c0f8;border-radius:12px;color:#321653;font:14px sans-serif';
   document.body.append(notice);
  }
  notice.replaceChildren(document.createTextNode(message+' '));
  if(action){const button=document.createElement('button');button.type='button';button.textContent='Подтвердить вход';button.onclick=()=>void authenticate().catch(()=>{});notice.append(button);}
  notice.hidden=false;
 }
 function hideNotice(){if(notice)notice.hidden=true;}
 function authenticate() {
  if (reauth) return reauth;
  reauth = new Promise((resolve,reject) => {
   dialog=document.createElement('dialog');dialog.setAttribute('aria-labelledby','session-login-title');
   dialog.style.cssText='width:min(420px,calc(100vw - 32px));box-sizing:border-box;padding:20px;border:1px solid #d6c0f8;border-radius:14px;color:#321653;background:white';
   dialog.innerHTML='<form><h2 id="session-login-title">Подтвердите вход</h2><p>Доска остаётся открытой. Войдите в тот же аккаунт, чтобы продолжить.</p><label>Логин<input name="username" autocomplete="username" required maxlength="254"></label><label>Пароль<input name="password" type="password" autocomplete="current-password" required maxlength="128"></label><p role="status" aria-live="polite"></p><button type="submit">Продолжить</button><button type="button" data-cancel>Позже</button></form>';
   const form=dialog.querySelector('form'), feedback=form.querySelector('[role=status]');
   for(const input of form.querySelectorAll('input'))input.style.cssText='display:block;width:100%;box-sizing:border-box;margin:6px 0 12px;padding:10px';
   form.elements.username.value=state?.username || '';
   const finish=()=>{dialog?.close();dialog?.remove();dialog=null;reauth=null;};
   const cancel=()=>{finish();reject(Error('Подтверждение входа отложено.'));};
   form.querySelector('[data-cancel]').onclick=cancel;
   dialog.oncancel=event=>{event.preventDefault();cancel();};
   if(isBoard){const backup=document.createElement('button');backup.type='button';backup.textContent='Скачать копию доски';backup.onclick=()=>window.dispatchEvent(new Event('session-backup'));form.append(backup);}
   form.onsubmit=async event=>{
    event.preventDefault();const button=form.querySelector('[type=submit]');button.disabled=true;feedback.textContent='Проверяем…';
    try {
     const credentials={username:form.elements.username.value,password:form.elements.password.value};
     await api(state ? 'session/reauthenticate' : 'login', state ? {...credentials,expected_user_id:state.user_id} : credentials);
     epoch++;form.elements.password.value='';state=await api('session');lastInput=Date.now();lastRenew=Date.now();stopped=false;authLost=false;
     finish();hideNotice();window.dispatchEvent(new Event('session-restored'));channel?.postMessage({type:'restored'});resolve(state);
    } catch(error){feedback.textContent=error.message;}finally{button.disabled=false;}
   };
   document.body.append(dialog);dialog.showModal();
  });
  return reauth;
 }
 function expired(error){
  authLost=true;
  showNotice(error.reason==='absolute_expired'?'Срок входа закончился. Подтвердите вход для продолжения.':'Необходимо подтвердить вход. Записи на доске остаются открытыми.',true);
  window.dispatchEvent(new CustomEvent('session-expired',{detail:{reason:error.reason}}));
 }
 async function check(force=false) {
  if(stopped)return;
  if(checking){rerun=rerun||force;return;}
  if(!force && document.hidden)return;
  checking=true;
  const expected=state?.user_id, generation=epoch;
  try {
   let next;
   if(state && Date.now()-lastRenew>=IDLE && !document.hidden && (Date.now()-lastInput<IDLE || (inCall && context))) {
    next=await api('session/activity',{expected_user_id:expected,active:Date.now()-lastInput<IDLE,lesson_id:context?.lessonId || null,in_call:inCall});lastRenew=Date.now();
   }else next=await api('session');
   if(generation!==epoch)return;
   if(expected && next.user_id!==expected){expired({reason:'account_changed'});return;}
   state=next;
   if(authLost){authLost=false;window.dispatchEvent(new Event('session-restored'));}
   hideNotice();
   if(state.absolute_expires_at-state.server_time<900)showNotice('Срок входа скоро закончится. Лучше подтвердить вход до занятия.',true);
  }catch(error){
   if(generation!==epoch)return;
   if(error.status===401){if(state || isBoard)expired(error);}
   else if(privatePage || state)showNotice('Нет связи с сервером. Вход не сброшен; проверим снова после восстановления соединения.',false);
  }finally{checking=false;if(rerun){rerun=false;void check(true);}}
 }
 async function ensureLesson(lessonId){
  stopped=false;
  try {state=await api('session/activity',{expected_user_id:state?.user_id,active:true,lesson_id:lessonId,prepare:true});lastRenew=Date.now();return state;}
  catch(error){
   if(error.status!==401 && error.reason!=='reauth_required')throw error;
   // Fetch the account name if the session still exists (absolute deadline is only approaching).
   if(!state){try{state=await api('session');}catch{}}
   await authenticate();
   state=await api('session/activity',{expected_user_id:state?.user_id,active:true,lesson_id:lessonId,prepare:true});lastRenew=Date.now();return state;
  }
 }
 window.Prosto5Session={withLock,signedIn:()=>{epoch++;state=null;stopped=false;void check(true);channel?.postMessage({type:'restored'});},check:()=>{stopped=false;return check(true);},ensureLesson,authenticate,stop:()=>{epoch++;stopped=true;channel?.postMessage({type:'logout'});}};
 for(const event of ['pointerdown','pointermove','keydown','touchstart','wheel'])document.addEventListener(event,event=>{if(event.isTrusted)lastInput=Date.now();},{passive:true,capture:true});
 window.addEventListener('board-session-context',event=>{const first=context?.lessonId!==event.detail?.lessonId;context=event.detail;if(first && context?.lessonId)void ensureLesson(context.lessonId).catch(error=>{if(error.status!==401)showNotice(error.message,true);});else void check(true);});
 window.addEventListener('board-call-state',event=>{inCall=event.detail===true;});
 window.addEventListener('session-auth-required',()=>void check(true));
 for(const event of ['focus','online','pageshow'])window.addEventListener(event,()=>void check(true));
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)void check(true);});
 if(channel)channel.onmessage=event=>{if(event.data?.type==='restored'){stopped=false;void check(true);}else if(event.data?.type==='logout'){stopped=true;showNotice('Вход завершён в другой вкладке.',true);window.dispatchEvent(new Event('session-expired'));}};
 setInterval(()=>void check(),60000);
 void check(true);
})();
