// 在装有苹方、Helvetica Neue 和 sharp 的 macOS 上执行 node make.cjs [输出目录] [--lang zh|en]。
// 中文默认输出到脚本旁；英文默认输出到 en/，仅生成过场，两种语言共用中文目录下的三张角标。
// 若 sharp 已全局安装，可用 NODE_PATH="$(npm root -g)" node make.cjs 生成。
const fs = require('node:fs')
const path = require('node:path')
const { parseArgs } = require('node:util')
const sharp = require('sharp')
const { permission, departure, emblem, defs, G, S } = require('./feather.cjs')

const { values: { lang }, positionals } = parseArgs({
  options: { lang: { type: 'string', default: 'zh' } },
  allowPositionals: true,
})
if (!['zh', 'en'].includes(lang) || positionals.length > 1) {
  throw new Error('node make.cjs [输出目录] [--lang zh|en]')
}
const out = path.resolve(positionals[0] || (lang === 'en' ? path.join(__dirname, 'en') : __dirname))
const png = { compressionLevel: 9, adaptiveFiltering: true }
const columns = 5, rows = 3, fps = 60
const width = 320, height = 192, scale = 2

function draw(w, h, k, body) {
  const svg = '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"' +
    ` width="${w*k}" height="${h*k}" viewBox="0 0 ${w} ${h}">` + defs() +
    G(body, `transform="translate(${w/2} ${h/2})"`) + '</svg>'
  return sharp(Buffer.from(svg)).ensureAlpha()
}

// 每帧独立栅格化，令溢出的光晕不会写进相邻帧。每 15 帧一张图，逐行排列，末尾补透明。
async function atlas(name, count, render) {
  const w = width * scale, h = height * scale
  const perSheet = columns * rows
  const raw = { width: w * columns, height: h * rows, channels: 4 }
  const pixels = Buffer.alloc(raw.width * raw.height * raw.channels)
  const stride = raw.width * raw.channels, rowBytes = w * raw.channels
  for (let i = 0; i < count; i++) {
    const frame = await draw(width, height, scale, render(i / fps, lang)).raw().toBuffer()
    const slot = i % perSheet
    const origin = Math.floor(slot / columns) * h * stride + (slot % columns) * rowBytes
    for (let y = 0; y < h; y++) {
      // 仅收淡顶部 10pt 和底部 2pt 的光晕，避免浅色桌面上出现横向切边。
      const alpha = S(0, 10 * scale, y) * S(0, 2 * scale, h - 1 - y)
      if (alpha < 1) {
        for (let p = y * rowBytes + 3; p < (y + 1) * rowBytes; p += raw.channels) {
          frame[p] = Math.round(frame[p] * alpha)
        }
      }
      frame.copy(pixels, origin + y * stride, y * rowBytes, (y + 1) * rowBytes)
    }
    if (slot === perSheet - 1 || i === count - 1) {
      const file = `${name}-${Math.floor(i / perSheet)}.png`
      await sharp(pixels, { raw }).png(png).toFile(path.join(out, file))
      pixels.fill(0)
    }
  }
}

async function main() {
  fs.mkdirSync(out, { recursive: true })
  if (lang === 'zh') {
    for (const [name, state] of [['idle', 'idle'], ['off', 'off'], ['active', 'reading']]) {
      await draw(32, 32, 3, emblem(state)).png(png).toFile(path.join(out, name + '.png'))
    }
  }
  await atlas('open', 81, permission)
  await atlas('close', 79, departure)
}

main().catch(error => { console.error(error); process.exitCode = 1 })
