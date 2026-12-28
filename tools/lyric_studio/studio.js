'use strict'
const $ = (id) => document.getElementById(id)
const data = JSON.parse($('data').textContent)
const { duration, rows: original, extra: detached } = data
const timeline = () => original.map(({ start, end }) => ({ start, end, ok: false }))
let rows = timeline(),
  extra = detached.map((part) => part.enabled === true),
  filter = 'all'
let i = Math.max(
    0,
    original.findLastIndex((r) => r.start <= data.focus),
  ),
  source = 'lead'
let left = 0,
  right = 1,
  pos = 0,
  until = 0,
  from = 0,
  loop = false,
  frame = 0,
  drag = null,
  dirty = false
const audio = { lead: new Audio(data.lead), mix: new Audio(data.mix) }
const canvas = $('detail')
const clock = (t, ms = true) => {
  const parts = [Math.floor(t / 60000), Math.floor(t / 1000) % 60]
  return (
    parts.map((n) => String(n).padStart(2, '0')).join(':') +
    (ms ? '.' + String(t % 1000).padStart(3, '0') : '')
  )
}
const clamp = (v, l, h) => Math.max(l, Math.min(h, v))
const pressed = (k, b) => $(k).setAttribute('aria-pressed', String(b))
const message = (t) => ($('msg').textContent = t)
const pending = (n) => original[n].flags.length > 0 && !rows[n].ok
const changed = (n) =>
  rows[n].start !== (original[n].sourceStart ?? original[n].baseStart) ||
  rows[n].end !== (original[n].sourceEnd ?? original[n].baseEnd)
const view = () =>
  rows
    .map((_, n) => n)
    .filter((n) => filter === 'all' || (filter === 'pending' ? pending(n) : changed(n)))
