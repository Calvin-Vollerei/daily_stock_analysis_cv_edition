import type React from 'react';
import { useState } from 'react';
import { Mail } from 'lucide-react';
import { useUiLanguage } from '../../contexts/UiLanguageContext';
import { Tooltip } from '../common/Tooltip';
import { EmailSendDialog } from './EmailSendDialog';

interface EmailSendButtonProps {
  recordId?: number;
  /** 没有 recordId 时（例如只有代码的场景）按代码取最近一条记录 */
  stockCode?: string;
  reportTitle: string;
  className?: string;
}

/**
 * 报告页的「发送到邮箱」按钮：打开收件人确认页，发送当前这份报告。
 */
export const EmailSendButton: React.FC<EmailSendButtonProps> = ({
  recordId,
  stockCode,
  reportTitle,
  className = '',
}) => {
  const { t } = useUiLanguage();
  const [isOpen, setIsOpen] = useState(false);

  const label = t('email.sendReportButton');

  return (
    <>
      <Tooltip content={label}>
        <span className="inline-flex shrink-0">
          <button
            type="button"
            onClick={() => setIsOpen(true)}
            className={`home-surface-button flex h-10 shrink-0 items-center justify-center gap-2 whitespace-nowrap rounded-lg px-3 text-sm font-medium text-secondary-text hover:text-foreground disabled:opacity-50 ${className}`}
            aria-label={label}
          >
            <Mail className="h-5 w-5" aria-hidden="true" />
            <span>{label}</span>
          </button>
        </span>
      </Tooltip>
      <EmailSendDialog
        isOpen={isOpen}
        onClose={() => setIsOpen(false)}
        recordId={recordId}
        stockCode={stockCode}
        reportTitle={reportTitle}
      />
    </>
  );
};
