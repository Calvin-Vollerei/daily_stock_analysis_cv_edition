/**
 * 「记住上次选择的收件人」的前端兜底存储。
 *
 * 服务端把选择持久化在数据库同目录的 JSON 里；localStorage 只是兜底：
 * 接口暂时不可用或换了浏览器时，仍能恢复上一次的勾选。
 */

const STORAGE_KEY = 'dsa.emailReceivers.lastSelection';

export function readEmailSelection(): string[] {
  if (typeof window === 'undefined') return [];
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter((item): item is string => typeof item === 'string')
      .map(item => item.trim())
      .filter(item => item.length > 0);
  } catch {
    // 隐私模式 / 存储被禁用时按"没有记住过"处理
    return [];
  }
}

export function writeEmailSelection(addresses: string[]): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(addresses));
  } catch {
    // 写入失败不影响发送结果，静默忽略
  }
}

export const EMAIL_SELECTION_STORAGE_KEY = STORAGE_KEY;