const put = (el, tag, text) => {
  const node = document.createElement(tag)
  node.textContent = text
  el.append(node)
  return node
}
function playlist(scroll = false) {
  const q = $('queue'),
    y = q.scrollTop
  q.replaceChildren()
  const active = view(),
    waiting = rows.filter((_, n) => pending(n)).length
  for (const k of ['all', 'pending', 'changed']) pressed(k, filter === k)
  $('all').textContent = '全部 ' + rows.length
  $('pending').textContent = '待听 ' + waiting
  $('count').textContent = waiting ? '还有 ' + waiting + ' 句建议复听' : '已无待听提示'
  for (const n of active) {
    const b = put(q, 'button', '')
    b.className = 'lyric'
    b.setAttribute('aria-current', String(n === i))
    b.title = original[n].lines[0]
    put(b, 'time', clock(rows[n].start, false))
    put(b, 'span', b.title)
    put(b, 'i', rows[n].ok ? '✓' : pending(n) ? '•' : '')
    b.onclick = () => select(n)
  }
  if (!active.length) put(q, 'small', '没有符合条件的歌词')
  q.scrollTop = y
  if (scroll) {
    const b = q.querySelector('[aria-current=true]')
    if (b)
      q.scrollTop +=
        b.getBoundingClientRect().top -
        q.getBoundingClientRect().top -
        q.clientHeight / 2 +
        b.offsetHeight / 2
  }
  $('prev').disabled = !active.some((n) => n < i)
  $('next').disabled = !active.some((n) => n > i)
}
// Keep the original measurements visible while editing line boundaries.
let tokens = []
let lastPhone
function showWords(row) {
  const host = $('phonetics')
  host.replaceChildren()
  tokens = []
  lastPhone = undefined
  $('phonesNow').textContent = ''
  if (!data.performance) return
  const accepted = data.performance.rows.some(([index]) => index === i)
  const add = (start, end, text, label, accent, phones = []) => {
    const b = put(host, 'button', text)
    put(b, 'small', label)
    b.classList.toggle('accent', !!accent)
    b.title = clock(start) + ' – ' + clock(end)
    b.onclick = () => play(Math.max(0, start-120), Math.min(duration, end+160))
    tokens.push({b,start,end,phones})
  }
  const events = [...(row.words ?? [])]
  for (const [start,end] of data.performance.breaths) {
    if (start >= row.start - 850 && start < row.end + 360) events.push({start,end})
  }
  for (const word of events.sort((a,b) => a.start-b.start)) {
    if (word.phones) add(word.start, word.end, word.text,
      word.phones.map(p => p[2]).join(' '), word.accent, word.phones)
    else add(word.start, word.end, '换气？', clock(word.start, false))
  }
  const summary = accepted ? '精校 · 金色表示重音候选' : '待复听 · 播放器使用基础口型'
  $('phonesNow').textContent = summary
  $('phonesNow').dataset.summary = summary
}
function highlightPhone() {
  if (!data.performance) return
  const token = tokens.find(t => pos >= t.start && pos < t.end)
  const phone = token?.phones.find(p => pos >= p[0] && pos < p[1])
  const active = phone ?? token ?? null
  if (active === lastPhone) return
  lastPhone = active
  for (const t of tokens) t.b.classList.toggle('active', t === token)
  const target = $('phonesNow')
  target.textContent = target.dataset.summary + (phone
    ? '　' + phone[2] + '　' + clock(phone[0]) + ' – ' + clock(phone[1])
    : token ? '　疑似换气' : '　点击字词复听')
}
function draw() {
  highlightPhone()
  const w = canvas.clientWidth,
    h = canvas.clientHeight,
    ratio = window.devicePixelRatio
  if (!w || !h) return
  if (canvas.width !== Math.round(w * ratio) || canvas.height !== Math.round(h * ratio)) {
    canvas.width = Math.round(w * ratio)
    canvas.height = Math.round(h * ratio)
  }
  const c = canvas.getContext('2d')
  c.setTransform(ratio, 0, 0, ratio, 0, 0)
  c.clearRect(0, 0, w, h)
  const x = (t) => ((t - left) * w) / (right - left)
  const rect = (color, a, b, d, e) => {
    c.fillStyle = color
    c.fillRect(a, b, d, e)
  }
  const row = rows[i]
  rect('#22443e87', x(row.start), 0, x(row.end) - x(row.start), h)
  for (const [k, part] of detached.entries()) {
    if (part.after !== i) continue
    rect(extra[k] ? '#68553399' : '#36455399', x(part.start), 0, x(part.end) - x(part.start), h)
  }
  const unit =
    [250, 500, 1000, 2000, 5000, 10000, 30000, 60000].find((v) => x(left + v) > 77) || 60000
  c.font = '11px Consolas,monospace'
  for (let t = Math.ceil(left / unit) * unit; t < right; t += unit) {
    rect('#869bac2b', x(t), 0, 1, h - 17)
    c.fillStyle = '#99adb8'
    if (x(t) < w - 47) c.fillText(clock(t, unit < 1000), x(t) + 3, h - 6)
  }
  for (const [levels, color, center, amplitude] of [
    [data.leadWave, '#8de2c6', 0.32, 0.25],
    [data.mixWave, '#6d8797', 0.746, 0.113],
  ]) {
    for (let k = 0; k < w; k += 3) {
      const index = (t) => Math.floor((left + (t * (right - left)) / w) / data.step)
      let peak = 0
      for (let j = index(k); j <= index(k + 3); j++) peak = Math.max(peak, levels[j] || 0)
      const a = Math.max(0.55, (peak * h * amplitude) / 255)
      rect(color, k, h * center - a, 2, a * 2)
    }
  }
  for (const t of original[i].hint || []) {
    for (let y = 1; y < h - 16; y += 8) rect('#f0bd77', x(t), y, 1.5, 4)
  }
  for (const [k, t] of [row.start, row.end].entries()) {
    rect('#93ebcc', x(t) - 1, 0, 2, h - 16)
    rect('#93ebcc', x(t) - (k ? 9 : 1), 0, 10, 12)
  }
  if (pos >= left && pos <= right) rect('#fff', x(pos), 0, 1, h - 16)
  $('clock').textContent = clock(pos)
}
function stop() {
  cancelAnimationFrame(frame)
  audio[source].pause()
  $('play').textContent = '▶ 试听'
}
function tick() {
  const el = audio[source]
  pos = Math.round(el.currentTime * 1000)
  draw()
  if (el.ended || pos >= until) {
    stop()
    if (loop && !document.hidden) play(from, until)
    else {
      pos = from
      draw()
    }
  } else if (!el.paused) frame = requestAnimationFrame(tick)
}
function play(a, b, at = a) {
  stop()
  from = a
  until = b
  pos = at
  const el = audio[source]
  el.currentTime = at / 1000
  $('play').textContent = 'Ⅱ 暂停'
  el.play()
    .then(() => {
      if (el === audio[source] && !el.paused) {
        cancelAnimationFrame(frame)
        tick()
      }
    })
    .catch((e) => {
      if (e.name !== 'AbortError') {
        stop()
        message('无法播放，请检查本地音轨路径和浏览器解码支持。')
      }
    })
}
$('play').onclick = () => {
  if (!audio[source].paused) {
    stop()
    return
  }
  play(left, right, pos >= right || pos < left ? left : pos)
}
$('tail').onclick = () =>
  play(Math.max(left, rows[i].end - 1850), Math.min(right, rows[i].end + 1400))
