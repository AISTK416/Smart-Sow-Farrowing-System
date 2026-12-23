// 前端导出工具：不依赖后端，直接生成文件让浏览器下载

function stamp() {
  const d = new Date()
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}`
}

function save(blob, filename) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  // Safari 需要延迟释放，否则下载会被中断
  setTimeout(() => URL.revokeObjectURL(url), 2000)
}

/** 二维数组 → CSV 文件。自动加 BOM，Excel 打开中文不乱码。 */
export function downloadCsv(filename, rows) {
  const cell = (v) => {
    const s = v === null || v === undefined ? '' : String(v)
    return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
  }
  const text = rows.map((r) => r.map(cell).join(',')).join('\r\n')
  save(new Blob(['\ufeff' + text], { type: 'text/csv;charset=utf-8' }), `${filename}-${stamp()}.csv`)
}

/** 对象 → JSON 文件（产程原始记录这类结构化数据） */
export function downloadJson(filename, data) {
  const text = JSON.stringify(data, null, 2)
  save(new Blob([text], { type: 'application/json;charset=utf-8' }), `${filename}-${stamp()}.json`)
}

/** 已经显示在页面上的画面直接抠下来（MJPEG 流没法再 new Image 等 onload，
 *  它永远不会"加载完"）。同源或者后端带了 CORS 头才能走 canvas。 */
export function downloadCanvas(canvas, filename = 'frame') {
  return new Promise((resolve, reject) => {
    canvas.toBlob((b) => {
      if (!b) {
        reject(new Error('截图编码失败'))
        return
      }
      save(b, `${filename}-${stamp()}.png`)
      resolve()
    }, 'image/png')
  })
}

/** 当前视频帧 → PNG 截图（同源图片才能走 canvas，跨域会抛错） */
export async function downloadFrame(url, filename = 'frame') {
  if (!url) throw new Error('没有可用的画面')
  const img = new Image()
  img.crossOrigin = 'anonymous'
  img.src = url
  await new Promise((resolve, reject) => {
    img.onload = resolve
    img.onerror = () => reject(new Error('画面加载失败'))
  })
  const canvas = document.createElement('canvas')
  canvas.width = img.naturalWidth
  canvas.height = img.naturalHeight
  canvas.getContext('2d').drawImage(img, 0, 0)
  const blob = await new Promise((resolve, reject) => {
    canvas.toBlob((b) => (b ? resolve(b) : reject(new Error('截图编码失败'))), 'image/png')
  })
  save(blob, `${filename}-${stamp()}.png`)
}
