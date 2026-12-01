/**
 * 邮件收件人 / 发送报告相关类型（与 api/v1/schemas/notification.py 对应）
 */

export interface NotificationReceivers {
  /** EMAIL_RECEIVERS 中已配置的收件人 */
  receivers: string[];
  /** 上次确认发送时记住的选择（只包含仍在 receivers 内的地址） */
  lastSelection: string[];
  /** EMAIL_SENDER 发件人地址 */
  sender?: string | null;
  /** EMAIL_SENDER + EMAIL_PASSWORD 是否齐备 */
  emailConfigured: boolean;
  rememberedAt?: string | null;
}

export type SendReportReceiverErrorCode =
  | 'email_not_configured'
  | 'authentication_failed'
  | 'smtp_connect_failed'
  | 'send_failed'
  | string;

export interface SendReportReceiverResult {
  receiver: string;
  success: boolean;
  /** 机器可读的失败原因代码，供前端翻译 */
  errorCode?: SendReportReceiverErrorCode | null;
  /** SMTP / 库返回的原始英文细节 */
  error?: string | null;
}

export interface SendReportResponse {
  success: boolean;
  sent: number;
  failed: number;
  results: SendReportReceiverResult[];
  remembered: string[];
  recordId?: number | null;
  stockCode?: string | null;
  reportTitle?: string | null;
}

export interface SendReportPayload {
  recordId?: number;
  stockCode?: string;
  receivers: string[];
  remember: boolean;
}
