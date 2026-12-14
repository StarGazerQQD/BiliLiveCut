import type { components } from "@/api/schema";

export type Schema = components["schemas"];
export type Version = Schema["Version"];
export type LocalSource = Schema["LocalSource"];
export type Scope = Schema["Scope"]["kind"];

export const scopeNames = {
  global: "全局",
  creator: "主播",
  room: "房间",
  session: "场次",
  user: "我的偏好",
};

export const categories = {
  evidence: "原始证据",
  relation: "事件关系",
  knowledge: "知识",
  feedback: "编辑反馈",
};

export const forms = {
  statement: "陈述",
  definition: "梗的解释",
  alias: "别名",
  occurrence: "出现记录",
};

export const decisions = {
  pending: "待确认",
  confirmed: "已确认",
  withdrawn: "已撤销",
};

export const actions = {
  create: "创建",
  propose: "更新模型建议",
  confirm: "确认",
  correct: "纠正",
  withdraw: "撤销",
};

export const scoped = (scope: string) =>
  ["creator", "room", "session"].includes(scope);

export const options = (names: Record<string, string>) =>
  Object.entries(names).map(([value, label]) => (
    <option key={value} value={value}>
      {label}
    </option>
  ));

export const card = "space-y-3 rounded-xl border bg-card p-4";