$('loop').onclick = () => {
  loop = !loop
  pressed('loop', loop)
}
for (const k of ['lead', 'mix']) {
  $(k).onclick = () => {
    if (k === source) return
    const playing = !audio[source].paused
    if (playing) pos = Math.round(audio[source].currentTime * 1000)
    stop()
    source = k
    for (const t of ['lead', 'mix']) pressed(t, k === t)
    if (playing) play(from, until, pos)
  }
}
document.addEventListener('visibilitychange', () => {
  if (document.hidden) stop()
})
function moveEdge(k, t) {
  stop()
  const r = rows[i],
    min = Math.min(50, original[i].end - original[i].start)
  const a = k === 'start' ? (rows[i - 1]?.end ?? 0) : r.start + min
  const b = k === 'start' ? r.end - min : (rows[i + 1]?.start ?? duration)
  r[k] = clamp(Math.round(t), a, b)
  r.ok = false
  dirty = true
  pos = Math.max(left, r[k] - 900)
  $(k).value = (r[k] / 1000).toFixed(3)
  $('confirm').textContent = '确认并继续'
  draw()
}
for (const k of ['start', 'end']) {
  const box = put($('bounds'), 'div', '')
  box.className = 'timefield'
  const label = k === 'start' ? '起点' : '终点'
  put(box, 'span', label + ' / 秒')
  const minus = put(box, 'button', '−'),
    field = put(box, 'input', ''),
    plus = put(box, 'button', '+')
  field.type = 'number'
  field.id = k
  field.step = '.001'
  field.setAttribute('aria-label', label + '秒数')
  const edit = (t) => {
    moveEdge(k, t)
    select(i, false)
    pos = clamp(t - 900, left, right)
    draw()
  }
  for (const [b, d] of [
    [minus, -50],
    [plus, 50],
  ]) {
    b.setAttribute('aria-label', label + (d < 0 ? '提前' : '推迟') + '50毫秒')
    b.onclick = () => edit(rows[i][k] + d)
  }
  field.onchange = () => edit(field.value === '' ? rows[i][k] : Number(field.value) * 1000)
}
const pointerTime = (e) =>
  left +
  clamp((e.clientX - canvas.getBoundingClientRect().left) / canvas.clientWidth, 0, 1) *
    (right - left)
