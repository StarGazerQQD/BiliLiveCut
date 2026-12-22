import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { cheerio, getText } from '@vuepress/helper'

const require = createRequire(import.meta.url)
const themeRequire = createRequire(import.meta.resolve('vuepress-theme-plume'))
const matter = themeRequire('gray-matter')
const matterRequire = createRequire(themeRequire.resolve('gray-matter'))
const yamlPackage = matterRequire.resolve('js-yaml/package.json')
const yamlMetadata = JSON.parse(readFileSync(yamlPackage, 'utf8'))
const yamlCli = path.join(path.dirname(yamlPackage), yamlMetadata.bin['js-yaml'])

test('VuePress extracts page text and Cheerio selects matching links in document order', () => {
  const html = '<article><p><a href="/one">入门</a><a href="/two">安装</a></p><pre>命令</pre></article>'
  assert.equal(getText(html, '/'), '入门安装')
  const page = cheerio.load(html)
  assert.equal(page('article > p a[href^="/"]:eq(1)').text(), '安装')
  assert.equal(page('article > a[href]').length, 0)
})

test('the documentation lock uses the patched HTML parser throughout the tree', () => {
  const lock = JSON.parse(readFileSync(new URL('../package-lock.json', import.meta.url), 'utf8'))
  const parsers = Object.entries(lock.packages).filter(([name]) => name.endsWith('/parse5'))
  assert.ok(parsers.length > 0)
  for (const [name, parser] of parsers) assert.equal(parser.version, '8.1.1', name)
})

test('VuePress Cheerio preserves HTML across streaming and fragment parsing', async () => {
  // VuePress 仅导出已绑定文档的选择器，流式接口从它实际使用的 Cheerio 包读取。
  const { stringStream } = createRequire(import.meta.resolve('@vuepress/helper'))('cheerio')
  const chunks = ['<article><a href="/guide?a=1&am', 'p;b=2">指南\uD83C', '\uDF1F &amp; 目录</a></article>']
  const document = await new Promise((resolve, reject) => {
    const stream = stringStream({}, (error, page) => error ? reject(error) : resolve(page))
    for (const chunk of chunks) stream.write(chunk)
    stream.end()
  })
  assert.equal(document('article > a').text(), '指南🌟 & 目录')
  assert.equal(document('a').attr('href'), '/guide?a=1&b=2')
  const fragment = cheerio.load(chunks.join(''), {}, false)
  assert.equal(fragment.html(), '<article><a href="/guide?a=1&amp;b=2">指南🌟 &amp; 目录</a></article>')
  assert.equal(document('body').html(), fragment.html())
  const table = cheerio.load('<table><tr><td>单元格</td></tr></table>')
  assert.equal(table('table > tbody > tr > td').text(), '单元格')
})

// Exercise the actual parser used by the theme, including its command-line API.
test('frontmatter metadata survives parsing and serialization', () => {
  const input = '---\ntitle: 文档\nsidebar: false\ntags:\n  - 安全\n  - YAML\n---\n正文\n'
  const parsed = matter(input)
  assert.deepEqual(parsed.data, { title: '文档', sidebar: false, tags: ['安全', 'YAML'] })
  const restored = matter(matter.stringify(parsed.content, parsed.data))
  assert.deepEqual(restored.data, parsed.data)
  assert.equal(restored.content, parsed.content)
})

test('YAML CLI retains help, version, parsing and invalid-input errors', () => {
  const run = (args, input) => spawnSync(process.execPath, [yamlCli, ...args], {
    input, encoding: 'utf8', timeout: 10_000,
  })
  const help = run(['--help'])
  assert.equal(help.status, 0, help.stderr)
  assert.match(help.stdout, /--compact/)
  const version = run(['--version'])
  assert.equal(version.status, 0, version.stderr)
  assert.equal(version.stdout.trim(), JSON.parse(readFileSync(yamlPackage, 'utf8')).version)
  const parsed = run([], 'title: 文档\ncount: 2\n')
  assert.equal(parsed.status, 0, parsed.stderr)
  assert.deepEqual(JSON.parse(parsed.stdout), { title: '文档', count: 2 })
  const malformed = run(['--compact'], 'broken: [\n')
  assert.equal(malformed.status, 1, malformed.stderr)
  assert.match(malformed.stderr, /YAMLException/)
})

test('all installed renderers reject inherited trust while rendering ordinary formulas', () => {
  const lock = JSON.parse(readFileSync(new URL('../package-lock.json', import.meta.url), 'utf8'))
  const renderers = Object.keys(lock.packages).filter((name) => name.endsWith('/katex'))
  assert.ok(renderers.length > 0)
  for (const renderer of renderers) {
    const katex = require(path.join(fileURLToPath(new URL('../', import.meta.url)), renderer))
    assert.match(katex.renderToString('x^2 + y^2'), /class="katex"/)
    const formula = String.raw`\href{https://example.invalid/}{link}`
    const inherited = Object.assign(Object.create({ trust: true }), { strict: 'ignore' })
    assert.doesNotMatch(katex.renderToString(formula, inherited), /<a\b/)
    assert.match(katex.renderToString(formula, { trust: true }), /<a\b/)
    assert.doesNotMatch(katex.renderToString(
      String.raw`\includegraphics{https://example.invalid/pixel.png}`, inherited,
    ), /<img\b/)
  }
})

test('the complete locked dependency graph excludes the vulnerable formatter', () => {
  const lock = JSON.parse(readFileSync(new URL('../package-lock.json', import.meta.url), 'utf8'))
  assert.ok(!Object.keys(lock.packages).some((name) => name.endsWith('/sprintf-js')))
})

// Executable frontmatter is unnecessary for the documentation site.
test('JavaScript frontmatter is rejected before evaluation', () => {
  assert.throws(() => matter('---js\n({title: "unsafe"})\n---\nbody', {}), /no longer supported/)
})
