// Cheerio 的旧选择器仍从 domutils 读取节点类型判断。遍历、排序和文本提取均使用官方 4.x。
export * from 'domutils-upstream'
export { hasChildren, isCDATA, isComment, isDocument, isTag, isText } from 'domhandler'
