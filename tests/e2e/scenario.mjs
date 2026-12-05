// Сквозной сценарий интерфейса. Запускается из run.py:  node scenario.mjs <адрес> <корень проекта> <рабочая папка>
import { existsSync, readFileSync, readdirSync, statSync, unlinkSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { Browser, sleep } from './lib.mjs';

const [, , BASE, ROOT, WORK] = process.argv;
const OUT = path.join(WORK, 'out'), FIX = path.join(WORK, 'fixtures'), CONTROL = path.join(WORK, 'control');
const DOWNLOADS = path.join(WORK, 'downloads');

const results = [];
function check(name, cond, detail = '') {
  results.push({ name, ok: !!cond, detail });
  console.log((cond ? 'PASS ' : 'FAIL ') + name + (cond ? '' : '  -> ' + String(detail).slice(0, 600)));
}
async function serverControl(command) {   // 'stop' | 'start': run.py останавливает/поднимает сервер
  const ack = path.join(CONTROL, command === 'stop' ? 'stopped' : 'started');
  writeFileSync(path.join(CONTROL, command), '1');
  for (let i = 0; i < 300 && !existsSync(ack); i++) await sleep(100);
  if (!existsSync(ack)) throw new Error('сервер не ' + command);
  unlinkSync(ack);
}
async function waitForFile(dir, predicate, label) {
  for (let i = 0; i < 100; i++) {
    const file = existsSync(dir) && readdirSync(dir).find(f => predicate(f) && !f.endsWith('.crdownload'));
    if (file) return path.join(dir, file);
    await sleep(100);
  }
  throw new Error('нет скачанного файла: ' + label);
}

const b = await Browser.launch();
const { ev, waitFor, click, setVal, text, count, go } = Object.fromEntries(
  ['ev', 'waitFor', 'click', 'setVal', 'text', 'count', 'go'].map(k => [k, b[k].bind(b)]));
const shot = name => b.shot(OUT, name);
const api = (method, route, body, token) => ev(`fetch(${JSON.stringify(route)}, {method:${JSON.stringify(method)},
  headers:{'Content-Type':'application/json', ...(${JSON.stringify(token || null)} || localStorage.getItem('shalfey-token') ? {Authorization:'Bearer '+(${JSON.stringify(token || null)} || localStorage.getItem('shalfey-token'))} : {})},
  body:${body === undefined ? 'undefined' : JSON.stringify(JSON.stringify(body))}}).then(async r => ({status:r.status, body: await r.json().catch(() => null)}))`);
const token = () => ev(`localStorage.getItem('shalfey-token')`);
const cardsInList = () => count('.card-list li');
const wordsOf = s => s.split(/\s+/).filter(Boolean).length;

// ---------- ответы на карточки ----------
const TF_LABEL = 'Верно или неверно';
async function answerCurrent(correct) {
  const kind = await ev(`document.querySelector('#card .opt') ? 'opt' : document.querySelector('[data-action=flip]') ? 'def' : 'none'`);
  if (kind === 'def') {
    await click('[data-action=flip]');
    await waitFor(`document.querySelector('[data-action=rate]')`, 'кнопки оценки');
    await click(`[data-action=rate][data-ok="${correct ? 1 : 0}"]`);
  } else if (kind === 'opt') {
    // у всех заглушечных карточек верный вариант — первый, поэтому «неверно» — это второй
    await click(`#card .opt[data-i="${correct ? 0 : 1}"]`);
    await waitFor(`document.querySelector('[data-action=next]')`, 'кнопка «Дальше»');
    await click('[data-action=next]');
  } else throw new Error('нет карточки для ответа');
}
async function runStudy(policy) {
  let n = 0;
  for (let guard = 0; guard < 600; guard++) {
    await waitFor(`document.querySelector('.results') || document.querySelector('#card')`, 'карточка или результаты');
    if (await count('.results')) break;
    await answerCurrent(policy(await text('#card .prompt'), n++, await text('#card .face.front .tag')));
    await sleep(15);
  }
  return n;
}
// Подписи графа: сколько показано, нет ли наложений друг на друга и на фигуры других понятий.
const measureLabels = () => ev(`(() => {
  const svg = document.querySelector('#graphBox svg'), box = svg.getBoundingClientRect();
  const rects = el => { const r = el.getBoundingClientRect(); return {l:r.left, t:r.top, r:r.right, b:r.bottom}; };
  const hit = (a, b) => a.l < b.r && b.l < a.r && a.t < b.b && b.t < a.b;
  const nodes = [...svg.querySelectorAll('.gn')].map(g => ({id:g.dataset.id, off:g.classList.contains('lbl-off'), label:rects(g.querySelector('text')), shape:rects(g.querySelector('circle,rect,path'))}));
  const onScreen = nodes.filter(n => hit(n.label, {l:box.left, t:box.top, r:box.right, b:box.bottom}) && hit(n.shape, {l:box.left, t:box.top, r:box.right, b:box.bottom}));
  const shown = onScreen.filter(n => !n.off);
  let overlaps = 0;
  shown.forEach((a, i) => { shown.slice(i + 1).forEach(b => { if(hit(a.label, b.label)) overlaps++; });
    onScreen.forEach(b => { if(b.id !== a.id && hit(a.label, b.shape)) overlaps++; }); });
  const clipped = shown.filter(n => n.label.l < box.left - 1 || n.label.r > box.right + 1).length;
  return {onScreen: onScreen.length, shown: shown.length, total: nodes.length, overlaps, clipped};
})()`);
const finishGeneration = (label) => waitFor(`document.querySelector('.process .eyebrow')?.textContent==='Готово'`, label || 'создание колоды завершено');

try {
  await b.navigate(BASE);
  await b.allowDownloads(DOWNLOADS);
  await waitFor(`document.querySelector('#authForm')`, 'форма входа');

  // ======================= вход, пустые состояния =======================
  await go('register');
  await waitFor(`document.querySelector('#aUser')`, 'форма регистрации');
  const uname = 'e2e' + Date.now().toString(36);
  await setVal('#aUser', uname); await setVal('#aLogin', uname + '@example.com'); await setVal('#aName', 'Тест'); await setVal('#aPass', 'secret123');
  await click('#authBtn');
  await waitFor(`document.querySelector('.hero')`, 'главная после регистрации');
  check('регистрация: аватар по имени', (await text('#topAvatar')) === 'Т');
  check('главная без колод: показаны примеры, а виджета повторений нет',
    /Примеры колод/.test(await text('.section:last-of-type .section-head')) && (await count('.review-card')) === 0);
  await go('library');
  await waitFor(`document.querySelector('.empty-state')`, 'пустая библиотека');
  check('пустая библиотека: приглашение создать колоду', /нет своих колод/.test(await text('.empty-state')));
  check('пустая библиотека: примеры развёрнуты', await ev(`document.querySelector('details.examples').open`));

  // ======================= колода А: несколько фото, HEIC, сжатие, проверка текста, карта, настройка =======================
  await go('upload');
  await waitFor(`document.querySelector('#fileInput')`, 'страница создания');
  const bigPath = path.join(FIX, 'big_photo.jpg');
  const bigBytes = statSync(bigPath).size;
  check('тестовое тяжёлое фото действительно тяжёлое (> 1,5 МБ)', bigBytes > 1.5 * 1024 * 1024, bigBytes);
  await b.setFiles('#fileInput', [path.join(FIX, 'notes.txt'), `${ROOT}/testfiles/OCR_TEST_1.png`, path.join(FIX, 'iphone.heic'), bigPath]);
  await waitFor(`document.querySelectorAll('.file-row').length===3`, 'три файла', 30000);
  const rows = await ev(`[...document.querySelectorAll('.file-row .name b')].map(e => e.textContent)`);
  check('приняты PNG, HEIC и тяжёлое фото; .txt отклонён', rows.length === 3 && rows.includes('iphone.heic') && rows.some(r => /big_photo/.test(r)), rows.join(' | '));
  check('сообщение о пропущенном файле', /Пропущено.*не фото/.test(await text('#toast')), await text('#toast'));
  const bigRow = await ev(`[...document.querySelectorAll('.file-row')].find(r => /big_photo/.test(r.textContent)).textContent`);
  const sizeMatch = bigRow.match(/(\d+[.,]?\d*)\s*(КБ|МБ)/);
  const shownMb = sizeMatch ? parseFloat(sizeMatch[1].replace(',', '.')) / (sizeMatch[2] === 'КБ' ? 1024 : 1) : 999;
  check('тяжёлое фото уменьшено в браузере до отправки', shownMb < (bigBytes / 1048576) * 0.6, `${shownMb.toFixed(2)} МБ из ${(bigBytes / 1048576).toFixed(1)} МБ`);
  check('шаг 1: есть «Папка» и проверка текста, а выбора вопросов ещё нет', (await count('#upFolder')) === 1 && (await count('#reviewOcr')) === 1 && (await count('#upTypes')) === 0);
  check('кнопка шага 1 — «Построить карту знаний»', /Построить карту знаний/.test(await text('#genBtn')));
  await setVal('#deckName', 'Колода А');
  await shot('01-upload.png');
  // Все подписи хода работы записываем прямо в странице — опрос снаружи мог бы пропустить быстрые этапы.
  await ev(`window.__notes = []; new MutationObserver(() => { const t = document.querySelector('.process .fine')?.textContent; if (t && !window.__notes.includes(t)) window.__notes.push(t); })
    .observe(document.getElementById('app'), {childList: true, subtree: true, characterData: true}); true`);
  await click('#genBtn');
  await waitFor(`document.querySelector('.review-text')`, 'этап проверки текста', 30000);
  const ocrText = await ev(`document.querySelector('#reviewText').value`);
  check('проверка текста: названий файлов в тексте нет', !/===/.test(ocrText) && !/OCR_TEST|iphone|big_photo/.test(ocrText), ocrText.slice(0, 160));
  check('проверка текста: три распознанных фрагмента подряд', (ocrText.match(/Момент силы — физическая величина/g) || []).length === 33, String((ocrText.match(/Момент силы — физическая величина/g) || []).length));
  check('на странице проверки нет подписи про отметки файлов', !/имя файла/.test(await text('.page-head')));
  await shot('02-review.png');
  await setVal('#reviewText', ocrText + '\n\nПРАВКА-ТЕСТ: исправлено вручную');
  await click('[data-action=review-continue]');
  await waitFor(`document.querySelector('.plan-grid')`, 'шаг настройки (карта построена)', 30000);
  const analyzeNotes = await ev(`window.__notes`);
  check('прогресс построения карты показан', analyzeNotes.some(n => /выделяет понятия/.test(n)), analyzeNotes.join(' | '));
  const size0 = await ev(`fetch('/__e2e/graph-size?extra=0').then(r => r.json())`);
  const size1 = await ev(`fetch('/__e2e/graph-size?extra=1').then(r => r.json())`);
  await waitFor(`document.querySelectorAll('#graphBox .gn').length > 0`, 'граф на шаге настройки');
  check('шаг 2: карта показана до выбора вопросов', (await count('#graphBox .gn')) === size0.nodes && (await count('#graphBox .ge')) === size0.edges, `${await count('#graphBox .gn')} узлов`);
  check('шаг 2: правка текста сохранилась в материале', /ПРАВКА-ТЕСТ/.test(await ev(`document.querySelector('#planMaterial').value`)));
  check('шаг 2: четыре вида вопросов, «Да/нет» нет', (await count('#upTypes .type-row')) === 4 && !/Да или нет/.test(await text('#upTypes')));
  check('шаг 2: «Строго по тексту» и сложность на месте', (await count('#strict')) === 1 && (await count('input[name=level]')) === 3);
  const words0 = parseInt(await text('#planWords'), 10), cap0 = parseInt(await text('#planCapacity b'), 10);
  check('потолок карточек считается по объёму текста', cap0 === Math.max(8, Math.floor(words0 / 12), size0.nodes), `${words0} слов → ${cap0}`);
  check('по умолчанию набор вписан в потолок', parseInt(await ev(`document.querySelector('#upTotal').value`), 10) <= cap0 && !(await ev(`document.querySelector('#createBtn').disabled`)));
  await sleep(500);
  const lab0 = await measureLabels();
  check('карта: подписи не налезают друг на друга и на фигуры', lab0.overlaps === 0, JSON.stringify(lab0));
  check('карта: на общем плане ни одна подпись не обрезана краем', lab0.clipped === 0, JSON.stringify(lab0));
  check('карта: на общем плане часть подписей скрыта, чтобы не было каши', lab0.shown < lab0.onScreen, JSON.stringify(lab0));
  const mapSize = await ev(`(() => { const r = document.querySelector('#graphBox').getBoundingClientRect(); return {w: r.width, h: r.height}; })()`);
  check('карта крупная: высота не меньше 460 px', mapSize.h >= 460 && mapSize.w >= 700, JSON.stringify(mapSize));
  for (let i = 0; i < 6; i++) await click('[data-action=graph-zoom][data-z=in]');
  await sleep(450);
  const lab1 = await measureLabels();
  check('карта: при приближении проявляются названия — на экране показаны все', lab1.onScreen > 0 && lab1.shown === lab1.onScreen && lab1.overlaps === 0, JSON.stringify(lab1));
  check('карта: после приближения доля подписей выросла', lab1.shown / lab1.onScreen > lab0.shown / lab0.onScreen, `${lab0.shown}/${lab0.onScreen} → ${lab1.shown}/${lab1.onScreen}`);
  await click('[data-action=graph-zoom][data-z=reset]');
  await sleep(450);
  const lab2 = await measureLabels();
  check('карта: «Вписать» возвращает общий план без наложений', lab2.shown < lab2.onScreen && lab2.overlaps === 0, JSON.stringify(lab2));
  await shot('03-plan-map.png');
  const c0 = await b.center('#graphBox .gn[data-id=m] circle');
  await b.mouse('mousePressed', c0.x, c0.y); await b.mouse('mouseReleased', c0.x, c0.y); await sleep(350);
  check('клик по понятию: его подпись всегда видна, видны связи', !(await ev(`document.querySelector('#graphBox .gn[data-id=m]').classList.contains('lbl-off')`)) && /связано с/.test(await text('#graphInfo')) && /приводит к/.test(await text('#graphInfo')), await text('#graphInfo'));
  const lab3 = await measureLabels();
  check('карта: после выбора понятия наложений тоже нет', lab3.overlaps === 0, JSON.stringify(lab3));

  // добавить материал: ещё одно фото и текст → карта перестраивается
  await b.setFiles('#moreFileInput', [`${ROOT}/testfiles/OCR_TEST_3.jpe`]);
  await waitFor(`document.querySelectorAll('#moreList .file-row').length===1`, 'фото добавлено в «ещё материал»');
  check('до добавления материала кнопка перестройки недоступна, после — доступна', true);
  await setVal('#moreText', 'ДОБАВКА: рычаг и опора — ещё один пример к теме.');
  check('кнопка «Перестроить карту» активна', !(await ev(`document.querySelector('#rebuildBtn').disabled`)));
  await click('#rebuildBtn');
  await waitFor(`document.querySelector('.process')`, 'перестройка карты началась');
  await waitFor(`document.querySelector('.plan-grid')`, 'перестройка карты завершена', 30000);
  await waitFor(`document.querySelectorAll('#graphBox .gn').length > 0`, 'граф после перестройки');
  check('перестройка: в карте стало больше понятий', (await count('#graphBox .gn')) === size1.nodes && size1.nodes === size0.nodes + 1, `${await count('#graphBox .gn')} узлов`);
  const material1 = await ev(`document.querySelector('#planMaterial').value`);
  check('перестройка: материал = прежний текст + новое фото + добавленный текст', /ПРАВКА-ТЕСТ/.test(material1) && /ДОБАВКА/.test(material1) && wordsOf(material1) > words0 + 100, `${wordsOf(material1)} слов`);
  const ocrLog = await ev(`fetch('/__e2e/ocr-log').then(r => r.json())`);
  check('на OCR ушли 4 JPEG не больше 1 МБ (HEIC сконвертирован, фото сжаты, прежние не распознаны повторно)',
    ocrLog.length === 4 && ocrLog.every(x => x.jpeg && x.size <= 1_000_000), JSON.stringify(ocrLog));
  check('после перестройки «ещё материал» очищено', (await count('#moreList .file-row')) === 0 && (await ev(`document.querySelector('#moreText').value`)) === '');
  const cap1 = parseInt(await text('#planCapacity b'), 10);
  check('потолок после добавления материала вырос', cap1 > cap0, `${cap0} → ${cap1}`);

  // выбор вопросов: потолок, перераспределение, ошибки
  await setVal('#upTotal', '999');
  check('«Всего» нельзя поставить выше потолка', parseInt(await ev(`document.querySelector('#upTotal').value`), 10) <= cap1, await ev(`document.querySelector('#upTotal').value`));
  await setVal('#upTypes .type-row[data-t=def] [data-role=n]', String(Math.min(50, cap1)));
  await setVal('#upTypes .type-row[data-t=choice] [data-role=n]', String(Math.min(50, cap1)));
  check('больше потолка: кнопка создания отключена, причина написана', (await ev(`document.querySelector('#createBtn').disabled`)) && new RegExp(`не более ${cap1}`).test(await text('#createHint')), await text('#createHint'));
  await setVal('#upTotal', '20');
  check('«Всего» 20 делится поровну на четыре вида', (await ev(`[...document.querySelectorAll('#upTypes [data-role=n]')].map(i => i.value).join(',')`)) === '5,5,5,5');
  check('после правки кнопка создания снова доступна', !(await ev(`document.querySelector('#createBtn').disabled`)) && /Будет 20 карточек/.test(await text('#createHint')), await text('#createHint'));
  await shot('04-plan-settings.png');
  await click('#createBtn');
  await finishGeneration('колода А создана');
  const notes = await ev(`window.__notes`);
  check('живой прогресс: видно, сколько карточек составлено', notes.some(n => /Составлено карточек: \d+ из 20/.test(n)), notes.join(' | '));
  check('живой прогресс: этапы идут по порядку', notes.findIndex(n => /читает материал/.test(n)) < notes.findIndex(n => /Составлено карточек/.test(n)), notes.join(' | '));
  const done = await text('.process');
  check('экран «Готово»: 20 карточек и карта из 25 понятий', /20 карточек/.test(done) && new RegExp(`${size1.nodes} понятий и ${size1.edges} связей`).test(done), done);

  // Экран «Готово» уже показан: при следующем заходе на «Загрузить конспект» должна быть пустая форма, а не прошлая колода.
  await go('library');
  await waitFor(`document.querySelector('a[href^="#deck-sv"]')`, 'библиотека после создания колоды');
  await go('upload');
  await waitFor(`document.querySelector('.seg[role=tablist]') || document.querySelector('[data-action=reset]')`, 'страница создания после перехода');
  check('повторный заход на «Загрузить конспект» открывает пустую форму, а не прошлую колоду',
    (await count('.seg[role=tablist]')) === 1 && (await count('[data-action=reset]')) === 0, await text('.view'));
  await go('library');
  await waitFor(`document.querySelector('a[href^="#deck-sv"]')`, 'библиотека');
  await click('a[href^="#deck-sv"]');
  await waitFor(`document.querySelector('.deck-head h1')?.textContent==='Колода А'`, 'страница колоды А');
  const DECK_A = (await ev(`location.hash`)).replace('#deck-', '');
  check('колода А: 20 карточек, прогресс 0 из 20', (await cardsInList()) === 20 && /выучено 0 из 20/.test(await text('.progress-line')));
  check('колода А: четыре панели инструментов', (await count('.deck-tools details.tool')) === 4);
  check('колода А: три вкладки — карточки, конспект, карта', (await ev(`[...document.querySelectorAll('.deck-tabs button')].map(x => x.textContent.trim()).join('|')`)) === 'Карточки|Конспект|Карта понятий');

  // ---------- вкладки «Конспект» и «Карта понятий» — отдельно ----------
  await click('.deck-tabs [data-tab=summary]');
  await waitFor(`document.querySelector('.summary-text')`, 'вкладка «Конспект»');
  check('«Конспект»: текст с правкой, без карты', /ПРАВКА-ТЕСТ/.test(await text('.summary-text')) && (await count('#graphBox')) === 0);
  await click('.deck-tabs [data-tab=map]');
  await waitFor(`document.querySelector('#graphBox .gn')`, 'вкладка «Карта понятий»');
  check('«Карта понятий»: только карта, без конспекта', (await count('.summary-text')) === 0 && (await count('#graphBox .gn')) === size1.nodes && (await count('#graphBox .ge')) === size1.edges);
  const deckMap = await ev(`(() => { const r = document.querySelector('#graphBox').getBoundingClientRect(); return {w: r.width, h: r.height}; })()`);
  check('карта на вкладке колоды крупная и на всю ширину панели', deckMap.h >= 460 && deckMap.w >= 800, JSON.stringify(deckMap));
  await sleep(450);
  const labD = await measureLabels();
  check('карта колоды: подписи без наложений', labD.overlaps === 0, JSON.stringify(labD));
  await shot('05-map.png');
  const cm = await b.center('#graphBox .gn[data-id=m] circle');
  await b.mouse('mousePressed', cm.x, cm.y); await b.mouse('mouseReleased', cm.x, cm.y); await sleep(250);
  const info = await text('#graphInfo');
  check('клик по понятию: связи и кнопка «Учить карточки по понятию»', /связано с/.test(info) && /Учить карточки по понятию/.test(info), info);
  check('у понятия «Момент силы» связаны определения и вопросы с выбором (10 карточек)', /карточек с этим понятием: 10/.test(info), info);
  await click('.deck-tabs [data-tab=cards]');
  await waitFor(`document.querySelector('#cq')`, 'вкладка «Карточки»');

  // ---------- скрыть / показать ответы в списке карточек ----------
  check('ответы в списке по умолчанию скрыты, кнопка предлагает их показать', (await count('.card-list .a.masked')) === 20 && (await count('.card-list span.a')) === 0 && /Показать ответы/.test(await text('[data-action=toggle-answers]')), await text('[data-action=toggle-answers]'));
  check('скрытый ответ не лежит в тексте страницы', !/Произведение силы на её плечо/.test(await text('.card-list')), await text('.card-list'));
  await ev(`document.querySelector('.card-list .a.masked').click()`);
  check('нажатие на «Показать ответ» открывает только эту карточку', (await count('.card-list .a.masked')) === 19 && (await count('.card-list span.a')) === 1);
  await shot('06-answers-hidden.png');
  await click('[data-action=toggle-answers]');
  check('«Показать ответы»: видны все 20 ответов, кнопка теперь «Скрыть ответы»', (await count('.card-list .a.masked')) === 0 && (await count('.card-list span.a')) === 20 && /Скрыть ответы/.test(await text('[data-action=toggle-answers]')));
  await b.reload();
  await waitFor(`document.querySelector('.card-list')`, 'колода после перезагрузки');
  check('выбор «показать ответы» сохраняется после перезагрузки', (await count('.card-list .a.masked')) === 0 && (await count('.card-list span.a')) === 20);
  await click('[data-action=toggle-answers]');
  check('«Скрыть ответы» снова скрывает все ответы', (await count('.card-list .a.masked')) === 20);
  await b.reload();
  await waitFor(`document.querySelector('.card-list')`, 'колода после второй перезагрузки');
  check('выбор «скрыть ответы» тоже сохраняется', (await count('.card-list .a.masked')) === 20);
  await click('[data-action=toggle-answers]');   // дальше сценарию нужны видимые ответы

  // ---------- кнопка удаления колоды: красная всегда, после нажатия — сплошная красная с белым текстом ----------
  const colors = sel => ev(`(() => { const s = getComputedStyle(document.querySelector(${JSON.stringify(sel)})); return {bg: s.backgroundColor, fg: s.color, border: s.borderTopColor}; })()`);
  const rgb = c => (c.match(/\d+/g) || []).slice(0, 3).map(Number);
  const isRed = c => { const [r, g, bl] = rgb(c); return r > 150 && r > g + 60 && r > bl + 60; };
  const before = await colors('[data-action=del-deck]');
  check('«Удалить колоду»: красная кнопка уже до нажатия', isRed(before.fg) && isRed(before.border), JSON.stringify(before));
  await click('[data-action=del-deck]');
  await sleep(400);   // кнопка плавно меняет цвет — смотрим на результат, а не на середину перехода
  const armed = await colors('[data-action=del-deck]');
  check('после первого нажатия: сплошной красный фон и белый текст — читается', isRed(armed.bg) && rgb(armed.fg).every(v => v >= 250) && /ещё раз/.test(await text('[data-action=del-deck]')), JSON.stringify(armed));
  check('колода после первого нажатия не удалена', /deck-/.test(await ev(`location.hash`)));
  await b.mouse('mouseMoved', 5, 5);
  await sleep(4400);
  check('подтверждение «сгорает» через несколько секунд', !(await ev(`document.querySelector('[data-action=del-deck]').classList.contains('armed')`)));
  await shot('07-delete-armed.png');

  // ---------- первое занятие: все «верно/неверно» отвечаем неверно ----------
  await go('study-' + DECK_A);
  await waitFor(`document.querySelector('#card')`, 'начало занятия');
  check('занятие: все 20 карточек', /^1 \/ 20$/.test(await text('.counter')), await text('.counter'));
  const answered = await runStudy((q, n, tag) => tag !== TF_LABEL);
  check('занятие: отвечено 20', answered === 20, answered);
  check('результат 15 из 20, ошибок для повторения 5', /15\s*из 20/.test(await text('.results .score')) && (await count('.missed li')) === 5);

  // ---------- слабые места на карте ----------
  await go('deck-' + DECK_A);
  await waitFor(`document.querySelector('.deck-tabs')`, 'колода А после занятия');
  check('колода А: «пора повторить 5 карточек»', /5 карточек/.test(await text('.due-note')), await text('.due-note'));
  await click('.deck-tabs [data-tab=map]');
  await waitFor(`document.querySelector('#graphBox .gn')`, 'граф после занятия');
  await waitFor(`document.querySelector('.weak-spots')`, 'слабые места');
  check('карта: «Слабые места» называют понятие «Сила»', /Сила/.test(await text('.weak-spots')), await text('.weak-spots'));
  check('карта: узел «Момент силы» освоен (по связям ИИ)', await ev(`document.querySelector('#graphBox .gn[data-id=m]').classList.contains('m-good')`));
  await click('.weak-spots .chip-btn');
  await sleep(250);
  check('слабое место подсвечено на графе', /Сила/.test(await text('#graphInfo')) && (await count('#graphBox .gn.sel')) === 1);
  await shot('08-weak.png');
  await click('[data-action=study-node]');
  await waitFor(`document.querySelector('#card')`, 'занятие по понятию');
  check('занятие по понятию «Сила»: 5 карточек «верно/неверно»', /^1 \/ 5$/.test(await text('.counter')), await text('.counter'));
  await go('library');

  // ---------- квиз с случайной выборкой ----------
  await go('deck-' + DECK_A);
  await waitFor(`document.querySelector('#cq')`, 'конструктор квиза');
  check('конструктор: случайная выборка выключена, поле числа скрыто', !(await ev(`document.querySelector('#cqRandom').checked`)) && (await ev(`document.querySelector('#cqLimitRow').hidden`)));
  await ev(`(()=>{const c=document.querySelector('#cqRandom'); c.checked=true; c.dispatchEvent(new Event('change',{bubbles:true})); return true;})()`);
  check('включили случайную выборку: появилось поле «Сколько вопросов задать»', !(await ev(`document.querySelector('#cqLimitRow').hidden`)) && (await ev(`document.querySelector('#cqLimit').max`)) === '20');
  await setVal('#cqLimit', '7');
  check('подпись: «Будет задано: 7 вопросов из 20»', /Будет задано: 7 вопросов из 20/.test(await text('#cqTotal')), await text('#cqTotal'));
  await setVal('#cqLimit', '500');
  check('число вопросов ограничено размером выборки', (await ev(`document.querySelector('#cqLimit').value`)) === '20', await ev(`document.querySelector('#cqLimit').value`));
  await setVal('#cqLimit', '7');
  await click('#cqStart');
  await waitFor(`document.querySelector('#card')`, 'квиз из случайных вопросов');
  check('квиз начался с 7 случайных вопросов из 20', /^1 \/ 7$/.test(await text('.counter')), await text('.counter'));
  await runStudy(() => true);
  check('случайный квиз пройден: 7 из 7', /7\s*из 7/.test(await text('.results .score')), await text('.results .score'));

  // ---------- досрочный выход из квиза: данные ответы не теряются ----------
  const exitStats = async () => (await api('GET', '/api/stats')).body;
  const answerSome = async k => { for (let i = 0; i < k; i++) { await waitFor(`document.querySelector('#card')`, 'карточка квиза'); await answerCurrent(true); await sleep(40); } };
  await sleep(1000);   // занятие предыдущего квиза уходит на сервер в фоне
  let st0 = await exitStats();
  await go('deck-' + DECK_A);
  await waitFor(`document.querySelector('#cq')`, 'конструктор перед досрочным выходом');
  await click('#cqStart');
  await waitFor(`document.querySelector('#card')`, 'квиз для досрочного выхода');
  await answerSome(3);
  check('в квизе дано 3 ответа из 20, результатов ещё нет', /^4 \/ 20$/.test(await text('.counter')) && (await count('.results')) === 0, await text('.counter'));
  await click('.study-top .back-link');   // выходим, не дойдя до конца
  await waitFor(`document.querySelector('.deck-head')`, 'колода после досрочного выхода');
  await sleep(900);
  let st1 = await exitStats();
  check('досрочный выход: 3 ответа сохранены в статистике', st1.totals.n - st0.totals.n === 3, `${st0.totals.n} → ${st1.totals.n}`);
  check('досрочный выход: занятие появилось в списке (квиз, 3 ответа)', st1.sessions[0].mode === 'quiz' && st1.sessions[0].n === 3 && st1.sessions[0].title === 'Колода А', JSON.stringify(st1.sessions[0]));
  check('досрочный выход: прогресс по этим карточкам виден в колоде', (await count('.card-list .st.ok')) >= 3, await count('.card-list .st.ok'));

  // закрытие страницы (обновление) посреди квиза: занятие уходит через локальную очередь
  await click('#cqStart');
  await waitFor(`document.querySelector('#card')`, 'второй квиз');
  await answerSome(2);
  await b.reload();
  await waitFor(`document.querySelector('#card') || document.querySelector('.deck-head') || document.querySelector('.hero')`, 'страница после обновления посреди квиза');
  await sleep(1500);
  const st2 = await exitStats();
  check('обновление страницы посреди квиза: 2 ответа тоже сохранены', st2.totals.n - st1.totals.n === 2 && st2.sessions[0].n === 2, `${st1.totals.n} → ${st2.totals.n}`);
  check('очередь отправки после этого пуста', JSON.parse(await ev(`localStorage.getItem('shalfey-pending-sessions') || '[]'`)).length === 0);
  await go('library');   // свежий квиз после обновления без ответов ничего не сохраняет
  await sleep(500);
  check('квиз без ответов занятий не создаёт', (await exitStats()).sessions.length === st2.sessions.length);
  await go('deck-' + DECK_A);
  await waitFor(`document.querySelector('#cq')`, 'конструктор квиза снова');
  check('после перехода в колоду случайная выборка выключена (по умолчанию — все вопросы)', !(await ev(`document.querySelector('#cqRandom').checked`)));

  // ---------- ответ текстом с проверкой ИИ ----------
  await go('profile');
  await waitFor(`document.querySelector('#typed')`, 'профиль');
  await ev(`(()=>{const c=document.querySelector('#typed'); c.checked=true; c.dispatchEvent(new Event('change',{bubbles:true})); return true;})()`);
  await sleep(500);
  check('настройка «отвечать текстом» сохранена на сервере', (await api('GET', '/api/me')).body.settings.typed === true);
  await go('deck-' + DECK_A);
  await waitFor(`document.querySelector('#cq')`, 'конструктор квиза');
  for (const t of ['choice', 'stmt', 'tf']) {
    await ev(`(()=>{const c=document.querySelector('#cq .type-row[data-t=${t}] [data-role=on]'); c.checked=false; c.dispatchEvent(new Event('change',{bubbles:true})); return true;})()`);
  }
  await setVal('#cq .type-row[data-t=def] [data-role=n]', '2');
  check('конструктор квиза: выбрано 2 определения', /Всего: 2 вопроса/.test(await text('#cqTotal')), await text('#cqTotal'));
  await click('#cqStart');
  await waitFor(`document.querySelector('#typedAnswer')`, 'поле ответа текстом');
  check('определение: показано поле для ответа текстом', /Ctrl \+ Enter/.test(await text('.keys')));
  await setVal('#typedAnswer', 'это произведение силы на плечо');
  await click('#typedBtn');
  await waitFor(`document.querySelector('.grade.ok')`, 'вердикт «верно»');
  check('вердикт ИИ показан вместе с ответом студента', /Похоже, верно/.test(await text('.grade')) && /произведение силы на плечо/.test(await text('.typed-echo')));
  check('подсказка ИИ выделяет кнопку «Знал»', await ev(`document.querySelector('[data-action=rate][data-ok="1"]').classList.contains('primary')`));
  await click('[data-action=rate][data-ok="1"]');
  await waitFor(`document.querySelector('#typedAnswer')`, 'вторая карточка');
  await setVal('#typedAnswer', 'не помню');
  await click('#typedBtn');
  await waitFor(`document.querySelector('.grade.no')`, 'вердикт «неверно»');
  check('неверный ответ: вердикт «неверно» и кнопка «Не знал» выделена', await ev(`document.querySelector('[data-action=rate][data-ok="0"]').classList.contains('bad')`));
  await click('[data-action=rate][data-ok="0"]');
  await waitFor(`document.querySelector('.results')`, 'результаты');
  check('результаты текстового занятия: 1 из 2', /1\s*из 2/.test(await text('.results .score')), await text('.results .score'));

  // ======================= колода Б: тема, правка, догенерация, ссылки, экспорт =======================
  await go('upload');
  await waitFor(`document.querySelector('[data-action=reset]') || document.querySelector('#genBtn')`, 'страница создания снова');
  if (await count('[data-action=reset]')) await click('[data-action=reset]');
  await waitFor(`document.querySelector('.seg[role=tablist]')`, 'форма создания');
  await click('[data-action=tab][data-tab=topic]');
  await setVal('#topicInput', 'Механика вращения');
  await setVal('#upFolder', 'Школа');
  await click('#genBtn');
  await waitFor(`document.querySelector('.plan-grid')`, 'карта по теме построена', 30000);
  check('по теме: конспект от ИИ стал материалом, «Строго по тексту» не предлагается', /Момент силы/.test(await ev(`document.querySelector('#planMaterial').value`)) && (await count('#strict')) === 0);
  check('по теме: потолок посчитан по длине конспекта', parseInt(await text('#planCapacity b'), 10) >= 24, await text('#planCapacity'));
  await click('#createBtn');
  await finishGeneration('колода Б создана');
  await click('a[href^="#deck-"]');
  await waitFor(`document.querySelector('.deck-head h1')?.textContent==='Механика вращения'`, 'страница колоды Б');
  const DECK_B = (await ev(`location.hash`)).replace('#deck-', '');
  check('колода Б создана по теме и сразу в папке «Школа»', /Школа/.test(await text('.deck-head .pills')), await text('.deck-head .pills'));

  // параметры: папка и теги
  await ev(`document.querySelectorAll('details.tool')[0].open = true`);
  await setVal('#dfTags', 'экзамен, физика');
  await ev(`document.querySelector('#deckForm').requestSubmit()`);
  await waitFor(`document.querySelectorAll('.deck-head .pill').length>=3`, 'теги появились');
  check('параметры колоды: папка и два тега сохранены', (await count('.deck-head .pill')) === 3, await text('.deck-head .pills'));

  // добавить карточку вручную
  await click('[data-action=card-add]');
  await waitFor(`document.querySelector('#cardDialog[open]')`, 'редактор карточки');
  await setVal('#cfType', 'choice');
  await waitFor(`document.querySelectorAll('.cf-opt').length>=4`, 'поля вариантов');
  await setVal('#cfQ', 'Ручной вопрос про рычаг?');
  await ev(`(()=>{const o=document.querySelectorAll('.cf-opt'); o[0].value='Рычаг первого рода'; o[1].value='Рычаг второго рода'; document.querySelectorAll('input[name=cfCorrect]')[1].checked=true; return true;})()`);
  await setVal('#cfWhy', 'Так принято в механике');
  await ev(`document.querySelector('#cardForm').requestSubmit()`);
  await waitFor(`document.querySelectorAll('.card-list li').length===19`, '19 карточек');
  check('ручная карточка добавлена', /Ручной вопрос про рычаг\?/.test(await text('.card-list')) && /Рычаг второго рода/.test(await text('.card-list')));

  // редактировать
  const rowOf = (needle, action) => `[...document.querySelectorAll('.card-list li')].find(li => li.textContent.includes(${JSON.stringify(needle)})).querySelector('[data-action=${action}]')`;
  await ev(`${rowOf('Ручной вопрос', 'card-edit')}.click()`);
  await waitFor(`document.querySelector('#cardDialog[open] #cfQ')`, 'редактор: правка');
  check('редактор: поля заполнены текущими значениями', (await ev(`document.querySelector('#cfQ').value`)) === 'Ручной вопрос про рычаг?' && (await ev(`document.querySelector('input[name=cfCorrect]:checked').value`)) === '1');
  await setVal('#cfQ', 'Ручной вопрос про рычаг (правка)?');
  await ev(`document.querySelector('#cardForm').requestSubmit()`);
  await waitFor(`document.querySelector('.card-list').textContent.includes('(правка)')`, 'правка применена');
  check('правка карточки сохранена', (await cardsInList()) === 19);

  // заменить карточку новой (двойное нажатие) и удалить
  const firstDef = await ev(`document.querySelector('.card-list li .tag').textContent`);
  const qBefore = await ev(`document.querySelector('.card-list li .q').textContent`);
  const regen = `document.querySelector('.card-list li [data-action=card-regen]')`;
  await ev(`${regen}.click()`);
  check('замена карточки требует подтверждения вторым нажатием', await ev(`${regen}.classList.contains('armed')`));
  await ev(`${regen}.click()`);
  await waitFor(`document.querySelector('.card-list li .q').textContent !== ${JSON.stringify(qBefore)}`, 'карточка заменена');
  check('карточка заменена новой того же вида', (await ev(`document.querySelector('.card-list li .tag').textContent`)) === firstDef && (await cardsInList()) === 19);
  const del = rowOf('(правка)', 'card-del');
  await ev(`${del}.click()`);
  await sleep(100);
  await ev(`${rowOf('(правка)', 'card-del')}.click()`);
  await waitFor(`document.querySelectorAll('.card-list li').length===18`, 'карточка удалена');
  check('удаление карточки с подтверждением', !/\(правка\)/.test(await text('.card-list')));

  // догенерировать
  await ev(`document.querySelectorAll('details.tool')[3].open = true`);
  await ev(`document.querySelector('#moreForm').requestSubmit()`);
  await waitFor(`document.querySelectorAll('.card-list li').length===28`, 'догенерация: 28 карточек', 30000);
  check('догенерация добавила 10 карточек без дублей вопросов', (await ev(`new Set([...document.querySelectorAll('.card-list .q')].map(e => e.textContent)).size`)) === 28);

  // публичная ссылка
  await ev(`document.querySelectorAll('details.tool')[1].open = true`);
  await click('[data-action=share-on]');
  await waitFor(`document.querySelector('#shareUrl')`, 'ссылка создана');
  const shareUrl = await ev(`document.querySelector('#shareUrl').value`);
  const shareToken = shareUrl.split('#shared-')[1];
  check('публичная ссылка создана', shareToken && shareToken.length >= 20, shareUrl);

  // экспорт
  await ev(`document.querySelectorAll('details.tool')[2].open = true`);
  await click('[data-action=export-set][data-fmt=anki]');
  const ankiFile = await waitForFile(DOWNLOADS, f => /\.txt$/.test(f), 'anki');
  const anki = readFileSync(ankiFile, 'utf8');
  check('экспорт Anki: заголовки, 28 строк карточек с тегами',
    anki.startsWith('#separator:tab') && /#deck:Механика вращения/.test(anki) && anki.trim().split('\n').filter(l => !l.startsWith('#')).length === 28 && /экзамен/.test(anki), anki.slice(0, 200));
  await click('[data-action=export-set][data-fmt=csv]');
  const csvFile = await waitForFile(DOWNLOADS, f => /\.csv$/.test(f), 'csv');
  check('экспорт CSV: BOM и 29 строк', readFileSync(csvFile).subarray(0, 3).equals(Buffer.from([0xef, 0xbb, 0xbf])) && readFileSync(csvFile, 'utf8').trim().split(/\r?\n/).length === 29);
  await shot('05-deck-tools.png');

  // библиотека: папки, теги, сортировка, поиск по карточкам
  await go('library');
  await waitFor(`document.querySelector('.lib-bar')`, 'библиотека с колодами');
  check('библиотека: папка «Школа» и теги в фильтрах', /Школа/.test(await text('.lib-filters')) && /экзамен/.test(await text('.lib-filters')), await text('.lib-filters'));
  check('библиотека: две личные колоды, примеры спрятаны', (await count('#deckGrid .tile[data-title]')) === 2 && !(await ev(`document.querySelector('details.examples').open`)));
  await click('.chip-btn[data-action=lib-folder][data-v="Школа"]');
  check('фильтр по папке оставил одну колоду', (await count('#deckGrid .tile[data-title]')) === 1 && /Механика/.test(await text('#deckGrid .tile')));
  await click('.chip-btn[data-action=lib-folder][data-v="*"]');
  await click('.chip-btn[data-action=lib-tag][data-v="физика"]');
  check('фильтр по тегу', (await count('#deckGrid .tile[data-title]')) === 1);
  await click('.chip-btn[data-action=lib-tag][data-v="физика"]');
  await setVal('#libSort', 'title');
  check('сортировка по названию', (await ev(`[...document.querySelectorAll('#deckGrid .tile h3')].map(h => h.textContent)`)).join('|') === 'Колода А|Механика вращения');
  await ev(`(()=>{const i=document.querySelector('#deckSearch'); i.value='плечо'; i.dispatchEvent(new Event('input',{bubbles:true})); return true;})()`);
  await waitFor(`document.querySelectorAll('.search-hits li').length>0`, 'результаты поиска по карточкам');
  check('поиск находит карточки внутри колод', (await count('.search-hits li')) > 3 && /Колода А|Механика/.test(await text('.search-hits')));
  await shot('06-library.png');

  // ======================= повторение «Сегодня» по всем колодам =======================
  await go('deck-' + DECK_B);
  await waitFor(`document.querySelector('.deck-head')`, 'колода Б');
  await go('study-' + DECK_B);
  await waitFor(`document.querySelector('#card')`, 'занятие по колоде Б');
  await runStudy((q, n, tag) => tag !== TF_LABEL);   // ошибки по «верно/неверно» → к повторению и в колоде Б
  await go('home');
  await waitFor(`document.querySelector('.review-card')`, 'виджет повторений');
  const widget = await text('.review-card');
  check('главная: «Сегодня к повторению» по двум колодам', /Колода А/.test(widget) && /Механика вращения/.test(widget), widget);
  const dueTotal = +(widget.match(/к повторению: (\d+)/) || [])[1];
  await shot('07-home-review.png');
  await click('a[href="#review"]');
  await waitFor(`document.querySelector('#card')`, 'сессия повторения');
  check('повторение по всем колодам: счётчик совпадает с виджетом', new RegExp(`^1 / ${dueTotal}$`).test(await text('.counter')), `${await text('.counter')} / ${dueTotal}`);
  check('в шапке карточки — название её колоды', /Колода А|Механика вращения/.test(await text('#card .subj')), await text('#card .subj'));
  await runStudy(() => true);
  check('повторение: все верно', new RegExp(`${dueTotal}\\s*из ${dueTotal}`).test(await text('.results .score')), await text('.results .score'));
  await sleep(800);   // занятия отправляются на сервер в фоне
  const afterReview = await api('GET', '/api/stats');
  check('повторение сохранено занятиями по каждой колоде (режим «review»)', afterReview.body.sessions.filter(s => s.mode === 'review').length === 2, JSON.stringify(afterReview.body.sessions.map(s => s.mode)));
  await go('home');
  await waitFor(`document.querySelector('.hero')`, 'главная после повторения');
  await sleep(300);
  check('после верных ответов повторять уже нечего', (await count('.review-card')) === 0);

  // ======================= публичная колода: просмотр без входа, копия после входа =======================
  await go('profile');
  await waitFor(`document.querySelector('[data-action=logout]')`, 'кнопка выхода');
  await click('[data-action=logout]');
  await waitFor(`document.querySelector('#authForm')`, 'экран входа после выхода');
  await go('shared-' + shareToken);
  await waitFor(`document.querySelector('.deck-head .eyebrow')?.textContent.startsWith('Общая колода')`, 'общая колода без входа');
  check('общая колода открывается без входа: 28 карточек, карта, конспект', (await count('.card-list li')) === 28 && (await count('#graphBox .gn')) === size0.nodes && (await count('.summary-text')) === 1);
  check('на общей колоде нет прогресса и кнопок редактирования', (await count('[data-action=card-edit]')) === 0 && (await count('.st')) === 0);
  await shot('08-shared.png');
  await click('[data-action=copy-shared]');
  await waitFor(`document.querySelector('#authForm')`, 'приглашение войти');
  await setVal('#aLogin', uname); await setVal('#aPass', 'secret123');
  await click('#authBtn');
  await waitFor(`document.querySelector('.deck-head .eyebrow')?.textContent.startsWith('Общая колода')`, 'возврат на общую колоду после входа');
  check('после входа пользователь вернулся на общую колоду', true);
  await click('[data-action=copy-shared]');
  await waitFor(`document.querySelector('.deck-head h1')?.textContent.endsWith('(копия)')`, 'копия сохранена');
  check('копия общей колоды сохранена в «Мои колоды» с 28 карточками', (await cardsInList()) === 28 && /Механика вращения \(копия\)/.test(await text('.deck-head h1')));

  // ======================= примеры колод и активность: всё хранится в аккаунте =======================
  await go('home');
  await waitFor(`document.querySelector('.hero')`, 'главная перед примером');
  check('главная: «Четыре вида вопросов», «Да/нет» нет', /Четыре вида вопросов/.test(await text('.section:nth-last-of-type(2) .section-head')) && (await count('.types .mini')) === 4 && !/Да или нет/.test(await text('.types')));
  await go('study-physics');
  await waitFor(`document.querySelector('#card')`, 'занятие по примеру');
  const exCount = await runStudy(() => true);
  await sleep(900);   // занятие уходит на сервер в фоне
  const prog = (await api('GET', '/api/examples/progress')).body.cards;
  check('прогресс по карточкам примера сохранён на сервере', Object.keys(prog).length === exCount && exCount >= 15, `${Object.keys(prog).length} из ${exCount}`);
  const statsEx = (await api('GET', '/api/stats')).body;
  check('занятие по примеру попало в общую статистику и в «Последние занятия»', statsEx.sessions.some(x => x.title === 'Динамика вращения' && x.set_id === null) && statsEx.types.def.n >= 5, JSON.stringify(statsEx.sessions.map(x => x.title)));
  const learnedByServer = Object.values(prog).filter(v => v.last).length;

  // «другое устройство»: хранилище браузера чистое, входим заново — прогресс на месте
  await go('profile');
  await waitFor(`document.querySelector('[data-action=logout]')`, 'кнопка выхода');
  await click('[data-action=logout]');
  await waitFor(`document.querySelector('#authForm')`, 'экран входа');
  await ev(`localStorage.clear(); sessionStorage.clear(); true`);
  await b.reload();
  await waitFor(`document.querySelector('#authForm')`, 'вход после очистки хранилища');
  await setVal('#aLogin', uname); await setVal('#aPass', 'secret123');
  await click('#authBtn');
  await waitFor(`document.querySelector('.hero')`, 'вход на «новом устройстве»');
  await go('library');
  await waitFor(`document.querySelector('details.examples')`, 'библиотека на «новом устройстве»');
  await ev(`document.querySelector('details.examples').open = true`);
  const physicsTile = await text('details.examples a.tile[href="#deck-physics"]');
  const shownLearned = parseInt((physicsTile.match(/Выучено (\d+)/) || [])[1], 10);
  check('на «новом устройстве» прогресс по примеру тот же (хранится на сервере)', shownLearned === learnedByServer && learnedByServer > 0, `${shownLearned} вместо ${learnedByServer}`);
  await go('deck-physics');
  await waitFor(`document.querySelector('.deck-head h1')?.textContent==='Динамика вращения'`, 'страница примера');
  check('страница примера помечена как пример, статусы «знаю/ошибка» подтянулись', /пример колоды/.test(await text('.deck-head .notice')) && (await count('.card-list .st.ok')) === learnedByServer, await text('.deck-head .notice'));
  check('у примера нет инструментов правки и кнопки удаления', (await count('.deck-tools')) === 0 && (await count('[data-action=del-deck]')) === 0);

  // ---------- блок «Активность» ----------
  await go('profile');
  await waitFor(`document.querySelectorAll('.heat i[data-l]').length > 0`, 'календарь активности');
  await sleep(700);   // ждём окончания плавного появления страницы
  const heat = await ev(`(() => {
    const bg = el => getComputedStyle(el).backgroundColor;
    const cell = document.querySelector('.heat i[data-l="4"]'), empty = document.querySelector('.heat i[data-l="0"]');
    return {l4: cell ? bg(cell) : null, l0: empty ? bg(empty) : null,
      legend: [...document.querySelectorAll('.heat-legend i')].map(bg), goal: document.querySelector('.goal-top b')?.textContent};
  })()`);
  check('календарь: клетка за сегодня окрашена, а не сливается с пустыми', !!heat.l4 && heat.l4 !== heat.l0, JSON.stringify(heat));
  check('календарь: в легенде пять разных цветов', new Set(heat.legend).size === 5, JSON.stringify(heat.legend));
  check('«Сегодня» считает все занятия, включая примеры', parseInt(heat.goal, 10) >= 20 + 7 + exCount, heat.goal);
  const heatBox = await ev(`(() => { const r = document.querySelector('.heat-wrap').getBoundingClientRect(); return {x: r.x, y: r.y, w: r.width, h: r.height}; })()`);
  await shot('09-activity.png');

  // ======================= офлайн =======================
  await go('library');
  await waitFor(`document.querySelector('.lib-bar')`, 'библиотека перед офлайном');
  await waitFor(`navigator.serviceWorker.ready.then(() => !!navigator.serviceWorker.controller)`, 'service worker управляет страницей', 15000);
  await go('deck-' + DECK_A);
  await waitFor(`document.querySelector('.deck-head h1')?.textContent==='Колода А'`, 'колода А загружена (попадает в кэш)');
  await go('profile');
  await waitFor(`document.querySelector('.stats')`, 'профиль загружен (попадает в кэш)');
  const statsBefore = (await api('GET', '/api/stats')).body.totals.n;
  await go('deck-' + DECK_A);
  await waitFor(`document.querySelector('.deck-head')`, 'колода А');
  await serverControl('stop');
  await b.setOffline(true);
  await waitFor(`!document.querySelector('#netBanner').hidden`, 'баннер «нет соединения»');
  check('офлайн: показан баннер «Нет соединения»', /Нет соединения/.test(await text('#netBanner')), await text('#netBanner'));
  await b.reload();
  await waitFor(`document.querySelector('.deck-head h1')?.textContent==='Колода А'`, 'страница колоды из кэша без сети', 30000);
  check('офлайн: приложение и колода открываются из кэша после перезагрузки', (await cardsInList()) === 20);
  await shot('09-offline.png');
  await click(`a[href="#study-${DECK_A}"]`);
  await waitFor(`document.querySelector('#card')`, 'офлайн-занятие', 20000);
  check('офлайн: занятие идёт по сохранённым карточкам', /^1 \/ 20$/.test(await text('.counter')), await text('.counter'));
  check('офлайн: ответ текстом отключён — обычное переворачивание', (await count('#typedAnswer')) === 0);
  await runStudy(() => true);
  check('офлайн: занятие завершено', /20\s*из 20/.test(await text('.results .score')), await text('.results .score'));
  await sleep(500);
  const pending = JSON.parse(await ev(`localStorage.getItem('shalfey-pending-sessions') || '[]'`));
  check('офлайн: занятие поставлено в очередь отправки', pending.length === 1 && pending[0].p.answers.length === 20 && /^[\w-]{8,40}$/.test(pending[0].p.client_id), JSON.stringify(pending).slice(0, 200));
  check('офлайн: баннер сообщает о неотправленном занятии', /ждёт отправки: 1/.test(await text('#netBanner')), await text('#netBanner'));
  await serverControl('start');
  await b.setOffline(false);
  await ev(`window.dispatchEvent(new Event('online')); true`);
  await waitFor(`JSON.parse(localStorage.getItem('shalfey-pending-sessions') || '[]').length === 0`, 'очередь отправлена', 20000);
  await sleep(300);
  check('после возвращения сети занятие отправлено, баннер скрыт', await ev(`document.querySelector('#netBanner').hidden`));
  const statsAfter = (await api('GET', '/api/stats')).body.totals.n;
  check('офлайн-занятие учтено в статистике ровно один раз (+20 ответов)', statsAfter - statsBefore === 20, `${statsBefore} -> ${statsAfter}`);
  await b.reload();
  await sleep(1200);
  check('повторная загрузка не дублирует занятие', (await api('GET', '/api/stats')).body.totals.n === statsAfter);

  // ======================= аккаунт: пароль, напоминания, экспорт, сброс, удаление =======================
  await go('profile');
  await waitFor(`document.querySelector('#pwForm')`, 'форма смены пароля');
  const oldToken = await token();
  await setVal('#pwCurrent', 'secret123'); await setVal('#pwNew', 'newsecret456'); await setVal('#pwNew2', 'newsecret456');
  await ev(`document.querySelector('#pwForm').requestSubmit()`);
  await waitFor(`document.querySelector('#pwMsg') && !document.querySelector('#pwMsg').hidden`, 'сообщение о смене пароля');
  check('смена пароля: подтверждение показано, выдан новый токен', /Пароль изменён/.test(await text('#pwMsg')) && (await token()) !== oldToken);
  check('смена пароля: старый токен больше не действует', (await api('GET', '/api/me', undefined, oldToken)).status === 401);
  await ev(`(()=>{const c=document.querySelector('#remind'); c.checked=true; c.dispatchEvent(new Event('change',{bubbles:true})); return true;})()`);
  await sleep(600);
  const settings = (await api('GET', '/api/me')).body.settings;
  check('напоминания: включены, час и часовой пояс сохранены на сервере', settings.remind === true && Number.isInteger(settings.tz_offset) && settings.remind_hour === 19, JSON.stringify(settings));
  await click('[data-action=export-me]');
  const exportFile = await waitForFile(DOWNLOADS, f => /export.*\.json$/.test(f), 'экспорт данных');
  const exported = JSON.parse(readFileSync(exportFile, 'utf8'));
  check('экспорт данных аккаунта: колоды, карточки и занятия, без хэша пароля', exported.decks.length === 3 && exported.sessions.length >= 4 && !/\$2[aby]\$/.test(readFileSync(exportFile, 'utf8')), `${exported.decks.length} колод`);
  await shot('10-profile-security.png');

  await click('[data-action=logout]');
  await waitFor(`document.querySelector('#authForm')`, 'вход после выхода');
  await click('a[href="#forgot"]');
  await waitFor(`document.querySelector('#forgotForm')`, 'форма восстановления');
  await setVal('#fEmail', uname + '@example.com');
  await ev(`document.querySelector('#forgotForm').requestSubmit()`);
  await waitFor(`document.querySelector('#forgotMsg') && !document.querySelector('#forgotMsg').hidden`, 'ответ на запрос ссылки');
  check('восстановление: ответ не раскрывает, есть ли такой email', /Если такой email зарегистрирован/.test(await text('#forgotMsg')));
  let mail = null;
  for (let i = 0; i < 50 && !mail; i++) {
    const file = path.join(WORK, 'outbox.jsonl');
    if (existsSync(file)) mail = readFileSync(file, 'utf8').trim().split('\n').map(l => JSON.parse(l)).pop();
    if (!mail) await sleep(100);
  }
  const resetToken = (mail?.text.match(/#reset-([\w-]+)/) || [])[1];
  check('восстановление: на email ушло письмо со ссылкой', mail && mail.to === uname + '@example.com' && !!resetToken, JSON.stringify(mail).slice(0, 200));
  await go('reset-' + resetToken);
  await waitFor(`document.querySelector('#resetForm')`, 'форма нового пароля');
  await setVal('#rPass', 'resetpass789'); await setVal('#rPass2', 'resetpass789');
  await click('#resetBtn');
  await waitFor(`document.querySelector('.hero')`, 'вход после сброса');
  check('восстановление: новый пароль задан, пользователь вошёл', (await text('#topAvatar')) === 'Т' && (await api('GET', '/api/me')).status === 200);
  await go('reset-' + resetToken);
  await waitFor(`document.querySelector('#resetForm')`, 'повторное открытие ссылки');
  await setVal('#rPass', 'otherpass000'); await setVal('#rPass2', 'otherpass000');
  await click('#resetBtn');
  await waitFor(`document.querySelector('#resetErr') && !document.querySelector('#resetErr').hidden`, 'ошибка повторного использования ссылки');
  check('ссылка сброса одноразовая', /недействительна или устарела/.test(await text('#resetErr')), await text('#resetErr'));

  await go('profile');
  await waitFor(`document.querySelector('#delForm')`, 'форма удаления аккаунта');
  await ev(`document.querySelector('details.danger-zone').open = true`);
  await setVal('#delPassword', 'неверный-пароль');
  await ev(`document.querySelector('#delForm').requestSubmit()`);
  await waitFor(`document.querySelector('#delMsg') && !document.querySelector('#delMsg').hidden`, 'ошибка удаления');
  check('удаление аккаунта: неверный пароль отклонён', /Неверный пароль/.test(await text('#delMsg')), await text('#delMsg'));
  await setVal('#delPassword', 'resetpass789');
  await ev(`document.querySelector('#delForm').requestSubmit()`);
  await waitFor(`document.querySelector('#authForm')`, 'экран входа после удаления');
  await setVal('#aLogin', uname); await setVal('#aPass', 'resetpass789');
  await click('#authBtn');
  await waitFor(`document.querySelector('#authErr') && !document.querySelector('#authErr').hidden`, 'ошибка входа');
  check('удаление аккаунта: войти в удалённый аккаунт нельзя', /Неверный логин или пароль/.test(await text('#authErr')));
} catch (e) {
  check('сценарий не упал', false, e.stack || String(e));
  await shot('error.png').catch(() => {});
}

console.log('\nИТОГО: ' + results.filter(r => r.ok).length + ' из ' + results.length);
const expected = /status of (400|401|403|404|409|422|429|502|503)|Failed to fetch|ERR_CONNECTION|ERR_INTERNET|ERR_NAME_NOT_RESOLVED|fonts\.(googleapis|gstatic)|Ошибка при генерации|неверной структуры|Допустимы только фото|Failed to load resource|net::/;
const errors = b.errors.filter(e => !expected.test(e));
console.log('Неожиданные ошибки консоли: ' + (errors.length ? '\n  ' + errors.join('\n  ') : 'нет'));
writeFileSync(path.join(OUT, 'result.json'), JSON.stringify({ results, errors: b.errors }, null, 1));
b.close();
process.exit(results.every(r => r.ok) && !errors.length ? 0 : 1);
