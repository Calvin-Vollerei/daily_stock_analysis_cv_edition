import apiClient from './index';
import { toCamelCase } from './utils';
import type {
  NotificationReceivers,
  SendReportPayload,
  SendReportResponse,
} from '../types/notification';

export const notificationApi = {
  /**
   * 获取已配置的邮件收件人与上次选择
   */
  getReceivers: async (): Promise<NotificationReceivers> => {
    const response = await apiClient.get<Record<string, unknown>>('/api/v1/notification/receivers');
    const data = toCamelCase<NotificationReceivers>(response.data);
    return {
      receivers: data.receivers ?? [],
      lastSelection: data.lastSelection ?? [],
      sender: data.sender ?? null,
      emailConfigured: Boolean(data.emailConfigured),
      rememberedAt: data.rememberedAt ?? null,
    };
  },

  /**
   * 把某一份报告发送到选中的收件人
   *
   * `recordId` 与 `stockCode` 至少给一个：给 stockCode 时后端取该代码最近一条记录。
   */
  sendReport: async (payload: SendReportPayload): Promise<SendReportResponse> => {
    const request: Record<string, unknown> = {
      receivers: payload.receivers,
      remember: payload.remember,
    };
    if (payload.recordId !== undefined) request.record_id = payload.recordId;
    if (payload.stockCode) request.stock_code = payload.stockCode;

    const response = await apiClient.post<Record<string, unknown>>(
      '/api/v1/notification/send-report',
      request,
    );
    const data = toCamelCase<SendReportResponse>(response.data);
    return {
      success: Boolean(data.success),
      sent: data.sent ?? 0,
      failed: data.failed ?? 0,
      results: data.results ?? [],
      remembered: data.remembered ?? [],
      recordId: data.recordId ?? null,
      stockCode: data.stockCode ?? null,
      reportTitle: data.reportTitle ?? null,
    };
  },
};