canvas.onpointerdown = (e) => {
  stop()
  const t = pointerTime(e),
    r = rows[i]
  const edge = Math.abs(r.start - t) < Math.abs(r.end - t) ? 'start' : 'end'
  drag = (Math.abs(t - r[edge]) * canvas.clientWidth) / (right - left) < 14 ? edge : 'seek'
  canvas.setPointerCapture(e.pointerId)
  if (drag === 'seek') {
    pos = Math.round(t)
    draw()
  }
}
canvas.onpointermove = (e) => {
  if (!drag) return
  if (drag === 'seek') {
    pos = Math.round(pointerTime(e))
    draw()
  } else moveEdge(drag, pointerTime(e))
}
canvas.onlostpointercapture = () => {
  if (drag && drag !== 'seek') {
    const old = pos
    select(i, false)
    pos = clamp(old, left, right)
    draw()
  }
  drag = null
}

function select(n, scroll = true) {
  if (n === undefined) return
  stop()
  i = n
  message('')
  const r = rows[i],
    o = original[i]
  showWords(o)
  $('text').textContent = o.lines[0]
  $('sub').textContent = o.lines.slice(1).join(' / ')
  $('flags').textContent = r.ok ? '✓ 已确认' : o.flags.join('　·　')
  $('confirm').textContent = r.ok ? '撤销确认' : '确认并继续'
  $('start').value = (r.start / 1000).toFixed(3)
  $('end').value = (r.end / 1000).toFixed(3)
  const range = (a, b) => clock(a) + ' – ' + clock(b)
  $('readout').textContent =
    '原字幕 ' +
    range(o.sourceStart ?? o.baseStart, o.sourceEnd ?? o.baseEnd) +
    (data.guide ? '　参考 ' + range(o.baseStart, o.baseEnd) : '') +
    '　建议 ' +
    range(o.start, o.end)
  left = Math.max(0, Math.min(r.start, o.baseStart) - 850)
  right = Math.min(duration, Math.max(o.baseEnd, r.end) + 850)
  pos = Math.max(left, r.start - 400)
  $('extra').replaceChildren()
  detached.forEach((part, k) => {
    if (part.after !== i) return
    const line = put($('extra'), 'div', ''),
      label = put(line, 'label', ''),
      box = put(label, 'input', '')
    box.type = 'checkbox'
    box.checked = extra[k]
    box.onchange = () => {
      extra[k] = box.checked
      dirty = true
      draw()
    }
    label.append(' ' + range(part.start, part.end) + '　作为无词哼唱，仅加入口型')
    const listen = put(line, 'button', '试听片段')
    listen.onclick = (e) => {
      e.preventDefault()
      play(part.start, part.end)
    }
  })
  playlist(scroll)
  draw()
}
function advance() {
  select(view().find((n) => n > i))
}
$('prev').onclick = () => select(view().findLast((n) => n < i))
$('next').onclick = advance
$('reset').onclick = () => {
  const candidate = timeline()[i]
  if (
    candidate.start < (rows[i - 1]?.end ?? 0) ||
    candidate.end > (rows[i + 1]?.start ?? duration)
  ) {
    message('相邻句已占用本段，请先调整相邻句。')
    return
  }
  rows[i] = candidate
  detached.forEach((r, k) => {
    if (r.after === i) extra[k] = false
  })
  dirty = true
  select(i)
}
$('confirm').onclick = () => {
  rows[i].ok = !rows[i].ok
  dirty = true
  const next = view().find((n) => n > i) ?? (filter === 'pending' ? view().at(0) : undefined)
  select(rows[i].ok ? (next ?? i) : i)
}
for (const id of ['all', 'pending', 'changed'])
  $(id).onclick = () => {
    filter = id
    const ids = view()
    select(ids.includes(i) ? i : (ids[0] ?? i))
  }
