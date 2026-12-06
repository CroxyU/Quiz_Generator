(function(){
'use strict';

// Страница отдаётся самим бэкендом, поэтому по умолчанию API на том же адресе.
// Для открытия index.html как файла (file://) или с другого порта можно задать адрес вручную:
// localStorage.setItem('shalfey-api', 'http://localhost:8000')
const API_BASE = localStorage.getItem('shalfey-api') || (location.protocol === 'file:' ? 'http://localhost:8000' : '');
const TOKEN_KEY = 'shalfey-token';
let TOKEN = '';
try{ TOKEN = localStorage.getItem(TOKEN_KEY) || ''; }catch(e){}

async function api(method, path, body, isForm, signal){
  const headers = {};
  if(TOKEN) headers['Authorization'] = 'Bearer ' + TOKEN;
  let payload;
  if(isForm){ payload = body; }
  else if(body !== undefined){
    headers['Content-Type'] = 'application/json';
    payload = JSON.stringify(body);
  }
  let res;
  try{ res = await fetch(API_BASE + path, { method, headers, body: payload, signal }); }
  catch(e){
    if(e.name === 'AbortError') throw e;
    throw offlineError();
  }
  // Service worker отвечает так, когда сети нет, а в кэше нужных данных тоже нет.
  if(res.headers.get('X-Offline')) throw offlineError();
  if(res.status === 401 && TOKEN){ logout(false); throw new Error('Сессия истекла — войдите снова'); }
  if(!res.ok){
    let detail = 'Ошибка сервера (' + res.status + ')';
    try{ const d = await res.json(); if(typeof d.detail === 'string') detail = d.detail; }catch(e){}
    throw new Error(detail);
  }
  return res.json();
}
function offlineError(){
  return Object.assign(new Error('Сервер недоступен. Проверьте соединение и попробуйте ещё раз.'), {offline:true});
}

// Потоковый ответ (NDJSON): события хода работы приходят построчно, последним — result или error.
// Возвращает событие result; null — если браузер/прокси не поддерживает потоки (тогда нужен обычный запрос).
async function apiStream(path, body, signal, onEvent){
  const headers = {'Content-Type': 'application/json'};
  if(TOKEN) headers['Authorization'] = 'Bearer ' + TOKEN;
  let res;
  try{ res = await fetch(API_BASE + path, { method:'POST', headers, body: JSON.stringify(body), signal }); }
  catch(e){ if(e.name === 'AbortError') throw e; throw offlineError(); }
  if(res.status === 401 && TOKEN){ logout(false); throw new Error('Сессия истекла — войдите снова'); }
  if(!res.ok){
    let detail = 'Ошибка сервера (' + res.status + ')';
    try{ const d = await res.json(); if(typeof d.detail === 'string') detail = d.detail; }catch(e){}
    throw new Error(detail);
  }
  if(!res.body || !res.body.getReader) return null;
  const reader = res.body.getReader(), decoder = new TextDecoder();
  let buffer = '', result = null;
  for(;;){
    let chunk;
    try{ chunk = await reader.read(); }
    catch(e){ if(e.name === 'AbortError') throw e; throw offlineError(); }
    if(chunk.done) break;
    buffer += decoder.decode(chunk.value, {stream:true});
    let nl;
    while((nl = buffer.indexOf('\n')) >= 0){
      const line = buffer.slice(0, nl).trim(); buffer = buffer.slice(nl + 1);
      if(!line) continue;
      let event; try{ event = JSON.parse(line); }catch(e){ continue; }
      if(event.event === 'result') result = event;
      else if(event.event === 'error') throw new Error(typeof event.detail === 'string' ? event.detail : 'Ошибка генерации');
      else if(onEvent) onEvent(event);
    }
  }
  if(!result) throw new Error('Соединение прервано до получения результата. Попробуйте ещё раз.');
  return result;
}

// ---------- офлайн: очередь занятий, индикатор сети, service worker ----------
const PENDING_KEY = 'shalfey-pending-sessions';
const loadPending = () => { try{ return JSON.parse(localStorage.getItem(PENDING_KEY) || '[]'); }catch(e){ return []; } };
function savePending(list){
  try{ localStorage.setItem(PENDING_KEY, JSON.stringify(list.slice(-200))); }catch(e){}
  updateNetBanner();
}
function uuid(){
  const id = (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2);
  return id.replace(/[^A-Za-z0-9_-]/g, '').slice(0, 40);
}
function updateNetBanner(){
  const el = document.getElementById('netBanner'); if(!el) return;
  const waiting = loadPending().filter(i => ME && i.u === ME.id).length;
  const offline = navigator.onLine === false;
  if(!offline && !waiting){ el.hidden = true; return; }
  el.hidden = false;
  el.textContent = (offline ? 'Нет соединения — доступны ранее открытые колоды. ' : '')
    + (waiting ? `Занятий ждёт отправки: ${waiting}.` : '');
}
let syncing = false;
async function syncPending(){
  if(!ME || syncing) return;
  const list = loadPending();
  if(!list.some(i => i.u === ME.id)) return;
  syncing = true;
  const keep = []; let sent = 0, stopped = false;
  for(const item of list){
    if(stopped || item.u !== ME.id){ keep.push(item); continue; }
    try{ await api('POST', item.x ? '/api/sessions/example' : '/api/sessions', item.p); sent++; }
    catch(e){
      if(e.offline){ stopped = true; keep.push(item); }
      // иная ошибка (например, колоду удалили) повторять бессмысленно — занятие отбрасываем
    }
  }
  syncing = false;
  savePending(keep);
  if(sent){ toast(`Отправлено занятий: ${sent}`); await loadSets(); }
}
window.addEventListener('online', () => { updateNetBanner(); syncPending(); });
window.addEventListener('offline', updateNetBanner);

function clearApiCache(){
  // Данные пользователя в кэше service worker не должны пережить выход из аккаунта.
  try{ if(navigator.serviceWorker && navigator.serviceWorker.controller) navigator.serviceWorker.controller.postMessage({type:'clear-api-cache'}); }catch(e){}
}
let installPrompt = null;
window.addEventListener('beforeinstallprompt', e => { e.preventDefault(); installPrompt = e; });
if('serviceWorker' in navigator && (location.protocol === 'https:' || ['localhost','127.0.0.1'].includes(location.hostname))){
  window.addEventListener('load', () => { navigator.serviceWorker.register('/sw.js').catch(() => {}); });
}

let ME = null;
let SERVER_SETS = [];
let SSTATS = {};          
let AUTH_MODE = 'login';


const TYPES = ['def','choice','stmt','tf'];
// yn — вид «Да/нет» больше не создаётся; описание оставлено, чтобы старые карточки продолжали открываться.
const TYPE_LABEL = {def:'Определение',choice:'Выбор ответа',stmt:'Верное утверждение',tf:'Верно или неверно',yn:'Да или нет'};
const TYPE_HINT = {
  def:'«Момент силы — это…» Вспомните и переверните карточку',
  choice:'Вопрос и четыре варианта, правильный один',
  stmt:'Четыре утверждения, верно только одно',
  tf:'Утверждение из конспекта: верно оно или нет'
};

/* ---------- встроенные колоды-примеры (локальные) ---------- */
const PHYSICS = [
  {id:'p1',type:'def',q:'Момент силы — это…',a:'Физическая величина, равная произведению модуля силы на её плечо: M = F · d. Единица в СИ — ньютон-метр (Н·м).'},
  {id:'p4',type:'def',q:'Момент инерции — это…',a:'Мера инертности тела при вращении вокруг оси. Для материальной точки I = m · r², единица — кг·м².'},
  {id:'p8',type:'def',q:'Момент импульса — это…',a:'Величина L = I · ω, характеризующая вращение тела. Сохраняется, если суммарный момент внешних сил равен нулю.'},
  {id:'p10',type:'def',q:'Угловая скорость — это…',a:'Величина ω = Δφ / Δt: на какой угол поворачивается тело за единицу времени. Единица — рад/с.'},
  {id:'p11',type:'def',q:'Угловое ускорение — это…',a:'Величина ε = Δω / Δt: как быстро меняется угловая скорость. Единица — рад/с².'},
  {id:'p2',type:'choice',q:'Плечо силы — это…',options:['Кратчайшее расстояние от оси вращения до линии действия силы','Расстояние от оси вращения до точки приложения силы','Длина рычага целиком','Расстояние между двумя приложенными силами'],correct:0,why:'Плечо измеряют по перпендикуляру, опущенному из оси вращения на линию действия силы.'},
  {id:'p5',type:'choice',q:'В каких единицах СИ измеряется момент силы?',options:['Н·м','кг·м²','Н/м','Дж/с'],correct:0,why:'M = F · d: сила в ньютонах умножается на плечо в метрах.'},
  {id:'p7',type:'choice',q:'Как записывается основное уравнение динамики вращательного движения?',options:['M = I · ε','F = m · a','p = m · v','M = F · v'],correct:0,why:'Это аналог второго закона Ньютона: момент силы равен моменту инерции, умноженному на угловое ускорение ε.'},
  {id:'p12',type:'choice',q:'Как связаны линейная и угловая скорости точки на расстоянии r от оси?',options:['v = ω · r','v = ω / r','v = ω · r²','v = r / ω'],correct:0,why:'Чем дальше точка от оси, тем больший путь она проходит за тот же поворот.'},
  {id:'p18',type:'stmt',q:'Выберите верное утверждение о моменте силы',options:['Момент силы равен нулю, если линия действия силы проходит через ось','Момент силы измеряется в джоулях','Момент силы не зависит от плеча','Момент силы не может быть отрицательным'],correct:0,why:'У такой силы плечо равно нулю, поэтому она не вращает тело.'},
  {id:'p19',type:'stmt',q:'Выберите верное утверждение о моменте инерции',options:['Он зависит от положения оси вращения','Он одинаков у всех тел одной массы','Он измеряется в Н·м','Он равен нулю у неподвижного тела'],correct:0,why:'Момент инерции определяется тем, как масса распределена относительно выбранной оси.'},
  {id:'p20',type:'stmt',q:'Выберите верное утверждение о равновесии рычага',options:['Рычаг в равновесии, если моменты сил по и против часовой стрелки равны','Рычаг в равновесии, только если силы с обеих сторон равны','Длина плеч не влияет на равновесие','Чем длиннее плечо, тем большая сила нужна для равновесия'],correct:0,why:'Это правило моментов: F₁ · d₁ = F₂ · d₂.'},
  {id:'p21',type:'stmt',q:'Выберите верное утверждение о моменте импульса',options:['Он равен произведению момента инерции на угловую скорость','Он сохраняется даже при действии внешних моментов','Он измеряется в рад/с','Он не зависит от скорости вращения'],correct:0,why:'L = I · ω, и сохраняется он только при нулевом суммарном моменте внешних сил.'},
  {id:'p3',type:'tf',q:'Если линия действия силы проходит через ось вращения, момент этой силы равен нулю.',truth:true,why:'Плечо такой силы равно нулю, значит и M = F · d = 0.'},
  {id:'p6',type:'tf',q:'Тело на оси находится в равновесии, если сумма моментов всех сил относительно этой оси равна нулю.',truth:true,why:'Это правило моментов: моменты, вращающие по часовой стрелке и против неё, компенсируют друг друга.'},
  {id:'p9',type:'tf',q:'Момент инерции тела не зависит от того, где проходит ось вращения.',truth:false,why:'Зависит: чем дальше масса от оси, тем больше момент инерции. Для параллельных осей это описывает теорема Штейнера.'},
  {id:'p13',type:'tf',q:'Момент импульса замкнутой системы сохраняется.',truth:true,why:'Если суммарный момент внешних сил равен нулю, момент импульса системы не меняется.'},
  {id:'p14',type:'tf',q:'Вращающее действие силы можно усилить, не меняя её величину, — достаточно увеличить плечо.',truth:true,why:'Например, гаечный ключ подлиннее: плечо больше, а M = F · d.'},
  {id:'p15',type:'tf',q:'Если ту же силу приложить ближе к оси, момент силы уменьшится.',truth:true,why:'Плечо станет короче, а M = F · d.'},
  {id:'p16',type:'tf',q:'Момент инерции тела зависит только от его массы.',truth:false,why:'Важно ещё, как масса распределена относительно оси.'},
  {id:'p17',type:'tf',q:'Фигуристка вращается быстрее, когда прижимает руки к телу.',truth:true,why:'Момент инерции уменьшается, а момент импульса L = I · ω сохраняется, поэтому ω растёт.'}
];

const BUILTIN = [
  {id:'physics',title:'Динамика вращения',subject:'Физика',source:'Физика_10кл_глава4.pdf',cards:PHYSICS},
  {id:'cell',title:'Строение клетки',subject:'Биология',source:'клетка_конспект.docx',cards:[
    {id:'b1',type:'def',q:'Митохондрия — это…',a:'Двумембранный органоид, в котором идёт клеточное дыхание и синтезируется АТФ.'},
    {id:'b4',type:'def',q:'Клеточная мембрана — это…',a:'Оболочка из двойного слоя липидов с белками. Отделяет клетку от среды и избирательно пропускает вещества.'},
    {id:'b2',type:'choice',q:'Где в клетке синтезируется белок?',options:['На рибосомах','В лизосомах','В аппарате Гольджи','В вакуолях'],correct:0,why:'Рибосомы собирают белок из аминокислот по матрице иРНК.'},
    {id:'b5',type:'choice',q:'Какой органоид есть в растительной клетке, но отсутствует в животной?',options:['Хлоропласт','Митохондрия','Рибосома','Ядро'],correct:0,why:'Хлоропласты содержат хлорофилл и отвечают за фотосинтез.'},
    {id:'b6',type:'stmt',q:'Выберите верное утверждение о ядре',options:['В ядре хранится основная часть ДНК клетки','Ядро есть у всех клеток, включая бактерии','В ядре синтезируется АТФ','У растительных клеток нет ядра'],correct:0,why:'Ядро хранит наследственную информацию; у бактерий его нет, а АТФ синтезируют митохондрии.'},
    {id:'b3',type:'tf',q:'У бактерий есть оформленное ядро.',truth:false,why:'Бактерии — прокариоты: их ДНК лежит прямо в цитоплазме, ядерной оболочки нет.'},
    {id:'b7',type:'tf',q:'У растительной клетки есть клеточная стенка.',truth:true,why:'У растений она состоит из целлюлозы.'}
  ]},
  {id:'peter',title:'Реформы Петра I',subject:'История',source:'история_8кл.pdf',cards:[
    {id:'h1',type:'def',q:'Табель о рангах — это…',a:'Закон 1722 года о порядке государственной службы: 14 классов (чинов) в военной, статской и придворной службе.'},
    {id:'h2',type:'choice',q:'В каком году основан Санкт-Петербург?',options:['1703','1700','1712','1721'],correct:0,why:'Город заложили 16 (27) мая 1703 года на Заячьем острове.'},
    {id:'h4',type:'choice',q:'Какие органы заменили приказы при Петре I?',options:['Коллегии','Министерства','Земские соборы','Губернии'],correct:0,why:'Коллегии учреждены в 1717–1721 годах; министерства появились позже, при Александре I.'},
    {id:'h3',type:'tf',q:'Правительствующий сенат был учреждён Петром I в 1711 году.',truth:true,why:'Сенат создали перед Прутским походом как высший орган управления в отсутствие царя.'},
    {id:'h5',type:'tf',q:'Пётр I был первым российским императором.',truth:true,why:'Императорский титул он принял в 1721 году после победы в Северной войне.'}
  ]},
  {id:'logs',title:'Логарифмы',subject:'Алгебра',source:'фото_тетради.jpg',cards:[
    {id:'a1',type:'def',q:'Логарифм числа b по основанию a — это…',a:'Показатель степени, в которую нужно возвести a, чтобы получить b: если aˣ = b, то x = logₐ b (a > 0, a ≠ 1, b > 0).'},
    {id:'a2',type:'choice',q:'Чему равен log₂ 32?',options:['5','4','16','6'],correct:0,why:'2⁵ = 32.'},
    {id:'a4',type:'choice',q:'Чему равен lg 1000?',options:['3','2','10','100'],correct:0,why:'lg — логарифм по основанию 10, а 10³ = 1000.'},
    {id:'a5',type:'stmt',q:'Выберите верное утверждение о логарифмах',options:['logₐ a = 1','logₐ 1 = a','logₐ 0 = 0','log₂ 8 = 4'],correct:0,why:'a¹ = a, поэтому logₐ a = 1. А logₐ 1 = 0, логарифма нуля не существует.'},
    {id:'a3',type:'tf',q:'logₐ(xy) = logₐx · logₐy',truth:false,why:'Логарифм произведения равен сумме логарифмов: logₐ(xy) = logₐx + logₐy.'}
  ]},
  {id:'english',title:'Present Perfect',subject:'Английский',source:'grammar_notes.md',cards:[
    {id:'e1',type:'def',q:'Present Perfect образуется так…',a:'have / has + третья форма глагола (V3). Например: I have finished, she has seen.'},
    {id:'e2',type:'choice',q:'She ___ to Paris twice.',options:['has been','have been','was','is'],correct:0,why:'Опыт к настоящему моменту без указания времени — Present Perfect; she → has.'},
    {id:'e4',type:'choice',q:'Какое слово — типичный маркер Present Perfect?',options:['already','yesterday','ago','last week'],correct:0,why:'Already, just, yet, ever, never — маркеры Present Perfect; остальные требуют Past Simple.'},
    {id:'e3',type:'tf',q:'Со словом yesterday используют Present Perfect.',truth:false,why:'Yesterday указывает на законченное время в прошлом, поэтому нужен Past Simple.'},
    {id:'e5',type:'tf',q:'Фраза «I have seen him yesterday» грамматически верна.',truth:false,why:'С yesterday нужен Past Simple — I saw him yesterday.'}
  ]}
];
const SUBJECTS = ['Физика','Математика','Алгебра','Геометрия','Биология','Химия','История','Обществознание','Русский язык','Литература','Английский','Иностранные языки','Информатика','Другое'];


const $ = s => document.querySelector(s);
const app = $('#app');
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function plural(n, one, few, many){const a=n%10,b=n%100;if(a===1&&b!==11)return one;if(a>=2&&a<=4&&(b<12||b>14))return few;return many;}
const cardsWord = n => n + ' ' + plural(n,'карточка','карточки','карточек');
const qWord = n => n + ' ' + plural(n,'вопрос','вопроса','вопросов');
const pct = x => Math.round(x*100) + '%';
const reduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
function fmtSize(b){return b<1024*1024 ? Math.max(1,Math.round(b/1024))+' КБ' : (b/1024/1024).toFixed(1).replace('.',',')+' МБ';}
function dayKey(d){return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');}
const todayKey = () => dayKey(new Date());
function daysAgo(ts){const a=new Date(ts);a.setHours(0,0,0,0);const b=new Date();b.setHours(0,0,0,0);return Math.round((b-a)/864e5);}
function rel(ts){const d=daysAgo(ts);if(d<=0)return 'сегодня';if(d===1)return 'вчера';if(d<7)return d+' '+plural(d,'день','дня','дней')+' назад';return new Date(ts).toLocaleDateString('ru-RU',{day:'numeric',month:'long'});}
const hm = ts => new Date(ts).toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'});
function shuffle(a){for(let i=a.length-1;i>0;i--){const j=Math.floor(Math.random()*(i+1));[a[i],a[j]]=[a[j],a[i]];}return a;}
let toastT;
function toast(msg){const t=$('#toast');t.textContent=msg;t.hidden=false;clearTimeout(toastT);toastT=setTimeout(()=>{t.hidden=true},2800);}

const ICON_EXTRA = {
  edit:'<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20h4L19 9a2.8 2.8 0 0 0-4-4L4 16v4z"/><path d="m13.5 6.5 4 4"/></svg>',
  trash:'<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12M9 7V4h6v3"/></svg>',
  refresh:'<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11a8 8 0 0 0-14.5-4M4 5v4h4"/><path d="M4 13a8 8 0 0 0 14.5 4M20 19v-4h-4"/></svg>',
};
const ICON = {
  sun:'<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M4.6 4.6l1.4 1.4M18 18l1.4 1.4M2.5 12h2M19.5 12h2M4.6 19.4 6 18M18 6l1.4-1.4"/></svg>',
  moon:'<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"><path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"/></svg>',
  upload:'<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 15V4M7.5 8.5 12 4l4.5 4.5"/><path d="M4 15v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3"/></svg>',
  plus:'<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>',
  x:'<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"/></svg>',
  search:'<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="11" cy="11" r="6.5"/><path d="m16 16 4 4"/></svg>',
  check:'<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>',
  left:'<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7"/></svg>'
};

Object.assign(ICON, ICON_EXTRA);

const STORE_KEY = 'shalfey-data-v1';
// В браузере остаются только настройки-копия для быстрого старта. Колоды, прогресс по ним и по примерам,
// статистика и занятия хранятся на сервере в аккаунте — поэтому они одинаковы на любом устройстве.
// Старые локальные данные (дни, ответы, занятия демо-режима) не переносятся и при загрузке удаляются.
function blankDB(){return {settings:{goal:20,shuffle:true,mistakes:true,name:''}};}
let storageOk = true;
function loadDB(){
  const b = blankDB();
  try{
    const raw = localStorage.getItem(STORE_KEY);
    if(raw){ const d = JSON.parse(raw); b.settings = Object.assign(b.settings, d.settings||{}); }
  }catch(e){ storageOk=false; }
  return b;
}
const DB = loadDB();
function save(){ try{ localStorage.setItem(STORE_KEY, JSON.stringify(DB)); storageOk=true; }catch(e){ storageOk=false; } }
save();
function mapCard(c){ return {cid:c.id, id:'c'+c.id, type:c.type, q:c.q, a:c.a, options:c.options, correct:c.correct, truth:c.truth, yes:c.yes, why:c.why, concepts:c.concepts||[]}; }
// Колоды с сервера строятся заново из SERVER_SETS при каждом обращении, поэтому всё, что
// подгружено позже (карточки, граф, конспект), хранится именно в записи SERVER_SETS.
function mapSet(s){
  return {sid:s.id, id:'sv'+s.id, title:s.title, subject:s.subject||'Другое', source:s.source||'—',
          created: s.created_at ? Date.parse(s.created_at) : Date.now(),
          learned: s.learned||0, due: s.due||0, count: s.card_count||0, difficulty: s.difficulty||'mid',
          summary: s.summary||'', graph: s.graph||null,
          folder: s.folder||'', tags: s.tags||[], shared: !!s.shared, shareToken: s.share_token||null,
          lastStudy: s.last_study ? Date.parse(s.last_study) : 0,
          cards: (s.cards||[]).map(mapCard)};
}
function serverDecks(){ return SERVER_SETS.map(mapSet); }
function allDecks(){ return serverDecks().concat(BUILTIN); }
// «Мои» колоды — созданные пользователем; встроенные примеры показываются отдельно и в статистику не входят.
function userDecks(){ return serverDecks(); }
const isExample = d => !d.sid && BUILTIN.some(b => b.id === d.id);
function deckById(id){ return allDecks().find(d => d.id === id); }

// Ответы отправляются на сервер в фоне; перед чтением данных дожидаемся отправки,
// иначе свежий ответ сервера может затереть только что внесённый прогресс.
let pendingFlush = null;
const settleFlush = async () => { if(pendingFlush){ try{ await pendingFlush; }catch(e){} } };

async function loadSets(){
  if(!ME) return;
  await settleFlush();
  try{ SERVER_SETS = await api('GET','/api/sets'); }catch(e){}
}
async function loadSetDetail(sid){
  await settleFlush();
  try{
    const d = await api('GET','/api/sets/'+sid);
    const set = SERVER_SETS.find(s=>s.id===sid);
    (d.cards||[]).forEach(c=>{
      SSTATS[c.id] = {n:c.n||0, ok:c.ok||0, last:c.last, at:c.last_answer_at ? Date.parse(c.last_answer_at) : 0,
                      due:c.due_at ? Date.parse(c.due_at) : 0};
    });
    if(set){
      set.cards = d.cards || [];
      set.graph = d.set.graph || null;
      set.summary = d.set.summary || '';
      set.difficulty = d.set.difficulty || set.difficulty;
      set.folder = d.set.folder || null; set.tags = d.set.tags || []; set.share_token = d.set.share_token || null;
      set.shared = !!d.set.share_token; set.title = d.set.title; set.subject = d.set.subject;
      set.card_count = set.cards.length;
      set.learned = set.cards.filter(c=>c.last).length;
      set.due = set.cards.filter(c=>c.n && c.due_at && Date.parse(c.due_at) <= Date.now()).length;
    }
  }catch(e){}
}

// Прогресс по карточкам встроенных примеров (ключ — id карточки): хранится на сервере, здесь — копия.
let EXSTATS = {};
async function loadExampleProgress(){
  if(!ME) return;
  try{
    const d = await api('GET','/api/examples/progress');
    EXSTATS = {};
    Object.entries(d.cards || {}).forEach(([k, v]) => { EXSTATS[k] = {n:v.n, ok:v.ok, last:v.last, at: v.at ? Date.parse(v.at) : 0}; });
  }catch(e){ /* офлайн — остаётся то, что было загружено раньше */ }
}
function cardStat(c){
  if(c.cid) return SSTATS[c.cid] || null;
  return EXSTATS[c.id] || null;
}
function recordAnswer(c, ok){
  const s = c.cid ? (SSTATS[c.cid] || (SSTATS[c.cid] = {n:0, ok:0})) : (EXSTATS[c.id] || (EXSTATS[c.id] = {n:0, ok:0}));
  s.n++; if(ok) s.ok++; s.last = ok; s.at = Date.now();
}
// example=true — занятие по встроенному примеру (отдельный адрес API, колоды на сервере у него нет).
function flushSession(payload, example){
  if(!ME) return Promise.resolve();
  payload.client_id = payload.client_id || uuid();   // повторная отправка не создаст дубликат на сервере
  const owner = ME.id;
  const job = (async () => {
    try{ await api('POST', example ? '/api/sessions/example' : '/api/sessions', payload); }
    catch(e){
      if(e.offline){
        savePending(loadPending().concat([{u:owner, p:payload, x:!!example}]));
        toast('Нет сети — прогресс сохранён на устройстве и отправится позже');
      } else toast('Не удалось сохранить прогресс на сервере');
    }
  })();
  pendingFlush = pendingFlush ? Promise.all([pendingFlush, job]) : job;
  return job;
}
const deckCount = d => d.cards.length || d.count || 0;
function deckLearned(d){
  if(d.sid && d.learned != null && !d.cards.some(c=>cardStat(c))) return d.learned;
  return d.cards.filter(c=>{const s=cardStat(c); return s&&s.last;}).length;
}
const deckProgress = d => deckCount(d) ? deckLearned(d)/deckCount(d) : 0;
// Карточки, которые уже изучались и срок их повторения подошёл (интервальные повторения на сервере).
function dueIds(d){
  const now = Date.now();
  return d.cards.filter(c=>{ const s=cardStat(c); return s && s.n && s.due && s.due<=now; }).map(c=>c.id);
}
const deckDue = d => d.sid ? (d.cards.length ? dueIds(d).length : d.due) : 0;
function deckLastAt(d){
  let m = d.sid && d.lastStudy ? d.lastStudy : 0;
  d.cards.forEach(c=>{const s=cardStat(c); if(s&&s.at>m) m=s.at;});
  return m;
}
function deckWhen(d){ const t=deckLastAt(d); if(t) return rel(t); return d.created ? 'создана '+rel(d.created) : 'не изучалась'; }
function streakFrom(daysMap){
  const has = k => daysMap[k] && daysMap[k].n>0;
  const d = new Date(); d.setHours(0,0,0,0);
  if(!has(dayKey(d))) d.setDate(d.getDate()-1);
  let s=0; while(has(dayKey(d))){ s++; d.setDate(d.getDate()-1); }
  return s;
}
// Рекорд — самая длинная серия подряд идущих дней с занятиями за всё время.
function bestStreakFrom(daysMap){
  const keys = Object.keys(daysMap).filter(k=>daysMap[k].n>0).sort();
  let best = 0, run = 0, prev = null;
  keys.forEach(k=>{
    const d = new Date(k+'T00:00:00');
    run = prev && Math.round((d-prev)/864e5)===1 ? run+1 : 1;
    best = Math.max(best, run); prev = d;
  });
  return best;
}
function fmtDuration(sec){
  sec = Math.max(0, Math.round(sec||0));
  if(sec < 60) return sec+' с';
  const m = Math.round(sec/60);
  if(m < 60) return m+' мин';
  return Math.floor(m/60)+' ч '+String(m%60).padStart(2,'0')+' мин';
}
function initials(){
  const n = ((ME && ME.name) || DB.settings.name || '').trim();
  if(!n) return 'Я';
  return n.split(/\s+/).slice(0,2).map(w=>w[0]).join('').toUpperCase();
}
// Содержимое аватара: загруженное фото или, по умолчанию, заглушка с первыми буквами имени.
function avatarInner(){
  return ME && ME.avatar ? `<img src="${esc(ME.avatar)}" alt="">` : esc(initials());
}
function syncAvatar(){
  $('#topAvatar').innerHTML = avatarInner();
  $('#logoutBtn').hidden = !ME;   // выйти можно, только если вошли
}
syncAvatar();
async function patchMe(payload, quiet){
  if(!ME) return;
  try{ ME = await api('PATCH','/api/me',payload); syncAvatar(); }catch(e){ if(!quiet) toast(e.message); }
}

const THEME_KEY = 'shalfey-theme';
function themeChoice(){const a=document.documentElement.getAttribute('data-theme');return a==='dark'||a==='light'?a:'system';}
function effectiveTheme(){const c=themeChoice();if(c!=='system')return c;return matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light';}
function setTheme(t){
  const r=document.documentElement;
  if(t==='system') r.removeAttribute('data-theme'); else r.setAttribute('data-theme',t);
  try{ if(t==='system') localStorage.removeItem(THEME_KEY); else localStorage.setItem(THEME_KEY,t); }catch(e){}
  syncTheme();
}
function syncTheme(){
  const dark = effectiveTheme()==='dark', b=$('#themeBtn');
  b.innerHTML = dark ? ICON.sun : ICON.moon;
  b.setAttribute('aria-label', dark ? 'Включить светлую тему' : 'Включить тёмную тему');
  b.title = b.getAttribute('aria-label');
  document.querySelectorAll('input[name="theme"]').forEach(i => { i.checked = i.value===themeChoice(); });
}
$('#themeBtn').addEventListener('click', () => setTheme(effectiveTheme()==='dark' ? 'light' : 'dark'));
try{ const st=localStorage.getItem(THEME_KEY); if(st==='dark'||st==='light') setTheme(st); else syncTheme(); }catch(e){ syncTheme(); }
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', syncTheme);

function viewAuth(mode){
  const reg = mode==='register';
  return `<div class="auth-wrap"><div class="panel" style="display:flex;flex-direction:column;gap:16px">
    <p class="eyebrow">Шалфей</p>
    <h1 style="font-size:30px">${reg?'Регистрация':'Вход'}</h1>
    <div class="seg" role="tablist" aria-label="Авторизация">
      <button type="button" role="tab" aria-selected="${!reg}" data-action="auth-tab" data-tab="login">Вход</button>
      <button type="button" role="tab" aria-selected="${reg}" data-action="auth-tab" data-tab="register">Регистрация</button>
    </div>
    <form id="authForm" style="display:flex;flex-direction:column;gap:14px" novalidate>
      ${reg?`<div class="field"><label class="label" for="aUser">Имя пользователя</label><input type="text" id="aUser" autocomplete="username" placeholder="latinitsa_123"></div>`:''}
      <div class="field"><label class="label" for="aLogin">${reg?'Email':'Имя пользователя или email'}</label><input type="text" id="aLogin" autocomplete="${reg?'email':'username'}"></div>
      ${reg?`<div class="field"><label class="label" for="aName">Как к вам обращаться</label><input type="text" id="aName" placeholder="Необязательно"></div>`:''}
      <div class="field"><label class="label" for="aPass">Пароль</label><input type="password" id="aPass" autocomplete="${reg?'new-password':'current-password'}" placeholder="${reg?'Минимум 6 символов':''}"></div>
      ${reg ? '' : '<a class="fine" href="#forgot" style="align-self:flex-start">Забыли пароль?</a>'}
      <p class="fine" id="authErr" style="color:var(--bad)" hidden></p>
      <button class="btn primary" type="submit" id="authBtn">${reg?'Создать аккаунт':'Войти'}</button>
    </form>
    <p class="fine">Колоды, карточки и статистика хранятся на сервере. Демо-колоды работают без сервера — их статистика остаётся в этом браузере.</p>
  </div></div>`;
}
// Вход, регистрация, сброс и смена пароля возвращают один и тот же ответ {token, user}.
function acceptLogin(res){
  TOKEN = res.token;
  try{ localStorage.setItem(TOKEN_KEY, TOKEN); }catch(e){}
  ME = res.user;
  DB.settings.name = ME.name || '';
  if(ME.settings){ DB.settings.goal = ME.settings.goal; DB.settings.shuffle = ME.settings.shuffle; DB.settings.mistakes = ME.settings.mistakes; }
  save();
  clearApiCache();
  syncAvatar();
  syncTimezone();
  syncPending();
  api('GET','/api/me').catch(()=>{});   // прогреваем кэш service worker: профиль понадобится при запуске без сети
  loadExampleProgress();
}
// Часовой пояс нужен серверу, чтобы присылать напоминания в выбранный пользователем час.
function syncTimezone(){
  if(!ME || !ME.settings) return;
  const tz = -new Date().getTimezoneOffset();
  if(ME.settings.tz_offset !== tz) patchMe({settings:{tz_offset: tz}}, true);
}
function goAfterLogin(){
  let target = 'home';
  try{ target = sessionStorage.getItem('shalfey-after-login') || 'home'; sessionStorage.removeItem('shalfey-after-login'); }catch(e){}
  location.hash = target.replace(/^#/, '');
  render(true);
}

function viewForgot(){
  return `<div class="auth-wrap"><div class="panel" style="display:flex;flex-direction:column;gap:16px">
    <p class="eyebrow">Шалфей</p>
    <h1 style="font-size:30px">Сброс пароля</h1>
    <p class="muted">Укажите email аккаунта — мы отправим ссылку, по которой можно задать новый пароль. Ссылка действует один час.</p>
    <form id="forgotForm" style="display:flex;flex-direction:column;gap:14px" novalidate>
      <div class="field"><label class="label" for="fEmail">Email</label><input type="text" id="fEmail" autocomplete="email" inputmode="email"></div>
      <p class="fine" id="forgotMsg" hidden></p>
      <button class="btn primary" type="submit" id="forgotBtn">Отправить ссылку</button>
    </form>
    <a class="back-link" href="#auth">${ICON.left} Назад ко входу</a>
  </div></div>`;
}
function bindForgot(){
  $('#forgotForm').addEventListener('submit', async e=>{
    e.preventDefault();
    const msg = $('#forgotMsg'), btn = $('#forgotBtn');
    btn.disabled = true; msg.hidden = true; msg.style.color = '';
    try{
      const res = await api('POST','/api/auth/forgot',{email: $('#fEmail').value.trim()});
      msg.textContent = res.message; msg.style.color = 'var(--good)';
    }catch(ex){ msg.textContent = ex.message; msg.style.color = 'var(--bad)'; }
    msg.hidden = false; btn.disabled = false;
  });
}
function viewReset(){
  return `<div class="auth-wrap"><div class="panel" style="display:flex;flex-direction:column;gap:16px">
    <p class="eyebrow">Шалфей</p>
    <h1 style="font-size:30px">Новый пароль</h1>
    <form id="resetForm" style="display:flex;flex-direction:column;gap:14px" novalidate>
      <div class="field"><label class="label" for="rPass">Новый пароль</label><input type="password" id="rPass" autocomplete="new-password" placeholder="Минимум 6 символов"></div>
      <div class="field"><label class="label" for="rPass2">Повторите пароль</label><input type="password" id="rPass2" autocomplete="new-password"></div>
      <p class="fine" id="resetErr" style="color:var(--bad)" hidden></p>
      <button class="btn primary" type="submit" id="resetBtn">Сохранить и войти</button>
    </form>
    <a class="back-link" href="#forgot">${ICON.left} Запросить новую ссылку</a>
  </div></div>`;
}
function bindReset(token){
  $('#resetForm').addEventListener('submit', async e=>{
    e.preventDefault();
    const err = $('#resetErr'), btn = $('#resetBtn'); err.hidden = true;
    if($('#rPass').value !== $('#rPass2').value){ err.textContent = 'Пароли не совпадают'; err.hidden = false; return; }
    btn.disabled = true;
    try{
      acceptLogin(await api('POST','/api/auth/reset',{token, new_password: $('#rPass').value}));
      await loadSets();
      toast('Пароль изменён — вы вошли в аккаунт');
      goAfterLogin();
    }catch(ex){ err.textContent = ex.message; err.hidden = false; }
    btn.disabled = false;
  });
}

function bindAuth(mode){
  $('#authForm').addEventListener('submit', async e=>{
    e.preventDefault();
    const err = $('#authErr'); err.hidden = true;
    const btn = $('#authBtn'); btn.disabled = true;
    try{
      let res;
      if(mode==='register'){
        res = await api('POST','/api/auth/register',{
          username: $('#aUser').value.trim(),
          email: $('#aLogin').value.trim(),
          password: $('#aPass').value,
          name: $('#aName').value.trim()
        });
      }else{
        res = await api('POST','/api/auth/login',{
          login: $('#aLogin').value.trim(),
          password: $('#aPass').value
        });
      }
      acceptLogin(res);
      await loadSets();
      toast(mode==='register' ? 'Аккаунт создан' : 'С возвращением!');
      goAfterLogin();
    }catch(ex){
      err.textContent = ex.message || 'Не удалось выполнить вход';
      err.hidden = false;
    }finally{
      btn.disabled = false;
    }
  });
}
function logout(redirect=true){
  TOKEN = '';
  try{ localStorage.removeItem(TOKEN_KEY); }catch(e){}
  ME = null; SERVER_SETS = []; SSTATS = {}; EXSTATS = {};
  DB.settings.name = ''; save();   // иначе в шапке остались бы инициалы прежнего пользователя
  clearDraft();
  clearApiCache();
  updateNetBanner();
  syncAvatar();
  if(redirect){ location.hash = 'auth'; render(true); }
}


const totalOf = st => TYPES.reduce((s,t)=>s+(st.on[t]?st.n[t]:0),0);
function typeRows(st, maxOf, showOf){
  return TYPES.filter(t=>maxOf(t)>0).map(t=>{
    const on = st.on[t], dis = on ? '' : ' disabled';
    return `<div class="type-row${on?'':' off'}" data-t="${t}">
      <label class="tcheck"><input type="checkbox" data-role="on"${on?' checked':''}><span class="box"></span>
        <span class="tname"><b>${TYPE_LABEL[t]}</b><small>${TYPE_HINT[t]}</small></span></label>
      <div class="tctl"><div class="stepper">
        <button type="button" data-step="-1" aria-label="Меньше: ${TYPE_LABEL[t]}"${dis}>−</button>
        <input type="number" inputmode="numeric" data-role="n" min="1" max="${maxOf(t)}" value="${st.n[t]}" aria-label="Количество: ${TYPE_LABEL[t]}"${dis}>
        <button type="button" data-step="1" aria-label="Больше: ${TYPE_LABEL[t]}"${dis}>+</button>
      </div>${showOf?`<span class="of">из ${maxOf(t)}</span>`:''}</div>
    </div>`;
  }).join('');
}
function bindTypeRows(root, st, maxOf, onChange){
  root.querySelectorAll('.type-row').forEach(row=>{
    const t=row.dataset.t, cb=row.querySelector('[data-role=on]'), inp=row.querySelector('[data-role=n]'), btns=row.querySelectorAll('[data-step]');
    const clamp = v => Math.max(1, Math.min(maxOf(t), Math.round(v) || 1));
    cb.addEventListener('change', ()=>{
      st.on[t]=cb.checked; row.classList.toggle('off',!cb.checked);
      inp.disabled=!cb.checked; btns.forEach(b=>b.disabled=!cb.checked); onChange();
    });
    inp.addEventListener('input', ()=>{ const v=parseInt(inp.value,10); if(!isNaN(v)){ st.n[t]=clamp(v); onChange(); } });
    inp.addEventListener('change', ()=>{ st.n[t]=clamp(parseInt(inp.value,10)); inp.value=st.n[t]; onChange(); });
    btns.forEach(b=>b.addEventListener('click', ()=>{ st.n[t]=clamp(st.n[t]+(+b.dataset.step)); inp.value=st.n[t]; onChange(); }));
  });
}

function tile(d){
  const p = deckProgress(d);
  const labels = [d.folder ? `<span class="pill folder">${esc(d.folder)}</span>` : '',
    ...(d.tags||[]).slice(0,3).map(t => `<span class="pill">${esc(t)}</span>`),
    d.shared ? '<span class="pill shared">по ссылке</span>' : ''].join('');
  const haystack = [d.title, d.subject, d.folder, ...(d.tags||[])].join(' ').toLowerCase();
  return `<a class="tile" href="#deck-${d.id}" data-title="${esc(haystack)}">
    <span class="eyebrow">${esc(d.subject)}</span>
    <h3>${esc(d.title)}</h3>
    <span class="count">${cardsWord(deckCount(d))}${deckDue(d) ? ` · <b class="due-badge">к повторению: ${deckDue(d)}</b>` : ''}</span>
    ${labels ? `<span class="pills">${labels}</span>` : ''}
    <div class="foot"><div class="bar"><span style="width:${pct(p)}"></span></div>
    <div class="meta"><span>Выучено ${deckLearned(d)} из ${deckCount(d)}</span><span>${esc(deckWhen(d))}</span></div></div>
  </a>`;
}
const optionsOf = c => c.type==='tf' ? ['Верно','Неверно'] : c.type==='yn' ? ['Да','Нет'] : c.options;
const correctIndex = c => c.type==='tf' ? (c.truth?0:1) : c.type==='yn' ? (c.yes?0:1) : c.correct;
const answerText = c => c.type==='def' ? c.a : optionsOf(c)[correctIndex(c)];
const countByType = cards => { const m={}; TYPES.forEach(t=>m[t]=0); cards.forEach(c=>m[c.type]++); return m; };
function composition(cards){
  const m = countByType(cards);
  return TYPES.filter(t=>m[t]).map(t=>`${TYPE_LABEL[t].toLowerCase()} — ${m[t]}`).join(' · ');
}

function reviewWidget(){
  const due = userDecks().filter(d => deckDue(d) > 0);
  const total = due.reduce((n, d) => n + deckDue(d), 0);
  if(!total) return '';
  return `<section class="section review-card" aria-labelledby="reviewTitle">
    <div class="review-head">
      <div><p class="eyebrow">Интервальные повторения</p><h2 id="reviewTitle">Сегодня к повторению: ${cardsWord(total)}</h2></div>
      <a class="btn primary" href="#review">Повторить всё</a>
    </div>
    <ul class="review-list">${due.map(d => `<li><a href="#deck-${d.id}">${esc(d.title)}</a><span>${deckDue(d)}</span></li>`).join('')}</ul>
  </section>`;
}

function viewHome(){
  const mine = userDecks();
  const pool = mine.length ? mine : BUILTIN;
  const recent = pool.slice().sort((a,b)=>deckLastAt(b)-deckLastAt(a)).slice(0,3);
  return `
  <section class="hero">
    <div>
      <p class="eyebrow">Конспект → карточки</p>
      <h1>Загрузите конспект. <em>Учите</em> по карточкам.</h1>
      <p class="lead">Шалфей строит по вашим записям карту знаний и превращает их в карточки четырёх видов: определения, выбор ответа, верное утверждение и «верно или неверно». Вы сами решаете, каких вопросов и сколько будет в колоде.</p>
      <div class="row">
        <a class="btn primary" href="#upload">${ICON.upload.replace('width="24" height="24"','width="18" height="18"')} Загрузить конспект</a>
        <a class="btn ghost" href="#study-physics">Попробовать на примере</a>
      </div>
      <p class="fine">Фото страниц тетради (JPG, PNG, HEIC), вставленный текст или просто тема</p>
    </div>
    <div class="demo">
      <div class="stack one" aria-hidden="true"></div><div class="stack two" aria-hidden="true"></div>
      <div class="flip" data-demo tabindex="0" role="button" aria-label="Перевернуть карточку">
        <div class="flip-inner">
          <div class="face front">
            <div class="face-head"><span class="tag">Определение</span><span class="subj">Физика</span></div>
            <p class="prompt">Момент силы — это…</p>
            <p class="hint">Нажмите, чтобы перевернуть</p>
          </div>
          <div class="face back">
            <div class="face-head"><span class="tag">Ответ</span><span class="subj">Физика</span></div>
            <p class="formula">M = F · d</p>
            <p class="answer">Произведение модуля силы на её плечо. Измеряется в ньютон-метрах.</p>
            <p class="hint">Нажмите ещё раз, чтобы вернуться</p>
          </div>
        </div>
      </div>
    </div>
  </section>

  ${reviewWidget()}

  <section class="section">
    <div class="section-head"><h2>Как это работает</h2></div>
    <ol class="steps">
      <li><h3>Загрузите материал</h3><p>Фото тетради, текст или тема — по нему строится карта знаний.</p></li>
      <li><h3>Выберите вопросы</h3><p>Посмотрите карту, при желании добавьте ещё материала и укажите, каких вопросов и сколько нужно.</p></li>
      <li><h3>Повторяйте</h3><p>Ошибки возвращаются в начало следующей сессии, а прогресс виден в личном кабинете.</p></li>
    </ol>
  </section>

  <section class="section">
    <div class="section-head"><h2>Четыре вида вопросов</h2></div>
    <div class="types">
      <div class="mini"><span class="tag">Определение</span><p class="prompt">Момент инерции — это…</p><p class="desc">Вспомните ответ, переверните карточку и отметьте, знали ли его.</p></div>
      <div class="mini"><span class="tag">Выбор ответа</span><p class="prompt">В каких единицах измеряется момент силы?</p><p class="desc">Четыре варианта, правильный один.</p></div>
      <div class="mini"><span class="tag">Верное утверждение</span><p class="prompt">Выберите верное утверждение о моменте импульса</p><p class="desc">Четыре утверждения, верно только одно.</p></div>
      <div class="mini"><span class="tag">Верно или неверно</span><p class="prompt">У бактерий есть оформленное ядро.</p><p class="desc">Решите, правдиво ли утверждение.</p></div>
    </div>
  </section>

  <section class="section">
    <div class="section-head"><h2>${mine.length ? 'Продолжить' : 'Примеры колод'}</h2><a href="#library">${mine.length ? 'Все колоды' : 'Создать свою'}</a></div>
    <div class="grid">${recent.map(tile).join('')}</div>
  </section>`;
}

const LIB = {folder:'*', tag:'', sort:'recent'};   // folder: '*' — все, '' — без папки
const SORTS = {recent:'Недавние', title:'По названию', due:'К повторению', progress:'Сначала недоученные'};
function sortDecks(list){
  const recent = d => deckLastAt(d) || d.created || 0;
  const by = {
    recent: (a,b) => recent(b) - recent(a),
    title: (a,b) => a.title.localeCompare(b.title, 'ru'),
    due: (a,b) => deckDue(b) - deckDue(a) || recent(b) - recent(a),
    progress: (a,b) => deckProgress(a) - deckProgress(b) || recent(b) - recent(a),
  };
  return list.slice().sort(by[LIB.sort] || by.recent);
}
function viewLibrary(){
  const mine = userDecks();
  const folders = [...new Set(mine.map(d => d.folder).filter(Boolean))].sort((a,b) => a.localeCompare(b,'ru'));
  const tags = [...new Set(mine.flatMap(d => d.tags || []))].sort((a,b) => a.localeCompare(b,'ru'));
  if(LIB.folder !== '*' && LIB.folder !== '' && !folders.includes(LIB.folder)) LIB.folder = '*';
  if(LIB.folder === '' && !folders.length) LIB.folder = '*';
  if(LIB.tag && !tags.includes(LIB.tag)) LIB.tag = '';
  const shown = sortDecks(mine.filter(d =>
    (LIB.folder === '*' || (d.folder || '') === LIB.folder) && (!LIB.tag || (d.tags || []).includes(LIB.tag))));
  const chip = (action, value, label, on) =>
    `<button type="button" class="chip-btn${on ? ' on' : ''}" data-action="${action}" data-v="${esc(value)}" aria-pressed="${on}">${esc(label)}</button>`;
  const filters = (folders.length || tags.length) ? `<div class="lib-filters">
      ${folders.length ? `<div class="chips" role="group" aria-label="Папки">${chip('lib-folder','*','Все',LIB.folder==='*')}${folders.map(f => chip('lib-folder', f, f, LIB.folder===f)).join('')}${chip('lib-folder','','Без папки',LIB.folder==='')}</div>` : ''}
      ${tags.length ? `<div class="chips" role="group" aria-label="Теги">${tags.map(t => chip('lib-tag', t, '# '+t, LIB.tag===t)).join('')}</div>` : ''}
    </div>` : '';
  const examples = `<details class="examples"${mine.length ? '' : ' open'}>
      <summary>Примеры колод (${BUILTIN.length}) — можно попробовать без создания своей</summary>
      <div class="grid" style="margin-top:16px">${BUILTIN.map(tile).join('')}</div>
    </details>`;
  const empty = !mine.length ? `<div class="empty-state panel">
      <h2>У вас пока нет своих колод</h2>
      <p class="muted">Загрузите фото конспекта, вставьте текст или просто назовите тему — карточки и карта понятий появятся за минуту.</p>
      <div class="row"><a class="btn primary" href="#upload">Создать первую колоду</a></div>
    </div>` : '';
  return `
  <section class="page-head split">
    <div><p class="eyebrow">${cardsWord(mine.reduce((n,d)=>n+deckCount(d),0))} в ${mine.length} ${plural(mine.length,'колоде','колодах','колодах')}</p><h1 style="margin-top:12px">Мои колоды</h1></div>
    <label class="search" for="deckSearch">${ICON.search}<input type="search" id="deckSearch" placeholder="Найти колоду или карточку" autocomplete="off"></label>
  </section>
  ${empty}
  ${mine.length ? `<div class="lib-bar">${filters}
    <label class="sort-select"><span class="fine">Сортировка</span>
      <select id="libSort" aria-label="Сортировка колод">${Object.entries(SORTS).map(([k,l]) => `<option value="${k}"${LIB.sort===k?' selected':''}>${l}</option>`).join('')}</select></label></div>
  <div class="grid" id="deckGrid">
    ${shown.map(tile).join('')}
    <a class="tile add" href="#upload"><span class="plus">${ICON.plus}</span><b>Новая колода</b><span>Загрузите конспект</span></a>
  </div>` : '<div id="deckGrid" hidden></div>'}
  <p class="empty" id="noDecks" hidden>Ничего не найдено. Проверьте название или загрузите новый конспект.</p>
  <div id="searchResults" aria-live="polite"></div>
  ${examples}`;
}

function viewSearchResults(res){
  if(!res.cards.length) return '';
  return `<section class="section" style="padding-top:8px"><div class="section-head"><h2>Найдено в карточках</h2><span class="fine">${res.cards.length >= 50 ? 'первые 50' : res.cards.length}</span></div>
    <ul class="card-list search-hits">${res.cards.map(h => {
      const c = mapCard(h.card);
      return `<li><a href="#deck-sv${h.set_id}" class="hit"><span class="tag">${TYPE_LABEL[c.type]}</span><span class="q">${esc(c.q)}</span><span class="a">${esc(answerText(c) || '')}</span><span class="st">${esc(h.set_title)}</span></a></li>`;
    }).join('')}</ul></section>`;
}

function bindLibrary(){
  const input = $('#deckSearch'); if(!input) return;
  const sort = $('#libSort');
  if(sort) sort.addEventListener('change', () => { LIB.sort = sort.value; rerenderLibrary(); });
  let timer = null, seq = 0;
  input.addEventListener('input', () => {
    const q = input.value.trim().toLowerCase(); let visible = 0;
    document.querySelectorAll('#deckGrid .tile[data-title]').forEach(t => { const v = !q || t.dataset.title.includes(q); t.hidden = !v; if(v) visible++; });
    const box = $('#searchResults');
    clearTimeout(timer);
    if(q.length < 2){ box.innerHTML = ''; $('#noDecks').hidden = true; return; }
    const mine = ++seq;
    timer = setTimeout(async () => {
      let html = '', found = 0;
      try{ const res = await api('GET', '/api/search?q=' + encodeURIComponent(input.value.trim())); html = viewSearchResults(res); found = res.cards.length; }
      catch(e){ /* офлайн или ошибка — остаётся фильтр по названиям */ }
      if(mine !== seq) return;
      box.innerHTML = html;
      $('#noDecks').hidden = visible > 0 || found > 0;
    }, 300);
  });
}
function rerenderLibrary(){
  app.innerHTML = `<div class="view">${viewLibrary()}</div>`;
  bindLibrary();
}

/* ---------- колода ---------- */
const CQ = {deckId:null, on:{}, n:{}, random:false, limit:10};
let pendingCustom = null;
let DECK_TAB = 'cards';           // 'cards' | 'summary' | 'map'
let pendingStudy = null;          // {id, ids}: запуск повторения конкретных карточек
// По умолчанию ответы в списке скрыты (чтобы можно было проверять себя); выбор пользователя запоминается.
let HIDE_ANSWERS = (() => { try{ return localStorage.getItem('shalfey-hide-answers') !== '0'; }catch(e){ return true; } })();
let TOOL_OPEN = '';                 // какая панель инструментов колоды раскрыта после перерисовки
const MORE = {on:{def:true,choice:true,stmt:true,tf:true}, n:{def:3,choice:3,stmt:2,tf:2}};
const toolOpen = name => TOOL_OPEN === name ? ' open' : '';

function deckTools(d){
  const folders = [...new Set(userDecks().map(x => x.folder).filter(Boolean))];
  const subjects = SUBJECTS.includes(d.subject) ? SUBJECTS : [d.subject].concat(SUBJECTS);
  const url = d.shareToken ? `${location.origin}/#shared-${d.shareToken}` : '';
  return `<div class="deck-tools">
    <details class="tool"${toolOpen('settings')}><summary class="btn ghost sm">Параметры</summary>
      <form id="deckForm" class="tool-body" novalidate>
        <div class="field"><label class="label" for="dfTitle">Название</label><input type="text" id="dfTitle" maxlength="200" value="${esc(d.title)}"></div>
        <div class="field"><label class="label" for="dfSubject">Предмет</label><select id="dfSubject">${subjects.map(s => `<option${s===d.subject?' selected':''}>${esc(s)}</option>`).join('')}</select></div>
        <div class="field"><label class="label" for="dfFolder">Папка</label><input type="text" id="dfFolder" maxlength="60" list="folderList" value="${esc(d.folder || '')}" placeholder="Например, Школа 10 класс" autocomplete="off">
          <datalist id="folderList">${folders.map(f => `<option value="${esc(f)}">`).join('')}</datalist></div>
        <div class="field"><label class="label" for="dfTags">Теги</label><input type="text" id="dfTags" value="${esc((d.tags || []).join(', '))}" placeholder="через запятую: экзамен, механика" autocomplete="off"></div>
        <div class="row"><button type="submit" class="btn primary sm">Сохранить</button></div>
      </form></details>
    <details class="tool"${toolOpen('share')}><summary class="btn ghost sm">Поделиться${d.shareToken ? ' · ссылка включена' : ''}</summary>
      <div class="tool-body">${d.shareToken
        ? `<p class="muted">Любой, у кого есть ссылка, сможет посмотреть колоду и сохранить себе копию. Ваше имя и прогресс не раскрываются.</p>
           <div class="share-row"><input type="text" id="shareUrl" readonly value="${esc(url)}" aria-label="Публичная ссылка"><button type="button" class="btn soft sm" data-action="share-copy">Копировать</button></div>
           <div class="row"><button type="button" class="btn ghost sm" data-action="share-off">Отключить ссылку</button></div>`
        : `<p class="muted">Создайте публичную ссылку, чтобы поделиться колодой с одногруппниками. Они увидят карточки и карту понятий, но не ваш прогресс.</p>
           <div class="row"><button type="button" class="btn primary sm" data-action="share-on">Создать ссылку</button></div>`}</div></details>
    <details class="tool"${toolOpen('export')}><summary class="btn ghost sm">Экспорт</summary>
      <div class="tool-body"><p class="muted">Скачайте колоду, чтобы учить её в другой программе или сохранить копию.</p>
        <div class="row"><button type="button" class="btn soft sm" data-action="export-set" data-fmt="anki">Anki (.txt)</button>
          <button type="button" class="btn soft sm" data-action="export-set" data-fmt="csv">Таблица (.csv)</button>
          <button type="button" class="btn soft sm" data-action="export-set" data-fmt="json">Копия (.json)</button></div>
        <p class="fine">Anki: «Файл → Импорт», выберите скачанный файл — поля, колода и теги подставятся сами.</p></div></details>
    <details class="tool"${toolOpen('more')}><summary class="btn ghost sm">Догенерировать</summary>
      ${d.summary
        ? `<form id="moreForm" class="tool-body" novalidate>
            <p class="muted">ИИ добавит новые карточки по тому же конспекту, не повторяя уже имеющиеся вопросы.</p>
            <div class="type-list" id="moreTypes">${typeRows(MORE, () => MAX_PER_TYPE, false)}</div>
            <div class="row" style="justify-content:space-between"><span class="muted" id="moreTotal">Всего: ${cardsWord(totalOf(MORE))}</span>
              <button type="submit" class="btn primary sm" id="moreBtn"${totalOf(MORE) ? '' : ' disabled'}>Догенерировать</button></div>
            <p class="fine" id="moreMsg" hidden></p>
          </form>`
        : '<div class="tool-body"><p class="muted">У этой колоды нет сохранённого конспекта, поэтому догенерировать карточки не из чего.</p></div>'}</details>
  </div>`;
}

function cardRow(c, editable, canRegen){
  const s = cardStat(c);
  const status = !s || !s.n ? '<span class="st">новая</span>' : s.last ? '<span class="st ok">знаю</span>' : '<span class="st no">ошибка</span>';
  const actions = editable ? `<span class="card-actions">
      <button type="button" class="icon-sm" data-action="card-edit" data-cid="${c.cid}" aria-label="Редактировать карточку" title="Редактировать">${ICON.edit}</button>
      ${canRegen ? `<button type="button" class="icon-sm" data-action="card-regen" data-cid="${c.cid}" aria-label="Заменить карточку новой от ИИ" title="Заменить новой (прогресс по карточке сбросится)">${ICON.refresh}</button>` : ''}
      <button type="button" class="icon-sm danger" data-action="card-del" data-cid="${c.cid}" aria-label="Удалить карточку" title="Удалить">${ICON.trash}</button>
    </span>` : '';
  const answer = answerText(c) || '';
  const answerCell = HIDE_ANSWERS
    ? `<button type="button" class="a masked" data-action="reveal-answer" data-answer="${esc(answer)}" title="Показать ответ">Показать ответ</button>`
    : `<span class="a">${esc(answer)}</span>`;
  return `<li><span class="tag">${TYPE_LABEL[c.type]}</span><span class="q">${esc(c.q)}</span>${answerCell}${status}${actions}</li>`;
}

// Подпись под конструктором квиза: сколько вопросов будет задано.
function cqTotalText(){
  const pool = totalOf(CQ);
  return CQ.random ? `Будет задано: ${qWord(Math.min(CQ.limit, pool))} из ${pool}` : `Всего: ${qWord(pool)}`;
}
function refreshQuizBuilder(){
  const pool = totalOf(CQ);
  CQ.limit = Math.max(1, Math.min(CQ.limit || 1, pool || 1));
  const limit = $('#cqLimit');
  if(limit){ limit.max = Math.max(1, pool); if(document.activeElement !== limit) limit.value = CQ.limit; }
  const of = $('#cqLimitOf'); if(of) of.textContent = 'из ' + pool;
  $('#cqTotal').textContent = cqTotalText();
  $('#cqStart').disabled = pool === 0;
}

function viewDeck(d){
  const avail = countByType(d.cards);
  if(CQ.deckId !== d.id){ CQ.deckId=d.id; DECK_TAB='cards'; TOOL_OPEN=''; CQ.random=false; TYPES.forEach(t=>{ CQ.on[t]=avail[t]>0; CQ.n[t]=avail[t]||1; }); CQ.limit = Math.min(10, Math.max(1, totalOf(CQ))); }
  if(!d.sid) DECK_TAB = 'cards';   // граф, конспект и инструменты есть только у колод, созданных на сервере
  const learned = deckLearned(d), due = deckDue(d);
  const tabs = d.sid ? `<div class="seg deck-tabs" role="tablist" aria-label="Разделы колоды">
      <button type="button" role="tab" aria-selected="${DECK_TAB==='cards'}" data-action="deck-tab" data-tab="cards">Карточки</button>
      <button type="button" role="tab" aria-selected="${DECK_TAB==='summary'}" data-action="deck-tab" data-tab="summary">Конспект</button>
      <button type="button" role="tab" aria-selected="${DECK_TAB==='map'}" data-action="deck-tab" data-tab="map">Карта понятий</button>
    </div>` : '';
  const cardsTab = `
  <section class="section" style="padding-top:8px">
    <div class="panel">
      <h2 style="margin-bottom:6px">Собрать квиз</h2>
      <p class="muted" style="margin-bottom:16px">Отметьте виды вопросов и укажите, сколько каждого взять из колоды. Сначала попадут вопросы с ошибками и те, которые пора повторить. Чтобы пройти только часть вопросов, включите случайную выборку.</p>
      <div class="type-list" id="cq">${typeRows(CQ, t=>avail[t], true)}</div>
      <label class="tcheck cq-random"><input type="checkbox" id="cqRandom"${CQ.random?' checked':''}><span class="box"></span>
        <span class="tname"><b>Случайная выборка</b><small>Задать только часть вопросов — случайные из отмеченных выше видов</small></span></label>
      <div class="field cq-limit" id="cqLimitRow"${CQ.random?'':' hidden'}>
        <label class="label" for="cqLimit">Сколько вопросов задать</label>
        <span class="row"><input type="number" id="cqLimit" min="1" max="${Math.max(1,totalOf(CQ))}" value="${Math.min(CQ.limit, Math.max(1,totalOf(CQ)))}" inputmode="numeric"><span class="fine" id="cqLimitOf">из ${totalOf(CQ)}</span></span>
      </div>
      <div class="row" style="margin-top:16px;justify-content:space-between">
        <span class="muted" id="cqTotal">${cqTotalText()}</span>
        <button type="button" class="btn primary" data-action="cq-start" id="cqStart"${totalOf(CQ)?'':' disabled'}>Начать квиз</button>
      </div>
    </div>
  </section>
  <section class="section" style="padding-top:12px">
    <div class="section-head"><h2>Карточки</h2>
      <span class="row"><span class="fine">${composition(d.cards)}</span>
        <button type="button" class="btn ghost sm" data-action="toggle-answers" aria-pressed="${HIDE_ANSWERS}">${HIDE_ANSWERS ? 'Показать ответы' : 'Скрыть ответы'}</button>
        ${d.sid ? `<button type="button" class="btn soft sm" data-action="card-add">${ICON.plus} Добавить карточку</button>` : ''}</span></div>
    <ul class="card-list${d.sid ? ' editable' : ''}">
      ${d.cards.map(c => cardRow(c, !!d.sid, !!(d.sid && d.summary))).join('')}
    </ul>
  </section>`;
  return `
  <section class="deck-head">
    <a class="back-link" href="#library">${ICON.left} Мои колоды</a>
    <p class="eyebrow">${esc(d.subject)}</p>
    <h1>${esc(d.title)}</h1>
    <div class="meta-line"><span>${cardsWord(deckCount(d))}</span><span>Источник: ${esc(d.source)}</span><span>Последнее занятие: ${esc(deckLastAt(d)?rel(deckLastAt(d)):'ещё не было')}</span></div>
    ${(d.folder || (d.tags||[]).length) ? `<div class="pills">${d.folder ? `<span class="pill folder">${esc(d.folder)}</span>` : ''}${(d.tags||[]).map(t => `<span class="pill">${esc(t)}</span>`).join('')}</div>` : ''}
    <div class="progress-line"><div class="bar"><span style="width:${pct(deckProgress(d))}"></span></div><span>выучено ${learned} из ${deckCount(d)}</span></div>
    ${isExample(d) ? '<p class="notice">Это пример колоды. Ваш прогресс по ней сохраняется в аккаунте.</p>' : ''}
    ${due ? `<p class="notice due-note">Пора повторить ${cardsWord(due)} — сервис напоминает о карточках через растущие интервалы, чтобы они лучше запоминались.</p>` : ''}
    <div class="row" style="margin-top:8px">
      <a class="btn primary" href="#study-${d.id}">Учить все карточки</a>
      ${due ? `<button type="button" class="btn soft" data-action="study-due">Повторить сейчас (${due})</button>` : ''}
      ${d.sid ? '<button type="button" class="btn danger" data-action="del-deck">Удалить колоду</button>' : ''}
    </div>
    ${d.sid ? deckTools(d) : ''}
    ${tabs}
  </section>
  ${DECK_TAB==='map' ? viewMap(d) : DECK_TAB==='summary' ? viewSummary(d) : cardsTab}`;
}
function bindDeck(d){
  if(DECK_TAB==='map'){ mountGraph($('#graphBox'), d); return; }
  if(DECK_TAB==='summary') return;
  const avail = countByType(d.cards);
  const root = $('#cq');
  if(root) bindTypeRows(root, CQ, t=>avail[t], refreshQuizBuilder);
  const rnd = $('#cqRandom'), limit = $('#cqLimit');
  if(rnd) rnd.addEventListener('change', () => {
    CQ.random = rnd.checked;
    $('#cqLimitRow').hidden = !CQ.random;
    refreshQuizBuilder();
  });
  if(limit){
    limit.addEventListener('input', () => { const v = parseInt(limit.value, 10); if(!isNaN(v)){ CQ.limit = v; $('#cqTotal').textContent = cqTotalText(); } });
    limit.addEventListener('change', () => { CQ.limit = parseInt(limit.value, 10) || 1; refreshQuizBuilder(); });
  }
  if(!d.sid) return;

  const form = $('#deckForm');
  if(form) form.addEventListener('submit', async e => {
    e.preventDefault();
    const tags = $('#dfTags').value.split(',').map(s => s.trim()).filter(Boolean);
    try{
      await api('PATCH', '/api/sets/' + d.sid, {title: $('#dfTitle').value.trim() || d.title, subject: $('#dfSubject').value,
        folder: $('#dfFolder').value.trim(), tags});
      await loadSets(); await loadSetDetail(d.sid);
      TOOL_OPEN = 'settings'; rerenderDeck(); toast('Параметры колоды сохранены');
    }catch(ex){ toast(ex.message); }
  });

  const more = $('#moreForm');
  if(more){
    const refresh = () => { const n = totalOf(MORE); $('#moreTotal').textContent = 'Всего: ' + cardsWord(n); $('#moreBtn').disabled = n === 0; };
    bindTypeRows($('#moreTypes'), MORE, () => MAX_PER_TYPE, refresh);
    more.addEventListener('submit', async e => {
      e.preventDefault();
      const btn = $('#moreBtn'), msg = $('#moreMsg');
      const counts = {}; TYPES.forEach(t => counts[t] = MORE.on[t] ? MORE.n[t] : 0);
      btn.disabled = true; btn.textContent = 'Генерируем…'; msg.hidden = true;
      try{
        const res = await api('POST', '/api/sets/' + d.sid + '/more', {counts});
        await loadSets(); await loadSetDetail(d.sid);
        TOOL_OPEN = 'more'; rerenderDeck();
        toast(res.partial ? `Добавлено карточек: ${res.cards.length} — генерация остановилась из-за ошибок ИИ`
          : `Добавлено карточек: ${res.cards.length}` + (res.short && res.short.length ? ' (меньше, чем просили)' : ''));
      }catch(ex){ msg.textContent = ex.message; msg.style.color = 'var(--bad)'; msg.hidden = false; btn.disabled = false; btn.textContent = 'Догенерировать'; }
    });
  }
}
function rerenderDeck(){
  const d = deckById(CQ.deckId); if(!d) return;
  app.innerHTML = `<div class="view">${viewDeck(d)}</div>`;
  bindDeck(d);
}

/* ---------- редактор карточки ---------- */
function cardFormFields(type, c){
  const radio = (name, items, checked) => `<div class="radio-row" role="radiogroup">${items.map(([v,l]) =>
    `<label><input type="radio" name="${name}" value="${v}"${String(checked)===String(v)?' checked':''}>${l}</label>`).join('')}</div>`;
  if(type==='def') return `<div class="field"><label class="label" for="cfA">Ответ</label><textarea id="cfA" rows="3" maxlength="4000">${esc(c.a || '')}</textarea></div>`;
  if(type==='tf') return `<div class="field"><span class="label">Утверждение верно?</span>${radio('cfTruth', [['1','Верно'],['0','Неверно']], c.truth===false ? '0' : '1')}</div>`;
  const options = c.options || [];
  const rows = Math.max(4, options.length);
  return `<div class="field"><span class="label">Варианты — отметьте верный</span>${Array.from({length:rows}, (_, i) =>
    `<label class="opt-edit"><input type="radio" name="cfCorrect" value="${i}"${(c.correct ?? 0)===i?' checked':''} aria-label="Верный вариант ${i+1}">
     <input type="text" class="cf-opt" maxlength="500" value="${esc(options[i] || '')}" placeholder="Вариант ${i+1}${i<2?'':' (необязательно)'}"></label>`).join('')}</div>`;
}
function cardFormHtml(type, c, editing){
  const typeField = editing
    ? `<p class="fine">${TYPE_LABEL[type]}. Если изменить вопрос или ответ, прогресс по карточке сбросится.</p>`
    : `<div class="field"><label class="label" for="cfType">Вид карточки</label><select id="cfType">${TYPES.map(t => `<option value="${t}"${t===type?' selected':''}>${TYPE_LABEL[t]}</option>`).join('')}</select></div>`;
  return `<form id="cardForm" class="card-form" novalidate>
    <h2 id="cdTitle">${editing ? 'Редактировать карточку' : 'Новая карточка'}</h2>
    ${typeField}
    <div class="field"><label class="label" for="cfQ">Вопрос</label><textarea id="cfQ" rows="2" maxlength="2000">${esc(c.q || '')}</textarea></div>
    ${cardFormFields(type, c)}
    <div class="field"><label class="label" for="cfWhy">Пояснение${type==='stmt' ? '' : ' (необязательно)'}</label><textarea id="cfWhy" rows="2" maxlength="4000">${esc(c.why || '')}</textarea></div>
    <p class="fine" id="cfErr" style="color:var(--bad)" role="alert" hidden></p>
    <div class="row"><button type="submit" class="btn primary" id="cfSave">Сохранить</button><button type="button" class="btn ghost" data-action="dialog-close">Отмена</button></div>
  </form>`;
}
function openCardEditor(d, card){
  const dlg = $('#cardDialog');
  if(!dlg || !dlg.showModal){ toast('Этот браузер не поддерживает редактор карточек'); return; }
  const editing = !!card;
  let type = editing ? card.type : 'def';
  const draft = editing ? Object.assign({}, card) : {};
  const paint = () => {
    dlg.innerHTML = cardFormHtml(type, draft, editing);
    const sel = $('#cfType');
    if(sel) sel.addEventListener('change', () => {   // при смене вида сохраняем введённые вопрос и пояснение
      draft.q = $('#cfQ').value; draft.why = $('#cfWhy').value; type = sel.value; paint(); $('#cfQ').focus();
    });
    $('#cardForm').addEventListener('submit', async e => {
      e.preventDefault();
      const err = $('#cfErr'), btn = $('#cfSave'); err.hidden = true;
      const body = {type, q: $('#cfQ').value.trim(), why: $('#cfWhy').value.trim() || null};
      if(type==='def') body.a = $('#cfA').value.trim();
      else if(type==='tf') body.truth = document.querySelector('input[name=cfTruth]:checked').value === '1';
      else {
        const picked = +document.querySelector('input[name=cfCorrect]:checked').value;
        const all = [...dlg.querySelectorAll('.cf-opt')].map(i => i.value.trim());
        if(!all[picked]){ err.textContent = 'Выбран пустой вариант — отметьте заполненный верный ответ'; err.hidden = false; return; }
        body.options = all.filter(Boolean);
        body.correct = all.slice(0, picked).filter(Boolean).length;   // индекс среди непустых вариантов
      }
      btn.disabled = true;
      try{
        if(editing) await api('PATCH', '/api/cards/' + card.cid, body);
        else await api('POST', '/api/sets/' + d.sid + '/cards', body);
        dlg.close();
        await loadSets(); await loadSetDetail(d.sid); rerenderDeck();
        toast(editing ? 'Карточка сохранена' : 'Карточка добавлена');
      }catch(ex){ err.textContent = ex.message; err.hidden = false; btn.disabled = false; }
    });
  };
  paint();
  dlg.showModal();
  $('#cfQ').focus();
}

// Действие над карточкой с подтверждением вторым нажатием (чтобы не удалить случайно).
function armOrRun(button, label, run){
  if(!button.classList.contains('armed')){
    const original = button.innerHTML;
    button.classList.add('armed'); button.textContent = label;
    setTimeout(() => { if(button.isConnected && button.classList.contains('armed')){ button.classList.remove('armed'); button.innerHTML = original; } }, 4000);
    return;
  }
  run();
}

/* ---------- конспект и карта понятий ---------- */
const NODE_TYPE_LABEL = {Concept:'Понятие', Formula:'Формула', Quantity:'Величина', Definition:'Определение'};
const REL_LABEL = {RELATES_TO:'связано с', DEFINED_AS:'определяется как', PART_OF:'является частью', MEASURED_IN:'измеряется в', EQUAL_TO:'равно',
  CAUSES:'приводит к', EXAMPLE_OF:'является примером', USED_IN:'используется в'};

// Минимальный и безопасный разбор Markdown: текст сначала экранируется, затем размечаются
// заголовки, маркированные списки и **жирный**. Остальное остаётся обычным текстом.
function miniMd(text){
  const inline = s => esc(s).replace(/\*\*(.+?)\*\*/g,'<strong>$1</strong>');
  const out = []; let list = false, para = [];
  const flushPara = () => { if(para.length){ out.push('<p>'+para.map(inline).join('<br>')+'</p>'); para = []; } };
  const closeList = () => { if(list){ out.push('</ul>'); list = false; } };
  String(text||'').split(/\r?\n/).forEach(raw=>{
    const line = raw.trimEnd();
    let m;
    if(!line.trim()){ flushPara(); closeList(); }
    else if((m = line.match(/^\s*#{1,4}\s+(.*)$/))){ flushPara(); closeList(); out.push('<h4>'+inline(m[1])+'</h4>'); }
    else if((m = line.match(/^\s*[-*•]\s+(.*)$/))){ flushPara(); if(!list){ out.push('<ul>'); list = true; } out.push('<li>'+inline(m[1])+'</li>'); }
    else { closeList(); para.push(line); }
  });
  flushPara(); closeList();
  return out.join('');
}

function weakBlock(d){
  const weak = d.sid ? weakSpots(d) : [];
  if(!weak.length) return '';
  const total = new Set(weak.flatMap(x => x.m.cards.map(c => c.id))).size;
  return `<div class="weak-spots"><h3>Слабые места</h3>
    <div class="chips">${weak.map(x => `<button type="button" class="chip-btn" data-action="graph-focus" data-id="${esc(x.n.id)}">${esc(x.n.label)} · ошибок: ${x.m.bad}</button>`).join('')}</div>
    <button type="button" class="btn soft sm" data-action="study-weak">Повторить слабые места (${total})</button></div>`;
}

// Разметка карты без обёртки: используется и на вкладке колоды, и на шаге настройки перед созданием карточек.
function graphPanel(d){
  const nodes = (d.graph && d.graph.nodes) || [];
  if(!nodes.length) return '<p class="muted">Для этой колоды карта понятий не построена.</p>';
  const progress = d.cards && d.cards.length > 0;
  return `
    <div class="graph-box big" id="graphBox"></div>
    <div class="graph-tools">
      <span class="fine">Колесо мыши — масштаб, перетаскивание фона — сдвиг, понятия можно двигать. Названия проявляются при приближении.</span>
      <span class="row"><button type="button" class="btn ghost sm" data-action="graph-zoom" data-z="in" aria-label="Приблизить">+</button>
      <button type="button" class="btn ghost sm" data-action="graph-zoom" data-z="out" aria-label="Отдалить">−</button>
      <button type="button" class="btn ghost sm" data-action="graph-zoom" data-z="reset">Вписать</button></span>
    </div>
    <div class="graph-legend" aria-hidden="true">
      <span><i class="lg-shape circle"></i>понятие / определение</span><span><i class="lg-shape square"></i>формула</span><span><i class="lg-shape diamond"></i>величина</span>
      ${progress ? '<span><i class="lg-dot good"></i>освоено</span><span><i class="lg-dot mid"></i>частично</span><span><i class="lg-dot bad"></i>ошибки</span><span><i class="lg-dot none"></i>не изучалось</span>' : ''}
    </div>
    <div class="graph-info" id="graphInfo" aria-live="polite">${progress ? 'Цвет показывает ваш прогресс по карточкам, относящимся к понятию. ' : ''}Нажмите на понятие, чтобы увидеть его связи.</div>
    ${weakBlock(d)}`;
}

function viewMap(d){
  const nodes = (d.graph && d.graph.nodes) || [], edges = (d.graph && d.graph.edges) || [];
  return `
  <section class="section" style="padding-top:12px">
    <div class="panel map-panel">
      <div class="section-head" style="margin-bottom:12px"><h2 style="margin:0">Карта понятий</h2><span class="fine">${nodes.length} ${plural(nodes.length,'понятие','понятия','понятий')} · ${edges.length} ${plural(edges.length,'связь','связи','связей')}</span></div>
      ${graphPanel(d)}
    </div>
  </section>`;
}

function viewSummary(d){
  const words = (d.summary || '').split(/\s+/).filter(Boolean).length;
  return `
  <section class="section" style="padding-top:12px">
    <div class="panel">
      <div class="section-head" style="margin-bottom:12px"><h2 style="margin:0">Конспект</h2>${words ? `<span class="fine">${words} ${plural(words,'слово','слова','слов')}</span>` : ''}</div>
      ${d.summary ? `<div class="summary-text full">${miniMd(d.summary)}</div>` : '<p class="muted">Текст конспекта для этой колоды не сохранён.</p>'}
    </div>
  </section>`;
}

// Карточки, относящиеся к понятию: по связям, которые проставил ИИ при создании (concepts);
// у старых колод таких связей нет — тогда ищем упоминание названия понятия в тексте карточек.
function nodeCards(d, node){
  if(d.cards.some(c => c.concepts && c.concepts.length)) return d.cards.filter(c => (c.concepts || []).includes(node.id));
  const key = String(node.label || '').toLowerCase().trim();
  if(key.length < 3) return [];
  return d.cards.filter(c => [c.q, c.a, c.why].concat(c.options || []).join(' ').toLowerCase().includes(key));
}
function nodeMastery(d, node){
  const cards = nodeCards(d, node);
  const res = {cards, linked:cards.length, seen:0, good:0, bad:0, state:'none'};
  cards.forEach(c => {
    const s = cardStat(c); if(!s || !s.n) return;
    res.seen++; if(s.last) res.good++; else res.bad++;
  });
  if(res.seen){ const r = res.good/res.seen; res.state = r>=.8 ? 'good' : r<=.4 ? 'bad' : 'mid'; }
  return res;
}
function weakSpots(d){
  return ((d.graph && d.graph.nodes) || []).map(n => ({n, m:nodeMastery(d, n)}))
    .filter(x => x.m.seen && (x.m.state==='bad' || x.m.state==='mid'))
    .sort((a,b) => b.m.bad - a.m.bad || a.m.good/a.m.seen - b.m.good/b.m.seen).slice(0, 6);
}

let GRAPH_VIEW = null;   // текущий граф: окно просмотра и действия (масштаб, выбор)
function layoutGraph(nodes, edges, W, H){
  // Силовая раскладка Фрухтермана — Рейнгольда (узлы отталкиваются, связанные притягиваются),
  // затем проход «разведения»: узлы не ближе минимального расстояния, чтобы фигуры и подписи не слипались.
  const N = nodes.length;
  const R = Math.min(W, H) * 0.38;
  nodes.forEach((n, i) => { const a = 2*Math.PI*i/N; n.x = W/2 + Math.cos(a)*R; n.y = H/2 + Math.sin(a)*R*0.8; });
  if(N < 2) return;
  const index = new Map(nodes.map((n, i) => [n.id, i]));
  const links = edges.map(e => [index.get(e.source), index.get(e.target)]).filter(([a, b]) => a !== undefined && b !== undefined);
  const K = Math.sqrt(W*H/N) * 0.9;
  const ITER = 420;
  for(let it = 0; it < ITER; it++){
    const temp = 34*(1 - it/ITER) + 0.5;
    const dx = new Array(N).fill(0), dy = new Array(N).fill(0);
    for(let i = 0; i < N; i++) for(let j = i + 1; j < N; j++){
      const vx = nodes[i].x - nodes[j].x, vy = nodes[i].y - nodes[j].y, dist = Math.hypot(vx, vy) || 0.01;
      const f = K*K/dist/dist;
      dx[i] += vx*f; dy[i] += vy*f; dx[j] -= vx*f; dy[j] -= vy*f;
    }
    links.forEach(([a, b]) => {
      const vx = nodes[a].x - nodes[b].x, vy = nodes[a].y - nodes[b].y, dist = Math.hypot(vx, vy) || 0.01;
      const f = dist/K;
      dx[a] -= vx*f; dy[a] -= vy*f; dx[b] += vx*f; dy[b] += vy*f;
    });
    for(let i = 0; i < N; i++){
      dx[i] += (W/2 - nodes[i].x)*0.05; dy[i] += (H/2 - nodes[i].y)*0.05;
      const len = Math.hypot(dx[i], dy[i]) || 0.01, lim = Math.min(len, temp);
      nodes[i].x = Math.max(70, Math.min(W - 70, nodes[i].x + dx[i]/len*lim));
      nodes[i].y = Math.max(60, Math.min(H - 60, nodes[i].y + dy[i]/len*lim));
    }
  }
  for(let pass = 0; pass < 80; pass++){
    let moved = false;
    for(let i = 0; i < N; i++) for(let j = i + 1; j < N; j++){
      const min = nodes[i].r + nodes[j].r + 46;
      let vx = nodes[j].x - nodes[i].x, vy = nodes[j].y - nodes[i].y, dist = Math.hypot(vx, vy);
      if(dist >= min) continue;
      if(dist < 0.01){ vx = Math.random() - .5; vy = Math.random() - .5; dist = Math.hypot(vx, vy); }
      const push = (min - dist)/2 + 0.5;
      nodes[i].x -= vx/dist*push; nodes[i].y -= vy/dist*push; nodes[j].x += vx/dist*push; nodes[j].y += vy/dist*push;
      moved = true;
    }
    if(!moved) break;
  }
}

function mountGraph(box, d){
  if(!box) return;
  const W = 1200, H = 760;
  const rawNodes = (d.graph && d.graph.nodes) || [];
  const nodes = rawNodes.map(n => ({...n}));
  const ids = new Set(nodes.map(n => n.id));
  const edges = ((d.graph && d.graph.edges) || []).filter(e => ids.has(e.source) && ids.has(e.target));
  const deg = {};
  edges.forEach(e => { deg[e.source] = (deg[e.source]||0) + 1; deg[e.target] = (deg[e.target]||0) + 1; });
  const hasProgress = !!(d.cards && d.cards.length);
  nodes.forEach(n => {
    n.deg = deg[n.id] || 0;
    n.r = 9 + Math.min(8, n.deg * 1.2);                      // чем больше связей, тем крупнее узел
    n.m = nodeMastery(d, n);
    n.short = n.label.length > 32 ? n.label.slice(0, 31) + '…' : n.label;
  });
  layoutGraph(nodes, edges, W, H);
  const byId = new Map(nodes.map(n => [n.id, n]));
  const shape = n => n.type==='Formula' ? `<rect x="${-n.r*.9}" y="${-n.r*.9}" width="${n.r*1.8}" height="${n.r*1.8}" rx="4"/>`
                  : n.type==='Quantity' ? `<path d="M0,${-n.r*1.25} L${n.r*1.25},0 L0,${n.r*1.25} L${-n.r*1.25},0 Z"/>`
                  : `<circle r="${n.r}"/>`;

  box.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Карта понятий">
    <defs><marker id="garrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" style="fill:var(--muted)"/></marker></defs>
    <g>${edges.map((e, i) => `<line class="ge" data-i="${i}"><title>${esc(byId.get(e.source).label)} — ${esc(REL_LABEL[e.relation]||e.relation)} — ${esc(byId.get(e.target).label)}</title></line>`).join('')}</g>
    <g>${nodes.map(n => `<g class="gn t-${esc(n.type)} m-${n.m.state}" data-id="${esc(n.id)}" tabindex="0" role="button" aria-label="${esc(n.label)}">${shape(n)}<text>${esc(n.short)}</text><title>${esc(n.label)}</title></g>`).join('')}</g>
  </svg>`;
  const svg = box.querySelector('svg');
  const lineEls = [...svg.querySelectorAll('.ge')];
  const nodeEls = new Map([...svg.querySelectorAll('.gn')].map(g => [g.dataset.id, g]));

  // --- окно просмотра: сначала вписываем весь граф
  function fit(){
    // Поля с запасом: подписи шире своих узлов (до ~250 px), и крайние не должны обрезаться краем карты.
    const padX = 150, padY = 95;
    const xs = nodes.map(n => n.x), ys = nodes.map(n => n.y);
    const minx = Math.min(...xs) - padX, maxx = Math.max(...xs) + padX, miny = Math.min(...ys) - padY, maxy = Math.max(...ys) + padY;
    let vw = Math.max(maxx - minx, 300), vh = Math.max(maxy - miny, 200);
    const ar = W/H;
    if(vw/vh > ar) vh = vw/ar; else vw = vh*ar;
    return {x:(minx + maxx)/2 - vw/2, y:(miny + maxy)/2 - vh/2, w:vw, h:vh};
  }
  const home = fit();
  const view = GRAPH_VIEW = {...home, home, W, H};
  const pxPerUnit = () => { const r = svg.getBoundingClientRect(); return Math.min(r.width/view.w, r.height/view.h) || 1; };

  // --- подписи: постоянный размер на экране; показываются только те, что не налезают друг на друга и на узлы
  let selected = null, neighbours = new Set(), raf = 0;
  const overlap = (a, b) => a.x < b.x + b.w + 4 && b.x < a.x + a.w + 4 && a.y < b.y + b.h + 2 && b.y < a.y + a.h + 2;
  function updateLabels(){
    raf = 0;
    const k = pxPerUnit(), fs = 13/k;
    const priority = n => n.id === selected ? 1e7 : neighbours.has(n.id) ? 1e6 : n.deg*100 + (n.m.state==='bad' ? 50 : 0) - n.short.length;
    const shapes = nodes.map(n => ({id:n.id, x:(n.x - view.x - n.r*1.25)*k, y:(n.y - view.y - n.r*1.25)*k, w:n.r*2.5*k, h:n.r*2.5*k}));
    const placed = [];
    nodes.slice().sort((a, b) => priority(b) - priority(a)).forEach(n => {
      const w = n.short.length*7.4 + 8, h = 18;
      const rect = {x:(n.x - view.x)*k - w/2, y:(n.y - view.y + n.r*1.25)*k + 3, w, h};
      const forced = n.id === selected;   // выбранное понятие подписано всегда; соседи — с приоритетом, но без наложений
      const clash = placed.some(r => overlap(r, rect)) || shapes.some(s => s.id !== n.id && overlap(s, rect));
      const visible = forced || !clash;
      if(visible) placed.push(rect);
      const el = nodeEls.get(n.id), text = el.querySelector('text');
      el.classList.toggle('lbl-off', !visible);
      text.style.fontSize = fs + 'px';
      text.style.strokeWidth = (4*fs/13) + 'px';
      text.setAttribute('y', n.r*1.25 + 4/k + fs*0.82);
    });
  }
  const scheduleLabels = () => { if(!raf) raf = requestAnimationFrame(updateLabels); };
  const applyView = () => { svg.setAttribute('viewBox', `${view.x} ${view.y} ${view.w} ${view.h}`); scheduleLabels(); };

  const placeEdge = (line, e) => {
    const a = byId.get(e.source), b = byId.get(e.target);
    const vx = b.x - a.x, vy = b.y - a.y, len = Math.hypot(vx, vy) || 1;
    const oa = a.r*1.25 + 2, ob = b.r*1.25 + 4;
    line.setAttribute('x1', a.x + vx/len*oa); line.setAttribute('y1', a.y + vy/len*oa);
    line.setAttribute('x2', b.x - vx/len*ob); line.setAttribute('y2', b.y - vy/len*ob);
  };
  const placeNode = n => nodeEls.get(n.id).setAttribute('transform', `translate(${n.x.toFixed(1)},${n.y.toFixed(1)})`);
  nodes.forEach(placeNode); edges.forEach((e, i) => placeEdge(lineEls[i], e));
  applyView();

  const info = $('#graphInfo');
  const MASTERY_TEXT = {good:'освоено', mid:'освоено частично', bad:'есть ошибки', none:'пока не изучалось'};
  function select(id){
    selected = id;
    const nb = new Set([id]);
    edges.forEach((e, i) => {
      const on = e.source === id || e.target === id;
      if(on){ nb.add(e.source); nb.add(e.target); }
      lineEls[i].classList.toggle('hl', on);
      lineEls[i].classList.toggle('dim', !!id && !on);
    });
    neighbours = new Set([...nb].filter(x => x !== id));
    nodeEls.forEach((g, nid) => { g.classList.toggle('sel', nid === id); g.classList.toggle('dim', !!id && !nb.has(nid)); });
    scheduleLabels();
    if(!id){ if(info) info.textContent = (hasProgress ? 'Цвет показывает ваш прогресс по карточкам, относящимся к понятию. ' : '') + 'Нажмите на понятие, чтобы увидеть его связи.'; return; }
    if(!info) return;
    const n = byId.get(id), m = n.m;
    const rel = edges.filter(e => e.source === id || e.target === id).map(e => {
      const out = e.source === id, other = byId.get(out ? e.target : e.source);
      return `<li>${out ? esc(REL_LABEL[e.relation]||e.relation) : 'обратная связь: '+esc(REL_LABEL[e.relation]||e.relation)} <b>${esc(other.label)}</b></li>`;
    }).join('');
    info.innerHTML = `<b>${esc(n.label)}</b> <span class="fine">${esc(NODE_TYPE_LABEL[n.type]||n.type)}${hasProgress ? ' · '+MASTERY_TEXT[m.state] : ''}${m.linked ? ` · карточек с этим понятием: ${m.linked}` : ''}</span>
      ${rel ? `<ul>${rel}</ul>` : '<p class="fine">У этого понятия нет связей.</p>'}
      ${d.sid && m.linked ? `<button type="button" class="btn soft sm" data-action="study-node" data-ids="${esc(m.cards.map(c => c.id).join(','))}">Учить карточки по понятию (${m.linked})</button>` : ''}`;
  }

  // --- перетаскивание узлов и сдвиг фона; короткое нажатие без движения — выбор понятия
  let drag = null;
  const toSvg = e => { const pt = svg.createSVGPoint(); pt.x = e.clientX; pt.y = e.clientY; return pt.matrixTransform(svg.getScreenCTM().inverse()); };
  svg.addEventListener('pointerdown', e => {
    const g = e.target.closest('.gn');
    const pt = toSvg(e);
    drag = {id: g ? g.dataset.id : null, sx: e.clientX, sy: e.clientY, moved: false, vx: view.x, vy: view.y};
    svg.setPointerCapture(e.pointerId);
    svg.classList.add('grabbing');
  });
  svg.addEventListener('pointermove', e => {
    if(!drag) return;
    if(Math.hypot(e.clientX - drag.sx, e.clientY - drag.sy) > 3) drag.moved = true;
    if(!drag.moved) return;
    if(drag.id){
      const pt = toSvg(e), n = byId.get(drag.id);
      n.x = pt.x; n.y = pt.y; placeNode(n);
      edges.forEach((ed, i) => { if(ed.source === n.id || ed.target === n.id) placeEdge(lineEls[i], ed); });
      scheduleLabels();
    } else {
      const k = 1/pxPerUnit();   // фон сдвигаем в экранных пикселях → единицы холста
      view.x = drag.vx - (e.clientX - drag.sx)*k; view.y = drag.vy - (e.clientY - drag.sy)*k; applyView();
    }
  });
  svg.addEventListener('pointerup', () => {
    if(!drag) return;
    const wasClick = !drag.moved, id = drag.id;
    drag = null; svg.classList.remove('grabbing');
    if(wasClick) select(id && id !== selected ? id : null);
  });
  svg.addEventListener('pointercancel', () => { drag = null; svg.classList.remove('grabbing'); });
  svg.addEventListener('keydown', e => {
    const g = e.target.closest && e.target.closest('.gn');
    if(g && (e.key === 'Enter' || e.key === ' ')){ e.preventDefault(); select(g.dataset.id !== selected ? g.dataset.id : null); }
  });
  // На большой карте колесо мыши масштабирует сразу (страница при этом не прокручивается).
  svg.addEventListener('wheel', e => { e.preventDefault(); zoomGraph(e.deltaY > 0 ? 'out' : 'in', toSvg(e), Math.exp(Math.min(Math.abs(e.deltaY), 240)*0.0016)); }, {passive:false});
  view.apply = applyView;
  view.select = select;
  view.reset = () => { Object.assign(view, view.home); applyView(); };
  window.addEventListener('resize', scheduleLabels, {once:true});
}
function zoomGraph(kind, at, factor){
  const v = GRAPH_VIEW; if(!v || !v.apply) return;
  if(kind === 'reset'){ v.reset(); return; }
  const f = kind === 'in' ? 1/(factor || 1.25) : (factor || 1.25);
  const minW = v.home.w/14, maxW = v.home.w*2;
  const nw = Math.max(minW, Math.min(maxW, v.w*f)), nh = nw*v.h/v.w;
  const cx = at ? at.x : v.x + v.w/2, cy = at ? at.y : v.y + v.h/2;
  v.x = cx - (cx - v.x)*nw/v.w; v.y = cy - (cy - v.y)*nh/v.h; v.w = nw; v.h = nh;
  v.apply();
}


let S = null;
const cur = () => S.cards[S.i];
function orderCards(list){
  let a = list.slice();
  if(DB.settings.shuffle) shuffle(a);
  if(DB.settings.mistakes){
    const rank = c => { const s=cardStat(c); return !s ? 1 : s.last ? 2 : 0; };
    a = a.map((c,i)=>({c,i})).sort((x,y)=>rank(x.c)-rank(y.c) || x.i-y.i).map(x=>x.c);
  }
  return a;
}
// Отбор карточек без участия сервера: демо-колоды и офлайн-режим.
function pickLocalCards(d, mode, opt){
  let cards = d.cards.slice();
  if(mode==='quiz' && !opt.counts) cards = cards.filter(c=>c.type!=='def');
  if(opt.ids) cards = cards.filter(c=>opt.ids.includes(c.id));
  cards = opt.random ? shuffle(cards) : orderCards(cards);   // случайная выборка — без приоритета ошибок
  if(opt.counts){
    const left = Object.assign({}, opt.counts);
    cards = cards.filter(c => (left[c.type]||0) > 0 && (left[c.type]--, true));
  }
  if(opt.limit && cards.length > opt.limit) cards = opt.random ? shuffle(cards).slice(0, opt.limit) : cards.slice(0, opt.limit);
  return cards;
}
const newSession = (deck, mode, cards, opt) => ({deck, mode, cards, opt: opt || {}, i:0, flipped:false, seen:false,
  answered:false, results:[], saved:false, activeMs:0, lastTick:Date.now(), verdict:null, typed:''});

async function startStudy(id, mode, opt){
  opt = opt || {};
  persistSession();   // предыдущее занятие, прерванное на полпути, не должно потеряться
  let d = deckById(id);
  if(!d){ location.hash='library'; return; }

  if(d.sid){
    // Порядок и состав берёт сервер: он знает ошибки и расписание повторений. Пустой counts — все карточки.
    let cards;
    try{
      const data = await api('POST','/api/sets/'+d.sid+'/quiz',{counts: opt.counts || {}, random: !!opt.random, limit: opt.limit || undefined});
      cards = data.cards.map(mapCard);
      if(opt.ids) cards = cards.filter(c=>opt.ids.includes(c.id));
    }catch(e){
      if(!e.offline){ toast(e.message); location.hash='deck-'+d.id; return; }
      // Сети нет: собираем занятие из ранее загруженных карточек (колода лежит в кэше service worker).
      if(!d.cards.length){ await loadSetDetail(d.sid); d = deckById(id) || d; }
      if(!d.cards.length){ toast('Колода не сохранена на устройстве — откройте её, когда будет сеть'); location.hash='library'; return; }
      cards = pickLocalCards(d, mode, opt);
      toast('Нет сети — занятие идёт офлайн, прогресс отправится позже');
    }
    if(!cards.length){ toast('В этой колоде пока нет карточек'); location.hash='deck-'+d.id; return; }
    S = newSession(d, mode, cards, opt);
    renderStudy();
    return;
  }

  const cards = pickLocalCards(d, mode, opt);
  if(!cards.length){ toast('В этой колоде пока нет карточек'); location.hash='deck-'+d.id; return; }
  S = newSession(d, mode, cards, opt);
  renderStudy();
}

// Повторение «на сегодня»: карточки из всех колод, у которых подошёл срок. preset — заранее готовый список (повтор ошибок).
async function startReview(preset){
  persistSession();
  let cards = preset;
  if(!cards){
    let data;
    try{ data = await api('GET','/api/review/today?limit=50'); }
    catch(e){ toast(e.offline ? 'Повторение по всем колодам доступно при подключении к сети' : e.message); location.hash='home'; return; }
    cards = data.cards.map(c => Object.assign(mapCard(c), {setId:c.set_id, setTitle:c.set_title}));
  }
  if(!cards.length){ toast('Сейчас нечего повторять'); location.hash='home'; return; }
  const deck = {id:'review', review:true, title:'Повторение на сегодня', subject:'Все колоды', source:'', cards:[]};
  S = newSession(deck, 'review', cards, {});
  renderStudy();
}
// Активное время занятия: паузы дольше двух минут (вкладку бросили) не учитываются.
function tickActive(){
  if(!S) return;
  const now = Date.now();
  S.activeMs += Math.min(now - S.lastTick, 120000);
  S.lastTick = now;
}

const faceHead = (label, c) =>
  `<div class="face-head"><span class="tag">${label}</span><span class="subj">${esc((c && c.setTitle) || S.deck.subject)}</span></div>`;
const typedEnabled = c => !!(c && c.type==='def' && c.cid && ME && ME.settings && ME.settings.typed && navigator.onLine !== false);

// Оборотная сторона определения; после текстовой проверки к ней добавляются ответ студента и вердикт ИИ.
function defBack(c){
  const v = S.verdict;
  return `${faceHead('Ответ', c)}<p class="answer">${esc(c.a)}</p>
    ${S.typed ? `<p class="typed-echo"><span class="fine">Ваш ответ:</span> ${esc(S.typed)}</p>` : ''}
    ${v ? `<p class="grade ${v.correct?'ok':'no'}"><b>${v.correct?'Похоже, верно':'Похоже, неверно'}</b>${v.feedback ? ' — '+esc(v.feedback) : ''}${v.method==='fallback' ? ' <span class="fine">(проверка без ИИ, приблизительная)</span>' : ''}</p>` : ''}
    <p class="hint">Оцените себя кнопками ниже</p>`;
}

function renderStudy(){
  if(S.i >= S.cards.length) return renderResults();
  const c = cur(), n = S.cards.length;
  S.flipped=false; S.seen=false; S.answered=false; S.verdict=null; S.typed=''; S.checking=false;
  let front, back='';
  if(c.type==='def'){
    front = typedEnabled(c)
      ? `${faceHead('Определение', c)}<p class="prompt">${esc(c.q)}</p>
         <div class="typed"><label class="label" for="typedAnswer">Ваш ответ</label>
         <textarea id="typedAnswer" rows="3" maxlength="1000" placeholder="Напишите определение своими словами"></textarea></div>`
      : `${faceHead('Определение', c)}<p class="prompt">${esc(c.q)}</p><p class="hint">Вспомните ответ и нажмите на карточку</p>`;
    back = defBack(c);
  } else {
    const two = c.type==='tf' || c.type==='yn';
    front = `${faceHead(TYPE_LABEL[c.type], c)}<p class="prompt">${esc(c.q)}</p>
      <div class="options${two?' tf':''}">${optionsOf(c).map((o,i)=>`<button type="button" class="opt" data-action="pick" data-i="${i}"><kbd>${i+1}</kbd><span>${esc(o)}</span></button>`).join('')}</div>`;
  }
  const modeLabel = S.mode==='quiz' ? ' · квиз' : S.mode==='review' ? ' · повторение' : '';
  app.innerHTML = `<div class="view"><section class="study">
    <div class="study-top">
      <a class="back-link" href="${S.deck.review ? '#home' : '#deck-'+S.deck.id}">${ICON.left} ${esc(S.deck.title)}${modeLabel}</a>
      <span class="counter">${S.i+1} / ${n}</span>
    </div>
    <div class="bar"><span style="width:${(S.i/n*100).toFixed(1)}%"></span></div>
    <div class="flip" id="card" aria-live="polite">
      <div class="flip-inner">
        <div class="face front">${front}</div>
        <div class="face back" id="backFace">${back}</div>
      </div>
    </div>
    <div class="study-controls" id="controls"></div>
    <p class="keys">${typedEnabled(c) ? 'Ctrl + Enter — проверить ответ' : 'Пробел — перевернуть · 1–4 — ответить · Enter — дальше'}</p>
  </section></div>`;
  renderControls();
  if(typedEnabled(c)){ const ta = $('#typedAnswer'); if(ta) ta.focus(); }
}

function renderControls(){
  const el = $('#controls'); if(!el) return;
  const c = cur();
  if(c.type==='def'){
    if(S.seen){
      const hint = S.verdict ? S.verdict.correct : null;   // ИИ подсказывает, какую оценку выбрать, но решает пользователь
      el.innerHTML = `<button type="button" class="btn ${hint===false ? 'bad' : hint===true ? 'ghost' : 'bad'}" data-action="rate" data-ok="0"><kbd>1</kbd> Не знал</button>`
        + `<button type="button" class="btn ${hint===true ? 'primary' : hint===false ? 'ghost' : 'primary'}" data-action="rate" data-ok="1"><kbd>2</kbd> Знал</button>`;
    } else if(typedEnabled(c)){
      el.innerHTML = `<button type="button" class="btn primary" data-action="typed-check" id="typedBtn">Проверить ответ</button>`
        + `<button type="button" class="btn ghost" data-action="flip">Не знаю, показать ответ</button>`;
    } else {
      el.innerHTML = `<button type="button" class="btn ghost" data-action="flip">Перевернуть</button>`;
    }
  } else {
    el.innerHTML = S.answered
      ? `<button type="button" class="btn primary" data-action="next">Дальше</button>`
      : `<button type="button" class="btn ghost" data-action="reveal">Не знаю, показать ответ</button>`;
  }
}

// Проверка ответа, введённого текстом: сервер сначала применяет простые правила, при сомнении спрашивает ИИ.
async function typedCheck(){
  if(!S || S.seen || S.checking) return;
  const c = cur(), ta = $('#typedAnswer');
  const answer = ta ? ta.value.trim() : '';
  if(!answer){ toast('Напишите ответ или нажмите «Не знаю»'); return; }
  S.checking = true;
  const btn = $('#typedBtn'); if(btn){ btn.disabled = true; btn.textContent = 'Проверяем…'; }
  try{ S.verdict = await api('POST','/api/cards/'+c.cid+'/grade',{answer}); }
  catch(e){ S.verdict = null; toast(e.offline ? 'Нет сети — оцените ответ сами' : e.message); }
  if(!S || cur() !== c) return;   // пока шла проверка, пользователь ушёл со страницы
  S.checking = false; S.typed = answer;
  $('#backFace').innerHTML = defBack(c);
  S.flipped = true; S.seen = true;
  $('#card').classList.add('is-flipped');
  renderControls();
}

function studyFlip(){
  const c = cur();
  if(c.type!=='def' && !S.answered) return;
  S.flipped = !S.flipped;
  if(S.flipped) S.seen = true;
  $('#card').classList.toggle('is-flipped', S.flipped);
  renderControls();
}

function pick(i){
  if(S.answered) return;
  const c = cur(), ci = correctIndex(c), ok = i===ci;
  S.answered = true;
  tickActive();
  S.results.push({c, ok});
  recordAnswer(c, ok);
  document.querySelectorAll('#card .opt').forEach((b,j)=>{
    b.disabled = true;
    if(j===ci) b.classList.add('is-right');
    else if(j===i) b.classList.add('is-wrong');
  });
  const verdict = ok ? '<span class="verdict ok">Верно</span>' : `<span class="verdict no">${i<0?'Ответ':'Неверно'}</span>`;
  const label = {choice:'Правильный ответ', stmt:'Верное утверждение', tf:'Это утверждение', yn:'Правильный ответ'}[c.type];
  const right = c.type==='tf' ? `Утверждение <b>${c.truth?'верно':'неверно'}</b>.` : `${label}: <b>${esc(optionsOf(c)[ci])}</b>`;
  $('#backFace').innerHTML = `<div class="face-head">${verdict}<span class="subj">${esc(c.setTitle || S.deck.subject)}</span></div>
    <p class="prompt sm">${esc(c.q)}</p><p class="answer">${right}</p>${c.why ? `<p class="explain">${esc(c.why)}</p>` : ''}
    <p class="hint">Нажмите на карточку, чтобы вернуться к вопросу</p>`;
  renderControls();
  setTimeout(()=>{ if(S && cur()===c && !S.flipped){ S.flipped=true; S.seen=true; const el=$('#card'); if(el) el.classList.add('is-flipped'); } }, reduced()?0:450);
}

function rate(ok){ const c=cur(); tickActive(); S.results.push({c, ok}); recordAnswer(c, ok); next(); }
function next(){ S.i++; renderStudy(); }

// Занятия, которые нужно отправить на сервер: [[тело запроса, это_пример]]. Занятие по обычной колоде — одно,
// «повторение на сегодня» разбивается на занятия по каждой колоде.
function sessionPayloads(){
  const total = S.results.length, seconds = Math.round(S.activeMs/1000), day = todayKey();
  if(S.deck.sid){
    return [[{set_id: S.deck.sid, title: S.deck.title, mode: S.mode, duration_sec: seconds, day,
      answers: S.results.filter(r=>r.c.cid).map(r=>({card_id:r.c.cid, ok:r.ok}))}, false]];
  }
  if(isExample(S.deck)){
    return [[{deck_id: S.deck.id, title: S.deck.title, mode: S.mode === 'review' ? 'cards' : S.mode, duration_sec: seconds, day,
      answers: S.results.map(r => ({card_key: r.c.id, type: r.c.type, ok: r.ok}))}, true]];
  }
  if(S.deck.review){
    const groups = new Map();
    S.results.forEach(r => {
      if(!r.c.cid) return;
      if(!groups.has(r.c.setId)) groups.set(r.c.setId, {title:r.c.setTitle, answers:[]});
      groups.get(r.c.setId).answers.push({card_id:r.c.cid, ok:r.ok});
    });
    return [...groups].map(([setId, g]) => [{set_id: setId, title: g.title, mode: 'review', day,
      answers: g.answers, duration_sec: Math.round(seconds * g.answers.length / total)}, false]);   // время делим пропорционально ответам
  }
  return [];
}

// Сохраняет занятие на сервере. Вызывается на экране результатов, а также при досрочном выходе:
// уходе со страницы квиза или запуске другого занятия — иначе ответы, уже данные в этой сессии, пропали бы.
function persistSession(){
  if(!S || S.saved || !S.results.length) return;
  S.saved = true;
  sessionPayloads().forEach(([payload, example]) => flushSession(payload, example));
}
// Закрытие вкладки и обновление страницы: запрос на сервер может не успеть, поэтому занятие кладётся в
// локальную очередь (она синхронна) и уходит при следующем открытии; повторная отправка безопасна — у занятия есть client_id.
window.addEventListener('pagehide', () => {
  if(!S || S.saved || !S.results.length || !ME) return;
  const items = sessionPayloads();
  S.saved = true;
  savePending(loadPending().concat(items.map(([payload, x]) => ({u: ME.id, p: Object.assign({client_id: uuid()}, payload), x}))));
});

function renderResults(){
  const total = S.results.length, ok = S.results.filter(r=>r.ok).length;
  const p = total ? ok/total : 0;
  const missed = S.results.filter(r=>!r.ok);
  persistSession();
  const goal = (ME && ME.settings && ME.settings.goal) || DB.settings.goal;
  const phrase = p===1 ? 'Все ответы верные. Можно браться за следующую тему.'
    : p>=.7 ? 'Хороший результат. Повторите ошибки, чтобы закрепить материал.'
    : 'Стоит пройти ещё раз — вопросы с ошибками собраны ниже.';
  app.innerHTML = `<div class="view"><section class="results">
    <p class="eyebrow">${esc(S.deck.title)} · ${S.mode==='quiz'?'квиз':S.mode==='review'?'повторение':'карточки'} пройдены</p>
    <p class="score">${ok}<small> из ${total}</small></p>
    <p class="lead">${phrase} Дневная цель — ${goal} ответов.</p>
    <div class="bar"><span style="width:${pct(p)}"></span></div>
    <div class="row" style="margin-top:8px">
      ${missed.length ? `<button type="button" class="btn primary" data-action="retry">Повторить ошибки · ${missed.length}</button>` : ''}
      <button type="button" class="btn ${missed.length?'ghost':'primary'}" data-action="restart">Пройти заново</button>
      <a class="btn ghost" href="${S.deck.review ? '#home' : '#deck-'+S.deck.id}">${S.deck.review ? 'На главную' : 'К колоде'}</a>
      <a class="btn ghost" href="#profile">Статистика</a>
    </div>
    ${missed.length ? `<h2 style="margin-top:24px;font-size:21px">Что повторить</h2><ul class="missed">${missed.map(r=>`<li><b>${esc(r.c.q)}</b><span>${esc(answerText(r.c))}</span></li>`).join('')}</ul>` : ''}
  </section></div>`;
}

const MAX_PER_TYPE = 50, MAX_TOTAL = 250;
const MAX_FILES = 10, MAX_FILE_BYTES = 20*1024*1024;
const FILE_ACCEPT = '.jpg,.jpeg,.jpe,.png,.heic,.heif,image/jpeg,image/png,image/heic,image/heif';
const IMAGE_EXT_RE = /\.(jpe?g|jpe|png|heic|heif)$/i;
const IMAGE_MIME_RE = /^image\/(jpeg|png|heic|heif)$/i;   // у HEIC в Chrome/Windows MIME-тип бывает пустым — тогда смотрим на расширение
const U = {tab:'file', files:[], moreFiles:[], moreText:'', text:'', topic:'', name:'', subject:'Физика', folder:'',
  review:true, reviewText:'', strict:true, level:'mid',
  on:{def:true,choice:true,stmt:true,tf:true}, n:{def:6,choice:5,stmt:3,tf:4},
  phase:'form',        // form → processing → [review] → plan → processing → done
  job:'analyze',       // что сейчас делается в фазе processing: 'analyze' (карта) или 'cards' (карточки)
  step:0, sub:0, note:'', error:'', runId:0, made:null, short:[], partial:'',
  material:'', materialDirty:false, graph:null, capacity:null, origin:'text', srcLabel:''};
const ANALYZE_STAGES = ['Принимаем материал','Распознаём текст','Строим карту понятий'];
const CARD_STAGES = ['Составляем вопросы и ответы','Сохраняем колоду'];
const stagesOf = () => U.job === 'cards' ? CARD_STAGES : ANALYZE_STAGES;
let procTimer = null, genAbort = null;
const sourceOk = () => U.tab==='file' ? U.files.length>0
  : U.tab==='topic' ? U.topic.trim().length>=3
  : U.text.trim().length>=100;
const firstFileStem = () => U.files.length ? U.files[0].name.replace(/\.[^.]+$/,'') : '';
const filesLabel = () => U.files.length===1 ? U.files[0].name : U.files.length+' '+plural(U.files.length,'файл','файла','файлов');
const capTotal = () => U.capacity ? U.capacity.total : MAX_TOTAL;
const perCap = () => U.capacity ? Math.min(MAX_PER_TYPE, U.capacity.per_type) : MAX_PER_TYPE;
const canCreate = () => !!U.graph && totalOf(U) > 0 && totalOf(U) <= capTotal();
const deckTitle = () => U.name.trim() || (U.tab==='file' ? firstFileStem() : U.tab==='topic' ? U.topic.trim().slice(0,60) : '') || 'Новый конспект';
function sourceLabel(){
  if(U.files.length) return U.files.map(f => f.name).join(', ').slice(0,255);
  return U.srcLabel || (U.tab==='topic' ? ('Тема: ' + U.topic.trim()).slice(0,255) : 'Вставленный текст');
}
const wordsIn = s => (s || '').split(/\s+/).filter(Boolean).length;

// Черновик (материал и карта) переживает перезагрузку страницы: распознавание и карта стоят денег и времени.
const DRAFT_KEY = 'shalfey-draft';
function saveDraft(){
  if(!ME || !U.graph) return;
  try{
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify({uid: ME.id, tab:U.tab, topic:U.topic, name:U.name, subject:U.subject, folder:U.folder,
      level:U.level, strict:U.strict, on:U.on, n:U.n, material:U.material, graph:U.graph, capacity:U.capacity, origin:U.origin,
      srcLabel:sourceLabel()}));
  }catch(e){}
}
function clearDraft(){ try{ sessionStorage.removeItem(DRAFT_KEY); }catch(e){} }
// Возвращает мастер создания колоды к пустой форме.
function resetUpload(){
  Object.assign(U,{files:[],moreFiles:[],moreText:'',text:'',topic:'',name:'',folder:'',reviewText:'',material:'',materialDirty:false,
    graph:null,capacity:null,srcLabel:'',phase:'form',job:'analyze',step:0,sub:0,note:'',error:'',made:null,short:[],partial:'',doneSeen:false});
  clearDraft();
}
function restoreDraft(){
  try{
    const d = JSON.parse(sessionStorage.getItem(DRAFT_KEY) || 'null');
    if(!d || !ME || d.uid !== ME.id || !d.graph || !d.material) return;
    Object.assign(U, {tab:d.tab, topic:d.topic, name:d.name, subject:d.subject, folder:d.folder, level:d.level, strict:d.strict,
      on:d.on, n:d.n, material:d.material, graph:d.graph, capacity:d.capacity, origin:d.origin, srcLabel:d.srcLabel,
      phase:'plan', materialDirty:false});
  }catch(e){}
}

// Подбор числа карточек под объём материала: по умолчанию — «обычный» набор, а если текста мало — пропорционально меньше.
function fitCounts(){
  const cap = capTotal(), base = {def:6,choice:5,stmt:3,tf:4}, order = ['def','choice','tf','stmt'];
  const sum = TYPES.reduce((s,t) => s + base[t], 0);
  TYPES.forEach(t => { U.on[t] = true; U.n[t] = cap >= sum ? Math.min(base[t], perCap()) : Math.max(1, Math.floor(base[t]*cap/sum)); });
  for(let i = 0; totalOf(U) < Math.min(cap, sum) && i < 200; i++){ const t = order[i % order.length]; if(U.n[t] < perCap()) U.n[t]++; }
}
function clampCounts(){
  for(let guard = 0; totalOf(U) > capTotal() && guard < 500; guard++){
    const t = TYPES.filter(x => U.on[x] && U.n[x] > 1).sort((a,b) => U.n[b] - U.n[a])[0];
    if(!t) break;
    U.n[t]--;
  }
  TYPES.forEach(t => { U.n[t] = Math.min(U.n[t], perCap()); });
}

function fileRowsHtml(list, action){
  return list.map((f,i)=>{
    const ext = (f.name.split('.').pop() || 'file').slice(0,4);
    return `<div class="file-row"><span class="ext">${esc(ext)}</span><span class="name"><b>${esc(f.name)}</b><span>${fmtSize(f.size)} · готов к обработке</span></span>
        <button type="button" class="x-btn" data-action="${action}" data-index="${i}" aria-label="Убрать файл ${esc(f.name)}">${ICON.x}</button></div>`;
  }).join('');
}

function viewUpload(){
  if(U.phase==='processing') return viewProcessing();
  if(U.phase==='review') return viewReview();
  if(U.phase==='plan') return viewPlan();
  if(U.phase==='done') return viewDone();
  const fileBlock = U.files.length
    ? `<div class="file-card" id="drop">
        <div class="file-list">${fileRowsHtml(U.files, 'remove-file')}</div>
        <div class="file-actions">
          ${U.files.length < MAX_FILES ? '<label class="btn soft sm" for="fileInput">Добавить ещё фото</label>' : ''}
          <span class="fine">${U.files.length} из ${MAX_FILES} · можно перетащить фото сюда</span>
        </div>
        <input type="file" id="fileInput" hidden multiple accept="${FILE_ACCEPT}">
      </div>`
    : `<label class="drop" id="drop" for="fileInput">
        <span class="drop-icon">${ICON.upload}</span>
        <b>Перетащите фото конспекта сюда</b>
        <span>или <u>выберите фото</u> на устройстве</span>
        <span class="fine">Фото: JPG, PNG, HEIC (с iPhone) · до 20 МБ каждое · до ${MAX_FILES} фото</span>
      </label>
      <input type="file" id="fileInput" hidden multiple accept="${FILE_ACCEPT}">`;
  const textBlock = `<textarea id="noteText" aria-label="Текст конспекта" placeholder="Вставьте текст конспекта. Например: «Момент силы — физическая величина, равная произведению силы на её плечо…»">${esc(U.text)}</textarea>
    <div class="ta-foot"><span id="charCount">${U.text.length} ${plural(U.text.length,'символ','символа','символов')}</span><span>Минимум 100 символов</span></div>`;
  const topicBlock = `<div class="field"><label class="label" for="topicInput">Тема</label>
      <input type="text" id="topicInput" maxlength="200" value="${esc(U.topic)}" placeholder="Например, «Основы квантовой физики»" autocomplete="off"></div>
    <p class="fine" style="margin-top:12px">ИИ составит краткий конспект по теме и построит карту понятий. Чем точнее сформулирована тема, тем лучше результат.</p>`;
  const sourceBlock = U.tab==='file' ? fileBlock : U.tab==='topic' ? topicBlock : textBlock;
  return `
  <section class="page-head">
    <p class="eyebrow">Новая колода · шаг 1 из 3</p>
    <h1>Загрузите материал</h1>
    <p class="lead">Фото тетради, текст конспекта или просто тема. Сначала мы построим карту знаний, а затем вы выберете, какие вопросы и сколько сделать.</p>
  </section>
  <div class="upload">
    <div class="col">
      ${U.error ? `<p class="notice err" role="alert">${esc(U.error)}</p>` : ''}
      <div class="panel">
        <div class="seg" role="tablist" aria-label="Способ создания">
          <button type="button" role="tab" aria-selected="${U.tab==='file'}" data-action="tab" data-tab="file">Фото</button>
          <button type="button" role="tab" aria-selected="${U.tab==='text'}" data-action="tab" data-tab="text">Вставить текст</button>
          <button type="button" role="tab" aria-selected="${U.tab==='topic'}" data-action="tab" data-tab="topic">По теме</button>
        </div>
        ${sourceBlock}
      </div>
    </div>
    <form class="panel settings" id="settings" novalidate>
      <div class="field"><label class="label" for="deckName">Название колоды</label>
        <input type="text" id="deckName" value="${esc(U.name)}" placeholder="${U.files.length ? esc(firstFileStem()) : 'Например, Динамика вращения'}"></div>
      <div class="field"><label class="label" for="subject">Предмет</label>
        <select id="subject">${SUBJECTS.map(s=>`<option${s===U.subject?' selected':''}>${s}</option>`).join('')}</select></div>
      <div class="field"><label class="label" for="upFolder">Папка <span class="fine">(необязательно)</span></label>
        <input type="text" id="upFolder" maxlength="60" list="upFolders" value="${esc(U.folder)}" placeholder="Например, Школа 10 класс" autocomplete="off">
        <datalist id="upFolders">${[...new Set(userDecks().map(d => d.folder).filter(Boolean))].map(f => `<option value="${esc(f)}">`).join('')}</datalist></div>
      ${U.tab==='file' ? `<label class="tcheck strict-row"><input type="checkbox" id="reviewOcr"${U.review?' checked':''}><span class="box"></span>
        <span class="tname"><b>Проверить распознанный текст</b><small>Перед построением карты можно исправить ошибки распознавания рукописи</small></span></label>` : ''}
      <button type="submit" class="btn primary" id="genBtn"${sourceOk()?'':' disabled'}>Построить карту знаний</button>
      <p class="fine" id="genHint" style="margin-top:-10px"></p>
    </form>
  </div>`;
}

function viewReview(){
  const n = U.reviewText.length;
  return `<section class="page-head">
      <p class="eyebrow">Проверка текста</p>
      <h1>Проверьте распознанный текст</h1>
      <p class="lead">Рукописный текст распознаётся с ошибками — исправьте их здесь, пока карта ещё не построена.</p>
    </section>
    <div class="panel review-text">
      <textarea id="reviewText" aria-label="Распознанный текст" maxlength="60000" style="min-height:380px">${esc(U.reviewText)}</textarea>
      <div class="ta-foot"><span id="reviewCount">${n} ${plural(n,'символ','символа','символов')}</span><span>Из ${filesLabel()}</span></div>
      <div class="row" style="margin-top:16px">
        <button type="button" class="btn primary" data-action="review-continue">Построить карту знаний</button>
        <button type="button" class="btn ghost" data-action="review-back">Назад к фото</button>
      </div>
    </div>`;
}

// Шаг 2: карта готова — можно добавить материал и выбрать, какие вопросы и сколько сделать.
const planDeck = () => ({id:'draft', graph:U.graph, cards:[], summary:'', sid:null});
function moreListHtml(){
  return U.moreFiles.length ? `<div class="file-list">${fileRowsHtml(U.moreFiles, 'remove-more-file')}</div>` : '';
}
function viewPlan(){
  const nodes = (U.graph && U.graph.nodes) || [], edges = (U.graph && U.graph.edges) || [];
  const words = wordsIn(U.material), cap = capTotal();
  return `
  <section class="page-head">
    <p class="eyebrow">Новая колода · шаг 2 из 3 · ${esc(deckTitle())}</p>
    <h1>Карта знаний готова</h1>
    <p class="lead">Посмотрите карту. Если материала не хватает — добавьте ещё фото или текст и перестройте карту. Затем выберите, какие вопросы и в каком количестве сделать.</p>
  </section>
  ${U.error ? `<p class="notice err" role="alert">${esc(U.error)}</p>` : ''}
  <div class="panel map-panel">
    <div class="section-head" style="margin-bottom:12px"><h2 style="margin:0">Карта понятий</h2><span class="fine">${nodes.length} ${plural(nodes.length,'понятие','понятия','понятий')} · ${edges.length} ${plural(edges.length,'связь','связи','связей')}</span></div>
    ${graphPanel(planDeck())}
  </div>
  <div class="plan-grid">
    <div class="panel plan-material">
      <h2>Материал</h2>
      <p class="fine" style="margin-bottom:10px">Из этого текста делаются карточки. Его можно поправить, а затем перестроить карту.</p>
      <textarea id="planMaterial" aria-label="Текст материала" maxlength="60000">${esc(U.material)}</textarea>
      <div class="ta-foot"><span id="planWords">${words} ${plural(words,'слово','слова','слов')}</span><span id="planDirty">${U.materialDirty ? 'Текст изменён — перестройте карту' : ''}</span></div>
      <h3 style="margin:18px 0 8px">Добавить ещё материал</h3>
      <div class="more-drop" id="moreDrop">
        <div id="moreList">${moreListHtml()}</div>
        <div class="row"><label class="btn soft sm" for="moreFileInput">Добавить фото</label><span class="fine">или перетащите фото сюда · JPG, PNG, HEIC</span></div>
        <input type="file" id="moreFileInput" hidden multiple accept="${FILE_ACCEPT}">
      </div>
      <textarea id="moreText" rows="3" aria-label="Дополнительный текст" placeholder="…или вставьте дополнительный текст">${esc(U.moreText)}</textarea>
      <div class="row" style="margin-top:12px"><button type="button" class="btn primary sm" id="rebuildBtn" data-action="plan-rebuild" disabled>Перестроить карту</button></div>
    </div>
    <form class="panel settings" id="planForm" novalidate>
      <h2>Вопросы</h2>
      <p class="fine capacity" id="planCapacity">По объёму материала (${words} ${plural(words,'слово','слова','слов')}) можно сделать до <b>${cap}</b> ${plural(cap,'карточки','карточек','карточек')}. Больше — модель начнёт повторяться.</p>
      <div class="field"><span class="label">Виды вопросов и количество</span>
        <div class="type-list" id="upTypes">
          ${typeRows(U, perCap, false)}
          <div class="total-row"><label class="label" for="upTotal">Всего карточек</label>
            <input type="number" class="total-input" id="upTotal" inputmode="numeric" min="1" max="${cap}" value="${totalOf(U)}"></div>
        </div>
        <span class="fine">Введите число в «Всего» — оно поровну разделится между отмеченными видами. Или задайте количество каждого вида отдельно.</span>
      </div>
      <fieldset class="field" style="border:0;margin:0;padding:0"><legend class="label" style="margin-bottom:8px">Сложность вопросов</legend>
        <div class="seg">
          ${[['easy','Базовая'],['mid','Средняя'],['hard','Сложная']].map(([v,l])=>`<label><input type="radio" name="level" value="${v}"${U.level===v?' checked':''}>${l}</label>`).join('')}
        </div></fieldset>
      ${U.origin!=='topic' ? `<label class="tcheck strict-row"><input type="checkbox" id="strict"${U.strict?' checked':''}><span class="box"></span>
        <span class="tname"><b>Строго по тексту</b><small>Вопросы только по тому, что написано в материале, без дополнений из общих знаний</small></span></label>` : ''}
      <button type="submit" class="btn primary" id="createBtn"${canCreate()?'':' disabled'}>Создать карточки</button>
      <p class="fine" id="createHint" style="margin-top:-10px"></p>
      <button type="button" class="btn ghost sm" data-action="plan-back">Назад: изменить источник</button>
    </form>
  </div>`;
}

function viewProcessing(){
  const analyze = U.job !== 'cards';
  const src = U.tab==='file' && U.files.length ? filesLabel()
    : U.tab==='topic' ? 'темы «'+U.topic.trim()+'»' : analyze ? 'вставленного текста' : 'материала';
  return `<section class="process" id="procView" data-job="${esc(U.job)}">
    <p class="eyebrow">Обработка</p>
    <h1 style="font-size:clamp(28px,4vw,38px)">${analyze ? 'Строим карту знаний' : 'Собираем '+cardsWord(totalOf(U))}</h1>
    <p class="muted">Из ${esc(src)}</p>
    <p class="fine" id="procNote" aria-live="polite"${U.note ? '' : ' hidden'}>${esc(U.note)}</p>
    <div class="bar"><span id="procBar" style="width:${procPercent()}%"></span></div>
    <ul class="stages" id="procStages">${stagesHtml()}</ul>
    <div><button type="button" class="btn ghost sm" data-action="cancel">Отменить</button></div>
  </section>`;
}
// Единственная шкала экрана обработки. Когда распознаются несколько фото, она отражает именно их:
// каждое готовое фото добавляет 100/n % (при 4 фото — по 25%). Дальше (карта понятий) держится на 100%,
// чтобы шкала не откатывалась назад. В остальных случаях — доля пройденных этапов.
function procPercent(){
  const p = U.photos;
  if(U.job !== 'cards' && p && p.total > 1){
    return (U.step > 1 ? 100 : Math.min(100, p.done / p.total * 100)).toFixed(1);
  }
  return ((U.step + (U.sub || 0)) / stagesOf().length * 100).toFixed(1);
}
const stagesHtml = () => stagesOf().map((s,i)=>`<li class="${i<U.step?'done':i===U.step?'now':''}"><span class="dot">${i<U.step?ICON.check:''}</span>${s}</li>`).join('');
// Обновляет экран обработки на месте, не пересоздавая полосу: так срабатывает CSS-переход ширины
// и шкала плавно прирастает, а не перескакивает. false — экран ещё не нарисован, нужен полный render.
function patchProcessing(){
  const view = $('#procView');
  if(U.phase !== 'processing' || !view || view.dataset.job !== U.job) return false;
  const note = $('#procNote'); note.textContent = U.note; note.hidden = !U.note;
  $('#procBar').style.width = procPercent() + '%';
  $('#procStages').innerHTML = stagesHtml();
  return true;
}

function viewDone(){
  const d = U.made;
  if(!d) return `<section class="process"><p class="eyebrow">Готово</p><h1>Колода создана</h1>
    <div class="row"><a class="btn primary" href="#library">Мои колоды</a><button type="button" class="btn soft" data-action="reset">Загрузить ещё</button></div></section>`;
  const short = U.short.length
    ? `<p class="notice">ИИ вернул меньше карточек, чем вы просили: ${U.short.map(s=>`${TYPE_LABEL[s.type].toLowerCase()} — ${s.got} из ${s.want}`).join('; ')}. Недостающие можно добавить кнопкой «Догенерировать» на странице колоды.</p>` : '';
  const partial = U.partial ? `<p class="notice">${esc(U.partial)}</p>` : '';
  const nodes = (d.graph && d.graph.nodes || []).length, edges = (d.graph && d.graph.edges || []).length;
  const graphLine = nodes
    ? `<p class="muted">Карта понятий: ${nodes} ${plural(nodes,'понятие','понятия','понятий')} и ${edges} ${plural(edges,'связь','связи','связей')} — откройте вкладки «Конспект» и «Карта понятий».</p>` : '';
  return `<section class="process">
    <p class="eyebrow">Готово</p>
    <h1 style="font-size:clamp(30px,4.4vw,44px)">${esc(d.title)}</h1>
    <p class="lead">${cardsWord(deckCount(d))}: ${composition(d.cards)}.</p>
    ${graphLine}
    ${partial}
    ${short}
    <div class="row"><a class="btn primary" href="#study-${d.id}">Начать учить</a><a class="btn ghost" href="#deck-${d.id}">Открыть колоду</a><button type="button" class="btn soft" data-action="reset">Загрузить ещё</button></div>
  </section>`;
}

const onUploadPage = () => (location.hash || '#home').slice(1)==='upload';
function setStep(runId, step, note, sub){
  if(U.runId !== runId) return;
  U.step = step; U.sub = sub || 0;
  if(note !== undefined) U.note = note;
  if(onUploadPage() && !patchProcessing()) render(false);
}
// Реальный ход работы модели при создании карточек: сервер присылает события по мере генерации ответа.
function onGenEvent(runId, ev){
  if(U.runId !== runId || ev.event !== 'progress') return;
  clearInterval(procTimer);   // пошли настоящие события — запасной таймер не нужен
  if(ev.stage === 'model') setStep(runId, 0, 'ИИ читает материал…');
  else if(ev.stage === 'cards') setStep(runId, 0, ev.total ? `Составлено карточек: ${ev.done} из ${ev.total}` : '', ev.total ? ev.done / ev.total : 0);
  else if(ev.stage === 'retry') setStep(runId, 0, 'Ответ ИИ не прошёл проверку — просим исправить…');
  else if(ev.stage === 'save') setStep(runId, 1, 'Сохраняем колоду…');
}

function newRun(job){
  if(genAbort) genAbort.abort();
  clearInterval(procTimer);
  const runId = ++U.runId;
  genAbort = new AbortController();
  Object.assign(U, {phase:'processing', job, step:0, sub:0, note:'', error:'', photos:null});
  render(false);
  return {runId, signal: genAbort.signal};
}
function startAnalysis(){ const {runId, signal} = newRun('analyze'); runAnalysis(runId, signal, {}); }
function startRebuild(){ const {runId, signal} = newRun('analyze'); runAnalysis(runId, signal, {rebuild:true}); }
function startCards(){ if(!canCreate()) return; const {runId, signal} = newRun('cards'); U.short = []; U.partial = ''; U.made = null; runCards(runId, signal); }
function continueAfterReview(){
  const text = U.reviewText.trim();
  if(text.length < 20){ toast('Текст слишком короткий — добавьте текст конспекта'); return; }
  const {runId, signal} = newRun('analyze');
  runAnalysis(runId, signal, {readyText: text});
}

function cancelGeneration(){
  U.runId++;
  clearInterval(procTimer);
  if(genAbort){ genAbort.abort(); genAbort = null; }
  Object.assign(U, {phase: U.graph ? 'plan' : 'form', note:''});   // с готовой картой возвращаемся к ней
}

// Распознавание фото по одному (бэкенд принимает один файл за запрос). Результат запоминается в файле,
// поэтому повторно одни и те же фото не распознаются.
async function ocrFiles(runId, list, signal){
  const total = list.length, many = total > 1, pieces = [];
  // Шкала растёт по кусочку на каждое обработанное фото: при 4 фото — +25% после каждого.
  const progress = (done, note) => {
    if(U.runId !== runId) return;
    U.photos = {done, total};
    setStep(runId, 1, note, many ? done / total : 0);
  };
  for(let i = 0; i < total; i++){
    const f = list[i];
    if(f.ocr === undefined){
      progress(i, many ? `Распознаём фото ${i+1} из ${total}: ${f.name}` : '');
      const fd = new FormData();
      fd.append('file', f.obj);
      let res;
      try { res = await api('POST', '/api/ocr', fd, true, signal); }
      catch(err){ if(err.name === 'AbortError') throw err; throw new Error(many ? `${f.name}: ${err.message}` : err.message); }
      const piece = (res.text || '').trim();
      if(!piece) throw new Error(many ? `На фото ${f.name} не найден текст` : 'На фото не найден текст');
      f.ocr = piece;
    }
    pieces.push(f.ocr);
    if(many) progress(i + 1, `Распознано фото: ${i + 1} из ${total}`);
  }
  return pieces;
}

// Шаг 1: подготовка материала и построение карты. rebuild — перестройка по правленому/дополненному тексту.
// readyText — текст, подтверждённый пользователем после проверки распознавания.
async function runAnalysis(runId, signal, opts){
  const alive = () => U.runId === runId;
  const rebuild = !!opts.rebuild;
  try {
    let text, mode = 'text', addedFiles = [];
    if(rebuild){
      const pieces = await ocrFiles(runId, U.moreFiles, signal);
      addedFiles = U.moreFiles.slice();
      text = [U.material.trim(), ...pieces, U.moreText.trim()].filter(Boolean).join('\n\n');
    } else if(opts.readyText !== undefined){
      text = opts.readyText;
    } else if(U.tab === 'file'){
      text = (await ocrFiles(runId, U.files, signal)).join('\n\n');
      if(!alive()) return;
      if(U.review){   // даём исправить ошибки распознавания до построения карты
        Object.assign(U, {reviewText: text, phase: 'review', step: 1, sub: 0, note: ''});
        if(onUploadPage()) render(true); else toast('Текст распознан — откройте «Загрузить конспект», чтобы проверить его');
        return;
      }
    } else if(U.tab === 'text'){
      text = U.text;
    } else {
      mode = 'topic';
    }
    if(!alive()) return;

    setStep(runId, 2, mode === 'topic' ? 'ИИ составляет конспект и строит карту…' : 'ИИ выделяет понятия и связи между ними…');
    const res = await api('POST', '/api/analyze', mode === 'topic'
      ? {mode, topic: U.topic.trim()} : {mode, text}, false, signal);
    if(!alive()) return;

    // Всё успешно — применяем результат.
    if(rebuild){ U.files.push(...addedFiles); U.moreFiles = []; U.moreText = ''; }
    else { U.origin = U.tab === 'topic' ? 'topic' : 'text'; }
    U.srcLabel = U.files.length ? U.files.map(f => f.name).join(', ').slice(0,255)
      : U.origin === 'topic' ? ('Тема: ' + U.topic.trim()).slice(0,255) : 'Вставленный текст';
    U.material = res.text; U.graph = res.graph; U.capacity = res.capacity; U.materialDirty = false;
    if(rebuild) clampCounts(); else fitCounts();
    U.phase = 'plan'; U.step = 0; U.note = '';
    saveDraft();
    if(!onUploadPage()) toast('Карта знаний готова — откройте «Загрузить конспект», чтобы выбрать вопросы');
  } catch(e) {
    if(!alive() || e.name === 'AbortError') return;
    console.error('Ошибка при подготовке материала:', e);
    U.phase = rebuild ? 'plan' : 'form';    // при ошибке перестройки остаёмся на прежней карте
    U.error = e.message || 'Не удалось построить карту';
    if(!onUploadPage()) toast(U.error);
  }
  if(alive() && onUploadPage()) render(true);
}

// Шаг 3: карточки по готовой карте.
async function runCards(runId, signal){
  const alive = () => U.runId === runId;
  const counts = {}; TYPES.forEach(t => counts[t] = U.on[t] ? U.n[t] : 0);
  try {
    // Запасной вариант на случай, если поток событий недоступен: этап показываем по времени.
    clearInterval(procTimer);
    procTimer = setInterval(() => { if(U.runId === runId && U.step < 1) setStep(runId, 0, 'ИИ составляет вопросы…'); }, 4000);

    const payload = {
      mode: 'text', text: U.material, graph: U.graph,
      title: deckTitle(), subject: U.subject, source: sourceLabel(), counts,
      difficulty: U.level, strict: U.origin === 'topic' ? false : U.strict,
      folder: U.folder.trim() || undefined,
    };
    let genRes = await apiStream('/api/generate/stream', payload, signal, ev => onGenEvent(runId, ev));
    if(genRes === null) genRes = await api('POST', '/api/generate', payload, false, signal);   // потоки не поддерживаются
    clearInterval(procTimer);
    if(!alive()) return;

    setStep(runId, 1, '');
    await loadSets();
    await loadSetDetail(genRes.set_id);
    if(!alive()) return;
    const deck = deckById('sv' + genRes.set_id);
    if(!deck) throw new Error('Колода создана, но не загрузилась. Откройте её в разделе «Мои колоды».');
    U.made = deck; U.short = genRes.short || []; U.partial = genRes.partial || ''; U.phase = 'done';
    clearDraft();
    if(!onUploadPage()) toast(`Колода «${deck.title}» готова — она в разделе «Мои колоды»`);
  } catch(e) {
    clearInterval(procTimer);
    if(!alive() || e.name === 'AbortError') return;
    console.error('Ошибка при генерации:', e);
    U.phase = 'plan';    // карта и настройки сохраняются — можно сразу повторить
    U.error = e.message || 'Не удалось создать колоду';
    if(!onUploadPage()) toast(U.error);
  }
  if(alive() && onUploadPage()) render(true);
}

// Большие JPEG/PNG уменьшаем до отправки: загрузка быстрее, а сервер всё равно ужмёт снимок под лимит OCR.
// HEIC браузер, как правило, прочитать не может — такие файлы уходят как есть, их конвертирует сервер.
async function prepareImage(file){
  if(file.size < 1.5 * 1024 * 1024 || /heic|heif/i.test(file.type + ' ' + file.name)) return file;
  try{
    const bitmap = await createImageBitmap(file, {imageOrientation: 'from-image'});
    const scale = Math.min(1, 2200 / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(bitmap.width * scale)); canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, canvas.width, canvas.height);   // у PNG с прозрачностью фон белый, а не чёрный
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    if(bitmap.close) bitmap.close();
    const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.88));
    if(!blob || blob.size >= file.size) return file;
    return new File([blob], file.name.replace(/\.\w+$/, '') + '.jpg', {type: 'image/jpeg', lastModified: file.lastModified});
  }catch(e){ return file; }
}

async function addFiles(list, target){
  target = target || 'files';
  const incoming = Array.from(list || []);
  if(!incoming.length) return;
  let badType = 0, tooBig = 0, dup = 0, overLimit = 0;
  const accepted = [];
  const known = () => U.files.concat(U.moreFiles);
  for(const f of incoming){
    if(!IMAGE_EXT_RE.test(f.name) || (f.type && !IMAGE_MIME_RE.test(f.type))){ badType++; continue; }
    if(f.size > MAX_FILE_BYTES){ tooBig++; continue; }
    const key = `${f.name}|${f.size}|${f.lastModified}`;
    if(known().some(x => x.key === key) || accepted.some(x => x.key === key)){ dup++; continue; }
    if(known().length + accepted.length >= MAX_FILES){ overLimit++; continue; }
    accepted.push({f, key});
  }
  if(accepted.some(x => x.f.size >= 1.5 * 1024 * 1024)) toast('Подготавливаем фото…');
  for(const {f, key} of accepted){
    const prepared = await prepareImage(f);
    U[target].push({name: prepared.name, size: prepared.size, lastModified: f.lastModified, key, obj: prepared});
  }
  const problems = [];
  if(badType) problems.push(`${badType} — не фото (нужен JPG, PNG или HEIC)`);
  if(tooBig) problems.push(`${tooBig} — больше 20 МБ`);
  if(dup) problems.push(`${dup} — уже добавлено`);
  if(overLimit) problems.push(`${overLimit} — превышен лимит в ${MAX_FILES} файлов`);
  if(problems.length) toast('Пропущено: ' + problems.join('; '));
  if(!accepted.length) return;
  if(U.phase === 'plan'){ refreshPlanMaterial(); }   // карту и поля не перерисовываем — иначе сбросится масштаб карты
  else render(false);
}

function updateGenState(){
  const b = $('#genBtn'), h = $('#genHint'); if(!b) return;
  b.disabled = !sourceOk();
  h.textContent = !sourceOk() ? (U.tab==='file' ? 'Сначала добавьте фото конспекта.'
      : U.tab==='topic' ? 'Укажите тему — хотя бы 3 символа.' : 'Вставьте хотя бы 100 символов текста.')
    : 'Дальше появится карта знаний, и вы выберете вопросы.';
}

// Шаг 2: состояние кнопок и подсказок.
function refreshPlanMaterial(){
  const list = $('#moreList'); if(list) list.innerHTML = moreListHtml();
  const changed = U.materialDirty || U.moreFiles.length > 0 || U.moreText.trim().length > 0;
  const btn = $('#rebuildBtn'); if(btn) btn.disabled = !changed;
  const words = wordsIn(U.material);
  const w = $('#planWords'); if(w) w.textContent = words + ' ' + plural(words, 'слово', 'слова', 'слов');
  const dirty = $('#planDirty'); if(dirty) dirty.textContent = U.materialDirty ? 'Текст изменён — перестройте карту' : '';
}
function updatePlanState(){
  const b = $('#createBtn'), h = $('#createHint'); if(!b) return;
  const n = totalOf(U), cap = capTotal();
  b.disabled = !canCreate();
  h.textContent = n === 0 ? 'Отметьте хотя бы один вид вопросов.'
    : n > cap ? `Из такого объёма материала можно сделать не более ${cap} карточек — уменьшите число или добавьте материал.`
    : `Будет ${cardsWord(n)}.`;
  h.style.color = n > cap ? 'var(--bad)' : '';
  const tot = $('#upTotal'); if(tot && document.activeElement !== tot) tot.value = n;
}
function syncTypeInputs(){
  document.querySelectorAll('#upTypes .type-row').forEach(row => {
    const inp = row.querySelector('[data-role=n]'); if(inp) inp.value = U.n[row.dataset.t];
  });
}
function distribute(total){
  const on = TYPES.filter(t=>U.on[t]);
  if(!on.length){ toast('Сначала отметьте хотя бы один вид вопросов'); return; }
  total = Math.max(on.length, Math.min(capTotal(), total|0));
  const base = Math.floor(total/on.length), rem = total % on.length;
  on.forEach((t,i)=>{ U.n[t] = Math.min(perCap(), base + (i<rem?1:0)); });
  syncTypeInputs(); updatePlanState();
}

function bindDropTargets(){
  [['#fileInput', '#drop', 'files'], ['#moreFileInput', '#moreDrop', 'moreFiles']].forEach(([inputSel, dropSel, target]) => {
    const fi = $(inputSel), drop = $(dropSel);
    if(fi) fi.addEventListener('change', () => { const picked = Array.from(fi.files); fi.value = ''; addFiles(picked, target); });
    if(drop){
      ['dragenter','dragover'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add('is-over'); }));
      ['dragleave','drop'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove('is-over'); }));
      drop.addEventListener('drop', e => { if(e.dataTransfer) addFiles(e.dataTransfer.files, target); });
    }
  });
}

function bindUpload(){
  bindDropTargets();
  const ta = $('#noteText');
  if(ta) ta.addEventListener('input', ()=>{
    U.text = ta.value; const n=U.text.length;
    $('#charCount').textContent = n+' '+plural(n,'символ','символа','символов');
    updateGenState();
  });
  const topicInput = $('#topicInput');
  if(topicInput) topicInput.addEventListener('input', ()=>{ U.topic = topicInput.value; updateGenState(); });
  const reviewBox = $('#reviewText');
  if(reviewBox) reviewBox.addEventListener('input', ()=>{
    U.reviewText = reviewBox.value; const n = U.reviewText.length;
    $('#reviewCount').textContent = n + ' ' + plural(n, 'символ', 'символа', 'символов');
  });

  // --- шаг 1
  const form = $('#settings');
  if(form){
    const reviewOcr = $('#reviewOcr');
    if(reviewOcr) reviewOcr.addEventListener('change', ()=>{ U.review = reviewOcr.checked; });
    $('#upFolder').addEventListener('input', e=>{ U.folder = e.target.value; });
    $('#deckName').addEventListener('input', e=>{ U.name=e.target.value; });
    $('#subject').addEventListener('change', e=>{ U.subject=e.target.value; });
    form.addEventListener('submit', e=>{ e.preventDefault(); if(sourceOk()) startAnalysis(); });
    updateGenState();
  }

  // --- шаг 2
  const plan = $('#planForm');
  if(plan){
    mountGraph($('#graphBox'), planDeck());
    const material = $('#planMaterial');
    material.addEventListener('input', () => { U.material = material.value; U.materialDirty = true; refreshPlanMaterial(); });
    const more = $('#moreText');
    more.addEventListener('input', () => { U.moreText = more.value; refreshPlanMaterial(); });
    bindTypeRows($('#upTypes'), U, perCap, updatePlanState);
    $('#upTotal').addEventListener('change', e=>{ const v=parseInt(e.target.value,10); if(!isNaN(v)) distribute(v); else updatePlanState(); });
    $('#upTotal').addEventListener('keydown', e=>{ if(e.key==='Enter'){ e.preventDefault(); e.target.blur(); } });
    plan.querySelectorAll('input[name="level"]').forEach(i=>i.addEventListener('change', ()=>{ U.level=i.value; }));
    const strict = $('#strict');
    if(strict) strict.addEventListener('change', ()=>{ U.strict = strict.checked; });
    plan.addEventListener('submit', e=>{ e.preventDefault(); startCards(); });
    refreshPlanMaterial();
    updatePlanState();
  }
}
window.addEventListener('dragover', e=>e.preventDefault());
window.addEventListener('drop', e=>e.preventDefault());

function heatmap(daysMap, goal){
  const now = new Date(); now.setHours(0,0,0,0);
  const dow = (now.getDay()+6)%7;
  const start = new Date(now); start.setDate(now.getDate()-dow-7*14);
  let cells = '';
  for(let i=0;i<105;i++){
    const d = new Date(start); d.setDate(start.getDate()+i);
    const label = d.toLocaleDateString('ru-RU',{day:'numeric',month:'long'});
    if(d > now){ cells += '<i class="f"></i>'; continue; }
    const n = (daysMap[dayKey(d)]||{n:0}).n, r = n/goal;
    const l = n===0 ? 0 : r<.34 ? 1 : r<.67 ? 2 : r<1 ? 3 : 4;
    cells += `<i data-l="${l}" title="${label}: ${cardsWord(n)}"></i>`;
  }
  return cells;
}

async function getStats(){
  if(!ME) return null;
  await settleFlush();
  try{ return await api('GET','/api/stats'); }catch(e){ return null; }
}

function viewProfile(st){
  const decks = userDecks();   // примеры колод в статистику не входят
  const settings = (ME && ME.settings) || DB.settings;
  const goal = settings.goal || 20;

  // Вся статистика хранится на сервере (в том числе занятия по встроенным примерам).
  const daysMap = {}, types = {};
  let tN = 0, tOk = 0, sessions = [], serverSetsProg = [], since = Date.now();
  if(st){
    (st.days||[]).forEach(d => { daysMap[d.date] = {n:d.n, ok:d.ok}; });
    tN = st.totals.n; tOk = st.totals.ok;
    Object.entries(st.types||{}).forEach(([t,v]) => { types[t] = {n:v.n, ok:v.ok}; });
    sessions = (st.sessions||[]).map(s => ({
      deck: s.set_id ? 'sv'+s.set_id : '', title:s.title, mode:s.mode,
      n:s.n, ok:s.ok, dur:s.duration_sec||0, at:Date.parse(s.created_at)}));
    serverSetsProg = st.sets || [];
    if(st.since) since = Date.parse(st.since);
  }
  sessions.sort((a,b)=>b.at-a.at);
  sessions = sessions.slice(0,6);

  const streakN = streakFrom(daysMap);
  const bestN = Math.max(bestStreakFrom(daysMap), streakN);
  const timeSpent = (st && st.time_spent_sec) || 0;
  const activeDays = Object.values(daysMap).filter(d=>d.n>0).length;
  const totalCards = decks.reduce((s,d)=>s+deckCount(d),0);
  const learned = serverSetsProg.reduce((s,x)=>s+x.learned,0);
  const today = daysMap[todayKey()]||{n:0,ok:0};

  const serverSetsRows = serverSetsProg.map(x=>
    `<li><a href="#deck-sv${x.id}">${esc(x.title)}</a><div class="bar"><span style="width:${pct(x.total?x.learned/x.total:0)}"></span></div><span>${x.learned}/${x.total}</span></li>`).join('');

  return `
  <section class="profile-head">
    <span class="avatar lg">${avatarInner()}</span>
    <div class="who"><h1>${esc((ME && ME.name) || 'Личный кабинет')}</h1>
      <span class="muted">Статистика ведётся с ${new Date(since).toLocaleDateString('ru-RU',{day:'numeric',month:'long',year:'numeric'})} · ${activeDays} ${plural(activeDays,'день','дня','дней')} с занятиями</span></div>
    <a class="btn primary" href="#upload">Загрузить конспект</a>
  </section>
  ${st ? '' : '<p class="notice" style="margin-bottom:16px">Не удалось загрузить статистику с сервера. Проверьте соединение и обновите страницу.</p>'}
  <div class="stats">
    <div class="stat"><b>${streakN}</b><span>${plural(streakN,'день','дня','дней')} подряд</span></div>
    <div class="stat"><b>${bestN}</b><span>рекорд серии, ${plural(bestN,'день','дня','дней')}</span></div>
    <div class="stat"><b>${tN}</b><span>${plural(tN,'ответ','ответа','ответов')} всего</span></div>
    <div class="stat"><b>${tN ? pct(tOk/tN) : '—'}</b><span>верных ответов</span></div>
    <div class="stat"><b>${learned}</b><span>выучено из ${totalCards} карточек</span></div>
    <div class="stat"><b>${timeSpent ? fmtDuration(timeSpent) : '—'}</b><span>время занятий</span></div>
  </div>
  <div class="two">
    <div class="col">
      <div class="panel">
        <h2>Активность</h2>
        <div class="goal">
          <div class="goal-top"><span class="muted">Сегодня</span><b>${today.n} / ${goal}</b></div>
          <div class="bar"><span style="width:${Math.min(100, today.n/goal*100).toFixed(0)}%"></span></div>
          <span class="fine">${today.n>=goal ? 'Дневная цель выполнена.' : `До дневной цели ${goal-today.n} ${plural(goal-today.n,'ответ','ответа','ответов')}.`}${today.n ? ` Верно ${today.ok} из ${today.n}.` : ''}</span>
        </div>
        <div class="heat-wrap"><div class="heat" role="img" aria-label="Календарь ответов за последние 15 недель">${heatmap(daysMap, goal)}</div></div>
        <div class="heat-legend">Меньше <i data-l="0" style="background:var(--surface-2)"></i><i data-l="1"></i><i data-l="2"></i><i data-l="3"></i><i data-l="4"></i> Больше · насыщенность считается от дневной цели</div>
      </div>
      <div class="panel">
        <h2>Точность по видам вопросов</h2>
        <ul class="deck-progress" style="margin-top:0">${TYPES.map(t=>{ const s=types[t]; return `<li><span style="text-align:left;font:inherit;color:var(--ink-strong)">${TYPE_LABEL[t]}</span><div class="bar"><span style="width:${s&&s.n?pct(s.ok/s.n):'0%'}"></span></div><span>${s&&s.n?pct(s.ok/s.n):'—'}</span></li>`; }).join('')}</ul>
        <p class="fine" style="margin-top:14px">${tN ? 'Процент верных ответов среди всех ответов этого вида.' : 'Ответьте на несколько вопросов, и здесь появится точность.'}</p>
      </div>
    </div>
    <div class="col">
      <div class="panel">
        <h2>Последние занятия</h2>
        ${sessions.length ? `<ul class="sessions">${sessions.map(s=>`<li><b>${esc(s.title)}</b><span class="sc">${s.ok} / ${s.n}</span><small>${s.mode==='quiz'?'Квиз':s.mode==='review'?'Повторение':'Карточки'} · ${rel(s.at)}, ${hm(s.at)}${s.dur ? ' · '+fmtDuration(s.dur) : ''}</small><small style="text-align:right">${pct(s.ok/s.n)}</small></li>`).join('')}</ul>`
          : '<p class="muted">Пока нет завершённых занятий. Пройдите любую колоду — результат появится здесь.</p>'}
      </div>
      <div class="panel">
        <h2>Прогресс по колодам</h2>
        <ul class="deck-progress" style="margin-top:0">${serverSetsRows || '<li class="muted">Пока нет своих колод</li>'}</ul>
        <p class="fine" style="margin-top:14px">Карточка считается выученной, если на неё последний раз ответили верно.</p>
      </div>
    </div>
  </div>
  <div class="panel" style="margin-top:20px">
    <h2>Настройки</h2>
    ${ME ? `<div class="set-row"><div class="t">Фото профиля<small>JPG, PNG или WebP до 5 МБ. Без фото показывается первая буква имени</small></div>
      <div class="avatar-edit">
        <span class="avatar" id="pAvatarPreview">${avatarInner()}</span>
        <label class="btn soft sm" for="avatarInput">${ME.avatar ? 'Заменить' : 'Загрузить фото'}</label>
        <input type="file" id="avatarInput" accept="image/jpeg,image/png,image/webp" hidden>
        ${ME.avatar ? '<button type="button" class="btn ghost sm" id="avatarDelete">Удалить</button>' : ''}
      </div></div>` : ''}
    <div class="set-row"><div class="t" id="pNameLabel">Имя<small>Показывается в кабинете и на аватаре</small></div>
      <div class="name-edit" id="pNameView">
        <span class="name-text${ME && ME.name ? '' : ' muted'}" id="pNameText">${esc((ME && ME.name) || 'Не указано')}</span>
        <button type="button" class="btn soft sm" id="pNameEdit">Изменить</button>
      </div>
      <form class="name-edit" id="pNameForm" novalidate hidden>
        <input type="text" id="pName" value="${esc((ME && ME.name) || '')}" placeholder="Как к вам обращаться" maxlength="100" aria-labelledby="pNameLabel">
        <button type="submit" class="btn primary sm" id="pNameSave">Сохранить</button>
        <button type="button" class="btn ghost sm" id="pNameCancel">Отмена</button>
      </form></div>
    <div class="set-row"><div class="t">Тема оформления<small>Системная следует настройке устройства</small></div>
      <div class="seg" role="radiogroup" aria-label="Тема оформления">
        <label><input type="radio" name="theme" value="light"${themeChoice()==='light'?' checked':''}>Светлая</label>
        <label><input type="radio" name="theme" value="dark"${themeChoice()==='dark'?' checked':''}>Тёмная</label>
        <label><input type="radio" name="theme" value="system"${themeChoice()==='system'?' checked':''}>Системная</label>
      </div></div>
    <div class="set-row"><label class="t" for="goal">Цель на день<small>Сколько ответов давать ежедневно</small></label>
      <select id="goal">${[10,15,20,30,50,100].map(v=>`<option value="${v}"${v===goal?' selected':''}>${v}</option>`).join('')}</select></div>
    <div class="set-row"><label class="t" for="shuffle">Перемешивать карточки<small>Порядок меняется в каждой сессии</small></label>
      <span class="switch"><input type="checkbox" id="shuffle"${settings.shuffle?' checked':''}><span></span></span></div>
    <div class="set-row"><label class="t" for="mistakes">Сначала ошибки<small>Вопросы с ошибками и новые идут в начале сессии</small></label>
      <span class="switch"><input type="checkbox" id="mistakes"${settings.mistakes?' checked':''}><span></span></span></div>
    <div class="set-row"><label class="t" for="typed">Отвечать на определения текстом<small>ИИ сравнит ваш ответ с эталоном и подскажет, верно ли. Нужна сеть</small></label>
      <span class="switch"><input type="checkbox" id="typed"${settings.typed?' checked':''}><span></span></span></div>
    <div class="set-row"><label class="t" for="remind">Напоминания на почту<small>Письмо в выбранный час, если пора повторить карточки или можно потерять серию дней</small></label>
      <span class="row"><select id="remindHour" aria-label="Час напоминания"${settings.remind?'':' disabled'}>${Array.from({length:24},(_,h)=>`<option value="${h}"${h===(settings.remind_hour??19)?' selected':''}>${String(h).padStart(2,'0')}:00</option>`).join('')}</select>
      <span class="switch"><input type="checkbox" id="remind"${settings.remind?' checked':''}><span></span></span></span></div>
    ${installPrompt ? `<div class="set-row"><div class="t">Установить приложение<small>Значок на экране, запуск в отдельном окне, колоды доступны без сети</small></div>
      <button type="button" class="btn soft sm" data-action="install">Установить</button></div>` : ''}
    <div class="set-row"><div class="t">Аккаунт<small>${ME ? esc(ME.username)+' · '+esc(ME.email) : 'Не авторизован'}</small></div>
      <button type="button" class="btn ghost sm" data-action="logout">Выйти</button></div>
  </div>
  ${ME ? `<div class="panel" style="margin-top:20px" id="security">
    <h2>Безопасность и данные</h2>
    <form id="pwForm" class="pw-form" novalidate>
      <div class="t" style="margin-bottom:10px">Сменить пароль<small>После смены на остальных устройствах придётся войти заново</small></div>
      <div class="pw-grid">
        <input type="password" id="pwCurrent" autocomplete="current-password" placeholder="Текущий пароль" aria-label="Текущий пароль">
        <input type="password" id="pwNew" autocomplete="new-password" placeholder="Новый пароль (от 6 символов)" aria-label="Новый пароль">
        <input type="password" id="pwNew2" autocomplete="new-password" placeholder="Повторите новый пароль" aria-label="Повторите новый пароль">
        <button type="submit" class="btn soft sm" id="pwBtn">Сменить пароль</button>
      </div>
      <p class="fine" id="pwMsg" hidden></p>
    </form>
    <div class="set-row"><div class="t">Скачать мои данные<small>Все колоды, карточки, прогресс и занятия одним JSON-файлом</small></div>
      <button type="button" class="btn ghost sm" data-action="export-me">Скачать</button></div>
    <details class="danger-zone">
      <summary>Удалить аккаунт…</summary>
      <form id="delForm" novalidate>
        <p class="muted">Колоды, карточки и вся статистика будут удалены безвозвратно. Для подтверждения введите пароль.</p>
        <div class="pw-grid">
          <input type="password" id="delPassword" autocomplete="current-password" placeholder="Пароль" aria-label="Пароль для удаления аккаунта">
          <button type="submit" class="btn sm armed" id="delBtn">Удалить навсегда</button>
        </div>
        <p class="fine" id="delMsg" style="color:var(--bad)" hidden></p>
      </form>
    </details>
  </div>` : ''}`;
}
function bindProfile(){
  // Имя: в обычном состоянии — текст и «Изменить»; по нажатию текст заменяется полем ввода
  // с «Сохранить» (или Enter) и «Отмена» (или Esc). После сохранения/отмены — снова текст.
  const nameView = $('#pNameView'), nameForm = $('#pNameForm'), nameText = $('#pNameText');
  const nameInput = $('#pName'), nameEdit = $('#pNameEdit'), nameSave = $('#pNameSave');
  const currentName = () => (ME && ME.name) || DB.settings.name || '';
  const setNameEditing = on => {
    nameView.hidden = on; nameForm.hidden = !on;
    if(on){ nameInput.value = currentName(); nameInput.focus(); nameInput.select(); }
    else{
      const n = currentName();
      nameText.textContent = n || 'Не указано'; nameText.classList.toggle('muted', !n);
      nameEdit.focus();   // фокус не теряется: клавиатурой можно сразу продолжить
    }
  };
  nameEdit.addEventListener('click', () => setNameEditing(true));
  $('#pNameCancel').addEventListener('click', () => setNameEditing(false));
  nameInput.addEventListener('keydown', e => { if(e.key === 'Escape'){ e.preventDefault(); setNameEditing(false); } });
  nameForm.addEventListener('submit', async e => {
    e.preventDefault();
    nameSave.disabled = true;
    try{
      const value = nameInput.value.trim();
      if(ME) ME = await api('PATCH','/api/me',{name:value});
      DB.settings.name = ME ? (ME.name || '') : value; save();
      syncAvatar(); setNameEditing(false);
      render(false);   // обновляет заголовок кабинета и большой аватар
      toast('Имя сохранено');
    }catch(ex){ toast(ex.message); nameSave.disabled = false; nameInput.focus(); }
  });

  // Фото профиля: загрузка/замена и удаление. Ответ сервера — обновлённый профиль.
  const avatarInput = $('#avatarInput');
  if(avatarInput) avatarInput.addEventListener('change', async () => {
    const file = avatarInput.files[0]; avatarInput.value = '';
    if(!file) return;
    if(file.type && !/^image\/(jpeg|png|webp)$/.test(file.type)){ toast('Подходят только фото в формате JPG, PNG или WebP'); return; }
    if(file.size > 5 * 1024 * 1024){ toast('Фото больше 5 МБ. Выберите файл поменьше.'); return; }
    const fd = new FormData(); fd.append('file', file);
    try{
      ME = await api('POST','/api/me/avatar', fd, true);
      syncAvatar(); render(false); toast('Фото профиля обновлено');
    }catch(ex){ toast(ex.message); }
  });
  const avatarDelete = $('#avatarDelete');
  if(avatarDelete) avatarDelete.addEventListener('click', async () => {
    avatarDelete.disabled = true;
    try{
      ME = await api('DELETE','/api/me/avatar');
      syncAvatar(); render(false); toast('Фото профиля удалено');
    }catch(ex){ toast(ex.message); avatarDelete.disabled = false; }
  });
  $('#goal').addEventListener('change', async e=>{
    const v=+e.target.value;
    DB.settings.goal=v; save();
    if(ME){ ME.settings.goal=v; await patchMe({settings:ME.settings}); }
    render(false); toast('Цель на день: '+v);
  });
  $('#shuffle').addEventListener('change', async e=>{
    DB.settings.shuffle=e.target.checked; save();
    if(ME){ ME.settings.shuffle=e.target.checked; await patchMe({settings:ME.settings}); }
    toast('Сохранено');
  });
  $('#mistakes').addEventListener('change', async e=>{
    DB.settings.mistakes=e.target.checked; save();
    if(ME){ ME.settings.mistakes=e.target.checked; await patchMe({settings:ME.settings}); }
    toast('Сохранено');
  });
  const saveSetting = async patch => { await patchMe({settings:patch}); toast('Сохранено'); };
  $('#typed').addEventListener('change', e => saveSetting({typed: e.target.checked}));
  $('#remind').addEventListener('change', async e => {
    $('#remindHour').disabled = !e.target.checked;
    await patchMe({settings:{remind: e.target.checked, remind_hour: +$('#remindHour').value, tz_offset: -new Date().getTimezoneOffset()}});
    toast(e.target.checked ? 'Напоминания включены' : 'Напоминания выключены');
  });
  $('#remindHour').addEventListener('change', e => saveSetting({remind_hour: +e.target.value}));

  const pwForm = $('#pwForm');
  if(pwForm) pwForm.addEventListener('submit', async e => {
    e.preventDefault();
    const msg = $('#pwMsg'), btn = $('#pwBtn');
    const show = (text, ok) => { msg.textContent = text; msg.style.color = ok ? 'var(--good)' : 'var(--bad)'; msg.hidden = false; };
    if($('#pwNew').value !== $('#pwNew2').value){ show('Новые пароли не совпадают', false); return; }
    btn.disabled = true;
    try{
      acceptLogin(await api('POST','/api/auth/change-password',{current_password: $('#pwCurrent').value, new_password: $('#pwNew').value}));
      pwForm.reset(); show('Пароль изменён. На других устройствах потребуется войти заново.', true);
    }catch(ex){ show(ex.message, false); }
    btn.disabled = false;
  });
  const delForm = $('#delForm');
  if(delForm) delForm.addEventListener('submit', async e => {
    e.preventDefault();
    const msg = $('#delMsg'), btn = $('#delBtn'); msg.hidden = true; btn.disabled = true;
    try{
      await api('DELETE','/api/me',{password: $('#delPassword').value});
      savePending(loadPending().filter(i => !ME || i.u !== ME.id));
      logout(true);
      toast('Аккаунт и все данные удалены');
    }catch(ex){ msg.textContent = ex.message; msg.hidden = false; btn.disabled = false; }
  });
}

// Скачивание файла с сервера: запрос идёт с токеном, поэтому обычная ссылка не подойдёт.
async function downloadFile(path, fallbackName){
  const res = await fetch(API_BASE + path, {headers:{Authorization:'Bearer ' + TOKEN}}).catch(() => { throw offlineError(); });
  if(!res.ok){
    let detail = 'Не удалось скачать файл (' + res.status + ')';
    try{ const d = await res.json(); if(typeof d.detail === 'string') detail = d.detail; }catch(e){}
    throw new Error(detail);
  }
  const blob = await res.blob();
  const m = (res.headers.get('Content-Disposition') || '').match(/filename\*=UTF-8''([^;]+)/i);
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = m ? decodeURIComponent(m[1]) : fallbackName;
  document.body.appendChild(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 2000);
}

/* ---------- публичная колода по ссылке ---------- */
let SHARED = null;   // {token, deck}
function sharedDeck(data){
  return {id:'shared', title:data.set.title, subject:data.set.subject || 'Другое', source:data.set.source || '—',
    summary:data.set.summary || '', graph:data.set.graph, tags:data.set.tags || [],
    cards:data.cards.map((c,i) => Object.assign({}, c, {id:'sh'+i}))};
}
function viewShared(deck){
  return `
  <section class="deck-head">
    <p class="eyebrow">Общая колода · ${esc(deck.subject)}</p>
    <h1>${esc(deck.title)}</h1>
    <div class="meta-line"><span>${cardsWord(deck.cards.length)}</span><span>Источник: ${esc(deck.source)}</span></div>
    <p class="notice">Колоду открыли по ссылке: её можно просмотреть здесь. Чтобы учить карточки и отслеживать прогресс, сохраните копию в свой аккаунт.</p>
    <div class="row">
      <button type="button" class="btn primary" data-action="copy-shared">Сохранить себе</button>
      <a class="btn ghost" href="#home">На главную</a>
    </div>
  </section>
  ${deck.graph && (deck.graph.nodes||[]).length ? viewMap(deck) : ''}
  ${deck.summary ? viewSummary(deck) : ''}
  <section class="section" style="padding-top:12px">
    <div class="section-head"><h2>Карточки</h2><span class="fine">${composition(deck.cards)}</span></div>
    <ul class="card-list">${deck.cards.map(c => `<li><span class="tag">${TYPE_LABEL[c.type]}</span><span class="q">${esc(c.q)}</span><span class="a">${esc(answerText(c))}</span></li>`).join('')}</ul>
  </section>`;
}
async function renderShared(token, seq){
  let data;
  try{ data = await api('GET', '/api/shared/' + encodeURIComponent(token)); }
  catch(e){
    if(seq !== renderSeq) return;
    app.innerHTML = `<div class="view"><section class="page-head"><h1>Колода недоступна</h1><p class="lead">${esc(e.message)}</p>
      <div class="row"><a class="btn primary" href="#home">На главную</a></div></section></div>`;
    return;
  }
  if(seq !== renderSeq) return;
  const deck = sharedDeck(data);
  SHARED = {token, deck};
  app.innerHTML = `<div class="view">${viewShared(deck)}</div>`;
  document.querySelectorAll('[data-nav]').forEach(a => a.removeAttribute('aria-current'));
  if($('#graphBox')) mountGraph($('#graphBox'), deck);
  window.scrollTo(0, 0);
}

let renderSeq = 0, lastRoute = '';
async function render(scroll){
  const h = (location.hash || '#home').slice(1);
  const seq = ++renderSeq;
  const sameRoute = lastRoute === h; lastRoute = h;   // если пока шли запросы пользователь ушёл дальше, устаревший результат не рисуем

  // Эти страницы открываются и без входа: восстановление пароля и общая колода по ссылке.
  if(h==='forgot'){
    app.innerHTML = `<div class="view">${viewForgot()}</div>`; bindForgot();
    if(scroll!==false) window.scrollTo(0,0);
    return;
  }
  if(h.startsWith('reset-')){
    app.innerHTML = `<div class="view">${viewReset()}</div>`; bindReset(h.slice(6));
    if(scroll!==false) window.scrollTo(0,0);
    return;
  }
  if(h.startsWith('shared-')){ await renderShared(h.slice(7), seq); return; }

  if(!ME){
    const mode = h==='register' ? 'register' : 'login';
    app.innerHTML = `<div class="view">${viewAuth(mode)}</div>`;
    document.querySelectorAll('[data-nav]').forEach(a=>a.removeAttribute('aria-current'));
    bindAuth(mode);
    if(scroll!==false) window.scrollTo(0,0);
    return;
  }

  let nav = h, html = null;
  // Генерация не прерывается при переходе на другую страницу: по готовности придёт уведомление,
  // а экран загрузки покажет результат. Остановить её можно только кнопкой «Отменить».
  if(!/^(study|quiz|review)(-|$)/.test(h)){ persistSession(); S = null; }   // ушли из квиза досрочно — ответы сохраняем

  if(h==='library'){ await loadSets(); if(seq!==renderSeq) return; html = viewLibrary(); }
  else if(h==='upload'){
    // Экран «Готово» уже был показан — при новом заходе начинаем с чистой формы, а не с прошлой колоды.
    // Если колода дошла, пока пользователь был на другой странице, экран ещё не виден и сохраняется.
    if(U.phase==='done' && U.doneSeen && !sameRoute) resetUpload();
    U.doneSeen = U.phase==='done';
    html = viewUpload();
  }
  else if(h==='profile'){ const st = await getStats(); if(seq!==renderSeq) return; html = viewProfile(st); }
  else if(h==='auth' || h==='register'){ html = viewHome(); nav='home'; }
  else if(h.startsWith('deck-')){
    const id = h.slice(5);
    if(!sameRoute){ DECK_TAB = 'cards'; TOOL_OPEN = ''; CQ.random = false; }   // пришли из другого раздела — начинаем с карточек
    let d = deckById(id);
    if(d && d.sid){
      await loadSetDetail(d.sid);
      if(seq!==renderSeq) return;
      d = deckById(id);   // колоды строятся заново из SERVER_SETS — берём уже с загруженными карточками
    }
    html = d ? viewDeck(d) : viewLibrary();
    nav='library';
  }
  else if(h.startsWith('study-')){
    nav='library'; const id=h.slice(6);
    const ids = pendingStudy && pendingStudy.id===id ? pendingStudy.ids : null;
    pendingStudy = null;
    startStudy(id,'cards', ids ? {ids} : undefined);
  }
  else if(h==='review'){ nav='home'; startReview(); }
  else if(h.startsWith('quiz-')){
    nav='library'; const id=h.slice(5);
    const custom = pendingCustom && pendingCustom.id===id ? pendingCustom : null;
    pendingCustom = null;
    startStudy(id,'quiz', custom ? {counts: custom.counts, random: custom.random, limit: custom.limit} : {});
  }
  else { await loadSets(); if(seq!==renderSeq) return; html = viewHome(); nav='home'; }

  if(html!==null) app.innerHTML = `<div class="view">${html}</div>`;
  document.querySelectorAll('[data-nav]').forEach(a=>{ if(a.dataset.nav===nav) a.setAttribute('aria-current','page'); else a.removeAttribute('aria-current'); });
  if(h==='upload') bindUpload();
  if(h==='profile') bindProfile();
  if(h.startsWith('deck-')){ const d=deckById(h.slice(5)); if(d) bindDeck(d); }
  if(h==='library') bindLibrary();
  if(scroll!==false) window.scrollTo(0,0);
}
window.addEventListener('hashchange', ()=>render(true));

document.addEventListener('click', async e=>{
  const a = e.target.closest('[data-action]');
  if(a){
    const act = a.dataset.action;
    if(act==='flip') studyFlip();
    else if(act==='pick') pick(+a.dataset.i);
    else if(act==='reveal') pick(-1);
    else if(act==='rate') rate(a.dataset.ok==='1');
    else if(act==='next') next();
    else if(act==='typed-check') typedCheck();
    else if(act==='retry'){
      if(S.deck.review) startReview(S.results.filter(r=>!r.ok).map(r=>r.c));
      else startStudy(S.deck.id, S.mode, {ids:S.results.filter(r=>!r.ok).map(r=>r.c.id)});
    }
    else if(act==='restart'){ if(S.deck.review) startReview(); else startStudy(S.deck.id, S.mode, S.opt); }
    else if(act==='cq-start'){
      const id = CQ.deckId, counts = {};
      TYPES.forEach(t=>{ counts[t] = CQ.on[t] ? CQ.n[t] : 0; });
      const pool = totalOf(CQ);
      pendingCustom = {id, counts, random: CQ.random, limit: CQ.random ? Math.max(1, Math.min(CQ.limit, pool)) : undefined};
      if((location.hash || '').slice(1)==='quiz-'+id) render(true); else location.hash = 'quiz-'+id;
    }
    else if(act==='del-deck'){
      armOrRun(a, 'Нажмите ещё раз, чтобы удалить', async () => {
        const d = deckById(CQ.deckId);
        if(d && d.sid){
          try{ await api('DELETE','/api/sets/'+d.sid); await loadSets(); toast('Колода удалена'); }
          catch(e){ toast(e.message); return; }
        }
        location.hash = 'library';
      });
    }
    else if(act==='lib-folder'){ LIB.folder = a.dataset.v; rerenderLibrary(); }
    else if(act==='lib-tag'){ LIB.tag = LIB.tag === a.dataset.v ? '' : a.dataset.v; rerenderLibrary(); }
    else if(act==='deck-tab'){ DECK_TAB = ['summary','map'].includes(a.dataset.tab) ? a.dataset.tab : 'cards'; rerenderDeck(); }
    else if(act==='graph-zoom'){ zoomGraph(a.dataset.z); }
    else if(act==='toggle-answers'){
      HIDE_ANSWERS = !HIDE_ANSWERS;
      try{ localStorage.setItem('shalfey-hide-answers', HIDE_ANSWERS ? '1' : '0'); }catch(e){}
      rerenderDeck();
    }
    else if(act==='reveal-answer'){
      const span = document.createElement('span');
      span.className = 'a'; span.textContent = a.dataset.answer;
      a.replaceWith(span);
    }
    else if(act==='graph-focus'){ if(GRAPH_VIEW && GRAPH_VIEW.select){ GRAPH_VIEW.select(a.dataset.id); const box = $('#graphBox'); if(box) box.scrollIntoView({block:'center', behavior: reduced() ? 'auto' : 'smooth'}); } }
    else if(act==='study-node' || act==='study-weak'){
      const d = deckById(CQ.deckId); if(!d) return;
      const ids = act==='study-node' ? a.dataset.ids.split(',') : [...new Set(weakSpots(d).flatMap(x => x.m.cards.map(c => c.id)))];
      if(!ids.length) return;
      pendingStudy = {id:d.id, ids};
      if((location.hash || '').slice(1)==='study-'+d.id) render(true); else location.hash = 'study-'+d.id;
    }
    else if(act==='dialog-close'){ const dlg = $('#cardDialog'); if(dlg) dlg.close(); }
    else if(act==='card-add'){ const d = deckById(CQ.deckId); if(d) openCardEditor(d, null); }
    else if(act==='card-edit'){
      const d = deckById(CQ.deckId), c = d && d.cards.find(x => x.cid === +a.dataset.cid);
      if(c) openCardEditor(d, c);
    }
    else if(act==='card-del'){
      armOrRun(a, 'Удалить?', async () => {
        const d = deckById(CQ.deckId); if(!d) return;
        try{ await api('DELETE', '/api/cards/' + a.dataset.cid); await loadSets(); await loadSetDetail(d.sid); rerenderDeck(); toast('Карточка удалена'); }
        catch(ex){ toast(ex.message); }
      });
    }
    else if(act==='card-regen'){
      armOrRun(a, 'Заменить?', async () => {
        const d = deckById(CQ.deckId); if(!d) return;
        a.disabled = true; a.textContent = '…';
        try{ await api('POST', '/api/cards/' + a.dataset.cid + '/regenerate'); await loadSets(); await loadSetDetail(d.sid); rerenderDeck(); toast('Карточка заменена новой'); }
        catch(ex){ toast(ex.message); rerenderDeck(); }
      });
    }
    else if(act==='share-on' || act==='share-off'){
      const d = deckById(CQ.deckId); if(!d) return;
      try{
        if(act==='share-on') await api('POST', '/api/sets/' + d.sid + '/share');
        else await api('DELETE', '/api/sets/' + d.sid + '/share');
        await loadSets(); await loadSetDetail(d.sid);
        TOOL_OPEN = 'share'; rerenderDeck();
        toast(act==='share-on' ? 'Публичная ссылка создана' : 'Публичная ссылка отключена');
      }catch(ex){ toast(ex.message); }
    }
    else if(act==='share-copy'){
      const input = $('#shareUrl'); if(!input) return;
      try{ await navigator.clipboard.writeText(input.value); toast('Ссылка скопирована'); }
      catch(e){ input.select(); toast('Нажмите Ctrl+C, чтобы скопировать ссылку'); }
    }
    else if(act==='export-set'){
      const d = deckById(CQ.deckId); if(!d) return;
      const ext = {anki:'txt', csv:'csv', json:'json'}[a.dataset.fmt];
      try{ await downloadFile('/api/sets/' + d.sid + '/export?format=' + a.dataset.fmt, 'deck.' + ext); }
      catch(ex){ toast(ex.message); }
    }
    else if(act==='study-due'){
      const d = deckById(CQ.deckId), ids = d ? dueIds(d) : [];
      if(!d || !ids.length){ toast('Сейчас нечего повторять'); return; }
      pendingStudy = {id:d.id, ids};
      if((location.hash || '').slice(1)==='study-'+d.id) render(true); else location.hash = 'study-'+d.id;
    }
    else if(act==='tab'){ U.tab=a.dataset.tab; U.error=''; render(false); }
    else if(act==='remove-file'){ U.files.splice(parseInt(a.dataset.index,10), 1); render(false); }
    else if(act==='cancel'){ cancelGeneration(); render(false); }
    else if(act==='review-continue'){ continueAfterReview(); }
    else if(act==='plan-rebuild'){ startRebuild(); }
    else if(act==='plan-back'){ Object.assign(U, {phase:'form', graph:null, capacity:null, material:'', materialDirty:false, error:'', moreFiles:[], moreText:''}); clearDraft(); render(true); }
    else if(act==='remove-more-file'){ U.moreFiles.splice(parseInt(a.dataset.index,10), 1); refreshPlanMaterial(); }
    else if(act==='review-back'){ Object.assign(U,{phase:'form', step:0, note:''}); render(true); }
    else if(act==='reset'){ resetUpload(); render(false); }
    else if(act==='copy-shared'){
      if(!SHARED) return;
      if(!ME){
        try{ sessionStorage.setItem('shalfey-after-login', 'shared-' + SHARED.token); }catch(e){}
        toast('Войдите или зарегистрируйтесь, чтобы сохранить колоду');
        location.hash = 'auth'; return;
      }
      try{ const r = await api('POST', '/api/shared/' + SHARED.token + '/copy'); await loadSets(); toast('Колода сохранена в «Мои колоды»'); location.hash = 'deck-sv' + r.set_id; }
      catch(ex){ toast(ex.message); }
    }
    else if(act==='export-me'){ try{ await downloadFile('/api/me/export', 'shalfey-export.json'); }catch(ex){ toast(ex.message); } }
    else if(act==='install'){
      if(installPrompt){ installPrompt.prompt(); try{ await installPrompt.userChoice; }catch(e){} installPrompt = null; render(false); }
    }
    else if(act==='retry-boot'){ location.reload(); }
    else if(act==='auth-tab'){ location.hash = a.dataset.tab==='register' ? 'register' : 'auth'; }
    else if(act==='logout'){ logout(); }
    return;
  }
  if(e.target.closest('textarea,input,select,a')) return;
  const card = e.target.closest('.flip');
  if(card){
    if(card.id==='card') studyFlip();
    else card.classList.toggle('is-flipped');
  }
});
document.addEventListener('change', e=>{ if(e.target.name==='theme') setTheme(e.target.value); });
document.addEventListener('keydown', e=>{
  const t = e.target;
  if(t.matches && t.matches('[data-demo]') && (e.key==='Enter'||e.key===' ')){ e.preventDefault(); t.classList.toggle('is-flipped'); return; }
  if(S && t.id==='typedAnswer' && (e.ctrlKey || e.metaKey) && e.key==='Enter'){ e.preventDefault(); typedCheck(); return; }
  if(!S || !$('#card')) return;
  if(t.matches && t.matches('input,textarea,select')) return;
  const c = cur();
  if(e.key===' '){ e.preventDefault(); studyFlip(); return; }
  if(/^[1-4]$/.test(e.key)){
    const n=+e.key;
    if(c.type==='def'){ if(S.seen && n<=2) rate(n===2); }
    else if(!S.answered && n<=optionsOf(c).length) pick(n-1);
    return;
  }
  if((e.key==='Enter'||e.key==='ArrowRight') && c.type!=='def' && S.answered){ e.preventDefault(); next(); }
});

/* ---------- запуск ---------- */
(async function boot(){
  let offline = false;
  if(TOKEN && !ME){
    try{
      ME = await api('GET','/api/me');
      DB.settings.name = ME.name || DB.settings.name;
      if(ME.settings){
        DB.settings.goal = ME.settings.goal;
        DB.settings.shuffle = ME.settings.shuffle;
        DB.settings.mistakes = ME.settings.mistakes;
      }
      save();
      await loadSets();
      await loadExampleProgress();
      syncTimezone();
      syncPending();
    }catch(e){
      // 401 api() уже обработал (токен удалён) — покажем форму входа. Если сети нет, токен остаётся.
      offline = !!e.offline;
    }
  }
  syncAvatar();
  updateNetBanner();
  if(offline){
    app.innerHTML = `<div class="view"><section class="page-head"><h1>Нет соединения</h1>
      <p class="lead">Не удалось загрузить данные. Колоды, которые вы открывали раньше, станут доступны офлайн после первой загрузки при подключении к сети.</p>
      <div class="row"><button type="button" class="btn primary" data-action="retry-boot">Повторить</button></div></section></div>`;
    return;
  }
  restoreDraft();
  render(false);
})();

})();
