import type { Schemas } from '@/api/client'
import { dateTime } from '@/utils/format'

export type AntigravityView = Schemas['AntigravityViewData']
export type AntigravityReset = Schemas['AntigravityResetData']
export type AntigravityPlan = Schemas['AntigravityPlanData']
export type AntigravityAction = Schemas['AntigravityActionData']

const REASONS: Record<string, string> = {
  queryFailed: '查询失败，请重新查询', notSent: '官方本次未下发重置信息', notFound: '此重置项已不在最新列表中',
  ineligible: '当前不满足官方使用条件', expired: '已过期', uncertain: '上次提交结果不明，请先核对', pending: '上次提交尚未结束',
  empty: '没有可用重置项', invalid: '官方数据不完整，暂不能使用', stale: '缓存已过期，请刷新状态',
  notQueried: '尚未查询', noRemaining: '剩余次数已用完', missingProject: '账号项目信息不完整',
  identityChanged: '账号身份已变更，请刷新后确认', routeChanged: '账号连接地址已变更，请刷新后确认',
  quotaUnknown: '新额度尚未确认', catalogUnknown: '模型目录尚未更新',
  accountPaused: '账号当前已暂停', projectMissing: '账号项目信息缺失', projectMismatch: '账号项目已变化，请刷新核对',
  expiryUnknown: '有效期不明确，暂不能使用', countExhausted: '剩余次数已用完', awaitingFreshCount: '等待官方更新剩余次数',
  missingToken: '账号登录凭据缺失', invalidResponse: '官方响应格式无法确认', timeout: '请求超时', network: '网络连接失败',
  validationRequired: '官方要求完成账号验证', unauthorized: '登录授权已失效', forbidden: '官方拒绝了此操作',
  rateLimited: '官方暂时限制请求频率', serverError: '官方服务发生异常', httpError: '官方请求未完成',
  newerQuotaState: '已有更新的额度状态，保留最新限制', cacheWriteFailed: '重置后的额度保存未完成',
  catalogRefreshFailed: '重置后的模型目录更新未完成', recoveryFailed: '重置后的恢复核对未完成',
}
export function antigravityReason(reason?: string | number | null): string {
  return reason == null ? '官方未提供原因' : REASONS[String(reason)] || '当前状态需要重新核对'
}
export function resetLabel(reset: AntigravityReset): string { return reset.displayLabel || '官方额度重置项' }
export function resetScope(reset: AntigravityReset): string {
  if (reset.scopeLabels?.length) {
    const known = reset.scopeLabels.join('、')
    return reset.unknownScopeCount ? `${known}；另有 ${reset.unknownScopeCount} 项范围未命名` : known
  }
  return reset.bucketIds.length ? `官方未提供范围名称（${reset.bucketIds.length} 个额度桶）` : '官方未提供作用范围'
}
export function resetCount(reset: AntigravityReset): string {
  return reset.remainingCount == null ? '剩余次数未提供' : `剩余 ${reset.remainingCount} 次`
}
export function resetExpiry(reset: AntigravityReset): string {
  return reset.expireTime ? `${dateTime(reset.expireTime)} 到期` : '有效期未提供'
}
export function resetEligibility(reset: AntigravityReset): string {
  if (reset.canPlan) return '可使用'
  if (reset.blockedReason && reset.blockedReason !== 'ineligible') return antigravityReason(reset.blockedReason)
  if (reset.ineligibleReason === 1 || reset.ineligibleReason === 'QUOTA_SUMMARY_BANKED_RESET_INELIGIBLE_REASON_USAGE_BELOW_THRESHOLD') return '用量尚未达到官方要求'
  return reset.claimable === false ? '当前不满足官方使用条件' : antigravityReason(reset.blockedReason)
}
export function resetQueryNote(view: AntigravityView | null): string {
  if (!view || view.queryStatus === 'notQueried') return '尚未查询重置信息。'
  if (view.queryStatus === 'failed') return view.snapshot ? '本次查询失败，以下为上次缓存，不能直接使用。' : '本次查询失败，暂时无法判断是否有可用重置项。'
  if (view.snapshot?.stale) return '缓存已过期，请刷新后核对当前资格。'
  switch (view.snapshot?.bankedResetsState) {
    case 'notSent': return '官方本次未下发重置信息，不代表没有资格。'
    case 'empty': return '官方已返回重置列表，当前没有可用重置项。'
    case 'invalid': return '官方重置信息格式不完整，暂不能使用。'
    default: return ''
  }
}
export const RESET_ACTION: Record<AntigravityAction['status'], string> = {
  pending: '正在处理，结果待确认', succeeded: '官方已确认重置成功', rejected: '本次重置未完成', uncertain: '提交结果不明',
}
export function resetActionDetail(action: AntigravityAction): string {
  if (action.status === 'uncertain') return '无法确认是否已消耗次数，不会自动重试。请刷新状态并核对官方结果。'
  if (action.status === 'pending') return '请勿重复提交；关闭页面不代表撤销。'
  if (action.status === 'rejected') return antigravityReason(action.reason)
  const quota = action.quotaUpdate === 'updated' ? '额度已更新' : '新额度尚未确认'
  const catalog = action.catalogUpdate === 'updated' ? '模型目录已更新' : '模型目录尚未更新'
  const detail = action.reason ? ` ${antigravityReason(action.reason)}。` : ''
  return `${quota}；${catalog}。${detail}是否恢复仍以最新调度状态为准。`
}
export function modelAvailability(state: string | number | null | undefined): string {
  const labels: Record<string, string> = {
    MODEL_AVAILABILITY_STATE_OPERATIONAL: '正常', MODEL_AVAILABILITY_STATE_HIGH_TRAFFIC: '流量较高',
    MODEL_AVAILABILITY_STATE_CONGESTED: '拥堵', '1': '正常', '2': '流量较高', '3': '拥堵',
  }
  return labels[String(state)] || '状态未明确'
}