document.addEventListener('keydown', (e) => {
  if (e.target.closest('input,button,a') || e.ctrlKey || e.metaKey || e.altKey) return
  const action = { ' ': 'play', ArrowLeft: 'prev', ArrowRight: 'next', Enter: 'confirm' }[e.key]
  if (action) {
    e.preventDefault()
    $(action).click()
  }
})
const content = (type) => {
  if (type === 'mouth') {
    const bin = new Uint8Array(data.mouth.length)
    for (const row of rows.concat(detached.filter((_, k) => extra[k]))) {
      const a = Math.ceil((row.start * data.fps) / 1000),
        b = Math.ceil((row.end * data.fps) / 1000)
      bin.set(data.mouth.slice(a, b), a)
    }
    return bin
  }
  const out = type === 'lrc' ? ['[tonks-srt:1]', ...(data.tags || [])] : []
  const stamp = (t) =>
    String(Math.floor(t / 3600000)).padStart(2, '0') + ':' + clock(t % 3600000).replace('.', ',')
  rows.forEach(({ start, end }, n) => {
    const lines = original[n].lines
    if (type === 'srt') out.push(String(n + 1), stamp(start) + ' --> ' + stamp(end), ...lines, '')
    else {
      for (const line of lines) out.push('[' + clock(start) + ']' + line)
      if (n === rows.length - 1 || end < rows[n + 1].start) out.push('[' + clock(end) + ']')
    }
  })
  return out.join('\n') + (type === 'lrc' ? '\n' : '')
}
function download(payload, extension) {
  const url = URL.createObjectURL(new Blob([payload], { type: 'application/octet-stream' }))
  const a = document.createElement('a')
  a.href = url
  a.download = data.title.replace(/[\\/:*?"<>|]/g, '-') + '-本地校准.' + extension
  a.click()
  setTimeout(() => URL.revokeObjectURL(url), 2000)
}
for (const type of ['lrc', 'srt', 'mouth'])
  $(type).onclick = () => download(content(type), type === 'mouth' ? 'bin' : type)
$('save').onclick = () => {
  download(JSON.stringify({ version: 1, id: data.id, rows, extra }), 'json')
  dirty = false
  message('已导出当前进度。下次打开本页，导入这份 JSON 即可继续。')
}
$('load').onclick = () => $('file').click()
$('file').onchange = async (e) => {
  const file = e.target.files[0]
  e.target.value = ''
  if (!file) return
  try {
    const d = JSON.parse(await file.text())
    if (
      d.id !== data.id ||
      d.version !== 1 ||
      !Array.isArray(d.rows) ||
      d.rows.length !== rows.length ||
      d.rows.some(
        (r, n) =>
          !Number.isInteger(r.start) ||
          !Number.isInteger(r.end) ||
          typeof r.ok !== 'boolean' ||
          r.start < (d.rows[n - 1]?.end ?? 0) ||
          r.end > duration ||
          r.end - r.start < Math.min(50, original[n].end - original[n].start),
      ) ||
      !Array.isArray(d.extra) ||
      d.extra.length !== extra.length ||
      d.extra.some((b) => typeof b !== 'boolean')
    )
      throw Error()
    if (dirty && !confirm('导入会替换未保存的调整，继续吗？')) return
    rows = d.rows
    extra = d.extra
    dirty = false
    filter = 'all'
    select(i)
    message('已恢复进度。')
  } catch {
    message('进度与本次分析不匹配或存在时间重叠，未导入。')
  }
}
window.addEventListener('beforeunload', (e) => {
  if (dirty) {
    e.preventDefault()
    e.returnValue = true
  }
})
$('title').textContent = data.title
document.title = data.title + ' · 听词'
$('stats').textContent =
  clock(duration, false) +
  '　·　' +
  original.length +
  ' 句　·　' +
  (data.aligned ? '文本对齐 ' + data.aligned + ' 句' : '主唱活动检测') +
  '　·　口型 ' +
  data.fps +
  ' fps'
new ResizeObserver(draw).observe(canvas)
pressed('lead', true)
pressed('mix', false)
select(i)
